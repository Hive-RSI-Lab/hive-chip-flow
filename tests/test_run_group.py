"""engine/lib/checklib.py's run_group(): a tool's whole process tree dies
with the call - on timeout, on exit, and when the runner itself is killed
mid-sim. The "sim" is a sleeping python started through bin/eda, so it
runs under the image's ld-linux loader exactly as mcy's vvp sims do, and
carries a unique tag in its argv that /proc is searched for afterwards."""
from __future__ import annotations

import importlib
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
EDA = str(REPO / "bin" / "eda")
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import checklib  # noqa: E402


def alive(tag: str) -> list[int]:
    """pids whose argv carries tag (zombies have an empty cmdline)."""
    pids = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            argv = (d / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if tag.encode() in argv:
            pids.append(int(d.name))
    return pids


def wait_for(pred, secs: float) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def sim_tree(tag: str) -> list[str]:
    """A tool that forks two sims, one of them backgrounded, as mcy does."""
    sim = f'"{EDA}" python3 -c "import time; time.sleep(600)" {tag}'
    return ["/bin/sh", "-c", f"{sim} & {sim} & wait"]


def runner(tag: str, grouped: bool) -> subprocess.Popen:
    """A runner process (bin/eda python, like pytest itself) that starts
    sim_tree(tag) through run_group(), or through plain subprocess.run
    when not grouped. Its own session, so cleanup can reach everything."""
    call = ("checklib.run_group" if grouped else "subprocess.run")
    code = (f"import subprocess, sys; sys.path.insert(0, {str(ENGINE / 'lib')!r});"
            f" import checklib; {call}({sim_tree(tag)!r})")
    return subprocess.Popen([EDA, "python", "-c", code],
                            start_new_session=True)


def kill_runner_mid_sim(grouped: bool, grace: float) -> list[int]:
    tag = f"simtag-{uuid.uuid4().hex}"
    run = runner(tag, grouped)
    try:
        assert wait_for(lambda: len(alive(tag)) == 2, 60), "sims never started"
        run.send_signal(signal.SIGKILL)
        run.wait()
        wait_for(lambda: not alive(tag), grace)
        return alive(tag)
    finally:
        for pid in alive(tag):
            os.kill(pid, signal.SIGKILL)


def test_killed_runner_takes_its_sims_down():
    assert kill_runner_mid_sim(grouped=True, grace=10) == []


def test_plain_subprocess_run_leaves_sims_behind():
    # the case run_group() exists for: this is how nine sims ran two days
    assert len(kill_runner_mid_sim(grouped=False, grace=2)) == 2


def test_timeout_kills_every_sim():
    tag = f"simtag-{uuid.uuid4().hex}"
    with pytest.raises(subprocess.TimeoutExpired):
        checklib.run_group(sim_tree(tag), timeout=1)
    assert alive(tag) == []


def solver_tree(tag: str) -> list[str]:
    """A tool that starts a worker in a process group of its own, as sby
    does each solver (os.setpgrp in the child, the session unchanged)."""
    solver = "import os, time; os.setpgrp(); time.sleep(600)"
    code = ("import subprocess, sys; "
            f"subprocess.run([sys.executable, '-c', {solver!r}, {tag!r}])")
    return [sys.executable, "-c", code]


def in_own_group(tag: str) -> bool:
    """The solver has left the tool's group (the tool leads its session)."""
    for p in alive(tag):
        try:
            if os.getpgid(p) == p != os.getsid(p):
                return True
        except ProcessLookupError:
            continue
    return False


def test_timeout_kills_a_solver_in_its_own_group():
    tag = f"simtag-{uuid.uuid4().hex}"
    seen = []
    watch = threading.Thread(
        target=lambda: seen.append(wait_for(lambda: in_own_group(tag), 12)))
    watch.start()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            checklib.run_group(solver_tree(tag), timeout=10)
        watch.join()
        assert seen == [True], "the solver never left the tool's group"
        assert wait_for(lambda: not alive(tag), 5)
    finally:
        for pid in alive(tag):
            os.kill(pid, signal.SIGKILL)


def test_killed_runner_takes_a_solver_in_its_own_group_down():
    tag = f"simtag-{uuid.uuid4().hex}"
    code = (f"import sys; sys.path.insert(0, {str(ENGINE / 'lib')!r});"
            f" import checklib; checklib.run_group({solver_tree(tag)!r})")
    run = subprocess.Popen([sys.executable, "-c", code])
    try:
        assert wait_for(lambda: in_own_group(tag), 60), "solver never started"
        run.send_signal(signal.SIGKILL)
        run.wait()
        assert wait_for(lambda: not alive(tag), 10)
    finally:
        for pid in alive(tag):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("gate", ["check_formal", "check_xprop"])
def test_gate_timeout_kills_sbys_solvers(gate, tmp_path, monkeypatch):
    mod = importlib.import_module(gate)
    tag = f"simtag-{uuid.uuid4().hex}"
    sby = tmp_path / "eda"
    sby.write_text(f"#!/bin/sh\nexec {shlex.join(solver_tree(tag))}\n")
    sby.chmod(0o755)
    monkeypatch.setattr(mod, "EDA_BIN", sby)
    seen = []
    watch = threading.Thread(
        target=lambda: seen.append(wait_for(lambda: in_own_group(tag), 12)))
    watch.start()
    try:
        with pytest.raises(checklib.CheckError, match="timed out|not finish"):
            if gate == "check_formal":
                mod.run_sby(tmp_path, tmp_path / "x.sby", "run", 10)
            else:  # it adds 120 s to the limit it is given
                mod.run_sby(tmp_path, 10 - 120)
        watch.join()
        assert seen == [True], "the solver never left the tool's group"
        assert wait_for(lambda: not alive(tag), 5)
    finally:
        for pid in alive(tag):
            os.kill(pid, signal.SIGKILL)


def test_exit_kills_a_backgrounded_straggler():
    tag = f"simtag-{uuid.uuid4().hex}"
    sim = f'"{EDA}" python3 -c "import time; time.sleep(600)" {tag}'
    done = checklib.run_group(
        ["/bin/sh", "-c", f"{sim} & sleep 1; echo ran"],
        capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout == "ran\n"
    assert alive(tag) == []


# Stall, not wall: a tool is a hang when it stops making progress, however
# long it has run (checklib.STALL_S). These hold the two sides of that.

@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr(checklib, "STALL_POLL_S", 0.5)


def test_stalled_tool_is_ended_on_no_progress_not_the_wall(fast_poll):
    tag = f"simtag-{uuid.uuid4().hex}"
    start = time.monotonic()
    with pytest.raises(checklib.ToolStalled) as info:
        checklib.run_group(sim_tree(tag), timeout=600, stall=2)
    assert time.monotonic() - start < 60
    assert isinstance(info.value, subprocess.TimeoutExpired)
    assert "no progress" in str(info.value)
    assert "stalled" in checklib.timeout_why(info.value)
    assert alive(tag) == []


def test_working_tool_outlives_its_stall_window(fast_poll):
    # spins on CPU for twice the stall window: never a hang, however slow
    spin = ("import time; e = time.monotonic() + 1.2\n"
            "while time.monotonic() < e: pass\nprint('done')")
    done = checklib.run_group([sys.executable, "-c", spin], timeout=600,
                              stall=0.6, capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout == "done\n"


def test_wall_ceiling_still_holds_a_spinning_tool(fast_poll):
    spin = "while True: pass"
    with pytest.raises(subprocess.TimeoutExpired) as info:
        checklib.run_group([sys.executable, "-c", spin], timeout=1, stall=60)
    assert not isinstance(info.value, checklib.ToolStalled)
    assert "wall ceiling" in checklib.timeout_why(info.value)


def test_stall_s_env_override(monkeypatch):
    monkeypatch.setenv("CHIP_FLOW_STALL_S", "42")
    assert checklib.stall_s() == 42
    monkeypatch.setenv("CHIP_FLOW_STALL_S", "nonsense")
    assert checklib.stall_s() == checklib.STALL_S
