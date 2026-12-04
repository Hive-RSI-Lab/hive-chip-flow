"""engine/lib/ttship.py + check_release: the GDS a TT tile ships is the GDS
chip-flow signed off (issue #131). Hermetic: the signed-off run is a
recorded tree (resolved.json as LibreLane 3.1.0.dev3 writes it, final GDS
and LEF bytes, a PDK SOURCES file), the workflows are planted files, gate
passes are fabricated with record_gate; no harden runs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import attest as attest_mod  # noqa: E402
import check_release  # noqa: E402
import state as state_mod  # noqa: E402
import speclib  # noqa: E402
import statelib  # noqa: E402
import ttlib  # noqa: E402
import ttship  # noqa: E402
from test_check_release import passed  # noqa: E402

TOP = "tt_um_counter8"
SIGNOFF_LL = "3.1.0.dev3"
SIGNOFF_PDK = "1689ac3f2dc763876eaf967227c7dfe831b031ae"
# what LibreLane 3.1.0.dev3's pdk_hashes.yaml pins for gf180mcu
LL_PDK = "f6eeac7dad085ffcc829ccfd721f7b4ce39edcf7"
TOOLS = ttship.vendored_tools_commit()
GDS = b"signed-off gds bytes"
LEF = b"signed-off lef bytes"
PNL = f"module {TOP}(inout VPWR, inout VGND);\nendmodule\n".encode()

# ttgf-verilog-template's own gds job: the re-harden action, no pins - so
# LibreLane 3.0.14 and tt-support-tools main (action.yml @ ttgf26c).
TEMPLATE_WF = """name: gds
on: [push, workflow_dispatch]
jobs:
  gds:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v6
      - name: Build GDS
        uses: TinyTapeout/tt-gds-action@ttgf26c
        with:
          pdk: gf180mcuD
"""


def pinned_wf(ll=SIGNOFF_LL, tools=TOOLS):
    return TEMPLATE_WF + (f"          librelane-version: {ll}\n"
                          f"          tools-ref: {tools}\n")


# what write_info_yaml adds for make_ws's spec (#508)
INFO_TAIL = "  clock_hz: 0\npinout:\n  uo[0]: q\n"


def make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    state_mod.State.init(ws, "vde", "counter8")
    (ws / "rtl" / "counter8.v").write_text("module counter8; endmodule\n")
    (ws / "spec" / "spec.yaml").write_text(
        "top: counter8\nrequirements: []\n"
        "ports: {clk: {dir: input, width: 1}, q: {dir: output, width: 1}}\n"
        "tt_pins: {clk: clk, q: 'uo_out[0]'}\n")
    (ws / "tb" / "test_counter8.py").write_text(
        "import cocotb\n@cocotb.test()\nasync def test_x(dut):\n    pass\n")
    h = ws / "harden"
    (h / f"{TOP}.v").write_text(f"module {TOP}; endmodule\n")
    (h / "constraints.sdc").write_text("set_false_path -from [get_ports rst_n]\n")
    (h / "config.json").write_text(json.dumps({
        "DESIGN_NAME": TOP, "CLOCK_PERIOD": 20.0,
        "VERILOG_FILES": ["dir::../rtl/counter8.v", f"dir::{TOP}.v"],
        "PNR_SDC_FILE": "dir::constraints.sdc"}))
    (h / "info.yaml").write_text(
        f"project:\n  top_module: {TOP}\n  tiles: 1x1\n  title: counter8\n" + INFO_TAIL)
    pdk_root = tmp_path / "pdks"
    (pdk_root / "gf180mcuD").mkdir(parents=True)
    (pdk_root / "gf180mcuD" / "SOURCES").write_text(
        f"open_pdks {SIGNOFF_PDK}\nciel\n")
    run = h / "runs" / "run"
    for kind, data in (("gds", GDS), ("lef", LEF)):
        (run / "final" / kind).mkdir(parents=True)
        (run / "final" / kind / f"{TOP}.{kind}").write_bytes(data)
    (run / "final" / "pnl").mkdir()
    (run / "final" / "pnl" / f"{TOP}.pnl.v").write_bytes(PNL)
    (run / "final" / "nl").mkdir()
    (run / "final" / "nl" / f"{TOP}.nl.v").write_bytes(
        f"module {TOP}();\nendmodule\n".encode())
    record_glsim(ws, ttship._sha256(run / "final" / "pnl" / f"{TOP}.pnl.v"))
    (run / "resolved.json").write_text(json.dumps({
        "DESIGN_NAME": TOP, "PDK": "gf180mcuD", "PDK_ROOT": str(pdk_root),
        "meta": {"version": 1, "librelane_version": SIGNOFF_LL}}))
    plant_drift_verdict(ws)
    return ws


def plant_drift_verdict(ws: Path, **over) -> Path:
    """reports/precheck_drift.json as precheck_drift.py --out writes a
    fresh pass for VENDORED.md's pin (#512); `over` replaces its fields."""
    import checklib
    import precheck_drift
    doc = checklib.report(
        "precheck_drift", None, [], pin=precheck_drift.vendored_pin(),
        upstream_ref="main", head="f" * 40, warnings=[])
    doc.update(over)
    out = ws / "reports" / "precheck_drift.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc))
    return out


def record_glsim(ws: Path, sha: str | None) -> None:
    (ws / "reports" / "recorded").mkdir(parents=True, exist_ok=True)
    (ws / "reports" / "recorded" / "gate-glsim.json").write_text(
        json.dumps({"facts": {"netlists": {"pnl_sha256": sha}}}))


# a whole QoR record (#65), as a passing harden records it (#556)
WHOLE_QOR = {
    "metrics": {"die_area": 1.0}, "corners": {}, "missing": [],
    "versions": {"librelane": "3.0.0", "yosys": "0.50", "openroad": "abc",
                 "pdk": {"name": "gf180mcuD", "open_pdks": "abc",
                         "ciel": None}},
    "config_sha256": "0" * 64}


def record_harden_qor(ws: Path, gate: str = "harden", qor=WHOLE_QOR) -> Path:
    """reports/recorded/gate-<gate>.json of a passing harden holding `qor`
    (no qor block when None), as gate.py writes it."""
    rec = ws / "reports" / "recorded" / f"gate-{gate}.json"
    rec.parent.mkdir(parents=True, exist_ok=True)
    facts = {} if qor is None else {"qor": qor}
    rec.write_text(json.dumps({"status": "pass", "facts": facts}))
    return rec


def pdk_hash(pdk=LL_PDK):
    return lambda version, _pdk: pdk if version == SIGNOFF_LL else None


def plant(ws: Path, text: str) -> None:
    wf = ws / "release" / "tt" / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    (wf / "gds.yaml").write_text(text)


def pass_every_gate(ws: Path) -> None:
    """Every gate passes; harden records the outputs it hands on, as gate.py
    does on a pass (#239, #164)."""
    imap = statelib.load_map()
    st = state_mod.State.load(ws / "state.json")
    for g in imap["gate_inputs"]["vde"]:
        st.record_gate(g, passed("vde", g))
        statelib.write_harden_records(ws.resolve(), "vde", g, imap)
        if g == "harden":
            record_harden_qor(ws)
    st.save()


def rules(problems):
    return sorted(p.split(":", 1)[0] for p in problems)


# ---------------------------------------------------------------- signoff

def test_signoff_reads_the_run_not_the_install(tmp_path):
    ws = make_ws(tmp_path)
    sign = ttship.signoff(ws, pdk_hash=pdk_hash())
    assert sign["librelane"] == SIGNOFF_LL
    assert sign["open_pdks"] == SIGNOFF_PDK
    assert sign["librelane_pdk"] == LL_PDK
    assert sign["tt_support_tools"] and len(sign["tt_support_tools"]) == 40
    assert sign["gds_sha256"] == ttship._sha256(
        ws / "harden/runs/run/final/gds" / f"{TOP}.gds")


def test_no_run_is_a_refusal(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "harden/runs/run/resolved.json").unlink()
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_no_signoff"]


# ---------------------------------------------------------------- staging

def test_stage_writes_the_tt_layout_and_a_custom_gds_workflow(tmp_path):
    ws = make_ws(tmp_path)
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == [], problems
    repo = ws / "release" / "tt"
    cfg = json.loads((repo / "src" / "config.json").read_text())
    assert cfg["VERILOG_FILES"] == ["dir::counter8.v", f"dir::{TOP}.v"]
    assert cfg["PNR_SDC_FILE"] == "dir::constraints.sdc"
    assert cfg["CLOCK_PERIOD"] == 20.0
    for f in ("src/counter8.v", f"src/{TOP}.v", "src/constraints.sdc",
              "info.yaml", f"gds/{TOP}.gds", f"lef/{TOP}.lef"):
        assert (repo / f).is_file(), f
    assert (repo / "gds" / f"{TOP}.gds").read_bytes() == GDS
    wf = (repo / ".github/workflows/gds.yaml").read_text()
    assert "tt-gds-action/custom_gds@ttgf26c" in wf
    assert f"tools-ref: {TOOLS}" in wf
    assert "verilog_path: gl/${{ steps.top_module.outputs.TOP_MODULE }}.v" in wf
    assert (repo / "gl" / f"{TOP}.v").read_bytes() == PNL
    assert [s["mode"] for s in rec["shipped"]] == ["custom_gds"]
    # staging never writes under harden/ (it would stale every signoff gate)
    assert not (ws / "harden" / "src").exists()


def test_stage_keeps_an_existing_workflow(tmp_path):
    ws = make_ws(tmp_path)
    plant(ws, TEMPLATE_WF)
    ttship.release_check(ws, pdk_hash=pdk_hash())
    assert (ws / "release/tt/.github/workflows/gds.yaml").read_text() == TEMPLATE_WF


def stale_generated(ws: Path) -> str:
    """A workflow as an older release staged it: the template then (here,
    one without the PNG report), marked as generated."""
    staged(ws)
    old = ttship._marked(without_png_report(
        ttship.WF_MARKER.sub("", staged_wf(ws), count=1)))
    plant(ws, old)
    return old


def test_stage_refreshes_a_stale_generated_workflow(tmp_path):
    # Known answer: the counter's release tree kept a gds.yaml staged before
    # #202 and release refused it as tt_png_unreported; release now rewrites
    # its own unedited output from the current template.
    ws = make_ws(tmp_path)
    old = stale_generated(ws)
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == [], problems
    assert staged_wf(ws) != old
    assert ttship.PNG_REPORT_STEP in staged_wf(ws)
    assert ".github/workflows/gds.yaml" in rec["staged"]


def test_stage_keeps_an_edited_workflow_of_the_current_template(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    edited = staged_wf(ws).replace("runs-on: ubuntu-24.04", "runs-on: ubuntu-latest", 1)
    plant(ws, edited)
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == [], problems
    assert staged_wf(ws) == edited
    assert ".github/workflows/gds.yaml" not in rec["staged"]


def test_edited_workflow_of_an_older_template_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    old = stale_generated(ws).replace("runs-on: ubuntu-24.04", "runs-on: ubuntu-latest", 1)
    plant(ws, old)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_workflow_edited_stale"]
    assert "older template" in problems[0]
    assert staged_wf(ws) == old            # a person's edits are never overwritten


def test_workflow_staged_before_the_marker_is_refused(tmp_path):
    # Can't tell its edits from the template: refused, never overwritten.
    ws = make_ws(tmp_path)
    staged(ws)
    legacy = ttship.WF_MARKER.sub("", staged_wf(ws), count=1)
    assert ttship.WF_HEADER in legacy
    plant(ws, legacy)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_workflow_edited_stale"]
    assert staged_wf(ws) == legacy


def test_staged_workflow_carries_its_own_hash(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    m = ttship.WF_MARKER.search(staged_wf(ws))
    assert m and m.group(1) == ttship._wf_hash(staged_wf(ws))
    assert staged_wf(ws).startswith("name: gds\n# chip-flow-staged sha256=")


def test_stage_writes_the_template_licence_and_docs_and_test_workflows(tmp_path):
    # TT's template repo has LICENSE and docs/test workflows beside gds.yaml;
    # the staged tree carries them, the workflows marked as staged.
    ws = make_ws(tmp_path)
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == [], problems
    repo = ws / "release" / "tt"
    tmpl = ttlib.TEMPLATE_DIR
    assert (repo / "LICENSE").read_bytes() == (tmpl / "LICENSE").read_bytes()
    assert rec["sources"]["LICENSE"] is None
    for name in ttship.TEMPLATE_WORKFLOWS:
        text = (repo / ".github/workflows" / name).read_text()
        assert ttship.WF_MARKER.sub("", text, count=1) == (
            tmpl / ".github/workflows" / name).read_text()
        assert f".github/workflows/{name}" in rec["staged"]
    assert "TinyTapeout/tt-gds-action/docs@" in (
        repo / ".github/workflows/docs.yaml").read_text()


def test_stage_keeps_the_blocks_own_licence(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "LICENSE").write_text("MIT, the block's own\n")
    _, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert (ws / "release/tt/LICENSE").read_text() == "MIT, the block's own\n"
    assert rec["sources"]["LICENSE"] == "LICENSE"


def test_template_workflows_refresh_and_keep_edits_like_gds(tmp_path):
    ws = make_ws(tmp_path)
    repo = staged(ws)
    docs = repo / ".github/workflows/docs.yaml"
    edited = docs.read_text().replace("ubuntu-24.04", "ubuntu-latest", 1)
    docs.write_text(edited)
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == [], problems
    assert docs.read_text() == edited          # an edit of the current one stays
    assert ".github/workflows/test.yaml" in rec["staged"]   # unedited: rewritten
    (repo / ".github/workflows/test.yaml").unlink()
    ttship.release_check(ws, pdk_hash=pdk_hash())
    assert (repo / ".github/workflows/test.yaml").is_file()   # missing: staged


def test_no_template_workflow_beside_a_persons_own(tmp_path):
    ws = make_ws(tmp_path)
    plant(ws, TEMPLATE_WF)
    ttship.release_check(ws, pdk_hash=pdk_hash())
    wf = ws / "release/tt/.github/workflows"
    assert sorted(p.name for p in wf.iterdir()) == ["gds.yaml"]


def test_no_test_workflow_with_a_gates_guarded_makefile():
    # the old guarded Makefile stops a plain make: test.yaml would die there
    guarded = "$(error run with GATES=yes)\n"
    assert set(ttship.template_workflows(guarded)) == {"docs.yaml"}
    assert set(ttship.template_workflows(None)) == {"docs.yaml"}
    assert set(ttship.template_workflows("all:\n")) == {"docs.yaml", "test.yaml"}


# ---------------------------------------------------------------- re-harden

def test_template_workflow_refused_for_librelane_3_0_14(tmp_path):
    # Known answer (#131): the TT template re-hardens with 3.0.14 and
    # tt-support-tools main; we signed off with 3.1.0.dev3 and the vendored
    # commit.
    ws = make_ws(tmp_path)
    plant(ws, TEMPLATE_WF)
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_librelane_mismatch", "tt_tools_mismatch"]
    assert "3.0.14" in problems[0] and SIGNOFF_LL in problems[0]
    assert rec["shipped"][0]["librelane"] == "3.0.14"
    assert rec["signoff"]["librelane"] == SIGNOFF_LL


def test_explicit_3_0_14_pin_refused(tmp_path):
    ws = make_ws(tmp_path)
    plant(ws, pinned_wf(ll="3.0.14"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_librelane_mismatch"]


def test_matching_pin_on_the_same_pdk_passes(tmp_path):
    ws = make_ws(tmp_path)
    plant(ws, pinned_wf())
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash(SIGNOFF_PDK))
    assert problems == [], problems
    step = rec["shipped"][0]
    assert (step["librelane"], step["open_pdks"], step["tt_support_tools"]) \
        == (SIGNOFF_LL, SIGNOFF_PDK, TOOLS)


def test_matching_pin_but_librelane_fetches_another_pdk_refused(tmp_path):
    # Today's image: LibreLane 3.1.0.dev3 pins gf180mcu f6eeac7, the image's
    # PDK is open_pdks 1689ac3f - a re-harden would not be on our PDK.
    ws = make_ws(tmp_path)
    plant(ws, pinned_wf())
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash(LL_PDK))
    assert rules(problems) == ["tt_pdk_mismatch"]


def test_unknown_action_ref_refused(tmp_path):
    ws = make_ws(tmp_path)
    plant(ws, TEMPLATE_WF.replace("@ttgf26c", "@ttgf99"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_action_unknown"]


# ---------------------------------------------------------------- custom_gds

def staged_wf(ws: Path) -> str:
    return (ws / "release/tt/.github/workflows/gds.yaml").read_text()


def test_custom_gds_of_another_gds_refused(tmp_path):
    ws = make_ws(tmp_path)
    ttship.release_check(ws, pdk_hash=pdk_hash())        # stage
    (ws / "release/tt/gds" / f"{TOP}.gds").write_bytes(b"re-hardened elsewhere")
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    # staging copies the signed-off GDS back over it: the staged tree is
    # always the signed-off one ...
    assert problems == []
    # ... but a workflow that ships some other file is refused
    plant(ws, staged_wf(ws).replace("gds_path: gds/", "gds_path: old/"))
    (ws / "release/tt/old").mkdir()
    (ws / "release/tt/old" / f"{TOP}.gds").write_bytes(b"stale")
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gds_mismatch"]


# ------------------------------------- gds the block commits itself (#548)

def gds_stream(*cells: tuple[str, list[str]]) -> bytes:
    """A minimal GDSII stream: each (name, placed) cell places `placed`."""
    def rec(kind: int, dtype: int, body: bytes = b"") -> bytes:
        if len(body) % 2:
            body += b"\0"
        return (len(body) + 4).to_bytes(2, "big") + bytes([kind, dtype]) + body
    out = rec(0x00, 0x02, (600).to_bytes(2, "big"))
    out += rec(0x01, 0x02, bytes(24)) + rec(0x02, 0x06, b"lib")
    for name, placed in cells:
        out += rec(0x05, 0x02, bytes(24)) + rec(0x06, 0x06, name.encode())
        for sub in placed:
            out += rec(0x0A, 0x00) + rec(0x12, 0x06, sub.encode())
            out += rec(0x10, 0x03, bytes(8)) + rec(0x11, 0x00)
        out += rec(0x07, 0x00)
    return out + rec(0x04, 0x00)


def test_gds_top_cells_reads_the_stream(tmp_path):
    f = tmp_path / "a.gds"
    f.write_bytes(gds_stream((TOP, ["inner"]), ("inner", []), ("x", [])))
    assert ttship.gds_top_cells(f) == {TOP, "x"}
    f.write_bytes(b"not gds")
    assert ttship.gds_top_cells(f) is None


def test_committed_gds_of_an_older_harden_refused(tmp_path):
    ws = make_ws(tmp_path)
    old = gds_stream((TOP, ["cell_a"]), ("cell_a", []))
    (ws / "gds").mkdir()
    (ws / "gds" / "tile.gds").write_bytes(old)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gds_mismatch"]
    assert "gds/tile.gds" in problems[0] and TOP in problems[0]
    # the signed-off GDS there, or another block's GDS, is fine
    (ws / "gds" / "tile.gds").write_bytes(GDS)
    (ws / "gds" / "macro.gds").write_bytes(gds_stream(("macro", [])))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == []


def test_committed_gds_under_tt_by_name_refused(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tt" / "gds").mkdir(parents=True)
    (ws / "tt" / "gds" / f"{TOP}.gds").write_bytes(b"older harden")
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gds_mismatch"]
    assert f"tt/gds/{TOP}.gds" in problems[0]


def test_staged_repo_under_tt_is_not_rechecked(tmp_path):
    ws = make_ws(tmp_path)
    repo = ws / "tt" / "repo"
    ttship.release_check(ws, repo=repo, pdk_hash=pdk_hash())
    # a file in the staged repo no workflow ships is ship_problems' to
    # judge, not a block's own commit
    (repo / "old").mkdir()
    (repo / "old" / f"{TOP}.gds").write_bytes(b"older harden")
    problems, _ = ttship.release_check(ws, repo=repo, pdk_hash=pdk_hash())
    assert problems == []


def test_no_shipping_step_refused(tmp_path):
    ws = make_ws(tmp_path)
    plant(ws, "name: test\non: [push]\njobs:\n  t:\n    runs-on: x\n"
              "    steps:\n      - run: make test\n")
    # its bare `make test` is test/Makefile's RTL run, not a netlist job's
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_not_shipped"]


# ---------------------------------------------------------------- release

@pytest.fixture
def fake_pdk_hash(monkeypatch):
    monkeypatch.setattr(ttship, "librelane_pdk_hash", pdk_hash())


def test_release_refuses_the_template_workflow(tmp_path, capsys, fake_pdk_hash):
    ws = make_ws(tmp_path)
    pass_every_gate(ws)
    plant(ws, TEMPLATE_WF)
    code = check_release.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    kinds = {v["kind"] for v in out["violations"]}
    assert kinds == {"tt_ship_mismatch"}
    assert not (ws / "reports" / "checks.json").exists()
    assert out["tt_submission"]["shipped"][0]["librelane"] == "3.0.14"


def test_release_passes_and_records_both_versions(tmp_path, capsys, fake_pdk_hash):
    ws = make_ws(tmp_path)
    pass_every_gate(ws)
    code = check_release.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    doc = json.loads((ws / "reports" / "checks.json").read_text())
    rec = doc["tt_submission"]
    assert rec["signoff"]["librelane"] == SIGNOFF_LL
    assert rec["signoff"]["open_pdks"] == SIGNOFF_PDK
    assert rec["signoff"]["tt_support_tools"] == TOOLS
    assert rec["shipped"][0]["mode"] == "custom_gds"
    assert rec["shipped"][0]["gds_sha256"] == rec["signoff"]["gds_sha256"]
    # the record is inside the attested body: verify still holds
    assert attest_mod.verify(ws)["valid"], attest_mod.verify(ws)


def test_release_passes_with_a_matching_reharden_pin(tmp_path, capsys,
                                                     monkeypatch):
    monkeypatch.setattr(ttship, "librelane_pdk_hash", pdk_hash(SIGNOFF_PDK))
    ws = make_ws(tmp_path)
    pass_every_gate(ws)
    plant(ws, pinned_wf())
    code = check_release.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    shipped = out["tt_submission"]["shipped"][0]
    assert shipped["librelane"] == SIGNOFF_LL


# ---------------------------------------------------------------- the netlist (#149)

def staged(ws):
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == [], problems
    return ws / "release" / "tt"


def test_workflow_staged_before_149_is_refused(tmp_path):
    # Known answer: what release staged until now names no netlist, so
    # custom_gds ships an empty .v and precheck fails on VGND
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, "\n".join(l for l in staged_wf(ws).splitlines()
                        if "verilog_path" not in l) + "\n")
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_verilog_missing"]
    assert "VGND" in problems[0]


def test_empty_netlist_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    repo = staged(ws)
    (repo / "empty.v").write_text("")
    plant(ws, staged_wf(ws).replace("verilog_path: gl/${{ steps.top_module.outputs.TOP_MODULE }}.v",
                                    "verilog_path: empty.v"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_verilog_unpowered"]


def test_a_path_that_is_not_there_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, staged_wf(ws).replace("verilog_path: gl/", "verilog_path: nope/"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_verilog_missing"]


@pytest.mark.parametrize("name,data", [
    # the pre-PnR netlist with its comment carrying the names precheck wants:
    # a text search that kept comments would pass this one
    ("nl.v", b"// VGND VPWR\nmodule x(); endmodule\n"),
    ("other_run.v", PNL + b"// another run\n"),
])
def test_another_netlist_is_refused_on_its_bytes(tmp_path, name, data):
    ws = make_ws(tmp_path)
    repo = staged(ws)
    (repo / name).write_bytes(data)
    plant(ws, staged_wf(ws).replace("verilog_path: gl/${{ steps.top_module.outputs.TOP_MODULE }}.v",
                                    f"verilog_path: {name}"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == (["tt_verilog_unpowered"] if name == "nl.v"
                               else ["tt_verilog_mismatch"])


def test_staged_netlist_swapped_for_final_nl_is_put_back(tmp_path):
    # The staged copy can't drift: staging writes the run's bytes every time.
    ws = make_ws(tmp_path)
    repo = staged(ws)
    (repo / "gl" / f"{TOP}.v").write_bytes(
        (ws / "harden/runs/run/final/nl" / f"{TOP}.nl.v").read_bytes())
    staged(ws)
    assert (repo / "gl" / f"{TOP}.v").read_bytes() == PNL


def test_run_pnl_replaced_after_glsim_is_refused(tmp_path):
    # The run's own netlist changed after glsim read it
    ws = make_ws(tmp_path)
    pnl = ws / "harden/runs/run/final/pnl" / f"{TOP}.pnl.v"
    pnl.write_bytes(PNL + b"// another run\n")
    problems, rec = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_verilog_not_simulated"]
    assert rec["shipped"][0]["verilog_sha256"] == ttship._sha256(pnl)


def test_no_glsim_record_of_the_netlist_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "reports" / "recorded" / "gate-glsim.json").unlink()
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_verilog_not_simulated"]
    assert "run the glsim gate" in problems[0]


def test_release_records_the_netlist_beside_glsim(tmp_path, capsys, fake_pdk_hash):
    ws = make_ws(tmp_path)
    pass_every_gate(ws)
    assert check_release.main(["--workspace", str(ws)]) == 0, capsys.readouterr().out
    capsys.readouterr()
    step = json.loads((ws / "reports/checks.json").read_text())["tt_submission"]["shipped"][0]
    assert step["verilog_path"] == f"gl/{TOP}.v"
    assert step["verilog_sha256"] == step["glsim_sha256"] == ttship._sha256(
        ws / "harden/runs/run/final/pnl" / f"{TOP}.pnl.v")
    man = json.loads((ws / "release/manifest.json").read_text())
    gl = next(e for e in man["deliverables"] if e["path"] == f"gl/{TOP}.v")
    assert "glsim" in {g["gate"] for g in gl["gates"]}


def test_release_refuses_with_a_ship_mismatch(tmp_path, capsys, fake_pdk_hash):
    ws = make_ws(tmp_path)
    pass_every_gate(ws)
    record_glsim(ws, "0" * 64)
    assert check_release.main(["--workspace", str(ws)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert {v["kind"] for v in out["violations"]} == {"tt_ship_mismatch"}
    assert not (ws / "reports" / "checks.json").exists()


# ---------------------------------------------------------------- the GL test (#149)

def test_staged_gl_test_job_is_pinned_to_the_signoff_pdk(tmp_path):
    ws = make_ws(tmp_path)
    repo = staged(ws)
    jobs = yaml.safe_load(staged_wf(ws))["jobs"]
    assert jobs["gl_test"]["needs"] == "gds"
    ciel = next(s for s in jobs["gl_test"]["steps"]
                if "ciel-action" in str(s.get("uses")))
    assert ciel["with"]["pdk_version"] == SIGNOFF_PDK
    assert ciel["with"]["pdk_name"] == "gf180mcuD"
    run = next(s["run"] for s in jobs["gl_test"]["steps"] if "GATES=yes" in str(s.get("run")))
    assert "cp tt_submission/*.v test/gate_level_netlist.v" in run
    mk = (repo / "test" / "Makefile").read_text()
    assert "TOPLEVEL = counter8" in mk and "COCOTB_TEST_MODULES = test_counter8" in mk
    assert (repo / "test" / "test_counter8.py").is_file()
    assert "`ifdef USE_POWER_PINS" in (repo / "test" / "glsim_harness.v").read_text()


PAD_TB = ("import cocotb\nfrom padreset import pad_reset\n"
          "@cocotb.test()\nasync def test_x(dut):\n    pass\n")


def test_tb_using_padreset_ships_a_standalone_padreset(tmp_path):
    # TT's runner has only test/ on its path: a tb that resets through the
    # pad (as #206 asks) died there on `from padreset import`, while every
    # local check passed with engine/lib on the path
    ws = make_ws(tmp_path)
    (ws / "tb" / "test_counter8.py").write_text(PAD_TB)
    repo = staged(ws)
    text = (repo / "test" / "padreset.py").read_text()
    assert "import ttlib" not in text and "from ttlib" not in text
    probe = tmp_path / "probe"
    (probe / "cocotb").mkdir(parents=True)
    (probe / "cocotb" / "__init__.py").write_text("")
    (probe / "cocotb" / "triggers.py").write_text("FallingEdge = object\n")
    code = ("import padreset, types\n"
            "print(padreset.latency(types.SimpleNamespace()), "
            "padreset.latency(types.SimpleNamespace(**{"
            f"{ttlib.PAD_RESET_LATENCY_NET!r}: "
            "types.SimpleNamespace(value=2)})))\n")
    env = {**os.environ, "PYTHONPATH": f"{repo / 'test'}:{probe}"}
    proc = subprocess.run([sys.executable, "-c", code], env=env, cwd=tmp_path,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["0", "2"]


def test_tb_without_padreset_ships_none(tmp_path):
    repo = staged(make_ws(tmp_path))
    assert not (repo / "test" / "padreset.py").exists()


def test_bench_own_padreset_is_kept(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "test_counter8.py").write_text(PAD_TB)
    own = "PAD_RESET_LATENCY_NET = 'x'\nasync def pad_reset(*a, **k): pass\n"
    (ws / "tb" / "padreset.py").write_text(own)
    assert (staged(ws) / "test" / "padreset.py").read_text() == own


def test_test_importing_engine_lib_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    tree = staged(ws)
    (tree / "test" / "test_counter8.py").write_text(
        "import cocotb\nimport cocotblib\nfrom padreset import pad_reset\n")
    sign = ttship.signoff(ws, pdk_hash=pdk_hash())
    problems, _ = ttship.ship_problems(tree, sign)
    hit = [p for p in problems
           if p.startswith("tt_gl_test_engine_import:")]
    # padreset is not staged here, so both are missing on TT's runner
    assert len(hit) == 1 and "cocotblib, padreset" in hit[0], problems


def run_gl_test_step(repo: Path, tmp_path: Path, sim_outcome: str) -> subprocess.CompletedProcess:
    """The gl_test job's run step as Actions runs it, against a stub of
    cocotb's Makefile.sim: no GATES in the environment, as on a runner."""
    work = tmp_path / "job"
    (work / "tt_submission").mkdir(parents=True)
    (work / "tt_submission" / "counter8.v").write_text("module counter8; endmodule\n")
    (work / "test").mkdir()
    (work / "test" / "Makefile").write_text((repo / "test" / "Makefile").read_text())
    stub = tmp_path / "cocotb"
    stub.mkdir()
    (stub / "Makefile.sim").write_text(
        "all:\n"
        f"\t@echo '<testsuite>{sim_outcome}</testsuite>' > results.xml\n"
        "clean:\n"
        "\t@rm -rf sim_build\n")
    shim = tmp_path / "bin"
    shim.mkdir()
    cfg = shim / "cocotb-config"
    cfg.write_text(f"#!/bin/sh\necho {stub}\n")
    cfg.chmod(0o755)
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}"}
    env.pop("GATES", None)
    jobs = yaml.safe_load((repo / ".github/workflows/gds.yaml").read_text())["jobs"]
    run = next(s["run"] for s in jobs["gl_test"]["steps"] if "GATES=yes" in str(s.get("run")))
    return subprocess.run(["bash", "-e", "-c", run], cwd=work, env=env,
                          capture_output=True, text=True, timeout=60)


def test_staged_gl_test_step_runs_past_the_makefile_guard(tmp_path):
    # the Makefile refuses any make without GATES=yes, the clean included: the
    # first run on Actions died there (#181)
    ws = make_ws(tmp_path)
    repo = staged(ws)
    proc = run_gl_test_step(repo, tmp_path, "<testcase/>")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_staged_gl_test_step_fails_on_a_failed_test(tmp_path):
    ws = make_ws(tmp_path)
    repo = staged(ws)
    proc = run_gl_test_step(repo, tmp_path, "<testcase><failure/></testcase>")
    assert proc.returncode != 0


def test_tt_gl_test_action_on_custom_gds_is_refused(tmp_path):
    # custom_gds's pdk.json has no PDK_VERSION: gl_test would ask ciel for null
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, staged_wf(ws) + """
  gl_action:
    needs: gds
    runs-on: ubuntu-24.04
    steps:
      - uses: TinyTapeout/tt-gds-action/gl_test@ttgf26c
""")
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gl_test_no_pdk"]


@pytest.mark.parametrize("version", ["f6eeac7dad085ffcc829ccfd721f7b4ce39edcf7", "null"])
def test_gl_test_on_another_pdk_is_refused(tmp_path, version):
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, staged_wf(ws).replace(f"pdk_version: {SIGNOFF_PDK}", f"pdk_version: {version}"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert "tt_gl_pdk_mismatch" in rules(problems)


def test_vde_workflow_with_no_gl_test_job_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, staged_wf(ws).split("  # Not TT's gl_test action")[0])
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gl_test_missing"]


def test_block_with_no_tests_cant_ship(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "test_counter8.py").unlink()
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    # and with no suite test/ is empty, which TT can't read either (#508)
    assert rules(problems) == ["tt_gl_test_missing", "tt_info_incomplete"]


# --- info.yaml's author: written at stage, never from a hand edit

def staged_author(ws: Path) -> str:
    tree = ws / "release" / "tt"
    return yaml.safe_load((tree / "info.yaml").read_text())["project"]["author"]


def set_spec_author(ws: Path, line: str) -> None:
    spec = ws / "spec" / "spec.yaml"
    spec.write_text(spec.read_text() + line + "\n")


def test_stage_writes_the_default_author_and_leaves_the_gate_input(tmp_path):
    ws = make_ws(tmp_path)
    before = (ws / "harden" / "info.yaml").read_bytes()
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == []
    assert staged_author(ws) == ttship.DEFAULT_AUTHOR == "Hive"
    assert (ws / "harden" / "info.yaml").read_bytes() == before
    text = (ws / "release" / "tt" / "info.yaml").read_text()
    assert f"project:\n  top_module: {TOP}\n  author:" in text


def test_stage_takes_the_author_from_the_spec(tmp_path):
    ws = make_ws(tmp_path)
    set_spec_author(ws, 'author: "Some Lab: tiles # one"')
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == []
    assert staged_author(ws) == "Some Lab: tiles # one"


@pytest.mark.parametrize("line", ['author: ""', "author:", 'author: "  "', "author: 7"])
def test_blank_spec_author_is_refused(tmp_path, line):
    ws = make_ws(tmp_path)
    set_spec_author(ws, line)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_author_blank"]
    assert "spec/spec.yaml" in problems[0]


@pytest.mark.parametrize("kept, spec_line, want", [
    ('  author: ""  # Your name\n', None, "Hive"),      # TT's template, unedited
    ('  author:     "Hive"  # Your name\n', None, "Hive"),
    ('  author: "A Lab"\n', 'author: "The Spec"', "The Spec"),
])
def test_author_in_a_kept_info_yaml(tmp_path, kept, spec_line, want):
    ws = make_ws(tmp_path)
    (ws / "harden" / "info.yaml").write_text(
        f"# kept\nproject:\n  title: t  # stays\n{kept}"
        f"  top_module: {TOP}\n  tiles: 1x1\n" + INFO_TAIL)
    if spec_line:
        set_spec_author(ws, spec_line)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == []
    assert staged_author(ws) == want
    text = (ws / "release" / "tt" / "info.yaml").read_text()
    assert text.startswith("# kept\n") and "# stays" in text
    assert text.count("author:") == 1


def test_kept_author_the_spec_never_chose_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    name = " ".join(["Some", "Person"])
    (ws / "harden" / "info.yaml").write_text(
        f"project:\n  author: \"{name}\"\n  top_module: {TOP}\n"
        "  tiles: 1x1\n  title: counter8\n" + INFO_TAIL)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_author_unset"]
    assert "spec/spec.yaml" in problems[0]
    set_spec_author(ws, 'author: "Some Project"')
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert problems == []
    assert staged_author(ws) == "Some Project"


@pytest.mark.parametrize("info", [
    "project: {top_module: t}\n",          # not by line
    "project:\n  author: >\n    two\n    lines\n  top_module: t\n",
    "- not a mapping\n",
])
def test_info_yaml_that_cannot_take_the_author_is_refused(tmp_path, info):
    with pytest.raises(ttship.ShipError):
        ttship.stamped_info(tmp_path, info)


@pytest.mark.parametrize("edit", [
    lambda p: p.write_text(p.read_text().replace('author: "Hive"', 'author: ""')),
    lambda p: p.write_text(p.read_text().replace('  author: "Hive"\n', "")),
    lambda p: p.write_text("project: [\n"),
    lambda p: p.unlink(),
])
def test_tree_with_no_author_is_refused(tmp_path, edit):
    ws = make_ws(tmp_path)
    tree = staged(ws)
    edit(tree / "info.yaml")
    problems, _ = ttship.ship_problems(tree, ttship.signoff(ws, pdk_hash=pdk_hash()))
    # an info.yaml gone or unreadable is incomplete as well (#508), and
    # TT's own ProjectInfo refuses a blank author too (#645)
    assert set(rules(problems)) - {"tt_info_incomplete", "tt_info_rejected"} \
        == {"tt_author_blank"}


# --- custom_gds's PNG preview: optional, never quiet

def run_png_step(repo: Path, tmp_path: Path, png: bytes | None):
    """The staged report step as Actions runs it: (result, job summary)."""
    work = tmp_path / "job"
    work.mkdir()
    if png is not None:
        (work / ttship.PNG_ARTIFACT).write_bytes(png)
    summary = tmp_path / "summary.md"
    steps = yaml.safe_load((repo / ".github/workflows/gds.yaml").read_text())["jobs"]["gds"]["steps"]
    uses = [i for i, s in enumerate(steps) if "custom_gds" in s.get("uses", "")]
    assert len(uses) == 1 and "run" in steps[uses[0] + 1]
    result = subprocess.run(
        ["bash", "-e", "-c", steps[uses[0] + 1]["run"]], cwd=work, text=True,
        capture_output=True, env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)})
    return result, summary.read_text()


@pytest.mark.parametrize("png", [None, b""])
def test_png_missing_is_said_in_summary_and_annotation(tmp_path, png):
    ws = make_ws(tmp_path)
    staged(ws)
    result, summary = run_png_step(ws / "release" / "tt", tmp_path, png)
    assert result.returncode == 0, result.stderr
    assert "NOT rendered" in summary and "optional" in summary
    assert result.stdout.startswith("::warning title=PNG preview not rendered::")


def test_png_rendered_is_said_in_summary(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    result, summary = run_png_step(ws / "release" / "tt", tmp_path, b"\x89PNG")
    assert result.returncode == 0, result.stderr
    assert "rendered" in summary and "NOT" not in summary
    assert "::warning" not in result.stdout


def without_png_report(wf_text: str) -> str:
    assert ttship.PNG_REPORT_STEP in wf_text
    return wf_text.replace(ttship.PNG_REPORT_STEP, "\n")


def test_workflow_staged_before_the_png_report_is_refused(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, without_png_report(staged_wf(ws)))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_png_unreported"]


def test_png_report_rule_covers_a_tile_without_a_shipped_netlist(tmp_path):
    # An msde tile may keep its own workflow (tt_gl_test_missing leaves it
    # alone), but its custom_gds step hides a failed render all the same
    # (#507): the report step is checked with or without gl_is_shipped.
    ws = make_ws(tmp_path)
    tree = staged(ws)
    wf = tree / ".github/workflows/gds.yaml"
    wf.write_text(without_png_report(wf.read_text()))
    sign = ttship.signoff(ws, pdk_hash=pdk_hash())
    assert "tt_png_unreported" in rules(ttship.ship_problems(tree, sign)[0])
    problems, _ = ttship.ship_problems(tree, {**sign, "gl_is_shipped": False})
    assert "tt_png_unreported" in rules(problems)
    assert "tt_gl_test_missing" not in rules(problems)


# ---------------------------------------------------------- GATES guard (#551)

def _with_gl_run(ws: Path, run: str) -> str:
    """The staged workflow with the gl_test step's make lines replaced."""
    text = staged_wf(ws)
    old = "          GATES=yes make clean\n          GATES=yes make\n"
    assert old in text
    return text.replace(old, "".join(f"          {r}\n" for r in run))


def test_staged_workflow_passes_the_make_guard_check(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert "tt_gl_make_unguarded" not in rules(problems)


def test_bare_make_clean_beside_a_guarded_make_is_refused(tmp_path):
    # the first Actions run died on a bare `make clean` (#181, #551)
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, _with_gl_run(ws, ["make clean", "GATES=yes make"]))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gl_make_unguarded"]
    assert "`make clean`" in problems[0]


@pytest.mark.parametrize("run", [
    ["GATES=yes make clean && GATES=yes make"],
    ["export GATES=yes", "make clean", "make"],
    ["env GATES=yes make clean", "GATES=yes make"],
])
def test_every_make_under_gates_yes_passes(tmp_path, run):
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, _with_gl_run(ws, run))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert "tt_gl_make_unguarded" not in rules(problems)


def test_step_env_gates_yes_passes(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    text = _with_gl_run(ws, ["make clean", "make"]).replace(
        "      - name: Run the tests on the submission's netlist\n",
        "      - name: Run the tests on the submission's netlist\n"
        "        env:\n          GATES: 'yes'\n")
    plant(ws, text)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert "tt_gl_make_unguarded" not in rules(problems)


def test_bare_make_without_the_guard_is_not_checked(tmp_path):
    # the old guarded Makefile edited to let make through: outside a netlist
    # job nothing is checked
    ws = make_ws(tmp_path)
    repo = staged(ws)
    plant(ws, staged_wf(ws) + TT_TEST_JOB)
    assert ttship._gl_make_problems(repo) == []


# TT's template test.yaml (ttgf-verilog-template main): the RTL test job a
# repo made from the template keeps, which runs on every push
TT_TEST_JOB = """  test:
    runs-on: ubuntu-24.04
    steps:
      - name: Run tests
        run: |
          cd test
          make clean
          make
          python -m cocotb_tools.check_results results.xml
"""

OLD_GUARDED_MAKEFILE_HEAD = (
    "ifneq ($(GATES),yes)\n"
    "$(error this tile ships a hardened netlist: run with GATES=yes)\n"
    "endif\n")


def test_staged_makefile_has_an_rtl_branch_on_src(tmp_path):
    repo = staged(make_ws(tmp_path))
    mk = (repo / "test" / "Makefile").read_text()
    assert "$(error" not in mk
    rtl, gl = mk.split("\nelse\n")
    assert "SIM_BUILD = sim_build/rtl" in rtl
    assert "VERILOG_SOURCES += $(SRC_DIR)/counter8.v" in rtl
    assert f"VERILOG_SOURCES += $(SRC_DIR)/{TOP}.v" in rtl
    # no pad synchroniser on make_ws's tile: the bench drives the block
    assert "TOPLEVEL = counter8" in rtl and "gate_level_netlist" not in rtl
    assert "gate_level_netlist.v" in gl and "TOPLEVEL = counter8" in gl


def test_rtl_branch_runs_through_the_pad_frame(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "spec" / "spec.yaml").write_text(
        "top: counter8\nrequirements: []\n"
        "ports: {clk: {dir: input, width: 1}, rst_n: {dir: input, width: 1},"
        " q: {dir: output, width: 1}}\n"
        "tt_pins: {clk: clk, rst_n: rst_n, q: 'uo_out[0]'}\n"
        "clock: {period_ns: 20, domains: [clk]}\n")
    info = ws / "harden" / "info.yaml"
    info.write_text(info.read_text().replace("clock_hz: 0", "clock_hz: 50000000"))
    spec = speclib.load_spec(ws / "spec" / "spec.yaml")
    assert ttlib.pad_reset_latency(spec)
    repo = staged(ws)
    frame = ttlib.SIM_FRAME_PREFIX + "counter8"
    rtl = (repo / "test" / "Makefile").read_text().split("\nelse\n")[0]
    assert f"TOPLEVEL = {frame}" in rtl
    assert f"VERILOG_SOURCES += $(PWD)/{frame}.v" in rtl
    text = (repo / "test" / f"{frame}.v").read_text()
    assert f"module {frame}" in text and ttlib.PAD_RESET_LATENCY_NET in text
    # the wrapper is src/'s own, not a second copy in test/
    assert not (repo / "test" / f"{TOP}.v").exists()


def test_tile_with_macros_keeps_the_gates_guard(tmp_path):
    put = lambda *a: pytest.fail("nothing staged for a macro tile")
    assert ttship.rtl_test_sources({"top": "t", "macros": [{"cell": "m"}]},
                                   ["t.v"], put) is None
    mk = ttship.gl_test_makefile("t", ["test_t"], "glsim_harness.v")
    assert ttship._GATES_GUARD.search(mk)


def test_tt_template_test_job_beside_the_staged_one_passes(tmp_path):
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, staged_wf(ws) + TT_TEST_JOB)
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert "tt_gl_make_unguarded" not in rules(problems)


def test_bare_make_in_the_netlist_job_is_refused(tmp_path):
    # with an RTL branch, a bare make there tests src/ and passes
    ws = make_ws(tmp_path)
    staged(ws)
    plant(ws, _with_gl_run(ws, ["GATES=yes make clean", "make"]))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_gl_make_unguarded"]
    assert "RTL branch" in problems[0]


def test_old_guarded_makefile_still_holds_every_job(tmp_path):
    # a tree staged before the RTL branch: TT's test job dies on its make
    ws = make_ws(tmp_path)
    repo = staged(ws)
    mk = repo / "test" / "Makefile"
    text = mk.read_text()
    head, rest = text.split("SRC_DIR = ", 1)
    gl = rest.split("\nelse\n", 1)[1].replace("\nendif\n", "\n")
    mk.write_text(head + OLD_GUARDED_MAKEFILE_HEAD + "\n" + gl)
    plant(ws, staged_wf(ws) + TT_TEST_JOB)
    problems = ttship._gl_make_problems(repo)
    assert problems and all("tt_gl_make_unguarded" in p for p in problems)
    assert any("`make clean`" in p and "stops any make" in p for p in problems)


# --- what TT reads beside the GDS: info.yaml, docs/info.md, test/ (#508)

SPEC_10NS = (
    "top: counter8\nrequirements: []\n"
    "ports: {clk: {dir: input, width: 1}, en: {dir: input, width: 1},\n"
    "        d: {dir: input, width: 2}, q: {dir: output, width: 1}}\n"
    "clock: {period_ns: 10, domains: [clk]}\n"
    "tt_pins: {clk: clk, en: 'ui_in[3]', d: 'ui_in[1:0]',"
    " q: 'uo_out[0]'}\n")


def info_ws(tmp_path: Path) -> Path:
    """make_ws on a 10 ns clock, its harden/info.yaml the one
    write_info_yaml writes."""
    ws = make_ws(tmp_path)
    (ws / "spec" / "spec.yaml").write_text(SPEC_10NS)
    spec = yaml.safe_load(SPEC_10NS)
    ttlib.write_info_yaml(spec, ws / "harden" / "info.yaml", tiles="1x1")
    return ws


def test_write_info_yaml_writes_the_clock_and_a_pinout_per_bit(tmp_path):
    ws = info_ws(tmp_path)
    info = yaml.safe_load((ws / "harden" / "info.yaml").read_text())
    assert info["project"]["clock_hz"] == 100000000
    assert info["pinout"] == {"ui[0]": "d[0]", "ui[1]": "d[1]",
                              "ui[3]": "en", "uo[0]": "q"}


def test_the_tree_write_info_yaml_stages_ships(tmp_path):
    tree = staged(info_ws(tmp_path))
    assert "## How to test" in (tree / "docs" / "info.md").read_text()
    assert any((tree / "test").iterdir())


def test_wrong_clock_and_a_pin_without_its_port_are_mismatches(tmp_path):
    ws = info_ws(tmp_path)
    tree = staged(ws)
    info = tree / "info.yaml"
    info.write_text(info.read_text()
                    .replace("clock_hz: 100000000", "clock_hz: 50000000")
                    .replace("ui[3]: en", "ui[3]: enable_n"))
    sign = ttship.signoff(ws, pdk_hash=pdk_hash())
    spec = yaml.safe_load(SPEC_10NS)
    problems, _ = ttship.ship_problems(tree, sign, spec)
    assert rules(problems) == ["tt_info_mismatch"] * 2
    assert any("100000000 Hz" in p for p in problems)
    assert any("ui[3]" in p and "en" in p for p in problems)


def test_release_refuses_a_wrong_clock_kept_in_harden(tmp_path):
    ws = info_ws(tmp_path)
    info = ws / "harden" / "info.yaml"
    info.write_text(info.read_text()
                    .replace("clock_hz: 100000000", "clock_hz: 50000000")
                    .replace("ui[3]: en", "ui[3]: enable_n"))
    problems, _ = ttship.release_check(ws, pdk_hash=pdk_hash())
    assert rules(problems) == ["tt_info_mismatch"] * 2


# --- what TT's docs check reads that harden doesn't write (#645)

def test_completed_info_adds_what_tt_reads_and_keeps_the_rest():
    text = (f"# kept\nproject:\n  title: t  # stays\n  top_module: {TOP}\n"
            "  language: \"SystemVerilog\"\npinout:\n  ui[0]: a  # mine\n")
    out = ttship.completed_info(text, {
        "description": "Counts.", "language": "Verilog",
        "source_files": ["counter8.v", f"{TOP}.v"]})
    assert out.startswith("# kept\n") and "# stays" in out and "# mine" in out
    doc = yaml.safe_load(out)
    assert doc["yaml_version"] == ttship.INFO_YAML_VERSION == 6
    assert doc["project"]["description"] == "Counts."
    assert doc["project"]["language"] == "SystemVerilog"     # kept, not replaced
    assert doc["project"]["source_files"] == ["counter8.v", f"{TOP}.v"]
    assert doc["pinout"]["ui[0]"] == "a"
    assert len(doc["pinout"]) == 24
    assert all(doc["pinout"][f"{bus}[{i}]"] == ""
               for bus in ("uo", "uio") for i in range(8))
    assert ttship.completed_info(out, {"description": "x", "language": "x",
                                       "source_files": ["x.v"]}) == out


def test_completed_info_fills_the_analog_pins_once_ua0_is_there():
    # an msde tile names ua[0] only; TT's ProjectInfo then wants ua[1..5]
    # too and refused the r2r_dac release with five tt_info_rejected
    text = "project:\n  title: t\npinout:\n  ua[0]: vout\n  ua[3]: \"bias\"\n"
    doc = yaml.safe_load(ttship.completed_info(text, {}))
    assert doc["pinout"]["ua[0]"] == "vout" and doc["pinout"]["ua[3]"] == "bias"
    assert all(doc["pinout"][f"ua[{i}]"] == "" for i in (1, 2, 4, 5))
    assert "ua[6]" not in doc["pinout"]
    digital = ttship.completed_info("project:\n  title: t\n", {})
    assert not any(k.startswith("ua[") for k in yaml.safe_load(digital)["pinout"])


def test_staged_info_yaml_is_one_tt_project_info_loads(tmp_path):
    tree = staged(make_ws(tmp_path))
    doc = yaml.safe_load((tree / "info.yaml").read_text())
    assert doc["yaml_version"] == 6
    assert doc["project"]["language"] == "Verilog"
    assert doc["project"]["description"] == "The counter8 design."
    assert sorted(doc["project"]["source_files"]) == sorted(
        p.name for p in (tree / "src").iterdir() if p.suffix == ".v")
    assert ttship.tt_info_errors(tree) == []


def test_spec_description_is_the_staged_one(tmp_path):
    ws = make_ws(tmp_path)
    spec = ws / "spec" / "spec.yaml"
    spec.write_text(spec.read_text() + 'description: "An 8-bit counter."\n')
    tree = staged(ws)
    assert yaml.safe_load((tree / "info.yaml").read_text())[
        "project"]["description"] == "An 8-bit counter."


@pytest.mark.parametrize("edit, says", [
    (lambda t: (t / "info.yaml").write_text(
        (t / "info.yaml").read_text().replace("yaml_version: 6", "yaml_version: 5")),
     "yaml_version"),
    (lambda t: (t / "info.yaml").write_text(
        "\n".join(l for l in (t / "info.yaml").read_text().split("\n")
                  if not l.lstrip().startswith("language:"))),
     "language"),
    (lambda t: (t / "info.yaml").write_text(
        (t / "info.yaml").read_text().replace("counter8.v", "gone.v")),
     "gone.v"),
])
def test_info_yaml_tt_refuses_is_rejected(tmp_path, edit, says):
    ws = make_ws(tmp_path)
    tree = staged(ws)
    edit(tree)
    problems, _ = ttship.ship_problems(tree, ttship.signoff(ws, pdk_hash=pdk_hash()))
    rejected = [p for p in problems if p.startswith("tt_info_rejected")]
    assert rejected and says in rejected[0], problems


SPEC_HALF = SPEC_10NS.replace(
    "clock: {period_ns: 10, domains: [clk]}",
    "clock: {period_ns: 50, operating_hz: 10000000, domains: [clk]}")


def test_clock_hz_is_the_design_clock_not_a_tighter_constraint(tmp_path):
    # signed off at 50 ns (20 MHz) for slack, run at 10 MHz: info.yaml
    # says 10 MHz (#645)
    spec = yaml.safe_load(SPEC_HALF)
    assert ttlib.info_clock_hz(spec) == 10_000_000
    assert ttlib.info_clock_hz(yaml.safe_load(SPEC_10NS)) == 100_000_000
    ws = make_ws(tmp_path)
    (ws / "spec" / "spec.yaml").write_text(SPEC_HALF)
    ttlib.write_info_yaml(spec, ws / "harden" / "info.yaml", tiles="1x1")
    tree = staged(ws)
    assert yaml.safe_load((tree / "info.yaml").read_text())[
        "project"]["clock_hz"] == 10_000_000
    info = tree / "info.yaml"
    info.write_text(info.read_text().replace("clock_hz: 10000000",
                                             "clock_hz: 20000000"))
    problems, _ = ttship.ship_problems(
        tree, ttship.signoff(ws, pdk_hash=pdk_hash()), spec)
    assert rules(problems) == ["tt_info_mismatch"]
    assert "10000000 Hz" in problems[0]


def test_operating_hz_declared_after_harden_is_staged(tmp_path):
    # harden wrote info.yaml at period_ns's 20 MHz; operating_hz declared
    # later leaves harden fresh (#648), so release stages the spec's clock
    # rather than refusing what harden wrote
    ws = make_ws(tmp_path)
    before = yaml.safe_load(SPEC_HALF.replace("operating_hz: 10000000, ", ""))
    ttlib.write_info_yaml(before, ws / "harden" / "info.yaml", tiles="1x1")
    kept = (ws / "harden" / "info.yaml").read_text()
    assert "clock_hz: 20000000" in kept
    (ws / "spec" / "spec.yaml").write_text(SPEC_HALF)
    tree = staged(ws)
    assert yaml.safe_load((tree / "info.yaml").read_text())[
        "project"]["clock_hz"] == 10_000_000
    assert (ws / "harden" / "info.yaml").read_text() == kept
    problems, _ = ttship.ship_problems(
        tree, ttship.signoff(ws, pdk_hash=pdk_hash()),
        yaml.safe_load(SPEC_HALF))
    assert "tt_info_mismatch" not in rules(problems)


def test_spec_title_is_staged_and_held_and_absent_stages_as_today(tmp_path):
    # #662: TT's datasheet heading is project.title; a spec's `title`
    # replaces the top's name, one without the key stages what it did
    ws = make_ws(tmp_path)
    today = staged(ws).joinpath("info.yaml").read_text()
    spec_text = (ws / "spec" / "spec.yaml").read_text()
    spec = yaml.safe_load(spec_text)
    assert yaml.safe_load(today)["project"]["title"] == spec["top"]
    ws2 = make_ws(tmp_path / "titled")
    (ws2 / "spec" / "spec.yaml").write_text(
        spec_text + "title: \"Hive  Pulse\"\n")
    kept = (ws2 / "harden" / "info.yaml").read_text()
    tree = staged(ws2)
    info = tree / "info.yaml"
    titled = yaml.safe_load(info.read_text())
    assert titled["project"]["title"] == "Hive Pulse"
    assert {**titled, "project": {**titled["project"], "title": spec["top"]}} \
        == yaml.safe_load(today)
    assert (ws2 / "harden" / "info.yaml").read_text() == kept
    spec2 = yaml.safe_load((ws2 / "spec" / "spec.yaml").read_text())
    sign = ttship.signoff(ws2, pdk_hash=pdk_hash())
    problems, _ = ttship.ship_problems(tree, sign, spec2)
    assert "tt_info_mismatch" not in rules(problems)
    info.write_text(info.read_text().replace("Hive Pulse", "Other"))
    problems, _ = ttship.ship_problems(tree, sign, spec2)
    assert rules(problems) == ["tt_info_mismatch"]
    assert "'Hive Pulse'" in problems[0]
    # a spec without title holds nothing on it
    problems, _ = ttship.ship_problems(tree, sign, spec)
    assert "tt_info_mismatch" not in rules(problems)


def test_write_info_yaml_takes_the_spec_title_else_top(tmp_path):
    spec = yaml.safe_load(SPEC_10NS)
    ttlib.write_info_yaml(spec, tmp_path / "a.yaml", tiles="1x1")
    ttlib.write_info_yaml({**spec, "title": "Hive Pulse"},
                          tmp_path / "b.yaml", tiles="1x1")
    a = yaml.safe_load((tmp_path / "a.yaml").read_text())
    b = yaml.safe_load((tmp_path / "b.yaml").read_text())
    assert a["project"]["title"] == spec["top"]
    assert b["project"]["title"] == "Hive Pulse"
    assert {**b, "project": {**b["project"], "title": spec["top"]}} == a


def test_titled_info_keeps_comments_and_quotes_the_title():
    text = "# top\nproject:\n  title: t  # mine\n  clock_hz: 5\n"
    out = ttship.titled_info(text, {"title": "A: B #1"})
    assert out.startswith("# top\n") and "clock_hz: 5" in out
    assert yaml.safe_load(out)["project"] == {"title": "A: B #1", "clock_hz": 5}
    assert ttship.titled_info(out, {"title": "A: B #1"}) == out
    assert ttship.titled_info(text, {"top": "t"}) == text
    assert ttship.titled_info(text, None) == text


def test_clocked_info_keeps_comments_and_leaves_a_spec_without_operating_hz():
    text = "# top\nproject:\n  title: t  # mine\n  clock_hz: 20000000\n"
    half = {"clock": {"period_ns": 50, "operating_hz": 10_000_000}}
    out = ttship.clocked_info(text, half)
    assert out == text.replace("20000000", "10000000")
    assert ttship.clocked_info(out, half) == out
    assert ttship.clocked_info(text, {"clock": {"period_ns": 50}}) == text
    assert ttship.clocked_info(text, None) == text
    added = ttship.clocked_info("project:\n  title: t\n", half)
    assert yaml.safe_load(added)["project"] == {"title": "t",
                                                "clock_hz": 10_000_000}


def test_named_info_writes_names_beside_the_ports_and_keeps_comments():
    text = ("# top\nproject:\n  title: t\npinout:\n  ui[0]: d[0]  # mine\n"
            "  \"ui[2]\": \"\"\n  uio[1]: uio_in[1], uio_out[1], uio_oe[1]\n"
            "  uo[0]: q\n")
    spec = {"pin_names": {"ui[0]": "ROLL_SW", "ui[2]": "SPARE",
                          "uio[1]": "BTN", "uo[0]": "q"}}
    out = ttship.named_info(text, spec)
    assert out.startswith("# top\n")
    doc = yaml.safe_load(out)
    assert doc["pinout"] == {
        "ui[0]": "ROLL_SW (d[0])", "ui[2]": "SPARE",
        "uio[1]": "BTN (uio_in[1], uio_out[1], uio_oe[1])",
        "uo[0]": "q"}                       # already names it: kept
    assert ttship.named_info(out, spec) == out
    assert ttship.named_info(text, {}) == text
    assert ttship.named_info(text, None) == text
    with pytest.raises(ttship.ShipError):
        ttship.named_info("project:\n  title: t\npinout: {ui[0]: d}\n",
                          {"pin_names": {"ui[0]": "A"}})
    for bad in ({"uo[9]": "X"}, {"foo": "X"}, {"ui[0]": " "}, ["X"]):
        with pytest.raises(ttship.ShipError, match="pin_names"):
            ttship.named_info(text, {"pin_names": bad})


def test_pin_names_declared_after_harden_are_staged_and_pass(tmp_path):
    # harden/info.yaml names ports only; pin_names added later leave harden
    # fresh, so release stages the names and its own checks still find each
    # port the spec maps to a pin
    ws = info_ws(tmp_path)
    kept = (ws / "harden" / "info.yaml").read_text()
    text = SPEC_10NS + ('description: "An 8-bit counter."\n'
                        'pin_names: {"ui[3]": ENABLE, "uo[0]": COUNT, "ui[7]": SPARE}\n')
    (ws / "spec" / "spec.yaml").write_text(text)
    tree = staged(ws)
    doc = yaml.safe_load((tree / "info.yaml").read_text())
    assert doc["pinout"]["ui[3]"] == "ENABLE (en)"
    assert doc["pinout"]["uo[0]"] == "COUNT (q)"
    assert doc["pinout"]["ui[7]"] == "SPARE"
    assert doc["project"]["description"] == "An 8-bit counter."
    assert (ws / "harden" / "info.yaml").read_text() == kept
    problems, _ = ttship.ship_problems(
        tree, ttship.signoff(ws, pdk_hash=pdk_hash()), yaml.safe_load(text))
    assert problems == []
    assert ttship.tt_info_errors(tree) == []


@pytest.mark.parametrize("edit, refused", [
    (lambda t: (t / "docs" / "info.md").unlink(), False),
    (lambda t: (t / "docs" / "info.md").write_text(" \n"), False),
    (lambda t: [p.unlink() for p in (t / "test").rglob("*") if p.is_file()], False),
    # TT's own ProjectInfo refuses the same file (#645)
    (lambda t: (t / "info.yaml").write_text(
        (t / "info.yaml").read_text().replace("  clock_hz: 100000000\n", "")), True),
    (lambda t: (t / "info.yaml").write_text(
        (t / "info.yaml").read_text().replace("  ui[3]: en\n", "")), True),
])
def test_what_tt_reads_missing_is_incomplete(tmp_path, edit, refused):
    ws = info_ws(tmp_path)
    tree = staged(ws)
    edit(tree)
    spec = yaml.safe_load(SPEC_10NS)
    sign = ttship.signoff(ws, pdk_hash=pdk_hash())
    problems, _ = ttship.ship_problems(tree, sign, spec)
    # an empty test/ also leaves the gate-level test with nothing to run
    assert set(rules(problems)) - {"tt_gl_test_missing"} \
        == {"tt_info_incomplete"} | ({"tt_info_rejected"} if refused else set())
    assert rules(problems).count("tt_info_incomplete") == 1


def test_a_kept_docs_info_md_is_shipped_as_is(tmp_path):
    ws = info_ws(tmp_path)
    (ws / "docs").mkdir()
    (ws / "docs" / "info.md").write_text("# by hand\n")
    assert (staged(ws) / "docs" / "info.md").read_text() == "# by hand\n"
