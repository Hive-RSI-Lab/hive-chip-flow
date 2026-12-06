# macro_lib_missing (harden)

A `macros` entry in `spec/spec.yaml` has pins wired to digital nets (its
`pins` map) and its `files` give no liberty view (`lib_<corner>`) for one or
more STA corners: `tt_025C_3v30`, `ss_125C_3v00`, `ff_n40C_3v60`. The
finding names the macro and the corners. No harden ran: LibreLane gets only
the libs a macro lists, so a corner without one sees the macro's pins as
ideal ports, and the paths through them would be signed off untimed.

**Fix:** add a `lib_<corner>` file for every corner to the macro's `files`,
named relative to the workspace (`lib_ss_125C_3v00: macros/sram__ss.lib`).
For a PDK macro such as an SRAM, use the PDK's own liberty for that PVT. A
macro of your own needs its timing characterised per corner.

**Trap:** do not copy one corner's lib to the others' names: a typical lib
at the slow corner hides the setup paths that corner exists to check. A
macro whose only signal pins are `ua` pads owes no lib and is not refused.
