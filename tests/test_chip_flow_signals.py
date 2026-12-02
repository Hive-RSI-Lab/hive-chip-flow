"""bin/chip-flow test removes its /dev/shm scratch dir when a signal stops
it, not only on a normal exit (#461)."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PREFIX = "/dev/shm/chip-flow-test."


def _shm_has_room() -> bool:
    if not os.access("/dev/shm", os.W_OK):
        return False
    st = os.statvfs("/dev/shm")
    return st.f_bavail * st.f_frsize >= 512 * 1024 * 1024


def _scratch_of(pgid: int) -> str | None:
    """The TMPDIR a process in group `pgid` was started with, if it is a
    chip-flow-test dir (bin/chip-flow exports it to its children)."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.getpgid(int(pid)) != pgid:
                continue
            env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except (OSError, ProcessLookupError):
            continue
        for kv in env:
            if kv.startswith(b"TMPDIR=" + PREFIX.encode()):
                return kv[len(b"TMPDIR="):].decode()
    return None


def _default_int() -> None:
    """Ctrl-C in a terminal reaches a shell whose INT is not ignored. A
    shell that starts this suite with `&` and no job control (a background
    runner) hands it INT ignored, and a POSIX sh cannot trap a signal it
    was started ignoring, so the INT case would hang (#650)."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _session_left(sid: int) -> list[str]:
    """What is still running in session `sid`, one line per process."""
    left = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.getsid(int(pid)) != sid:
                continue
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ProcessLookupError):
            continue
        left.append(f"{pid} {cmd.replace(b'\0', b' ').decode(errors='replace')}")
    return left


@pytest.mark.skipif(not _shm_has_room(),
                    reason="test_scratch only uses /dev/shm with 512 MB free")
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_removes_scratch_dir(sig):
    # TMPDIR off /dev/shm, or test_scratch (already inside a test run)
    # would reuse it and make no dir of its own.
    env = dict(os.environ, TMPDIR="/tmp")
    proc = subprocess.Popen([str(REPO / "bin" / "chip-flow"), "test", "engine"],
                            cwd=REPO, env=env, start_new_session=True,
                            preexec_fn=_default_int,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    scratch = None
    try:
        deadline = time.monotonic() + 60
        while scratch is None and time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(f"bin/chip-flow test exited {proc.returncode} "
                            "before its scratch dir was seen")
            scratch = _scratch_of(proc.pid)
            time.sleep(0.2)
        assert scratch, "no chip-flow-test scratch dir seen within 60 s"
        assert os.path.isdir(scratch)
        os.killpg(proc.pid, sig)
        rc = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    assert rc != 0
    assert not os.path.exists(scratch), f"{scratch} left behind after {sig.name}"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_ends_nested_cpu_cap_groups(sig):
    # A test inside the suite runs its own cpu_cap, which puts its command
    # in a process group of its own. When a signal ends the outer cpu_cap,
    # its EXIT trap must give that inner shell a chance to end its group
    # too: a bare KILL left the inner group running for good, a busy loop
    # among them.
    lib = REPO / "tests" / "lib" / "cpu-cap.sh"
    inner = f". '{lib}'; cpu_cap 100 600 sleep 1000"
    outer = f". '{lib}'; cpu_cap 100 600 bash -c \"{inner}\""
    proc = subprocess.Popen(["bash", "-c", outer], start_new_session=True,
                            preexec_fn=_default_int,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not any(p.split(" ", 1)[1].startswith("sleep 1000")
                      for p in _session_left(proc.pid)):
            assert time.monotonic() < deadline, "the inner sleep never started"
            time.sleep(0.1)
        # only the outer shell's own group: the inner groups hear nothing
        # but what the outer shell's trap sends them
        os.killpg(proc.pid, sig)
        proc.wait(timeout=30)
        deadline = time.monotonic() + 10
        while _session_left(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _session_left(proc.pid), \
            f"left running after {sig.name}: {_session_left(proc.pid)}"
    finally:
        for line in _session_left(proc.pid):
            try:
                os.kill(int(line.split()[0]), signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait()
