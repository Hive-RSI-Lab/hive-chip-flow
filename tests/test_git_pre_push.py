"""bin/git-pre-push stops a push whose committed blocks don't attest, and
nothing else. 11 of the 13 red `test` runs on PRs of 2026-12-18..25 were
tests/test_committed_blocks_attest.py, each found half an hour after the push."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import state as state_mod  # noqa: E402

ATTEST = f'exec "{sys.executable}" "{REPO}/engine/scripts/attest.py"'
REAL = f'shift\n[ -z "$GIT_DIR" ] || exit 9\n{ATTEST} "$@"'


@pytest.fixture
def push(tmp_path, monkeypatch):
    """push(chip_flow, *args) -> (rc, stderr, arrived), for a repo with the
    released counter in it and `chip_flow` as its bin/chip-flow."""
    for k in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(k)
    repo, far = tmp_path / "repo", tmp_path / "far.git"
    for d in ("bin", "hooks"):
        (repo / d).mkdir(parents=True)
    tar = subprocess.run(["git", "-C", str(REPO), "archive", "HEAD", "--", "blocks/counter"],
                         check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(repo)], input=tar, check=True)
    shutil.copy(REPO / "bin" / "git-pre-push", repo / "hooks" / "pre-push")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
           "-c", f"core.hooksPath={repo / 'hooks'}"]
    subprocess.run(["git", "init", "-q", "--bare", str(far)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "b", str(repo)], check=True)

    def go(chip_flow: str, *args: str, refs: str = "b") -> tuple[int, str, bool]:
        (repo / "bin" / "chip-flow").write_text(f"#!/bin/sh\n{chip_flow}\n")
        (repo / "bin" / "chip-flow").chmod(0o755)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)
        r = subprocess.run([*git, "push", "-q", *args, str(far), refs],
                           capture_output=True, text=True, timeout=90)
        there = subprocess.run(["git", "-C", str(far), "for-each-ref"], capture_output=True)
        return r.returncode, r.stderr, bool(there.stdout)

    go.repo = repo
    return go


def _rerun_cdc_without_release(repo: Path) -> None:
    st = state_mod.State.load(repo / "blocks" / "counter" / "state.json")
    st.record_gate("cdc", {"status": "pass"})
    st.save()


def test_a_released_block_is_pushed_without_a_word(push):
    assert push(REAL) == (0, "", True)


def test_a_gate_rerun_without_release_is_not_pushed_and_names_the_block(push):
    _rerun_cdc_without_release(push.repo)
    rc, err, arrived = push(REAL)
    assert rc != 0 and not arrived
    assert "counter: not released" in err and "cdc" in err and "--no-verify" in err


def test_no_verify_skips_it(push):
    _rerun_cdc_without_release(push.repo)
    rc, _, arrived = push(REAL, "--no-verify")
    assert rc == 0 and arrived


@pytest.mark.parametrize("says", [
    "echo no toolchain >&2; exit 2", "echo Traceback >&2; exit 1", "kill -9 $$"])
def test_a_check_that_cannot_run_says_so_and_lets_the_push_through(push, says):
    rc, err, arrived = push(says)
    assert rc == 0 and arrived
    assert "were not checked" in err


def test_a_ref_that_is_not_the_checked_out_commit_is_left_alone(push):
    push("exit 0", "--no-verify")
    _rerun_cdc_without_release(push.repo)
    rc, err, _ = push(REAL, refs="b~1:refs/heads/old")
    assert (rc, err) == (0, "")
