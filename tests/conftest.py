"""Shared pytest config for the engine suite.

Registers the `slow` marker: a real-tool test (needs the eda image - sby,
yosys, verilator, mcy, cocotb) rather than a Python-side unit test.
CLAUDE.md keeps tests/check.sh under two minutes; tests/check-engine.sh
selects `-m "not slow"` to hold that budget, and tests/check-slow.sh runs
the `slow` set separately under its own, longer hang cap. Registered here
(rather than left implicit) so an unmarked use of `pytest.mark.slow` never
warns as unknown, and `pytest --markers` documents it."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Test scratch needs no durability: safelib skips fsync (tests/lib/
# scratch.sh sets it for the entry points; this covers a bare pytest, and
# the subprocesses the tests start inherit it). An explicit 0 keeps fsync.
os.environ.setdefault("CHIP_FLOW_NO_FSYNC", "1")


def pytest_addoption(parser) -> None:
    parser.addoption(
        "--corpus-shard", metavar="SHARD", default=None,
        help="run only the corpus fault tests of this shard "
        "(tests/test_corpus_faults.py's CORPUS_SHARDS; bin/chip-flow test "
        "SHARD); none of them is a refusal, not a pass")


def _select_corpus_shard(config, items) -> None:
    want = config.getoption("--corpus-shard")
    if want is None:
        return
    keep, drop = [], []
    for item in items:
        mark = item.get_closest_marker("corpus_shard")
        (keep if mark is not None and mark.args[0] == want else drop).append(item)
    if not keep:
        raise pytest.UsageError(
            f"--corpus-shard {want!r}: no corpus fault test is in that shard. "
            "Name one of tests/test_corpus_faults.py's CORPUS_SHARDS, and "
            "collect that file.")
    config.hook.pytest_deselected(items=drop)
    items[:] = keep


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "corpus_shard(name): the CI shard a corpus fault test runs in "
        "(tests/test_corpus_faults.py's CORPUS_SHARDS); --corpus-shard "
        "selects one",
    )
    config.addinivalue_line(
        "markers",
        "real_versions: a tests/test_jobs.py job that asks the real tools "
        "their versions (check_env.require_tested_tools)")
    config.addinivalue_line(
        "markers",
        "slow: a real-tool test that needs the eda image - excluded from "
        "tests/check-engine.sh's own run, covered by tests/check-slow.sh",
    )
    config.addinivalue_line(
        "markers",
        "harden_faults: a slow test that runs full LibreLane top hardens - "
        "excluded from tests/check-slow.sh, covered by "
        "tests/check-harden-faults.sh",
    )


import pytest  # noqa: E402


@pytest.fixture
def unlaunchable_eda(tmp_path, monkeypatch):
    """The three ade layout gates, wired to an `eda` launcher that does not
    exist: a fake PDK tree holding the deck, magic tech and netgen setup
    each gate checks for, a stub generator build, and layoutlib.EDA_BIN
    pointing at nothing. Returns the workspace. A gate run on it must come
    back red (exit 2), never pass on whatever an earlier run left in log/."""
    import sys
    from pathlib import Path

    engine = Path(__file__).resolve().parents[1] / "engine"
    for p in (engine / "scripts", engine / "lib"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    import layout_gen
    import layoutlib

    pdk = tmp_path / "pdk" / "gf180mcuD"
    deck = pdk / layoutlib.DRC_DECK_REL
    deck.parent.mkdir(parents=True)
    deck.write_text("# fake deck\n", encoding="utf-8")
    tech = pdk / "libs.tech" / "magic" / "gf180mcuD.tech"
    tech.parent.mkdir(parents=True)
    # a tech that already has every fix magic_tech makes, so it is used
    # as is
    tech.write_text(" calma MET1RES 110 11\n device msubcircuit pnp_10p00x10p00 pnp"
                    " *pdiff pwell,space/w a1>99.0 a1<101.0\n"
                    + "".join(f" device x {n} y\n"
                              for n in layoutlib._WELL_DIODE_NAMES)
                    + layoutlib._NSD_FIXED + layoutlib._SC_ANODE_FIXED
                    + layoutlib._PFET_EXPAND_FIXED
                    + layoutlib._MVPFET_EXPAND_FIXED, encoding="utf-8")
    setup = pdk / "libs.tech" / "netgen" / "gf180mcuD_setup.tcl"
    setup.parent.mkdir(parents=True)
    setup.write_text("# fake setup\n", encoding="utf-8")
    monkeypatch.setattr(layoutlib, "pdk_root", lambda: pdk)
    monkeypatch.setattr(layoutlib, "EDA_BIN", tmp_path / "no-such-eda")

    ws = tmp_path / "ws"
    for d in ("layout", "netlist", "layout_ref", "log/lvs", "log/pex_sim",
              "log/em_ir"):
        (ws / d).mkdir(parents=True)
    (ws / "state.json").write_text('{"block": "blk"}', encoding="utf-8")
    (ws / "netlist" / "blk.cir").write_text(
        ".subckt blk a b\nr1 a b 1k\n.ends\n", encoding="utf-8")
    (ws / "layout_ref" / "blk_pex_tb.cir").write_text(
        "* {pdk} {extracted}\n", encoding="utf-8")
    (ws / "layout_ref" / "blk_pex_tb.bounds.json").write_text(
        '{"measures": {"x": {"min": 0, "max": 1}}}', encoding="utf-8")
    # what a passing earlier run would have left behind in log/
    (ws / "log" / "analog_drc.lyrdb").write_text(
        "<report-database><items/></report-database>", encoding="utf-8")
    (ws / "log" / "lvs" / "netgen_lvs.log").write_text(
        "Final result: Circuits match uniquely.\n", encoding="utf-8")
    (ws / "log" / "lvs" / "blk.spice").write_text(
        ".subckt blk a b\nr1 a b 1k\n.ends\n", encoding="utf-8")

    gds = ws / "layout" / "blk.gds"
    gds.write_bytes(b"")
    monkeypatch.setattr(layout_gen, "build",
                        lambda ws_, block=None: (gds, "blk", None, {}))
    return ws


@pytest.fixture
def ngspice_timeouts(monkeypatch):
    """Every time limit simlib.run_ngspice is called with, in call order -
    the real run still happens (on the test's own fake eda), so a check's
    result is unchanged; only the limit it passed is recorded."""
    import sys
    from pathlib import Path

    lib = Path(__file__).resolve().parents[1] / "engine" / "lib"
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    import simlib

    seen: list[float] = []
    real = simlib.run_ngspice

    def recording(eda_bin, deck_path, cwd, timeout, **kw):
        seen.append(timeout)
        return real(eda_bin, deck_path, cwd, timeout, **kw)

    monkeypatch.setattr(simlib, "run_ngspice", recording)
    return seen


# The module's own (docs/upstream.md): upstream tests of files the module
# leaves out, skipped here with the reason.
NOT_CARRIED: dict[str, str] = {}


def pytest_collection_modifyitems(config, items):
    for item in items:
        why = NOT_CARRIED.get(item.nodeid)
        if why:
            item.add_marker(pytest.mark.skip(reason=why))
    _select_corpus_shard(config, items)


@pytest.fixture(autouse=True)
def _librelane_through_subprocess_run(monkeypatch):
    """check_harden runs LibreLane through checklib.run_group (a Popen in its
    own process group, #399); the unit tests fake subprocess.run for every
    tool call, so route the LibreLane call back through subprocess.run here.
    It imports check_harden itself: a test that imports it inside its body
    would otherwise miss the shim and reach the real flow.
    tests/test_check_harden.py tests run_librelane itself, directly."""
    import sys
    import subprocess
    from pathlib import Path
    engine = Path(__file__).resolve().parents[1] / "engine"
    for d in (engine / "lib", engine / "scripts"):
        if str(d) not in sys.path:
            sys.path.insert(0, str(d))
    import check_harden

    def via_run(cmd, cwd, timeout_s):
        return subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s)
    monkeypatch.setattr(check_harden, "LIBRELANE_RUN", via_run)


@pytest.fixture(autouse=True)
def _stub_layers_rc(request, monkeypatch):
    """The unit tests build harden configs against a fake PDK_ROOT with no
    PDK in it, so ttlib.layers_rc (which reads the PDK's LibreLane
    config.tcl, #398) is stubbed for them. Real-tool `slow` tests read the
    real PDK, and the layers_rc tests read a config.tcl of their own."""
    if request.node.get_closest_marker("slow") or \
            "layers_rc" in request.node.name:
        return
    import sys
    from pathlib import Path
    lib = Path(__file__).resolve().parents[1] / "engine" / "lib"
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    import ttlib
    monkeypatch.setattr(ttlib, "layers_rc", lambda pdk_dir: {"*": {}})


@pytest.fixture(autouse=True)
def _stub_sdc_lint(request, monkeypatch):
    """check_harden reads a design SDC with yosys and OpenSTA before
    LibreLane (#554); the unit tests fake every tool, so that read passes
    for them. Real-tool `slow` tests run it, and tests/test_sdclint.py's
    unit tests call its parts directly."""
    if request.node.get_closest_marker("slow"):
        return
    import check_harden
    monkeypatch.setattr(check_harden, "SDC_LINT", lambda *a, **k: [])


def pytest_runtest_teardown(item, nextitem):
    """gdsfactory keeps every cell a test builds in one global layout, and
    each later build pays for the pile (#649: the PLL generate tests took
    0.3 s alone but 1.5-3 s each late in the suite). Clear it after each
    test file that loaded gdsfactory, not after each test: one file's cases
    draw the same transistors again and again, and gdsfactory hands back the
    ones it has (#761). A test that needs a cell builds its own."""
    import sys
    if nextitem is not None and nextitem.path == item.path:
        return
    gf = sys.modules.get("gdsfactory")
    if gf is not None:
        gf.clear_cache()


@pytest.fixture(autouse=True)
def _committed_engine(monkeypatch):
    """Release refuses gates run on uncommitted engine edits (#434), which is
    what a developer's own tree has while they work, so tests that record and
    release in this process see one committed engine.
    tests/test_gate_engine_id.py puts the real reading back."""
    lib = str(Path(__file__).resolve().parents[1] / "engine" / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import statelib
    monkeypatch.setattr(statelib, "engine_id", lambda root=None: {
        "commit": "0" * 12, "tree": "0" * 12, "dirty": []})
