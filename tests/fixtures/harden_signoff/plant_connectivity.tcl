# Plant one connectivity fault in a real ODB (#156, #406). ::env(PLANT_KIND) is
# "undriven" (a net's only driver is disconnected), "unloaded" (its only load
# is, which leaves that input pin on no net) or "lone_inout" (a new INOUT port
# with nothing else on its net). Reads ::env(PLANT_IN), writes ::env(PLANT_OUT),
# prints `PLANTED <net> <the pin cut, or the port>`.
read_db $::env(PLANT_IN)
if {$::env(PLANT_KIND) eq "lone_inout"} {
  set net [odb::dbNet_create [ord::get_db_block] planted_inout]
  set port [odb::dbBTerm_create $net planted_inout]
  $port setIoType INOUT
  puts "PLANTED\tplanted_inout\tplanted_inout"
  write_db $::env(PLANT_OUT)
  exit 0 ;# a top-level `return` is an error to openroad
}
set cut {}
foreach net [lsort -command {apply {{a b} {string compare [$a getName] [$b getName]}}} \
    [[ord::get_db_block] getNets]] {
  if {[$net getSigType] in {POWER GROUND} || [llength [$net getBTerms]]} continue
  set out {}
  set in {}
  foreach iterm [$net getITerms] {
    if {[[[$iterm getInst] getMaster] getType] eq "CORE_ANTENNACELL"} continue
    switch [[$iterm getMTerm] getIoType] {
      OUTPUT {lappend out $iterm}
      INPUT {lappend in $iterm}
    }
  }
  if {[llength $out] != 1 || [llength $in] != 1} continue
  set cut [expr {$::env(PLANT_KIND) eq "undriven" ? $out : $in}]
  set pin [lindex $cut 0]
  puts "PLANTED\t[$net getName]\t[[$pin getInst] getName]/[[$pin getMTerm] getName]"
  break
}
if {![llength $cut]} {error "no net with one driver and one load to cut"}
[lindex $cut 0] disconnect
write_db $::env(PLANT_OUT)
