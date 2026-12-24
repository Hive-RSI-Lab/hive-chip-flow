#!/usr/bin/env python
"""check_env.py - the toolchain report (docs/design.md 1.2, "### M0.").

    check_env.py [--toolchain PATH] [--timeout SECONDS] [--out FILE]

Not a gate (no workspace, no violations list): a plain diagnostic, wired to
`eda check-env`, that answers one question - is the unpacked image usable,
right now, from this host - the way M0's done line asks: every tool's path
and version, the PDK version from ciel, and a smoke per row that proves the
tool actually launched rather than merely that a file exists at its path.
Every row runs through `eda` itself (bin/eda, this script's own sibling)
except the two that don't go through eda's dispatch table at all: the PDK
version, read straight off the ciel `current` file (see check_pdk), and
mcy, whose real script bin/eda's generic fallback cannot resolve (see
check_mcy) - both explain why in their own docstring rather than silently
special-casing.

A tool row that fails does not stop the others - the report always lists
every tool asked about, which is the point of a report meant to be read.

A tool that runs but at a version chip-flow was not tested with fails its
row too (TESTED_VERSIONS), and require_tested_tools() below makes the same
refusal for gate.py, so no gate reads such a tool's output. A new image has
passed checks on bad designs, and a new magic has moved extracted C by half,
with every tool launching cleanly.

CLI (checklib's contract): JSON to stdout or --out, no prompts, ASCII.
Exit 0 every row ok, 1 some row failed (a report, not a crash), 2 the
toolchain tree itself could not be resolved (operational error).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
REPO = ENGINE.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import checklib  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "check_env"
EDA_BIN = REPO / "bin" / "eda"
DEFAULT_TIMEOUT = 30.0

# name -> (eda args, a regex whose first match is the version string).
# Every one of these actually launches the tool through `eda` - the same
# loader-wrapping path a real gate uses - rather than just statting a path,
# so a row proves the tool runs on this host, not only that it exists.
CLI_TOOLS: dict[str, tuple[list[str], re.Pattern]] = {
    "yosys": (["yosys", "--version"], re.compile(r"Yosys \S+")),
    "sby": (["sby", "--version"], re.compile(r"SBY \S+")),
    "eqy": (["eqy", "--version"], re.compile(r"EQY \S+")),
    "kepler-formal": (["kepler-formal", "--version"],
                      re.compile(r"naja git hash: \S+")),
    "verilator": (["verilator", "--version"], re.compile(r"Verilator \S+")),
    # "14.0" alone is every development build of Icarus since 2025; the
    # snapshot in the last parentheses says which one this is
    "iverilog": (["iverilog", "-V"],
                 re.compile(r"Icarus Verilog version \S+ \(devel\) \(\S+\)")),
    "vvp": (["vvp", "-V"],
            re.compile(
                r"Icarus Verilog runtime version \S+ \(devel\) \(\S+\)")),
    "ngspice": (["ngspice", "--version"], re.compile(r"ngspice-\S+")),
    "openroad": (["openroad", "-version"], re.compile(r"\S+")),
    "sta": (["sta", "-version"], re.compile(r"\S+")),
    # LibreLane runs its own builds of the two, which it finds by bare name
    # on the PATH bin/eda gives a tool's children; `eda openroad` above is
    # another build. `env` finds them the same way.
    "openroad-librelane": (["env", "openroad", "-version"],
                           re.compile(r"\S+")),
    "sta-librelane": (["env", "sta", "-version"], re.compile(r"\S+")),
    "klayout": (["klayout", "-v"], re.compile(r"KLayout \S+")),
    # any -batch run prints this banner before touching a single command,
    # so "quit" alone is the cheapest invocation that still proves netgen
    # itself launched under the loader.
    "netgen": (["netgen", "-batch", "quit"], re.compile(r"Netgen \S+")),
    "slang": (["slang", "--version"], re.compile(r"slang version \S+")),
    "nextpnr-ice40": (["nextpnr-ice40", "--version"],
                      re.compile(r"Version nextpnr-[^\s)]+")),
    # smtbmc's solver, on a tool's PATH like LibreLane's two
    "yices": (["env", "yices-smt2", "--version"], re.compile(r"Yices \S+")),
    # asked with no input file: it prints its version and stops
    "FasterCap": (["FasterCap", "-v"], re.compile(r"FasterCap version \S+")),
    # writes a default.cvcrc where it runs, hence SCRATCH_CWD
    "cvc_rv": (["cvc_rv", "-v"], re.compile(r"Version \S+")),
    # kpex has no __version__, and `kpex --version` loads all of it for
    # seconds: the installed package's own metadata says the same.
    "kpex": (["python3", "-c", "from importlib.metadata import version; "
              "print('kpex', version('klayout-pex'))"],
             re.compile(r"kpex \S+")),
}
SCRATCH_CWD = ("cvc_rv",)

# magic has no --version flag; its own version is the reply to the "version"
# TCL command, fed on stdin like every other magic invocation in this repo
# (bin/eda's magic case always drops into the batch TCL interpreter, never
# takes a plain CLI flag).
MAGIC_ARGS = ["magic", "-noconsole"]
MAGIC_STDIN = "version\nquit -noprompt\n"
MAGIC_RE = re.compile(r"Version \S+ revision \S+")

# librelane and cocotb: `eda python -c "import X; print(X.__version__)"`,
# the same interpreter the flow's own scripts run under - this proves the
# import path check_env's own callers rely on, not just a binary somewhere
# in the tree.
# cocotbext-ams: engine/lib/cosimlib.py overrides its private internals and
# names the versions it was tested against (TESTED_AMS_VERSIONS); this row
# shows which one the toolchain carries.
PY_VERSION_TOOLS = {"librelane": "librelane", "cocotb": "cocotb",
                    "cocotbext-ams": "cocotbext.ams"}

# The combined python-import smoke M0's done line names outright:
# `eda python -c "import cocotb, librelane, klayout, gdsfactory"`. Kept as
# one row, not four, because that is the exact form M0 tests - a package
# that imports alone but not alongside the other three (a namespace or
# dependency clash) is exactly the failure this row exists to catch.
PY_IMPORT_SMOKE = ["cocotb", "librelane", "klayout", "gdsfactory"]

# mcy ships as foss/tools/yosys/bin/mcy, and foss/tools/bin/mcy is one of
# the image's own absolute symlinks (-> /foss/tools/yosys/bin/mcy) meant to
# resolve inside a real container. bin/eda's generic fallback re-roots that
# style of symlink at $T (see its case, "a symlink inside the tree
# resolving to /foss/..."), but only when EVERY path component up to the
# link resolves - here the very first component, /foss, does not exist on
# this host at all, so `readlink -f` fails closed and `eda mcy` cannot find
# it. Rather than teach the fallback a second re-rooting rule for a tool
# nothing else in this repo dispatches by name, this checks mcy at its real,
# already-known path directly. mcy is a `#!/usr/bin/env python3` click app
# with no --version of its own (bundled with, and versioned by, this yosys
# build) - `--help` is the smoke, and its own banner line is the "version".
MCY_REL = "foss/tools/yosys/bin/mcy"

# The versions chip-flow was tested with, as this script's rows read them:
# IIC-OSIC-TOOLS 2026.09 (bin/eda's default, which CI runs) and 2026.10 (the
# slow suite was run on it for #391; the checks added since then have only
# run on 2026.09). Every other version is refused, older or newer. 2026.11
# is not here: on it some checks pass bad designs (#560), its magic changes
# extraction (#635) and refuses some layouts (#646).
#
# To add one: run tests/check.sh, tests/check-slow.sh and
# tests/check-harden-faults.sh on that toolchain with the version added here
# on the same branch, and merge it only when they pass. There is no switch
# to skip this: a result from an untested tool must not look like any other.
# Each tool is held on its own, so a tested magic laid over the other
# tested image passes. icepack prints no version, so it is not held.
TESTED_VERSIONS: dict[str, tuple[str, ...]] = {
    "yosys": ("Yosys 0.69", "Yosys 0.70"),
    "sby": ("SBY v0.69-dirty", "SBY v0.70-dirty"),
    "eqy": ("EQY v0.69-dirty", "EQY v0.70-dirty"),
    "kepler-formal": ("naja git hash: 1d33c24c", "naja git hash: 545ebd99"),
    "verilator": ("Verilator 5.052",),
    "iverilog": (
        "Icarus Verilog version 14.0 (devel) (s20260301-477-gd1982fc7-dirty)",
        "Icarus Verilog version 14.0 (devel) (s20260301-579-g15d870a5-dirty)"),
    "vvp": (
        "Icarus Verilog runtime version 14.0 (devel) "
        "(s20260301-477-gd1982fc7-dirty)",
        "Icarus Verilog runtime version 14.0 (devel) "
        "(s20260301-579-g15d870a5-dirty)"),
    "ngspice": ("ngspice-47",),
    "openroad": ("26Q3-2443-g50432012f", "26Q4-407-geb14e40b7"),
    "sta": ("3.1.0",),
    "openroad-librelane": ("26Q1-1024-gdcf36133a",),
    "sta-librelane": ("2.7.0",),
    "klayout": ("KLayout 0.30.12",),
    "netgen": ("Netgen 1.5.323", "Netgen 1.5.324"),
    "slang": ("slang version 11.0.497+31a29606",
              "slang version 12.0.527+fd809bc2"),
    "nextpnr-ice40": ("Version nextpnr-0.11.1-31-g3edea68e",
                      "Version nextpnr-0.11.1-63-g44a6c739"),
    "yices": ("Yices 2.7.0",),
    "FasterCap": ("FasterCap version 6.0.7",),
    "cvc_rv": ("Version 1.1.7",),
    "kpex": ("kpex 0.4.4", "kpex 0.6.8"),
    "magic": ("Version 8.3 revision 684.", "Version 8.3 revision 685."),
    "librelane": ("3.1.0.dev3",),
    "cocotb": ("2.1.0",),
    # cosimlib.TESTED_AMS_VERSIONS, which a cosim run is held to as well;
    # tests/test_check_env.py keeps the two the same
    "cocotbext-ams": ("0.1.0",),
    "pdk-gf180mcuD": ("1689ac3f2dc763876eaf967227c7dfe831b031ae",),
}
# a gate waits longer than the report does for a tool to say its version: on
# a loaded box a slow answer must not become a refusal
GATE_TIMEOUT = 180.0

PDK_ROOT_REL = "foss/pdks"
PDK_CURRENT_REL = "foss/pdks/ciel/gf180mcu/current"
PDK_VERSIONS_REL = "foss/pdks/ciel/gf180mcu/versions"
PDK_LINK_REL = "foss/pdks/gf180mcuD"


def _env(toolchain: str | None) -> dict:
    env = dict(os.environ)
    if toolchain:
        env["EDA_TOOLCHAIN"] = toolchain
    return env


def _run_eda(args: list[str], timeout: float, toolchain: str | None,
            stdin_text: str | None = None, cwd: str | None = None):
    try:
        proc = subprocess.run(
            [str(EDA_BIN), *args], capture_output=True, text=True,
            timeout=timeout, input=stdin_text if stdin_text is not None else "",
            env=_env(toolchain), cwd=cwd)
        return proc, None
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout:g}s"
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _first_line(text: str, fallback: str) -> str:
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()
    return fallback


def resolve_toolchain_root(timeout: float, toolchain: str | None) -> Path:
    """Ask bin/eda for the toolchain root it would actually use - the ONE
    place `$HOME/.cc/toolchains/...` is the default (bin/eda's own `T=`
    line); nothing else in this repo repeats that literal."""
    proc, err = _run_eda(["--print-toolchain-root"], timeout, toolchain)
    if err or proc is None:
        raise CheckError(f"could not resolve the toolchain root: {err}")
    if proc.returncode != 0:
        raise CheckError(
            f"eda could not resolve a toolchain root: "
            f"{_first_line(proc.stderr or proc.stdout, 'no detail')}")
    root = proc.stdout.strip()
    if not root:
        raise CheckError("eda --print-toolchain-root printed nothing")
    return Path(root)


def check_cli_tool(name: str, args: list[str], pattern: re.Pattern,
                   timeout: float, toolchain: str | None) -> dict:
    if name in SCRATCH_CWD:
        with tempfile.TemporaryDirectory() as tmp:
            proc, err = _run_eda(args, timeout, toolchain, cwd=tmp)
    else:
        proc, err = _run_eda(args, timeout, toolchain)
    if err:
        return {"tool": name, "ok": False, "version": None, "detail": err}
    out = (proc.stdout or "") + (proc.stderr or "")
    m = pattern.search(out)
    version = m.group(0) if m else None
    detail = version or _first_line(out, f"exit {proc.returncode}, no output")
    return {"tool": name, "ok": version is not None, "version": version,
            "detail": detail}


def check_magic(timeout: float, toolchain: str | None) -> dict:
    proc, err = _run_eda(MAGIC_ARGS, timeout, toolchain,
                         stdin_text=MAGIC_STDIN)
    if err:
        return {"tool": "magic", "ok": False, "version": None, "detail": err}
    out = (proc.stdout or "") + (proc.stderr or "")
    m = MAGIC_RE.search(out)
    version = m.group(0) if m else None
    detail = version or _first_line(out, f"exit {proc.returncode}, no output")
    return {"tool": "magic", "ok": version is not None, "version": version,
            "detail": detail}


def check_py_version(name: str, module: str, timeout: float,
                     toolchain: str | None) -> dict:
    code = f"import {module}; print(getattr({module}, '__version__', ''))"
    proc, err = _run_eda(["python3", "-c", code], timeout, toolchain)
    if err:
        return {"tool": name, "ok": False, "version": None, "detail": err}
    out = (proc.stdout or "").strip()
    ok = proc.returncode == 0 and bool(out)
    detail = out if ok else _first_line(proc.stderr or proc.stdout,
                                        f"exit {proc.returncode}, no output")
    return {"tool": name, "ok": ok, "version": out or None, "detail": detail}


def check_py_import_smoke(modules: list[str], timeout: float,
                          toolchain: str | None) -> dict:
    code = "import " + ", ".join(modules)
    proc, err = _run_eda(["python3", "-c", code], timeout, toolchain)
    name = "python-imports"
    if err:
        return {"tool": name, "ok": False, "version": None, "detail": err}
    ok = proc.returncode == 0
    detail = (f"import {', '.join(modules)}" if ok else
             _first_line(proc.stderr or proc.stdout,
                        f"exit {proc.returncode}, no output"))
    return {"tool": name, "ok": ok, "version": None, "detail": detail}


def check_mcy(t_root: Path, timeout: float, toolchain: str | None) -> dict:
    real = t_root / MCY_REL
    if not real.is_file():
        return {"tool": "mcy", "ok": False, "version": None,
                "detail": f"not found at {real}"}
    proc, err = _run_eda(["python3", str(real), "--help"], timeout, toolchain)
    if err:
        return {"tool": "mcy", "ok": False, "version": None, "detail": err}
    out = (proc.stdout or "") + (proc.stderr or "")
    ok = proc.returncode == 0 and "Mutation Cover" in out
    detail = ("present, no --version of its own (bundled with this yosys "
              "build)") if ok else _first_line(out, f"exit {proc.returncode}")
    return {"tool": "mcy", "ok": ok, "version": None, "detail": detail}


def check_pdk(t_root: Path) -> dict:
    """The PDK the tools read. ciel's `current` names a commit, but magic,
    netgen and LibreLane open $PDK_ROOT/gf180mcuD, so the row holds only when
    that is this toolchain's own link and it leads to the named commit."""
    current = t_root / PDK_CURRENT_REL
    link = t_root / PDK_LINK_REL
    if not current.is_file():
        return {"tool": "pdk-gf180mcuD", "ok": False, "version": None,
                "detail": f"no {current}"}
    version = current.read_text(encoding="utf-8").strip()
    commit_dir = t_root / PDK_VERSIONS_REL / version / link.name
    pdk_root = os.environ.get("PDK_ROOT")
    ok = False
    if not version or not link.is_dir():
        detail = f"{link} missing or {current} is empty"
    elif link.resolve() != commit_dir.resolve():
        detail = (f"{link} leads to {link.resolve()}, not to the ciel commit "
                  f"{version} that {current} names")
    elif pdk_root and (Path(pdk_root).resolve()
                       != (t_root / PDK_ROOT_REL).resolve()):
        detail = (f"PDK_ROOT is {pdk_root}, not this toolchain's "
                  f"{t_root / PDK_ROOT_REL}, so its version is not known - "
                  "unset PDK_ROOT")
    else:
        ok = True
        detail = f"gf180mcuD -> ciel commit {version}"
    return {"tool": "pdk-gf180mcuD", "ok": ok, "version": version or None,
            "detail": detail}


def hold_to_tested(row: dict) -> dict:
    """`row`, failed if its tool answered with a version that is not in
    TESTED_VERSIONS. A row that already failed keeps its own detail, and a
    row with no version of its own (mcy, python-imports) has none to hold."""
    tested = TESTED_VERSIONS.get(row["tool"])
    if tested is None or not row["ok"] or row["version"] in tested:
        return row
    return {**row, "ok": False, "untested": True,
            "detail": f"{row['version']} is not a version chip-flow was "
                      f"tested with (tested: {', '.join(tested)})"}


def version_rows(t_root: Path, timeout: float, toolchain: str | None,
                 workers: int = 1) -> list[dict]:
    """One row per tool in TESTED_VERSIONS, each held to it."""
    asks = [lambda n=name, a=args, p=pattern:
            check_cli_tool(n, a, p, timeout, toolchain)
            for name, (args, pattern) in CLI_TOOLS.items()]
    asks.append(lambda: check_magic(timeout, toolchain))
    asks += [lambda n=name, m=module:
             check_py_version(n, m, timeout, toolchain)
             for name, module in PY_VERSION_TOOLS.items()]
    asks.append(lambda: check_pdk(t_root))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [hold_to_tested(r) for r in pool.map(lambda ask: ask(), asks)]


def build_report(toolchain: str | None, timeout: float) -> dict:
    t_root = resolve_toolchain_root(timeout, toolchain)
    rows = version_rows(t_root, timeout, toolchain)
    rows.append(check_mcy(t_root, timeout, toolchain))
    rows.append(check_py_import_smoke(PY_IMPORT_SMOKE, timeout, toolchain))
    failing = [r["tool"] for r in rows if not r["ok"]]
    return {
        "script": SCRIPT,
        "toolchain": str(t_root),
        "status": "pass" if not failing else "fail",
        "tools": rows,
        "failing": failing,
    }


@lru_cache(maxsize=None)
def _require_tested_tools(toolchain: str | None,
                          _pdk_root: str | None) -> None:
    t_root = resolve_toolchain_root(GATE_TIMEOUT, toolchain)
    refused = [f"{r['tool']}: {r['detail']}"
               for r in version_rows(t_root, GATE_TIMEOUT, toolchain, workers=4)
               if not r["ok"]]
    if refused:
        raise CheckError(
            "the toolchain's tools are not all known to be at versions "
            "chip-flow was tested with, so no gate runs on it: "
            f"{'; '.join(refused)}. Unset EDA_TOOLCHAIN or point it at a "
            "tested toolchain; `eda check-env` lists every tool. To move to a "
            "new version, follow the note above TESTED_VERSIONS in "
            "engine/scripts/check_env.py")


def require_tested_tools() -> None:
    """Raise CheckError unless every tool in TESTED_VERSIONS answers with a
    version chip-flow was tested with. gate.py calls this before it runs a
    check. A pass is remembered for the process, toolchain and PDK_ROOT; a
    refusal is not (lru_cache keeps no exception), so a tool that was too slow
    to answer once is asked again."""
    _require_tested_tools(os.environ.get("EDA_TOOLCHAIN"),
                          os.environ.get("PDK_ROOT"))


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--toolchain", help="override EDA_TOOLCHAIN")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                    help="per-tool subprocess timeout, seconds")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)
    payload = build_report(args.toolchain, args.timeout)
    return payload, args.out


def main(argv=None) -> int:
    checklib.utf8_stdout()
    try:
        payload, out = run(argv)
    except CheckError as exc:
        print(json.dumps({"script": SCRIPT, "status": "error",
                          "error": str(exc), "remediation": str(exc)}))
        return 2
    text = json.dumps(payload, indent=1)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0 if payload["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
