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
the files that SPICE, Verilog, Tcl, Yosys and SymbiYosys text there names, or
a LibreLane config. It does not see what a tool or a child process finds for
itself (a file in a directory it was given, a path in its environment or one
it builds as it runs), what a library's own code opens in this process
(klayout's Layout.read), or a check that only lists or stats a path.
`unlisted` names the two things it lets pass on purpose.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

import checklib
import statelib

_SINKS: list["Recorder"] = []
_HOOKED = False


def _tcl_names(text: str) -> list[str]:
    """Every argument of each `source`, `read_*` or `gds/lef/def read`: the
    caller drops what is no file (an option, a corner, an include directory).
    A `set` variable stands for the last value the file gives it."""
    text = re.sub(r"^\s*#.*", "", text.replace("\\\n", " "), flags=re.M)
    sets = dict(re.findall(r"""\bset\s+(\w+)\s+["{]?([^\s"{};\]]+)""", text))
    text = re.sub(r"\$(?:\{(\w+)\}|(\w+))",
                  lambda m: sets.get(m[1] or m[2], m[0]), text)
    out, reading = [], False
    for word in re.findall(r"""[^\s"{}\[\];]+|[;\n]""", text):
        if word in ";\n":
            reading = False
        elif reading:
            out.append(word)
        else:
            reading = re.fullmatch(r"source|read(_\w+)?", word) is not None
    return out


def _sby_names(text: str) -> list[str]:
    """The `[files]` section: `path`, or `name path`."""
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("["):
            inside = line.strip() == "[files]"
        elif inside and line.split():
            out.append(line.split()[-1])
    return out


def _config_names(text: str) -> list[str]:
    """Every string in a LibreLane config; `dir::` is the config's own
    directory. Other JSON a tool is given names files it does not read."""
    try:
        todo = [json.loads(text)]
    except ValueError:
        return []
    if not (isinstance(todo[0], dict) and "DESIGN_NAME" in todo[0]):
        return []
    out = []
    while todo:
        item = todo.pop()
        if isinstance(item, str):
            out.append(item.removeprefix("dir::"))
        elif isinstance(item, (dict, list)):
            todo += item.values() if isinstance(item, dict) else item
    return out


# Text a tool reads that can pull in more files: suffix to the names in it.
_INCLUDES = {
    **dict.fromkeys((".spice", ".cir", ".sp", ".net", ".ckt", ".cdl"),
                    re.compile(r"""^\s*\.(?:include|inc|lib)\s+["']?([^\s"']+)""",
                               re.I | re.M).findall),
    **dict.fromkeys((".v", ".sv", ".vh", ".svh"),
                    re.compile(r'^\s*`include\s+"([^"]+)"', re.M).findall),
    **dict.fromkeys((".tcl", ".ys"), _tcl_names),
    ".sby": _sby_names,
    ".json": _config_names,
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
                if isinstance(mode, str) and "r" in mode and "+" in mode:
                    sink._opened(os.fsdecode(path), False)
                sink._opened(os.fsdecode(path), writes)
    elif event == "os.remove":
        path, dir_fd = args
        if dir_fd == -1:  # a name under a dir_fd is rmtree's
            for sink in _SINKS:
                sink._removed(os.fsdecode(path))
    elif event == "os.system":
        try:
            words = shlex.split(os.fsdecode(args[0]))
        except ValueError:
            words = os.fsdecode(args[0]).split()
        for sink in _SINKS:
            sink._launched(["sh", *words], os.getcwd())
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
        named = os.path.join(cwd or os.getcwd(), path)
        # a link in the block to a file outside it counts by its own name
        for p in map(Path, (os.path.realpath(named), os.path.abspath(named))):
            if p.is_relative_to(self.ws):
                return p.relative_to(self.ws).as_posix()
            if self.pdk and p.is_relative_to(self.pdk):
                return (f"{statelib.PDK_PREFIX}/"
                        f"{p.relative_to(self.pdk).as_posix()}")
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
        rel = self._rel(path, cwd)
        if rel is not None and not self._own(rel):
            self.reads.setdefault(rel, how)
        names_in = _INCLUDES.get(Path(full).suffix.lower())
        if names_in is None or (rel or "").startswith(statelib.PDK_PREFIX):
            return
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return
        for name in names_in(text):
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
    *(("msde", gate, "analog/state.json", "it takes only the block's name, "
       "which init writes once and which names the netlist file in its row")
      for gate in ("boundary", "macro_lib", "top_harden")),
    ("msde", "release", "analog/state.json", _RECORDS),
    ("msde", "release", "analog/reports", _RECORDS),
    ("msde", "release", "top/harden/runs/run/resolved.json", "it takes only "
     "the versions the run was made with, which pdk_version and the image "
     "decide"),
    *((skill, gate, f"reports/recorded/gate-{gate}.json", "the run before this "
       "one, whose QoR this run's is compared with: each pass rewrites it, so "
       "a row that named it would be stale at once")
      for skill, gate in (("vde", "harden"), ("msde", "top_harden"))),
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
    """A kind's path is the file, or a directory the file is in. A path that
    ends in `/*` holds the directory's own files and nothing below them."""
    if kind_path.endswith("/*"):
        return rel.rpartition("/")[0] == kind_path[:-2]
    return rel == kind_path or rel.startswith(kind_path.rstrip("/") + "/")


def _kind_path(kind: str, imap: dict, registry: dict | None) -> str:
    path = statelib.kind_path(kind, imap, registry)
    own = imap["artifact_kinds"][kind]["norm"] == "harden_own"
    return path + "/*" if own else path


def unlisted(skill: str, gate: str, ws: Path | str, reads: dict[str, str],
             imap: dict, registry: dict | None = None) -> list[dict]:
    """One `gate_read_unlisted` error per read no kind in the gate's row
    here holds and no ALLOWED entry excuses.

    Any PDK file counts as held by `pdk_version`: SOURCES names the PDK's
    commit, so a different PDK moves it. A kind holds its whole file, also
    when its norm drops a part (`spec_yaml_sans_formal`): which part a gate
    uses is not seen. A last run's file in a directory the gate writes
    (`gate_writes`) is its work, not an input, unless it has a kind of its
    own, as harden/info.yaml does."""
    ws = Path(ws)
    kinds = statelib.gate_inputs_here(ws, skill, gate, imap)
    writes = ((imap.get("gate_writes") or {}).get(skill) or {}).get(gate) or []
    paths = [_kind_path(k, imap, registry) for k in kinds]
    paths += allowed(skill, gate)
    if "pdk_version" in kinds:
        paths.append(statelib.PDK_PREFIX)
    made = [_kind_path(k, imap, registry) for k in writes]
    every = {_kind_path(k, imap, registry)
             for k in imap["artifact_kinds"]}

    def left_over(rel: str) -> bool:
        return any(holds(m, rel) and not any(
            p != m and holds(m, p) and holds(p, rel) for p in every)
            for m in made if m != rel)

    out = []
    for rel, how in sorted(reads.items()):
        if any(holds(p, rel) for p in paths) or left_over(rel):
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
