# qor_record_missing (check_harden, release)

A QoR record lacks a part `qor diff` and `qor repro` need. The refs name
each gap: `qor` (no record), `metrics` (no metric has a value),
`versions.librelane`, `versions.yosys` or `versions.openroad` (the tool did
not answer through bin/eda), `versions.pdk` (neither an open_pdks commit
nor a ciel version), `config_sha256` (no config hash). From check_harden the
record is the one this harden writes; from release it is the tile's
recorded harden (`reports/recorded/gate-harden.json`), and a record from
before QoR was kept refuses the release. Routes to `harden`.

**Cheapest fix first:** for a version gap, run the tool through bin/eda
(`eda yosys --version`, `eda openroad -version`) and fix the toolchain it
reports; for `versions.pdk`, check that PDK_ROOT holds the open_pdks
SOURCES file or a ciel install. Then re-run harden, so the record is whole,
and release again.

**Trap:** never write the missing field by hand or copy it from another run:
a record that does not describe its own run cannot be replayed.
