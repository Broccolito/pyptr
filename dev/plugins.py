"""Prepare the plugins for other agents: `uv run dev/plugins.py`.

It writes the package's version into the manifests under plugins/ and the two marketplace files that Claude Code and
Codex read at the root of the repository, and builds the Biorouter extension dist/pyptr.brxt. dist/SHA256SUMS then has
the checksums of the extension and of the wheel and the sdist that `uv build` has put there.
`--check` only tells whether a file is out of date; `--out` names another folder than dist/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "pyptr"
CLAUDE = {
    "name": "pyptr",
    "owner": {"name": "Wanjun Gu"},
    "description": "pyptr, a coding agent inside your Python session, and its plugin for other agents.",
    "plugins": [
        {"name": "pyptr", "source": "./plugins/pyptr", "description": "Work in the user's live Python session."}
    ],
}
CODEX = {
    "name": "pyptr",
    "interface": {"displayName": "pyptr"},
    "plugins": [
        {
            "name": "pyptr",
            "source": {"source": "local", "path": "./plugins/pyptr"},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
            "category": "Data & Analytics",
        }
    ],
}


def project() -> str:
    """The pyproject.toml of the package."""
    return (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def texts() -> dict[Path, str]:
    """What the generated files have to contain."""
    version = tomllib.loads(project())["project"]["version"]
    found = {
        ROOT / ".claude-plugin" / "marketplace.json": json.dumps(CLAUDE, indent=2) + "\n",
        ROOT / ".agents" / "plugins" / "marketplace.json": json.dumps(CODEX, indent=2) + "\n",
    }
    for name in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "manifest.json", "server.json"):
        text = (PLUGIN / name).read_text(encoding="utf-8")
        found[PLUGIN / name] = re.sub(r'("version": "|"pyptr@)[^"]+', rf"\g<1>{version}", text)
    return found


def bundle() -> dict[str, bytes]:
    """The files of the extension. Biorouter runs `uv run --directory <extension> pyptr`, without arguments."""
    text = re.sub(r'^pyptr = ".+"$', 'pyptr = "pyptr._mcp.bridge:main"', project(), flags=re.M)
    text = re.sub(r"^\[dependency-groups\]\n.*?(?=^\[)", "", text, flags=re.M | re.S)
    paths = [ROOT / "LICENSE", ROOT / "NOTICE", ROOT / "README.md", *(ROOT / "src").rglob("*")]
    files = {path.relative_to(ROOT).as_posix(): path for path in paths if path.is_file() and path.name[:1] != "."}
    files |= {name: PLUGIN / name for name in ("manifest.json", "skills/pyptr-live-python/SKILL.md")}
    kept = {name: path.read_bytes() for name, path in files.items() if "/__pycache__/" not in name}
    return kept | {"pyproject.toml": text.encode()}


def build(out: Path) -> Path:
    """Write the bundle, with the same bytes for the same files."""
    out.mkdir(parents=True, exist_ok=True)
    target = out / "pyptr.brxt"
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in sorted(bundle().items()):
            entry = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            entry.create_system, entry.external_attr = 3, 0o100644 << 16
            archive.writestr(entry, data, zipfile.ZIP_DEFLATED, 9)
    sums = (f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in sorted(out.glob("pyptr*")))
    (out / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="change nothing; fail when a file is out of date")
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="the folder of the bundle")
    given = parser.parse_args()
    old = {
        path: text for path, text in texts().items() if not path.exists() or path.read_text(encoding="utf-8") != text
    }
    if given.check:
        if old:
            raise SystemExit("Out of date: " + ", ".join(str(path.relative_to(ROOT)) for path in old))
        return
    for path, text in old.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"Wrote {path.relative_to(ROOT)}")
    print(f"Built {build(given.out)}")


if __name__ == "__main__":
    main()
