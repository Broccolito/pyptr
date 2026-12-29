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

from pyptr import _config, _redact
from pyptr._errors import ConfigError
from pyptr._redact import Redactor, child_env, is_secret_name, redact, register_secret, scrub

SECRET = 's3cr3t/value+"123456\\'
RNG = random.Random(1)


def made(n: int) -> str:
    """A key body made at run time, so that no scanner takes this file for a leak."""
    return "a1" + "".join(RNG.choices(string.ascii_letters + string.digits, k=n - 2))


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


def test_texts_inside_containers():
    register_secret("LAB", SECRET)
    pair = namedtuple("pair", "a b")
    given = {"a": [SECRET, 1, None], SECRET: (SECRET, {"x"}), "pair": pair(SECRET, 2.5), "left": defaultdict(list)}
    mark = "[secret:LAB]"
    assert redact(given) == {"a": [mark, 1, None], mark: (mark, {"x"}), "pair": pair(mark, 2.5), "left": {}}
    assert given["a"][0] == SECRET and redact(5) == 5 and redact("") == "" and redact(None) is None


def test_a_key_that_a_session_has_seen_already(monkeypatch):
    import pyptr
    from pyptr import peter

    session = peter("Use late-key-0123456789 there", model=pyptr.fake("ok"), ns={})
    with pytest.warns(UserWarning, match="Replace that key") as caught:
        monkeypatch.setenv("NEW_API_KEY", "late-key-0123456789")
        redact("x")
    text = str(caught[0].message)
    assert "NEW_API_KEY" in text and session.id in text and "late-key" not in text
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


def test_header_url_and_assignment():
    assert redact("Authorization: Bearer abcdef0123456789abcdef") == "Authorization: Bearer [secret:auth-header]"
    assert redact("redis://:hunter2x@db") == "redis://:[secret:url-password]@db"
    assert redact("lab_db://u:hunter2x@db") == "lab_db://u:[secret:url-password]@db"
    assert redact("LAB_TOKEN = 'abc123def456ghi'") == "LAB_TOKEN = '[secret:LAB_TOKEN]'"
    assert redact("TOKEN=abc123def456ghi") == "TOKEN=[secret:TOKEN]"
    for text in (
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


def test_a_cut_private_key_is_still_hidden():
    for text in (PEM[:120], json.dumps(PEM[:140])):
        clean = redact("k " + text)
        assert "[secret:private-key]" in clean and PEM[60:80] not in clean
    prose = "Files that start with -----BEGIN PRIVATE KEY----- hold a key. Keep them safe."
    assert redact(prose) == prose


def test_hostile_text_takes_linear_time():
    head = "-----BEGIN PRIVATE KEY-----"
    for text in (
        head * 1000,
        head + "Abc: " * 5000,
        "KEY" * 15000,
        "a." * 25000,
        "Bearer " * 7000,
        "x://" * 10000,
        "A_TOKEN_" * 9000,
    ):
        began = time.perf_counter()
        redact(text)
        stream = Redactor()
        stream.feed(text)
        stream.flush()
        assert time.perf_counter() - began < 2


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


def test_stream_hides_a_value_cut_off_at_the_end():
    register_secret("LAB", "abcdefghij-klmnop")
    stream = Redactor()
    shown = stream.feed("key: abcdefghij-kl") + stream.flush()
    assert shown == "key: [secret:LAB]"


def test_stream_leaves_out_what_it_cannot_decide():
    stream = Redactor()
    shown = "".join(stream.feed("x" * 1000) for _ in range(9)) + stream.feed("yz done ") + stream.flush()
    assert shown == "[...] done "
    stream = Redactor()
    parts = [
        "see -----BEGIN PRIVATE KEY-----\n",
        *[made(70) + "\n" for _ in range(100)],
        "-----END PRI",
        "VATE KEY-----",
        " ok ",
    ]
    assert "".join(map(stream.feed, parts)) + stream.flush() == "see [...] ok "


# ---------------------------------------------------------------- names, files, children


def test_secret_names():
    for name in ("OPENAI_API_KEY", "AWS_ACCESS_KEY_ID", "GITHUB_PAT", "MY_KEY", "DB_PASSWORD", "jev-api_key"):
        assert is_secret_name(name), name
    for name in (
        "PATH",
        "TOKEN_FILE",
        "SECRET_ID",
        "MONKEY",
        "SSH_AUTH_SOCK",
        "TOKENIZERS_PARALLELISM",
        "API_KEY_PATH",
    ):
        assert not is_secret_name(name), name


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


def test_scrub_knows_the_stored_keys_that_were_not_used(isolated):
    code = "import sys, pyptr\nprint(pyptr.scrub('note.txt'))"
    record = {"lab": {"type": "api_key", "key": "zq-9f8e7d6c5b4a3928"}}
    _config.write_file(_config.home() / "auth.json", json.dumps(record), private=True)
    (isolated / "note.txt").write_text("The key is zq-9f8e7d6c5b4a3928.")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "['note.txt: lab_key (1)']"
