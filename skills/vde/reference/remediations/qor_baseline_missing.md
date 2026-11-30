# qor_baseline_missing (check_harden)

The recorded harden this run replaces (`reports/recorded/gate-harden.json`)
passed but holds no QoR record: it was recorded before QoR was kept, so this
harden was compared with nothing and a regression could hide. A failed
harden judged against such a baseline carries the same error, so one failed
attempt does not clear it. A first harden (no record at all) is not this
error. Routes to `harden`.

**Cheapest fix first:** delete `reports/recorded/gate-harden.json` and re-run
harden. The new pass records QoR, tool versions and the config hash, and
becomes the baseline every later harden is compared with.

**Trap:** never hand-write a `qor` block into the old record to quiet the
error: its numbers would not come from that run, and every later diff would
be measured against them.
