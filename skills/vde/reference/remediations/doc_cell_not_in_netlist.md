# doc_cell_not_in_netlist (synth, warning)

spec/spec.md, or the text of a spec.yaml requirement, names a standard
cell (the full liberty name, or the short form after `__` such as
`dffq_1`) that the synthesized netlist never instantiates and no spec.yaml
`macros` entry lists. The finding names the file, the line and the cell.
The text describes a design that is no longer there: a stage written up
as `dffq_1` after the RTL moved to `dffrnq_2`. It is a warning, so the
synth gate still passes; it routes to `review`, because only a reader can
say whether the text or the design is the one that is wrong.

**Fix:** if the design is right, change the text to the cell the netlist
uses now (the synth report's `cells` histogram lists them). If the text is
right, the RTL lost a cell it was meant to keep: instantiate it and list
its instance in `must_keep` so synth cannot optimise it away.

Cells that only layout adds (fill, endcap, antenna, tie, clock-tree
buffers and inverters, hold-fix delays) are never looked for, and a bare
short name with no drive strength (`hold`, `antenna`) counts only in its
full form, since it is an English word as often as a cell.
