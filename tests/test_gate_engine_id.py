"""Which engine code a gate ran on (#434): record_gate stores
statelib.engine_id(), and release refuses a record made with uncommitted
engine edits and names records made on different engine code. A small git
repo stands in for the engine; results are fabricated, no tool runs."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import pytest  # noqa: E402

import check_release  # noqa: E402
import state as state_mod  # noqa: E402
import statelib  # noqa: E402
from test_check_release import make_vde_ws, pass_every_gate  # noqa: E402

LINT = "engine/scripts/check_lint.py"
# taken at import: conftest.py swaps in a stand-in for each test
REAL_ID = statelib.engine_id


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c",
                    "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def commit(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")


@pytest.fixture
def engine(tmp_path, monkeypatch) -> Path:
    """A committed engine/, bin/ and blocks/, which engine_id() reads."""
    root = tmp_path / "flow"
    for rel in (LINT, "bin/eda", "blocks/b.v"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("one\n", encoding="utf-8")
    git(tmp_path, "init", "-q", str(root))
    commit(root)
    monkeypatch.setattr(statelib, "engine_id", lambda: REAL_ID(root))
    return root


def gated(tmp_path: Path) -> Path:
    ws = make_vde_ws(tmp_path)
    pass_every_gate(ws)
    return ws


def record(ws: Path, *gates: str) -> None:
    st = state_mod.State.load(ws / "state.json")
    for g in gates:
        st.record_gate(g, {"status": "pass"})
    st.save()


def tree_of(ws: Path, gate: str) -> str:
    return state_mod.State.load(
        ws / "state.json").data["gates"][gate]["last"]["engine"]["tree"]


def release(ws: Path, capsys) -> tuple[int, dict, dict]:
    code = check_release.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    warned = {w["kind"]: w["msg"] for w in out.get("warnings") or []}
    return code, out, warned


def test_one_engine_releases_with_no_engine_warning(tmp_path, engine, capsys):
    code, out, warned = release(gated(tmp_path), capsys)
    assert code == 0, out
    assert not [k for k in warned if k.startswith("engine_")]


def test_a_committed_engine_edit_between_two_gates_names_both(
        tmp_path, engine, capsys):
    ws = gated(tmp_path)
    (engine / LINT).write_text("two\n", encoding="utf-8")
    commit(engine)
    record(ws, "lint")
    old, new = tree_of(ws, "sim"), tree_of(ws, "lint")
    assert old != new
    code, out, warned = release(ws, capsys)
    assert code == 0, out
    by_tree = {part.split(" (commit")[0].split()[-1]: part
               for part in warned["engine_mixed"].split("; ")}
    assert set(by_tree) == {old, new}
    assert by_tree[new].endswith("this release, lint")
    assert "sim" in by_tree[old] and " lint" not in by_tree[old]


def test_a_release_on_newer_code_than_every_gate_is_named(
        tmp_path, engine, capsys):
    ws = gated(tmp_path)
    (engine / "bin" / "eda").write_text("two\n", encoding="utf-8")
    commit(engine)
    code, out, warned = release(ws, capsys)
    assert code == 0, out
    assert tree_of(ws, "lint") in warned["engine_mixed"]
    assert "this release" in warned["engine_mixed"]


@pytest.mark.parametrize("rel", [LINT, "bin/eda", "engine/lib/new.py"])
def test_a_gate_run_on_uncommitted_engine_code_refuses(
        tmp_path, engine, capsys, rel):
    ws = gated(tmp_path)
    clean = tree_of(ws, "lint")
    (engine / rel).parent.mkdir(exist_ok=True)
    before = (engine / rel).read_text() if (engine / rel).exists() else None
    (engine / rel).write_text("two\n", encoding="utf-8")
    record(ws, "lint")
    # dropped again before the release: the record still tells
    if before is None:
        (engine / rel).unlink()
    else:
        (engine / rel).write_text(before, encoding="utf-8")
    code, out, _ = release(ws, capsys)
    assert code == 1, out
    msgs = [v["msg"] for v in out["violations"]
            if v["kind"] == "engine_uncommitted"]
    assert len(msgs) == 1, out["violations"]
    assert all(w in msgs[0]
               for w in ("lint", rel, clean, tree_of(ws, "lint")))
    assert not (ws / "reports" / "checks.json").exists()


def test_a_release_run_on_uncommitted_engine_code_refuses(
        tmp_path, engine, capsys):
    ws = gated(tmp_path)
    (engine / LINT).write_text("two\n", encoding="utf-8")
    code, out, _ = release(ws, capsys)
    assert code == 1, out
    assert ["this release" in v["msg"] for v in out["violations"]
            if v["kind"] == "engine_uncommitted"] == [True]


def test_a_commit_under_blocks_alone_changes_nothing(tmp_path, engine, capsys):
    ws = gated(tmp_path)
    first = statelib.engine_id()
    (engine / "blocks" / "b.v").write_text("two\n", encoding="utf-8")
    assert statelib.engine_id() == first
    commit(engine)
    now = statelib.engine_id()
    assert now["tree"] == first["tree"] and now["commit"] != first["commit"]
    code, out, warned = release(ws, capsys)
    assert code == 0, out
    assert "engine_mixed" not in warned


def test_a_record_that_names_no_engine_is_listed(tmp_path, engine, capsys):
    ws = gated(tmp_path)
    p = ws / "state.json"
    data = json.loads(p.read_text())
    del data["gates"]["lint"]["last"]["engine"]
    p.write_text(json.dumps(data), encoding="utf-8")
    code, out, warned = release(ws, capsys)
    assert code == 0, out
    assert warned["engine_unrecorded"].endswith(": lint")


def test_the_engine_a_gate_started_on_is_the_one_recorded(tmp_path, engine):
    ws = gated(tmp_path)
    start = statelib.engine_id()
    (engine / LINT).write_text("two\n", encoding="utf-8")
    st = state_mod.State.load(ws / "state.json")
    st.record_gate("lint", {"status": "pass", "engine_at_start": start})
    assert st.data["gates"]["lint"]["last"]["engine"] == start


def test_no_repo_reads_as_none(tmp_path):
    assert REAL_ID(tmp_path) is None
