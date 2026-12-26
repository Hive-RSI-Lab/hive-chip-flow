# Every signal net of a final ODB with no driver or no load, and every instance
# input pin on no net, read-only, for check_harden's connectivity check (#156,
# #406). ::env(CONNECTIVITY_ODB) is the database. One tab-separated row each,
# then an end row that a reader needs before it trusts the list:
#   CONN_NET <net> <drivers> <loads> <input ports, comma-separated>
#   CONN_LONE <net> <the one INOUT port or instance pin on it>
#   CONN_PIN <instance>/<pin>
#   CONN_END <signal nets read>
# Driver: an instance OUTPUT or INOUT pin, or a block INPUT or INOUT port.
# Load: an instance INPUT or INOUT pin, or a block OUTPUT or INOUT port. An
# antenna diode is on the net for the router, so it is neither. An INOUT counts
# as both, so a net it is alone on has one of each and gets a CONN_LONE row.
# A supply pin is not a CONN_PIN: LVS and the power grid check own those.
read_db $::env(CONNECTIVITY_ODB)
set seen 0
foreach net [[ord::get_db_block] getNets] {
  if {[$net getSigType] in {POWER GROUND}} continue
  incr seen
  set drivers 0
  set loads 0
  set inputs {}
  set terms 0
  set inout {}
  foreach iterm [$net getITerms] {
    if {[[[$iterm getInst] getMaster] getType] eq "CORE_ANTENNACELL"} continue
    set dir [[$iterm getMTerm] getIoType]
    if {$dir in {OUTPUT INOUT}} {incr drivers}
    if {$dir in {INPUT INOUT}} {incr loads}
    incr terms
    if {$dir eq "INOUT"} {
      set inout "[[$iterm getInst] getName]/[[$iterm getMTerm] getName]"
    }
  }
  foreach bterm [$net getBTerms] {
    set dir [$bterm getIoType]
    if {$dir in {INPUT INOUT}} {incr drivers}
    if {$dir in {OUTPUT INOUT}} {incr loads}
    if {$dir eq "INPUT"} {lappend inputs [$bterm getName]}
    incr terms
    if {$dir eq "INOUT"} {set inout [$bterm getName]}
  }
  if {$drivers == 0 || $loads == 0} {
    puts [join [list CONN_NET [$net getName] $drivers $loads [join $inputs ,]] "\t"]
  }
  if {$terms == 1 && $inout ne ""} {
    puts [join [list CONN_LONE [$net getName] $inout] "\t"]
  }
}
foreach inst [[ord::get_db_block] getInsts] {
  if {[[$inst getMaster] getType] eq "CORE_ANTENNACELL"} continue
  foreach iterm [$inst getITerms] {
    set mterm [$iterm getMTerm]
    if {[$mterm getIoType] ne "INPUT"} continue
    if {[$mterm getSigType] in {POWER GROUND}} continue
    if {[$iterm getNet] eq "NULL"} {
      puts [join [list CONN_PIN "[$inst getName]/[$mterm getName]"] "\t"]
    }
  }
}
puts [join [list CONN_END $seen] "\t"]
