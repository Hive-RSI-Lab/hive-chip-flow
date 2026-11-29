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


@pytest.mark.skipif(not _shm_has_room(),
                    reason="test_scratch only uses /dev/shm with 512 MB free")
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_removes_scratch_dir(sig):
    # TMPDIR off /dev/shm, or test_scratch (already inside a test run)
    # would reuse it and make no dir of its own.
    env = dict(os.environ, TMPDIR="/tmp")
    proc = subprocess.Popen([str(REPO / "bin" / "chip-flow"), "test", "engine"],
                            cwd=REPO, env=env, start_new_session=True,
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
