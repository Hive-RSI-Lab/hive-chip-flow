#!/usr/bin/env bash
# tests/smoke-harden.sh -- slow, not part of tests/check.sh: runs the real
# M4 pipeline (docs/design.md "### M4.") end to end on one corpus rung -
# harden (as a job, through jobs.py) then timing, drc, lvs, glsim and
# precheck, all against the real toolchain. Run once by hand and paste the
# result; give it minutes, several of them - LibreLane alone is 3-7 on
# these tiny designs, same as tests/smoke-librelane.sh's own note.
#
#   tests/smoke-harden.sh [rung]      # default: counter8
#
# The kill-halfway-then-restart case (docs/design.md 1.7) is exercised
# separately, in-process, by pytest (tests/test_jobs.py already covers
# jobs.py's own dead/restart mechanics generically; this script proves the
# harden gate's real wall time and that the six gates actually pass, which
# is what a unit test with a faked subprocess cannot).

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
EDA="$REPO/bin/eda"
RUNG="${1:-counter8}"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/chip-flow-smoke-harden.XXXXXX")"
echo "workspace: $WORK"

"$EDA" python "$REPO/engine/scripts/state.py" init --workspace "$WORK" \
  --skill vde --block "$RUNG" >/dev/null
cp "$REPO/corpus/vde/$RUNG/spec.md" "$WORK/spec/spec.md"
cp "$REPO/corpus/vde/$RUNG/spec.yaml" "$WORK/spec/spec.yaml"
cp "$REPO/corpus/vde/$RUNG"/rtl/*.v "$WORK/rtl/"
cp "$REPO/corpus/vde/$RUNG"/tb/*.py "$WORK/tb/" 2>/dev/null
# a rung's own harden/config.override.json (riscv's delay-cell exclusion
# and placement density) is a harden input like its spec
if [ -f "$REPO/corpus/vde/$RUNG/harden/config.override.json" ]; then
  mkdir -p "$WORK/harden"
  cp "$REPO/corpus/vde/$RUNG/harden/config.override.json" "$WORK/harden/"
fi

PASS=0
FAIL=0
# A check's exit 1 is "findings", warnings included; gates.yaml fails a
# gate on error-severity findings only (gate.py's fail_severities), so an
# exit 1 whose findings are all warnings (timing's pex_mismatch, #77) passes
# here as it does through gate.py - with the warnings named.
warnings_only() {
  "$EDA" python3 -c '
import json, sys
v = json.load(open(sys.argv[1])).get("violations") or []
bad = [x for x in v if x.get("severity") == "error"]
if bad or not v:
    sys.exit(1)
print(", ".join(sorted({x.get("kind", "?") for x in v})))
' "$1"
}
# A failing gate's error-severity findings (kind and message, cut short),
# so a CI log, whose workspace is gone with the runner, says what failed.
show_findings() {
  "$EDA" python3 -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except (OSError, ValueError) as exc:
    sys.exit(f"  (no readable result: {exc})")
for x in [v for v in d.get("violations") or []
          if v.get("severity") == "error"][:10]:
    kind, msg = x.get("kind", "?"), str(x.get("msg") or x.get("message") or "")
    print(f"  {kind}: {msg[:400]}")
' "$1"
}
run_gate() {
  local gate="$1" out="$WORK/log/${1}_result.json" rc kinds
  echo "== $gate =="
  "$EDA" python "$REPO/engine/scripts/check_$gate.py" \
      --workspace "$WORK" --out "$out" < /dev/null
  rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "$gate: PASS"
    PASS=$((PASS + 1))
  elif [ "$rc" -eq 1 ] && kinds="$(warnings_only "$out")"; then
    echo "$gate: PASS (warnings only: $kinds)"
    PASS=$((PASS + 1))
  else
    echo "$gate: FAIL (exit $rc) - see $out"
    show_findings "$out"
    FAIL=$((FAIL + 1))
  fi
}

echo "== harden (through jobs.py, as a real job) =="
START_JSON="$("$EDA" python "$REPO/engine/scripts/jobs.py" start --gate harden \
  --workspace "$WORK" --skill vde)"
echo "$START_JSON"
JOB_ID="$(echo "$START_JSON" | "$EDA" python3 -c 'import json,sys; print(json.load(sys.stdin)["job"])')"
STATUS=running
while [ "$STATUS" = running ]; do
  sleep 10
  STATUS_JSON="$("$EDA" python "$REPO/engine/scripts/jobs.py" status \
    --workspace "$WORK" --job "$JOB_ID")"
  STATUS="$(echo "$STATUS_JSON" | "$EDA" python3 -c "import json,sys; print(json.load(sys.stdin)['jobs']['$JOB_ID']['status'])")"
  echo "  job $JOB_ID: $STATUS"
done
# a job that ran to the end is "done" whatever the gate decided; the gate's
# verdict is the job's exit code
EXIT_CODE="$(echo "$STATUS_JSON" | "$EDA" python3 -c "import json,sys; print((json.load(sys.stdin)['jobs']['$JOB_ID'].get('result') or {}).get('exit_code'))")"
if [ "$STATUS" = done ] && [ "$EXIT_CODE" = 0 ]; then
  echo "harden: PASS"; PASS=$((PASS + 1))
else
  echo "harden: FAIL ($STATUS, exit $EXIT_CODE) - see $WORK/log/jobs/job-$JOB_ID.log"; FAIL=$((FAIL + 1))
fi

for gate in timing drc lvs glsim precheck; do
  run_gate "$gate"
done

echo "== summary =="
printf 'smoke-harden.sh (%s): %d passed, %d failed. workspace left at %s\n' \
  "$RUNG" "$PASS" "$FAIL" "$WORK"
[ "$FAIL" -eq 0 ]
