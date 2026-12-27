"""plant_pex_via_chain_knob_alone.py - ade/mirror `pex_sim` fault: the via chain
of plant_pex_via_chain_fails_at_hrhc.py with `pex_rc_knobs: [r_high]` and no
`pex_rc_corners`. Every bench the spec asks for passes its 500 MHz floor (ss
509.0 MHz, r_high at ss 505.5), and the PDK's hrhc corner, which nothing asks
for, is 498.0. The spec is the fault: a knob that scales R says nothing about
vias, so the gate refuses it before any bench runs.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "plant_pex_via_chain_fails_at_hrhc",
    Path(__file__).with_name("plant_pex_via_chain_fails_at_hrhc.py"))
_chain = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_chain)

ASK = "pex_rc_corners: all\n"


def plant(ws) -> None:
    _chain.plant(ws)
    spec = Path(ws) / "spec" / "spec.yaml"
    text = spec.read_text(encoding="utf-8")
    if text.count(ASK) != 1:
        raise RuntimeError(f"{spec}: expected one {ASK.strip()!r} line from "
                           "plant_pex_via_chain_fails_at_hrhc.py")
    spec.write_text(text.replace(ASK, ""), encoding="utf-8")
