# macro_lib_missing (top_harden)

The analog macro has crossing pins and `top_harden` found no lib view for them:
`analog/spec/spec.yaml` declares no `macro_timing`, or `macro_lib/` has no
report or no `.lib` for an STA corner. No harden ran: without the libs STA sees
the macro's pins as ideal ports and cannot judge the digital side's slews.

**Fix:** declare `macro_timing` if it is missing (schema in
`engine/lib/macrolib.py`), run the `macro_lib` gate, then `top_harden` again.

The same kind from `harden` names a top macro whose `files` lack a
`lib_<corner>` for some STA corner (the finding lists them). `top_harden`
delivers the libs itself, so on an msde top this means the `macro_lib`
gate's output was not delivered: run that gate, then `top_harden` again.
