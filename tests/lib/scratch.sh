# shellcheck shell=sh
# tests/lib/scratch.sh -- sourced by the test entry points (bin/chip-flow
# test, tests/check-engine.sh, tests/check-slow.sh): test scratch needs no
# durability, so it goes in memory and fsync goes away.
#
# test_scratch sets
#   CHIP_FLOW_NO_FSYNC=1  safelib's atomic writes and journal appends skip
#                         fsync (tests/conftest.py sets it too, for a bare
#                         pytest); the crash safety is tested through
#                         safelib's FAULT_HOOK, not the disk.
#   LD_PRELOAD            + libeatmydata, when the machine has it, so the
#                         tools' own fsyncs (git, mcy's sqlite) are no-ops.
#   TMPDIR                a fresh dir on /dev/shm (so pytest's tmp_path,
#                         every test's workspace and git repo), when it is
#                         writable with 512 MB free and TMPDIR is not on it
#                         already; TEST_SCRATCH names it, for the caller's
#                         cleanup, and is empty when nothing was made.
# On a shared disk under io pressure one fsync took 2.3-8 s: the engine
# suite once ran 1033 s of wall on ~25 s of CPU, and 5.5 min with both.
#
# The callers' EXIT trap removes the dir, but nothing can trap SIGKILL (a
# systemd timeout, an OOM kill), and tmpfs is RAM: one shared machine held
# 69 such dirs, 6.9 GB, after 11 hours (#651). So each new dir records its
# owner in .chip-flow-owner: the shell's pid, its start time (/proc/PID/stat
# field 22) and its pid namespace. Before making a dir, test_scratch removes
# this user's dirs that look abandoned, and nothing written in them lately:
#   - owner in our pid namespace, and that pid gone or now another process
#     (start time differs): nothing written for 10 minutes. The quiet time
#     covers a run whose shell alone was killed while its pytest goes on.
#   - anything else (no owner file, from before this or caught between the
#     mkdir and the write; an owner in another pid namespace, a sandbox or
#     container sharing /dev/shm, whose pids mean nothing here): nothing
#     written for 3 hours.
_scratch_starttime() {
	# field 22 of /proc/PID/stat; comm (field 2) may hold spaces and ")"
	sed -n 's/.*) //p' "/proc/$1/stat" 2>/dev/null | awk '{ print $20 }'
}

# _scratch_quiet DIR MIN -- true when nothing under DIR changed in MIN minutes
_scratch_quiet() {
	[ -z "$(find "$1" -mmin "-$2" 2>/dev/null | head -n 1)" ]
}

scratch_sweep() {
	[ -r /proc/self/stat ] || return 0
	_uid=$(id -u)
	_ns=$(readlink /proc/self/ns/pid 2>/dev/null)
	for _d in /dev/shm/chip-flow-test.*; do
		[ -d "$_d" ] && [ ! -L "$_d" ] || continue
		[ -n "$(find "$_d" -maxdepth 0 -user "$_uid" 2>/dev/null)" ] || continue
		_pid=''
		_start=''
		_ons=''
		[ -f "$_d/.chip-flow-owner" ] &&
			read -r _pid _start _ons <"$_d/.chip-flow-owner" 2>/dev/null
		_quiet=180
		case "$_pid:$_start" in
		*[!0-9:]* | :* | *:) ;;
		*)
			if [ -n "$_ns" ] && [ "$_ons" = "$_ns" ]; then
				[ "$(_scratch_starttime "$_pid")" = "$_start" ] && continue
				_quiet=10
			fi ;;
		esac
		_scratch_quiet "$_d" "$_quiet" || continue
		rm -rf "$_d"
	done
}

test_scratch() {
	export CHIP_FLOW_NO_FSYNC=1
	case " ${LD_PRELOAD:-} " in *libeatmydata*) ;; *)
		for _so in /usr/lib/x86_64-linux-gnu/libeatmydata.so \
			/usr/lib/aarch64-linux-gnu/libeatmydata.so /usr/lib/libeatmydata.so \
			/usr/lib64/libeatmydata.so; do
			if [ -e "$_so" ]; then
				export LD_PRELOAD="$_so${LD_PRELOAD:+ $LD_PRELOAD}"
				break
			fi
		done ;;
	esac
	TEST_SCRATCH=
	case "${TMPDIR:-/tmp}" in /dev/shm/*) return 0 ;; esac
	_free=
	if [ -w /dev/shm ]; then
		scratch_sweep
		_free=$(df -Pk /dev/shm 2>/dev/null | awk 'NR == 2 { print $4 }')
	fi
	if [ -w /dev/shm ] && [ "${_free:-0}" -ge 524288 ] 2>/dev/null; then
		TEST_SCRATCH=$(mktemp -d /dev/shm/chip-flow-test.XXXXXX) || TEST_SCRATCH=
		_start=$(_scratch_starttime $$)
		if [ -n "$TEST_SCRATCH" ] && [ -n "$_start" ]; then
			echo "$$ $_start $(readlink "/proc/$$/ns/pid" 2>/dev/null)" \
				>"$TEST_SCRATCH/.chip-flow-owner"
		fi
	fi
	if [ -n "$TEST_SCRATCH" ]; then
		export TMPDIR="$TEST_SCRATCH"
	else
		echo "test scratch: /dev/shm is not writable with 512 MB free, so it stays on ${TMPDIR:-/tmp}" >&2
	fi
}
