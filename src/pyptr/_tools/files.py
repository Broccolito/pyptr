"""Read, edit and write files. Pure functions: the gate, undo and the recording belong to the caller."""

from __future__ import annotations

import difflib
import errno
import importlib.util
import json
import os
import re
import stat
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from contextlib import suppress
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import unquote

from pyptr import _text
from pyptr._tools.output import clean
from pyptr._types import Image, Text, ToolResult

MAX_LINES = 2000
MAX_BYTES = 51200
MAX_TOKENS = 12000
MAX_IMAGE_SIDE = 2000
SAMPLE = 1 << 20  # bytes of a file that show its encoding and line endings
MAX_IMAGE_BYTES = 4_718_592 * 3 // 4  # 4.5 MiB once in base64

READ_TEXT = (
    "Read the contents of a file. Supports text files and images (jpg, png, gif, webp, bmp). Images are sent as "
    "attachments. For text files, output is truncated to 2000 lines or 50KB (whichever is hit first). Use "
    "offset/limit for large files. When you need the full file, continue with offset until complete."
)
READ_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["path"],
    "properties": {
        "path": {
            "type": "string",
            "description": "File path, or literal skill:<name>/<path> (no directory prefix).",
        },
        "offset": {"type": "number", "description": "First line (1-indexed)"},
        "limit": {"type": "number", "description": "Maximum lines"},
    },
}
EDIT_TEXT = (
    "Edit a single file using exact text replacement. Every edits[].oldText must match a unique, non-overlapping "
    "region of the original file. If two changes affect the same block or nearby lines, merge them into one edit "
    "instead of emitting overlapping edits. Do not include large unchanged regions just to connect distant changes."
)
EDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["path", "edits"],
    "properties": {
        "path": {"type": "string", "description": "Path to the file to edit (relative or absolute)"},
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["oldText", "newText"],
                "properties": {
                    "oldText": {
                        "type": "string",
                        "description": "Exact text for one targeted replacement. It must be unique in the original "
                        "file and must not overlap with any other edits[].oldText in the same call.",
                    },
                    "newText": {"type": "string", "description": "Replacement text for this targeted edit."},
                },
            },
            "description": "One or more targeted replacements. Each edit is matched against the original file, not "
            "incrementally. Do not include overlapping or nested edits. If two changes touch the same block or nearby "
            "lines, merge them into one edit instead.",
        },
    },
}
WRITE_TEXT = (
    "Write content to a file. Creates the file if it doesn't exist, overwrites if it does. Automatically creates "
    "parent directories."
)
WRITE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["path", "content"],
    "properties": {
        "path": {"type": "string", "description": "Path to the file to write (relative or absolute)"},
        "content": {"type": "string", "description": "Content to write to the file"},
    },
}


class _Refused(Exception):
    """The call cannot be done; the message is for the model."""


# ---------------------------------------------------------------- paths and encodings

_SPACES = "\u00a0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"
_PLAIN_SPACES = str.maketrans(dict.fromkeys(_SPACES, " "))


def resolve(path: str | os.PathLike[str]) -> Path:
    """The absolute path a model or a person means.

    The path as given wins. When it does not exist, the first of these that does is taken: without a
    leading `@`, with plain spaces, and as macOS spells the names of screenshots.
    """
    text = os.fspath(path)
    if text.startswith("file://"):
        text = unquote(text[7:].removeprefix("localhost"))
        text = re.sub(r"^/(?=[A-Za-z]:)", "", text)
    if os.name == "nt":
        text = re.sub(r"^/(?:mnt/|cygdrive/)?([A-Za-z])(?=/|$)", r"\1:", text)
    given = os.path.abspath(os.path.expanduser(text))
    if not os.path.lexists(given):
        plain = text.removeprefix("@").translate(_PLAIN_SPACES)
        screenshot = re.sub(r" (?=[AP]M\b)", "\u202f", plain)
        for name in (text.removeprefix("@"), plain, screenshot):
            for form in (name, unicodedata.normalize("NFD", name)):
                for variant in (form, form.replace("'", "\u2019")):
                    found = os.path.abspath(os.path.expanduser(variant))
                    if os.path.lexists(found):
                        return Path(found)
    return Path(given)


_BOMS = (
    (b"\xef\xbb\xbf", "utf-8"),
    (b"\xff\xfe\0\0", "utf-32-le"),
    (b"\0\0\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)
_HIGH = bytes(range(128, 256))


def decode(data: bytes, *, start: bool = True, cut: bool = False) -> tuple[str, str, bytes] | None:
    """The text, encoding and byte order mark of a file's bytes, or None when they are not text.

    Bytes that are not valid UTF-8 are kept as surrogates, so `encode` gives the same bytes back.
    `start`: the data is the start of the file, where a mark can be. `cut`: it may end inside a character,
    which is then left out.
    """
    bom, codec = next(((b, c) for b, c in _BOMS if start and data.startswith(b)), (b"", "utf-8"))
    body = data[len(bom) :]
    if codec != "utf-8":
        try:
            text = body.decode(codec, "ignore" if cut else "strict")
        except UnicodeDecodeError:
            return None
        return None if "\0" in text else (text, codec, bom)
    if b"\0" in body:
        return None
    if cut:
        body = re.sub(rb"[\xc0-\xff][\x80-\xbf]{0,3}\Z", b"", body)
    try:
        return body.decode("utf-8"), codec, bom
    except UnicodeDecodeError:
        text = body.decode("utf-8", "surrogateescape")
    bad = len(body) - len(text.encode("utf-8", "ignore"))
    high = len(body) - len(body.translate(None, _HIGH))
    if bom or bad * 2 <= high - bad:
        return text, codec, bom
    try:
        return body.decode("cp1252"), "cp1252", b""
    except UnicodeDecodeError:
        return body.decode("latin-1"), "latin-1", b""


def encode(text: str, codec: str, bom: bytes) -> bytes:
    """The inverse of `decode`."""
    return bom + text.encode(codec, "surrogateescape" if codec == "utf-8" else "strict")


def visible(text: str) -> str:
    """Text without surrogates, safe to send and print."""
    return re.sub("[\ud800-\udfff]", "\ufffd", text)


def _size(n: int) -> str:
    return f"{n}B" if n < 1024 else f"{n / 1024:.1f}KB" if n < 1024**2 else f"{n / 1024**2:.1f}MB"


_REASONS = {
    "ENOENT": "no such file or directory",
    "EISDIR": "illegal operation on a directory",
    "EACCES": "permission denied",
}


def _code(error: Exception) -> str:
    return errno.errorcode.get(getattr(error, "errno", None) or errno.EINVAL, "EINVAL")


def _failure(error: Exception, action: str, shown: str) -> ToolResult:
    code = _code(error)
    reason = _REASONS.get(code) or getattr(error, "strerror", None) or str(error)
    return ToolResult.of(f"{code}: {reason}, {action} '{shown}'", is_error=True)


def _check_file(p: Path) -> None:
    """Refuse folders, and devices and pipes, which would block."""
    mode = p.stat().st_mode
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, _REASONS["EISDIR"])
    if not stat.S_ISREG(mode):
        raise OSError(errno.EINVAL, "not a regular file")


# ---------------------------------------------------------------- read

_LOADERS = {
    ".pkl": "pickle.load() (only for trusted files)",
    ".parquet": "pandas.read_parquet()",
    ".feather": "pandas.read_feather()",
    ".xlsx": "pandas.read_excel()",
    ".xls": "pandas.read_excel()",
    ".sav": "pandas.read_spss()",
    ".dta": "pandas.read_stata()",
    ".npy": "numpy.load()",
    ".npz": "numpy.load()",
    ".h5": "h5py.File()",
    ".rds": "pyreadr.read_r()",
    ".pdf": "pypdf.PdfReader()",
    ".zip": "zipfile.ZipFile().namelist()",
    ".gz": "gzip.open()",
}


def read(path: str | os.PathLike[str], *, offset: int | None = None, limit: int | None = None) -> ToolResult:
    """Read a text file, an image or a notebook. `value` is the text without notices; see `peter.read`."""
    shown = os.fspath(path)
    try:
        p = resolve(path)
        _check_file(p)
        with open(p, "rb") as f:
            head = f.read(4100)
            if not head:
                return ToolResult.of(f"[File is empty: {shown}]", path=str(p))
            if media_type := sniff(head):
                return _read_image(head + f.read(), media_type, p)
            source: BinaryIO = f
            notices = []
            if p.suffix == ".ipynb" and (rendered := _notebook(head + f.read())):
                source = BytesIO(rendered.encode("utf-8", "replace"))
                notices = ["[Notebook shown as text. The file itself is JSON; edit works on that.]"]
            elif head.startswith((b"\xff\xfe", b"\xfe\xff", b"\0\0\xfe\xff")):
                wide = decode(head + f.read())
                if wide is None:
                    return _binary(p, shown)
                source = BytesIO(wide[0].encode("utf-8", "replace"))
                notices = [f"[Decoded from {wide[1]}]"]
            return _read_text(source, p, shown, max(1, int(offset or 1)), limit, notices)
    except (OSError, ValueError) as error:
        return _failure(error, "read" if isinstance(error, IsADirectoryError) else "access", shown)


def _binary(p: Path, shown: str) -> ToolResult:
    loader = _LOADERS.get(p.suffix.lower(), f'open("{shown}", "rb")')
    text = f"[Binary file: {shown} ({_size(p.stat().st_size)}). Not shown as text. "
    return ToolResult.of(f"{text}Load it with the python tool, e.g. {loader}.]", path=str(p))


def _read_text(f: BinaryIO, p: Path, shown: str, first: int, limit: int | None, notices: list[str]) -> ToolResult:
    """A window of lines. The file is scanned in blocks, so its size does not matter."""
    f.seek(0)
    start = 0 if first == 1 else None
    newlines = size = 0
    last = b""
    while block := f.read(1 << 20):
        if b"\0" in block:
            return _binary(p, shown)
        n = block.count(b"\n")
        if start is None and newlines + n >= first - 1:
            start = size + len(block) - len(block.split(b"\n", first - 1 - newlines)[-1])
        newlines += n
        size += len(block)
        last = block[-1:]
    total = newlines + (last != b"\n")
    if start is None or first > total:
        return ToolResult.of(f"Offset {first} is beyond end of file ({total} lines total)", is_error=True)

    f.seek(start)
    raw = f.read(MAX_BYTES + 1)
    why = ""
    long_line = False
    if len(raw) > MAX_BYTES:
        end = raw.rfind(b"\n")
        why = f"{_size(MAX_BYTES)} limit"
        long_line = end < 0
        raw = raw[:MAX_BYTES] if long_line else raw[:end]
    decoded = decode(raw, start=start == 0, cut=long_line)
    assert decoded is not None  # no NUL byte was seen
    text, codec, _ = decoded
    if codec != "utf-8":
        notices.append(f"[Decoded from {codec}]")
    elif (shown_text := visible(text)) != text:
        text = shown_text
        notices.append("[File is not valid UTF-8; invalid bytes shown as U+FFFD]")
    lines = [line.removesuffix("\r") for line in text.removesuffix("\n").split("\n")]
    most = MAX_LINES if limit is None else min(MAX_LINES, max(1, int(limit)))
    if len(lines) > most:
        lines, why = lines[:most], ""
    if _text.tokens("\n".join(lines)) > MAX_TOKENS:
        why = f"{MAX_TOKENS} token limit"
        fits = bisect_right(range(len(lines)), MAX_TOKENS, key=lambda i: _text.tokens("\n".join(lines[: i + 1])))
        long_line = fits == 0
        if long_line:
            line = lines[0]
            lines = [line[: len(line) * MAX_TOKENS // _text.tokens(line)]]
        else:
            lines = lines[:fits]
    body = "\n".join(lines)
    end_line = first + len(lines) - 1
    if long_line:
        notices.append(
            f"[Line {first} exceeds the {why}; showing its first {_size(len(body.encode('utf-8')))}. "
            "Use the python tool (for example slicing) to see the rest.]"
        )
    elif end_line < total and not why and limit is not None and len(lines) == int(limit):
        notices.append(f"[{total - end_line} more lines in file. Use offset={end_line + 1} to continue.]")
    elif end_line < total:
        why = f" ({why})" if why else ""
        notices.append(f"[Showing lines {first}-{end_line} of {total}{why}. Use offset={end_line + 1} to continue.]")
    result = ToolResult.of("\n\n".join([body, "\n".join(notices)]) if notices else body, path=str(p), total=total)
    result.value = body
    return result


def _notebook(data: bytes) -> str | None:
    """A notebook as percent-format text with its text outputs, or None when it is not one."""

    def joined(value: Any, by: str = "") -> str:
        return by.join(value) if isinstance(value, list) else str(value or "")

    parts = []
    try:
        for i, cell in enumerate(json.loads(data)["cells"], 1):
            parts.append(f"# %% [{cell['cell_type']}] cell {i}\n{joined(cell['source'])}")
            for output in cell.get("outputs", ()):
                rich = output.get("data", {})
                text = joined(output.get("traceback"), "\n") or joined(output.get("text") or rich.get("text/plain"))
                kinds = [f"[{kind}]" for kind in rich if kind.startswith("image/")]
                parts.append("\n".join(["# output:", *([clean(text).rstrip("\n")] if text else []), *kinds]))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    return "\n\n".join(parts) or "[Notebook without cells]"


def sniff(head: bytes) -> str | None:
    """The media type of an image, by its first bytes."""
    if head.startswith(b"\xff\xd8\xff") and head[3:4] != b"\xf7":
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n") and b"acTL" not in head:
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM") and int.from_bytes(head[14:18], "little") in (12, 40, 52, 56, 64, 108, 124):
        return "image/bmp"
    return None


def _dimensions(data: bytes, media_type: str) -> tuple[int, int] | None:
    """Width and height from the header, where that is simple."""
    if media_type == "image/png":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if media_type == "image/gif":
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if media_type == "image/jpeg":
        i = 2
        while i + 9 < len(data) and data[i] == 0xFF:
            if 0xC0 <= data[i + 1] <= 0xCF and data[i + 1] not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7 : i + 9], "big"), int.from_bytes(data[i + 5 : i + 7], "big")
            i += 1 if data[i + 1] == 0xFF else 2 + int.from_bytes(data[i + 2 : i + 4], "big")
    if data[12:16] == b"VP8 ":  # the three kinds of WebP
        return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
    if data[12:16] == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    if data[12:16] == b"VP8X":
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None


_ENDS = {"image/png": b"IEND\xaeB`\x82", "image/jpeg": b"\xff\xd9", "image/gif": b"\0;"}


def _accepted(data: bytes, media_type: str, size: tuple[int, int] | None) -> bool:
    """Whether providers take an image as it is: within their limits, and not cut off."""
    if not size or not min(size) or max(size) > MAX_IMAGE_SIDE or len(data) > MAX_IMAGE_BYTES:
        return False
    if media_type == "image/webp":
        return len(data) >= 8 + int.from_bytes(data[4:8], "little")
    return _ENDS[media_type] in data


def _read_image(data: bytes, media_type: str, p: Path) -> ToolResult:
    """An image the providers accept: unchanged when small enough, else resized with Pillow."""
    note = f"Read image file [{media_type}]"
    size = _dimensions(data, media_type)
    if not _accepted(data, media_type, size):
        if importlib.util.find_spec("PIL") is None:
            sides = f", {size[0]}x{size[1]} px" if size else ""
            note += (
                f"\n[Image omitted: {media_type} is {_size(len(data))}{sides}; "
                'install Pillow (pip install "pyptr[images]") to resize or convert it.]'
            )
            return ToolResult.of(note, path=str(p))
        try:
            data, new_type, resized = _shrink(data, media_type)
        except Exception:  # Pillow raises many kinds of error on a damaged file
            note += "\n[Image omitted: could not be converted to a supported inline image format.]"
            return ToolResult.of(note, path=str(p))
        note += resized
        if new_type != media_type:
            note += f"\n[Image converted from {media_type} to {new_type}.]"
        media_type = new_type
    return ToolResult([Text(note), Image(data, media_type)], details={"path": str(p)})


def accepted_image(image: Image) -> Image | Text:
    """An image as providers accept it, whatever type a tool gave it, or a line in its place."""
    from pyptr._mcp.config import ours

    data, kind = image.data, sniff(image.data[:4096])
    if kind and _accepted(data, kind, _dimensions(data, kind)):
        return Image(data, kind)
    with suppress(Exception), ours():  # Pillow raises many kinds, or is not there
        if kind:
            data, kind, _ = _shrink(data, kind)
            return Image(data, kind)
    return Text(f"[{image.media_type}, {len(image.data):,} bytes, not shown]")


def _shrink(data: bytes, media_type: str) -> tuple[bytes, str, str]:
    """The image within the size limits, its type, and a note about the new size."""
    from PIL import Image as Pillow
    from PIL import ImageOps

    with Pillow.open(BytesIO(data)) as opened:
        image = ImageOps.exif_transpose(opened)
        old = image.size
        image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        new = image.size
        note = ""
        if new != old:
            note = (
                f"\n[Image: original {old[0]}x{old[1]}, displayed at {new[0]}x{new[1]}. "
                f"Multiply coordinates by {old[0] / new[0]:.2f} to map to original image.]"
            )
        buffer = BytesIO()
        (image if image.mode in ("1", "L", "LA", "P", "RGB", "RGBA") else image.convert("RGB")).save(buffer, "PNG")
        if buffer.tell() <= MAX_IMAGE_BYTES:
            return buffer.getvalue(), "image/png", note
        flat = image.convert("RGB")
        for quality in (85, 70, 55, 40):
            buffer = BytesIO()
            flat.save(buffer, "JPEG", quality=quality)
            if buffer.tell() <= MAX_IMAGE_BYTES:
                break
        return buffer.getvalue(), "image/jpeg", note


# ---------------------------------------------------------------- edit

_FOLD = str.maketrans(
    dict.fromkeys("\u2018\u2019\u201a\u201b", "'")
    | dict.fromkeys("\u201c\u201d\u201e\u201f", '"')
    | dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-")
    | dict.fromkeys(_SPACES, " ")
)


def edit(path: str | os.PathLike[str], edits: Sequence[Mapping[str, str]]) -> ToolResult:
    """Replace pieces of a text file, all of them or none; see `peter.edit`.

    When the exact text is not there, differences in trailing spaces, quotes, dashes and Unicode forms are ignored.
    Only the matched text changes: other bytes, the encoding and the line endings stay.

    Returns:
        A one-line report. `details` has the unified `diff` and the `first_line` that changed.
    """
    shown = os.fspath(path)
    try:
        pairs = edit_pairs(edits)
        p = resolve(path)
        _check_file(p)
        decoded = decode(p.read_bytes())
        if decoded is None:
            raise _Refused(f"Could not edit file: {shown}. It is a binary file.")
        text, codec, bom = decoded
        base = text.replace("\r\n", "\n")
        spans, fuzzy = _locate(base, pairs, shown)
        newline = "\r\n" if re.match(r"[^\n]*\r\n", text) else "\n"
        carriage = [m.start() - i for i, m in enumerate(re.finditer("\r\n", text))]
        new = _splice(text, spans, newline, carriage)
        if new == text:
            raise _Refused(
                f"No changes made to {shown}. The replacements produced identical content."
                if len(pairs) > 1
                else f"No changes made to {shown}. The replacement produced identical content. This might indicate "
                "an issue with special characters or the text not existing as expected."
            )
        try:
            data = encode(new, codec, bom)
        except UnicodeEncodeError as error:
            raise _Refused(
                f"Could not edit file: {shown}. Its encoding ({codec}) cannot hold {error.object[error.start]!a}."
            ) from None
        _store(p, data)
    except _Refused as refusal:
        return ToolResult.of(str(refusal), is_error=True)
    except (OSError, ValueError) as error:
        return ToolResult.of(f"Could not edit file: {shown}. Error code: {_code(error)}.", is_error=True)
    diff, first_line = _diff(base, spans, shown)
    message = f"Successfully replaced {len(pairs)} block(s) in {shown}."
    if fuzzy:
        message += f" [matched after whitespace, quote or dash normalization]\n{_text.middle(diff, 400)[0]}"
    return ToolResult.of(message, path=str(p), diff=diff, first_line=first_line)


def edit_pairs(edits: Any) -> list[tuple[str, str]]:
    """The (old, new) texts of the edits, with LF line endings. Models also send one edit, or JSON in a string."""
    bad = "Edit tool input is invalid. "
    if isinstance(edits, str):
        try:
            edits = json.loads(edits)
        except (ValueError, RecursionError):
            edits = "?"
    if isinstance(edits, Mapping):
        edits = [edits]
    if not isinstance(edits, list | tuple):
        raise _Refused(bad + "edits must be a list of {oldText, newText} objects.")
    if not edits:
        raise _Refused(bad + "edits must contain at least one replacement.")
    pairs = []
    for i, item in enumerate(edits):
        if not isinstance(item, Mapping):
            raise _Refused(bad + f"edits[{i}] must be an object with oldText and newText.")
        texts = []
        for name, other in (("oldText", "old_text"), ("newText", "new_text")):
            value = item.get(name, item.get(other))
            if value is None:
                raise _Refused(
                    bad + f"edits[{i}] has no {name} (it has: {', '.join(map(str, item)) or 'nothing'}). "
                    'Use [{"oldText": "...", "newText": "..."}].'
                )
            if not isinstance(value, str):
                raise _Refused(bad + f"edits[{i}].{name} must be a string.")
            texts.append(value.replace("\r\n", "\n").replace("\r", "\n"))
        pairs.append((texts[0], texts[1]))
    return pairs


Span = tuple[int, int, str]  # start and end in the LF view of the file, and the new text


def _locate(base: str, pairs: list[tuple[str, str]], shown: str) -> tuple[list[Span], bool]:
    """Where each edit applies, in file order, and whether any needed the looser match."""
    lines = base.split("\n")
    loose = "\n".join(line.rstrip() if line.isascii() else _fold(line) for line in lines)
    many = len(pairs) > 1
    found = []
    fuzzy = False
    for i, (old, new) in enumerate(pairs):
        if not old:
            raise _Refused(f"{f'edits[{i}].' if many else ''}oldText must not be empty in {shown}.")
        exact = _count(base, old)
        # The end of the last line may be mid-line in the file, so its spaces count when they can.
        *full, tail = old.split("\n")
        needle = "\n".join([*map(_fold, full), _plain(tail)])
        if not exact and needle not in loose:
            needle = "\n".join([*map(_fold, full), _fold(tail)])
        count = max(exact, _count(loose, needle) if needle else 0)
        if count > 1:
            what, each = (f"edits[{i}]", "Each oldText") if many else ("the text", "The text")
            raise _Refused(
                f"Found {count} occurrences of {what} in {shown}. {each} must be unique. "
                "Please provide more context to make it unique."
            )
        span = None
        if exact:
            start = base.index(old)
            span = start, start + len(old)
        elif count:
            fuzzy = True
            start = loose.index(needle)
            span = _unfold(lines, loose, start, start + len(needle))
        if span is None:
            raise _Refused(
                f"Could not find edits[{i}] in {shown}. The oldText must match exactly including all whitespace "
                "and newlines."
                if many
                else f"Could not find the exact text in {shown}. The old text must match exactly including all "
                "whitespace and newlines."
            )
        found.append((*span, new, i))
    found.sort()
    for (_, end, _, i), (start, _, _, j) in pairwise(found):
        if start < end:
            raise _Refused(
                f"edits[{i}] and edits[{j}] overlap in {shown}. Merge them into one edit or target disjoint regions."
            )
    return [(start, end, new) for start, end, new, _ in found], fuzzy


def _count(text: str, piece: str) -> int:
    """How often a piece occurs, also where two places overlap."""
    count, at = 0, text.find(piece)
    while at >= 0:
        count, at = count + 1, text.find(piece, at + 1)
    return count


def _plain(text: str) -> str:
    """NFKC with plain quotes, dashes and spaces."""
    return text if text.isascii() else unicodedata.normalize("NFKC", text).translate(_FOLD)


def _fold(line: str) -> str:
    """The loose form of a line: plain, and nothing at the end."""
    line = _plain(line).rstrip()
    while line.endswith("\ufeff"):
        line = line.rstrip("\ufeff").rstrip()
    return line


def _unfold(lines: list[str], loose: str, *offsets: int) -> tuple[int, int] | None:
    """Offsets in the loose text as offsets in the text; None when one falls inside a character
    or cannot be placed."""
    out = []
    for offset in offsets:
        n = loose.count("\n", 0, offset)
        column = offset - (loose.rfind("\n", 0, offset) + 1)
        line = lines[n]
        if not line.isascii():
            begun = ""
            end = 0
            while len(begun) < column and end < len(line):  # a character with its combining marks at a time
                start = end
                end += 1
                while end < len(line) and unicodedata.combining(line[end]):
                    end += 1
                begun += _plain(line[start:end])
            # some scripts also join characters that are kept apart here
            if len(begun) != column or not _fold(line).startswith(begun):
                return None
            column = end
        out.append(sum(map(len, lines[:n])) + n + column)
    return out[0], out[1]


def _splice(text: str, spans: list[Span], newline: str = "\n", carriage: Sequence[int] = ()) -> str:
    """Put the new texts into the original. `carriage`: where, in the LF view, its CRLF endings are."""
    parts = []
    done = 0
    for start, end, new in spans:
        parts += [text[done : start + bisect_left(carriage, start)], new.replace("\n", newline)]
        done = end + bisect_left(carriage, end)
    return "".join([*parts, text[done:]])


_THREE_MORE = re.compile(r"(?:[^\n]*\n){0,3}[^\n]*")  # the rest of a line and the next three


def _diff(base: str, spans: list[Span], shown: str) -> tuple[str, int]:
    """A unified diff and the first changed line. Only the lines around the edits are compared, so size does not matter."""
    blocks: list[tuple[int, int, list[Span]]] = []  # where the lines around some edits start and end, and these edits
    for span in spans:
        begin, end, _ = span
        for _ in range(4):  # the line and three before it
            begin = base.rfind("\n", 0, max(begin, 0))
        begin += 1
        end = _THREE_MORE.match(base, end).end()  # type: ignore[union-attr]
        near = [span]
        if blocks and begin <= blocks[-1][1]:
            begin, _, before = blocks.pop()
            near = before + near
        blocks.append((begin, end, near))
    out = [f"--- {shown}", f"+++ {shown}"]
    line = done = shift = 0  # lines of the file before a block, and how many more there are in the new text
    for begin, end, near in blocks:
        line += base.count("\n", done, begin)
        done = begin
        text = base[begin:end]
        old = text.split("\n")
        new = _splice(text, [(a - begin, b - begin, x) for a, b, x in near]).split("\n")
        if end == len(base):  # no line follows the last line end
            old, new = (lines if lines[-1] else lines[:-1] for lines in (old, new))
        # Three lines of context on each side of a change, as diff writes it: GNU patch reads uneven context as
        # "this hunk is at the start (or end) of the file".
        for group in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(3):
            (_, i, _, j, _), (_, _, i2, _, j2) = group[0], group[-1]
            out.append(f"@@ -{line + i + (i2 > i)},{i2 - i} +{line + shift + j + (j2 > j)},{j2 - j} @@")
            for tag, i, i2, j, j2 in group:
                if tag == "equal":
                    out += [" " + x for x in old[i:i2]]
                else:
                    out += ["-" + x for x in old[i:i2]] + ["+" + x for x in new[j:j2]]
        shift += len(new) - len(old)
    return visible("\n".join(out)), base.count("\n", 0, spans[0][0]) + 1


# ---------------------------------------------------------------- write


def write(path: str | os.PathLike[str], content: str) -> ToolResult:
    """Write a text file, creating its folders; see `peter.write`.

    A text file that is replaced keeps its encoding, its byte order mark and its kind of line ending.

    Returns:
        A one-line report. `details` has the `bytes` written and whether the file was `created`.
    """
    shown = os.fspath(path)
    codec, bom, note = "utf-8", b"", ""
    try:
        p = resolve(path)
        created = not p.exists()
        if created and p.is_symlink():
            text = f"Cannot write through the symbolic link '{shown}': it names no file (a dangling link or a loop)."
            return ToolResult.of(text, is_error=True)
        if not created:
            _check_file(p)
            sample = b""
            if os.access(p, os.R_OK):
                with open(p, "rb") as f:
                    sample = f.read(SAMPLE)
            if decoded := decode(sample, cut=len(sample) == SAMPLE):
                old, codec, bom = decoded
                if endings := old.count("\n"):
                    content = content.replace("\r\n", "\n")
                    if old.count("\r\n") * 2 > endings:
                        content = content.replace("\n", "\r\n")
        try:
            data = encode(content, codec, bom)
        except UnicodeEncodeError:
            if codec == "utf-8":
                raise
            data = content.encode("utf-8")
            note = f" [encoding changed from {codec} to utf-8]"
        _store(p, data)
    except (OSError, ValueError) as error:
        return _failure(error, "open", shown)
    return ToolResult.of(
        f"Successfully wrote {len(data)} bytes to {shown}{note}", path=str(p), bytes=len(data), created=created
    )


def _store(p: Path, data: bytes) -> None:
    """Replace a file in one step, through links, keeping its mode and owner. Where the system refuses that, as for a
    file in a protected folder or one mounted by itself, write into the file."""
    from pyptr._tools import active_run
    from pyptr._undo import _give

    target = Path(os.path.realpath(p))
    target.parent.mkdir(parents=True, exist_ok=True)
    old = target.stat() if target.exists() else None
    if old and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, _REASONS["EACCES"])
    draft = target.with_name(f".pyptr-{os.urandom(6).hex()}.tmp")
    try:
        # 0o666 lets the umask decide the mode of a new file
        with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666), "wb") as f:
            f.write(data)
        if old:
            _give(str(draft), (old.st_uid, old.st_gid))  # first: it can take bits of the mode away
            os.chmod(draft, stat.S_IMODE(old.st_mode))
        os.replace(draft, target)
    except OSError as error:
        if not old or error.errno not in (errno.EACCES, errno.EPERM, errno.EBUSY):
            raise
        if (run := active_run()) and run.guard.on_write:
            run.guard.on_write(target)  # undo may hold only a link to the file, which would change with it
        with open(target, "r+b") as f:
            f.write(data)
            f.truncate()
    finally:
        draft.unlink(missing_ok=True)
