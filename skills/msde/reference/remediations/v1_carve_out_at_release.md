# v1_carve_out_at_release (release)

A block whose `interface.yaml` is still on version 1 (the legacy blocks in
`boundary.V1_BLOCKS`) may skip `boundary`, `top_erc` and `top_stress` in
day-to-day attestation, so it can keep moving while its interface is
untyped. A release owes every applicable gate, so `check_release.py`
refuses such a block with this finding. Its module is the block name; its
message lists the gates the carve-out skipped.

**What to do:** type the interface. Move `interface.yaml` to `version: 2`
(each signal's `level` and `load`, as `interface_untyped.md` says), then run
`boundary`, `top_erc` and `top_stress` until each passes fresh, then
`release` here.

**Trap:** the carve-out exists so an unmeasured interface can keep
moving, not so it can ship. Never waive this finding, and never add a
block to `V1_BLOCKS` to get it past a release.
