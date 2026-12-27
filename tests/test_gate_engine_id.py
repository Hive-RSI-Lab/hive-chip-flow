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

import attest as attest_mod  # noqa: E402
import check_release  # noqa: E402
import gate as gate_mod  # noqa: E402
import state as state_mod  # noqa: E402
import statelib  # noqa: E402
from test_check_release import make_msde_ws, make_vde_ws  # noqa: E402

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
    # in run order: a gate recorded before one it rests on would be stale
    record(ws, *statelib.load_map()["gate_inputs"]["vde"])
    return ws


def record(ws: Path, *gates: str) -> None:
    st = state_mod.State.load(ws / "state.json")
    for g in gates:
        st.record_gate(g, {"status": "pass", "engine": statelib.engine_id()})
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


def test_a_result_that_names_no_engine_records_none(tmp_path, engine):
    """The engine at recording time need not be the one the gate ran on."""
    st = state_mod.State.load(gated(tmp_path) / "state.json")
    st.record_gate("lint", {"status": "pass"})
    assert "engine" not in st.data["gates"]["lint"]["last"]


def run_lint(monkeypatch, capsys, ws: Path, during=lambda: None,
             *extra: str) -> dict:
    """gate.py's own run of lint with the check stubbed; `during` happens
    while the check runs. Returns the result it prints."""
    def check(*_args, **_kw):
        during()
        return {"script": "check_lint", "status": "pass", "violations": [],
                "total": 0}
    monkeypatch.setattr(gate_mod, "run_report_for_gate", check)
    monkeypatch.setattr(gate_mod.check_env, "require_tested_tools",
                        lambda: None)
    gate_mod.main(["--gate", "lint", "--workspace", str(ws), *extra])
    return json.loads(capsys.readouterr().out)


def test_gate_records_the_engine_it_ran_on(
        tmp_path, engine, monkeypatch, capsys):
    ws = gated(tmp_path)
    (engine / LINT).write_text("two\n", encoding="utf-8")
    commit(engine)
    run_lint(monkeypatch, capsys, ws)
    last = state_mod.State.load(ws / "state.json").data["gates"]["lint"]["last"]
    assert last["engine"] == statelib.engine_id()
    assert last["engine"]["tree"] != tree_of(ws, "sim")


def test_a_commit_landing_during_a_run_is_named_and_does_not_refuse(
        tmp_path, engine, monkeypatch, capsys):
    ws = gated(tmp_path)

    def land():
        (engine / LINT).write_text("two\n", encoding="utf-8")
        commit(engine)
    run_lint(monkeypatch, capsys, ws, land)
    code, out, warned = release(ws, capsys)
    assert code == 0, out
    old, new = warned["engine_mixed"].split("; ")[::-1]
    assert tree_of(ws, "sim") in old and ", lint" in old
    assert new.endswith("this release, lint")


def test_an_edit_made_during_a_run_refuses(
        tmp_path, engine, monkeypatch, capsys):
    ws = gated(tmp_path)
    run_lint(monkeypatch, capsys, ws,
             lambda: (engine / LINT).write_text("two\n", encoding="utf-8"))
    edited = statelib.engine_id()["tree"]
    (engine / LINT).write_text("one\n", encoding="utf-8")
    code, out, _ = release(ws, capsys)
    assert code == 1, out
    [msg] = [v["msg"] for v in out["violations"]
             if v["kind"] == "engine_uncommitted"]
    assert f"{tree_of(ws, 'sim')} then {edited} with uncommitted" in msg


def test_a_run_git_could_not_name_at_the_end_names_no_engine(engine):
    assert statelib.engine_ran(statelib.engine_id(), None) is None
    assert statelib.engine_ran(None, statelib.engine_id()) is None


def test_a_result_recorded_later_keeps_the_engine_it_ran_on(
        tmp_path, engine, monkeypatch, capsys):
    ws = gated(tmp_path)
    (engine / LINT).write_text("two\n", encoding="utf-8")
    result = run_lint(monkeypatch, capsys, ws, lambda: None, "--no-record")
    (engine / LINT).write_text("one\n", encoding="utf-8")
    st = state_mod.State.load(ws / "state.json")
    st.record_gate("lint", result)
    st.save()
    code, out, _ = release(ws, capsys)
    assert code == 1, out
    assert "engine_uncommitted" in {v["kind"] for v in out["violations"]}


def test_a_gate_the_spec_does_not_ask_for_is_not_read(
        tmp_path, engine, capsys):
    ws = gated(tmp_path)
    assert attest_mod.not_applicable_reason(ws, "vde", "fpga")
    (engine / LINT).write_text("two\n", encoding="utf-8")
    record(ws, "fpga")
    (engine / LINT).write_text("one\n", encoding="utf-8")
    code, out, warned = release(ws, capsys)
    assert code == 0, out
    assert "engine_mixed" not in warned


def test_an_msde_blocks_sides_are_read(tmp_path, engine):
    ws = make_msde_ws(tmp_path)
    (engine / LINT).write_text("two\n", encoding="utf-8")
    record(ws / "digital", "lint")
    record(ws / "analog", "drc")
    (engine / LINT).write_text("one\n", encoding="utf-8")
    problems, _ = check_release.engine_problems(ws, "msde")
    assert [p.split()[1] for p in problems] == ["digital/lint", "analog/drc"]


def test_each_edit_gives_its_own_tree(engine):
    """Two different uncommitted edits, to a tracked file or a new one, are
    two different engines."""
    seen = {statelib.engine_id()["tree"]}
    for rel in (LINT, "engine/lib/new.py"):
        (engine / rel).parent.mkdir(exist_ok=True)
        for text in ("two\n", "six\n"):    # one length: contents must count
            (engine / rel).write_text(text, encoding="utf-8")
            seen.add(statelib.engine_id()["tree"])
    assert len(seen) == 5


def test_no_repo_reads_as_none(tmp_path):
    assert REAL_ID(tmp_path) is None
