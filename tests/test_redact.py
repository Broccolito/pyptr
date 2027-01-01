from __future__ import annotations

import base64
import json
import os
import random
import string
import subprocess
import sys
import threading
import time
import warnings
from collections import defaultdict, namedtuple
from urllib.parse import quote

import pytest

from pyptr import _config, _notebook, _redact
from pyptr._errors import ConfigError
from pyptr._providers.fake import fake
from pyptr._redact import (
    Redactor,
    child_env,
    for_child,
    from_parent,
    is_secret_name,
    redact,
    register_secret,
    scrub,
    secret_text,
)

SECRET = 's3cr3t/value+"123456\\'
RNG = random.Random(1)


def made(n: int) -> str:
    """A key body made at run time, so that no scanner takes this file for a leak."""
    return "a1" + "".join(RNG.choices(string.ascii_letters + string.digits, k=n - 2))


def code(text: str) -> dict[str, object]:
    """A call of the python tool, for a scripted model."""
    return {"name": "python", "args": {"code": text}}


PEM = (
    f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n\n{made(64)}\n{made(64)}\n-----END RSA PRIVATE KEY-----"
)
KEYS = {
    "anthropic-key": "sk-ant-api03-" + made(40),
    "api-key": "sk-proj-" + made(40),
    "google-api-key": "AIza" + made(35),
    "github-token": "ghp_" + made(36),
    "slack-token": "xoxb-" + made(20),
    "hf-token": "hf_" + made(34),
    "aws-access-key": "AKIA" + "ABCDEFGH234567AB",
    "jwt": f"eyJ{made(20)}.eyJ{made(20)}.{made(20)}",
    "private-key": PEM,
}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(_redact, "_known", set())
    monkeypatch.setattr(_redact, "_forms", {})
    monkeypatch.setattr(_redact, "_spaced", [])
    monkeypatch.setattr(_redact, "_stamp", None)


def test_known_value_and_its_spellings():
    register_secret("LAB", SECRET)
    raw = SECRET.encode()
    for text in (
        SECRET,
        quote(SECRET, safe=""),
        quote(SECRET),
        json.dumps({"a": SECRET}),
        repr([SECRET]),
        *(base64.b64encode(b"x" * n + raw + b"tail").decode() for n in range(4)),
        *(base64.urlsafe_b64encode(b"xy:" * n + raw + b"!").decode() for n in range(4)),
    ):
        clean = redact(f"before {text} after")
        assert "[secret:LAB]" in clean, text
        assert "s3cr3t" not in clean and clean.startswith("before ") and clean.endswith(" after")
        assert redact(clean) == clean


@pytest.mark.parametrize("ascii_only", [True, False])
def test_a_value_inside_json_with_letters_that_are_not_ascii(ascii_only):
    register_secret("LAB", value := 'p\u00e4ssword"9911x')
    assert json.loads(redact(json.dumps({"a": value}, ensure_ascii=ascii_only))) == {"a": "[secret:LAB]"}


def test_texts_inside_containers():
    register_secret("LAB", SECRET)
    pair = namedtuple("pair", "a b")
    given = {"a": [SECRET, 1, None], SECRET: (SECRET, {"x"}), "pair": pair(SECRET, 2.5), "left": defaultdict(list)}
    mark = "[secret:LAB]"
    assert redact(given) == {"a": [mark, 1, None], mark: (mark, {"x"}), "pair": pair(mark, 2.5), "left": {}}
    assert given["a"][0] == SECRET and redact(5) == 5 and redact("") == "" and redact(None) is None


def test_a_container_that_holds_itself():
    items, table = [SECRET], {}
    items += [items, [items]]
    table |= {"twice": [5], "again": (table,)}
    table["same"] = table["twice"]
    register_secret("LAB", SECRET)
    assert redact(items) == ["[secret:LAB]", "[...]", ["[...]"]]
    assert redact(table) == {"twice": [5], "again": ("[...]",), "same": [5]}


def test_a_key_that_a_session_has_seen_already(monkeypatch):
    import pyptr
    from pyptr import peter

    session = peter("Use late-key-0123456789 there", model=pyptr.fake("ok"), ns={})
    with pytest.warns(UserWarning, match="Replace that key") as caught:
        monkeypatch.setenv("NEW_API_KEY", "late-key-0123456789")
        redact("x")
    text = str(caught[0].message)
    assert "NEW_API_KEY" in text and session.id in text and "late-key" not in text
    assert caught[0].filename == __file__
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        redact("x")
        register_secret("OTHER", "never-said-0123456789")
    assert "NEW_API_KEY" in "".join(scrub())


def test_many_threads_register_and_redact():
    values = [f"thread-secret-{i:06d}" for i in range(60)]
    left = []

    def work(i):
        register_secret(f"T{i}", values[i])
        left.append(redact({"a": [values[i]] * 20})["a"])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(60)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(left) == 60 and "thread-secret" not in str(left) + redact(" ".join(values))


def test_short_values_are_not_registered():
    register_secret("PIN", "1234567")
    assert redact("1234567") == "1234567"


def test_longest_value_wins():
    register_secret("SHORT", "abcdefgh")
    register_secret("LONG", "abcdefgh-ijkl")
    assert redact("abcdefgh-ijkl abcdefgh") == "[secret:LONG] [secret:SHORT]"


def test_a_marker_is_not_rewritten_but_hides_nothing():
    register_secret("WORD", "password")
    once = redact("postgres://u:hunter2x@db/x password")
    assert once == "postgres://u:[secret:url-password]@db/x [secret:WORD]"
    assert redact(once) == once
    assert "password" not in redact("[secret:password]").replace("[secret:", "")


def test_environment_secrets_are_known_at_once(monkeypatch):
    monkeypatch.setenv("LAB_API_KEY", "value-one-two")
    monkeypatch.setenv("HTTPS_PROXY", "http://me:pr0xypass@proxy:80")
    monkeypatch.setenv("MAX_TOKENS", "1000000000")
    monkeypatch.setenv("TOKEN_FILE", "/some/long/path")
    monkeypatch.setenv("DB_PASSWORD", "20231105")
    assert redact("at 20231105") == "at [secret:DB_PASSWORD]"
    assert redact("value-one-two pr0xypass") == "[secret:LAB_API_KEY] [secret:HTTPS_PROXY]"
    assert redact("1000000000 /some/long/path") == "1000000000 /some/long/path"
    monkeypatch.delenv("LAB_API_KEY")
    assert redact("value-one-two") == "[secret:LAB_API_KEY]"


@pytest.mark.parametrize("name", KEYS)
def test_key_patterns(name):
    clean = redact(f'x = "{KEYS[name]}"\n')
    assert clean == f'x = "[secret:{name}]"\n'


@pytest.mark.parametrize("before", ["\n", "\t", "\r\n"])
def test_patterns_at_the_start_of_an_escaped_line(before):
    for name, key in KEYS.items():
        text = json.dumps({"out": f"found{before}{key}{before}end"})
        assert json.loads(redact(text)) == {"out": f"found{before}[secret:{name}]{before}end"}
    text = json.dumps(f"x{before}Bearer {made(30)}{before}LAB_TOKEN={made(20)}{before}pg://u:{made(9)}@h")
    assert json.loads(redact(text)) == (
        f"x{before}Bearer [secret:auth-header]{before}LAB_TOKEN=[secret:LAB_TOKEN]{before}pg://u:[secret:url-password]@h"
    )
    assert through(text, iter(lambda: 1, 0)) == redact(text)


@pytest.mark.parametrize(
    "start", ["gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "xapp-1-", "xoxa-", "xoxe-", "xoxp-", "xoxr-", "xoxs-"]
)
def test_the_other_tokens_of_github_and_slack(start):
    name = "github-token" if start.startswith("g") else "slack-token"
    assert redact(f"x {start}{made(36)} y") == f"x [secret:{name}] y"


def test_a_temporary_aws_key_and_a_key_with_marks_in_it():
    assert redact("x ASIA" + "ABCDEFGH234567AB y") == "x [secret:aws-access-key] y"
    assert redact(f"x sk-svcacct-{made(12)}-{made(12)}_{made(12)} y") == "x [secret:api-key] y"


def test_header_url_and_assignment():
    assert redact("Authorization: Bearer abcdef0123456789abcdef") == "Authorization: Bearer [secret:auth-header]"
    assert redact("redis://:hunter2x@db") == "redis://:[secret:url-password]@db"
    assert redact("lab_db://u:hunter2x@db") == "lab_db://u:[secret:url-password]@db"
    assert redact("LAB_TOKEN = 'abc123def456ghi'") == "LAB_TOKEN = '[secret:LAB_TOKEN]'"
    assert redact("TOKEN=abc123def456ghi") == "TOKEN=[secret:TOKEN]"
    assert redact("http://me:pa,55@db http://me:12345678,9@db") == (
        "http://me:[secret:url-password]@db http://me:[secret:url-password]@db"
    )
    for text in (
        '{"url":"http://host:8080","mail":"ann@lab.org"}',
        "http://host:8080,ann@lab.org,5",
        "url='http://localhost:8888';owner='ann@lab.org'",
        "http://localhost:8888;ann@lab.org",
        '{url:"http://host",mail:ann@lab.org}',
        "http://a.org,2026-12-31T19:00:05,ann@lab.org",
        "|http://host:8080|ann@lab.org|",
        "http://localhost:8080?email=ann@lab.org",
        "Bearer token",
        "KEY_PATH=/home/me/keys/id1",
        "https://a.b/c:d@e",
        "MAX_TOKENS = 200000",
        "task-" + "a" * 30,
    ):
        assert redact(text) == text


def test_names_of_secrets_in_assignments():
    value = made(20)
    words = (
        "API_KEY",
        "ACCESSKEY",
        "PRIVATE_KEY",
        "SECRET",
        "TOKEN",
        "PASSWORD",
        "PASSWD",
        "PASSPHRASE",
        "CREDENTIALS",
    )
    names = [f"{before}{word}{after}" for word in words for before in ("", "X_", "L4_" * 20) for after in ("", "_2")]
    for name in [*names, "TOKEN_" + "A" * 58]:
        for sign in ("=", ": ", "   ", "\t\t", " = '"):
            text = f"set {name}{sign}{value} now"
            assert redact(text) == f"set {name}{sign}[secret:{name}] now"
            assert through(text, iter(lambda: 1, 0)) == redact(text)
    for text in (f"xTOKEN={value}", f"_TOKEN={value}", f"TOKEN {value}", f"GENE={value}", f"TOKENx={value}"):
        assert redact(text) == text
    assert redact(f"GENE=API_KEY={value}") == "GENE=API_KEY=[secret:API_KEY]"


def test_sequences_and_gene_names_are_untouched():
    text = ">chr1 TP53\n" + "ACGTNACGTTAG" * 5 + "\nBRCA1  TP53  EPAS1 = 0.0123456789012  HIF1A: NA\tHBB\n"
    assert redact(text * 50) == text * 50


@pytest.mark.parametrize("n", [40, 300, 3000])
def test_a_long_value_after_its_name_is_hidden(n):
    for _ in range(20):
        value = base64.b64encode(RNG.randbytes(n)).decode()
        assert redact(f"LAB_TOKEN={value}") == "LAB_TOKEN=[secret:LAB_TOKEN]"


@pytest.mark.parametrize("lead", ["gsk_", "xai-", "csk-", "fw_", "vck_", "tgp_v1_"])
def test_keys_of_the_providers_that_pyptr_ships(lead):
    key = lead + made(43)
    assert redact(f"key: {key}, '{key}'") == "key: [secret:api-key], '[secret:api-key]'"


@pytest.mark.parametrize(
    "name",
    [
        "npm_config_registry_override_url",
        "gsk_compound_screening_results.csv",
        "fw_primer_sequence_length_bp",
        "fw_reads_per_sample_2024.csv",
        "fw_reads_R1_001.fastq.gz",
        "xai-explanations-of-shap-values-2024",
        "fw_2024_reads_per_sample_merged_final",
        "sk-learn-tutorial-notebooks",
        "sk-proj-learn-contrib-examples",
    ],
)
def test_names_that_start_like_a_key_stay(name):
    assert redact(f"open('{name}')") == f"open('{name}')"


def test_a_cut_private_key_is_still_hidden():
    for text in (PEM[:120], json.dumps(PEM[:140])):
        clean = redact("k " + text)
        assert "[secret:private-key]" in clean and PEM[60:80] not in clean
    text = f"{PEM[:140]}\nimportant = 40\nprint('-----END PRIVATE KEY-----')"
    assert redact(text) == "[secret:private-key]\nimportant = 40\nprint('-----END PRIVATE KEY-----')"
    key = PEM.split("\n")[3]
    cut = f"-----BEGIN PRIVATE KEY-----\n{key}\n{key}"
    for text in (json.dumps({"key": cut, "mail": "ann@lab.org", "n": 3}), f"k = {cut!r}\nload('results.csv')\n"):
        assert redact(text) == text.replace(repr(cut)[1:-1], "[secret:private-key]")
    assert redact(f"{cut}\nmail: ann") == "[secret:private-key]\nmail: ann"
    prose = "Files that start with -----BEGIN PRIVATE KEY----- hold a key. Keep them safe."
    assert redact(prose) == prose


FORMS = (
    *("  3 | {}", "(3, '{}')", "['{}']", "3,{}", "web-1  | {}", "{{'{}'}}", "3. {}", "{} 64"),  # print() and logs
    *(" * {}", "% {}", "-- {}", "-{}", "!! {}"),  # comments, and a line that a commit removed
    *("{} read from id.pem", "read {} from file"),
    *("line: {}", "2026-12-31 10:00:00,123 INFO root: {}", "line = '{}'", '{{"line": "{}", "n": 3}}'),
    *("| {} |", "  3 | {}    +", "3 & {} \\\\", "│ 3   ┆ {} │", "3  {}...", "<th>3</th>\n <td>{}</td>"),  # tables
)


def test_a_private_key_is_hidden_with_what_stands_around_its_lines():
    lines = PEM.split("\n")
    calls = [f"f.write({line + chr(10)!r})" for line in lines]
    for text in (
        "key = (" + "\n    ".join(json.dumps(line + "\n") for line in lines) + ")",
        "key = [" + ", ".join(map(repr, lines)) + "]",
        "\n".join(f"b{line!r} + \\" for line in lines),
        "\n".join(f"#> {line}" for line in lines),
        "\n".join(f"    // {line}" for line in lines),
        "\r\n".join(lines),
        " ".join(lines[:1] + lines[3:]),
        json.dumps(json.dumps(PEM)),
        json.dumps("\n".join([lines[0], *["Ab1/cDef2/" * 6] * 3, lines[-1]])).replace("/", "\\/"),  # as pandas does
        "; ".join(calls),
        "\n".join(calls),
        "\n".join(f"{n:6}\t{line}" for n, line in enumerate(lines[3:-1], 2)).join([lines[0] + "\n", "\n" + lines[-1]]),
        "\n".join(f"a-1/key.py-{n}- {line}" for n, line in enumerate([lines[0], *lines[3:]])),
        "<span>&quot;" + '<span class="se">\\n</span>'.join(lines) + "&quot;</span>",
        PEM.replace("RSA PRIVATE KEY", "PGP PRIVATE KEY BLOCK").replace("\n-----END", "\nab12==\n=Ab1c\n-----END"),
        "\n".join(f"{n} {line}" for n, line in enumerate(lines[3:-1], 2)).join([lines[0] + "\n", "\n9 " + lines[-1]]),
        *("\n".join(form.format(line) for line in [lines[0], *lines[3:]]) for form in FORMS),
        str(dict(enumerate([lines[0], *lines[3:]]))),
        json.dumps(dict(enumerate([lines[0], *lines[3:]]))),
        str(list(enumerate([lines[0], *lines[3:]]))),
        str(dict.fromkeys([lines[0], *lines[3:]], 64)),
    ):
        text = f"x\n{text}\nz = 1"
        clean = redact(text)
        assert "[secret:private-key]" in clean and not any(line in clean for line in lines[3:]), text
        assert clean.startswith("x\n") and clean.endswith("\nz = 1")
        assert through(text, iter(lambda: 1, 0)) == clean


@pytest.mark.parametrize(
    "between",
    [
        "important = 40 + 2",
        "characteristically = 40 + 2 + 3",
        "confirmedInfections = 1200",
        f"md5 = '{made(39)}'",
        "Note: the value\nimportant = 40",
        "",
    ],
)
def test_what_is_no_key_stays_between_the_marks_of_one(isolated, between):
    begin, end = "print('-----BEGIN PRIVATE KEY-----')", "print('-----END PRIVATE KEY-----')"
    code = f"x = '-----BEGIN PRIVATE KEY-----'\n{between}\ny = '-----END PRIVATE KEY-----'"
    text = f"# %%\n{begin}\n\n# %%\n{between}\n\n# %%\n{end}\n\n{begin}\n{between}\n{end}\n\n{code}\n{PEM}\n"
    clean = text.replace(PEM, "[secret:private-key]")
    (isolated / "a.py").write_text(text)
    scrub(isolated / "a.py", write=True)
    assert (isolated / "a.py").read_text() == clean == redact(text) == through(text, iter(lambda: 3, 0))


def test_a_long_run_between_the_marks_of_a_key_is_hidden_and_the_words_stay():
    begin, end, mark = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----", "[secret:private-key]"
    far = "word " * 100
    for run in (made(40), made(64), made(38) + "=="):
        for text in (
            f"print('{begin}')\nsha = '{run}'\nn = 40\nprint('{end}')",
            f"line: {begin}\nline: {run}\nline: {run}\nn = 40",  # cut
            f"{begin}\n{run}\n{run}\n[INFO] still there\n{run}\n{end}",
        ):
            hidden = text.replace(f"{begin}\n{run}\n{run}", begin)
            for part in (begin, run, end):
                hidden = hidden.replace(part, mark)
            assert redact(text) == through(text, iter(lambda: 1, 0)) == hidden
        assert redact(f"{begin}\n{far}{run}\n{end}") == f"{mark}\n{far}{mark}\n{mark}"
        text = f"the mark '{begin}' starts one\n{far}{run}"
        assert redact(text) == through(text, iter(lambda: 1, 0)) == text
    path = "/home/ann/Documents/projects/analysis/keys/server"  # as long as a line of a key, and of the same signs
    assert redact(f"{begin!r}; open('{path}.pem')") == f"'{mark}'; open('{mark}.pem')"
    text = json.dumps({"log": f"line: {begin}\nline: {made(64)}\nline: {end}"})
    assert json.loads(redact(text)) == {"log": f"line: {mark}\nline: {mark}\nline: {mark}"}


def test_stream_goes_on_after_the_first_line_of_a_key():
    stream = Redactor()
    assert stream.feed("-----BEGIN PRIVATE KEY----- is how a key starts. ").endswith("starts. ")


def test_hostile_text_takes_linear_time():
    head = "-----BEGIN PRIVATE KEY-----"
    for text in (
        head * 1000,
        head + "Abc: " * 5000,
        head + "Abc: x\n" * 9000,
        head + "\\" * 60000,
        head + "\\" * 250000 + "-----END PRIVATE KEY-----",
        head + "\n" * 60000,
        head + ("a" * 20 + "\n") * 5000,
        head + ("a" * 9 + " ") * 9000,
        head + "<a " * 9000,
        head + "Ab-" * 30000,
        (head + ("a" * 39 + " ") * 10) * 500,
        head + "-" * 60000,
        "KEY" * 15000,
        "a." * 25000,
        "Bearer " * 7000,
        "x://" * 10000,
        "A_TOKEN_" * 9000,
        "TOKEN=/" * 15000,
    ):
        began = time.process_time()
        redact(text)
        stream = Redactor()
        stream.feed(text)
        stream.flush()
        assert time.process_time() - began < 2


def test_ordinary_text_is_untouched():
    text = "df['key'] = df.a / 3  # https://example.org/x?y=1\n" * 20 + "数据 déjà vu"
    assert redact(text) == text
    assert redact("") == ""


# ---------------------------------------------------------------- stream


def through(text: str, sizes) -> str:
    stream, out, at = Redactor(), [], 0
    while at < len(text):
        n = next(sizes)
        out.append(stream.feed(text[at : at + n]))
        at += n
    return "".join(out) + stream.flush()


SPACED = "my secret pass phrase"


@pytest.mark.parametrize(
    "secret",
    [
        SECRET,
        SPACED,
        "geheim-ключ-пароль",
        *KEYS.values(),
        "Bearer abcdef0123456789abcdef",
        "LAB_TOKEN = abc123def456ghi",
        "a://b:hunter2x@c",
        "pg://u:päßwört@host/db",
        "pg://jürgen:hunter2x@host/db",
        f"{SPACED}Bearer {KEYS['anthropic-key']}",
    ],
    ids=lambda s: s[:12],
)
def test_stream_gives_what_redact_gives_however_it_is_split(secret):
    register_secret("LAB", SECRET)
    register_secret("PHRASE", SPACED)
    register_secret("OTHER", "geheim-ключ-пароль")
    text = f"The value is {secret} and\nmy secretary said my {secret}\nTHE END IS 数据{secret} here"
    whole = redact(text)
    assert secret not in whole
    assert through(text, iter(lambda: 1, 0)) == whole
    for seed in range(30):
        rng = random.Random(seed)
        assert through(text, iter(lambda rng=rng: rng.randint(1, 25), 0)) == whole


def test_stream_shows_ordinary_words_at_once():
    stream = Redactor()
    assert stream.feed("Fitting the model ") == "Fitting the model "
    assert stream.feed("now") == ""
    assert stream.feed(" 数据分析完成") == "now 数据分析完成"
    assert stream.flush() == ""


def test_stream_shows_text_in_any_script_after_an_address():
    text = "见 https://example.org。" + "数据分析完成" * 100
    stream = Redactor()
    assert len(stream.feed(text)) > 100
    assert through(text, iter(lambda: 7, 0)) == text


def test_stream_hides_a_value_that_the_running_code_has_just_put_into_the_environment(monkeypatch):
    stream = Redactor()
    monkeypatch.setenv("LAB_API_KEY", "plain-words-here")
    assert stream.feed("it is plain-words-here now ") + stream.flush() == "it is [secret:LAB_API_KEY] now "


def test_stream_waits_for_the_longer_of_two_values():
    register_secret("SHORT", "abcdefgh")
    register_secret("LONG", "abcdefgh ijklmnop")
    register_secret("OTHER", "efgh ijkl zz")
    for text in ("x abcdefgh ijklmnop y", "x abcdefgh ijkl zz y", "x abcdefgh y"):
        assert through(text, iter(lambda: 1, 0)) == redact(text)


def test_stream_hides_what_touches_a_value_at_the_end():
    """The backslash at its end also begins another spelling, so the value waits until the end."""
    register_secret("LAB", SECRET)
    text = f"Bearer hunter2x9{SECRET}"
    assert redact(text) == through(text, iter(lambda: 5, 0)) == "Bearer [secret:auth-header]"


def test_stream_hides_a_value_cut_off_at_the_end():
    register_secret("LAB", "abcdefghij-klmnop")
    stream = Redactor()
    shown = stream.feed("key: abcdefghij-kl") + stream.flush()
    assert shown == "key: [secret:LAB]"


def test_stream_leaves_out_what_it_cannot_decide():
    stream = Redactor()
    shown = "".join(stream.feed("x" * 1000) for _ in range(9)) + stream.feed("yz done ") + stream.flush()
    assert shown == "[...] done "
    for mark in ("", "'"):
        stream = Redactor()
        parts = [
            f"see {mark}-----BEGIN PRIVATE KEY-----\n",
            *[made(70) + "\n" for _ in range(100)],
            "-----END PRI",
            "VATE KEY-----",
            " ok ",
        ]
        assert "".join(map(stream.feed, parts)) + stream.flush() == "see [...] ok "


# ---------------------------------------------------------------- names, files, children


def test_secret_names():
    for name in (
        "OPENAI_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "GITHUB_PAT",
        "MY_KEY",
        "DB_PASSWORD",
        "jev-api_key",
        "DB_PASS",
        "SMTP_PASS",
        "MYSQL_PWD",
        "AWS_CREDS",
        "Authorization",
        "Proxy-Authorization",
        "X-Api-Key",
    ):
        assert is_secret_name(name), name
    for name in (
        "PATH",
        "TOKEN_FILE",
        "SECRET_ID",
        "MONKEY",
        "SSH_AUTH_SOCK",
        "TOKENIZERS_PARALLELISM",
        "API_KEY_PATH",
        "PWD",
        "OLDPWD",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "XAUTHORITY",
        "NO_AUTH",
        "OAUTH",
        "bypass",
        "compass",
    ):
        assert not is_secret_name(name), name


def test_only_a_text_is_a_secret_by_its_name():
    assert secret_text("api_key", "x") and secret_text("password", b"x")
    assert not secret_text("tokens", [1, 2]) and not secret_text("notes", "x")


def test_scrub_reports_then_writes(isolated):
    register_secret("LAB", SECRET)
    folder = isolated / "out"
    (folder / ".git").mkdir(parents=True)
    note = folder / "a.jsonl"
    note.write_bytes(json.dumps({"x": SECRET, "y": SECRET}).encode() + b"\r\n")
    note.chmod(0o640)
    (folder / "b.bin").write_bytes(b"\xff\x00" + SECRET.encode())
    for kept in (".env", ".git/config", "auth.json"):
        (folder / kept).write_text(SECRET)
    before = note.read_bytes()
    assert scrub(folder) == [f"{note}: LAB (2)"]
    assert note.read_bytes() == before
    assert scrub(folder, write=True) == [f"{note}: LAB (2)"]
    assert note.read_bytes() == b'{"x": "[secret:LAB]", "y": "[secret:LAB]"}\r\n'
    if os.name == "posix":
        assert note.stat().st_mode & 0o777 == 0o640
    assert scrub(str(note)) == []
    assert (folder / ".env").read_text() == SECRET
    with pytest.raises(ConfigError, match="does not exist"):
        scrub(folder / "none")


def entries(texts, path, **how):
    """A file with one JSON entry for each text."""
    path.write_bytes(b"".join(json.dumps({"code": t, "status": "ok"}, **how).encode() + b"\n" for t in texts))
    return path


@pytest.mark.parametrize(
    "texts",
    [
        ["print('-----BEGIN PRIVATE KEY-----')", "an answer", "print('-----END PRIVATE KEY-----')"],
        ["owner='ann@lab.org'; url='http://localhost:8888'", "mail bob@lab.org"],
    ],
)
def test_scrub_takes_no_secret_from_two_entries(isolated, texts):
    texts = [*texts, f"uses {SECRET}"]
    register_secret("LAB", SECRET)
    lines = entries(texts, isolated / "a.jsonl", separators=(",", ":"))
    book = isolated / "a.ipynb"
    book.write_text(json.dumps({"cells": [{"source": [text], "id": str(n)} for n, text in enumerate(texts)]}, indent=1))
    kept = lines.read_bytes().splitlines()[:-1]
    assert scrub(isolated, write=True) == [f"{book}: LAB (1)", f"{lines}: LAB (1)"]
    assert lines.read_bytes().splitlines()[:-1] == kept
    assert json.loads(lines.read_bytes().splitlines()[-1]) == {"code": "uses [secret:LAB]", "status": "ok"}
    cells = json.loads(book.read_text())["cells"]
    assert [cell["source"] for cell in cells] == [[text] for text in [*texts[:-1], "uses [secret:LAB]"]]


def test_scrub_changes_nothing_else_in_a_json_file(isolated):
    register_secret("LAB", SECRET)
    pem = PEM.splitlines(keepends=True)
    file = isolated / "a.ipynb"
    before = {
        "text": ["see\n", *pem[:-1], f"{pem[-1]} and\n", "é\u2028 \ud800"],
        SECRET: 1.10,
        "a": ["b\nc", SECRET],
        "n": [[], "x"],
    }
    raw = json.dumps(before, indent=1).replace("1.1", "1.10")
    file.write_text(raw)
    scrub(file, write=True)
    after = json.loads(file.read_text())
    assert "".join(after["text"]) == "see\n[secret:private-key] and\né\u2028 \ud800"
    assert after["a"] == ["b\nc", "[secret:LAB]"] and after["[secret:LAB]"] == 1.1 and after["n"] == [[], "x"]
    assert '": 1.10,\n "a": [\n  "b\\nc",\n' in file.read_text()


def test_scrub_of_a_damaged_line_and_of_plain_text(isolated):
    register_secret("LAB", SECRET)
    file = entries(["é\u2028x", SECRET], isolated / "a.jsonl", ensure_ascii=False)
    with file.open("ab") as out:
        out.write(b'{"code": "s3cr3t/value+\\"1234')
    first = file.read_bytes().split(b"\n")[0]
    scrub(file, write=True)
    assert file.read_bytes().split(b"\n")[0] == first and len(file.read_bytes().split(b"\n")) == 3
    register_secret("PIN", "918273645546")
    (isolated / "pin.txt").write_text("918273645546")
    assert scrub(isolated / "pin.txt") == [f"{isolated / 'pin.txt'}: PIN (1)"]
    (isolated / "a.txt").write_text(f"{PEM}\n[1")
    scrub(isolated / "a.txt", write=True)
    assert (isolated / "a.txt").read_text() == "[secret:private-key]\n[1"


def test_scrub_leaves_the_undo_copies_alone(isolated):
    """They are the person's own files. A rewind would bring back what scrub() wrote."""
    from pyptr import peter

    old, gone = isolated / "conf.yml", isolated / "old.csv"
    old.write_text(f"token: {SECRET}\n")
    gone.write_text(f"1,{SECRET}\n")
    script = [code("import os; open('conf.yml', 'w').write('x'); os.remove('old.csv')"), "Done."]
    session = peter("Go", model=fake(script), ns={}, mode="auto", quiet=True)
    assert old.read_text() == "x" and not gone.exists()
    register_secret("LAB", SECRET)
    told = [line for line in scrub(write=True) if "undo" in line]
    assert len(told) == 2 and all(
        line.endswith(": LAB (1) (an undo copy of your file, left as it is)") for line in told
    )
    session.rewind()
    assert old.read_text() == f"token: {SECRET}\n" and gone.read_text() == f"1,{SECRET}\n"


def test_scrub_leaves_the_undo_copies_of_a_temporary_folder_alone(isolated, monkeypatch):
    """In the home directory the sessions lie in no folder with the name `sessions`."""
    from pyptr import peter

    monkeypatch.setattr(_config, "project_dir", lambda create=False: None)
    old = isolated / "conf.yml"
    old.write_text(f"token: {SECRET}\n")
    session = peter(
        "Go", model=fake([code("open('conf.yml', 'w').write('x')"), "Done."]), ns={}, mode="auto", quiet=True
    )
    assert session.file.parent.name != "sessions"
    register_secret("LAB", SECRET)
    assert [line.endswith("left as it is)") for line in scrub(write=True) if "undo" in line] == [True]
    session.rewind()
    assert old.read_text() == f"token: {SECRET}\n"


def test_scrub_works_in_code_of_the_agent(isolated):
    from pyptr import peter

    register_secret("LAB", SECRET)
    (isolated / "a.txt").write_text(SECRET)
    script = [code("import pyptr; pyptr.scrub('a.txt', write=True)"), "Done."]
    peter("Go", model=fake(script), ns={}, mode="auto", quiet=True)
    assert (isolated / "a.txt").read_text() == "[secret:LAB]"


def test_scrub_loses_nothing_that_is_written_meanwhile(isolated):
    register_secret("LAB", SECRET)
    file = entries([SECRET], isolated / "a.jsonl")
    thread = threading.Thread(target=scrub, args=(file,), kwargs={"write": True})
    with _notebook._alone(file):  # as a session that adds an entry
        thread.start()
        thread.join(0.2)
        with file.open("a") as out:
            out.write('{"code": "new"}\n')
    thread.join()
    assert [json.loads(line)["code"] for line in file.read_text().splitlines()] == ["[secret:LAB]", "new"]


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file modes")
def test_scrub_of_what_cannot_be_read(isolated):
    """A closed place inside is passed over; asked for one, an empty answer would say that it holds no secret."""
    register_secret("LAB", SECRET)
    folder = isolated / "out"
    closed = folder / "a"
    closed.mkdir(parents=True)
    (closed / "in.txt").write_text(SECRET)
    (folder / "b.txt").write_text(SECRET)
    (folder / "link").symlink_to(closed / "in.txt")
    closed.chmod(0o400)
    try:
        assert scrub(folder) == [f"{folder / 'b.txt'}: LAB (1)"]
        for path in (closed / "in.txt", closed / "none" / "x"):
            with pytest.raises(ConfigError, match="cannot be read"):
                scrub(path)
        closed.chmod(0)
        with pytest.raises(ConfigError, match="cannot be read"):
            scrub(closed)
    finally:
        closed.chmod(0o700)


def test_scrub_without_a_path_looks_at_what_pyptr_keeps(isolated, monkeypatch):
    assert scrub() == [] and not (isolated / ".pyptr").exists()
    register_secret("LAB", SECRET)
    (isolated / "mine.txt").write_text(SECRET)
    note = isolated / ".pyptr" / "cache" / "a.txt"
    note.parent.mkdir(parents=True)
    note.write_text(SECRET)
    assert [line.rpartition("/")[2] for line in scrub()] == ["a.txt: LAB (1)"]
    scrub(write=True)
    assert note.read_text() == "[secret:LAB]" and (isolated / "mine.txt").read_text() == SECRET
    servers = isolated / ".pyptr" / "mcp.json"  # the person's own file: cleaned, it would not work any more
    servers.write_text(SECRET)
    assert scrub(write=True) == [] and servers.read_text() == SECRET
    monkeypatch.chdir(isolated.parent / "home")
    assert scrub() == []


def test_scrub_cleans_the_file_of_record_that_is_in_use(isolated, monkeypatch):
    import pyptr
    from pyptr import peter

    history = _config.home() / "history"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text("late-key-0123456789")
    book = isolated / "chosen.ipynb"
    pyptr.record(book)
    try:
        session = peter("Use late-key-0123456789 there", model=fake(["ok", "again"]), ns={}, quiet=True)
        assert "late-key" in book.read_text()
        monkeypatch.setenv("NEW_API_KEY", "late-key-0123456789")
        with pytest.warns(UserWarning, match=r"clean the session files and the file of pyptr\.record\(\)"):
            told = scrub(write=True)
        assert [line for line in told if "chosen.ipynb: NEW_API_KEY" in line]
        session("Go on")
        assert "Go on" in book.read_text() and "late-key" not in book.read_text() and scrub() == []
    finally:
        pyptr.record(False)
    assert history.read_text() == "late-key-0123456789"


def test_scrub_tells_once_of_a_recording_among_the_sessions(isolated):
    import pyptr
    from pyptr import peter

    book = _config.sessions_dir() / "chosen.ipynb"
    pyptr.record(book)
    try:
        peter(f"Use {SECRET}", model=fake(["ok"]), ns={}, quiet=True)
        with pytest.warns(UserWarning, match="already in session"):
            register_secret("LAB", SECRET)
        told = scrub()
        assert [line for line in told if "chosen" in line] == [f"{book}: LAB (2)"] and len(told) == 3
    finally:
        pyptr.record(False)


def test_scrub_knows_a_value_that_was_just_put_into_the_environment(isolated, monkeypatch):
    (isolated / "a.txt").write_text("plain-words-here")
    monkeypatch.setenv("LAB_API_KEY", "plain-words-here")
    assert scrub(isolated / "a.txt") == [f"{isolated / 'a.txt'}: LAB_API_KEY (1)"]


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_scrub_of_links(isolated):
    register_secret("LAB", SECRET)
    (isolated / "a.txt").write_text(SECRET)
    (isolated / "out").mkdir()
    link = isolated / "out" / "link.txt"
    link.symlink_to(isolated / "a.txt")
    assert scrub(isolated / "out", write=True) == []
    assert scrub(link, write=True) == [f"{link}: LAB (1)"]
    assert link.is_symlink() and (isolated / "a.txt").read_text() == "[secret:LAB]"


def test_registering_while_redacting():
    def add(i):
        for j in range(20):
            register_secret(f"K{i}", f"value-{i}-{j:04}")

    threads = [threading.Thread(target=add, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        redact("value-0-0001 " * 10)
    assert all(redact(f"value-{i}-{j:04}") == f"[secret:K{i}]" for i in range(4) for j in range(20))


def test_child_environment(monkeypatch):
    monkeypatch.setenv("MAX_TOKENS", "4096")
    monkeypatch.setenv("OPENAI_API_KEY", "abcdef-123456")
    monkeypatch.setenv("FOO", "x abcdef-123456")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:hunter2x@db/x")
    monkeypatch.setenv("HTTPS_PROXY", "http://me:pr0xypass@proxy:80")
    monkeypatch.setenv("PYTHONSTARTUP", "x.py")
    monkeypatch.setenv("PLAIN", "yes")
    env = child_env()
    assert not {"OPENAI_API_KEY", "FOO", "DATABASE_URL", "PYTHONSTARTUP"} & env.keys()
    assert (
        env["PLAIN"] == "yes"
        and env["MAX_TOKENS"] == "4096"
        and env["PATH"] == os.environ["PATH"]
        and env["TERM"] == "dumb"
    )
    assert env["HTTPS_PROXY"] == "http://me:pr0xypass@proxy:80"
    env = child_env({"TERM": "xterm", "NEW": "1"}, keep=["OPENAI_API_KEY"])
    assert env["OPENAI_API_KEY"] == "abcdef-123456" and env["TERM"] == "xterm" and env["NEW"] == "1"


def test_a_child_that_reads_the_known_values_hides_them_too():
    values = {"LAB": SECRET, "PHRASE": SPACED, "OTHER": "geheim-ключ-пароль"}
    for name, value in values.items():
        register_secret(name, value)
    code = "import sys\nfrom pyptr import _redact\n_redact.from_parent(sys.stdin.buffer.read())\n"
    code += f"print(ascii(_redact.redact({list(values.values())!r})), sys.stdin.read())"
    done = subprocess.run([sys.executable, "-c", code], input=for_child(), capture_output=True, check=True)
    assert done.stdout.decode().strip() == str([f"[secret:{name}]" for name in values])
    from_parent(b"")


def test_scrub_knows_the_stored_keys_that_were_not_used(isolated):
    code = "import sys, pyptr\nprint(pyptr.scrub('note.txt'))"
    record = {"lab": {"type": "api_key", "key": "zq-9f8e7d6c5b4a3928"}}
    _config.write_file(_config.home() / "auth.json", json.dumps(record), private=True)
    (isolated / "note.txt").write_text("The key is zq-9f8e7d6c5b4a3928.")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "['note.txt: lab_key (1)']"


def test_a_key_that_another_process_stored_is_known(isolated, monkeypatch):
    """Without a use of it, and without a question of the system's keyring."""
    from pyptr import _auth, peter

    monkeypatch.setattr(_auth, "_keyring", lambda: pytest.fail("asked the keyring"))
    key = "zq" + made(24)
    kept = {"type": "api_key", "keyring": {"service": "pyptr", "username": "other"}}
    assert redact(key) == key
    record = {"lab": {"type": "api_key", "key": key}, "other": kept}
    _config.write_file(_config.home() / "auth.json", json.dumps(record), private=True)
    (isolated / "notes.txt").write_text(f"The key is {key}.")
    model = fake([code("print(open('notes.txt').read())"), "Done."])
    session = peter("Look", model=model, ns={}, mode="auto", quiet=True)
    files = session.file.read_text() + session.notebook.read_text()
    assert key not in files + "".join(map(str, model.requests))
    assert files.count("The key is [secret:lab_key].") >= 2
