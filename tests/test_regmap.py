"""Register maps from SystemRDL (#95): engine/lib/regmaplib.py,
engine/scripts/regmap.py, and the regmap legs of check_lint and check_sim.

The fast tests build a register model by hand and need neither PeakRDL nor
a simulator. The `slow` ones run the real chain through the eda image on
tests/fixtures/regmap (a four-register .rdl): systemrdl-compiler and
PeakRDL-cheader (installed on first use, regmaplib.ensure_deps), Verilator
and Icarus via check_lint, cocotb on Icarus via check_sim."""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
FIXTURE = REPO / "tests" / "fixtures" / "regmap"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import regmaplib  # noqa: E402
import speclib  # noqa: E402

RDL_REL = "rtl/demo_regs.rdl"
SPEC = {"top": "demo_regs", "regmap": RDL_REL}

# the fixture's map, by hand (tests/fixtures/regmap/README.md)
MODEL = {
    "name": "demo_regs", "width": 32,
    "regs": [
        {"name": "ctrl", "offset": 0x0, "desc": "", "fields": [
            {"name": "en", "lsb": 0, "width": 1, "kind": "rw", "reset": 1,
             "desc": ""},
            {"name": "div", "lsb": 8, "width": 8, "kind": "rw",
             "reset": 0x10, "desc": ""}]},
        {"name": "status", "offset": 0x4, "desc": "", "fields": [
            {"name": "busy", "lsb": 0, "width": 1, "kind": "ro", "reset": 0,
             "desc": ""},
            {"name": "count", "lsb": 4, "width": 8, "kind": "ro", "reset": 0,
             "desc": ""}]},
        {"name": "irq", "offset": 0x8, "desc": "", "fields": [
            {"name": "done", "lsb": 0, "width": 1, "kind": "w1c", "reset": 0,
             "desc": ""}]},
        {"name": "scratch", "offset": 0xC, "desc": "", "fields": [
            {"name": "v", "lsb": 0, "width": 32, "kind": "rw",
             "reset": 0xCAFE0000, "desc": ""}]},
    ],
}
HAND_MAP = {"ctrl": (0x0, 0x00001001), "status": (0x4, 0x0),
            "irq": (0x8, 0x0), "scratch": (0xC, 0xCAFE0000)}


def kinds(violations):
    return sorted(v["kind"] for v in violations)


def hand_ws(tmp_path: Path) -> Path:
    """A workspace holding the fixture .rdl and files rendered from the
    hand-built MODEL, as regmap.py would write them."""
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    rdl_text = (FIXTURE / "demo_regs.rdl").read_text(encoding="utf-8")
    (ws / RDL_REL).write_text(rdl_text, encoding="utf-8")
    paths = regmaplib.generated_paths("demo_regs")
    for which, body, cmt in (
            ("rtl", regmaplib.render_verilog(MODEL), "//"),
            ("tb", regmaplib.render_tests(MODEL, RDL_REL), "#")):
        p = ws / paths[which]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(regmaplib.with_header(body, RDL_REL, rdl_text, cmt),
                     encoding="utf-8")
    return ws


# ------------------------------------------------------------------ fast
@pytest.mark.parametrize("value, ok", [
    ("rtl/regs.rdl", True),
    ("rtl/sub/regs.rdl", True),
    ("regs.rdl", False),
    ("rtl/regs.yaml", False),
    ("/abs/rtl/regs.rdl", False),
    ("rtl/../regs.rdl", False),
    ("", False),
    (3, False),
])
def test_regmap_key_lint(value, ok):
    assert (regmaplib.lint_regmap_key({"regmap": value}) is None) == ok
    found = [v for v in speclib.lint_spec({"regmap": value})
             if v["kind"] == "regmap_bad_path"]
    assert bool(found) != ok


def test_no_regmap_key_is_not_a_finding(tmp_path):
    assert regmaplib.lint_regmap_key({}) is None
    assert regmaplib.check_generated(tmp_path, {"top": "x"}, "rtl",
                                     "lint") == []
    assert regmaplib.regmap_tb_module(tmp_path, {"top": "x"}) is None


@pytest.mark.parametrize("edit, msg", [
    (lambda m: m["regs"][1].update(offset=0x2), "not aligned"),
    (lambda m: m["regs"][1].update(offset=0x0), "two registers"),
    (lambda m: m["regs"][0]["fields"][1].update(reset=0x100),
     "does not fit"),
    (lambda m: m["regs"][0]["fields"][0].update(kind="rclr"), "kind"),
    (lambda m: m.update(width=24), "bus width"),
])
def test_validate_refuses_what_the_template_cannot_render(edit, msg):
    m = json.loads(json.dumps(MODEL))
    edit(m)
    with pytest.raises(regmaplib.RegmapError, match=msg):
        regmaplib.validate(m)


def test_rendered_block_and_markdown_carry_the_hand_map():
    regmaplib.validate(MODEL)
    v = regmaplib.render_verilog(MODEL)
    assert "module demo_regs (" in v
    assert "input  wire [3:0]   addr" in v
    for name, (off, _) in HAND_MAP.items():
        assert f"ADDR_{name.upper()} = 4'h{off:x};" in v
    md = regmaplib.render_markdown(MODEL, RDL_REL)
    for name, (off, reset) in HAND_MAP.items():
        assert f"| {off:#06x} | {name} | {reset:#010x} |" in md
    assert regmaplib.addr_width(MODEL) == 4


def test_generated_tests_are_tagged_with_the_auto_requirement():
    t = regmaplib.render_tests(MODEL, RDL_REL)
    rid = regmaplib.auto_req_id("demo_regs")
    assert rid == "REGMAP-DEMO_REGS"
    for name in HAND_MAP:
        assert re.search(rf"# req: {rid}\n@cocotb.test\(\)\nasync def "
                         rf"test_reg_{name}\(dut\)", t), name


def test_freshly_generated_files_pass_the_hash_check(tmp_path):
    ws = hand_ws(tmp_path)
    assert regmaplib.check_generated(ws, SPEC, "rtl", "lint") == []
    assert regmaplib.check_generated(ws, SPEC, "tb", "sim") == []
    assert regmaplib.regmap_tb_module(ws, SPEC) == ("test_demo_regs",
                                                    "demo_regs")


def test_hand_edited_reset_value_fails_the_hash_check(tmp_path):
    ws = hand_ws(tmp_path)
    v = ws / "rtl" / "demo_regs.v"
    text = v.read_text(encoding="utf-8")
    edited = text.replace("ctrl_en_q <= 1'h1;", "ctrl_en_q <= 1'h0;", 1)
    assert edited != text
    v.write_text(edited, encoding="utf-8")
    found = regmaplib.check_generated(ws, SPEC, "rtl", "lint")
    assert kinds(found) == ["regmap_hand_edited"]
    assert found[0]["file"] == "rtl/demo_regs.v"


def test_removing_the_hash_lines_is_a_hand_edit(tmp_path):
    ws = hand_ws(tmp_path)
    t = ws / regmaplib.TB_SUBDIR / "test_demo_regs.py"
    lines = t.read_text(encoding="utf-8").split("\n")
    t.write_text("\n".join(lines[:2] + lines[4:]), encoding="utf-8")
    assert kinds(regmaplib.check_generated(ws, SPEC, "tb", "sim")) == \
        ["regmap_hand_edited"]


def test_rdl_changed_since_generation_is_stale(tmp_path):
    ws = hand_ws(tmp_path)
    rdl = ws / RDL_REL
    rdl.write_text(rdl.read_text(encoding="utf-8").replace(
        "scratch @ 0xC", "scratch @ 0x10"), encoding="utf-8")
    assert kinds(regmaplib.check_generated(ws, SPEC, "rtl", "lint")) == \
        ["regmap_stale"]
    assert kinds(regmaplib.check_generated(ws, SPEC, "tb", "sim")) == \
        ["regmap_stale"]


def test_missing_rdl_or_generated_files_are_findings(tmp_path):
    ws = hand_ws(tmp_path)
    shutil.rmtree(ws / regmaplib.TB_SUBDIR)
    assert kinds(regmaplib.check_generated(ws, SPEC, "tb", "sim")) == \
        ["regmap_not_generated"]
    assert regmaplib.regmap_tb_module(ws, SPEC) is None
    (ws / RDL_REL).unlink()
    assert kinds(regmaplib.check_generated(ws, SPEC, "rtl", "lint")) == \
        ["regmap_missing_rdl"]


# ------------------------------------------------------------------ slow
def fixture_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    for d in ("rtl", "spec", "tb", "log"):
        (ws / d).mkdir(parents=True)
    shutil.copy(FIXTURE / "demo_regs.rdl", ws / RDL_REL)
    shutil.copy(FIXTURE / "spec.yaml", ws / "spec" / "spec.yaml")
    shutil.copy(FIXTURE / "test_top.py", ws / "tb" / "test_top.py")
    return ws


def generate(ws: Path, capsys) -> dict:
    import regmap
    code = regmap.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    return out


def rehash(path: Path, edit) -> None:
    """Edit a generated file's body and write its hash again, as someone
    hiding a hand edit would: the hash check passes, the sim must not."""
    rdl_rel, cmt = RDL_REL, "//" if path.suffix == ".v" else "#"
    hdr = regmaplib.read_header(path.read_text(encoding="utf-8"))
    assert hdr is not None
    body = edit(hdr[1])
    assert body != hdr[1]
    rdl_text = (path.parents[1 if cmt == "//" else 2] / rdl_rel).read_text(
        encoding="utf-8")
    path.write_text(regmaplib.with_header(body, rdl_rel, rdl_text, cmt),
                    encoding="utf-8")


@pytest.mark.slow
def test_four_register_rdl_reproduces_the_hand_checked_map(tmp_path, capsys):
    ws = fixture_ws(tmp_path)
    out = generate(ws, capsys)
    assert out["requirement"] == "REGMAP-DEMO_REGS"
    assert out["model"] == MODEL
    h = (ws / "reports" / "demo_regs.h").read_text(encoding="utf-8")
    for name, (off, _) in HAND_MAP.items():
        assert f"#define DEMO_REGS__{name.upper()}_OFFSET {off:#x}" in h
    assert "#define DEMO_REGS__CTRL__DIV_bm 0xff00" in h
    assert "#define DEMO_REGS__CTRL__DIV_reset 0x10" in h
    assert "#define DEMO_REGS__SCRATCH__V_reset 0xcafe0000" in h
    md = (ws / "reports" / "regmap.md").read_text(encoding="utf-8")
    for name, (off, reset) in HAND_MAP.items():
        assert f"| {off:#06x} | {name} | {reset:#010x} |" in md
    # what regmap.py wrote is exactly what the hand-built model renders
    assert regmaplib.read_header((ws / "rtl" / "demo_regs.v").read_text(
        encoding="utf-8"))[1] == regmaplib.render_verilog(MODEL)


@pytest.mark.slow
def test_unsupported_rdl_is_a_finding_not_a_crash(tmp_path, capsys):
    import regmap
    ws = fixture_ws(tmp_path)
    (ws / RDL_REL).write_text(
        "addrmap bad { reg { field { sw = rw; hw = r; } a[7:0]; } r0 @ 0x0;"
        " reg { field { sw = rw; hw = r; } b[7:0]; } r1 @ 0x2; };\n",
        encoding="utf-8")
    code = regmap.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert kinds(out["violations"]) == ["regmap_unsupported"]


@pytest.mark.slow
def test_generated_block_passes_lint_and_its_own_sim_tests(tmp_path, capsys):
    import check_lint
    import check_sim
    ws = fixture_ws(tmp_path)
    generate(ws, capsys)
    code = check_lint.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    code = check_sim.main(["--workspace", str(ws), "--window", "0"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    regs = {k for k in out["tests_run"] if k.startswith("regmap.")}
    assert len(regs) == len(HAND_MAP), out["tests_run"]


@pytest.mark.slow
def test_hand_edited_reset_value_fails_lint(tmp_path, capsys):
    import check_lint
    ws = fixture_ws(tmp_path)
    generate(ws, capsys)
    v = ws / "rtl" / "demo_regs.v"
    v.write_text(v.read_text(encoding="utf-8").replace(
        "ctrl_en_q <= 1'h1;", "ctrl_en_q <= 1'h0;", 1), encoding="utf-8")
    code = check_lint.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert "regmap_hand_edited" in kinds(out["violations"])


@pytest.mark.slow
def test_swapped_offsets_fail_the_generated_sim_tests(tmp_path, capsys):
    import check_sim
    ws = fixture_ws(tmp_path)
    generate(ws, capsys)

    def swap(body: str) -> str:
        body = body.replace("ADDR_CTRL = 4'h0;", "ADDR_CTRL = @;")
        body = body.replace("ADDR_SCRATCH = 4'hc;", "ADDR_SCRATCH = 4'h0;")
        return body.replace("ADDR_CTRL = @;", "ADDR_CTRL = 4'hc;")
    rehash(ws / "rtl" / "demo_regs.v", swap)
    assert regmaplib.check_generated(
        ws, speclib.load_spec(ws / "spec" / "spec.yaml"), "rtl", "lint") == []
    code = check_sim.main(["--workspace", str(ws), "--window", "0"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    failed = [v for v in out["violations"] if v["kind"] == "test_failed"]
    assert failed, out["violations"]
    assert all(v["refs"] == ["REGMAP-DEMO_REGS"] for v in failed)
    assert {v["module"] for v in failed} >= {"test_reg_ctrl",
                                           "test_reg_scratch"}
