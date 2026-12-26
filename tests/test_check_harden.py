"""engine/scripts/check_harden.py: the harden gate (docs/design.md 1.5's
harden row, "### M4."). A real LibreLane run is the better part of a
lifetime for a unit test (tests/smoke-harden.sh runs the real thing, by
hand); every case here fakes `subprocess.run` (the same pattern
tests/test_jobs.py uses for its own detached-process cases) to prove
check_harden.py's OWN failure classification - "the rule the last review
enforced three times: a gate that didn't run is a refusal, never a pass" -
without needing the toolchain image at all.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import check_harden  # noqa: E402
import qorlib  # noqa: E402


# The unit tests' PDK_ROOT holds no SOURCES, so no open_pdks commit: a real
# toolchain's harden records one, and a record without it is an error (#556)
FAKE_PDK = {"name": "gf180mcuD", "open_pdks": "0" * 40, "ciel": None,
            "root": "/fake/pdk"}


@pytest.fixture(autouse=True)
def _fake_pdk_version(request, monkeypatch):
    if request.node.get_closest_marker("slow"):
        return
    monkeypatch.setattr(check_harden.statelib, "pdk_version",
                        lambda: dict(FAKE_PDK))


def make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "spec").mkdir(parents=True)
    (ws / "rtl" / "counter8.v").write_text(
        "module counter8(input wire clk, input wire rst, "
        "output reg [7:0] count);\n"
        "  always @(posedge clk) count <= rst ? 8'd0 : count + 8'd1;\n"
        "endmodule\n", encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(
        "top: counter8\n"
        "requirements: []\n"
        "ports:\n"
        "  clk: {dir: input, width: 1}\n"
        "  rst: {dir: input, width: 1}\n"
        "  count: {dir: output, width: 8}\n"
        "clock: {period_ns: 20, domains: [clk]}\n"
        "tt_pins:\n"
        "  clk: clk\n"
        "  rst: ~rst_n\n"
        "  count: uo_out[7:0]\n", encoding="utf-8")
    return ws


FAKE_VERSIONS = {"python": "3.1.0.dev3\n", "yosys": "Yosys 0.69 (git sha1 x)\n",
                 "openroad": "v2.0-fake\n"}

CLEAN_SIGNOFF_METRICS = {
    "antenna__violating__nets": 0, "route__antenna_violation__count": 0,
    "timing__drv__floating__nets": 0,
    "timing__unannotated_net_filtered__count": 0,
    "design__power_grid_violation__count": 0,
    "ir__drop__worst": 0.001, "ir__voltage__worst": 3.3,
}


CLEAN_CONNECTIVITY = subprocess.CompletedProcess(
    ["eda", "openroad"], 0, stdout="CONN_END\t80\n", stderr="")


def _fake_run_factory(librelane_behavior, connectivity=CLEAN_CONNECTIVITY):
    """librelane_behavior(cwd: Path) -> CompletedProcess-like namespace for
    the `eda librelane ...` call; the `--print-toolchain-root` call always
    succeeds with a fake path; the read of the final ODB's nets answers
    `connectivity`."""
    def fake_run(cmd, cwd=None, **kwargs):
        if "--print-toolchain-root" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="/fake/toolchain\n", stderr="")
        if str(check_harden.CONNECTIVITY_TCL) in cmd:
            return connectivity
        if cmd[1] in FAKE_VERSIONS:     # qorlib.env_versions (#65)
            return subprocess.CompletedProcess(cmd, 0, stdout=FAKE_VERSIONS[cmd[1]],
                                               stderr="")
        assert cmd[1] == "librelane", cmd
        return librelane_behavior(Path(cwd))
    return fake_run


def test_launcher_never_reached_librelane_is_an_error(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)

    def behavior(cwd):
        # no flow.log anywhere - exactly a launcher that never reached
        # LibreLane's own flow object (a bad arg, eda misconfigured).
        return subprocess.CompletedProcess(["eda"], 127, stdout="", stderr="not found")

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["status"] == "error"
    assert "never started" in out["error"]


def test_timeout_is_an_error_not_a_pass(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)

    def behavior(cwd):
        raise subprocess.TimeoutExpired(cmd=["eda", "librelane"], timeout=1.0)

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["status"] == "error"
    assert "timed out" in out["error"]
    # the limit names its source, so a caller whose own longer outer limit
    # never reached it can tell why (#399)
    assert "CHIP_FLOW_HARDEN_TIMEOUT_S unset" in out["error"]
    assert "process group was killed" in out["error"]


def test_a_timeout_replaces_the_last_pass_in_out(tmp_path, monkeypatch, capsys):
    """#399: a caller that reads only --out found no file, or the last run's."""
    ws = make_ws(tmp_path)

    def behavior(cwd):
        raise subprocess.TimeoutExpired(cmd=["eda", "librelane"], timeout=1.0)

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    report = tmp_path / "harden.json"
    report.write_text(json.dumps({"status": "pass"}), encoding="utf-8")
    code = check_harden.main(["--workspace", str(ws), "--out", str(report)])
    out = json.loads(report.read_text(encoding="utf-8"))
    assert code == 2, out
    assert out["status"] == "error"
    assert "timed out" in out["error"] and out["remediation"]
    assert json.loads(capsys.readouterr().out) == out


def test_timeout_source_names_where_the_limit_came_from():
    assert check_harden.timeout_source(5.0, {}) == "--timeout-s"
    assert (check_harden.timeout_source(None, {"CHIP_FLOW_HARDEN_TIMEOUT_S": "7200"})
            == "CHIP_FLOW_HARDEN_TIMEOUT_S=7200")
    assert "unset, default 3600s" in check_harden.timeout_source(None, {})


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie is dead for this purpose (nobody reaps the reparented child
    # until init gets to it)
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def _grandchild_cmd(pidfile: Path, parent_sleep: float, ignore_term: bool) -> list:
    """a parent that starts a long-sleeping grandchild (the openroad step
    LibreLane starts), writes its pid, then sleeps parent_sleep itself.
    sh and sleep, not python: the engine suite has a CPU budget."""
    # an ignored signal stays ignored across exec, so `sleep` keeps it
    trap = "trap '' TERM; " if ignore_term else ""
    script = (f"( {trap}exec sleep 300 ) & echo $! > '{pidfile}'; "
              f"sleep {parent_sleep}")
    return ["/bin/sh", "-c", script]


def _wait_dead(pid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


@pytest.mark.parametrize("ignore_term", [False, True])
def test_run_librelane_timeout_kills_the_grandchild(tmp_path, ignore_term):
    """#399: the limit used to kill only `eda`; the openroad grandchild kept
    running for hours. The group gets SIGKILL, so one that ignores SIGTERM
    dies too."""
    pidfile = tmp_path / "grandchild.pid"
    cmd = _grandchild_cmd(pidfile, parent_sleep=300, ignore_term=ignore_term)
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        check_harden.run_librelane(cmd, tmp_path, timeout_s=2.0)
    assert time.monotonic() - t0 < 20
    gc = int(pidfile.read_text())
    assert _wait_dead(gc, 5.0), f"grandchild {gc} outlived the timeout"


def test_run_librelane_kills_stragglers_after_a_clean_exit(tmp_path):
    """a parent that exits 0 but leaves a child behind leaves nothing"""
    pidfile = tmp_path / "grandchild.pid"
    cmd = _grandchild_cmd(pidfile, parent_sleep=0.2, ignore_term=False)
    proc = check_harden.run_librelane(cmd, tmp_path, timeout_s=30.0)
    assert proc.returncode == 0
    gc = int(pidfile.read_text())
    assert _wait_dead(gc, 5.0), f"grandchild {gc} outlived its parent's run"


def test_run_librelane_returns_output_like_subprocess_run(tmp_path):
    proc = check_harden.run_librelane(
        ["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], tmp_path,
        timeout_s=30.0)
    assert (proc.returncode, proc.stdout, proc.stderr) == (3, "out\n", "err\n")


@pytest.mark.parametrize("sig", ["TERM", "HUP"])
def test_signal_to_the_caller_kills_the_grandchild(tmp_path, sig):
    """an outer `timeout` or a signal to the caller's group: Python's default
    SIGTERM/SIGHUP handling skips every finally, so the cleanup has to come
    from run_group's guard, which sees the caller die. The caller here is a
    python running run_librelane; it is signalled once the grandchild is up."""
    pidfile = tmp_path / "grandchild.pid"
    cmd = _grandchild_cmd(pidfile, parent_sleep=300, ignore_term=True)
    code = (f"import sys; sys.path[:0] = [{str(SCRIPTS)!r}, "
            f"{str(ENGINE / 'lib')!r}]; import check_harden; "
            f"check_harden.run_librelane({cmd!r}, {str(tmp_path)!r}, 600.0)")
    caller = subprocess.Popen([sys.executable, "-c", code],
                              start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not (pidfile.exists() and pidfile.read_text().strip()):
            assert caller.poll() is None, "caller exited before the grandchild"
            assert time.monotonic() < deadline, "grandchild never started"
            time.sleep(0.05)
        gc = int(pidfile.read_text())
        os.killpg(caller.pid, getattr(signal, "SIG" + sig))
        caller.wait(timeout=10)
        assert _wait_dead(gc, 5.0), f"grandchild {gc} outlived SIG{sig} to its caller"
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait()


def test_failing_step_is_a_violation_not_an_error(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)

    def behavior(cwd):
        run_dir = cwd / "runs" / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "flow.log").write_text("... some steps ran ...\n", encoding="utf-8")
        (run_dir / "error.log").write_text(
            "ERROR: design too large for the tile\n", encoding="utf-8")
        return subprocess.CompletedProcess(["eda", "librelane"], 1, stdout="", stderr="")

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert out["status"] == "violations"
    kinds = {v["kind"] for v in out["violations"]}
    assert "flow_step_failed" in kinds
    assert "too large for the tile" in out["violations"][0]["msg"]


def test_exit_zero_with_missing_final_artifacts_is_a_violation(tmp_path, monkeypatch, capsys):
    # "a launcher/flow that silently drops output" - exit 0 proves nothing
    # on its own; check_harden.py must still look for the artifacts.
    ws = make_ws(tmp_path)

    def behavior(cwd):
        run_dir = cwd / "runs" / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "flow.log").write_text("Flow complete.\n", encoding="utf-8")
        # final/ deliberately left empty/missing
        return subprocess.CompletedProcess(["eda", "librelane"], 0, stdout="", stderr="")

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert out["status"] == "violations"
    kinds = {v["kind"] for v in out["violations"]}
    assert "harden_missing_artifact" in kinds


def test_pass_when_flow_completes_and_final_artifacts_exist(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)

    def behavior(cwd):
        run_dir = cwd / "runs" / "run"
        final = run_dir / "final"
        for fmt in check_harden.EXPECTED_FORMATS:
            if fmt == "metrics.json":
                (final / "metrics.json").parent.mkdir(parents=True, exist_ok=True)
                (final / "metrics.json").write_text(
                    json.dumps({"design__instance__count": 42,
                                **CLEAN_SIGNOFF_METRICS}), encoding="utf-8")
            else:
                d = final / fmt
                d.mkdir(parents=True, exist_ok=True)
                (d / f"tt_um_counter8.{fmt}").write_text("x", encoding="utf-8")
        (final / "odb").mkdir(parents=True, exist_ok=True)
        (final / "odb" / "tt_um_counter8.odb").write_text("x", encoding="utf-8")
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "flow.log").write_text("Flow complete.\n", encoding="utf-8")
        return subprocess.CompletedProcess(["eda", "librelane"], 0, stdout="", stderr="")

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["status"] == "pass"
    assert out["violations"] == []
    assert out["metrics"]["design__instance__count"] == 42
    # the full QoR record (#65): what the run wrote, what it did not
    # (missing, never 0), the versions it ran on and the config hash
    qor = out["qor"]
    assert qor["metrics"]["instance_count"] == 42
    assert qor["metrics"]["setup_ws"] is None
    assert "setup_ws" in qor["missing"]
    assert qor["versions"]["librelane"] == "3.1.0.dev3"
    assert qor["versions"]["yosys"] == "0.69"
    assert qor["versions"]["openroad"] == "v2.0-fake"
    assert re.fullmatch(r"[0-9a-f]{64}", qor["config_sha256"])


def test_no_tt_pins_refuses_before_touching_librelane(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    (ws / "spec" / "spec.yaml").write_text(
        "top: counter8\nrequirements: []\n"
        "ports: {clk: {dir: input, width: 1}}\n", encoding="utf-8")

    def behavior(cwd):
        raise AssertionError("librelane must never be invoked with no tt_pins")

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "tt_pins" in out["error"]



# ---------------------------------------------------------------------------
# harden/config.override.json: the per-design LibreLane layer merged last
# into the config.json check_harden.py regenerates on every run
# ---------------------------------------------------------------------------
def _failing_flow(cwd):
    run_dir = cwd / "runs" / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "flow.log").write_text("ran\n", encoding="utf-8")
    return subprocess.CompletedProcess(["eda", "librelane"], 1, stdout="", stderr="")


def test_override_key_lands_in_the_generated_config(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    (ws / "harden").mkdir()
    (ws / "harden" / "config.override.json").write_text(json.dumps(
        {"//": "counter8 misses setup by 0.06 ns at ss_125C",
         "RUN_POST_GRT_RESIZER_TIMING": 1, "PL_TARGET_DENSITY_PCT": 70}),
        encoding="utf-8")
    # a stale hand edit of config.json itself is still overwritten
    (ws / "harden" / "config.json").write_text('{"STALE": 1}', encoding="utf-8")
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(_failing_flow))
    check_harden.main(["--workspace", str(ws)])
    capsys.readouterr()
    config = json.loads((ws / "harden" / "config.json").read_text(encoding="utf-8"))
    assert config["RUN_POST_GRT_RESIZER_TIMING"] == 1
    assert config["PL_TARGET_DENSITY_PCT"] == 70  # beats the template default
    assert config["CLOCK_PERIOD"] == 20.0  # still the spec's
    assert "STALE" not in config and "//" not in config


@pytest.mark.parametrize("key,value", [
    ("CLOCK_PERIOD", 40),           # the spec's clock, never relaxed here
    ("RUN_KLAYOUT_DRC", 1),         # template "DO NOT CHANGE" block
    ("DIE_AREA", "0 0 900 900"),    # tile size, engine-owned
    ("VERILOG_FILES", ["x.v"]),     # engine-owned
])
def test_forbidden_override_key_is_refused_before_librelane(
        tmp_path, monkeypatch, capsys, key, value):
    ws = make_ws(tmp_path)
    (ws / "harden").mkdir()
    (ws / "harden" / "config.override.json").write_text(
        json.dumps({"RUN_POST_GRT_RESIZER_TIMING": 1, key: value}),
        encoding="utf-8")
    calls = []

    def behavior(cwd):
        calls.append(cwd)
        return _failing_flow(cwd)

    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["status"] == "error"
    assert key in out["error"] and key in out["remediation"]
    assert not calls, "librelane ran despite a refused override"
    assert not (ws / "harden" / "config.json").exists()


def test_non_object_override_is_refused(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    (ws / "harden").mkdir()
    (ws / "harden" / "config.override.json").write_text(
        '["RUN_POST_GRT_RESIZER_TIMING"]', encoding="utf-8")
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(_failing_flow))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "JSON object" in out["error"]


def test_override_only_edit_stales_harden(tmp_path):
    """config.json only changes AFTER a re-harden, so the override must be
    a harden input of its own - and harden_config_edit must name it."""
    import statelib
    ws = make_ws(tmp_path)
    (ws / "harden").mkdir()
    (ws / "harden" / "config.json").write_text('{"A": 1}', encoding="utf-8")
    imap = statelib.load_map()
    assert "harden_override" in imap["edit_classes"]["vde"][
        "harden_config_edit"]["mutates"]
    before = statelib.gate_input_hashes(ws, "vde", "harden", imap)
    assert before["harden_override"] is None
    entry = {"last": {"inputs": before}}
    assert statelib.gate_freshness(entry, before)["fresh"] is True

    override = ws / "harden" / "config.override.json"
    override.write_text('{"RUN_POST_GRT_RESIZER_TIMING": 1}', encoding="utf-8")
    after = statelib.gate_input_hashes(ws, "vde", "harden", imap)
    verdict = statelib.gate_freshness(entry, after)
    assert "harden_override" in verdict["changed_inputs"]
    assert verdict["fresh"] is False

    entry = {"last": {"inputs": after}}
    override.write_text('{"RUN_POST_GRT_RESIZER_TIMING": 0}', encoding="utf-8")
    verdict = statelib.gate_freshness(
        entry, statelib.gate_input_hashes(ws, "vde", "harden", imap))
    assert verdict["changed_inputs"] == ["harden_override"]

# ---------------------------------------------------------------------------
# real toolchain: the harden job's own kill-halfway-then-restart case
# (docs/design.md 1.7's done criterion), chained straight into the five
# downstream gates on the SAME real hardened output - one real LibreLane
# run pays for both proofs instead of two (tests/check-slow.sh's 900s cap
# is shared with M3's own slow suite).
# ---------------------------------------------------------------------------
import os  # noqa: E402
import signal  # noqa: E402
import time  # noqa: E402


REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_COUNTER8 = REPO_ROOT / "corpus" / "vde" / "counter8"


def _poll_until_not_running(jobs_mod, ws: Path, job_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = jobs_mod.status(ws, job_id, False)[job_id]
        if last["status"] != "running":
            return last
        time.sleep(1.0)
    raise TimeoutError(f"job {job_id} still {last}")


def make_real_counter8_ws(tmp_path: Path) -> Path:
    """A full copy of the counter rung (spec, rtl, tb, holdout, formal) -
    the same one faults.py builds, so every digital gate has its inputs and
    release can be asked at the end."""
    import faults
    return faults.make_scratch_workspace(tmp_path, CORPUS_COUNTER8, "vde",
                                         "counter8")


def _gate_passes(ws: Path, name: str, out_dir: Path) -> dict:
    """Run one gate through gate.py, which records it in state.json, and
    return its result."""
    import gate as gate_mod
    import json as _json
    out = out_dir / f"gate-{name}.json"
    code = gate_mod.main(["--gate", name, "--workspace", str(ws),
                          "--skill", "vde", "--out", str(out)])
    result = _json.loads(out.read_text(encoding="utf-8"))
    assert code == 0 and result["status"] == "pass", f"{name}: {result}"
    return result


@pytest.mark.slow
def test_harden_job_killed_halfway_reports_dead_then_restart_finishes_and_signoff_passes(
        tmp_path):
    """The real end-to-end M4 proof: start `harden` as a real job through
    jobs.py, SIGKILL its whole process group partway through (a real
    LibreLane run, not a fake sleep), confirm jobs.py reports it `dead`
    (never stuck at `running` forever), restart the SAME gate, confirm it
    reaches `done` with the gate recorded `pass`, then run timing/drc/lvs/
    glsim/lec/precheck for real against that hardened output and confirm every
    one passes on the untouched design - gates.yaml's own criteria, checked
    against the real toolchain, not a fake subprocess."""
    import jobs as jobs_mod
    import check_release
    import state as state_mod
    from test_ttship import plant_drift_verdict

    # the pipeline from gates.yaml itself (#676): a hand list here fell
    # behind when fpga, reset_indep and xprop joined, and release refused.
    order = [g for _, g in state_mod.applicable_gate_order("vde")]
    assert order[-1] == "release", order
    before_harden = order[:order.index("harden")]
    after_harden = order[order.index("harden") + 1:-1]

    ws = make_real_counter8_ws(tmp_path)
    out_dir = tmp_path / "gate-results"
    out_dir.mkdir()
    # every digital gate before harden, in pipeline order, recorded - so the
    # release check at the end sees the whole pipeline fresh, not just M4.
    for name in before_harden:
        _gate_passes(ws, name, out_dir)

    rec = jobs_mod.start("harden", ws, "vde", None, None)
    pid = rec["pid"]
    # give LibreLane real time to get well into the flow (past synthesis)
    # before killing it - the point is a genuine mid-flight kill, not a
    # race against the launcher's own startup.
    deadline = time.monotonic() + 90
    run_dir = ws / "harden" / "runs" / "run"
    while time.monotonic() < deadline and not (run_dir / "06-yosys-synthesis").is_dir():
        time.sleep(2)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    killed = _poll_until_not_running(jobs_mod, ws, rec["job"], timeout=30.0)
    assert killed["status"] == "dead", killed

    restart = jobs_mod.start("harden", ws, "vde", None, None)
    finished = _poll_until_not_running(jobs_mod, ws, restart["job"], timeout=600.0)
    assert finished["status"] == "done", finished

    import json as _json
    state = _json.loads((ws / "state.json").read_text(encoding="utf-8"))
    assert state["gates"]["harden"]["status"] == "pass", state["gates"].get("harden")

    # Regression for a real bug: timing/drc/lvs each once wrote their own
    # scratch/report files straight into harden/runs/run/final/, the exact
    # tree the "harden" artifact-kind's dir_text hash recursively covers
    # (invalidation.yaml). Any gate's own bookkeeping writes there silently
    # mutated that hash for every OTHER gate that also depends on "harden"
    # (drc, lvs, glsim, precheck, release), staling a sibling's already-
    # recorded pass even though it genuinely ran - surfaced only by a real
    # `release` run failing with "stale: input changed... (harden)" right
    # after every individual gate had just passed. Snapshotting the hash
    # around each real run below fails the moment any of them regresses to
    # writing inside harden/ again, without needing a full release run.
    import statelib
    imap = statelib.load_map()
    for name in after_harden:
        _, before = statelib.hash_kind(ws, "harden", imap)
        # through gate.py (it runs check_<name> and records the pass) so
        # release below sees each one recorded.
        _gate_passes(ws, name, out_dir)
        _, after = statelib.hash_kind(ws, "harden", imap)
        assert after == before, (
            f"{name}: running this gate changed the 'harden' artifact-kind "
            "hash - it wrote a scratch/report file inside harden/ instead "
            "of ws/log/<gate>_work/, which would falsely stale every "
            "sibling gate that also reads 'harden'")

    # docs/design.md's M4 done-criterion: release passes on the counter with
    # every digital gate fresh. check_release reads state.json's recorded
    # results through attest.build, so this fails if any gate above did not
    # record, or if a later gate staled an earlier one's inputs.
    fresh, _ = state_mod.run(["freshness", "--workspace", str(ws)])
    stale = {g: v for g, v in fresh["gates"].items()
             if g != "release" and not v.get("fresh")}
    assert not stale, stale
    # release also wants today's upstream-precheck drift verdict (#512).
    # precheck_drift.py asks GitHub, so a fresh pass for VENDORED.md's pin
    # is written as precheck_drift.py --out writes one; release judges it
    # exactly as a real one, and test_release_manifest covers the refusals.
    plant_drift_verdict(ws)
    release_out = out_dir / "release.json"
    code = check_release.main(["--workspace", str(ws), "--out", str(release_out)])
    release = _json.loads(release_out.read_text(encoding="utf-8"))
    assert code == 0 and release["status"] == "pass", release


def _multi_clock_ws(tmp_path):
    ws = make_ws(tmp_path)
    spec = ws / "spec" / "spec.yaml"
    spec.write_text(spec.read_text(encoding="utf-8").replace(
        "clock: {period_ns: 20, domains: [clk]}\n",
        "clock: {period_ns: 20, domains: [clk, vco], primary: clk}\n").replace(
        "  rst: {dir: input, width: 1}\n",
        "  rst: {dir: input, width: 1}\n  vco: {dir: input, width: 1}\n").replace(
        "  rst: ~rst_n\n", "  rst: ~rst_n\n  vco: ui_in[3]\n"),
        encoding="utf-8")
    return ws


def test_multi_clock_without_a_design_sdc_is_refused_before_librelane(
        tmp_path, monkeypatch, capsys):
    ws = _multi_clock_ws(tmp_path)

    def behavior(cwd):
        raise AssertionError("librelane must not run")

    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "constraints.sdc does not exist" in out["error"]
    assert not (ws / "harden" / "config.json").exists()


def test_multi_clock_with_a_design_sdc_reaches_librelane_on_flow_sdc(
        tmp_path, monkeypatch, capsys):
    ws = _multi_clock_ws(tmp_path)
    (ws / "harden").mkdir()
    (ws / "harden" / "constraints.sdc").write_text(
        "create_clock -name vco -period 3 [get_ports {ui_in[3]}]\n",
        encoding="utf-8")
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(_failing_flow))
    check_harden.main(["--workspace", str(ws)])
    capsys.readouterr()
    text = (ws / "harden" / "config.json").read_text()
    config = json.loads(text)
    # by LibreLane's design directory (harden/), never this machine's path
    assert config["PNR_SDC_FILE"] == config["SIGNOFF_SDC_FILE"] == "dir::flow.sdc"
    assert config["CLOCK_PORT"] == "clk"
    assert str(tmp_path) not in text
    assert all(v.startswith("dir::") for v in config["VERILOG_FILES"])


def test_design_sdc_edit_stales_harden(tmp_path):
    import statelib
    ws = make_ws(tmp_path)
    (ws / "harden").mkdir()
    imap = statelib.load_map()
    assert "harden_sdc" in imap["edit_classes"]["vde"][
        "harden_config_edit"]["mutates"]
    before = statelib.gate_input_hashes(ws, "vde", "harden", imap)
    assert before["harden_sdc"] is None
    entry = {"last": {"inputs": before}}
    (ws / "harden" / "constraints.sdc").write_text("# x\n", encoding="utf-8")
    after = statelib.gate_input_hashes(ws, "vde", "harden", imap)
    verdict = statelib.gate_freshness(entry, after)
    assert "harden_sdc" in verdict["changed_inputs"]
    assert verdict["fresh"] is False


TWO_CLOCK_RTL = """\
module twoclk(input wire clk, input wire aux, input wire rst,
              output reg [3:0] count, output reg [3:0] aux_count);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
  always @(posedge aux) aux_count <= rst ? 4'd0 : aux_count + 4'd1;
endmodule
"""
TWO_CLOCK_SPEC = """\
top: twoclk
requirements: []
ports:
  clk: {dir: input, width: 1}
  aux: {dir: input, width: 1}
  rst: {dir: input, width: 1}
  count: {dir: output, width: 4}
  aux_count: {dir: output, width: 4}
clock: {period_ns: 20, domains: [clk, aux], primary: clk}
tt_pins:
  clk: clk
  aux: ui_in[3]
  rst: ~rst_n
  count: uo_out[3:0]
  aux_count: uo_out[7:4]
"""


@pytest.mark.slow
def test_two_clock_harden_and_timing_run_on_the_design_sdc(tmp_path):
    """A real LibreLane run of a block with two clock domains: harden runs
    on flow.sdc (base SDC + harden/constraints.sdc), final/sdc carries the
    design's second clock, and the timing gate, reading flow.sdc per corner
    under the run's resolved config, passes on the same constraints."""
    import check_timing
    ws = tmp_path / "ws"
    for sub in ("rtl", "spec", "harden"):
        (ws / sub).mkdir(parents=True)
    (ws / "rtl" / "twoclk.v").write_text(TWO_CLOCK_RTL, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(TWO_CLOCK_SPEC, encoding="utf-8")
    (ws / "harden" / "constraints.sdc").write_text(
        "create_clock -name aux -period 25 [get_ports {ui_in[3]}]\n"
        "set_clock_groups -asynchronous -group [get_clocks clk] "
        "-group [get_clocks aux]\n", encoding="utf-8")
    payload, _ = check_harden.run(["--workspace", str(ws)])
    assert payload["status"] == "pass", payload
    final_sdc = (ws / "harden" / "runs" / "run" / "final" / "sdc"
                 / "tt_um_twoclk.sdc").read_text(encoding="utf-8")
    assert re.search(r"create_clock -name aux -period 25", final_sdc)
    assert re.search(r"create_clock -name clk -period 20", final_sdc)
    timing, _ = check_timing.run(["--workspace", str(ws)])
    # pex_mismatch is error severity (#395), so the two extractions must
    # agree on this design too: no finding of any kind
    assert timing["status"] == "pass", timing
    assert not timing.get("violations"), timing


# --- QoR baseline (#152) ---------------------------------------------------

def _clean_behavior(extra_metrics):
    """A completed flow whose final/metrics.json carries `extra_metrics`."""
    def behavior(cwd):
        run_dir = cwd / "runs" / "run"
        final = run_dir / "final"
        for fmt in check_harden.EXPECTED_FORMATS:
            if fmt == "metrics.json":
                final.mkdir(parents=True, exist_ok=True)
                (final / "metrics.json").write_text(json.dumps(
                    {"design__instance__count": 42, **CLEAN_SIGNOFF_METRICS,
                     **extra_metrics}), encoding="utf-8")
            else:
                d = final / fmt
                d.mkdir(parents=True, exist_ok=True)
                (d / f"tt_um_counter8.{fmt}").write_text("x", encoding="utf-8")
        (final / "odb").mkdir(parents=True, exist_ok=True)
        (final / "odb" / "tt_um_counter8.odb").write_text("x", encoding="utf-8")
        (run_dir / "flow.log").write_text("Flow complete.\n", encoding="utf-8")
        return subprocess.CompletedProcess(["eda", "librelane"], 0, stdout="", stderr="")
    return behavior


def _harden(ws, monkeypatch, capsys, setup_ws):
    import shutil
    shutil.rmtree(ws / "runs", ignore_errors=True)
    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(
        _clean_behavior({"timing__setup__ws": setup_ws})))
    code = check_harden.main(["--workspace", str(ws)])
    return code, json.loads(capsys.readouterr().out)


def _record(ws, report, status="pass", ts="2026-11-01T00:00:00Z"):
    """What gate.py's write_recorded_copy leaves: the gate result, the
    check's extra keys under facts."""
    rec = ws / "reports" / "recorded"
    rec.mkdir(parents=True, exist_ok=True)
    facts = {k: report[k] for k in ("qor", "qor_diff") if k in report}
    (rec / "gate-harden.json").write_text(json.dumps({
        "gate": "harden", "status": status, "recorded_ts": ts,
        "facts": facts}), encoding="utf-8")


def _gate(report):
    import gate
    return gate.evaluate("harden", gate.load_gates(gate.DEFAULT_GATES)["vde"]["harden"],
                         report)


def test_first_harden_says_no_baseline(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    code, out = _harden(ws, monkeypatch, capsys, 1.0)
    assert code == 0 and out["violations"] == []
    d = out["qor_diff"]
    assert d["baseline"] == "none" and "no baseline" in d["summary"]
    assert "no regressions" not in d["summary"]


def test_a_baseline_without_qor_is_not_clean(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    rec = ws / "reports" / "recorded"
    rec.mkdir(parents=True)
    (rec / "gate-harden.json").write_text(json.dumps(
        {"gate": "harden", "status": "pass", "facts": {}}), encoding="utf-8")
    code, out = _harden(ws, monkeypatch, capsys, 1.0)
    d = out["qor_diff"]
    assert d["baseline"] == "no_qor" and "baseline has no QoR" in d["summary"]
    assert "regressions" not in d
    # #556: compared with nothing is an error, not a clean harden
    v = [x for x in out["violations"] if x["kind"] == "qor_baseline_missing"]
    assert len(v) == 1 and v[0]["severity"] == "error", out["violations"]
    assert v[0]["refs"] == ["gate-harden.json"]
    assert "reports/recorded/gate-harden.json" in v[0]["msg"]
    assert code == 1 and _gate(out)["status"] != "pass"


def test_a_failed_run_against_a_no_qor_baseline_stays_no_qor(
        tmp_path, monkeypatch, capsys):
    """#556: failing once does not clear the missing baseline."""
    ws = make_ws(tmp_path)
    rec = ws / "reports" / "recorded"
    rec.mkdir(parents=True)
    (rec / "gate-harden.json").write_text(json.dumps(
        {"gate": "harden", "status": "pass", "facts": {}}), encoding="utf-8")
    _, first = _harden(ws, monkeypatch, capsys, 1.0)
    _record(ws, first, status="fail", ts="2026-11-02T00:00:00Z")
    code, nxt = _harden(ws, monkeypatch, capsys, 1.0)
    assert nxt["qor_diff"]["baseline"] == "no_qor"
    assert "qor_baseline_missing" in {
        x["kind"] for x in nxt["violations"]}
    assert code == 1


def test_a_first_harden_has_no_qor_record_error(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    code, out = _harden(ws, monkeypatch, capsys, 1.0)
    assert code == 0 and out["qor_diff"]["baseline"] == "none"
    assert qorlib.record_gaps(out["qor"]) == []


@pytest.mark.parametrize("gap", ["versions.yosys", "versions.pdk"])
def test_a_record_with_no_version_is_an_error(
        tmp_path, monkeypatch, capsys, gap):
    """#556: a harden whose QoR record has no tool or PDK version cannot
    be replayed or fairly compared, so it is not clean."""
    ws = make_ws(tmp_path)
    if gap == "versions.pdk":
        monkeypatch.setattr(
            check_harden.statelib, "pdk_version",
            lambda: dict(FAKE_PDK, open_pdks=None))
    else:
        monkeypatch.setitem(FAKE_VERSIONS, "yosys", "")
    code, out = _harden(ws, monkeypatch, capsys, 1.0)
    v = [x for x in out["violations"] if x["kind"] == "qor_record_missing"]
    assert len(v) == 1 and v[0]["severity"] == "error", out["violations"]
    assert v[0]["refs"] == [gap]
    assert code == 1 and _gate(out)["status"] != "pass"


def test_rerecorded_harden_with_worse_slack_shows_the_regression(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    _, first = _harden(ws, monkeypatch, capsys, 1.0)
    _record(ws, first)
    # the same slack again: compared, clean
    code, same = _harden(ws, monkeypatch, capsys, 1.0)
    assert code == 0 and same["qor_diff"]["baseline"] == "recorded"
    assert same["qor_diff"]["regressions"] == []
    assert same["qor_diff"]["summary"].startswith("no regressions in ")
    assert same["qor_diff"]["compared"] > 0
    # worse setup slack: a regression in qor_diff, a warning that the gate
    # passes (the report has a violation, so the check exits 1)
    code, worse = _harden(ws, monkeypatch, capsys, 0.5)
    d = worse["qor_diff"]
    assert [r["metric"] for r in d["regressions"]] == ["setup_ws"]
    assert d["regressions"][0]["old"] == 1.0 and d["regressions"][0]["new"] == 0.5
    assert d["baseline_ts"] == "2026-11-01T00:00:00Z"
    assert "setup_ws 1.0 -> 0.5" in d["summary"]
    v = [x for x in worse["violations"] if x["kind"] == "qor_regression"]
    assert len(v) == 1 and v[0]["severity"] == "warning"
    assert code == 1
    assert _gate(worse)["status"] == "pass"


def test_spec_opt_in_makes_a_regression_fail(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    import yaml
    spec_path = ws / "spec" / "spec.yaml"
    spec = yaml.safe_load(spec_path.read_text())
    spec["harden_signoff"] = {"qor_regressions": "error"}
    spec_path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    _, first = _harden(ws, monkeypatch, capsys, 1.0)
    _record(ws, first)
    code, worse = _harden(ws, monkeypatch, capsys, 0.5)
    v = [x for x in worse["violations"] if x["kind"] == "qor_regression"]
    assert len(v) == 1 and v[0]["severity"] == "error"
    assert _gate(worse)["status"] != "pass"


def test_a_bad_qor_regressions_value_is_malformed(tmp_path):
    from speclib import harden_signoff
    assert harden_signoff({"harden_signoff": {"qor_regressions": "warning"}}) == \
        {"qor_regressions": "warning"}
    assert harden_signoff({"harden_signoff": {"qor_regressions": "loud"}}) is None


def test_a_failed_record_carries_the_last_passing_baseline(
        tmp_path, monkeypatch, capsys):
    """A failed attempt between two hardens is no baseline: the next run is
    compared with the last passing one, which the failed record carries."""
    ws = make_ws(tmp_path)
    _, good = _harden(ws, monkeypatch, capsys, 1.0)
    _record(ws, good)
    _, bad = _harden(ws, monkeypatch, capsys, 0.2)
    _record(ws, {"qor": bad["qor"], "qor_diff": bad["qor_diff"]},
            status="fail", ts="2026-11-02T00:00:00Z")
    code, nxt = _harden(ws, monkeypatch, capsys, 0.5)
    d = nxt["qor_diff"]
    assert d["baseline_ts"] == "2026-11-01T00:00:00Z"
    assert [(r["old"], r["new"]) for r in d["regressions"]] == [(1.0, 0.5)]


def test_only_failed_records_compare_nothing(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    _, bad = _harden(ws, monkeypatch, capsys, 0.2)
    _record(ws, {"qor": bad["qor"]}, status="fail")
    _, out = _harden(ws, monkeypatch, capsys, 0.5)
    d = out["qor_diff"]
    assert d["baseline"] == "failed_only" and "nothing compared" in d["summary"]
    assert "regressions" not in d


@pytest.mark.parametrize("text", ["{not json", "[1, 2]"])
def test_an_unreadable_baseline_says_so(tmp_path, monkeypatch, capsys, text):
    ws = make_ws(tmp_path)
    rec = ws / "reports" / "recorded"
    rec.mkdir(parents=True)
    (rec / "gate-harden.json").write_text(text, encoding="utf-8")
    _, out = _harden(ws, monkeypatch, capsys, 1.0)
    d = out["qor_diff"]
    assert d["baseline"] == "unreadable" and "unreadable" in d["summary"]


def test_a_baseline_with_no_shared_metric_is_not_clean():
    import qorlib
    old = qorlib.extract({})
    new = qorlib.extract({"timing__setup__ws": 0.5})
    d = qorlib.baseline_diff({"status": "pass", "facts": {"qor": old}}, new)
    assert d["compared"] == 0 and d["regressions"] == []
    assert d["summary"].startswith("nothing compared")
    assert "no regressions" not in d["summary"]


# ---------------------------------------------------------------------------
# #550: a macro wired to digital logic is never hardened untimed
# ---------------------------------------------------------------------------
ALL_LIBS = {f"lib_{c}": f"macros/sram__{c}.lib"
            for c in check_harden.macrolib.STA_CORNERS}


def _macro_ws(tmp_path, pins, libs, ua=None):
    ws = make_ws(tmp_path)
    files = {"gds": "macros/sram.gds", "lef": "macros/sram.lef",
             "vh": "macros/sram.v", "spice": "macros/sram.spice", **libs}
    macro = {"cell": "sram", "instance": "u_sram", "orientation": "N",
             "power": {"vdd": "vdd", "vss": "vss"}, "pins": pins,
             **({"ua": ua} if ua else {}), "files": files,
             "location": [60.0, 80.0]}
    spec = ws / "spec" / "spec.yaml"
    import yaml
    data = yaml.safe_load(spec.read_text(encoding="utf-8"))
    data["macros"] = [macro]
    spec.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return ws


def _refused(ws, monkeypatch, capsys):
    def behavior(cwd):
        raise AssertionError("librelane must not run")
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["macro_lib_missing"]
    assert not (ws / "harden" / "config.json").exists()
    return out["violations"][0]


def test_a_digital_macro_with_no_lib_is_refused_before_the_config(
        tmp_path, monkeypatch, capsys):
    v = _refused(_macro_ws(tmp_path, {"d": "count"}, {}), monkeypatch, capsys)
    assert v["module"] == "sram"
    assert v["refs"] == sorted(check_harden.macrolib.STA_CORNERS)
    for corner in check_harden.macrolib.STA_CORNERS:
        assert corner in v["msg"]


def test_a_digital_macro_missing_one_corner_names_that_corner(
        tmp_path, monkeypatch, capsys):
    libs = {k: p for k, p in ALL_LIBS.items() if "ss_125C" not in k}
    v = _refused(_macro_ws(tmp_path, {"d": "count"}, libs), monkeypatch, capsys)
    assert v["refs"] == ["ss_125C_3v00"]
    assert "ss_125C_3v00" in v["msg"]
    gap = v["msg"].split("liberty view for ")[1].split(":")[0]
    assert gap == "ss_125C_3v00"


@pytest.mark.parametrize("pins,libs,ua", [
    ({"d": "count"}, ALL_LIBS, None),     # every corner has its lib
    ({}, {}, {"vout": 0}),                # only ua pad pins: exempt
])
def test_macro_lib_gaps_passes_a_timed_or_pad_only_macro(
        tmp_path, pins, libs, ua):
    import yaml
    ws = _macro_ws(tmp_path, pins, libs, ua)
    spec = yaml.safe_load((ws / "spec" / "spec.yaml").read_text())
    assert check_harden.macro_lib_gaps(spec) == []


def test_a_pad_only_macro_reaches_librelane(tmp_path, monkeypatch, capsys):
    """An msde top whose analog macro has only ua pins hardens: the refusal
    is not what stops it."""
    ws = _macro_ws(tmp_path, {}, {}, {"vout": 0})
    ran = []

    def behavior(cwd):
        ran.append(cwd)
        return _failing_flow(cwd)
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(behavior))
    check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert "macro_lib_missing" not in json.dumps(out)
    assert ran, out
