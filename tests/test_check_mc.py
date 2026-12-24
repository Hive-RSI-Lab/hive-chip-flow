"""engine/scripts/check_mc.py: the mc gate, run only when spec.yaml asks for
it (docs/design.md 1.5, "### M8."). Fast: fakes `eda`; a real MC run relies
on the gf180 PDK's own live agauss() mismatch and its own `.option seed=`
handling - test_real_mirror_mc_yields_a_spread (slow) proves that against
the real toolchain, since a fake eda that ignores seed/mismatch entirely
could otherwise "pass" a gate that is secretly running one sample over
and over."""
from __future__ import annotations

import fcntl
import itertools
import json
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
CORPUS_MIRROR = REPO / "corpus" / "ade" / "mirror"
CORPUS_BANDGAP = REPO / "corpus" / "ade" / "bandgap"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import pytest
import yaml  # noqa: E402

import check_mc  # noqa: E402
import sim_run  # noqa: E402

SPEC_YAML_NO_MC = """\
top: mirror
supply: {vdd: 3.3}
devices: [xmref, xmout]
measures:
  - {name: iout_ratio, bounds: {min: 1.8, max: 2.2}}
"""

BENCH_TEMPLATE = """\
.include '{{PDK}}/libs.tech/ngspice/design.spice'
.lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' {{CORNER}}
.temp {{TEMP_C}}
.include '{{NETLIST}}'
{{SIZING}}
vdd vdd 0 {{VDD}}
.control
op
print v(vdd)
.endc
.end
"""


def make_ws(tmp_path: Path, mc_yaml: str = "") -> Path:
    ws = tmp_path / "ws"
    for sub in ("spec", "netlist", "tb"):
        (ws / sub).mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(SPEC_YAML_NO_MC + mc_yaml,
                                           encoding="utf-8")
    (ws / "netlist" / "mirror.cir").write_text("* netlist\n", encoding="utf-8")
    (ws / "tb" / "mirror_tb.cir").write_text(BENCH_TEMPLATE, encoding="utf-8")
    (ws / "tb" / "mirror_tb.bounds.json").write_text(
        json.dumps([{"measure": "iout_ratio", "min": 1.8, "max": 2.2}]),
        encoding="utf-8")
    return ws


def make_fake_eda(tmp_path: Path, ratios: list[str],
                  nominal: str = "2.0", by_process: dict | None = None,
                  seed_base: int = 1, pad_drop: float = 0.0) -> Path:
    """A fake eda that reads the deck it is handed. A Monte Carlo deck
    (`sw_stat_mismatch=1`, `.option seed=N`) reports
    ratios[(N - seed_base) % len(ratios)]; a nominal deck (the gate's own
    PVT sweep) reports `nominal`. `by_process` maps a `.lib ... <process>`
    word (typical, ss, ff, sf, fs) to its own (ratios, nominal) pair, so a
    test can script a corner that misses. A deck with the ua pad model in
    it reports its value less `pad_drop`. Keyed by seed,
    never by call order: the gate runs its samples in a pool."""
    fake_root = tmp_path / "fake_toolchain"
    (fake_root / "foss" / "pdks" / "gf180mcuD").mkdir(parents=True,
                                                    exist_ok=True)
    # one table line per process word: `<proc> <nominal> <ratio>...`, `*`
    # the default. A shell + awk fake, not a Python one: the gate runs
    # ~150 decks per test and a Python start per deck was most of this
    # file's CPU (tests/check-engine.sh's budget).
    rows = [["*", nominal, *ratios]]
    for proc, (r, nom) in (by_process or {}).items():
        rows.append([proc, nom, *r])
    table = tmp_path / "fake_eda.table"
    table.write_text("".join(" ".join(map(str, r)) + "\n" for r in rows),
                     encoding="utf-8")
    script = tmp_path / "fake_eda"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = --print-toolchain-root ]; then\n'
        f"  echo '{fake_root}'; exit 0\n"
        "fi\n"
        'for deck; do :; done\n'
        f"exec awk -v base={int(seed_base)} -v padd={float(pad_drop)!r} '\n"
        "FNR == NR { t[$1] = $0; next }\n"
        "/sm141064[.]spice/ && !proc { for (i = 1; i < NF; i++)\n"
        "    if ($i ~ /sm141064[.]spice/) { proc = $(i + 1); break } }\n"
        "/sw_stat_mismatch=1/ { mm = 1 }\n"
        "/tt_ua_pad/ { pad = 1 }\n"
        "match($0, /[.]option seed=[0-9]+/) && seed == \"\" {\n"
        "    seed = substr($0, RSTART + 13, RLENGTH - 13) + 0 }\n"
        "END {\n"
        "    row = (proc in t) ? t[proc] : t[\"*\"]\n"
        "    n = split(row, f, \" \")\n"
        "    if (mm && seed != \"\") {\n"
        "        k = (seed - base) % (n - 2); if (k < 0) k += n - 2\n"
        "        v = f[3 + k] } else v = f[2]\n"
        "    if (pad) v = v - padd\n"
        "    print \"\"; print \"  Measurements for Transient Analysis\"\n"
        "    print \"iout_ratio            =  \" v\n"
        f"}}' '{table}' \"$deck\"\n",
        encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_not_applicable_when_no_mc_block(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, ["2.0"])
    monkeypatch.setattr(sim_run, "EDA_BIN", eda)
    code = check_mc.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["applicable"] is False
    assert out["violations"] == []


def test_not_applicable_when_disabled(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: false}\n")
    eda = make_fake_eda(tmp_path, ["2.0"])
    monkeypatch.setattr(sim_run, "EDA_BIN", eda)
    code = check_mc.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["applicable"] is False


def passing(n: int = 10) -> list[str]:
    """n distinct ratios, all inside the 1.8..2.2 bound."""
    return [f"{2.0 + 0.001 * i:.3f}" for i in range(n)]


def run_mc(ws, capsys):
    code = check_mc.main(["--workspace", str(ws)])
    return code, json.loads(capsys.readouterr().out)


def kinds_of(out) -> set:
    return {v["kind"] for v in out["violations"]}


def test_yield_proven_passes_and_reports_stats(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 0, out
    assert out["applicable"] is True
    assert out["runs"] == 60 and out["confidence"] == 0.95
    tt = next(g for g in out["groups"] if g["role"] == "tt")
    st = tt["stats"]["iout_ratio"]
    assert st["n"] == 60
    assert st["mean"] == pytest.approx(2.0045, abs=1e-6)
    assert st["sigma"] > 0 and st["cpk"] > 1
    assert out["yields"]["tt"]["yield_lower"] >= 0.9
    assert "normal" in out["assumptions"].lower()


def make_slow_eda(tmp_path: Path, ratios: list[str], slow: dict) -> Path:
    """make_fake_eda, behind a wrapper that logs the seed of each Monte Carlo
    deck and makes seed N stall `slow[N]` seconds before it answers."""
    fake = make_fake_eda(tmp_path, ratios)
    (tmp_path / "slow").mkdir(exist_ok=True)
    for old in (tmp_path / "slow").iterdir():
        old.unlink()
    for seed, secs in slow.items():
        (tmp_path / "slow" / str(seed)).write_text(str(secs), encoding="utf-8")
    script = tmp_path / "slow_eda"
    script.write_text(
        "#!/bin/sh\n"
        "for deck; do :; done\n"
        "seed=$(sed -n 's/^[.]option seed=//p' \"$deck\" 2>/dev/null)\n"
        f"[ -n \"$seed\" ] && echo \"$seed\" >> '{tmp_path}/ran'\n"
        f"[ -n \"$seed\" ] && [ -f '{tmp_path}/slow/'\"$seed\" ] && "
        f"sleep \"$(cat '{tmp_path}/slow/'\"$seed\")\"\n"
        f"exec '{fake}' \"$@\"\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def seeds_ran(tmp_path: Path) -> list[int]:
    """The seeds make_slow_eda simulated since the last call."""
    log = tmp_path / "ran"
    seeds = sorted(map(int, log.read_text().split())) if log.exists() else []
    log.unlink(missing_ok=True)
    return seeds


def judged(out: dict) -> dict:
    """The parts of a report the verdict rests on."""
    return {k: out[k] for k in ("violations", "hits", "yields", "groups",
                                "results")}


def test_finished_samples_are_kept_and_read_back(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 12, yield_min: 0.1}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(9) + ["9.0"], {}))    # a real miss is kept too
    _, first = run_mc(ws, capsys)
    assert first["reused_samples"] == 0
    ran = len(seeds_ran(tmp_path))
    assert ran == first["samples"]
    _, second = run_mc(ws, capsys)
    assert second["reused_samples"] == second["samples"] == ran
    assert seeds_ran(tmp_path) == []
    assert judged(second) == judged(first)
    # more runs simulate only the new seeds; --fresh simulates every one
    spec = ws / "spec" / "spec.yaml"
    spec.write_text(spec.read_text().replace("runs: 12", "runs: 14"))
    _, more = run_mc(ws, capsys)
    assert set(seeds_ran(tmp_path)) == {13, 14}
    assert more["reused_samples"] == ran
    check_mc.main(["--workspace", str(ws), "--fresh"])
    assert json.loads(capsys.readouterr().out)["reused_samples"] == 0
    assert len(seeds_ran(tmp_path)) == more["samples"]


def test_a_copy_of_the_block_reads_the_samples_of_a_shared_file(
        tmp_path, monkeypatch, capsys):
    # check-all runs the gate in a scratch copy it then deletes, another
    # folder each time: nothing a sample is kept under may name the folder.
    shared = tmp_path / "cache" / "mc.samples.jsonl"
    monkeypatch.setenv(check_mc.SAMPLES_ENV, str(shared))
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 12, yield_min: 0.1}\n")
    net = sim_run.find_netlist(ws)
    (net.parent / "part.inc").write_text("* a part\n")
    (ws / "models.inc").write_text("* a model from outside netlist/\n")
    net.write_text(".include part.inc\n.include ../models.inc\n"
                   + net.read_text())
    copies = [Path(shutil.copytree(ws, tmp_path / n / "ws"))
              for n in ("one", "two", "three")]
    _, first = run_mc(copies[0], capsys)
    assert first["reused_samples"] == 0 and first["reused_cpu_s"] == 0
    assert not (copies[0] / check_mc.SAMPLES_REL).exists()
    lines = shared.read_text().splitlines()
    assert len(lines) == first["samples"]
    # a run killed after four samples, one of them half written
    shared.write_text("\n".join(lines[:4])[:-9])
    shutil.rmtree(copies[0])
    seeds_ran(tmp_path)
    _, second = run_mc(copies[1], capsys)
    assert second["reused_samples"] == 3
    assert len(seeds_ran(tmp_path)) == first["samples"] - 3
    assert judged(second) == judged(first)
    assert second["reused_cpu_s"] == pytest.approx(
        sum(json.loads(x)["cpu_s"] for x in lines[:3]), abs=0.06)
    # while another run has the file, this one keeps its own
    before = shared.read_text()
    with shared.with_name(shared.name + ".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _, third = run_mc(copies[2], capsys)
    assert third["reused_samples"] == 0 and shared.read_text() == before
    assert (copies[2] / check_mc.SAMPLES_REL).is_file()


CHANGES = {
    "netlist": lambda f: f["net"].write_text(
        "* another netlist\n" + f["net"].read_text()),
    "bench": lambda f: f["bench"].write_text(f["bench"].read_text().replace(
        ".end", "* another bench\n.end", 1)),
    "bounds": lambda f: f["bounds"].write_text(
        f["bounds"].read_text().replace("1.8", "1.81")),
    # the two values the check fills into the deck from the workspace
    "supply": lambda f: f["spec"].write_text(
        f["spec"].read_text().replace("vdd: 3.3", "vdd: 3.0")),
    "sizing": lambda f: f["sizing"].write_text("w_ref: {value: 2.0}\n"),
    "netlist_dir": lambda f: (f["net"].parent / "part.inc").write_text(
        "* two\n.include ../../a.inc\n"),
    # two includes away from the netlist
    "outside": lambda f: (f["top"] / "b.inc").write_text("* two\n"),
    # one of two files that are both written `common.inc`
    "same_name": lambda f: (f["top"] / "x" / "common.inc").write_text(
        "* two\n"),
    "spaced_path": lambda f: (f["top"] / "my models" / "a.inc").write_text(
        "* two\n"),
    # a file in tb/ and a file beside the netlist that no include names
    "tb": lambda f: (f["bench"].parent / "wave.txt").write_text("0 1\n"),
    "netlist_data": lambda f: (f["net"].parent / "table.txt").write_text(
        "0 1\n"),
    "pdk_version": lambda f: (f["pdk"] / "SOURCES").write_text("two\n"),
    # the ways ngspice lets an include be written
    **{name: lambda f, name=name: (f["top"] / name).write_text("* two\n")
       for name in ("semi.inc", "it's.inc", "word.lib", "home.inc")},
    # one corner's file: the path has the corner's name in it
    "corner_include": lambda f: [
        p.write_text("* two\n") for p in f["top"].glob("at_*.inc")],
    "bench_include": lambda f: (f["top"] / "bench.inc").write_text(
        "* two\n" + (f["top"] / "bench.inc").read_text()),
    # an include ngspice finds in the folder it runs in, not beside its file
    "run_dir_include": lambda f: (f["top"] / "deep.inc").write_text(
        "* two\n"),
    "pdk_cells": lambda f: (f["pdk"] / "libs.ref" / "cells.spice").write_text(
        "* two\n"),
    "models": lambda f: (f["pdk"] / "libs.tech" / "ngspice"
                         / "design.ngspice").write_text("* another model\n"),
    "ngspice": lambda f: (f["ngspice"] / "ngspice").write_text(
        "another version\n"),
    "scoring_code": lambda f: (f["engine"] / "simlib.py").write_text(
        (f["engine"] / "simlib.py").read_text() + "\n# another parser\n"),
}


def test_a_changed_input_reads_no_kept_sample_back(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 6, yield_min: 0.1}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    toolchain = tmp_path / "fake_toolchain" / "foss"
    bench, bounds = sim_run.find_benches(ws)[0]
    f = {"net": sim_run.find_netlist(ws), "bench": bench, "bounds": bounds,
         "top": ws.parent, "pdk": toolchain / "pdks" / "gf180mcuD",
         "ngspice": toolchain / "tools" / "ngspice" / "bin",
         "engine": tmp_path / "engine", "spec": ws / "spec" / "spec.yaml",
         "sizing": ws / "sizing" / "sizing.yaml"}
    f["sizing"].parent.mkdir()
    f["sizing"].write_text("w_ref: {value: 1.0}\n")
    for folder in (f["top"] / "x", f["top"] / "y", f["top"] / "my models",
                   f["ngspice"], f["engine"], f["pdk"] / "libs.ref",
                   f["pdk"] / "libs.tech" / "ngspice"):
        folder.mkdir(parents=True, exist_ok=True)
    for engine_dir in check_mc.ENGINE_DIRS:
        for src in engine_dir.glob("*.py"):
            shutil.copy(src, f["engine"])
    monkeypatch.setattr(check_mc, "ENGINE_DIRS", (f["engine"],))
    for name, text in {
            "a.inc": ".include b.inc\n.include x/m.inc\n.include y/m.inc\n"
                     ".include 'my models/a.inc'\n",
            "b.inc": "* one\n", "x/m.inc": ".include common.inc\n",
            "y/m.inc": ".include common.inc\n", "x/common.inc": "* one\n",
            "y/common.inc": "* other\n", "my models/a.inc": "* one\n",
            "bench.inc": ".inc ../../../deep.inc\n",
            "deep.inc": "* one\n"}.items():
        (f["top"] / name).write_text(text)
    (f["pdk"] / "libs.ref" / "cells.spice").write_text("* one\n")
    (f["net"].parent / "part.inc").write_text(".include ../../a.inc\n")
    f["net"].write_text(".include part.inc\n" + f["net"].read_text())
    (f["pdk"] / "SOURCES").write_text("one\n")
    for name in ("semi.inc", "it's.inc", "home.inc"):
        (f["top"] / name).write_text("* one\n")
    (f["top"] / "word.lib").write_text(".lib sec\n* one\n.endl\n")
    monkeypatch.setenv("HOME", str(f["top"]))
    for process in ("typical", "ff", "ss", "sf", "fs"):
        (f["top"] / f"at_{process}.inc").write_text("* one\n")
    # the decks run in <ws>/log/mc
    bench.write_text(bench.read_text().replace(
        ".end", ".include '../../../bench.inc'\n"
        ".include ../../../semi.inc; note\n.include ../../../it's.inc\n"
        ".library ../../../word.lib sec\n.include ~/home.inc\n"
        ".include '../../../at_{{CORNER}}.inc'\n"
        ".include '{{PDK}}/libs.ref/cells.spice'\n.end", 1))
    run_mc(ws, capsys)
    _, out = run_mc(ws, capsys)
    assert out["reused_samples"] == out["samples"]
    def texts():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    # one after another: each run keeps its samples under the changed input
    reused = {}
    for change, make in CHANGES.items():
        before = texts()
        make(f)
        assert texts() != before, change
        _, out = run_mc(ws, capsys)
        reused[change] = out["reused_samples"]
    monkeypatch.setattr(check_mc, "SAMPLE_RULES", check_mc.SAMPLE_RULES + 1)
    _, out = run_mc(ws, capsys)
    reused["rules"] = out["reused_samples"]
    assert reused == dict.fromkeys([*CHANGES, "rules"], 0)
    _, out = run_mc(ws, capsys)
    assert out["reused_samples"] == out["samples"]


def test_the_scoring_code_is_every_module_a_run_goes_through():
    assert {"sim_run", "simlib", "padlib", "convlib", "corners", "checklib",
            "speclib"} <= set(check_mc.scoring_code())


@pytest.mark.parametrize("line", [
    b"\xff\xfe not text", b"[1, 2]",
    b'{"key": "k", "measures": null, "violations": [], "cpu_s": 1}',
    b'{"key": "k", "measures": {}, "violations": ["x"], "cpu_s": 1}',
    b'{"key": "k", "measures": {}, "violations": [], "cpu_s": NaN}',
    b'{"key": "k", "measures": {}, "violations": [], "cpu_s": 1'
    + b"0" * 400 + b"}", b"[" * 100000,
    b'{"key": ["k"], "measures": {}, "violations": [], "cpu_s": 1}'])
def test_a_line_that_is_no_sample_is_dropped(tmp_path, line):
    path = tmp_path / "mc.samples.jsonl"
    good = (b'{"key": "good", "measures": {"a": 1.0}, "violations": [], '
            b'"cpu_s": 0.5}\n')
    path.write_bytes(line + b"\n" + good)
    assert list(check_mc.KeptSamples(path).kept) == ["good"]
    assert len(path.read_text().splitlines()) == 1


def test_a_shared_file_that_cannot_be_written_is_not_used(
        tmp_path, monkeypatch, capsys):
    (tmp_path / "file").write_text("not a folder\n")
    monkeypatch.setenv(check_mc.SAMPLES_ENV,
                       str(tmp_path / "file" / "mc.samples.jsonl"))
    assert check_mc.samples_file(tmp_path) == (
        tmp_path / check_mc.SAMPLES_REL, None)
    assert "can't write" in capsys.readouterr().err


def test_a_shared_file_that_turns_unwritable_later_is_not_used(
        tmp_path, monkeypatch, capsys):
    # its lock can be taken, but the file itself is a folder
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 6, yield_min: 0.1}\n")
    shared = tmp_path / "shared" / "mc.samples.jsonl"
    shared.mkdir(parents=True)
    monkeypatch.setenv(check_mc.SAMPLES_ENV, str(shared))
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    code, _ = run_mc(ws, capsys)
    assert code == 0 and (ws / check_mc.SAMPLES_REL).is_file()
    # the workspace's file is read back, and --fresh drops that one too
    _, out = run_mc(ws, capsys)
    assert out["reused_samples"] > 0
    check_mc.main(["--workspace", str(ws), "--fresh"])
    assert json.loads(capsys.readouterr().out)["reused_samples"] == 0


def test_a_deck_whose_include_is_not_found_keeps_no_sample(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 6, yield_min: 0.1}\n")
    bench = sim_run.find_benches(ws)[0][0]
    bench.write_text(bench.read_text().replace(
        ".end", ".include '../../../gone.inc'\n.end", 1))
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    for _ in range(2):
        code, out = run_mc(ws, capsys)
        assert code == 0 and out["reused_samples"] == 0


def test_a_measure_made_nominal_only_reads_no_kept_sample_back(
        tmp_path, monkeypatch, capsys):
    # Only spec.yaml changes: no file the samples read does, but the bounds
    # they are scored on do, so a kept verdict would still count the old miss.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 6, yield_min: 0.1}\n")
    (ws / "tb" / "mirror_tb.bounds.json").write_text(json.dumps(
        [{"measure": "iout_ratio", "min": 1.8, "max": 2.2},
         {"measure": "decision", "min": 2.5}]), encoding="utf-8")
    spec_with(ws, "", "  - name: decision\n    bounds: {min: 2.5}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    run_mc(ws, capsys)
    _, again = run_mc(ws, capsys)
    assert again["reused_samples"] == again["samples"] and again["hits"] == 0
    spec = ws / "spec" / "spec.yaml"
    text = spec.read_text()
    spec.write_text(text.replace(
        "    bounds: {min: 2.5}\n", "    bounds: {min: 2.5}\n"
        "    statistical: none\n    mc_waiver: a nominal 1 mV decision\n"))
    assert spec.read_text() != text
    _, out = run_mc(ws, capsys)
    assert out["nominal_only"] == ["decision"], out
    assert out["reused_samples"] == 0 and out["hits"] == out["samples"]


def test_a_cut_off_line_and_a_failed_run_are_not_read_back(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 12, yield_min: 0.1}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    run_mc(ws, capsys)
    path = ws / check_mc.SAMPLES_REL
    path.write_text(path.read_text()[:-20])     # a kill mid-line
    seeds_ran(tmp_path)
    _, out = run_mc(ws, capsys)
    assert out["reused_samples"] == out["samples"] - 1
    assert len(seeds_ran(tmp_path)) == 1
    # a run ngspice did not end itself (killed: rc != 0) is never kept
    path.unlink()
    real = sim_run.run_bench_at_corner
    monkeypatch.setattr(sim_run, "run_bench_at_corner", lambda *a, **k: dict(
        real(*a, **k), returncode=-9))
    run_mc(ws, capsys)
    assert path.read_text() == ""


def test_a_timed_out_sample_runs_once_more_with_a_longer_limit(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 12, yield_min: 0.1}\n")
    eda = make_slow_eda(tmp_path, passing(), {3: 4})
    monkeypatch.setattr(sim_run, "EDA_BIN", eda)
    check_mc.main(["--workspace", str(ws), "--timeout", "2"])
    out = json.loads(capsys.readouterr().out)
    assert {r["seed"] for r in out["retried_samples"]} == {3}
    assert not any(r["timed_out"] for r in out["retried_samples"])
    assert out["timed_out"] == 0 and out["hits"] == out["samples"]


def test_yield_held_down_by_timeouts_alone_is_unscored_not_a_design_miss(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 20, yield_min: 0.8}\n")
    slow = dict.fromkeys(range(1, 5), 30)
    monkeypatch.setattr(check_mc, "RETRY_TIMES", 1.5)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), slow))
    argv = ["--workspace", str(ws), "--timeout", "2", "--jobs", "8"]
    assert check_mc.main(argv) == 1
    out = json.loads(capsys.readouterr().out)
    assert kinds_of(out) == {"yield_unscored"}
    v = next(v for v in out["violations"] if v["kind"] == "yield_unscored")
    assert v["timed_out"] == 4 and "nothing about the design" in v["msg"]
    assert v["severity"] == "error"     # a warning would let the gate pass
    assert all(g["timed_out"] == 4 and g["hits"] == 16 for g in out["groups"])
    # the next run simulates only those, and passes once they finish
    seeds_ran(tmp_path)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), {}))
    code, again = run_mc(ws, capsys)
    assert code == 0, again
    assert set(seeds_ran(tmp_path)) == set(slow)


def test_real_misses_stay_a_design_miss_beside_a_timeout(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 20, yield_min: 0.9}\n")
    monkeypatch.setattr(check_mc, "RETRY_TIMES", 1.5)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, ["2.0", "2.01", "2.02", "9.0"], {1: 30}))
    check_mc.main(["--workspace", str(ws), "--timeout", "2", "--jobs", "4"])
    out = json.loads(capsys.readouterr().out)
    assert out["timed_out"] > 0
    assert "yield_below_spec" in kinds_of(out)
    assert "yield_unscored" not in kinds_of(out)


def test_a_group_that_mostly_times_out_is_not_run_again(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 6, yield_min: 0.1}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_slow_eda(
        tmp_path, passing(), dict.fromkeys(range(1, 5), 30)))
    check_mc.main(["--workspace", str(ws), "--timeout", "2", "--jobs", "6"])
    out = json.loads(capsys.readouterr().out)
    assert out["retried_samples"] == [] and out["timed_out"] > 0


def test_yield_below_spec_fails(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 20, yield_min: 0.9}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(
        tmp_path, ["2.0", "2.01", "2.02", "9.0"]))  # 75% < 90%
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert "yield_below_spec" in kinds_of(out)


def test_all_passing_but_too_few_runs_is_unproven(tmp_path, monkeypatch, capsys):
    # 20 of 20 is no proof of 99%: the Clopper-Pearson lower bound at 20/20
    # is 0.05**(1/20) = 86% before Bonferroni. The gate names the run count.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 20, yield_min: 0.99}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    v = next(v for v in out["violations"] if v["kind"] == "yield_unproven")
    assert v["runs_needed"] > 20
    assert out["hits"] == out["samples"]


def test_default_runs_are_sized_from_yield_min(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, yield_min: 0.95}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 0, out
    assert out["runs"] == check_mc.default_runs(0.95, 0.95, 2, 1)
    assert out["yields"]["tt"]["yield_lower"] >= 0.95
    assert out["yields"]["worst"]["yield_lower"] >= 0.95


def test_worst_corner_miss_is_caught_when_typical_passes(
        tmp_path, monkeypatch, capsys):
    # tt is clean; ff sits near the max nominally (2.15) and a third of its
    # mismatch samples go over. Every nominal corner passes, so sim_pvt
    # would pass it, and a gate that ran MC at tt only would too.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 90, yield_min: 0.9}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(
        tmp_path, passing(), by_process={
            "ff": (["2.14", "2.16", "2.25"], "2.15")}))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert out["sweep_violations"] == 0
    assert out["worst_corners"]["mirror_tb.cir"]["corner"].startswith("ff")
    assert out["yields"]["tt"]["yield_lower"] >= 0.9
    v = next(v for v in out["violations"] if v["kind"] == "yield_below_spec")
    assert "worst" in v["msg"]


def test_clopper_pearson_known_answers():
    # one-sided lower bounds, checked against the beta quantile
    assert check_mc.cp_lower(20, 20, 0.95) == pytest.approx(0.05 ** (1 / 20),
                                                             abs=1e-9)
    assert check_mc.cp_lower(19, 20, 0.95) == pytest.approx(0.7839, abs=1e-4)
    assert check_mc.cp_lower(45, 50, 0.95) == pytest.approx(0.8012, abs=1e-4)
    assert check_mc.cp_lower(0, 20, 0.95) == 0.0
    # zero failures: the classic "rule of three" run count for 95%/95%
    assert check_mc.runs_for(0.95, 0.95, 0.0) == 59
    assert check_mc.runs_needed(0.95, 0.95, [0.10]) is None


def write_ruling(ws: Path, sigma: float) -> None:
    (ws / "spec" / "mutant_rulings.yaml").write_text(
        "below_spread:\n"
        "  - id: xmout_size_doubled_w\n"
        "    netlist_line: \"xmout out iref vss vss nfet_03v3 w=2u l=1u\"\n"
        "    measure: iout_ratio\n"
        "    delta: 0.001\n"
        f"    sigma: {sigma}\n"
        "    ruling: \"test, 2026-11-07\"\n", encoding="utf-8")


def test_ruling_sigma_above_measured_is_unmet(tmp_path, monkeypatch, capsys):
    # the samples' relative sigma is about 0.15%; a ruling claiming 5%
    # would let bench_strength excuse a mutant on a spread that is not there
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    write_ruling(ws, 0.05)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert kinds_of(out) == {"ruling_sigma_unmet"}
    assert out["ruling_sigmas"][0]["verdict"] == "unmet"


def test_ruling_sigma_within_measured_is_met(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    write_ruling(ws, 0.001)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 0, out
    assert out["ruling_sigmas"][0]["verdict"] == "met"


def test_ruling_sigma_with_mc_off_is_refused(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    write_ruling(ws, 0.05)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 2, out
    assert "mutant_rulings" in out["error"]


@pytest.mark.parametrize("cfg", ["yield_min: 0.0", "yield_min: 1.0", "",
                                 "yield_min: 0.9, confidence: 1.0"])
def test_unprovable_config_is_refused(tmp_path, monkeypatch, capsys, cfg):
    ws = make_ws(tmp_path, "mc: {enabled: true" + (", " + cfg if cfg else "")
                 + "}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 2, out


def test_runs_zero_is_refused_not_defaulted(tmp_path, monkeypatch, capsys):
    # `0 or DEFAULT_RUNS` used to silently widen an explicit "run zero
    # samples" back up to the default - Python's `or` treats 0 as falsy.
    # This must refuse outright instead.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 0, yield_min: 0.5}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 2, out
    assert "runs" in out.get("error", "")


def test_seeds_are_injected_recorded_and_vary_the_result(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 5, yield_min: 0.3, "
                          "seed: 100}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN",
                        make_fake_eda(tmp_path, passing(5), seed_base=100))
    code, out = run_mc(ws, capsys)
    assert code == 0, out
    assert out["seeds"] == [100, 101, 102, 103, 104]
    tt = [r for r in out["results"] if r["corner"] == "tt"]
    assert {r["seed"] for r in tt} == set(out["seeds"])
    assert len({r["measures"]["iout_ratio"] for r in tt}) == 5, out


def test_bit_identical_samples_across_runs_is_refused(tmp_path, monkeypatch, capsys):
    # A fake eda that ignores seed entirely (the bug this whole gate exists
    # to catch: sw_stat_mismatch/seed injection silently doing nothing, so
    # the "runs" are one sample wearing a yield percentage) must be refused,
    # never reported as a clean 100% yield.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 5, yield_min: 0.5}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, ["2.0"]))
    code, out = run_mc(ws, capsys)
    assert code == 2, out
    assert "identical" in out.get("error", "").lower()


def test_bench_with_no_bound_at_tt_is_skipped_and_named(tmp_path, monkeypatch, capsys):
    # A bench scoped to another corner prints no measure at tt. It has nothing
    # for MC at tt to judge, and must not read as one sample repeated.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 3, yield_min: 0.1}\n")
    src = next((ws / "tb").glob("*.cir"))
    shutil.copy(src, ws / "tb" / "other_tb.cir")
    (ws / "tb" / "other_tb.bounds.json").write_text(json.dumps([
        {"measure": "iout_ratio", "min": 0, "max": 9, "corners": ["ff_m40c_vp10"]}]))
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert out["not_scored"] == ["other_tb.cir"], out
    assert out["runs"] == 3
    assert {r["bench"] for r in out["results"] if r["corner"] == "tt"} \
        == {src.name}


def test_bench_scored_only_off_tt_is_judged_at_its_worst_corner(
        tmp_path, monkeypatch, capsys):
    # nothing to judge at tt, but the sweep scores it at ff: MC runs there
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    for f in (ws / "tb").glob("*.bounds.json"):
        f.write_text(json.dumps([
            {"measure": "iout_ratio", "min": 0, "max": 9, "corners": ["ff_m40c_vp10"]}]))
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 0, out
    assert "tt" not in out["yields"]
    assert [g["role"] for g in out["groups"]] == ["worst"]
    assert out["groups"][0]["corner"].startswith("ff")


def test_no_bench_scored_anywhere_is_not_a_pass(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 3, yield_min: 0.1}\n")
    for f in (ws / "tb").glob("*.bounds.json"):
        f.write_text(json.dumps([
            {"measure": "iout_ratio", "min": 0, "max": 9, "corners": ["nosuch"]}]))
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 2, out


def test_every_sample_failed_is_always_a_violation(tmp_path, monkeypatch, capsys):
    # yield_min set low enough that a `yield_frac < yield_min` check alone
    # would nearly pass a run where EVERY sample failed - that must still be
    # refused. Ratios vary per run so this is not also caught by the
    # bit-identical check above.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 4, yield_min: 0.01}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(
        tmp_path, ["9.00", "9.01", "9.02", "9.03"]))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert out["hits"] == 0
    assert "yield_all_failed" in kinds_of(out)


PAD_SPEC = """\
top: mirror
supply: {vdd: 3.3}
devices: [xmref, xmout]
ua_pins: [out]
measures:
  - {name: iout_ratio, bounds: {min: 1.8, max: 2.2}, pad: pad}
mc: {enabled: true, runs: 40, yield_min: 0.5}
"""


def test_pad_only_bound_is_sampled_through_the_pad_never_bare(
        tmp_path, monkeypatch, capsys):
    # sim_pvt scores a `pad: pad` bound only in the run through the ua pad
    # model. The mc gate once sampled the bare deck alone and scored every
    # bound there, so a design whose bare pin reads far off (a glitch the
    # pad's R/C then filters) failed every sample of a design sim_pvt
    # passes. Here the bare deck reads 9 and the padded one 7 less.
    ws = make_ws(tmp_path)
    (ws / "spec" / "spec.yaml").write_text(PAD_SPEC, encoding="utf-8")
    (ws / "netlist" / "mirror.cir").write_text(
        ".subckt mirror out vss\nr1 out vss 1k\n.ends mirror\n",
        encoding="utf-8")
    (ws / "tb" / "mirror_tb.cir").write_text(BENCH_TEMPLATE.replace(
        "vdd vdd 0 {{VDD}}\n", "vdd vdd 0 {{VDD}}\nxdut out 0 mirror\n"),
        encoding="utf-8")
    (ws / "tb" / "mirror_tb.bounds.json").write_text(json.dumps(
        [{"measure": "iout_ratio", "min": 1.8, "max": 2.2, "pad": "pad"}]),
        encoding="utf-8")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(
        tmp_path, ["9.0", "9.05", "9.1", "9.15"], nominal="9.0",
        pad_drop=7.0))
    code, out = run_mc(ws, capsys)
    assert "yield_all_failed" not in kinds_of(out), out
    benches = {g["bench"] for g in out["groups"]}
    assert benches == {"mirror_tb.cir[pad]"}, out["groups"]
    assert out["hits"] == out["samples"] > 0


@pytest.mark.slow
def test_real_mirror_mc_yields_a_spread(tmp_path):
    # The real fault this test guards: a fake ngspice can be made to return
    # whatever a test script wants, so only a REAL run against the PDK's
    # own agauss()-driven mismatch proves the injected sw_stat_mismatch=1 +
    # per-run seed actually varies iout_raw from run to run.
    ws = tmp_path / "ws"
    for sub in ("spec", "netlist", "tb"):
        (ws / sub).mkdir(parents=True)
    # the rung's own spec.yaml asks for Monte Carlo (runs sized from
    # its yield_min)
    shutil.copy2(CORPUS_MIRROR / "spec.yaml", ws / "spec" / "spec.yaml")
    shutil.copy2(CORPUS_MIRROR / "netlist" / "mirror.cir",
                ws / "netlist" / "mirror.cir")
    for f in (CORPUS_MIRROR / "tb").iterdir():
        shutil.copy2(f, ws / "tb" / f.name)

    payload, _ = check_mc.run(["--workspace", str(ws)])
    assert payload["applicable"] is True
    assert payload["runs"] >= 59
    values = [r["measures"]["iout_raw"] for r in payload["results"]]
    assert len(set(values)) > 1, values  # never one sample repeated
    mean = sum(values) / len(values)
    stddev = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5
    assert stddev > 0, values


@pytest.mark.slow
def test_real_mirror_rung_passes_mc_and_its_planted_fault_fails_it(tmp_path):
    # The corpus rung's own mc fault, run the way faults.py runs it: the
    # untouched mirror yields 20/20, and the planted window that typical
    # still meets (sim_tt passes) drops yield below the spec's 95%.
    import faults
    import gate as gate_mod

    gates = gate_mod.load_gates(gate_mod.DEFAULT_GATES)
    clean = faults.make_scratch_workspace(tmp_path / "clean", CORPUS_MIRROR,
                                          "ade", "mirror")
    report, result = faults.run_gate(clean, "mc", gates, "ade")
    assert result["status"] == "pass", report
    assert report["hits"] == report["samples"], report

    entry = next(f for f in faults.load_manifest(CORPUS_MIRROR)["faults"]
                 if f["gate"] == "mc")
    ws = faults.make_scratch_workspace(tmp_path / "planted", CORPUS_MIRROR,
                                       "ade", "mirror")
    faults.import_plant(CORPUS_MIRROR, entry["plant"])(ws)
    report, result = faults.run_gate(ws, "mc", gates, "ade")
    assert not faults.check_expect(entry["name"], result, entry["expect"]), \
        report
    assert 0 < report["hits"] < report["samples"], report
    _, tt = faults.run_gate(ws, "sim_tt", gates, "ade")
    assert tt["status"] == "pass", tt


def test_not_applicable_answer_cannot_be_recorded_as_a_pass(
        tmp_path, monkeypatch):
    # check_mc's not-applicable report is stamped with spec.yaml, while
    # invalidation.yaml keys mc on the netlist: state.json refuses to
    # record it. Release reads the current spec instead (attest.
    # _mc_not_applicable), so a stale "not applicable" pass can never
    # outlive a spec that later turns MC on.
    import gate as gate_mod
    import state as state_mod
    from checklib import CheckError

    ws = make_ws(tmp_path)
    state_mod.State.init(ws, "ade", "mirror")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, ["2.0"]))
    payload, _ = check_mc.run(["--workspace", str(ws)])
    assert payload["applicable"] is False
    row = gate_mod.load_gates(gate_mod.DEFAULT_GATES)["ade"]["mc"]
    result = gate_mod.evaluate("mc", row, payload)
    assert result["status"] == "not_applicable"
    st = state_mod.State.load(ws / "state.json")
    with pytest.raises(CheckError, match="pass\\|fail"):
        st.record_gate("mc", result, row["phase"])
    # even retitled as a pass, the spec-stamped digest is still refused
    with pytest.raises(CheckError, match="input_digest"):
        st.record_gate("mc", {**result, "status": "pass"}, row["phase"])


def test_non_mapping_mc_block_is_an_error(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: true\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, ["2.0"]))
    code = check_mc.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "mapping" in out.get("remediation", "") + out.get("error", "")


def test_design_ngspice_include_is_injected_too():
    from checklib import CheckError
    # The PDK's design.ngspice is the same file as design.spice; a bench
    # that includes it must get the mismatch switch and seed, not a refusal.
    bench = (".include '{{PDK}}/libs.tech/ngspice/design.ngspice'\n"
             ".lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' {{CORNER}}\n")
    out = check_mc.inject_mc_params(bench, 7, False)
    assert out.splitlines()[1:3] == [".param sw_stat_mismatch=1",
                                     ".option seed=7"]
    with pytest.raises(CheckError, match="design.ngspice"):
        check_mc.inject_mc_params(".lib 'x/sm141064.spice' typical\n", 7, False)


@pytest.mark.parametrize("spec_add, flag, want", [
    ("", [], 60.0),
    ("sim_timeout_s: {mc: 400}\n", [], 400.0),
    ("sim_timeout_s: {mc: 400}\n", ["--timeout", "90"], 90.0),
])
def test_mc_timeout_comes_from_spec_then_flag(
        tmp_path, monkeypatch, capsys, ngspice_timeouts, spec_add, flag, want):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 4, yield_min: 0.75}\n"
                 + spec_add)
    monkeypatch.setattr(sim_run, "EDA_BIN",
                        make_fake_eda(tmp_path, ["2.0", "2.0", "2.0", "9.0"]))
    code = check_mc.main(["--workspace", str(ws), *flag])
    out = json.loads(capsys.readouterr().out)
    assert code in (0, 1) and out["applicable"], out
    assert ngspice_timeouts and set(ngspice_timeouts) == {want}


# --- m=N devices: the PDK's mismatch term reads par, not m (issue #98) ---

MULT_NETLIST = """\
* multiplied units
.subckt mirror vdd iref iout vss
XMREF iref iref vss vss nfet_03v3 w=2u l=1u m=4
XMOUT iout iref vss vss nfet_03v3 w=2u l=1u
+ m={m_out} ; m=9 in a comment is not a parameter
XMP1 a b vdd vdd pfet_03v3 w=1u l=1u m=1
XMP2 a b vdd vdd pfet_03v3 w=1u l=1u m=2 par=2
XSUB a b mysub m=3
R1 a b 1k m=2
.include 'models/extra.inc'
.ends
"""


def test_add_par_for_multiplier_rewrites_multiplied_mos_only():
    new, done = check_mc.add_par_for_multiplier(MULT_NETLIST)
    assert [d["instance"] for d in done if "unhandled" not in d] \
        == ["XMREF", "XMOUT"]
    assert [d["instance"] for d in done if "unhandled" in d] == ["XSUB"]
    assert "XMREF iref iref vss vss nfet_03v3 w=2u l=1u m=4 par=4\n" in new
    assert "+ m={m_out} par={m_out} ; m=9" in new
    # m=1, an existing par, a user subckt, a resistor: untouched
    for keep in ("pfet_03v3 w=1u l=1u m=1\n", "m=2 par=2\n",
                 "XSUB a b mysub m=3\n", "R1 a b 1k m=2\n"):
        assert keep in new
    # idempotent on what it rewrote
    assert [d["instance"] for d in check_mc.add_par_for_multiplier(new)[1]] \
        == ["XSUB"]


def test_mc_decks_include_the_par_copy_never_the_block_netlist(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 2, yield_min: 0.5}\n")
    (ws / "netlist" / "mirror.cir").write_text(MULT_NETLIST, encoding="utf-8")
    eda = make_fake_eda(tmp_path, ["2.0", "2.1"])
    monkeypatch.setattr(sim_run, "EDA_BIN", eda)
    code = check_mc.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code in (0, 1) and out["applicable"], out
    assert [d["instance"] for d in out["par_added"]] \
        == ["XMREF", "XMOUT", "XSUB"]
    assert "unhandled" in out["par_added"][2]
    assert (ws / "netlist" / "mirror.cir").read_text() == MULT_NETLIST
    copy = ws / "log" / "mc" / "mirror__mc_par.cir"
    text = copy.read_text()
    assert "m=4 par=4" in text
    # the relative include now resolves from the copy's directory
    assert f"'{(ws / 'netlist').resolve()}/models/extra.inc'" in text
    decks = sorted((ws / "log" / "mc").glob("mirror_tb__mc*__*.cir"))
    assert len(decks) == 2 * len(out["groups"]) >= 2
    for deck in decks:
        assert str(copy.resolve()) in deck.read_text()


def test_netlist_without_multiplied_mos_is_included_as_is(tmp_path):
    net = tmp_path / "n.cir"
    net.write_text("XM1 d g s b nfet_03v3 w=1u l=1u\n", encoding="utf-8")
    path, done, res = check_mc.mc_netlist(net, tmp_path / "out")
    assert path == net and done == [] and res == []
    assert not (tmp_path / "out").exists()


HIER_NETLIST = """\
.subckt unit d ; m=9 in a comment
XM d d 0 0 nfet_03v3 w=2u l=1u
.ends
.subckt pair d
XI d unit m=2
.ends
XTOP a unit m=4
XTWO b pair m=3
XONE c unit
"""


def test_hierarchical_m_carries_down_and_multiplies_across_levels():
    new, done = check_mc.add_par_for_multiplier(HIER_NETLIST)
    assert ".subckt unit d mc_mult=1 ; m=9 in a comment\n" in new
    assert "XM d d 0 0 nfet_03v3 w=2u l=1u par={mc_mult}\n" in new
    assert ".subckt pair d mc_mult=1\n" in new
    assert "XI d unit m=2 mc_mult={mc_mult*(2)}\n" in new
    assert "XTOP a unit m=4 mc_mult=4\n" in new
    assert "XTWO b pair m=3 mc_mult=3\n" in new
    assert "XONE c unit\n" in new  # one unit: the default of 1 is right
    assert [d["instance"] for d in done] == ["XM", "XI", "XTOP", "XTWO"]
    assert [d.get("subckt") for d in done] == ["unit", "pair", None, None]


def test_inner_mos_own_m_or_par_joins_the_carried_multiplier():
    new, _ = check_mc.add_par_for_multiplier(
        ".subckt unit d\n"
        "XA d d 0 0 nfet_03v3 w=2u l=1u m=3\n"
        "XB d d 0 0 nfet_03v3 w=2u l=1u m=3 par=5\n"
        "XC d d 0 0 nfet_03v3 w=2u l=1u m={k} ; note\n"
        ".ends\n"
        "XU a unit m=2\n")
    assert "l=1u m=3 par={mc_mult*(3)}\n" in new
    assert "l=1u m=3 par={mc_mult*(5)}\n" in new
    assert "l=1u m={k} par={mc_mult*(k)} ; note\n" in new


def test_instance_that_writes_par_and_subckt_without_mos_stay_as_written():
    text = (".subckt unit d\nXM d d 0 0 nfet_03v3 w=2u l=1u\n.ends\n"
            ".subckt rs a\nR1 a 0 1k\n.ends\n"
            "XU a unit m=4 par=4\nXR a rs m=2\n")
    assert check_mc.add_par_for_multiplier(text) == (text, [])


def test_bench_multiplying_a_netlist_subckt_reaches_both_copies(tmp_path):
    net = tmp_path / "n.cir"
    net.write_text(".subckt unit d\nXM d d 0 0 nfet_03v3 w=2u l=1u\n.ends\n",
                   encoding="utf-8")
    bench = "XU a unit m={{M}}\n"
    path, done, _ = check_mc.mc_netlist(net, tmp_path / "out", [bench])
    assert path != net and "par={mc_mult}" in path.read_text()
    assert [d["instance"] for d in done] == ["XM"]
    new, done = check_mc.add_par_for_multiplier(bench, [net.read_text()])
    # the token keeps its braces for materialize()
    assert new == "XU a unit m={{M}} mc_mult={{M}}\n"
    assert done[0]["m"] == "{{M}}"


def test_multiplied_model_not_rewritten_is_reported_unless_it_has_no_mismatch():
    text = ("XE a elsewhere m=4\n"
            "XR a b 0 rm1 w=1u l=1u m=2\nXC a b cap_mim_1f0_m2m3_noshield m=2\n"
            "XF a elsewhere m=1\n")
    new, done = check_mc.add_par_for_multiplier(text)
    assert new == text
    assert [d["instance"] for d in done] == ["XE"]
    assert all("unhandled" in d for d in done)


def test_multiplied_bipolar_gets_par_flat_and_in_a_carrier():
    new, done = check_mc.add_par_for_multiplier(
        "XQ c b e pnp_10p00x10p00 m=8\nXN c b e s npn_05p00x05p00 m=2\n"
        "XO c b e pnp_05p00x00p42\n"
        ".subckt cell c b e\nXI c b e pnp_05p00x05p00 m=2\n.ends\n"
        "XU c b e cell m=4\n")
    lines = new.split("\n")
    assert "XQ c b e pnp_10p00x10p00 m=8 par=8" in lines
    assert "XN c b e s npn_05p00x05p00 m=2 par=2" in lines
    assert "XO c b e pnp_05p00x00p42" in lines
    assert "XI c b e pnp_05p00x05p00 m=2 par={mc_mult*(2)}" in lines
    assert "XU c b e cell m=4 mc_mult=4" in lines
    assert not any("unhandled" in d for d in done)


def test_bandgap_rung_asks_for_mc_and_its_multiplied_devices_are_rewritten():
    spec = yaml.safe_load((CORPUS_BANDGAP / "spec.yaml").read_text(encoding="utf-8"))
    assert spec["mc"]["enabled"] is True
    _, done = check_mc.add_par_for_multiplier(
        (CORPUS_BANDGAP / "netlist" / "bandgap.cir").read_text(encoding="utf-8"))
    assert done == [{"instance": "xm1", "model": "nfet_03v3", "m": "4"},
                    {"instance": "xm2", "model": "nfet_03v3", "m": "4"},
                    {"instance": "xq2", "model": "pnp_10p00x10p00", "m": "8"}]


def test_unknown_model_inside_a_carrier_is_reported():
    _, done = check_mc.add_par_for_multiplier(
        ".subckt unit d\nXM d d 0 0 nfet_03v3 w=2u l=1u\nXE d elsewhere\n.ends\n"
        "XU a unit m=4\n")
    assert [(d["instance"], d.get("subckt")) for d in done if "unhandled" in d] \
        == [("XE", "unit")]


def test_recursive_subckt_definitions_do_not_hang():
    new, _ = check_mc.add_par_for_multiplier(
        ".subckt a d\nXB d b\nXM d d 0 0 nfet_03v3 w=2u l=1u\n.ends\n"
        ".subckt b d\nXA d a\n.ends\nXU z a m=2\n")
    assert "XB d b mc_mult={mc_mult}\n" in new


def _hier_vgs(tmp_path, lines, fixed, mismatch, tag, count):
    """Node voltages of one seeded op over `lines`, MC copy or as written."""
    import re

    import corners as corners_mod
    import simlib

    net = tmp_path / f"{tag}.cir"
    net.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bench = (".include '{{PDK}}/libs.tech/ngspice/design.spice'\n"
             ".lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' {{CORNER}}\n"
             ".include '{{NETLIST}}'\n"
             ".control\nop\nprint all\n.endc\n.end\n")
    eda = sim_run.EDA_BIN
    root = sim_run.toolchain_root(eda)
    tt = corners_mod.corners_by_name(corners_mod.load(), ["tt"])[0]
    out = tmp_path / f"{tag}_{int(fixed)}_{int(mismatch)}"
    out.mkdir(parents=True, exist_ok=True)
    nl = check_mc.mc_netlist(net, out)[0] if fixed else net
    text = check_mc.inject_mc_params(bench, 7, False) if mismatch else bench
    deck = out / "tb.cir"
    deck.write_text(simlib.materialize(
        text, sim_run.build_subs(root, nl, tt, 3.3, {})), encoding="utf-8")
    stdout, _, _ = simlib.run_ngspice(eda, deck, out, 280)
    v = {k.lower(): float(x) for k, x in re.findall(
        r"^\s*(\S+)\s*=\s*([-+0-9.eE]+)\s*$", stdout, re.MULTILINE)}
    return ([v[f"a{i}"] for i in range(count)],
            [v[f"b{i}"] for i in range(count)])


@pytest.mark.slow
@pytest.mark.parametrize("tag,head,inst", [
    # the issue's measurement (#144): unit m=4 against flat w=8u
    ("one", [], "unit m=4"),
    # the multiplier on two levels multiplies: m=2 of (m=2 of unit)
    ("two", [".subckt twice d", "XI d unit m=2", ".ends"], "twice m=2"),
])
def test_real_hierarchical_m_mismatch_matches_the_wider_device(
        tmp_path, tag, head, inst):
    # Known answer: one seeded op over 200 diode-connected pairs at 40 uA,
    # the unit w=2u under a multiplier of 4 next to a flat w=8u. Carried
    # through, the sigma matches the device of the same area within 25%
    # (seed 7: 1.97 mV against 2.22 mV; over seeds 1-8 both average 1.97 mV);
    # the planted fault, the netlist as written, gives about 1.8x (3.94 mV).
    # With mismatch off, the rewrite leaves DC alone.
    import statistics

    n = 200
    lines = ["* hierarchical m=4 vs w*4", ".subckt unit d",
             "XM d d 0 0 nfet_03v3 w=2u l=1u", ".ends", *head]
    for i in range(n):
        lines += [f"XA{i} a{i} {inst}", f"IA{i} 0 a{i} 40u",
                  f"XB{i} b{i} b{i} 0 0 nfet_03v3 w=8u l=1u",
                  f"IB{i} 0 b{i} 40u"]
    a_fix, b = _hier_vgs(tmp_path, lines, True, True, tag, n)
    sd_b = statistics.stdev(b)
    ratio = statistics.stdev(a_fix) / sd_b
    print(f"{tag}: sd fixed {statistics.stdev(a_fix)*1e3:.2f} mV "
          f"flat {sd_b*1e3:.2f} mV ratio {ratio:.2f}")
    assert 0.75 < ratio < 1.33, ratio
    a_asis, _ = _hier_vgs(tmp_path, lines, False, True, tag, n)
    planted = statistics.stdev(a_asis) / sd_b
    print(f"{tag}: planted sd {statistics.stdev(a_asis)*1e3:.2f} mV "
          f"ratio {planted:.2f}")
    assert planted > 1.5, planted
    assert _hier_vgs(tmp_path, lines, True, False, tag, n)[0] \
        == _hier_vgs(tmp_path, lines, False, False, tag, n)[0]


@pytest.mark.slow
def test_real_pnp_m8_mismatch_follows_the_pdk_scaling(tmp_path):
    # Known answer: one seeded op over 200 diode-connected pnp_10p00x10p00
    # at the same current density, m=8 at 8 uA next to m=1 at 1 uA. The PDK
    # has no larger pnp and sets sigma per geometry, so the answer is its
    # documented term, mis_*/sqrt(par): the rewritten m=8 has 1/sqrt(8)=0.354
    # of the m=1 sigma. The planted fault - the netlist as written, no par -
    # draws one unit's sigma, a ratio about 1. With mismatch off, the rewrite
    # leaves the DC point exactly where it was. numdgt: this sigma is tens
    # of uV, below `print all`'s default six digits at a 0.7 V node.
    import re
    import statistics

    import corners as corners_mod
    import simlib

    n = 200
    lines = ["* pnp m=8 vs m=1"]
    for i in range(n):
        lines += [f"XA{i} 0 0 a{i} pnp_10p00x10p00 m=8",
                  f"IA{i} 0 a{i} 8u",
                  f"XB{i} 0 0 b{i} pnp_10p00x10p00",
                  f"IB{i} 0 b{i} 1u"]
    net = tmp_path / "ka.cir"
    net.write_text("\n".join(lines) + "\n", encoding="utf-8")
    header = (CORPUS_BANDGAP / "tb" / "bandgap_tb.cir").read_text(
        encoding="utf-8").split(".temp {{TEMP_C}}")[0]
    header = header[header.index(".include '{{PDK}}"):]
    bench = (header + ".temp {{TEMP_C}}\n.include '{{NETLIST}}'\n"
             ".control\nset numdgt=10\nop\nprint all\n.endc\n.end\n")
    eda = sim_run.EDA_BIN
    root = sim_run.toolchain_root(eda)
    tt = corners_mod.corners_by_name(corners_mod.load(), ["tt"])[0]

    def vbe(fixed: bool, mismatch: bool):
        out = tmp_path / f"{'par' if fixed else 'asis'}_{int(mismatch)}"
        nl, done, _ = (check_mc.mc_netlist(net, out) if fixed
                       else (net, [], []))
        assert len(done) == (n if fixed else 0)
        text = check_mc.inject_mc_params(bench, 7, False) if mismatch \
            else bench
        deck = out / "ka_tb.cir"
        out.mkdir(parents=True, exist_ok=True)
        deck.write_text(simlib.materialize(
            text, sim_run.build_subs(root, nl, tt, 3.3, {})), encoding="utf-8")
        stdout, _, _ = simlib.run_ngspice(eda, deck, out, 120)
        v = {k.lower(): float(x) for k, x in re.findall(
            r"^\s*(\S+)\s*=\s*([-+0-9.eE]+)\s*$", stdout, re.MULTILINE)}
        return ([v[f"a{i}"] for i in range(n)], [v[f"b{i}"] for i in range(n)])

    a_fix, b = vbe(True, True)
    ratio = statistics.stdev(a_fix) / statistics.stdev(b)
    print(f"pnp m=8 par=8 sd {statistics.stdev(a_fix)*1e6:.1f} uV, "
          f"m=1 sd {statistics.stdev(b)*1e6:.1f} uV, ratio {ratio:.3f}")
    assert 0.354 * 0.75 < ratio < 0.354 * 1.25, ratio
    a_asis, b2 = vbe(False, True)
    assert b2 == b  # same seed, same draws for the untouched devices
    planted = statistics.stdev(a_asis) / statistics.stdev(b)
    print(f"planted ratio {planted:.3f}")
    assert 0.75 < planted < 1.25, planted
    # DC point: with mismatch off the rewrite changes nothing
    assert vbe(True, False)[0] == vbe(False, False)[0]


@pytest.mark.slow
def test_real_m4_mismatch_matches_the_w4_device(tmp_path):
    # Known answer (issue #98): one seeded op over 200 diode-connected
    # nfet_03v3 pairs at 40 uA, w=2u m=4 next to w=8u. With par added, the
    # m=4 sigma matches the w*4 device (the same area) within MC noise; the
    # planted fault - the block's netlist as written, no par - gives about
    # sqrt(4)=2x the sigma (measured 3.9 mV against 2.0 mV). With mismatch
    # off, the rewrite leaves the DC point exactly where it was.
    import re
    import statistics

    import corners as corners_mod
    import simlib

    n = 200
    lines = ["* m=4 vs w*4"]
    for i in range(n):
        lines += [f"XA{i} a{i} a{i} 0 0 nfet_03v3 w=2u l=1u m=4",
                  f"IA{i} 0 a{i} 40u",
                  f"XB{i} b{i} b{i} 0 0 nfet_03v3 w=8u l=1u",
                  f"IB{i} 0 b{i} 40u"]
    net = tmp_path / "ka.cir"
    net.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bench = (".include '{{PDK}}/libs.tech/ngspice/design.spice'\n"
             ".lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' {{CORNER}}\n"
             ".include '{{NETLIST}}'\n"
             ".control\nop\nprint all\n.endc\n.end\n")
    eda = sim_run.EDA_BIN
    root = sim_run.toolchain_root(eda)
    tt = corners_mod.corners_by_name(corners_mod.load(), ["tt"])[0]

    def vgs(fixed: bool, mismatch: bool):
        out = tmp_path / f"{'par' if fixed else 'asis'}_{int(mismatch)}"
        nl, done, _ = (check_mc.mc_netlist(net, out) if fixed
                       else (net, [], []))
        assert len(done) == (n if fixed else 0)
        text = check_mc.inject_mc_params(bench, 7, False) if mismatch \
            else bench
        deck = out / "ka_tb.cir"
        out.mkdir(parents=True, exist_ok=True)
        deck.write_text(simlib.materialize(
            text, sim_run.build_subs(root, nl, tt, 3.3, {})), encoding="utf-8")
        stdout, _, _ = simlib.run_ngspice(eda, deck, out, 120)
        v = {k.lower(): float(x) for k, x in re.findall(
            r"^\s*(\S+)\s*=\s*([-+0-9.eE]+)\s*$", stdout, re.MULTILINE)}
        return ([v[f"a{i}"] for i in range(n)], [v[f"b{i}"] for i in range(n)])

    a_fix, b = vgs(True, True)
    ratio = statistics.stdev(a_fix) / statistics.stdev(b)
    assert 0.75 < ratio < 1.33, ratio
    a_asis, b2 = vgs(False, True)
    assert b2 == b  # same seed, same draws for the untouched devices
    planted = statistics.stdev(a_asis) / statistics.stdev(b)
    assert planted > 1.5, planted
    # DC point: with mismatch off the rewrite changes nothing
    assert vgs(True, False)[0] == vgs(False, False)[0]


def spec_with(ws: Path, measure_extra: str, extra_measures: str = "") -> None:
    """Rewrite the workspace's spec.yaml: iout_ratio gets `measure_extra`
    (indented YAML keys), plus any further measures."""
    p = ws / "spec" / "spec.yaml"
    text = p.read_text(encoding="utf-8").replace(
        "  - {name: iout_ratio, bounds: {min: 1.8, max: 2.2}}\n",
        "  - name: iout_ratio\n    bounds: {min: 1.8, max: 2.2}\n"
        + measure_extra + extra_measures)
    p.write_text(text, encoding="utf-8")


# passing()'s ten ratios have a sample 1-sigma of about 0.00303; with 60
# runs its 97.5%-confidence chi-square upper bound is about 0.0036.
@pytest.mark.parametrize("smax, code_want, verdict, kind", [
    (0.01, 0, "met", None),
    (0.001, 1, "above_spec", "sigma_above_spec"),
    (0.0032, 1, "unproven", "sigma_unproven"),
])
def test_spec_sigma_max_is_held_to_the_sample_sigma(
        tmp_path, monkeypatch, capsys, smax, code_want, verdict, kind):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    spec_with(ws, "    statistical: mismatch\n"
                  f"    sigma_max: {smax}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == code_want, out
    checks = out["spec_sigmas"]
    assert checks and {c["verdict"] for c in checks} == {verdict}, checks
    assert all(c["sigma_upper"] >= c["sigma"] for c in checks)
    if kind:
        assert kind in kinds_of(out)


def test_spec_sigma_max_no_bench_measures_it_is_a_finding(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    spec_with(ws, "", "  - name: vin_offset\n"
                      "    bounds: {min: -0.06, max: 0.06}\n"
                      "    sigma_max: 0.02\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert "sigma_unmeasured" in kinds_of(out)


def test_nominal_only_measure_is_left_out_of_mc(tmp_path, monkeypatch, capsys):
    # A second bench whose only bound is a `statistical: none` measure: the
    # fake eda never prints it, so judging it would fail every sample. The
    # gate must leave it out and name the bench as not scored.
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    spec_with(ws, "", "  - name: decision\n"
                      "    bounds: {min: 2.5}\n"
                      "    statistical: none\n"
                      "    mc_waiver: a nominal 1 mV decision\n")
    shutil.copy(ws / "tb" / "mirror_tb.cir", ws / "tb" / "decide_tb.cir")
    (ws / "tb" / "decide_tb.bounds.json").write_text(json.dumps(
        [{"measure": "decision", "min": 2.5}]), encoding="utf-8")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert out["nominal_only"] == ["decision"], out
    assert "decide_tb.cir" in out["not_scored"]
    assert {r["bench"] for r in out["results"]} == {"mirror_tb.cir"}


# --- resistor mismatch (the PDK's Xyce A_R carried into the ngspice copy) ---

RES_NETLIST = """\
.subckt leg a
XRL a 0 0 ppolyf_u r_width=2e-6 r_length=10e-6
.ends
XRP a b 0 ppolyf_u r_width={wid} r_length=10e-6 m=2
XRN a b 0 nplus_u r_width=1e-6 r_length=4e-6 s=2
XRM a b 0 rm1 r_width=1e-6 r_length=1e-6
XRH a b 0 ppolyf_u_1k r_width=1e-6 r_length=1e-6
XRO a b 0 npolyf_u r_width=1e-6 r_length=1e-6 mis_r=0.01
XRW a b 0 pplus_u w=1e-6 l=1e-6
XL a leg m=4
"""


def test_resistor_mismatch_term_is_written_from_each_instance_size():
    new, par, res = check_mc.mc_rewrite(RES_NETLIST)
    by = {d["instance"]: d for d in res}
    assert set(by) == {"XRL", "XRP", "XRN", "XRM", "XRH", "XRO", "XRW"}
    assert "no_term" in by["XRM"] and "no_term" in by["XRH"]
    assert "unhandled" in by["XRO"] and "unhandled" in by["XRW"]
    assert not any(k in by[n] for n in ("XRL", "XRP", "XRN")
                   for k in ("no_term", "unhandled"))
    assert by["XRP"]["a_r_pct_um"] == 2.1
    # m=2 gets par=2 first, and the term reads it: sigma/sqrt(2)
    assert ("XRP a b 0 ppolyf_u r_width={wid} r_length=10e-6 m=2 par=2 "
            "mis_r='agauss(0,0.7071*0.021*1e-06/sqrt((2)*1*((10e-6)-2*(2e-11))"
            "*((wid)-2*(2.55e-08))),1)'\n") in new
    assert "*(2)*((4e-6)-2*(2e-11))*((1e-6)-2*(-5e-08))" in new
    # an m=4 subckt carries its multiplier down to the resistor's par
    assert ("XRL a 0 0 ppolyf_u r_width=2e-6 r_length=10e-6 par={mc_mult} "
            "mis_r='agauss(0,0.7071*0.021*1e-06/sqrt((mc_mult)*") in new
    assert [d["instance"] for d in par] == ["XRL", "XRP", "XL"]
    for keep in ("rm1 r_width=1e-6 r_length=1e-6\n", "mis_r=0.01\n",
                 "pplus_u w=1e-6 l=1e-6\n", "ppolyf_u_1k r_width=1e-6 "
                 "r_length=1e-6\n"):
        assert keep in new
    # idempotent: a second pass leaves the written terms alone
    again, _, res2 = check_mc.mc_rewrite(new)
    assert all("unhandled" in d for d in res2 if d["instance"] in
               ("XRL", "XRP", "XRN"))
    assert again.count("agauss") == new.count("agauss") == 3


def test_resistor_sigma_expr_is_the_xyce_pelgrom_term():
    import math
    for model, (a_r, dl, dw) in check_mc.RES_MISMATCH.items():
        expr = check_mc.resistor_sigma_expr(
            model, {"r_width": "2e-6", "r_length": "10e-6", "par": "4"})
        head, tail = "'agauss(0,", ",1)'"
        assert expr.startswith(head) and expr.endswith(tail)
        sigma = eval(expr[len(head):-len(tail)], {"sqrt": math.sqrt})
        want = 0.7071 * a_r * 1e-6 / math.sqrt(
            4 * (10e-6 - 2 * dl) * (2e-6 - 2 * dw))
        assert sigma == pytest.approx(want, rel=1e-12)
    # ppolyf_u: A_R 2.1 %*um over 4 x 2x10 um -> 0.7071*2.1/sqrt(80) %
    sigma = eval(check_mc.resistor_sigma_expr(
        "ppolyf_u", {"r_width": "2e-6", "r_length": "10e-6", "par": "4"}
    )[len("'agauss(0,"):-len(",1)'")], {"sqrt": math.sqrt})
    assert sigma == pytest.approx(0.007071 * 2.1 / math.sqrt(80), rel=0.02)


@pytest.mark.slow
@pytest.mark.parametrize("model", sorted(check_mc.RES_MISMATCH))
def test_real_resistor_mismatch_matches_the_xyce_a_r(tmp_path, model):
    # Known answer: one seeded op over 200 pairs of one 2x100 um resistor,
    # each driven by its own current source. Each resistor's sample sigma
    # (dR/R) must sit within the chi-square 99.9% band of the Xyce deck's
    # 0.7071*A_R/sqrt(W_eff*L_eff), and a pair's difference within that of
    # A_R/sqrt(W*L) (the draws are per instance). The end terminals (rt1,
    # rt2: one square each, no mismatch term) dilute it by under 3% at 50
    # squares. An m=4 instance next to them, rewritten to par=4, has half the
    # sigma. The planted fault - the netlist as written - has no spread at
    # all, and with mismatch off the rewrite leaves every R where it was.
    import math
    import re
    import statistics

    import corners as corners_mod
    import simlib

    a_r, dl, dw = check_mc.RES_MISMATCH[model]
    n, w, ln = 200, 2e-6, 100e-6
    lines = [f"* {model} known answer"]
    for i in range(n):
        for tag, mult, cur in (("a", "", "1e-5"), ("b", "", "1e-5"),
                               ("c", " m=4", "4e-5")):
            lines += [f"XR{tag}{i} {tag}{i} 0 0 {model} r_width={w:g} "
                      f"r_length={ln:g}{mult}",
                      f"I{tag}{i} 0 {tag}{i} {cur}"]
    net = tmp_path / "ka.cir"
    net.write_text("\n".join(lines) + "\n", encoding="utf-8")
    header = (CORPUS_BANDGAP / "tb" / "bandgap_tb.cir").read_text(
        encoding="utf-8").split(".temp {{TEMP_C}}")[0]
    header = header[header.index(".include '{{PDK}}"):]
    bench = (header + ".temp {{TEMP_C}}\n.include '{{NETLIST}}'\n"
             ".control\nset numdgt=10\nop\nprint all\n.endc\n.end\n")
    eda = sim_run.EDA_BIN
    root = sim_run.toolchain_root(eda)
    tt = corners_mod.corners_by_name(corners_mod.load(), ["tt"])[0]

    def volts(fixed: bool, mismatch: bool):
        out = tmp_path / f"{'mc' if fixed else 'asis'}_{int(mismatch)}"
        nl, _, res = (check_mc.mc_netlist(net, out) if fixed
                      else (net, [], []))
        assert len(res) == (3 * n if fixed else 0)
        assert not any("unhandled" in d or "no_term" in d for d in res)
        text = check_mc.inject_mc_params(bench, 11, False) if mismatch \
            else bench
        deck = out / "ka_tb.cir"
        out.mkdir(parents=True, exist_ok=True)
        deck.write_text(simlib.materialize(
            text, sim_run.build_subs(root, nl, tt, 3.3, {})), encoding="utf-8")
        stdout, _, _ = simlib.run_ngspice(eda, deck, out, 120)
        v = {k.lower(): float(x) for k, x in re.findall(
            r"^\s*(\S+)\s*=\s*([-+0-9.eE]+)\s*$", stdout, re.MULTILINE)}
        return {t: [v[f"{t}{i}"] for i in range(n)] for t in "abc"}

    got = volts(True, True)
    nom = volts(True, False)
    rel = {t: [x / y - 1 for x, y in zip(got[t], nom[t])] for t in "abc"}
    one = 0.7071 * a_r * 1e-6 / math.sqrt((ln - 2 * dl) * (w - 2 * dw))
    lo = math.sqrt(check_mc.chi2_quantile(0.0005, n - 1) / (n - 1))
    hi = math.sqrt(check_mc.chi2_quantile(0.9995, n - 1) / (n - 1))
    sd_a = statistics.stdev(rel["a"])
    sd_pair = statistics.stdev([x - y for x, y in zip(rel["a"], rel["b"])])
    sd_m4 = statistics.stdev(rel["c"])
    print(f"{model}: sd {sd_a:.3e} want {one:.3e}; pair {sd_pair:.3e} want "
          f"{one * math.sqrt(2):.3e}; m=4 {sd_m4:.3e} want {one / 2:.3e}")
    assert one * lo * 0.97 < sd_a < one * hi, (sd_a, one)
    assert one * math.sqrt(2) * lo * 0.97 < sd_pair < one * math.sqrt(2) * hi
    assert one / 2 * lo * 0.97 < sd_m4 < one / 2 * hi, (sd_m4, one / 2)
    # planted fault: the netlist as written, mis_r=0 - no spread at all
    asis = volts(False, True)
    assert len(set(asis["a"])) == 1
    # with mismatch off the rewrite changes no resistance
    assert nom == volts(False, False)


# --------------------------------------------------------------------- pace

def _pace(priors=None):
    t, said = {"now": 0.0}, []
    pace = check_mc.Pace("samples", priors, clock=lambda: t["now"],
                         now=lambda: 0.0, say=said.append)
    return pace, t, said


def _replay(pace, t, said, runs, workers):
    """Play `runs`, [(kind, seconds)], in order through `workers` (a number,
    or one that depends on the time) on the fake clock, watched as run_pool
    does it. Returns ([(when, end that line gave)], the real end); the end
    is read from the line's "(in ...)", so it is good to a minute."""
    todo, busy, ends = list(runs), {}, []

    def watch(cap, n, results):
        had = len(said)
        pace.watch(cap, n, results)
        for line in said[had:]:
            m = re.search(r"\(in (?:(\d+) d )?(?:(\d+) h)? ?(?:(\d+) min)?\)",
                          line)
            if m:
                d, h, mins = (int(x or 0) for x in m.groups())
                ends.append((t["now"],
                             t["now"] + 60 * (mins + 60 * (h + 24 * d))))

    while todo or busy:
        cap = workers(t["now"]) if callable(workers) else workers
        while todo and len(busy) < cap:
            kind, secs = todo.pop(0)
            busy[pace.begin(kind)] = t["now"] + secs
        watch(cap, len(busy), [])
        k = min(busy, key=busy.get)
        n = len(busy)
        t["now"] = max(t["now"], busy.pop(k))
        pace.end(k)
        watch(cap, n, [{}])
    return ends, t["now"]


def _off(ends, real):
    """The worst line: how far its end was off, as a share of the time that
    was really left (a minute's rounding aside)."""
    return max((max(0.0, abs(end - real) - 60) / max(real - when, 60)
                for when, end in ends), default=None)


A, B = ("a.cir", "tt"), ("b.cir", "tt")


@pytest.mark.parametrize("runs", [
    [(A, 3.0)] * 800 + [(B, 180.0)] * 800,      # short bench first
    [(B, 180.0)] * 800 + [(A, 3.0)] * 800,      # long bench first
], ids=["short-first", "long-first"])
@pytest.mark.parametrize("workers", [5, 1])
def test_pace_times_each_bench_by_its_own_runs(runs, workers):
    # one mean over the runs so far said 16 min for the first of these at 5
    # workers, 8 h 8 min in truth, and never said otherwise
    pace, t, said = _pace({A: 3.0, B: 180.0})
    pace.plan(Counter(k for k, _ in runs))
    ends, real = _replay(pace, t, said, runs, workers)
    assert ends[0][0] == 0.0                    # from the first line on
    assert _off(ends, real) < 0.05, (ends, real)
    assert len(said) == 1                       # right, so said once


def test_pace_corrects_a_wrong_prior_at_a_steady_worker_count():
    # the box got three times slower after the nominal sweep: the first
    # samples show it for the bench still to come too
    runs = [(A, 9.0)] * 800 + [(B, 540.0)] * 800
    pace, t, said = _pace({A: 3.0, B: 180.0})
    pace.plan(Counter(k for k, _ in runs))
    ends, real = _replay(pace, t, said, runs, 5)
    assert ends[1][0] <= 2 * pace.SAY_EVERY_S
    assert _off(ends[1:], real) < 0.1, (ends, real)
    # the sweep ran A at tt_25c only, its samples run at tt (r2r_dac)
    pace, t, said = _pace({("a.cir", "tt_25c"): 3.0, B: 180.0})
    pace.plan(Counter(k for k, _ in runs))
    ends, real = _replay(pace, t, said, runs, 5)
    assert ends[1][0] <= 2 * pace.SAY_EVERY_S
    assert _off(ends[1:], real) < 0.1, (ends, real)
    # B alone is slower: seen once B runs
    runs = [(A, 3.0)] * 800 + [(B, 540.0)] * 800
    pace, t, said = _pace({A: 3.0, B: 180.0})
    pace.plan(Counter(k for k, _ in runs))
    ends, real = _replay(pace, t, said, runs, 5)
    late = [e for e in ends if e[0] >= 480 + 540]     # B's first run is in
    assert late and _off(late, real) < 0.1, (ends, real)


def test_pace_follows_the_worker_count_and_speaks_every_five_minutes():
    pace, t, said = _pace({A: 60.0})
    pace.plan({A: 100})
    ends, real = _replay(pace, t, said, [(A, 60.0)] * 100,
                         lambda now: 5 if now < 130 else 1)
    assert "100 runs, 5 workers, estimated end" in said[0]
    assert "(in 20 min)" in said[0]
    assert "1 worker, " in said[1]
    assert _off(ends[1:], real) < 0.05
    when = [w for w, _ in ends]
    assert all(b - a >= pace.SAY_EVERY_S for a, b in zip(when, when[1:]))


@pytest.mark.parametrize("fresh,kept,left", [
    (10, 1590, "(in 5 min)"), (3, 1597, "(in 1 min)"),
    (80, 1520, "(in 40 min)")])
def test_pace_counts_only_the_runs_to_simulate(fresh, kept, left):
    # kept samples still to come used to count as full runs, and with fewer
    # fresh runs than workers no end was ever said
    pace, t, said = _pace({A: 60.0})
    pace.plan({A: fresh}, kept=kept)
    ends, real = _replay(pace, t, said, [(A, 60.0)] * fresh, 2)
    assert f"{kept} of 1600 runs done ({kept} kept" in said[0]
    if fresh > 3:
        assert left in said[0]
    assert ends and _off(ends, real) < 0.05


def test_pace_does_not_promise_an_end_before_the_longest_run():
    pace, t, said = _pace({A: 60.0, B: 3600.0})
    pace.plan({A: 10, B: 1})
    _replay(pace, t, said, [(A, 60.0)] * 10 + [(B, 3600.0)], 5)
    assert "(in 1 h 0 min)" in said[0]


def test_pace_names_the_benches_it_has_to_guess():
    # the nominal sweep itself has no earlier times to go by
    pace, t, said = _pace()
    ss = ("a.cir", "ss")
    pace.plan({A: 1, ss: 1, B: 1})
    _replay(pace, t, said, [(A, 60.0), (ss, 60.0), (B, 600.0)], 1)
    assert said[0].endswith("3 runs, 1 worker; estimated end once the first "
                            "are in")
    assert "1 of 3 runs done" in said[1]
    assert said[1].endswith("a guess: 1 bench not timed yet")


def test_pace_takes_a_corner_not_picked_yet_from_its_bench():
    pace, t, said = _pace({A: 50.0, ("a.cir", "ss"): 70.0, B: 10.0})
    pace.plan({("a.cir", None): 60})
    pace.watch(1, 1, [])
    assert "(in 1 h 0 min)" in said[0]


def test_kept_samples_are_read_before_the_pool_and_left_out_of_the_pace(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 12, yield_min: 0.1}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    args = ["--workspace", str(ws), "--jobs", "2"]
    check_mc.main(args)
    first = json.loads(capsys.readouterr().out)
    path = ws / check_mc.SAMPLES_REL
    rows = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(rows[:5]) + "\n", encoding="utf-8")
    check_mc.main(args)
    got = capsys.readouterr()
    again = json.loads(got.out)
    assert again["reused_samples"] == 5
    assert again["groups"] == first["groups"]
    said = [x for x in got.err.splitlines() if "Monte Carlo samples: " in x]
    assert "kept from an earlier run" in said[-1]
    # every one kept: nothing to simulate and nothing to say about it
    check_mc.main(args)
    got = capsys.readouterr()
    assert json.loads(got.out)["groups"] == first["groups"]
    assert "Monte Carlo samples: " not in got.err


def test_a_loaded_box_keeps_the_floor_and_the_gate_says_its_pace(
        tmp_path, monkeypatch, capsys):
    """#740: 20 cores at load 65 left one worker, and nothing said so."""
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 12, yield_min: 0.1}\n")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    bs = check_mc.bench_strength
    monkeypatch.setattr(bs.os, "cpu_count", lambda: 20)
    monkeypatch.setattr(bs.os, "getloadavg", lambda: (65.0, 65.0, 65.0))
    monkeypatch.delenv(check_mc.JOBS_ENV, raising=False)
    # run_pool's defaults were bound at import; they read bs.os when called
    limits, slow = [], [0.3]    # so no run ends before the first line is out
    real = sim_run.simlib.run_ngspice

    def recording(*a, **k):
        limits.append(k.get("threads"))
        time.sleep(slow[0])
        return real(*a, **k)

    monkeypatch.setattr(sim_run.simlib, "run_ngspice", recording)
    code = check_mc.main(["--workspace", str(ws)])
    got = capsys.readouterr()
    out = json.loads(got.out)
    assert code == 0, out
    lines = got.err.splitlines()
    nominal = [x for x in lines if "nominal sweep: " in x]
    samples = [x for x in lines if "Monte Carlo samples: " in x]
    assert "5 workers" in nominal[0]              # a quarter of 20 cores
    assert f"{out['samples']} runs, 5 workers" in samples[0]
    assert "5 workers, estimated end " in samples[0]
    assert limits and set(limits) == {1}          # one thread per run
    # the same report as one run at a time
    slow[0] = 0
    (ws / check_mc.SAMPLES_REL).unlink()
    check_mc.main(["--workspace", str(ws), "--jobs", "1"])
    serial = json.loads(capsys.readouterr().out)
    assert serial["groups"] == out["groups"]


# --- the written deck, read back (mc_par_mismatch) --------------------------

PAR_NETLIST = """\
.subckt unit d
XM d d 0 0 nfet_03v3 w=2u l=1u
.ends
.subckt mirror c b e d
XQ c b e pnp_10p00x10p00 m=8
XU d unit m=4
.ends
"""
PAR_BENCH = "XDUT c b e d mirror\n"


def _written(netlist: str, bench: str = PAR_BENCH) -> list[str]:
    """The texts of the MC deck the gate would write for these two."""
    return [check_mc.mc_rewrite(netlist, [bench])[0],
            check_mc.mc_rewrite(bench, [netlist])[0]]


def _skip_pnp(monkeypatch):
    """Plant a rewriter regression: pnp_ models are no longer rewritten,
    while the read-back still knows they need par."""
    real = check_mc.add_par_for_multiplier

    def broken(text, others=()):
        new, done = real(text, others)
        return re.sub(r"(?m)^(\S+ .*\bpnp_\S+.*?)\s+par=\S+", r"\1", new), done
    monkeypatch.setattr(check_mc, "add_par_for_multiplier", broken)


def test_carried_and_flat_multipliers_give_no_par_mismatch():
    texts = _written(PAR_NETLIST)
    assert "m=8 par=8" in texts[0] and "mc_mult=4" in texts[0]
    assert check_mc.par_mismatches(texts) == []
    # and the walk did reach both: as written, both are wrong
    rows = check_mc.par_mismatches([PAR_NETLIST, PAR_BENCH])
    assert [(r["path"].lower(), r["multiplier"], r["par"]) for r in rows] \
        == [("xdut.xq", 8, 1), ("xdut.xu.xm", 4, 1)]


def test_rewriter_that_skips_pnp_is_named(monkeypatch):
    _skip_pnp(monkeypatch)
    rows = check_mc.par_mismatches(_written(PAR_NETLIST))
    assert [(r["path"].lower(), r["model"], r["multiplier"], r["par"])
            for r in rows] == [("xdut.xq", "pnp_10p00x10p00", 8, 1)]


@pytest.mark.parametrize("par, side", [("2", "pessimistic"),
                                       ("32", "optimistic")])
def test_par_written_by_hand_that_is_not_m_is_named(par, side):
    rows = check_mc.par_mismatches(
        [f"XM1 d g s b nfet_03v3 w=1u l=1u m=8 par={par}\n"])
    assert [(r["path"].lower(), r["multiplier"], r["par"]) for r in rows] \
        == [("xm1", 8, float(par))]
    v = check_mc.par_mismatch_violation(rows[0], "b.cir")
    assert v["kind"] == "mc_par_mismatch" and v["severity"] == "error"
    assert "2x" in v["msg"] or "0.5x" in v["msg"]
    assert side in v["msg"]


def test_par_mismatch_leaves_out_an_undefined_subckt_and_ends_on_recursion():
    assert check_mc.par_mismatches(["XE a elsewhere m=4\n"]) == []
    assert check_mc.par_mismatches(_written(
        ".subckt a d\nXB d b\nXM d d 0 0 nfet_03v3 w=2u l=1u\n.ends\n"
        ".subckt b d\nXA d a\n.ends\n", "XU z a m=2\n")) == []


def test_subckt_that_declares_m_itself_is_not_multiplied_twice():
    net = (".subckt unit d m=1\n"
           "XM d d 0 0 nfet_03v3 w=2u l=1u m={m}\n.ends\n")
    texts = _written(net, "XU a unit m=4\n")
    assert "mc_mult" not in "".join(texts)
    assert check_mc.par_mismatches(texts) == []


def test_unresolved_par_is_reported_without_a_made_up_number():
    # the same unknown on both sides is equal whatever it is
    assert check_mc.par_mismatches(
        ["XM1 d g s b nfet_03v3 m={zz} par={zz}\n"]) == []
    rows = check_mc.par_mismatches(["XM1 d g s b nfet_03v3 m={zz} par=2\n"])
    assert [(r["multiplier"], r["par"]) for r in rows] == [(None, None)]
    assert "cannot be shown equal" in \
        check_mc.par_mismatch_violation(rows[0], "b.cir")["msg"]


def _rows(netlist, bench="", sizing=None):
    return [(r["path"].lower(), r["multiplier"], r["par"])
            for r in check_mc.par_mismatches([netlist, bench], sizing)]


# What ngspice makes of each expression with k=5 and big=1; the test below
# holds this table to ngspice itself.
EXPRESSIONS = {
    "2^3^2": 64, "2 ** 3 ** 2": 64, "-2**2+10": 6, "2^-1": 0.5, "2^!0": 2,
    "2*-3+10": 4, "+2": 2, "7-2-1": 4, "8/2/2": 2, "5%3": 2, "5%3*2": 4,
    "-5%3+10": 8, "5.5%3": 2.5, "2*3\\2": 3, "-7\\2+10": 7,
    "1==3<2 ? 5 : 6": 5, "1<2==1 ? 5 : 6": 5, "2!=3 ? 5 : 6": 5,
    "1<>2 ? 3 : 4": 3, "2=2 ? 5 : 6": 5, "1||0&&0 ? 5 : 6": 5,
    "!2==0 ? 5 : 6": 5, "!0+4": 5, "3>2": 1, "big>0?2:1": 2,
    "k<2 ? 3 : k<6 ? 7 : 9": 7, "ternary_fcn(k==5,3,4)": 3,
    "int(k/2)": 2, "int(-2.5)+10": 8, "floor(-2.5)+10": 7, "nint(2.5)": 2,
    "nint(3.5)": 4, "max(2,3)": 3, "min(2,k)": 2, "pow(2,3)": 8, "1e1": 10,
    "2k/1000": 2, "2*{k}": 10,
}


@pytest.mark.parametrize("expr", EXPRESSIONS)
def test_multiplier_expression_reads_as_ngspice_reads_it(expr):
    want = EXPRESSIONS[expr]
    head = ".param k=5 big=1\n"
    dev = "XM d g 0 0 nfet_03v3 m={" + expr + "} par="
    assert _rows(f"{head}{dev}{want}\n") == []
    assert _rows(f"{head}{dev}{want + 1}\n") == [("xm", want, want + 1)]
    # and the gate's own rewrite of it, carried down one level
    unit = f"{head}.subckt unit d g\n{dev[:-5]}\n.ends\n"
    texts = _written(unit, "XU d g unit m=4\n")
    assert "mc_mult*" in texts[0]
    assert check_mc.par_mismatches(texts) == []


def test_expression_table_is_what_ngspice_answers(tmp_path):
    deck = ["* expressions", ".param k=5 big=1"]
    for i, expr in enumerate(EXPRESSIONS):
        deck += [f"V{i} n{i} 0 " + "{" + expr + "}", f"R{i} n{i} 0 1"]
    deck += [".control", "op"]
    deck += [f"print v(n{i})" for i in range(len(EXPRESSIONS))]
    deck += [".endc", ".end"]
    cir = tmp_path / "expr.cir"
    cir.write_text("\n".join(deck) + "\n", encoding="utf-8")
    run = subprocess.run([str(REPO / "bin" / "eda"), "ngspice", "-b",
                          str(cir)], capture_output=True, text=True,
                         timeout=60)
    got = dict(re.findall(r"v\(n(\d+)\) = (\S+)", run.stdout))
    assert {e: float(got.get(str(i), "nan"))
            for i, e in enumerate(EXPRESSIONS)} == pytest.approx(EXPRESSIONS)


@pytest.mark.parametrize("m, par, agree", [
    ("{zz*2}", "{2*zz}", True),
    ("{int(zz)}", "{int(zz)}", True),
    ("{odd(zz, 2)}", "{odd(zz,2)}", True),
    ("{zz>0 ? 2 : 2}", "2", True),
    ("{int(zz)}", "1", False),
    ("{int(zz/2)}", "5", False),
    ("{zz>0 ? 2 : 1}", "2", False),
    ("{zz%3}", "{zz}", False),
    ("{1/0}", "1", False),
    ("{2 +}", "2", False),
])
def test_unresolved_multiplier_agrees_only_with_itself(m, par, agree):
    rows = _rows(f"XM d g 0 0 nfet_03v3 m={m} par={par}\n")
    assert rows == ([] if agree else [("xm", None, None)])


@pytest.mark.parametrize("odd", ["{odd(k) + 1}", "{zz>1 ? 2 : 1}"])
def test_carried_multiplier_of_an_unreadable_m_still_agrees(odd):
    net = (".param k=5\n.subckt unit d\n"
           f"XM d d 0 0 nfet_03v3 m={odd}\n.ends\n")
    assert check_mc.par_mismatches(_written(net, "XU a unit m=4\n")) == []


@pytest.mark.parametrize("tail", [
    " m=8 // matched", " m=8;matched", " m=8 $ matched", "\n* note\n+ m=8",
    "\n  * note\n\n+ m=8", "\n$ note\n+ m=8", "\n// note\n+ m=8",
    "\n+ ; note\n+ m=8", "  M = 8"])
def test_multiplier_is_read_past_a_comment_or_blank_line(tail):
    dev = "XM d g 0 0 nfet_03v3 w=2u l=1u" + tail
    assert _rows(dev + "\n") == [("xm", 8, 1)]
    new, done = check_mc.add_par_for_multiplier(dev + "\n")
    assert [d["m"] for d in done] == ["8"] and "=8 par=8" in new.lower()\
        .replace("= 8", "=8")
    assert _rows(new) == []


def test_semicolon_line_ends_the_instance_as_in_ngspice():
    dev = "XM d g 0 0 nfet_03v3 w=2u l=1u\n; note\n+ m=8\n"
    assert _rows(dev) == [] and check_mc.add_par_for_multiplier(dev)[0] == dev


def test_users_own_subckt_named_like_a_bipolar_carries_its_multiplier():
    net = (".subckt pnp_array c b e\nXQ c b e pnp_10p00x10p00\n.ends\n")
    bench = "XU c b e pnp_array m=8\n"
    assert _rows(net, bench) == [("xu.xq", 8, 1)]
    texts = _written(net, bench)
    assert "par={mc_mult}" in texts[0] and "mc_mult=8" in texts[1]
    assert check_mc.par_mismatches(texts) == []


def test_npn_has_no_mismatch_term_to_get_wrong():
    assert _rows("XQ c b e s npn_10p00x10p00 m=8 par=1\n") == []


@pytest.mark.parametrize("first, found", [("8", []), ("2", [("xu.xm", 8, 2)])])
def test_first_of_two_subckts_with_one_name_counts(first, found):
    unit = ".subckt u d\nXM d d 0 0 nfet_03v3 m=8 par={}\n.ends\n"
    second = "2" if first == "8" else "8"
    assert _rows(unit.format(first) + unit.format(second), "XU a u\n") == found


def test_last_of_two_pars_on_one_instance_is_the_one_rewritten():
    unit = ".subckt u d\nXM d d 0 0 nfet_03v3 par=1 par=1\n.ends\n"
    texts = _written(unit, "XU a u m=4\n")
    assert "par=1 par={mc_mult*(1)}" in texts[0]
    assert check_mc.par_mismatches(texts) == []


def test_benches_that_each_define_a_subckt_of_one_name_are_judged_apart():
    plain = ("XU a wrap m=4\n.subckt wrap d\n"
             "XM d d 0 0 nfet_03v3 w=2u l=1u\n.ends\n")
    header = ("XU a wrap m=4\n.subckt wrap d m=1\n"
              "XM d d 0 0 nfet_03v3 w=2u l=1u m={m}\n.ends\n")
    net = ".subckt other d\nXW d wrap m=2\n.ends\n"
    copy = check_mc.mc_rewrite(net, [plain, header])[0]
    for bench in (plain, header):
        new = check_mc.mc_rewrite(bench, [net])[0]
        assert check_mc.par_mismatches([copy, new + "XO a other\n"]) == []


# How an `m` reaches a device D through a cell A of a bench. `W` declares `m`
# and multiplies its device by it, `U` declares it and does not. The number is
# the device's own `m` in ngspice, which the test below asks.
HANDED_M = {
    "wrapper called without m": ("X1 d g W@", "m=4", 4),
    "wrapper called with m={m}": ("X1 d g W@ m={m}", "m=4", 4),
    # ngspice drops the 2, so its device is 4 in parallel, not 8 (#747)
    "wrapper called with its own m": ("X1 d g W@ m=2", "m=4", 4),
    "wrapper with a default": ("X1 d g V@", "m=4", 4),
    "wrapper with a default, not multiplied": ("X1 d g V@", "", 2),
    "wrapper with its own m, not multiplied": ("X1 d g W@ m=2", "", 2),
    "wrapper that ignores its m": ("X1 d g U@", "m=4", 1),
    "device names the cell's m": ("XM d g 0 0 nfet_03v3 m={m}", "m=4", 4),
    "device in quotes": ("XM d g 0 0 nfet_03v3 m='m'", "m=4", 4),
    "device without m": ("XM d g 0 0 nfet_03v3", "m=4", 4),
    "nested cell names it": ("X1 d g N@ m={m}", "m=4", 4),
}


def _handed(i, cell, call):
    """(netlist, bench line) of one HANDED_M form, its names ending in i."""
    dev = "XM d g 0 0 nfet_03v3"
    net = (f".subckt W@ d g m=1\n{dev} m={{m}}\n.ends\n"
           f".subckt V@ d g m=2\n{dev} m={{m}}\n.ends\n"
           f".subckt U@ d g m=1\n{dev}\n.ends\n"
           f".subckt N@ d g\n{dev}\n.ends\n"
           f".subckt A@ d g\n{cell}\n.ends\n")
    return (net.replace("@", str(i)), f"XA{i} d{i} g{i} A{i} {call}\n")


@pytest.mark.parametrize("form", HANDED_M)
def test_m_handed_down_to_a_subckt_that_names_it(form):
    cell, call, want = HANDED_M[form]
    net, bench = _handed("", cell, call)
    rows = check_mc.par_mismatches([net, bench])
    assert [(r["multiplier"], r["par"]) for r in rows] == (
        [(want, 1)] if want > 1 else [])
    assert check_mc.par_mismatches(_written(net, bench)) == []


def test_m_handed_down_is_what_ngspice_gives_the_device(tmp_path):
    # a stand-in device that shows the par and m it was given as currents
    deck = ["* handed", ".subckt nfet_03v3 d g s b par=1 m=1",
            "B1 0 d I = {par}", "B2 0 g I = {m}", ".ends"]
    for i, (cell, call, _) in enumerate(HANDED_M.values()):
        deck += _written(*_handed(i, cell, call))
        deck += [f"RD{i} d{i} 0 1", f"RG{i} g{i} 0 1"]
    deck += [".control", "op"]
    deck += [f"print v({n}{i})" for i in range(len(HANDED_M)) for n in "dg"]
    deck += [".endc", ".end"]
    cir = tmp_path / "handed.cir"
    cir.write_text("\n".join(deck) + "\n", encoding="utf-8")
    run = subprocess.run([str(REPO / "bin" / "eda"), "ngspice", "-b",
                          str(cir)], capture_output=True, text=True,
                         timeout=60)
    got = dict(re.findall(r"v\(([dg]\d+)\) = (\S+)", run.stdout))
    assert {f: tuple(float(got.get(f"{n}{i}", "nan")) for n in "dg")
            for i, f in enumerate(HANDED_M)} == {
        f: pytest.approx((want, want)) for f, (*_, want) in HANDED_M.items()}


def _ordered(i, form, order):
    """A cell in a cell in a cell, called with m=4, its four parts written in
    `order` and its names ending in i. In the `unused` form a cell nothing
    calls comes first and calls two of them with m=2; in the `named` form the
    innermost call reads the multiplier by name."""
    first = (".subckt U@ d g k=1\nXA d g A@ m=2\nXL d g L@ m=2\n.ends\n"
             if form == "unused" else "")
    own = " m={m}" if form == "named" else ""
    parts = {
        "T": ".subckt T@ d g k=1\nXA d g A@\n.ends\n",
        "A": f".subckt A@ d g k=1\nXL d g L@{own}\n.ends\n",
        "L": ".subckt L@ d g k=1\nXM d g 0 0 nfet_03v3\n.ends\n",
        "C": "XT@ d@ g@ T@ m=4\n"}
    return (first + "".join(parts[p] for p in order)).replace("@", str(i))


def test_multiplier_ngspice_drops_on_the_way_down_is_reported(tmp_path):
    # ngspice hands m=4 down only where the calls come in the right order;
    # the stand-in device shows the m and the par it was given as currents
    cases = [(form, "".join(order)) for form in ("plain", "unused", "named")
             for order in itertools.permutations("TALC")]
    deck = ["* order", ".subckt nfet_03v3 d g s b par=1 m=1",
            "B1 0 d I = {par}", "B2 0 g I = {m}", ".ends"]
    rows = []
    for i, (form, order) in enumerate(cases):
        text = check_mc.mc_rewrite(_ordered(i, form, order), [])[0]
        rows.append(check_mc.par_mismatches([text]))
        deck += [text, f"RD{i} d{i} 0 1", f"RG{i} g{i} 0 1"]
    deck += [".control", "op"]
    deck += [f"print v(d{i}) v(g{i})" for i in range(len(cases))]
    deck += [".endc", ".end"]
    cir = tmp_path / "order.cir"
    cir.write_text("\n".join(deck) + "\n", encoding="utf-8")
    run = subprocess.run([str(REPO / "bin" / "eda"), "ngspice", "-b",
                          str(cir)], capture_output=True, text=True,
                         timeout=60)
    got = {k: float(v) for k, v in
           re.findall(r"v\((\w+)\) = (\S+)", run.stdout)}
    seen = set()
    for i, case in enumerate(cases):
        par, mult = got[f"d{i}"], got[f"g{i}"]
        seen.add((case[0], mult))
        assert par == 4, case
        assert len(rows[i]) == (0 if mult == 4 else 1), case
        assert all(r["lost"] in (f"XT{i}.XA", f"XT{i}.XA.XL")
                   for r in rows[i]), case
    assert seen >= {(f, m) for f in ("plain", "unused") for m in (1, 4)}


@pytest.mark.parametrize("inner, clean", [("", False), (" m=1", True)])
def test_dropped_multiplier_names_the_instance_to_fix(inner, clean):
    net = (".subckt L d\nXM d d 0 0 nfet_03v3\n.ends\n"
           f".subckt A d\nXL d L{inner}\n.ends\n")
    rows = check_mc.par_mismatches(_written(net, "XA a A m=4\n"))
    if clean:
        assert rows == []
        return
    assert [(r["path"], r["lost"]) for r in rows] == [("XA.XL.XM", "XA.XL")]
    msg = check_mc.par_mismatch_violation(rows[0], "tb")["msg"]
    assert "Write `m=1` on XA.XL" in msg and "Drop the `par`" not in msg


@pytest.mark.parametrize("own", ["{{M}}", "{{{M}}}", "'2*{{M}}'"])
def test_bench_token_named_m_keeps_its_braces(own):
    text = (f".subckt A d\nXM d d 0 0 nfet_03v3 m={own}\n.ends\n"
            "XA a A m=4\n")
    new = check_mc.mc_rewrite(text, [])[0]
    assert "{{M}}" in new.split(" par=")[1]
    assert "{{" not in check_mc.simlib.materialize(new, {"M": "2"})


@pytest.mark.parametrize("body", [
    ".param k={m}\nXM d d 0 0 nfet_03v3 m={k}",
    ".param j={k} k={m}\nXM d d 0 0 nfet_03v3 m={j}",
    "X1 d L k={m}",
])
def test_multiplier_counted_twice_through_another_name_is_reported(body):
    # the rewriter sees `m={k}` and multiplies it by the 4 it already holds
    net = (".subckt L d k=1\nXM d d 0 0 nfet_03v3 m={k}\n.ends\n"
           f".subckt A d\n{body}\n.ends\n")
    rows = check_mc.par_mismatches(_written(net, "XA a A m=4\n"))
    assert [(r["multiplier"], r["par"]) for r in rows] == [(4, 16)]


def test_sizing_lands_on_its_line_and_a_later_param_wins():
    net = "XM d d 0 0 nfet_03v3 m={k} par=4\n"
    sizing = {"k": {"value": 4}}
    assert _rows(net, "* {{SIZING}} is below\n{{SIZING}}\n", sizing) == []
    assert _rows(net, ".param k=2\n{{SIZING}}\n", sizing) == []
    assert _rows(net, "{{SIZING}}\n.param k=2\n", sizing) == [("xm", 2, 4)]
    # a bench that never takes the sizing leaves k unknown
    assert _rows(net, "", sizing) == [("xm", None, None)]


def test_name_is_looked_up_through_the_enclosing_instances():
    net = (".subckt B d\nXM d d 0 0 nfet_03v3 m={q} par=4\n.ends\n"
           ".subckt A d q=4\nXB d B\n.ends\n")
    assert _rows(net, "XA a A\n") == []
    assert _rows(net, "XA a A q=2\n") == [("xa.xb.xm", 2, 4)]


def test_netlist_stands_where_the_bench_includes_it():
    net = ".param k=8\nXM d d 0 0 nfet_03v3 m={k} par=8\n"
    bench = ".param k=2\n.include '{{NETLIST}}'\n"
    assert _rows(net, bench) == []
    assert _rows(net, bench + ".param k=2\n") == [("xm", 2, 8)]


def test_par_mismatch_is_routed_to_the_netlist():
    import cluster_violations
    assert cluster_violations.FIXER_HINTS["mc_par_mismatch"] == "netlist"


@pytest.mark.parametrize("fault", ["hand_par", "rewriter"])
def test_par_mismatch_fails_the_gate_before_anything_is_simulated(
        tmp_path, monkeypatch, capsys, fault):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    net = PAR_NETLIST if fault == "rewriter" else PAR_NETLIST.replace(
        "m=8", "m=8 par=2")
    (ws / "netlist" / "mirror.cir").write_text(net, encoding="utf-8")
    tb = ws / "tb" / "mirror_tb.cir"
    tb.write_text(tb.read_text().replace(
        "vdd vdd 0", PAR_BENCH + "vdd vdd 0"), encoding="utf-8")
    if fault == "rewriter":
        _skip_pnp(monkeypatch)
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert kinds_of(out) == {"mc_par_mismatch"}
    assert out["applicable"] is True and out["samples"] == 0
    assert "xdut.xq" in out["violations"][0]["msg"].lower()


def test_par_mismatch_is_judged_on_every_bench_with_the_sizing(
        tmp_path, monkeypatch, capsys):
    # only the first of two benches reaches the device, and the sizing file
    # says how many it is
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    (ws / "netlist" / "mirror.cir").write_text(
        ".subckt mirror d\nXM d d 0 0 nfet_03v3 m={k} par=4\n.ends\n",
        encoding="utf-8")
    (ws / "sizing").mkdir()
    (ws / "sizing" / "sizing.yaml").write_text("k: {value: 2}\n",
                                               encoding="utf-8")
    tb = ws / "tb" / "mirror_tb.cir"
    clean = tb.read_text(encoding="utf-8")
    (ws / "tb" / "zz_tb.cir").write_text(clean, encoding="utf-8")
    (ws / "tb" / "zz_tb.bounds.json").write_text(
        (ws / "tb" / "mirror_tb.bounds.json").read_text(), encoding="utf-8")
    tb.write_text(clean.replace("vdd vdd 0", "XDUT vdd mirror\nvdd vdd 0"),
                  encoding="utf-8")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code == 1, out
    assert kinds_of(out) == {"mc_par_mismatch"}
    assert "is 2 device(s) in parallel but carries par=4" in (
        out["violations"][0]["msg"])


def _shipped_workspaces():
    return sorted({p.parent.parent for root in ("blocks", "corpus")
                   for p in (REPO / root).glob("**/netlist/*.cir")
                   if (p.parent.parent / "tb").is_dir()})


def test_no_shipped_deck_has_a_par_mismatch():
    spaces = _shipped_workspaces()
    assert len(spaces) >= 9
    for ws in spaces:
        benches = [b.read_text(encoding="utf-8")
                   for b, _ in sim_run.find_benches(ws)]
        for net in (ws / "netlist").glob("*.cir"):
            text = net.read_text(encoding="utf-8")
            copy = check_mc.mc_rewrite(text, benches)[0]
            for bench in benches:
                assert check_mc.par_mismatches(
                    [copy, check_mc.mc_rewrite(bench, [text])[0]],
                    sim_run.load_sizing(ws)) == [], ws


# --- mc_device_no_mismatch: every device MC left at nominal, by name -------

UNVARIED_NETLIST = """* a pair that varies, three devices that do not
.subckt core a b vdd vss
xm1 a a vss vss nfet_03v3 w=4u l=0.5u
xm2 b a vss vss nfet_03v3 w=4u l=0.5u
xr1 vdd a vss ppolyf_u_1k r_width=1e-6 r_length=20e-6
xr2 vdd b vss ppolyf_u_1k r_width=1e-6 r_length=20e-6
xq1 vdd b vss vss npn_10p00x10p00
.ends
"""


def _unvaried(text):
    """unvaried_devices of the copy MC would run."""
    return check_mc.unvaried_devices(check_mc.mc_rewrite(text)[0])


def _named(out):
    return [(v["instance"], v["model"], v["subckt"], v["deck"])
            for v in out["violations"]
            if v["kind"] == "mc_device_no_mismatch"]


def _gate(out):
    import gate as gate_mod
    row = gate_mod.load_gates(gate_mod.DEFAULT_GATES)["ade"]["mc"]
    return gate_mod.evaluate("mc", row, out)["status"]


@pytest.mark.parametrize("ratios, verdict", [
    (passing(), "pass"), (["2.0", "9.0"], "fail")])
def test_each_device_mc_leaves_at_nominal_is_named_and_the_gate_is_unmoved(
        tmp_path, monkeypatch, capsys, ratios, verdict):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 60, yield_min: 0.9}\n")
    net = ws / "netlist" / "mirror.cir"
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, ratios))
    net.write_text("".join(
        ln for ln in UNVARIED_NETLIST.splitlines(keepends=True)
        if not ln.startswith(("xr", "xq"))), encoding="utf-8")
    _, plain = run_mc(ws, capsys)
    net.write_text(UNVARIED_NETLIST, encoding="utf-8")
    code, out = run_mc(ws, capsys)
    assert code != 2, out
    assert _named(plain) == []
    assert _named(out) == [
        ("xr1", "ppolyf_u_1k", "core", "mirror.cir"),
        ("xr2", "ppolyf_u_1k", "core", "mirror.cir"),
        ("xq1", "npn_10p00x10p00", "core", "mirror.cir")]
    extra = [v for v in out["violations"]
             if v["kind"] == "mc_device_no_mismatch"]
    assert {v["severity"] for v in extra} == {"warning"}
    assert [v for v in out["violations"] if v not in extra] \
        == plain["violations"]
    assert out["hits"] == plain["hits"] and out["samples"] == plain["samples"]
    assert _gate(plain) == _gate(out) == verdict


def test_a_bench_of_only_unvaried_resistors_is_still_refused(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 5, yield_min: 0.5}\n")
    (ws / "netlist" / "mirror.cir").write_text("".join(
        ln for ln in UNVARIED_NETLIST.splitlines(keepends=True)
        if not ln.startswith(("xm", "xq"))), encoding="utf-8")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, ["2.0"]))
    code, out = run_mc(ws, capsys)
    assert code == 2, out
    assert "identical" in out["error"].lower()


def test_a_device_on_two_benches_is_named_once_and_a_bench_device_by_bench(
        tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path, "mc: {enabled: true, runs: 5, yield_min: 0.1}\n")
    (ws / "netlist" / "mirror.cir").write_text(UNVARIED_NETLIST,
                                               encoding="utf-8")
    tb = ws / "tb" / "mirror_tb.cir"
    shutil.copy(tb, ws / "tb" / "other_tb.cir")
    shutil.copy(ws / "tb" / "mirror_tb.bounds.json",
                ws / "tb" / "other_tb.bounds.json")
    tb.write_text(tb.read_text().replace(
        "vdd vdd 0", "XRB vdd 0 0 rm1 r_width=1u r_length=9u\nvdd vdd 0"),
        encoding="utf-8")
    monkeypatch.setattr(sim_run, "EDA_BIN", make_fake_eda(tmp_path, passing()))
    code, out = run_mc(ws, capsys)
    assert code != 2, out
    assert sorted(o[0] for o in _named(out)) == ["XRB", "xq1", "xr1", "xr2"]
    assert ("XRB", "rm1", None, "mirror_tb.cir") in _named(out)


def test_unvaried_devices_are_one_row_per_written_instance():
    unit = (".subckt {} a\nXQ a a 0 0 NPN_10p00x10p00 m=2\n"
            "XR a 0 0 rm1 r_width=1u r_length=9u\n.ends\n")
    rows = _unvaried(unit.format("u") + unit.format("v")
                     + "XU1 a u m=4\nXU2 a u\nXV a v\n")
    assert [(r["instance"], r["subckt"]) for r in rows] == [
        ("XQ", "u"), ("XR", "u"), ("XQ", "v"), ("XR", "v")]


def test_a_fixed_mis_r_is_named_beside_a_resistor_the_gate_varies():
    # The gate writes mis_r='agauss(...)' on XR2; that says nothing of XR,
    # whose mis_r is its subckt's own parameter, 0.
    rows = _unvaried(
        ".subckt cell a b mis_r=0\n"
        "XR a b 0 ppolyf_u r_width=2u r_length=9u mis_r={mis_r}\n.ends\n"
        "XU a b cell\nXR2 a b 0 ppolyf_u r_width=2u r_length=9u\n"
        "*.param mis_r='agauss(0,0.01,1)'\n")
    assert [(r["instance"], r["subckt"]) for r in rows] == [("XR", "cell")]


@pytest.mark.parametrize("line, why", [
    ("XR a 0 0 ppolyf_u r_width=2u r_length=9u", None),
    ("XR a 0 0 ppolyf_u r_width=2u r_length=9u mis_r='agauss(0,0.01,1)'",
     None),
    ("XR a 0 0 ppolyf_u r_width=2u r_length=9u mis_r={GAUSS(0, 0.01, 1)}",
     None),
    ("XR a 0 0 ppolyf_u r_width=2u r_length=9u mis_r=0.01", "mis_r=0.01"),
    ("XR a 0 0 ppolyf_u r_width=2u r_length=9u\n+ mis_r={my_agauss}",
     "no random function"),
    (".param mm='agauss(0,0.01,1)' k={2*MM}\n"
     "XR a 0 0 ppolyf_u r_width=2u r_length=9u mis_r={k+1}",
     "varies only if a parameter"),
    (".param mm=0.01 k={mm} mm2='agauss(0,1,1)'\n"
     "XR a 0 0 ppolyf_u r_width=2u r_length=9u mis_r=k", "mis_r=k"),
    (".func f(x) {agauss(0,x,1)}\n"
     "XR a 0 0 ppolyf_u r_width=2u r_length=9u mis_r={f(0.01)}",
     "or function it names is random"),
    ("XR a 0 0 pplus_u w=1u l=1u", "r_length/r_width"),
    ("XR a 0 0 tm9k r_width=1u r_length=9u", "documents no mismatch"),
    ("XQ c b e s npn_10p00x10p00", "carries no mismatch"),
    ("XM d g s b nfet_06v0_nvt w=10u l=1.8u", "carries no mismatch"),
    ("XQ c b e s pnp_10p00x10p00", None),
    ("XM d g s b nfet_03v3 w=1u l=1u", None),
    ("XU a b my_npn_cell", None),
    ("* XR a 0 0 rm1 r_width=1u r_length=9u", None),
])
def test_only_a_device_with_no_random_term_is_named(line, why):
    rows = _unvaried(line + "\n")
    assert len(rows) == (why is not None), rows
    if why:
        assert why in rows[0]["why"] and "subckt" not in rows[0]


def test_unvaried_device_warning_goes_to_review_and_has_a_help_page():
    import cluster_violations
    assert "mc_device_no_mismatch" not in cluster_violations.FIXER_HINTS
    page = (Path(check_mc.__file__).resolve().parents[2] / "skills" / "ade"
            / "reference" / "remediations" / "mc_device_no_mismatch.md")
    assert page.is_file()


def test_unvaried_transistor_list_matches_the_pdk():
    # Every fet, npn and pnp subckt of the PDK file the benches load: named
    # as unvaried exactly when no definition of it draws a mismatch term.
    import re

    import layoutlib
    pdk = layoutlib.pdk_root()
    text = (pdk / "libs.tech" / "ngspice" / "sm141064.spice").read_text(
        encoding="utf-8", errors="replace")
    draws, name = {}, None
    for ln in text.splitlines():
        low = ln.strip().lower()
        if low.startswith(".subckt"):
            name = low.split()[1]
            draws.setdefault(name, False)
        elif low.startswith(".ends"):
            name = None
        elif name and not low.startswith("*") and re.search(
                r"\bmis_\w|sw_stat_mismatch", low):
            draws[name] = True
    models = {m: d for m, d in draws.items() if check_mc._PAR_MODEL_RE.match(m)
              and m not in check_mc.RES_MISMATCH}
    assert len(models) > 15 and set(models.values()) == {True, False}
    for model, varies in models.items():
        assert bool(_unvaried(f"X1 a b c d {model}\n")) == (not varies), model


@pytest.mark.slow
def test_real_mirror_names_unvaried_devices_and_refuses_them_alone(tmp_path):
    # On the real PDK: the mirror pair varies, two ppolyf_u_1k and an npn
    # beside it do not, and the gate's verdict and pass count are what they
    # are without them. With only the two resistors, nothing moves: refused.
    import checklib
    import faults
    import gate as gate_mod

    gates = gate_mod.load_gates(gate_mod.DEFAULT_GATES)
    idle = ("xr1 vdd vss vss ppolyf_u_1k r_width=1e-6 r_length=20e-6\n"
            "xr2 vdd vss vss ppolyf_u_1k r_width=1e-6 r_length=20e-6\n"
            "xq1 vdd vss vss vss npn_10p00x10p00\n")
    reports = []
    for name, extra in (("plain", ""), ("idle", idle)):
        ws = faults.make_scratch_workspace(tmp_path / name, CORPUS_MIRROR,
                                           "ade", "mirror")
        net = ws / "netlist" / "mirror.cir"
        net.write_text(net.read_text().replace(
            ".ends current_mirror", extra + ".ends current_mirror"))
        tb = ws / "tb" / "mirror_tb.cir"
        lib = ".lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' "
        tb.write_text(tb.read_text().replace(lib + "{{CORNER}}\n", "".join(
            f"{lib}{c}\n" for c in ("{{CORNER}}", "res_typical",
                                    "bjt_typical"))))
        report, result = faults.run_gate(ws, "mc", gates, "ade")
        assert result["status"] == "pass", report
        reports.append(report)
    plain, out = reports
    assert _named(plain) == []
    assert [o[0] for o in _named(out)] == ["xr1", "xr2", "xq1"]
    assert (out["hits"], out["samples"]) == (plain["hits"], plain["samples"])

    net.write_text(".subckt current_mirror iref_node iout vdd vss\n"
                   "xr1 iref_node vss vss ppolyf_u_1k r_width=1e-6 "
                   "r_length=2e-6\nxr2 iout vss vss ppolyf_u_1k "
                   "r_width=1e-6 r_length=2e-6\n.ends current_mirror\n")
    with pytest.raises(checklib.CheckError,
                       match=r"identical measures \{'iout_raw'"):
        check_mc.run(["--workspace", str(ws)])
