# engine_uncommitted (release)

Each gate's record names the engine code it ran on (`last.engine` in
state.json, #434): the commit, a digest of `engine/` and `bin/`, and the
files under them that were edited but not committed. A release refuses a
record that lists such files, and refuses to run on them itself. The message
names the gate, the digest and the files.

**Cheapest fix first:** drop the edits, or commit them (an engine change
lands through its own review), then re-run the named gate and release again.

**Trap:** the edit may be the only reason the gate passed. Run the gate on
the committed code before you believe the pass, and never clear `dirty` in
state.json by hand.
