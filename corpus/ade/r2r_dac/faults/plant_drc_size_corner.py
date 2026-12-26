"""plant_drc_size_corner.py - ade/r2r_dac `drc` fault: a generator that
cannot draw a size its own bounds allow. sizing.yaml lets r_length go up to
20 um; the planted check refuses a leg over 15 um. The block's own 10 um
still draws and is still DRC clean, so only the draw at the bound finds it.
"""
from __future__ import annotations

from pathlib import Path

OLD = '    _draw_fet, draw_res = layoutlib.gf180_cells()\n'
NEW = (
    '    if R_LENGTH > 15.0:\n'
    '        raise layoutlib.LayoutError(\n'
    '            f"no room for a {R_LENGTH} um leg, 15 um at most")\n'
) + OLD


def plant(ws) -> None:
    gen_path = Path(ws) / "layout" / "gen_r2r_dac.py"
    text = gen_path.read_text(encoding="utf-8")
    if text.count(OLD) != 1:
        raise RuntimeError(
            f"{gen_path}: resistor()'s first line not found as expected - "
            "gen_r2r_dac.py's own source shape changed")
    gen_path.write_text(text.replace(OLD, NEW), encoding="utf-8")
