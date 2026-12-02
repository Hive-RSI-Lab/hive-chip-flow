"""test_scratch sweeps the /dev/shm scratch a SIGKILLed run left behind
(#651): no trap runs on SIGKILL, and tmpfs is RAM."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "tests" / "lib" / "scratch.sh"
PREFIX = "/dev/shm/chip-flow-test."


def _shm_has_room() -> bool:
    if not os.access("/dev/shm", os.W_OK) or not os.path.exists("/proc/self/stat"):
        return False
    st = os.statvfs("/dev/shm")
    return st.f_bavail * st.f_frsize >= 512 * 1024 * 1024


pytestmark = pytest.mark.skipif(
    not _shm_has_room(),
    reason="test_scratch only uses /dev/shm with 512 MB free (and /proc)")


def _env() -> dict:
    # TMPDIR off /dev/shm, or test_scratch (already inside a test run)
    # would reuse it and make no dir of its own.
    return dict(os.environ, TMPDIR="/tmp")


def _start_run() -> tuple[subprocess.Popen, str]:
    """A shell that makes its scratch the way bin/chip-flow does, says where,
    and then waits to be killed."""
    proc = subprocess.Popen(
        ["sh", "-c", f'. "{LIB}"; test_scratch; echo "$TEST_SCRATCH"; exec sleep 300'],
        env=_env(), stdout=subprocess.PIPE, text=True)
    scratch = proc.stdout.readline().strip()
    assert scratch.startswith(PREFIX), f"no scratch dir made: {scratch!r}"
    return proc, scratch


def _scratch_once() -> str:
    """Run test_scratch in a fresh shell, remove what it made, return it."""
    out = subprocess.run(
        ["sh", "-c", f'. "{LIB}"; test_scratch; echo "$TEST_SCRATCH"'],
        env=_env(), capture_output=True, text=True, check=True).stdout.strip()
    if out.startswith(PREFIX):
        shutil.rmtree(out, ignore_errors=True)
    return out


def _age(d: str, minutes: float) -> None:
    """Make everything under `d` look last written `minutes` ago."""
    t = time.time() - minutes * 60
    for root, dirs, files in os.walk(d):
        for name in dirs + files:
            os.utime(os.path.join(root, name), (t, t), follow_symlinks=False)
    os.utime(d, (t, t))


def _own_ns() -> str:
    return os.readlink("/proc/self/ns/pid")


def _own_start() -> str:
    stat = Path(f"/proc/{os.getpid()}/stat").read_text()
    return stat.rsplit(") ", 1)[1].split()[19]


def test_sigkilled_runs_scratch_goes_at_the_next_start():
    proc, scratch = _start_run()
    try:
        # `exec sleep` keeps the shell's pid, so the owner is still alive
        _scratch_once()
        assert os.path.isdir(scratch), "a live run's scratch was swept"
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=30)
        assert os.path.isdir(scratch), "SIGKILL ran a trap?"
        Path(scratch, "pytest-of-x").mkdir()
        _scratch_once()
        assert os.path.isdir(scratch), \
            "a dir written to just now was swept (its shell's child may live on)"
        _age(scratch, 31)
        _scratch_once()
        assert not os.path.exists(scratch), f"{scratch} left behind after SIGKILL"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        shutil.rmtree(scratch, ignore_errors=True)


def test_ownerless_dirs_go_only_when_old():
    old = tempfile.mkdtemp(prefix="chip-flow-test.", dir="/dev/shm")
    new = tempfile.mkdtemp(prefix="chip-flow-test.", dir="/dev/shm")
    try:
        Path(old, "f").write_text("x")
        _age(old, 4 * 60)
        Path(new, "f").write_text("x")
        _age(new, 2 * 60)
        _scratch_once()
        assert not os.path.exists(old), "a 4 h old dir with no owner file stayed"
        assert os.path.isdir(new), "a 2 h quiet dir with no owner file was swept"
    finally:
        shutil.rmtree(old, ignore_errors=True)
        shutil.rmtree(new, ignore_errors=True)


def test_reused_pid_does_not_keep_a_dir():
    d = tempfile.mkdtemp(prefix="chip-flow-test.", dir="/dev/shm")
    try:
        # our own pid, but a start time it never had: the owner is gone
        Path(d, ".chip-flow-owner").write_text(f"{os.getpid()} 1 {_own_ns()}\n")
        _scratch_once()
        assert os.path.isdir(d), "swept with no 30 min quiet"
        _age(d, 31)
        _scratch_once()
        assert not os.path.exists(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_owner_in_another_pid_namespace_falls_to_the_3h_rule():
    """A sandbox or container sharing /dev/shm writes pids of its own
    namespace (its shell may be pid 1): they say nothing about liveness."""
    d = tempfile.mkdtemp(prefix="chip-flow-test.", dir="/dev/shm")
    try:
        Path(d, ".chip-flow-owner").write_text("1 2 pid:[1]\n")
        _age(d, 60)
        _scratch_once()
        assert os.path.isdir(d), "a foreign-namespace owner's dir was swept"
        _age(d, 4 * 60)
        _scratch_once()
        assert not os.path.exists(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_live_owner_keeps_an_old_quiet_dir():
    d = tempfile.mkdtemp(prefix="chip-flow-test.", dir="/dev/shm")
    try:
        Path(d, ".chip-flow-owner").write_text(
            f"{os.getpid()} {_own_start()} {_own_ns()}\n")
        _age(d, 5 * 60)
        _scratch_once()
        assert os.path.isdir(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_a_fresh_write_deep_inside_keeps_an_old_dir():
    """Quiet means nothing under the dir changed, not just its own mtime."""
    d = tempfile.mkdtemp(prefix="chip-flow-test.", dir="/dev/shm")
    try:
        deep = Path(d, "pytest-of-x", "test_y0")
        deep.mkdir(parents=True)
        (deep / "log").write_text("x")
        _age(d, 5 * 60)
        (deep / "log").write_text("y")
        os.utime(deep, (time.time() - 5 * 3600,) * 2)
        _scratch_once()
        assert os.path.isdir(d), "a dir with a file written just now was swept"
        _age(d, 5 * 60)
        _scratch_once()
        assert not os.path.exists(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)
