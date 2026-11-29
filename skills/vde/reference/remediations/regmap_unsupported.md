# regmap_unsupported (regmap)

`engine/scripts/regmap.py` refused the .rdl: it does not compile, or it
uses something chip-flow's register template does not have. Routes to
`rtl`.

The template (engine/lib/regmaplib.py) takes one flat `addrmap` of
registers of one width (8, 16 or 32 bits), aligned to that width, on a
simple bus (`addr`, `wdata`, `wr_en`, `rdata`), with fields that are rw,
wo, ro (driven by hardware), const, or w1c (set by hardware, cleared by
writing 1). The message names what was refused.

**Fix:** reshape the .rdl to fit (flatten regfiles, give every register
the same `regwidth`, align offsets). Behaviour the template cannot express
(read-to-clear, counters, external registers) goes in hand-written RTL
beside the generated block.
