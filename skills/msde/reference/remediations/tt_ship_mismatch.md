# tt_ship_mismatch

A workflow in the submission tree ships something other than the GDS the top
gates signed off (`engine/lib/ttship.py`): a re-harden with another LibreLane,
PDK or tt-support-tools, or a `custom_gds` step whose GDS or LEF sha256 is not
the run's. The message names the workflow and the file.

Fix the workflow, using the staged one as the pattern, and re-run release. If
`gds/` or `lef/` is what moved, re-stage it from the signed-off run. Never
change the check.

`tt_gds_mismatch` naming a file under the workspace's own `gds/` or `tt/`
(not the staged repo) is a GDS the block committed itself whose top cell is
the signed-off top but whose bytes are an older harden's (#548). Copy the
signed-off run's GDS over it, or delete it if nothing reads it.
