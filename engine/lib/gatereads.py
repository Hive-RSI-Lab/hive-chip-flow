"""Which files a gate reads, held against its freshness row (#400).

A gate's recorded pass stays good until an input in its `gate_inputs` row
(engine/reference/invalidation.yaml) changes. A file the gate reads that its
row leaves out can change under a pass that still reads fresh. `Recorder`
notes every file a gate opens, or hands to a tool, while it runs; `unlisted`
gives a `gate_read_unlisted` finding for each one that no kind in the row
holds. faults.run_rung runs the gates of every corpus rung's untouched
reference under it, and tests/test_gate_reads.py runs `release`, which no
reference can pass.

What it sees: Python's own opens, the files on each tool's command line, and
what the SPICE, Verilog and Tcl files there include. It does not see what a
tool or a child process finds for itself: a file inside a directory it was
given, or a path it builds as it runs.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import checklib
import statelib

_SINKS: list["Recorder"] = []
_HOOKED = False

# Text a tool reads that can pull in more files, by suffix.
_INCLUDES = {
    **dict.fromkeys((".spice", ".cir", ".sp", ".net", ".ckt", ".cdl"),
                    re.compile(r"""^\s*\.(?:include|inc|lib)\s+["']?([^\s"']+)""",
                               re.I | re.M)),
    **dict.fromkeys((".v", ".sv", ".vh", ".svh"),
                    re.compile(r'^\s*`include\s+"([^"]+)"', re.M)),
    **dict.fromkeys((".tcl", ".ys"),
                    re.compile(r"""(?:^|[\s;\[])(?:source|gds\s+read|lef\s+read|"""
                               r"""def\s+read|read_verilog(?:\s+-\S+)*|read_liberty"""
                               r"""(?:\s+-\S+)*|read_sdc|read_spef)\s+["{]?"""
                               r"""([^\s"'}{;\]]+)""", re.M)),
}


def _hook(event: str, args) -> None:
    if not _SINKS:
        return
    if event == "open":
        path, mode, flags = args
        if isinstance(path, (str, bytes, os.PathLike)):
            writes = (any(c in mode for c in "wax+") if isinstance(mode, str)
                      else bool((flags or 0) & (os.O_WRONLY | os.O_RDWR)))
            for sink in _SINKS:
                sink._opened(os.fsdecode(path), writes)
    elif event == "os.remove":
        path, dir_fd = args
        if dir_fd == -1:  # a name under a dir_fd is rmtree's
            for sink in _SINKS:
                sink._removed(os.fsdecode(path))
    elif event == "subprocess.Popen":
        _exe, argv, cwd, _env = args
        argv = [argv] if isinstance(argv, (str, bytes, os.PathLike)) else argv
        words = [os.fsdecode(a) for a in argv or ()
                 if isinstance(a, (str, bytes, os.PathLike))]
        for sink in _SINKS:
            sink._launched(words, os.fsdecode(cwd) if cwd else os.getcwd())


class Recorder:
    """`with Recorder(ws) as rec:` notes what runs inside the block reads
    under `ws` or the PDK. rec.reads maps a path (workspace-relative, or
    ${PDK_ROOT}/...) to how it was read. Python cannot remove an audit hook,
    so one is added per process and does nothing outside a `with`."""

    def __init__(self, ws: Path | str):
        self.ws = Path(ws).resolve()
        self.pdk = statelib.pdk_root()  # asked now: it launches bin/eda once
        self.pdk = self.pdk.resolve() if self.pdk else None
        self.reads: dict[str, str] = {}
        self.wrote: set[str] = set()
        self._before: set[str] = set()

    def __enter__(self) -> "Recorder":
        global _HOOKED
        self._before = self._files()
        if not _HOOKED:
            sys.addaudithook(_hook)
            _HOOKED = True
        _SINKS.append(self)
        return self

    def __exit__(self, *exc) -> None:
        _SINKS.remove(self)

    def _files(self) -> set[str]:
        return {(Path(d) / f).relative_to(self.ws).as_posix()
                for d, _dirs, files in os.walk(self.ws) for f in files}

    def _rel(self, path: str, cwd: str | None = None) -> str | None:
        p = Path(os.path.realpath(os.path.join(cwd or os.getcwd(), path)))
        if p.is_relative_to(self.ws):
            return p.relative_to(self.ws).as_posix()
        if self.pdk and p.is_relative_to(self.pdk):
            return f"{statelib.PDK_PREFIX}/{p.relative_to(self.pdk).as_posix()}"
        return None

    def _own(self, rel: str) -> bool:
        """True for the run's own work: a file it wrote, or one that was not
        there when it started, whichever tool made it."""
        return rel in self.wrote or not (
            rel in self._before or rel.startswith(statelib.PDK_PREFIX))

    def _opened(self, path: str, writes: bool) -> None:
        rel = self._rel(path)
        if rel is None:
            return
        if writes:
            # a file written before it was read holds this run's text
            if rel not in self.reads:
                self.wrote.add(rel)
        elif not self._own(rel) and not _hashing():
            self.reads.setdefault(rel, "opened")

    def _removed(self, path: str) -> None:
        """What is there after a remove was made by this run, often by a
        child process, so no open of ours shows the write."""
        rel = self._rel(path)
        if rel is not None and rel not in self.reads:
            self.wrote.add(rel)

    def _launched(self, words: list[str], cwd: str) -> None:
        tool = Path(words[0]).name if words else "?"
        for word in words[1:]:
            for piece in {word, *re.split(r"[=,;\s\"']+|^-I|^\+incdir\+", word)}:
                if piece and ("/" in piece or "." in piece):
                    self._handed(piece, cwd, f"given to {tool}", set())

    def _handed(self, path: str, cwd: str, how: str, seen: set[str]) -> None:
        full = os.path.realpath(os.path.join(cwd, path))
        if full in seen or not os.path.isfile(full):
            return
        seen.add(full)
        rel = self._rel(full)
        if rel is not None and not self._own(rel):
            self.reads.setdefault(rel, how)
        rx = _INCLUDES.get(Path(full).suffix.lower())
        if rx is None or (rel or "").startswith(statelib.PDK_PREFIX):
            return
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return
        for name in rx.findall(text):
            for base in (cwd, os.path.dirname(full)):
                self._handed(name, base, f"{how}, included by "
                             f"{rel or Path(full).name}", seen)


def _hashing() -> bool:
    """True when the open comes from statelib working out freshness (a kind's
    hash, or which kinds the row has here): no verdict rests on it."""
    f = sys._getframe(2)
    while f is not None:
        if f.f_code.co_filename == statelib.__file__ \
                and (f.f_code.co_name.startswith("hash_")
                     or f.f_code.co_name == "gate_inputs_here"):
            return True
        f = f.f_back
    return False


# Reads that need no kind: (skill, gate, path, why), "*" for any. An entry that
# no gate still needs fails tests/test_gate_reads.py, so this stays short.
_RECORDS = ("a record of the block's own gate runs: release holds each one to "
            "the freshness row of the gate that wrote it")
ALLOWED = [
    ("*", "*", "state.json", "the engine's own run record, which this run "
     "is about to change"),
    ("*", "release", "reports", _RECORDS),
    ("msde", "release", "digital/state.json", _RECORDS),
    ("msde", "release", "digital/reports", _RECORDS),
    ("msde", "top_harden", "digital/state.json", "it takes only the skill's "
     "name, to refuse a side of the wrong kind"),
    ("msde", "*", "analog/state.json", "boundary, macro_lib and top_harden "
     "take only the block's name from it, which init writes once and which "
     "names the netlist file in their rows; for release, " + _RECORDS),
    ("msde", "release", "analog/reports", _RECORDS),
    ("vde", "release", "synth", "synth makes it from the rtl, spec and PDK in "
     "this row, and release only asks it whether cdc applies"),
    ("msde", "release", "digital/synth", "as for vde release"),
    ("vde", "synth", "spec/spec.md", "only a warning rests on it: a cell the "
     "text names that the netlist lacks"),
]


def allowed(skill: str, gate: str) -> list[str]:
    """The paths in ALLOWED for this gate."""
    return [p for s, g, p, _why in ALLOWED
            if s in ("*", skill) and g in ("*", gate)]


def holds(kind_path: str, rel: str) -> bool:
    """A kind's path is the file, or a directory the file is in."""
    return rel == kind_path or rel.startswith(kind_path.rstrip("/") + "/")


def unlisted(skill: str, gate: str, ws: Path | str, reads: dict[str, str],
             imap: dict, registry: dict | None = None) -> list[dict]:
    """One `gate_read_unlisted` error per read no kind in the gate's row
    here holds and no ALLOWED entry excuses.

    Any PDK file counts as held by `pdk_version`: SOURCES names the PDK's
    commit, so a different PDK moves it. A gate's own outputs
    (`gate_writes`) are its work, not its inputs."""
    ws = Path(ws)
    kinds = statelib.gate_inputs_here(ws, skill, gate, imap)
    writes = ((imap.get("gate_writes") or {}).get(skill) or {}).get(gate) or []
    paths = [statelib.kind_path(k, imap, registry) for k in [*kinds, *writes]]
    paths += allowed(skill, gate)
    if "pdk_version" in kinds:
        paths.append(statelib.PDK_PREFIX)
    out = []
    for rel, how in sorted(reads.items()):
        if any(holds(p, rel) for p in paths):
            continue
        out.append(checklib.violation(
            check=gate, severity="error", file=rel, module=None,
            kind="gate_read_unlisted", refs=[skill, gate, rel],
            msg=f"{skill} {gate} read {rel} ({how}), which no kind in its "
                "gate_inputs row holds: an edit to it would leave a recorded "
                f"pass fresh. Add the kind to {skill}.{gate} in "
                "engine/reference/invalidation.yaml.",
            source="gatereads"))
    return out
