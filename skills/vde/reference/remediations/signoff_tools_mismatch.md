# signoff_tools_mismatch (release)

Each layout gate (the ones that run klayout, magic or netgen) records the
versions it ran on in its state.json record (`tools`, #517), and a tile
releases only when those are what the release toolchain's
`bin/eda klayout -v`, `magic --version` and `netgen` report. The message
names the gate, the tool and both versions, or says the record holds none
(a gate recorded before #517). The recorded versions go into
`release/manifest.json`'s versions and the attested `tt_submission` as
`signoff_tools`.

**Cheapest fix first:** re-run the named gate (and the gates after it that
read its outputs) on the toolchain you release on, then release again.

**Trap:** a newer klayout, magic or netgen can change a DRC deck's verdict
or an extraction; the gate's pass on the old tool says nothing about the
new one. Never edit the recorded `tools` to match; re-run the gate.
