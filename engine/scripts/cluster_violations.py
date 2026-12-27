"""cluster_violations.py - group open findings for fixer dispatch.

Ported from /hwde's scripts/cluster_violations.py, domain swapped (docs/
design.md 1.3): "the clustering key becomes file, module and finding kind" -
a PCB finding sits at a board (x, y) and clusters by spatial radius; a
chip-flow finding sits in a text artifact (an RTL file, a SPICE netlist, a
spec.yaml requirement) with no geometry, so clustering groups by the triple
(file, module, kind) directly - no spatial union-find, no bbox/region.

CLI: --input report.json  (any report with a `violations` list)
     [--out clusters.json]
Exit: 0 no clusters, 1 clusters present (work to do), 2 error.

Cluster schema:
    {"id", "file", "module", "kinds"[], "checks"[], "severity", "count",
     "fixer": "<domain>", "violations": [ ...the raw findings... ]}
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import checklib  # noqa: E402

SCRIPT = "cluster_violations"
SEV_RANK = {"error": 2, "warning": 1, "info": 0}

# The fixer domains fix_dispatch.py defines (kept in sync by
# tests/test_fix_dispatch.py; not imported - fix_dispatch imports this
# module). A finding carrying an explicit "domain" (a reviewer agent
# transcribes one per finding) routes there directly - reviewer kinds are
# free slugs FIXER_HINTS cannot enumerate.
FIXER_DOMAINS = frozenset({
    "rtl", "testbench", "holdout_stimulus", "formal", "synth", "harden",
    "layout", "sizing", "netlist", "review"})

# kind -> the fixer domain best suited to resolve it. Empty at M1 (every
# gate is a stub, so no real finding kind exists yet); each milestone that
# lands a real check_<gate>.py adds its finding kinds here as it learns
# them (docs/design.md 1.5's "planted fault" column is the source for each
# one). A finding without a matching kind falls back to its `check` name,
# then to 'review'.
#
# vde's own kinds land at M5 (docs/design.md, "### M5."): every kind M2/M3's
# check_<gate>.py scripts actually emit (grep checklib.violation( call sites
# under engine/scripts/check_*.py) gets a routing rule here, so the fix loop
# (skills/vde/SKILL.md) dispatches to the right fixer domain without a human
# in the loop for the common case. The judgment calls, spelled out once:
#   - `sim`/`holdout` test FAILURES read as the DESIGN being wrong against a
#     testbench written first, in fresh context, from the spec alone (docs/
#     design.md section 2) - they route to "rtl". A test that never ran
#     (skipped) or a requirement with no test tagged to it is a TESTBENCH
#     gap - "testbench". The one exception: a held-out test that died in
#     its own stimulus code before any assert ran (`holdout_stimulus_fault`,
#     check_holdout.py says exactly when) is the test's fault, not the
#     design's - "holdout_stimulus", a narrower testbench domain that may
#     touch holdout/ stimulus but nothing that judges.
#   - `mutate` scores the testbench, never the design ("a mutate failure
#     goes back to the tb-writer, not the rtl-writer", docs/design.md
#     section 2) - every survivor_* class and the kill-rate rollup route to
#     "testbench".
#   - `formal` property failures are exactly what formal exists to catch
#     that sim cannot ("formal is the answer to tests that pass too
#     easily") - "rtl". A second-engine disagreement or an unreached cover
#     point is a property-writer/property concern, not a design one -
#     "formal" (whose own guidance in fix_dispatch.DOMAINS already says
#     "widen the induction depth or fix the property, never loosen it").
#   - `cover` gaps are what the tests never reached - "testbench", matching
#     "Coverage says what the tests never reached" (docs/design.md
#     section 2).
#   - `synth` findings (latch, unmapped cell, combinational loop, undriven
#     net) are "almost always an RTL defect surfacing late" (fix_dispatch's
#     own synth-domain guidance) - "rtl".
#   - `lint` findings are RTL text defects - "rtl"; an unrecognized
#     verilator rule (a kind this table has never seen) still falls back to
#     "review" by design, same as any other unmapped kind.
#   - `release`'s own `gate_not_ready` is attest.py's coverage refusal, not
#     a design defect - "review" (the human/orchestrator reads which gate
#     is missing and re-enters the right phase; no script fixes this).
#   - `harden`/`timing`/`drc`/`lvs`/`glsim`/`precheck` (M4, docs/design.md
#     "### M4.") all findings on the ALREADY-hardened design (a LibreLane
#     flow step failing outright, a timing corner in violation, a DRC/LVS
#     mismatch, precheck) - "harden", matching fix_dispatch.DOMAINS'
#     existing "harden" guidance (set keys in harden/config.override.json
#     or fix the RTL, then re-run the harden job); never routed straight to "rtl" the way
#     synth's own findings are, because the fix is as often a harden
#     constraint (floorplan, clock period, pin order) as it is the design.
#     glsim's own `test_failed`/`test_skipped` are the one exception -
#     shared with sim/holdout above, since a functional bug that only
#     shows up gate-level is still a design defect ("harden" is silent
#     bystander there, not the domain to route it to).
FIXER_HINTS: dict[str, str] = {
    # lint (engine/scripts/check_lint.py) - verilator rule kinds, plus the
    # rule-less fallbacks the script itself uses.
    "compile_error": "rtl",
    "warning": "rtl",
    "LATCH": "rtl",
    "CASEINCOMPLETE": "rtl",
    "CASEOVERLAP": "rtl",
    "CASEX": "rtl",
    "WIDTH": "rtl",
    "WIDTHEXPAND": "rtl",
    "WIDTHTRUNC": "rtl",
    "UNUSEDSIGNAL": "rtl",
    "UNDRIVEN": "rtl",
    "MULTIDRIVEN": "rtl",
    "BLKSEQ": "rtl",
    "COMBDLY": "rtl",
    "SYNCASYNCNET": "rtl",
    # check_lint's second and third parsers (#91): slang's own kinds are
    # slang_<-W name> (KIND_PREFIX_HINTS below); iverilog's are these two.
    "sim_unsupported": "rtl",
    "sim_compile_error": "rtl",
    # #92a: rtl/lint_allow.yaml is an rtl-domain file (fixer.md).
    "lint_stale_waiver": "rtl",
    "lint_broad_waiver": "rtl",
    "lint_off_comment": "rtl",
    # #92b: sim/synth mismatches from slang's AST of the synthesis view.
    "lint_incomplete_sensitivity": "rtl",
    "lint_initial_block": "rtl",
    "lint_delay": "rtl",
    "lint_x_assign": "rtl",
    # #92c: sim, synthesis and formal views build different ports/flops.
    "lint_ifdef_divergence": "rtl",
    "lint_ifdef_formal_port": "rtl",

    # sim (check_sim.py)
    "test_failed": "rtl",
    "tb_ignores_pad_latency": "testbench",
    "bench_clock_faster_than_spec": "testbench",
    "test_skipped": "testbench",
    "requirement_no_test": "testbench",

    # register maps (#95, regmaplib.py) - lint and sim. The fix is always
    # in the .rdl and a fresh regmap.py run, which the rtl writer owns.
    "regmap_hand_edited": "rtl",
    "regmap_stale": "rtl",
    "regmap_not_generated": "rtl",
    "regmap_missing_rdl": "rtl",
    "regmap_unsupported": "rtl",

    # holdout (check_holdout.py) - "test_skipped" is shared with sim above.
    "holdout_failed": "rtl",
    "holdout_stimulus_fault": "holdout_stimulus",
    "holdout_ignores_pad_latency": "holdout_stimulus",
    "untagged_holdout_test": "testbench",

    # mutate (check_mutate.py) - every mutate_runner.classify() class.
    "kill_rate_below_threshold": "testbench",
    "survivor_reset_removed": "testbench",
    "survivor_output_stuck": "testbench",
    "survivor_condition_inverted": "testbench",
    "survivor_stuck_other": "testbench",
    "survivor_conditional_stuck": "testbench",
    "survivor_other": "testbench",
    # any class whose change reached an output no test checks (#526)
    "survivor_not_detected": "testbench",
    # a mutant whose sim ran past the per-mutant limit (#82d): a test waits
    # unbounded, so the fix is a timeout in tb/
    "timeout_reset_removed": "testbench",
    "timeout_output_stuck": "testbench",
    "timeout_condition_inverted": "testbench",
    "timeout_stuck_other": "testbench",
    "timeout_conditional_stuck": "testbench",
    "timeout_other": "testbench",
    # an owner ruling whose src cites code its mutant is not in (#530):
    # the owner re-judges that mutant - "review".
    "mutant_ruling_wrong_line": "review",

    # formal (check_formal.py)
    # the property-writer reads the counterexample against the spec first;
    # a correct property goes on to rtl via its OPEN note
    "property_failed": "formal",
    "engine_disagreement": "formal",
    "property_undecided": "formal",
    "bounded_not_proven": "formal",
    "cover_not_reached": "formal",
    # spec.yaml's formal.depth unset: the property-writer's to set
    "formal_depth_missing": "formal",
    # an assert nothing ever enables: its assumptions, the property-writer's
    "vacuous_pass": "formal",

    # cover (check_cover.py)
    "line_coverage_below_threshold": "testbench",
    "toggle_coverage_below_threshold": "testbench",
    "line_not_covered": "testbench",
    "toggle_not_covered": "testbench",
    # #80: state machines and condition terms the tests never exercise
    "fsm_coverage_below_threshold": "testbench",
    "expr_coverage_below_threshold": "testbench",
    "fsm_state_not_covered": "testbench",
    "fsm_arc_not_covered": "testbench",
    "expr_not_covered": "testbench",
    # the state machine is written so that no count of a jump exists
    "fsm_arcs_not_seen": "rtl",
    "fsm_not_followed": "rtl",
    # a comment in the design takes lines out of the coverage count
    "coverage_off_comment": "rtl",
    # #80b: a requirement's SV cover point never hit, or not written at all
    "requirement_cover_not_hit": "testbench",
    "requirement_cover_label_missing": "testbench",
    "cover_point_not_hit": "testbench",
    # cover's simdiff (#86): a test whose result differs between Icarus and
    # Verilator hangs on event order - almost always an RTL race (a
    # blocking write read by another always block on the same edge)
    "sim_mismatch": "rtl",

    # reset_indep (check_reset_indep.py, #84): a register the reset never
    # sets is the RTL's to reset. A test that fails on Verilator even at
    # zero init is a bench that leans on one simulator's behaviour.
    "reset_dependent": "rtl",
    "verilator_baseline_failed": "testbench",
    # xprop (check_xprop.py, #84): an output X after reset is the RTL's to
    # reset; an unproven run needs a deeper formal.depth, which the formal
    # fixer owns (as for bounded_not_proven).
    "output_x_after_reset": "rtl",
    "xprop_unproven": "formal",

    # synth (check_synth.py)
    "combinational_loop": "rtl",
    # fpga (check_fpga.py, #96): the RTL's to fix; a clock the board
    # cannot reach is the RTL's to pipeline (or the spec's, a hold-2 edit).
    "fpga_comb_loop": "rtl",
    "fpga_latch": "rtl",
    "fpga_place_route_failed": "rtl",
    "fpga_fmax_below_clock": "rtl",
    # #378: the ice40 netlist against the RTL - a synthesis bug, an edited
    # netlist, or a proof out of budget, each a person's look first.
    "fpga_netlist_not_equal": "review",
    "fpga_equiv_unproven": "review",
    # cdc: the RTL's to fix. A waiver is the person's, never a fixer's.
    "cdc_unsynchronized": "rtl",
    "cdc_multibit_unsafe": "rtl",
    "cdc_reconvergence": "rtl",
    "cdc_handshake_unsafe": "rtl",
    "cdc_comb_before_sync": "rtl",
    "cdc_async_reset_crossing": "rtl",
    "cdc_glitchy_clock_gate": "rtl",
    "cdc_glitchy_clock_mux": "rtl",
    "cdc_clock_unknown": "rtl",
    "cdc_clock_undeclared": "rtl",
    "cdc_port_no_domain": "rtl",
    "cdc_waiver_unused": "rtl",
    "cdc_crosscheck_mismatch": "review",
    "cdc_wrapper_unchecked": "review",
    "rdc_unsynced_release": "rtl",
    "rdc_comb_reset": "rtl",
    "rdc_nonreset_drives_reset": "rtl",
    "reset_less_to_reset_path": "rtl",
    "no_driver": "rtl",
    "unmapped_cell": "rtl",
    "cell_not_in_liberty": "rtl",
    "doc_cell_not_in_netlist": "review",
    "must_keep_removed": "rtl",
    "latch": "rtl",

    # release (check_release.py, via attest.py build())
    "gate_not_ready": "review",

    # harden (check_harden.py)
    "flow_step_failed": "harden",
    "harden_missing_artifact": "harden",
    "power_over_budget": "harden",
    "net_undriven": "harden",
    "net_unloaded": "harden",
    "pin_unconnected": "harden",
    "sdc_lint": "harden",
    "floating_metric_not_final": "harden",
    "must_keep_removed_after_harden": "harden",
    # a macro with no liberty view for some corner (#550): its spec entry
    "macro_lib_missing": "review",

    # qor (qor.py, #65)
    "qor_regression": "harden",
    "qor_metric_missing": "harden",
    "qor_not_reproducible": "harden",
    # check_harden / check_release (#556): re-run harden to record it
    "qor_record_missing": "harden",
    "qor_baseline_missing": "harden",

    # timing (check_timing.py) - clock_unconstrained is the one timing kind
    # that does NOT route to "harden": an INF slack means the SDC's clock
    # reaches no path, which traces to spec.yaml's clock.domains/tt_pins
    # mapping, not anything a harden override or the RTL can fix - "review"
    # (the spec-writer's), same as any other spec-owned finding.
    "setup_violation": "harden",
    "hold_violation": "harden",
    "slew_or_cap_or_fanout_violation": "harden",
    "clock_unconstrained": "review",
    # check_setup / signoff check types (#70, #72): an unclocked register,
    # an unconstrained endpoint or a dead generated clock is the design
    # SDC's (harden/constraints.sdc, harden's); a clock gate's enable
    # timing likewise. A clock period or phase under the liberty's min
    # period / min pulse width is the spec's clock, so "review".
    # combinational_loop already routes to rtl (lint's kind, above).
    "unclocked_register": "harden",
    "unconstrained_endpoint": "harden",
    "generated_clock_unreachable": "harden",
    "check_setup": "harden",
    "clock_gating_violation": "harden",
    "min_pulse_width_violation": "review",
    "min_period_violation": "review",
    # recovery / removal (#195): an async reset's release too close to the
    # clock edge. The fix is a reset synchroniser in the RTL (the same story
    # as cdc's rdc_unsynced_release), not a harden setting - "rtl".
    "recovery_violation": "rtl",
    "removal_violation": "rtl",
    # an async reset pin with no constrained path at all (#555): no
    # synchroniser re-times it - the same RTL fix; the other cure, an
    # input delay on a reset already synchronous at the pin, is the rare one.
    "async_release_untimed": "rtl",
    # clock uncertainty against spec.yaml's clock.jitter (#73): the SDC's
    # uncertainty is harden's (CLOCK_UNCERTAINTY_CONSTRAINT in its
    # override); a budget on a clock no SDC makes, or citing evidence that
    # is not there, is the spec's - "review".
    "clock_uncertainty_below_budget": "harden",
    "clock_jitter_unknown_clock": "review",
    "clock_jitter_source_missing": "review",
    # a budget under its own source's figure, or a source with no figure
    # (#535): the spec's budget or its evidence - "review".
    "clock_jitter_below_source": "review",
    "clock_jitter_source_unreadable": "review",
    # per-clock slack floors (#497): a clock under its floor is harden's
    # to close; a floor on a clock no SDC makes, or that times no path,
    # is the spec's - "review".
    "clock_slack_below": "harden",
    "clock_slack_unknown_clock": "review",
    "clock_slack_no_path": "review",

    # drc (check_drc.py)
    "magic_drc_violation": "harden",
    "klayout_drc_violation": "harden",

    # lvs (check_lvs.py)
    "netlist_mismatch": "harden",

    # lec (check_lec.py): a netlist that differs is harden's to redo; what the
    # proof could not decide is not a fixer's to argue with.
    "lec_not_equivalent": "harden",
    "lec_unproven": "review",
    "lec_unmodelled_cell": "review",
    "lec_engines_disagree": "review",

    # precheck (check_precheck.py) - glsim's own kinds (test_failed/
    # test_skipped) are shared with sim/holdout above.
    "precheck_failed": "harden",

    # ---- /ade (M8/M9; skills/ade/SKILL.md's fix loop). The judgment calls:
    #   - netlist_lint findings are the netlist's own text (a model the PDK
    #     lacks, a declared device missing, a floating node) - "netlist".
    #   - a sim_tt/sim_pvt/mc bound miss reads as the DESIGN being wrong
    #     against a bench written first from the spec (the same call sim's
    #     test_failed makes for vde) - "sizing", whose guidance lets the
    #     fixer move to the netlist when sizing alone cannot close it.
    #   - bench_strength scores the BENCH, never the design - every survivor
    #     class routes to "testbench" (the bench-writer), exactly as mutate's
    #     survivors do.
    #   - drc/lvs/pex_sim are judgments on the generated layout - "layout"
    #     (the layout-fixer edits layout/gen_<block>.py, never the GDS). DRC
    #     kinds are klayout rule names (M1.2a, DF.14_LV, metal1_OFFGRID, ...)
    #     no table can enumerate; CHECK_HINTS below routes them by gate.
    #   - spec_lint kinds stay unmapped ("review") on purpose: the spec-writer
    #     fixes those inside the spec/full-run recipes, same as vde's
    #     requirement_no_check.

    # netlist_lint (check_netlist_lint.py); its dry run's sim_engine_error_*
    # kinds route through KIND_PREFIX_HINTS below.
    "model_not_in_pdk": "netlist",
    "declared_device_missing": "netlist",
    "floating_node": "netlist",

    # sim_tt / sim_pvt (simlib.compare_bounds) and mc (check_mc.py)
    "sim_bound_fail": "sizing",
    "sim_measure_missing": "testbench",
    # a bench that hard-codes res_typical/mimcap_typical under a passive sweep
    "passive_corner_unselected": "testbench",
    # a bench none of whose bounds is scored at any corner the run sweeps
    "sim_bench_not_run": "testbench",
    # a bound scoped only to corners sim_pvt's sweep never runs
    "sim_bound_not_swept": "testbench",
    # a step bench's own "did not settle within the window" verdict: the
    # window is already sized from the expected settling, so the block is
    # slower than its design equations said - sizing, not a wider window
    "sim_not_settled": "sizing",
    "yield_below_spec": "sizing",
    # a sigma_max over spec is a matched pair too small (its remediation
    # says sizing; #386 hands the fixer the mismatch ranking)
    "sigma_above_spec": "sizing",
    "yield_all_failed": "sizing",
    # a `par` written on an instance that is not its multiplier
    "mc_par_mismatch": "netlist",
    # mc_device_no_mismatch (a warning) stays unmapped ("review"): the PDK
    # has no term for that device, so accept it or pick another model
    # yield_unscored stays unmapped ("review"): only samples cut off at the
    # time limit hold the yield down, so there is no design file to fix

    # bench_strength (check_bench_strength.py, netlistlib.device_mutants)
    "survivor_size_doubled": "testbench",
    "survivor_connection_removed": "testbench",
    "survivor_type_flipped": "testbench",
    "survivor_bias_halved": "testbench",
    # a capacitor's two mutants (a compensation cap halved or removed)
    "survivor_cap_halved": "testbench",
    "survivor_cap_removed": "testbench",
    # a behavioural B source's two mutants; survivor_output_stuck is the
    # same key as mutate's class above, and routes the same way
    "survivor_gain_halved": "testbench",
    # device_not_mutated / device_undeclared stay unmapped ("review"): the
    # fix is a spec scope call or an engine gap, not one fixer's file

    # drc's size corners (layout_gen.sizing_corners): the generator draws the
    # whole range, or sizing.yaml's bound is narrowed to what it can draw
    "sizing_corner_not_drawable": "layout",
    "sizing_corner_not_tried": "layout",

    # lvs (check_analog_lvs.py) and pex_sim (check_pex_sim.py) - a pex
    # bench that never printed a value is the bench-writer's, not the layout's
    "lvs_mismatch": "layout",
    # lvs_extractors_disagree stays unmapped ("review"): netgen and klayout
    # read the same GDS differently, an extraction question before it is
    # the generator's; pex_extractors_disagree likewise (magic and kpex
    # read the same GDS's capacitance differently)
    # magic against a field solve: the same question, so not CHECK_HINTS'
    # layout-fixer, who cannot make an extractor read a layout right
    "pex_field_reference_disagree": "review",
    # one GDS, two extractions: the extractor, not the layout
    "pex_not_repeatable": "review",
    # drc or lvs has no fresh pass on this layout: run them, no file to edit
    "pex_without_signoff": "review",
    "measure_out_of_bounds": "layout",
    "measure_missing": "testbench",
    "pex_bench_not_corner_aware": "testbench",
    # the spec asks for too little, so its author's, not the layout's
    "pex_rc_knobs_without_corners": "review",
    # a measure that moves when the bench's step is halved (#707), and a
    # step the gate cannot halve: the bench's tran line is what to fix
    "tran_step_unconverged": "testbench",
    "pex_step_unresolved": "testbench",
    # cosim's corner runs (check_cosim.py): the bench did not apply the
    # setup it was given. cosim_corner_no_result stays unmapped ("review"):
    # a build, a timeout or an extraction with no netlist are different fixes
    "cosim_corner_not_applied": "testbench",
    # a tb/ module named like one of the engine's: rename the bench's file
    "bench_shadows_engine": "testbench",
    # cosim's model comparison: the declaration or its bench is what is
    # short. model_off_cell stays unmapped ("review"): the model or the cell
    # may be the wrong one; so does model_check_no_result
    "model_not_compared": "testbench",
    "model_port_unchecked": "testbench",
    "model_measure_loose": "testbench",
}

# Kinds built at run time from a prefix (simlib.engine_error_violations:
# `sim_engine_error_<pattern>`, one per ngspice failure signature) - a
# convergence failure, an unknown subckt or node is the netlist's (or the
# bench's instantiation of it) to fix, never a bound to widen.
KIND_PREFIX_HINTS: tuple[tuple[str, str], ...] = (
    ("sim_engine_error_", "netlist"),
    ("slang_", "rtl"),
)

# Last resort before 'review', keyed by the finding's own `check` (the gate's
# tool name): a gate whose kinds are an open set (klayout DRC rule names)
# still routes to the one domain that can fix anything it reports.
CHECK_HINTS: dict[str, str] = {
    "analog_drc": "layout",
    "analog_lvs": "layout",
    # erc (#122): a bulk tie, a floating gate or an overvoltage is fixed in
    # the generator (or the netlist it must match, which lvs then checks)
    "analog_erc": "layout",
    # top_erc (#111): reported on the assembled top, routed like top_lvs
    "top_erc": "harden",
    # top_stress (#329): a standard cell of the assembled top, like top_erc
    "top_stress": "harden",
    # layout_match (#118): a row drawn in the wrong pattern is the generator's
    "layout_match": "layout",
    "pex_sim": "layout",
    # em_ir (#120): a narrow wire, too few cuts or a long rail is the
    # generator's; a missing operating-point bench is a refusal, not a kind
    "analog_em_ir": "layout",
}


def fixer_for(kind: str | None, checks=()) -> str:
    """The fixer domain for one kind: FIXER_HINTS, then a KIND_PREFIX_HINTS
    prefix, then CHECK_HINTS when every finding shares one check, else
    'review'."""
    if kind in FIXER_HINTS:
        return FIXER_HINTS[kind]
    for prefix, domain in KIND_PREFIX_HINTS:
        if kind and kind.startswith(prefix):
            return domain
    checks = {c for c in checks if c}
    if len(checks) == 1:
        return CHECK_HINTS.get(checks.pop(), "review")
    return "review"


def _uf_find(parent, i):
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def kind_of(v: dict) -> str | None:
    """A finding's dispatch kind: explicit `kind`, else its `check` name."""
    return v.get("kind") or v.get("check")


def cluster(violations: list[dict], *_ignored) -> list[dict]:
    """Group by (file, module, kind) - the whole clustering key (docs/
    design.md 1.3) - except that a finding carrying a failure `signature`
    (check_sim's test_failed, #93: the assert's file:line and its message
    with numbers masked) groups by (file, signature, kind) instead, so one
    assert failing in several tests is one cluster, its `module` the one
    test they share or None. Extra positional args (radius) are accepted
    and ignored so callers written against the PCB-era spatial signature
    still work."""
    by_key: dict[tuple, list] = {}
    for v in violations:
        sig = v.get("signature")
        key = ((v.get("file"), None, kind_of(v), sig) if sig
               else (v.get("file"), v.get("module"), kind_of(v), None))
        by_key.setdefault(key, []).append(v)
    clusters: list[dict] = []
    for (file, module, kind, sig), group in by_key.items():
        if sig:
            mods = {g.get("module") for g in group}
            module = mods.pop() if len(mods) == 1 else None
        sev = max((g.get("severity", "info") for g in group),
                  key=lambda s: SEV_RANK.get(s, 0))
        kinds = sorted({k for g in group if (k := kind_of(g))})
        checks = sorted({c for g in group
                         if (c := g.get("source") or g.get("check"))})
        # explicit per-finding domain wins when the group agrees on exactly
        # one valid name; else the kind-keyed hint table
        doms = {d for g in group if (d := g.get("domain")) in FIXER_DOMAINS}
        fixer = doms.pop() if len(doms) == 1 else fixer_for(
            kind, (g.get("check") for g in group))
        clusters.append({
            "file": file, "module": module, "kinds": kinds, "checks": checks,
            "severity": sev, "count": len(group), "fixer": fixer,
            "violations": group,
        })
        if sig:
            clusters[-1]["signature"] = sig
    clusters.sort(key=lambda c: (-SEV_RANK.get(c["severity"], 0), -c["count"]))
    for i, c in enumerate(clusters):
        c["id"] = i
    return clusters


def load_violations(path) -> list[dict]:
    data = checklib.load_json(path, "input report")
    if isinstance(data, list):
        return data
    return data.get("violations", [])


def run(argv=None):
    ap = argparse.ArgumentParser(
        description="Cluster open findings by (file, module, kind).")
    ap.add_argument("--input", required=True,
                    help="a check_<gate>.py report or any report with "
                         "a violations list")
    ap.add_argument("--out", help="write JSON here instead of stdout")
    args = ap.parse_args(argv)

    violations = load_violations(args.input)
    clusters = cluster(violations)
    by_sev: dict[str, int] = {}
    for c in clusters:
        by_sev[c["severity"]] = by_sev.get(c["severity"], 0) + 1
    payload = {
        "script": SCRIPT,
        "status": "violations" if clusters else "pass",
        "counts": {"clusters": len(clusters), "violations": len(violations),
                   "by_severity": by_sev},
        "clusters": clusters,
    }
    return payload, args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
