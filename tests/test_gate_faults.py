"""Every gate in engine/reference/gates.yaml has a planted fault in some
corpus rung's faults/manifest.yaml for its skill, and every manifest entry
names a real gate of that skill (docs/design.md 1.5's third column: the
fault each gate must catch), and every finding kind in
check_timing.SIGNOFF_KINDS is expected by a timing-gate fault (#534). Reads
YAML only, so it runs in tests/check.sh.

UNPLANTED lists the gates that have no planted fault yet, each with why. A
gate drops off it when a rung plants its fault; the GOALS.md goal "Plant a
fault for every gate" is done when it is empty."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
GATES = REPO / "engine" / "reference" / "gates.yaml"
CORPUS = REPO / "corpus"
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import check_timing  # noqa: E402

UNPLANTED: dict[tuple[str, str], str] = {}

# #534: the timing gate's signoff finding kinds (check_timing.SIGNOFF_KINDS)
# with no planted fault expecting them yet, each with why. A kind drops off
# when a manifest entry on the timing gate expects it.
TIMING_GATES = {"timing"}
UNPLANTED_KINDS: dict[str, str] = {
    "min_pulse_width_violation":
        "not planted yet: needs a clock whose high or low time is below a "
        "flop's liberty min_pulse_width at a signoff corner",
    "min_period_violation":
        "not planted yet: needs a clock period below a cell's liberty "
        "min_period while setup still closes",
    "clock_gating_violation":
        "not planted yet: no corpus rung has a clock gate for an enable "
        "to arrive late or early at",
    "removal_violation":
        "a removal miss stops harden at its own hold checker before the "
        "timing gate runs, so a plant fails harden, not timing",
}


def _gates() -> dict[str, set[str]]:
    data = yaml.safe_load(GATES.read_text(encoding="utf-8"))
    return {skill: set(rows) for skill, rows in data["gates"].items()}


def _planted() -> dict[str, dict[str, list[str]]]:
    """skill -> gate -> the manifest entries (rung/name) that plant it."""
    out: dict[str, dict[str, list[str]]] = {}
    for manifest in sorted(CORPUS.glob("*/*/faults/manifest.yaml")):
        skill, rung = manifest.parts[-4], manifest.parts[-3]
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        for fault in data["faults"]:
            out.setdefault(skill, {}).setdefault(fault["gate"], []).append(
                f"{rung}/{fault['name']}")
    return out


def test_corpus_has_manifests_for_every_skill():
    assert set(_planted()) == set(_gates()), \
        "a skill in gates.yaml has no corpus manifest - did the corpus move?"


def test_every_manifest_gate_is_a_real_gate_of_its_skill():
    gates = _gates()
    bad = [f"{skill}: {gate} ({', '.join(where)})"
           for skill, by_gate in _planted().items()
           for gate, where in sorted(by_gate.items())
           if gate not in gates.get(skill, set())]
    assert not bad, f"manifest entries name no gates.yaml gate: {bad}"


def test_every_gate_has_a_planted_fault():
    planted = _planted()
    missing = sorted((skill, gate) for skill, rows in _gates().items()
                     for gate in rows
                     if gate not in planted.get(skill, {})
                     and (skill, gate) not in UNPLANTED)
    assert not missing, \
        f"gates with no planted fault in any corpus manifest: {missing}"


def test_unplanted_lists_only_gates_still_unplanted():
    """An UNPLANTED entry whose gate now has a fault (or no longer exists)
    is stale: drop it, so the list stays the goal's honest to-do."""
    planted, gates = _planted(), _gates()
    stale = sorted(key for key in UNPLANTED
                   if key[1] in planted.get(key[0], {})
                   or key[1] not in gates.get(key[0], set()))
    assert not stale, f"UNPLANTED entries to drop: {stale}"


def _expected_timing_kinds(corpus: Path) -> dict[str, list[str]]:
    """expect.kind -> the timing-gate manifest entries (rung/name) that
    expect it."""
    out: dict[str, list[str]] = {}
    for manifest in sorted(corpus.glob("*/*/faults/manifest.yaml")):
        rung = manifest.parts[-3]
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        for fault in data["faults"]:
            kind = (fault.get("expect") or {}).get("kind")
            if fault["gate"] in TIMING_GATES and kind:
                out.setdefault(kind, []).append(f"{rung}/{fault['name']}")
    return out


def _unplanted_signoff_kinds(corpus: Path) -> list[str]:
    planted = _expected_timing_kinds(corpus)
    return sorted(k for k in set(check_timing.SIGNOFF_KINDS.values())
                  if k not in planted and k not in UNPLANTED_KINDS)


def _stale_unplanted_kinds(corpus: Path) -> list[str]:
    planted = _expected_timing_kinds(corpus)
    kinds = set(check_timing.SIGNOFF_KINDS.values())
    return sorted(k for k in UNPLANTED_KINDS
                  if k in planted or k not in kinds)


def test_every_timing_signoff_kind_has_a_planted_fault():
    missing = _unplanted_signoff_kinds(CORPUS)
    assert not missing, ("check_timing.SIGNOFF_KINDS kinds no timing-gate "
                         f"corpus fault expects: {missing}")


def test_unplanted_kinds_lists_only_kinds_still_unplanted():
    """An UNPLANTED_KINDS entry that a fault now expects (or that is no
    longer a signoff kind) is stale: drop it."""
    stale = _stale_unplanted_kinds(CORPUS)
    assert not stale, f"UNPLANTED_KINDS entries to drop: {stale}"


def _corpus_copy(tmp_path: Path) -> Path:
    """only the manifests: the helpers read nothing else"""
    copy = tmp_path / "corpus"
    for manifest in CORPUS.glob("*/*/faults/manifest.yaml"):
        dest = copy / manifest.relative_to(CORPUS)
        dest.parent.mkdir(parents=True)
        shutil.copy(manifest, dest)
    return copy


def _edit_counter8(corpus: Path, edit) -> None:
    path = corpus / "vde" / "counter8" / "faults" / "manifest.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["faults"] = edit(data["faults"])
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_removing_the_recovery_fault_fails_naming_its_kind(tmp_path):
    corpus = _corpus_copy(tmp_path)
    assert _unplanted_signoff_kinds(corpus) == []
    _edit_counter8(corpus, lambda faults: [
        f for f in faults
        if f["name"] != "timing_reset_release_unsynchronised"])
    assert _unplanted_signoff_kinds(corpus) == ["recovery_violation"]


def test_planting_an_exempted_kind_makes_its_entry_stale(tmp_path):
    corpus = _corpus_copy(tmp_path)
    assert _stale_unplanted_kinds(corpus) == []
    _edit_counter8(corpus, lambda faults: faults + [{
        "name": "timing_reset_removal", "gate": "timing",
        "plant": "plant_timing_recovery.py",
        "expect": {"status": "fail", "kind": "removal_violation"}}])
    assert _stale_unplanted_kinds(corpus) == ["removal_violation"]
