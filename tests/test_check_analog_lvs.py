"""engine/scripts/check_analog_lvs.py: the ade `lvs` gate (docs/design.md
1.5, 5, "### M9."). Real magic extraction + netgen LVS, under the PDK's
own setup, against M8's own netlist/<block>.cir (docs/spikes/glayout.md:
"the spike's own LVS only compared gLayout's output with itself... not a
real schematic-vs-layout LVS" - this one is)."""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import check_analog_lvs  # noqa: E402
import gate  # noqa: E402
import layout_gen  # noqa: E402
import yaml as _yaml  # noqa: E402

CORPUS = REPO / "corpus" / "ade"
GATES_YAML = ENGINE / "reference" / "gates.yaml"


def _lvs_gate_row():
    rows = _yaml.safe_load(GATES_YAML.read_text(encoding="utf-8"))["gates"]["ade"]
    return rows["lvs"]


def make_ws(tmp_path: Path, block: str) -> Path:
    """A workspace holding the rung's own generator, M8 netlist, sizing,
    spec and post-layout bench - what faults.py's scratch copy carries."""
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    for sub in ("layout", "netlist", "sizing", "layout_ref"):
        src = CORPUS / block / sub
        if src.is_dir():
            (ws / sub).mkdir()
            for f in src.iterdir():
                if f.is_file() and f.suffix != ".gds":
                    shutil.copy2(f, ws / sub / f.name)
    (ws / "spec").mkdir()
    shutil.copy2(CORPUS / block / "spec.yaml", ws / "spec" / "spec.yaml")
    ws.joinpath("state.json").write_text(
        json.dumps({"version": 3, "skill": "ade", "block": block}),
        encoding="utf-8")
    return ws


def import_plant(block: str, name: str):
    path = CORPUS / block / "faults" / name
    spec = importlib.util.spec_from_file_location(f"plant_{block}_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.plant


def run_json(args, tmp_path):
    # --out, not capsys - see test_check_analog_drc.py's own run_json for
    # why (a vendor GF180 pymacros import prints a stray line the first
    # time any test in the session imports it).
    out_path = tmp_path / "result.json"
    code = check_analog_lvs.main([*args, "--out", str(out_path)])
    return code, json.loads(out_path.read_text(encoding="utf-8"))

def run_err(args, capsys):
    """An exit-2 refusal goes to stdout whether or not --out is given
    (checklib.cli_wrap).
    Only for runs that never import the GF180 pymacros, whose first import
    prints a stray line."""
    code = check_analog_lvs.main(args)
    return code, json.loads(capsys.readouterr().out)



def test_find_reference_netlist_refuses_with_neither_source(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    try:
        check_analog_lvs.find_reference_netlist(ws, "mirror")
        assert False, "expected CheckError"
    except Exception as exc:  # CheckError
        assert "no reference schematic" in str(exc)


def test_find_reference_netlist_reads_m8_cir(tmp_path):
    ws = tmp_path / "ws"
    (ws / "netlist").mkdir(parents=True)
    cir = ws / "netlist" / "mirror.cir"
    cir.write_text("* M8\n", encoding="utf-8")
    assert check_analog_lvs.find_reference_netlist(ws, "mirror") == cir


def test_find_reference_netlist_has_no_stand_in_fallback(tmp_path):
    ws = tmp_path / "ws"
    (ws / "layout_ref").mkdir(parents=True)
    (ws / "layout_ref" / "mirror.spice").write_text("* standin\n",
                                                    encoding="utf-8")
    with pytest.raises(Exception, match="no reference schematic"):
        check_analog_lvs.find_reference_netlist(ws, "mirror")


def test_reference_cell_is_spec_top(tmp_path):
    ws = tmp_path / "ws"
    (ws / "spec").mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text("top: current_mirror\n",
                                           encoding="utf-8")
    text = ".subckt current_mirror a b\n.ends\n"
    assert check_analog_lvs.reference_cell(ws, "mirror", text) == "current_mirror"
    with pytest.raises(Exception, match="declares no .subckt"):
        check_analog_lvs.reference_cell(ws, "mirror", ".subckt other a\n.ends\n")


def test_sized_reference_applies_sizing_to_subckt_defaults_only():
    text = (".subckt r2r_dac bmsb blsb vout r_width=2e-6 r_length=1e-5 "
            "r2_length=1e-5\n"
            "xr bmsb vout rm1 r_width={r_width} r_length={r2_length}\n"
            ".ends r2r_dac\n")
    sized, applied = check_analog_lvs.sized_reference(
        text, "r2r_dac", {"r2_length": {"value": 2e-5}, "vbias": 1.0})
    assert applied == {"r2_length": 2e-5}
    assert "r2_length=2e-05\n" in sized.splitlines(keepends=True)[0]
    assert "r_length=1e-5 " in sized
    assert "r_length={r2_length}" in sized



def test_sized_reference_reads_yaml_exponent_strings_as_numbers():
    # yaml.safe_load gives "1e-06" (no decimal point) back as a string.
    text = ".subckt cmp a b w_tail=6e-6\nxm a b a a nfet w={w_tail}\n.ends\n"
    sized, applied = check_analog_lvs.sized_reference(
        text, "cmp", {"w_tail": {"value": "1e-06"}})
    assert applied == {"w_tail": 1e-6}
    assert "w_tail=1e-06\n" in sized.splitlines(keepends=True)[0]


def test_sized_reference_refuses_a_non_numeric_value():
    text = ".subckt cmp a b w_tail=6e-6\n.ends\n"
    with pytest.raises(check_analog_lvs.CheckError, match="w_tail"):
        check_analog_lvs.sized_reference(
            text, "cmp", {"w_tail": {"value": "2*w_in"}})
    sized, _ = check_analog_lvs.sized_reference(
        text, "cmp", {"w_tail": {"value": 2e-6}})
    assert "w_tail=2e-06" in sized


def test_sized_reference_replaces_global_params():
    text = (".param w_tail=6e-6 w_in=4e-6\n"
            ".subckt cmp a b\n"
            "xm a b a a nfet w={w_tail} l=2.8e-7\n.ends\n")
    sized, applied = check_analog_lvs.sized_reference(
        text, "cmp", {"w_tail": {"value": 1e-5}})
    assert applied == {"w_tail": 1e-5}
    assert sized.splitlines()[0] == ".param w_tail=1e-05 w_in=4e-6"
    assert sized.count(".param") == 1


def test_sized_reference_defines_bench_supplied_params():
    # A library whose bench supplies the .param lines: netgen has no bench,
    # so every sizing name the subckt uses must be defined for it.
    text = ("* lib\n.subckt cmp a b\n"
            "xm a b a a nfet w={w_tail} l={l_tail}\n.ends\n")
    sized, applied = check_analog_lvs.sized_reference(
        text, "cmp", {"w_tail": {"value": 1e-5}, "l_tail": 2.8e-7,
                      "vbias": 1.0})
    assert applied == {"w_tail": 1e-5, "l_tail": 2.8e-7}
    lines = sized.splitlines()
    assert lines[1] == ".param w_tail=1e-05 l_tail=2.8e-07"
    assert lines[2].startswith(".subckt cmp")
    assert "vbias" not in sized

def test_unlaunchable_magic_is_a_refusal_not_a_stale_pass(unlaunchable_eda, tmp_path, capsys):
    ws = unlaunchable_eda
    code, out = run_err(["--workspace", str(ws)], capsys)
    assert code == 2, out
    assert out["status"] == "error"
    assert "failed to launch" in out["remediation"]
    assert not (ws / "log" / "lvs" / "blk.spice").exists()


@pytest.mark.slow
def test_clean_mirror_passes_real_lvs(tmp_path):
    ws = make_ws(tmp_path, "mirror")
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 0, out
    assert out["violations"] == []
    assert out["reference"] == "netlist/mirror.cir"
    assert out["reference_cell"] == "current_mirror"
    gate_result = gate.evaluate("lvs", _lvs_gate_row(), out)
    assert gate_result["status"] == "pass"


@pytest.mark.slow
def test_clean_r2r_dac_passes_real_lvs(tmp_path):
    ws = make_ws(tmp_path, "r2r_dac")
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 0, out
    assert out["reference"] == "netlist/r2r_dac.cir"
    assert out["sizing_applied"] == {"r_length": 1e-5, "r2_length": 1e-5}


@pytest.mark.slow
def test_swapped_net_fails_lvs(tmp_path):
    ws = make_ws(tmp_path, "mirror")
    plant = import_plant("mirror", "plant_lvs_swapped_net.py")
    plant(ws)
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 1, out
    kinds = {v["kind"] for v in out["violations"]}
    assert "lvs_mismatch" in kinds
    gate_result = gate.evaluate("lvs", _lvs_gate_row(), out)
    assert gate_result["status"] == "fail"


@pytest.mark.slow
@pytest.mark.parametrize("block", ["mirror", "r2r_dac"])
def test_device_sized_differently_fails_lvs(tmp_path, block):
    ws = make_ws(tmp_path, block)
    plant = import_plant(block, "plant_lvs_sized_differently.py")
    plant(ws)
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 1, out
    assert {v["kind"] for v in out["violations"]} == {"lvs_mismatch"}
    assert "property error" in out["violations"][0]["msg"].lower()
    gate_result = gate.evaluate("lvs", _lvs_gate_row(), out)
    assert gate_result["status"] == "fail"


STDCELL = REPO / "tests" / "fixtures" / "ade-stdcell"
BUF_1 = "gf180mcu_fd_sc_mcu7t5v0__buf_1"


def stdcell_ws(tmp_path: Path, ref_cell: str = BUF_1) -> Path:
    """tests/fixtures/ade-stdcell with its reference calling `ref_cell` in
    place of the buf_1 the layout draws."""
    ws = tmp_path / "ws"
    shutil.copytree(STDCELL, ws)
    ref = ws / "netlist" / "stdbuf.cir"
    ref.write_text(ref.read_text(encoding="utf-8").replace(BUF_1, ref_cell),
                   encoding="utf-8")
    return ws


def test_with_std_cells_puts_the_pdk_subckt_before_its_use():
    text, cells = check_analog_lvs.with_std_cells(
        (STDCELL / "netlist" / "stdbuf.cir").read_text(encoding="utf-8"))
    assert cells == [BUF_1]
    assert text.index(f".SUBCKT {BUF_1}") < text.index(".subckt stdbuf")
    same, none = check_analog_lvs.with_std_cells(".subckt a x\n.ends\n")
    assert (same, none) == (".subckt a x\n.ends\n", [])


@pytest.mark.slow
def test_std_cell_is_compared_flat_on_both_sides(tmp_path):
    # shakedown breakage 21: finalize() flattens a std cell into its FETs,
    # so the reference gets the cell's own transistors too.
    code, out = run_json(["--workspace", str(stdcell_ws(tmp_path))], tmp_path)
    assert code == 0, out
    assert out["std_cells_flattened"] == [BUF_1]
    assert gate.evaluate("lvs", _lvs_gate_row(), out)["status"] == "pass"


@pytest.mark.slow
def test_wrong_std_cell_fails_lvs(tmp_path):
    ws = stdcell_ws(tmp_path, "gf180mcu_fd_sc_mcu7t5v0__buf_2")
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 1, out
    assert {v["kind"] for v in out["violations"]} == {"lvs_mismatch"}


@pytest.mark.slow
def test_cell_nobody_defines_is_a_refusal(tmp_path, capsys):
    ws = stdcell_ws(tmp_path, "mybuf")
    code = check_analog_lvs.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert code == 2, out
    assert "mybuf as black boxes" in out["remediation"]


PPOLY = """.subckt top a b vss
X1 a m vss ppolyf_u r_width=2u r_length={l1}
X2 m b vss ppolyf_u r_width=2u r_length=150u
.ends
"""


@pytest.mark.slow
def test_wrong_ppolyf_u_length_fails_lvs(tmp_path):
    # netgen reads ppolyf_u as a placeholder cell but still compares its
    # r_length under the PDK setup; a 100u unit where 150u was drawn fails.
    import layoutlib
    (tmp_path / "lay.spice").write_text(PPOLY.format(l1="150u"),
                                        encoding="utf-8")
    results = {}
    for l1 in ("150e-6", "100e-6"):
        (tmp_path / "ref.spice").write_text(PPOLY.format(l1=l1),
                                            encoding="utf-8")
        results[l1] = layoutlib.run_netgen_lvs(
            tmp_path, "lay.spice", "top", "ref.spice", "top", "out.log")
    assert results["150e-6"][0] is True
    matched, text = results["100e-6"]
    assert matched is False
    assert "r_length" in text and "property errors" in text


# ---- klayout second opinion (#117)

def test_split_verdict_is_its_own_violation_carrying_both_reports():
    for ng, kl in ((True, False), (False, True)):
        out = check_analog_lvs.lvs_violations(
            "netlist/m.cir", "m", ng, "NG TAIL", "log/lvs/netgen_lvs.log",
            kl, "KL SUMMARY", [{"what": "net"}], "log/lvs/klayout/m.lvsdb")
        assert [v["kind"] for v in out] == ["lvs_extractors_disagree"]
        v = out[0]
        assert v["severity"] == "error"
        assert "NG TAIL" in v["msg"] and "KL SUMMARY" in v["msg"]
        assert v["netgen"]["matched"] is ng
        assert v["klayout"]["matched"] is kl
        assert v["klayout"]["findings"] == [{"what": "net"}]


def test_both_failing_is_a_mismatch_from_each_and_both_passing_is_clean():
    args = ("netlist/m.cir", "m")
    both = check_analog_lvs.lvs_violations(
        *args, False, "NG", "l", False, "KL", [{"what": "net"}], "db")
    assert [(v["kind"], v["source"]) for v in both] == [
        ("lvs_mismatch", "netgen"), ("lvs_mismatch", "klayout")]
    assert both[1]["locations"] == [{"what": "net"}]
    assert check_analog_lvs.lvs_violations(
        *args, True, "", "l", True, "", [], "db") == []


KL_DECK_CLASSES = {"nfet_03v3": ("M", "nfet_03v3"),
                   "ppolyf_u": ("R", "ppolyf_u"),
                   "np_3p3": ("D", "np_3p3"),
                   "cap_mim_2f0ff": ("C", "cap_mim_2f0fF")}


def test_klayout_reference_turns_device_calls_into_its_classes(monkeypatch):
    import layoutlib
    monkeypatch.setattr(layoutlib, "klayout_device_classes",
                        lambda deck: KL_DECK_CLASSES)
    text = """.param wn=2u
.subckt top a b vss w=wn l=0.5u
X1 a b vss vss nfet_03v3 W={w*2} L=l
X2 a b vss ppolyf_u r_width=1u r_length=10u
X3 a vss np_3p3 area=1p pj=4u
X4 a b cap_mim_2f0_m4m5_noshield c_width=3u c_length=4u
X5 a b sub
.ends
"""
    out = layoutlib.klayout_reference(text, Path("deck"))
    lines = {ln.split()[0]: ln.split() for ln in out.splitlines()
             if ln.strip()}
    assert ".param" not in lines
    assert lines[".subckt"] == [".subckt", "top", "a", "b", "vss"]
    assert lines["M1"] == ["M1", "a", "b", "vss", "vss", "nfet_03v3",
                           "W=4e-06", "L=5e-07"]
    assert lines["R2"][-2:] == ["W=1e-06", "L=1e-05"]
    assert lines["D3"][-2:] == ["A=1e-12", "P=4e-06"]
    # the MIM's ngspice name as the deck's class of its density
    assert lines["C4"] == ["C4", "a", "b", "cap_mim_2f0fF", "W=3e-06",
                           "L=4e-06"]
    assert lines["X5"] == ["X5", "a", "b", "sub"]


def test_klayout_reference_refuses_an_expression_it_cannot_resolve(monkeypatch):
    import layoutlib
    monkeypatch.setattr(layoutlib, "klayout_device_classes",
                        lambda deck: KL_DECK_CLASSES)
    with pytest.raises(layoutlib.LayoutError):
        layoutlib.klayout_reference(
            ".subckt top a b\nX1 a b a a nfet_03v3 W={nosuch*2} L=1u\n.ends\n",
            Path("deck"))


KL_MAIN = "align\nmax_res(1e7)\n\nresult = compare\n\nresult &= x\n"
KL_RES = ("extract_devices(resistor_with_bulk('ppolyf_u', 350, BResistor),"
          " {})\nextract_devices(resistor('rm1', 0.09, NResistor), {})\n"
          "extract_devices(mos4('nfet_03v3'), {})\n"
          "extract_devices(capacitor('cap_mim_2f0fF', 2e-15), {})\n"
          "extract_devices(diode('diode_nd2ps_03v3'), {})\n")


def _fake_deck(root: Path, derivations: str, main: str = KL_MAIN) -> Path:
    deck = root / "lvs"
    (deck / "rule_decks").mkdir(parents=True)
    (deck / "run_lvs.py").write_text("# deck\n", encoding="utf-8")
    (deck / "gf180mcu.lvs").write_text(main, encoding="utf-8")
    (deck / "rule_decks" / "general_derivations.lvs").write_text(
        derivations, encoding="utf-8")
    (deck / "rule_decks" / "res_extraction.lvs").write_text(
        KL_RES, encoding="utf-8")
    return deck


KL_DERIVATIONS = """  via2_n_cap = via2.not(fusetop)
  via3_n_cap = via3.not(fusetop)
  top_via_cap = via4.and(fusetop)
"""


def test_klayout_deck_copy_connects_wiring_vias_under_a_mim_b_cap(
        tmp_path, monkeypatch):
    """C11j: the deck opens every via2 under FuseTop; the copy the run
    uses re-derives via2 (5LM/6LM) and via3 (6LM) under MIM option B, and
    leaves the PDK's own deck untouched."""
    import layoutlib
    src = _fake_deck(tmp_path / "pdk", KL_DERIVATIONS)
    monkeypatch.setattr(layoutlib, "klayout_lvs_dir", lambda: src)
    dest = layoutlib.patched_klayout_lvs_deck(tmp_path / "run" / "deck")
    text = (dest / "rule_decks" / "general_derivations.lvs").read_text()
    assert text.startswith(KL_DERIVATIONS)
    assert "if MIM_OPTION == 'B'" in text
    assert "via2_n_cap = via2 if %w[5LM 6LM].include?(METAL_LEVEL)" in text
    assert "via3_n_cap = via3 if METAL_LEVEL == '6LM'" in text
    assert (dest / "run_lvs.py").is_file()
    assert (src / "rule_decks" / "general_derivations.lvs").read_text() \
        == KL_DERIVATIONS
    # a rerun replaces the copy, never patches it twice
    dest = layoutlib.patched_klayout_lvs_deck(tmp_path / "run" / "deck")
    assert (dest / "rule_decks" / "general_derivations.lvs").read_text() \
        .count("if MIM_OPTION == 'B'") == 1


def test_klayout_deck_copy_compares_w_and_l_within_netgens_tolerance(
        tmp_path, monkeypatch):
    """C11q: the deck compares resistor and MOS W and L exactly; sizes that
    do not split on the 5 nm grid (a serpentine of 4 segments, a W over 4
    fingers) drew 0.01 um off and klayout left them unmatched while netgen
    (1 %) matched. The copy sets netgen's relative tolerance on every
    resistor and MOS class, and on nothing else, before the compare."""
    import layoutlib
    src = _fake_deck(tmp_path / "pdk", KL_DERIVATIONS)
    monkeypatch.setattr(layoutlib, "klayout_lvs_dir", lambda: src)
    dest = layoutlib.patched_klayout_lvs_deck(tmp_path / "run" / "deck")
    text = (dest / "gf180mcu.lvs").read_text()
    head, tail = text.split("result = compare\n")
    for cls in ("ppolyf_u", "rm1", "nfet_03v3"):
        for par in ("W", "L"):
            assert f"tolerance('{cls}', '{par}', 0.0, 0.01)" in head
    assert "cap_mim" not in text and "diode" not in text
    assert tail == "\nresult &= x\n" and head.startswith("align\n")
    assert (src / "gf180mcu.lvs").read_text() == KL_MAIN
    dest = layoutlib.patched_klayout_lvs_deck(tmp_path / "run" / "deck")
    assert (dest / "gf180mcu.lvs").read_text().count("tolerance(") == 6


def test_klayout_deck_copy_refuses_a_deck_without_one_compare(
        tmp_path, monkeypatch):
    import layoutlib
    src = _fake_deck(tmp_path / "pdk", KL_DERIVATIONS, main="align\n")
    monkeypatch.setattr(layoutlib, "klayout_lvs_dir", lambda: src)
    with pytest.raises(layoutlib.LayoutError, match="deck changed"):
        layoutlib.patched_klayout_lvs_deck(tmp_path / "deck")


def test_klayout_deck_copy_refuses_a_deck_it_does_not_recognise(
        tmp_path, monkeypatch):
    import layoutlib
    src = _fake_deck(tmp_path / "pdk", "  via2_n_cap = via2\n")
    monkeypatch.setattr(layoutlib, "klayout_lvs_dir", lambda: src)
    with pytest.raises(layoutlib.LayoutError, match="deck changed"):
        layoutlib.patched_klayout_lvs_deck(tmp_path / "deck")


PLL_WS = REPO / "blocks" / "pll" / "analog"


@pytest.mark.slow
def test_default_pll_matches_on_both_extractors(tmp_path):
    """C11j: the PLL routes metal2/metal3 under its loop-filter MIM caps;
    the PDK deck read every via2 there as a cap via and opened the
    nets through it while netgen matched. Both extractors match the default sizing."""
    ws = tmp_path / "ws"
    shutil.copytree(PLL_WS, ws, ignore=shutil.ignore_patterns(
        "*.gds", "log", "reports", "state.json.lock"))
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert out["extractors"] == {"netgen": "match", "klayout": "match"}, \
        out.get("violations")
    assert code == 0, out


def _kl(out):
    return next(v for v in out["violations"] if v.get("source") == "klayout")


def _inside(bbox, box, slack=0.02):
    return (bbox[0] >= box[0] - slack and bbox[1] >= box[1] - slack
            and bbox[2] <= box[2] + slack and bbox[3] <= box[3] + slack)


@pytest.mark.slow
def test_clean_mirror_matches_on_both_extractors(tmp_path):
    ws = make_ws(tmp_path, "mirror")
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 0, out
    assert out["extractors"] == {"netgen": "match", "klayout": "match"}
    assert (ws / out["lvsdb"]).is_file()


@pytest.mark.slow
@pytest.mark.parametrize("plant_name", ["plant_lvs_missing_via1.py",
                                        "plant_lvs_metal2_short.py"])
def test_planted_open_and_short_fail_on_both_and_are_located(tmp_path,
                                                             plant_name):
    import importlib.util
    path = CORPUS / "mirror" / "faults" / plant_name
    spec = importlib.util.spec_from_file_location("p", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    planted = getattr(mod, "BRIDGE", None) or mod.STRAP
    ws = make_ws(tmp_path, "mirror")
    mod.plant(ws)
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 1, out
    assert out["extractors"] == {"netgen": "mismatch", "klayout": "mismatch"}
    kl = _kl(out)
    assert kl["kind"] == "lvs_mismatch"
    metal2 = [s["bbox"] for f in kl["locations"] if f["what"] == "net"
              for s in f["shapes"] if s["layer"] == "metal2"]
    assert any(_inside(b, planted) for b in metal2), (planted, metal2)
    assert str(planted[0]) in kl["msg"] or any(
        _inside(b, planted) for b in metal2)


@pytest.mark.slow
def test_device_sized_differently_is_located_by_klayout(tmp_path):
    ws = make_ws(tmp_path, "mirror")
    import_plant("mirror", "plant_lvs_sized_differently.py")(ws)
    code, out = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 1, out
    devs = [f for f in _kl(out)["locations"] if f["what"] == "device"]
    widths = {(f.get("layout_params") or {}).get("W") for f in devs} | {
        (f.get("reference_params") or {}).get("W") for f in devs}
    assert {6.0, 8.0} <= widths, devs
    assert any(f.get("position") for f in devs)


# ---- a tuned sizing reaches ade/ota's layout ---------------------------------

OTA_RESIZED = {"w_b": 5, "w_t": 10, "w_s": 100, "l_b": 1.2, "w_in": 12,
               "l_in": 0.8, "w_ld": 6, "l_ld": 1.5, "w_2": 100, "l_2": 0.8,
               "cc_w": 30, "rz_w": 3, "rz_l": 20}


def resize(ws: Path, sizes_um: dict) -> None:
    path = ws / "sizing" / "sizing.yaml"
    data = _yaml.safe_load(path.read_text(encoding="utf-8"))
    for name, um in sizes_um.items():
        data[name]["value"] = um * 1e-6
    path.write_text(_yaml.safe_dump(data), encoding="utf-8")


def load_gen_ota(ws: Path):
    return layout_gen.load_generator(ws, "ota")


@pytest.mark.parametrize("sizes, needle", [
    ({"w_t": 9}, "w_t"),                # 2.25 units of w_b
    ({"w_s": 84}, "w_s"),               # 21 units: odd
    ({"w_in": 10.123}, "w_in"),         # 5.0615um units, off the grid
    ({"l_2": 0.777}, "l_2"),
])
def test_ota_generator_refuses_a_sizing_it_cannot_draw(tmp_path, sizes, needle):
    ws = make_ws(tmp_path, "ota")
    resize(ws, sizes)
    gen = load_gen_ota(ws)
    with pytest.raises(gen.layoutlib.LayoutError, match=needle):
        gen.row_plan(gen.read_sizing())



def test_every_snapped_ota_sizing_is_one_the_generator_draws(tmp_path):
    """sizing.yaml's grid and ratio_of rules are what gen_ota can draw:
    any point in the ranges, snapped as optimise snaps a candidate, passes
    every on_grid and even_units refusal above."""
    import random
    import optimise
    ws = make_ws(tmp_path, "ota")
    path = ws / "sizing" / "sizing.yaml"
    sizing = optimise.load_sizing_yaml(path)
    gen = load_gen_ota(ws)
    rng = random.Random(1)
    for _ in range(300):
        point = {n: {**spec, "value": rng.uniform(spec["min"], spec["max"])}
                 for n, spec in sizing.items()}
        # every w_b in range leaves an even w_t and w_s in theirs
        snapped = optimise.snap(point)
        assert snapped is not None, point
        path.write_text(_yaml.safe_dump(snapped), encoding="utf-8")
        size = gen.read_sizing()
        gen.row_plan(size)
        for name in ("cc_w", "rz_w", "rz_l"):
            gen.on_grid(size, name)

def test_ota_generator_refuses_an_off_grid_passive(tmp_path):
    gen = load_gen_ota(make_ws(tmp_path, "ota"))
    with pytest.raises(gen.layoutlib.LayoutError, match="cc_w"):
        gen.on_grid({"cc_w": 27.333}, "cc_w")


def test_ota_generator_refuses_a_missing_sizing(tmp_path):
    ws = make_ws(tmp_path, "ota")
    gen = load_gen_ota(ws)
    (ws / "sizing" / "sizing.yaml").unlink()
    with pytest.raises(gen.layoutlib.LayoutError, match="no sizing file"):
        gen.read_sizing()


def test_ota_generator_plans_its_rows_from_the_sizing(tmp_path):
    ws = make_ws(tmp_path, "ota")
    resize(ws, OTA_RESIZED)
    gen = load_gen_ota(ws)
    rows = {r[0]: r[2:5] for r in gen.row_plan(gen.read_sizing())}
    assert rows == {
        "N1": (1.2, 5.0, {"xmb": 1, "xmt": 2, "xm7": 20}),
        "N2": (0.8, 6.0, {"xm1": 2, "xm2": 2}),
        "P1": (1.5, 3.0, {"xm3": 2, "xm4": 2}),
        "P2": (0.8, 10.0, {"xm6": 10}),
    }


@pytest.mark.slow
def test_changed_ota_sizing_regenerates_a_layout_passing_drc_and_lvs(tmp_path):
    """Every size changed: drc passes on the regenerated layout, and lvs,
    which compares it with the netlist at those sizes, passes too."""
    import check_analog_drc
    ws = make_ws(tmp_path, "ota")
    resize(ws, OTA_RESIZED)
    out = tmp_path / "drc.json"
    code = check_analog_drc.main(["--workspace", str(ws), "--out", str(out)])
    drc = json.loads(out.read_text(encoding="utf-8"))
    assert (code, drc["status"]) == (0, "pass"), drc
    code, lvs = run_json(["--workspace", str(ws)], tmp_path)
    assert (code, lvs["status"]) == (0, "pass"), lvs


@pytest.mark.slow
@pytest.mark.parametrize("read, drawn", [
    ('on_grid(size, "w_in", 2)', "5.0"),
    ('on_grid(size, "l_ld")', "1.0"),
])
def test_ota_layout_ignoring_a_changed_size_fails_lvs(tmp_path, read, drawn):
    """The check above can fail: a generator that keeps one old size draws
    what the sized netlist does not say."""
    ws = make_ws(tmp_path, "ota")
    resize(ws, OTA_RESIZED)
    gen = ws / "layout" / "gen_ota.py"
    source = gen.read_text(encoding="utf-8")
    assert read in source
    gen.write_text(source.replace(read, drawn), encoding="utf-8")
    code, lvs = run_json(["--workspace", str(ws)], tmp_path)
    assert code == 1 and lvs["status"] == "violations", lvs
