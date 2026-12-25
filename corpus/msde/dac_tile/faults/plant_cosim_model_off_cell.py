"""Fault: the cosim bench's ideal model has an output resistance some 30 %
above its cell's (#107). Every code still settles to the right level, so the
bench's own bounds pass; only comparing the model with the cell shows it."""
from pathlib import Path

LADDER = ".param ru=5k "


def plant(ws: Path) -> None:
    path = ws / "tb" / "dac_tile_ideal.sp"
    text = path.read_text(encoding="utf-8")
    if LADDER not in text:
        raise RuntimeError("plant_cosim_model_off_cell.py: the model's ladder "
                           "resistor is not where it was")
    path.write_text(text.replace(LADDER, ".param ru=7.2k "),
                    encoding="utf-8")
