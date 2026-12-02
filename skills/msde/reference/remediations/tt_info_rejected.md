# tt_info_rejected

Tiny Tapeout's own `ProjectInfo` (tt-support-tools, vendored under
`engine/reference/tt/tt-support-tools/`) refuses the staged `info.yaml`, so
TT's docs check (`tt_tool.py --check-docs`) and its GDS workflow would fail on
it (`engine/lib/ttship.py`, #645). The message gives TT's own error: a key it
needs is missing or wrong (yaml_version 6, title, author, description, tiles,
language, a `tt_um_` top_module, source_files, an integer clock_hz, all 24
ui/uo/uio pinout entries), or a listed source file is not in `src/`.

Re-run release: staging writes yaml_version, description, language,
source_files and a blank entry for each unused pin itself. Put what staging
doesn't write (title, tiles, top_module) in harden's `info.yaml`, give the
tile a `description:` in `spec/spec.yaml`, and if the design runs slower than
its timing constraint, set `clock.operating_hz` there so clock_hz is its real
clock. Never edit the staged file or the vendored ProjectInfo to get past it.
