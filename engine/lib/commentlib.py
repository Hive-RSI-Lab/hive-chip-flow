"""commentlib.py - the comments and directives in the RTL that tell a tool to
keep quiet. The lint and cover gates read every one, so a design file cannot
hide a finding with nobody giving a reason.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# A string, a comment or an escaped identifier: whichever starts first owns
# the text, so a `//` in a string is no comment and a `"` in a comment opens
# no string.
TOKEN_RE = re.compile(
    r'"""(?:\\.|[^\\])*?"""|"(?:\\.|[^"\\\n])*"'
    r"|//[^\n]*|/\*.*?(?:\*/|\Z)|\\[^\s]+", re.S)
ANGLE_INCLUDE_RE = re.compile(r"`include\s*<([^>\n]+)>")
RTL_SUFFIXES = {".v", ".sv", ".vh", ".svh"}
CONFIG_RE = re.compile(r"`verilator_config\b")


def _included(ws: Path, path: Path, names) -> list[Path]:
    """The files among `names` that exist in the workspace the parsers run in
    or beside the including file: both, as verilator and slang may differ."""
    found = []
    for name in names:
        for base in (ws, path.parent):
            try:
                hit = (base / name).resolve()
                if hit.is_file():
                    found.append(hit)
            except (OSError, ValueError):   # a string that is no path
                continue
    return found


def walk(ws: Path, files: list[Path]):
    """(name, text, tokens, code) of `files`, of every other source or header
    under rtl/, and of what they include. Any string that names an existing
    file counts as an include, because a macro can hold the name. tokens are
    TOKEN_RE's matches; code is the text with them blanked, every offset and
    line kept."""
    root = ws.resolve()
    queue = list(dict.fromkeys(
        f.resolve() for f in [*files, *sorted(
            p for p in (root / "rtl").rglob("*")
            if p.suffix in RTL_SUFFIXES and p.is_file())]))
    seen = set(queue)
    for path in queue:                      # grows while it is walked
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:                     # the parsers can't read it either
            continue
        tokens = list(TOKEN_RE.finditer(text))
        names = [t.group().strip('"`') for t in tokens
                 if t.group().startswith('"')] + ANGLE_INCLUDE_RE.findall(text)
        for hit in _included(root, path, names):
            if hit not in seen:
                seen.add(hit)
                queue.append(hit)
        code = TOKEN_RE.sub(
            lambda m: re.sub(r"[^\n]", " ", m.group()), text)
        yield Path(os.path.relpath(path, root)).as_posix(), text, tokens, code


def comments(tokens, wanted: re.Pattern) -> list[tuple[int, str]]:
    """(offset, words for a finding) of each comment that starts as `wanted`."""
    return [(t.start(), f"the comment '{' '.join(t.group().split())[:80]}'")
            for t in tokens if wanted.match(t.group())]


def config_blocks(code: str) -> list[tuple[int, str]]:
    return [(m.start(), "a `verilator_config block")
            for m in CONFIG_RE.finditer(code)]
