"""The documentation figures: valid, standalone, in the palette, and written from dev/figures.py."""

from __future__ import annotations

import ast
import re
import runpy
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from pyptr import _config, _system1
from pyptr._providers.fake import fake

ROOT = Path(__file__).parent.parent
FOLDER = ROOT / "docs" / "assets" / "figures"
NAMES = [
    "point-live",
    "point-agents",
    "point-record",
    "point-coach",
    "pipe-fork",
    "decision-threshold",
    "settings-layers",
    "mcp-two-ways",
    "app-versions",
    "coach-loop",
    "one-turn",
    "growing-prompt",
    "permission-order",
]
LIGHT = {"--ink": "#1c1e22", "--bg": "#fff", "--s1": "#d9a53a", "--s2": "#4f81b6"}  # contract R21
DARK = {"--ink": "#efede7", "--bg": "#1c1e22", "--s1": "#e0b04a", "--s2": "#6a9bd0"}
SVG = "{http://www.w3.org/2000/svg}"

files = runpy.run_path(str(ROOT / "dev" / "figures.py"))["files"]


def colours(rule: str) -> dict[str, str]:
    return dict(re.findall(r"(--\w+):(#\w+)", rule))


def test_folder_is_what_the_script_writes() -> None:
    assert {path.name: path.read_text(encoding="utf-8") for path in FOLDER.glob("[!.]*")} == files()
    assert set(files()) == {"README.md", *(f"{name}.svg" for name in NAMES)}


def test_readme_has_one_line_per_figure() -> None:
    rows = [row.split(" | ") for row in files()["README.md"].splitlines() if row.startswith("| `")]
    assert [row[0] for row in rows] == [f"| `{name}.svg`" for name in NAMES]
    assert all(len(row) == 3 and all(len(cell) > 20 for cell in row[1:]) for row in rows)


@pytest.mark.parametrize("name", NAMES)
def test_figure(name: str) -> None:
    text = (FOLDER / f"{name}.svg").read_text(encoding="utf-8")
    root = ET.fromstring(text)
    assert root.tag == f"{SVG}svg"
    assert root.findtext(f"{SVG}title") and root.findtext(f"{SVG}desc")

    style = root.findtext(f"{SVG}style") or ""
    assert colours(style.split("}")[0]) == LIGHT
    assert root.get("id") == "dark"
    assert colours(style.split(":target{")[1].split("}")[0]) == DARK
    assert "@media (prefers-reduced-motion:reduce){*{animation:none!important}}" in style
    assert set(re.findall(r"#[0-9a-f]{3,8}\b", text)) <= {*LIGHT.values(), *DARK.values()}
    assert set(re.findall(r"(?:fill|stroke):([^;}]+)", style)) == {"none", *(f"var({key})" for key in LIGHT)}
    assert not any({"fill", "stroke", "style", "href"} & set(element.attrib) for element in root.iter())

    assert set(re.findall(r"url\(([^)]*)\)", text)) == {"#h"}
    assert "@import" not in style and "@font-face" not in style
    assert {element.tag.removeprefix(SVG) for element in root.iter()}.isdisjoint({"image", "script", "use", "a"})

    defined = set(re.findall(r"\.([a-z]\w*)", re.sub(r'"[^"]*"', "", style)))
    used = {word for element in root.iter() for word in element.get("class", "").split()}
    assert used <= defined


@pytest.mark.parametrize("name", NAMES)
def test_drawing_stays_inside_its_frame(name: str) -> None:
    root = ET.fromstring((FOLDER / f"{name}.svg").read_text(encoding="utf-8"))
    left, top, width, height = map(float, root.attrib["viewBox"].split())
    assert float(root.attrib["width"]) == pytest.approx(1.8 * width)
    assert float(root.attrib["height"]) == pytest.approx(1.8 * height)
    for text in root.iter(f"{SVG}text"):
        if {"n", "t"} & set(text.get("class", "").split()):
            long = 0.42 * 8 * len(text.text or "")  # a low estimate: the width of a sans font depends on the letters
        else:
            long = 0.602 * 8 * len(text.text or "")
        start = float(text.attrib["x"]) - long * {"middle": 0.5, "end": 1}.get(text.get("text-anchor", ""), 0)
        assert start >= left - 0.1 and start + long <= left + width + 0.1, text.text
        assert top + 6 <= float(text.attrib["y"]) <= top + height - 2, text.text


def words(name: str) -> dict[str, list[tuple[float, float]]]:
    """The places of every text of a figure."""
    found: dict[str, list[tuple[float, float]]] = {}
    for text in ET.fromstring(files()[f"{name}.svg"]).iter(f"{SVG}text"):
        found.setdefault(text.text or "", []).append((float(text.attrib["x"]), float(text.attrib["y"])))
    return found


@pytest.mark.parametrize("name", NAMES)
def test_steps_follow_each_other(name: str) -> None:
    root = ET.fromstring(files()[f"{name}.svg"])
    steps = {word for element in root.iter() for word in element.get("class", "").split() if re.fullmatch(r"a\d", word)}
    assert steps == {f"a{step}" for step in range(1, len(steps) + 1)}
    parents = {child: parent for parent in root.iter() for child in parent}
    for element in root.iter():  # an arrow head shows with its line, and no step hides inside another
        if element.get("marker-end"):
            assert element.get("pathLength") == "1" and re.search(r"\ba\d", element.attrib["class"])
        if re.search(r"\ba\d", element.get("class", "")):
            assert not re.search(r"\ba\d", parents[element].get("class", ""))


@pytest.mark.parametrize("name", NAMES)
def test_code_in_a_figure_is_python(name: str) -> None:
    root = ET.fromstring(files()[f"{name}.svg"])
    for text in root.iter(f"{SVG}text"):
        if not {"n", "t"} & set(text.get("class", "").split()) and re.search(r"[(=|]", text.text or ""):
            ast.parse(text.text or "")


def test_settings_figure_matches_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_config, "_session", {})
    at = words("settings-layers")
    layers = ("this call uses", "call argument", "Python session", "project file", "user file", "defaults")
    rows = {at[layer][0][1]: layer for layer in layers}
    columns = {at[key][0][0]: key for key in ("model", "mode", "max_turns")}
    shown = {
        (rows[y], columns[x]): text for text, places in at.items() for x, y in places if x in columns and y in rows
    }

    assert shown["defaults", "mode"] == _config.DEFAULTS["mode"]
    assert shown["defaults", "max_turns"] == str(_config.DEFAULTS["max_turns"])
    _config.config(scope="user", model=shown["user file", "model"])
    with pytest.warns(UserWarning, match="stricter"):
        _config.config(scope="project", mode=shown["project file", "mode"])
    _config.config(model=shown["Python session", "model"])
    with _config.override(max_turns=int(shown["call argument", "max_turns"])):
        for key in columns.values():
            assert str(_config.get(key)) == shown["this call uses", key]


def test_threshold_figure_matches_the_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_system1.cache, "_memory", {})
    at = words("decision-threshold")
    left, right = at["0"][0][0], at["1"][0][0]
    inputs = {name: (at[name][0][0] - left) / (right - left) for name in ("cohort", "pilot", "trial")}
    model = fake(lambda state, question: inputs[state["input"]], kind="decision")

    def row(y: float, sure: float | None) -> None:
        options = dict.fromkeys(("choices", "levels", "threshold", "uncertain", "returns", "session"))
        answers = _system1.decide("Is it an RCT?", (list(inputs),), {}, model=model, min_confidence=sure, **options)
        for name, answer in zip(inputs, answers, strict=True):
            shown = [text for text, places in at.items() if (at[name][0][0], y) in places]
            assert shown == [repr(answer).partition(" (")[0]]

    row(60, None)
    row(101, 0.8)
    band = 'd="M{0:.1f} 79V87M{0:.1f} 83H{1:.1f}M{1:.1f} 79V87"'
    assert band.format(*(left + p * (right - left) for p in (0.1, 0.9))) in files()["decision-threshold.svg"]
