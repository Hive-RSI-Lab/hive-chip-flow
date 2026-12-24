"""#248: every committed block attests valid from a clean checkout.

#242 and #245 re-ran cdc and lec on blocks/counter and r2r_dac's digital
side, committed the new gate records without re-running `release`, and
merged green: a clone of main then verified neither block as released.
This test runs `attest.py verify-tree` on HEAD, so the `test` job goes red
on such a commit. blocks/pll is the one known exception (attest.KNOWN_STALE,
#745), and only until its date (#514)."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import attest  # noqa: E402
import state as state_mod  # noqa: E402


def _tree(repo: Path, capsys, rev: str = "HEAD") -> tuple[int, dict]:
    code = attest.main(["verify-tree", "--repo", str(repo), "--rev", rev])
    return code, json.loads(capsys.readouterr().out)


def test_every_committed_block_attests_valid_from_a_clean_checkout(capsys):
    if not (REPO / ".git").exists():
        pytest.fail("no git checkout to verify: the committed blocks were not checked")
    code, out = _tree(REPO, capsys)
    assert code == 0, "\n".join(out["problems"])
    checked = [n for n, r in out["blocks"].items() if r["valid"] is not None]
    assert checked, "verify-tree found no committed block to check"
    assert set(out["blocks"]) - set(checked) <= set(attest.KNOWN_STALE)


def test_pll_is_the_only_known_exception_and_says_why():
    assert set(attest.KNOWN_STALE) == {"pll"}
    assert "#745" in attest.KNOWN_STALE["pll"]["reason"]


@pytest.mark.parametrize("name", sorted(attest.KNOWN_STALE))
def test_every_known_exception_has_a_reason_and_an_end_date(name):
    entry = attest.KNOWN_STALE[name]
    assert entry["reason"].strip()
    date.fromisoformat(entry["expires"])    # YYYY-MM-DD, or this raises


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                    "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


def _counter_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", "HEAD",
         "--", "blocks/counter"], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(repo)], input=archive, check=True)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "counter as released")
    return repo


def test_a_gate_rerun_committed_without_release_goes_red(tmp_path, capsys):
    """The #242/#245 plant: the counter as committed, then cdc re-run and
    the new record committed with no `release` after it."""
    repo = _counter_repo(tmp_path)
    code, out = _tree(repo, capsys)
    assert code == 0, out["problems"]

    st = state_mod.State.load(repo / "blocks" / "counter" / "state.json")
    st.record_gate("cdc", {"status": "pass"})   # cdc re-ran and passed
    st.save()
    _git(repo, "commit", "-q", "-am", "cdc re-run, no release")

    code, out = _tree(repo, capsys)
    assert code == 1
    assert out["invalid"] == ["counter"]
    assert out["blocks"]["counter"]["stale_gates"] == ["cdc"]
    assert "counter: not released" in out["problems"][0]
    assert "cdc" in out["problems"][0]
    # the working tree is not what is checked: the committed revision is
    code, _ = _tree(repo, capsys, rev="HEAD~1")
    assert code == 0


def _day(offset: int) -> str:
    """A UTC day, as the end of an exception is read."""
    today = datetime.now(timezone.utc).date()
    return (today + timedelta(days=offset)).isoformat()


@pytest.fixture
def unreleased(tmp_path):
    """A repo with one committed block that has no reports/checks.json."""
    ws = tmp_path / "repo" / "blocks" / "old"
    ws.mkdir(parents=True)
    (ws / "state.json").write_text("{}")
    _git(tmp_path / "repo", "init", "-q")
    _git(tmp_path / "repo", "add", "-A")
    _git(tmp_path / "repo", "commit", "-q", "-m", "a block never released")
    return tmp_path / "repo"


@pytest.mark.parametrize("entry, why", [
    ({"reason": "r", "expires": _day(-2)}, "expired " + _day(-2)),
    ({"reason": "r", "expires": _day(0)}, "expired " + _day(0)),
    ({"reason": "r"}, "no expires date"),
    (None, "no expires date"),
    ({"reason": "r", "expires": "soon"}, "unparsable expires 'soon'"),
])
def test_an_exception_past_its_date_is_checked_again(
        unreleased, capsys, monkeypatch, entry, why):
    monkeypatch.setattr(attest, "KNOWN_STALE", {"old": entry})
    code, out = _tree(unreleased, capsys)
    assert code == 1
    assert out["invalid"] == ["old"]
    assert out["blocks"]["old"]["kind"] == "known_stale_expired"
    assert out["blocks"]["old"]["reason"] == (
        f"known_stale_expired ({why}): no reports/checks.json")
    assert "known_stale_expired" in out["problems"][0]


def test_an_exception_in_date_is_skipped_and_says_what_is_missing(
        unreleased, capsys, monkeypatch):
    monkeypatch.setattr(attest, "KNOWN_STALE", {
        "old": {"reason": "r", "expires": _day(2)}})
    code, out = _tree(unreleased, capsys)
    assert code == 0
    assert out["blocks"]["old"] == {
        "valid": None, "known_stale": "r", "expires": _day(2),
        "has_checks": False}


def test_an_exception_in_date_says_when_the_record_is_there(
        tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(attest, "KNOWN_STALE", {
        "counter": {"reason": "r", "expires": _day(2)}})
    code, out = _tree(_counter_repo(tmp_path), capsys)
    assert code == 0
    assert out["blocks"]["counter"]["has_checks"] is True


def test_an_expired_exception_passes_once_the_block_verifies(
        tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(attest, "KNOWN_STALE", {
        "counter": {"reason": "r", "expires": _day(-2)}})
    code, out = _tree(_counter_repo(tmp_path), capsys)
    assert code == 0
    assert out["blocks"]["counter"] == {"valid": True}
