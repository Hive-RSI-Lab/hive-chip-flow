"""cocotblib.py - shared cocotb/Icarus plumbing for the digital gates that
actually simulate (sim, holdout, mutate - docs/design.md "### M2.").

Not named in docs/design.md 1.3's module list - that list ports /hwde's
KiCad-domain modules and names simlib as the ANALOG equivalent (ngspice
benches). Nothing in the design doc covers "build+run a directory of cocotb
tests over Icarus, parse pass/fail, and tell requirement tags apart from
test bodies" - sim, holdout and mutate all need exactly this, so it lives
here once rather than three times.

Requirement tagging convention (this module's own choice; docs/design.md
section 2 says only "every test carries the requirement ids it covers", not
the mechanism): a `# req: ID [ID2 ...]` comment on the line immediately
before a `@cocotb.test()` decorator tags that test with the requirement
id(s) it covers; several such lines stacked above one test (other comment
lines may sit between them) tag it with the union of their ids - UNLESS that decorator carries `expect_fail`/`expect_error`
(see scan_requirement_tags below): a test cocotb itself expects to fail
cannot silently stand in for a real pass.
"""
from __future__ import annotations

import ast
import hashlib
import os
import re
import signal
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path


SEED_MAX = 2**31 - 1


def sim_seed(spec: dict, test_dir: Path, override: int | None = None) -> int:
    """The random seed a cocotb run gets as COCOTB_RANDOM_SEED (#83). Left
    unset, cocotb seeds Python's `random` from the clock, so a seed-dependent
    failure reads as a flake and a recorded pass cannot be replayed. In order:
    `override` (a gate's --seed, the replay), spec `sim.seed`, else one drawn
    from the bench's own bytes, so it changes exactly when the bench does and
    every gate that runs the same bench (sim, glsim, cover, mutate) runs the
    same draw. Always in [0, 2**31-1]."""
    from checklib import CheckError
    if override is not None:
        seed, where = override, "--seed"
    else:
        sim = spec.get("sim")
        seed = sim.get("seed") if isinstance(sim, dict) else None
        where = "spec sim.seed"
    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, int) \
                or not 0 <= seed <= SEED_MAX:
            raise CheckError(f"{where} must be an integer from 0 to "
                             f"{SEED_MAX}, got {seed!r}")
        return seed
    return int.from_bytes(bench_digest(test_dir)[:4], "big") & SEED_MAX


def bench_digest(test_dir: Path) -> bytes:
    """sha256 over the bench's files (paths and bytes): what sim_seed draws
    from, and the testbench version a check_sim output record is kept
    under (simrecord, #360)."""
    h = hashlib.sha256()
    test_dir = Path(test_dir)
    for p in sorted(test_dir.rglob("*")):
        # what a run leaves in the bench dir (bytecode, the cover gate's
        # coverage.dat while it runs) is not the bench
        if (not p.is_file() or "__pycache__" in p.parts
                or p.suffix == ".pyc" or p.name == "coverage.dat"):
            continue
        h.update(p.relative_to(test_dir).as_posix().encode() + b"\0")
        h.update(p.read_bytes() + b"\0")
    return h.digest()


SEEDS_MAX = 100


def sim_seeds(spec: dict, override: int | None = None) -> int:
    """How many extra seeds the sim gate runs after its pinned one (#83):
    `override` (the gate's --seeds), else spec `sim.seeds`, else 0. A
    bench that draws random stimulus covers one draw per seed, so K > 0
    runs K more draws and a failure that only some seeds reach still
    fails the gate, named with the seed that reaches it."""
    from checklib import CheckError
    if override is not None:
        k, where = override, "--seeds"
    else:
        sim = spec.get("sim")
        k = sim.get("seeds", 0) if isinstance(sim, dict) else 0
        where = "spec sim.seeds"
    if isinstance(k, bool) or not isinstance(k, int) \
            or not 0 <= k <= SEEDS_MAX:
        raise CheckError(f"{where} must be an integer from 0 to "
                         f"{SEEDS_MAX}, got {k!r}")
    return k


def extra_seeds(base: int, k: int) -> list[int]:
    """The k seeds a multi-seed run adds to `base`: drawn from base alone,
    so one pinned seed always means the same regression, all distinct and
    none equal to base."""
    out: list[int] = []
    i = 0
    while len(out) < k:
        d = hashlib.sha256(f"{base}/{i}".encode()).digest()
        s = int.from_bytes(d[:4], "big") & SEED_MAX
        if s != base and s not in out:
            out.append(s)
        i += 1
    return out


def replay_command(script: str, seed: int, flag: str = "--seed") -> str:
    """The one line that reruns a gate on the same random draw."""
    return (f"bin/eda python engine/scripts/{script}.py --workspace <ws> "
            f"{flag} {seed}")


class CocotbTimeout(RuntimeError):
    """run_cocotb's build()+test() exceeded its wall-clock budget. Raised,
    never swallowed - a cosim bench wedged inside ngspice's shared library
    has no subprocess to time out on its own (there is no exit code at all,
    docs/spikes/dcosim.md), so without this a hang here hangs the gate
    forever."""

REQ_TAG_RE = re.compile(r"^\s*#\s*req:\s*(.+?)\s*$")
COCOTB_TEST_RE = re.compile(r"^\s*@cocotb\.test\(")
DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)\s*\(")
# `@cocotb.test(expect_fail=True)` / `expect_error=...`: cocotb's own xunit
# reporter (cocotb/regression.py _record_test_xfail) writes such a test's
# expected failure with NO <failure>/<error>/<skipped> child at all - by
# default (COCOTB_XFAIL_IN_RESULTS off) it is even written with status
# "passed", indistinguishable in results.xml from a real pass. Nothing in
# parse_results_xml below can ever catch that after the fact, so it is
# caught here instead, statically: a test decorated this way never gets its
# `# req:` comment attached, so it can never satisfy required coverage
# (check_sim.py) or be treated as a tagged holdout test (check_holdout.py).
EXPECT_FAILURE_RE = re.compile(r"\bexpect_(?:fail|error)\b")


def scan_requirement_tags(py_dir: Path) -> dict[str, set[str]]:
    """{test_function_name: {req_id, ...}} for every `@cocotb.test()`
    function under py_dir (non-recursive - test files live directly in tb/
    or holdout/) whose immediately preceding non-blank line is a `# req:
    ...` comment, with every stacked `# req:` line in the comment block above
    it counted, not only the last. A test with no such comment is simply absent here; callers
    decide whether that omission is itself a finding.

    A test decorated `expect_fail`/`expect_error` never gets its pending tag
    attached, whatever the decorator's own line span (the lookahead window
    below is the same one already used to find the `def` line, so both
    checks see the same text) - see EXPECT_FAILURE_RE's own comment for why."""
    tags: dict[str, set[str]] = {}
    if not py_dir.is_dir():
        return tags
    for py in sorted(py_dir.glob("*.py")):
        lines = py.read_text(encoding="utf-8", errors="replace").splitlines()
        pending: set[str] | None = None
        for i, line in enumerate(lines):
            m = REQ_TAG_RE.match(line)
            if m:
                # Stacked `# req:` lines above one test all count (ece298a
                # round 2, breakage 11: a second line used to replace the
                # first, silently dropping its ids from coverage).
                pending = (pending or set()) | set(m.group(1).split())
                continue
            if COCOTB_TEST_RE.match(line):
                window = lines[i:i + 4]
                expects_failure = any(EXPECT_FAILURE_RE.search(w) for w in window)
                for look in window:
                    dm = DEF_RE.match(look)
                    if dm:
                        if pending and not expects_failure:
                            tags.setdefault(dm.group(1), set()).update(pending)
                        break
                pending = None
                continue
            if line.strip() and not line.strip().startswith("#"):
                pending = None
    return tags


def test_modules(py_dir: Path) -> list[str]:
    """Module stems (`test_*.py`, cocotb/pytest convention) to hand to
    cocotb's runner as `test_module` - everything else under py_dir (a
    reference model, a shared helper) is support code the tests import, not
    a module cocotb should scan for @cocotb.test() itself."""
    if not py_dir.is_dir():
        return []
    return [p.stem for p in sorted(py_dir.glob("test_*.py"))]


def required_ids(spec: dict, checks: tuple[str, ...] = ("sim", "both")) -> set[str]:
    return {r["id"] for r in (spec.get("requirements") or [])
           if isinstance(r, dict) and r.get("check") in checks and r.get("id")}


def run_cocotb(build_dir: Path, test_dir: Path, sources: list[Path],
              hdl_toplevel: str, test_modules_: list[str], results_xml: Path,
              timescale: tuple[str, str] = ("1ns", "1ps"),
              timeout_s: float | None = None, waves: bool = False,
              stall_s: float | None = None,
              build_args: list[str] | None = None,
              seed: int | None = None,
              testcase: list[str] | None = None,
              simulator: str = "icarus") -> Path:
    """Build the design then run every module in test_modules_ as one cocotb
    regression over Icarus (or `simulator`, a cocotb runner name: cover's
    simdiff runs the same tests on both, #86). Returns the results.xml path (results_xml is
    pinned explicitly - concurrent callers, e.g. check_mutate.py running one
    mutant per task, must never share cocotb's own default path).

    log_file=build_dir/sim.log is passed to both build() and test(): without
    it, cocotb_tools.runner's own Simulator._execute runs iverilog/vvp with
    stdout=None, which inherits the CALLER's real stdout fd - the same fd a
    caller several layers up (gate.py --gate sim) later prints its JSON
    report to. Every line of iverilog/vvp/cocotb's own console output would
    land on that fd ahead of the JSON, so a consumer that runs gate.py as a
    subprocess and expects pure JSON on stdout gets unparsable noise instead
    (nothing here breaks: results are already read back from results_xml,
    never from this log).

    Every path handed to cocotb_tools.runner is resolved to absolute FIRST
    (found the hard way, M5): the runner's own Simulator._execute changes
    the real OS working directory before it spawns iverilog/vvp, so a
    caller's RELATIVE `results_xml` (or build_dir/test_dir) is no longer
    relative to the caller's own cwd by the time it is actually opened - it
    lands nested one more copy of the workspace's own relative prefix
    beneath test_dir (e.g. `tb/blocks/x/log/results.xml` instead of
    `blocks/x/log/results.xml`). That silently writes INSIDE `tb/` itself,
    a `dir_text`-hashed gate input, and staled every gate that reads `tb`
    on the very next hash check with no RTL/tb edit involved. Absolute
    paths make every one of these calls independent of whatever directory
    the runner is standing in at the moment it opens them.

    timeout_s, if given, bounds build()+test() together with a SIGALRM
    (Unix - matching bin/eda's own platform assumption; None, the default,
    changes nothing for existing callers). This is the only lever available
    for a co-simulation run: build()/test() call straight into cocotb's own
    Python API and ngspice's shared library, not a subprocess this module
    can attach a `timeout=` kwarg to or kill outright, so a real hang here
    (an ngspice shared-library co-sim wedged waiting on a sync point that
    never comes, say) would otherwise block forever with no exit code to
    time out on. CocotbTimeout propagates to the caller uncaught - check_
    *.py's cli_wrap (checklib.py) maps any exception to exit 2, the same
    "this gate did not run" contract a hang should report.

    stall_s, if given, ends the run sooner when it stops making progress:
    a watcher thread polls this process's children (iverilog, then vvp with
    the bench and ngspice inside it) with checklib.StallWatch, and when no
    child has used CPU, been runnable or been in disk wait for stall_s it
    raises CocotbTimeout
    the same way (timeout_s is then only a wall ceiling). A co-sim on a
    loaded box is slow, not hung, so a fixed wall alone called pll's
    working ~100 s co-sim a hang at 240 s.

    waves=True has cocotb dump `<build_dir>/<hdl_toplevel>.fst` (Icarus
    always gets -fst or -none, so never VCD); optimise.py's power metric
    is the one caller, and converts it with `eda fst2vcd`.

    build_args go to the Icarus compile: a gate-level run with SDF needs
    -gspecify -ginterconnect, or $sdf_annotate has no delays to write.

    seed, if given, is cocotb's COCOTB_RANDOM_SEED (sim_seed picks it for
    the gates); None leaves cocotb's own clock-drawn seed.

    testcase, if given, runs only those test functions (check_sim's waves
    re-run of the failing tests, #93); None runs every test."""
    from cocotb_tools.runner import get_runner
    build_dir = Path(build_dir).resolve()
    test_dir = Path(test_dir).resolve()
    sources = [Path(s).resolve() for s in sources]
    results_xml = Path(results_xml).resolve()
    runner = get_runner(simulator)
    log_file = str(build_dir / "sim.log")

    stalled: list[float] = []

    def _on_alarm(signum, frame):
        if stalled:
            raise CocotbTimeout(
                f"run_cocotb made no progress (no CPU used, nothing "
                f"runnable or in disk wait) for {stall_s:g}s, after "
                f"{stalled[0]:.0f}s of "
                f"wall: it is waiting, not working "
                f"(hdl_toplevel={hdl_toplevel!r})")
        raise CocotbTimeout(
            f"run_cocotb exceeded its {timeout_s:g}s wall-clock timeout "
            f"(hdl_toplevel={hdl_toplevel!r})")

    old_handler = None
    if timeout_s is not None or stall_s is not None:
        old_handler = signal.signal(signal.SIGALRM, _on_alarm)
    if timeout_s is not None:
        signal.alarm(max(1, int(timeout_s)))
    stop = threading.Event()
    watcher = None
    if stall_s is not None:
        watcher = threading.Thread(
            target=_watch_stall, daemon=True,
            args=(stall_s, stop, stalled, threading.main_thread().ident))
        watcher.start()
    try:
        runner.build(sources=[str(s) for s in sources], hdl_toplevel=hdl_toplevel,
                    build_dir=str(build_dir), waves=waves, timescale=timescale,
                    log_file=log_file, build_args=build_args or [])
        try:
            # cocotb_tools.runner.test() itself does sys.exit(1) when any
            # test in the run FAILED (mirroring a CLI tool's own exit code)
            # - by the time it does, results_xml is already written in
            # full, and a failing test is exactly the outcome this gate
            # exists to catch, so that exit is swallowed here and the
            # caller reads results_xml itself rather than trusting a bare
            # return code either way.
            return runner.test(hdl_toplevel=hdl_toplevel, test_module=test_modules_,
                               test_dir=str(test_dir), build_dir=str(build_dir),
                               results_xml=str(results_xml), waves=waves,
                               log_file=log_file, seed=seed,
                               testcase=list(testcase) if testcase else None)
        except SystemExit:
            return Path(results_xml)
    finally:
        stop.set()
        if watcher is not None:
            watcher.join()
        if old_handler is not None:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_handler)


def _watch_stall(stall_s: float, stop: threading.Event, stalled: list,
                 main_ident: int) -> None:
    """run_cocotb's watcher: once this process's children have made no
    progress for stall_s, note the wall time in stalled, interrupt the
    main thread with SIGALRM (its handler raises CocotbTimeout) and kill
    the children, which are waiting, not working."""
    import checklib
    start = time.monotonic()
    watch = checklib.StallWatch(os.getpid(), skip_self=True)
    while not stop.wait(checklib.STALL_POLL_S):
        if watch.poll() >= stall_s:
            stalled.append(time.monotonic() - start)
            signal.pthread_kill(main_ident, signal.SIGALRM)
            for pid, _ in watch.last:
                if pid != os.getpid():
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            return


_TIME_NS = {"fs": 1e-6, "ps": 1e-3, "ns": 1.0, "us": 1e3, "ms": 1e6,
            "s": 1e9}


def _sim_time_ns(tc, prop: str = "sim_time_stop") -> float | None:
    props = {p.attrib.get("name"): p.attrib.get("value")
             for p in tc.iter("property")}
    try:
        return float(props[prop]) * _TIME_NS[
            props.get("sim_time_unit") or "ns"]
    except (KeyError, TypeError, ValueError):
        return None


def parse_results_xml(xml_path: Path) -> dict[str, dict]:
    """{test_function_name: {"passed": bool, "skipped": bool, "message":
    str|None, "type": str|None, "traceback": str}} from a JUnit-shaped results.xml (cocotb_tools.runner's own
    output format - <testcase name="module.function"> with a
    <failure>/<error>/<skipped> child). Only the function part of `name` is
    kept, matching scan_requirement_tags's keys.

    A <skipped> testcase (cocotb.test(skip=True)) has neither <failure> nor
    <error>, so it used to fall through as "passed" here - a test that never
    ran would count as covering whatever requirement it was tagged with.
    Reported as passed=False, skipped=True instead; callers (check_sim.py,
    check_holdout.py) turn that into a `test_skipped` finding rather than
    `test_failed`/`holdout_failed`, since it never actually exercised
    anything."""
    out: dict[str, dict] = {}
    tree = ET.parse(xml_path)
    for tc in tree.iter("testcase"):
        name = tc.attrib.get("name", "")
        short = name.rsplit(".", 1)[-1]
        skip = tc.find("skipped")
        if skip is not None:
            out[short] = {
                "passed": False,
                "skipped": True,
                "message": (skip.attrib.get("message")
                           or (skip.text or "").strip() or None),
            }
            continue
        bad = tc.find("failure")
        if bad is None:
            bad = tc.find("error")
        out[short] = {
            "passed": bad is None,
            "skipped": False,
            "message": (bad.attrib.get("message") or (bad.text or "").strip()
                       if bad is not None else None),
            # the exception class and its traceback, for check_holdout's
            # stimulus-fault split; never put in a finding as they stand.
            "type": bad.attrib.get("type") if bad is not None else None,
            "traceback": (bad.text or "") if bad is not None else "",
            # when the test stopped, in ns (cocotb's sim_time_stop
            # property): a failing test's failure time, for its waves
            # window (#93)
            "sim_time_ns": _sim_time_ns(tc),
            # when it started (sim_time_start): where its slice of a
            # run-long output record begins (simrecord, #360)
            "sim_start_ns": _sim_time_ns(tc, "sim_time_start"),
            # the test's own wall time, in seconds (JUnit `time`): cover's
            # simdiff reports it per test per simulator (#86)
            "wall_s": _wall_s(tc),
        }
    return out


def _wall_s(tc) -> float | None:
    try:
        return float(tc.attrib["time"])
    except (KeyError, ValueError):
        return None


def reads_pad_reset_latency(modules: list[str], dirs: list[Path]) -> bool:
    """Whether a bench's test modules, or a plain module they import from
    `dirs`, import padreset or name the harness's latency net in code. A
    comment doesn't count. An import that is never called does: this reads
    the bench, it doesn't judge how it resets."""
    from ttlib import PAD_RESET_LATENCY_NET
    seen: set[str] = set()
    todo = list(modules)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        path = next((d / f"{name}.py" for d in dirs
                     if (d / f"{name}.py").is_file()), None)
        if path is None:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            imported = []
            if isinstance(node, ast.Import):
                imported = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported = [node.module]
            if "padreset" in imported:
                return True
            todo.extend(imported)
            if (isinstance(node, ast.Attribute)
                    and node.attr == PAD_RESET_LATENCY_NET) or (
                    isinstance(node, ast.Constant)
                    and node.value == PAD_RESET_LATENCY_NET):
                return True
    return False


# padreset's functions that wait out the latency (latency() reads the net)
_PADRESET_READERS = frozenset({"pad_reset", "latency"})


class _LatencyReaders:
    """Which functions of a bench read the pad reset latency (#521): a
    function reads it when its body names the harness latency net (an
    attribute, the string, or ttlib's PAD_RESET_LATENCY_NET), calls or
    passes padreset.pad_reset or padreset.latency, uses a module-level name
    set from the net, or uses a module-level function, class or method of
    the bench (or of a plain module it imports from `dirs`) that does, to
    any depth. A method is matched by name among the classes of the module
    and the modules it imports, so an unresolvable `obj.reset()` errs
    towards reading."""

    def __init__(self, dirs: list[Path]):
        from ttlib import PAD_RESET_LATENCY_NET
        self.net = PAD_RESET_LATENCY_NET
        self.dirs = list(dirs)
        self.infos: dict[str, dict | None] = {}
        self.memo: dict[tuple[str, str], bool] = {}

    def info(self, mod: str) -> dict | None:
        if mod not in self.infos:
            self.infos[mod] = self._read(mod)
        return self.infos[mod]

    def _read(self, mod: str) -> dict | None:
        path = next((d / f"{mod}.py" for d in self.dirs
                     if (d / f"{mod}.py").is_file()), None)
        if path is None:
            return None
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            return None
        defs, methods, mods, names, tainted = {}, {}, {}, {}, set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                defs[node.name] = node
            if isinstance(node, ast.ClassDef):
                for m in node.body:
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        methods.setdefault(m.name, []).append(m)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (node.targets if isinstance(node, ast.Assign)
                           else [node.target])
                if node.value is not None and self._names_net(node.value):
                    tainted.update(t.id for t in targets
                                   if isinstance(t, ast.Name))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        mods[a.asname] = a.name
                    else:
                        mods[a.name.split(".")[0]] = a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module:
                for a in node.names:
                    names[a.asname or a.name] = (node.module, a.name)
        return {"defs": defs, "methods": methods, "mods": mods,
                "names": names, "tainted": tainted}

    def _names_net(self, node: ast.AST) -> bool:
        return any(
            (isinstance(n, ast.Attribute) and n.attr == self.net)
            or (isinstance(n, ast.Constant) and n.value == self.net)
            for n in ast.walk(node))

    def reads(self, mod: str, name: str) -> bool:
        """Whether `name` in module `mod` reads the latency."""
        if mod == "padreset":
            return name in _PADRESET_READERS
        if mod == "ttlib":
            return name == "PAD_RESET_LATENCY_NET"
        key = (mod, name)
        if key in self.memo:
            return self.memo[key]
        self.memo[key] = False  # a cycle reads nothing new
        info = self.info(mod)
        hit = False
        if info is not None:
            if name in info["tainted"]:
                hit = True
            elif name in info["defs"]:
                hit = self.body_reads(mod, info["defs"][name])
            elif name in info["names"]:
                hit = self.reads(*info["names"][name])
        self.memo[key] = hit
        return hit

    def _method_reads(self, mod: str, attr: str) -> bool:
        info = self.info(mod)
        if info is None:
            return False
        near = [mod] + sorted(set(info["mods"].values())
                              | {m for m, _ in info["names"].values()})
        for m in near:
            mi = self.info(m) if m != mod else info
            if mi is None:
                continue
            for i, node in enumerate(mi["methods"].get(attr, ())):
                key = (m, f".{attr}#{i}")
                if key not in self.memo:
                    self.memo[key] = False
                    self.memo[key] = self.body_reads(m, node)
                if self.memo[key]:
                    return True
        return False

    def body_reads(self, mod: str, node: ast.AST) -> bool:
        info = self.info(mod) or {"defs": {}, "mods": {}, "names": {},
                                  "tainted": set(), "methods": {}}
        own = getattr(node, "name", None)
        for n in ast.walk(node):
            if isinstance(n, ast.Attribute) and n.attr == self.net:
                return True
            if isinstance(n, ast.Constant) and n.value == self.net:
                return True
            if isinstance(n, ast.Name) and n.id != own:
                if n.id in info["tainted"]:
                    return True
                if n.id in info["defs"] and self.reads(mod, n.id):
                    return True
                if n.id in info["names"] and self.reads(*info["names"][n.id]):
                    return True
            if isinstance(n, ast.Attribute):
                base = n.value
                if isinstance(base, ast.Name) and base.id in info["mods"]:
                    if self.reads(info["mods"][base.id], n.attr):
                        return True
                elif self._method_reads(mod, n.attr):
                    return True
        return False


def tests_reading_pad_reset_latency(tests: set[str], modules: list[str],
                                    dirs: list[Path]) -> set[str]:
    """Of `tests` (cocotb test function names, as parse_results_xml keys
    them), those that read the pad reset latency themselves or through a
    helper they use (#521): a test module importing padreset no longer
    vouches for a test in it that resets by hand. A test found in no module
    (a TestFactory's generated name, say) is judged by its whole bench, as
    reads_pad_reset_latency does."""
    readers = _LatencyReaders(dirs)
    whole = None
    out = set()
    for test in tests:
        homes = [m for m in modules
                 if (readers.info(m) or {"defs": {}})["defs"].get(test)]
        if homes:
            if any(readers.reads(m, test) for m in homes):
                out.add(test)
            continue
        if whole is None:
            whole = reads_pad_reset_latency(modules, dirs)
        if whole:
            out.add(test)
    return out


def ignore_pad_latency(results: dict, build_dir: Path, test_dir: Path,
                       block_sources: list[Path], top: str,
                       modules: list[str], search_dirs: list[Path],
                       seed: int | None = None) -> set[str]:
    """The failing tests of a run through the pad frame that fail because
    they never wait out the pad's reset latency: the test doesn't read it,
    itself or through a helper it uses (tests_reading_pad_reset_latency,
    judged per test since #521), and the same test passes driving the block
    directly. Costs a second simulation, only when such a test failed. A
    real design bug fails both runs, and a test that reads the latency
    keeps its plain failure, so a wrapper with a wrong latency still reads
    as a failed test."""
    failed = {name for name, res in results.items()
              if not res["passed"] and not res.get("skipped")}
    failed -= tests_reading_pad_reset_latency(failed, modules, search_dirs)
    if not failed:
        return set()
    direct_dir = Path(build_dir) / "no_pad"
    direct_dir.mkdir(parents=True, exist_ok=True)
    xml_path = run_cocotb(direct_dir, test_dir, block_sources, top, modules,
                          direct_dir / "results.xml", seed=seed)
    direct = parse_results_xml(xml_path)
    return {name for name in failed if direct.get(name, {}).get("passed")}
