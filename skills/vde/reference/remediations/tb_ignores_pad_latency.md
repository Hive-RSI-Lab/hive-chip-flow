# tb_ignores_pad_latency (sim)

A visible test failed through the tile's pad frame and passed driving the
block directly, and the bench never reads the pad's reset latency. The
generated wrapper holds reset on the block for `ttlib.PAD_RESET_LATENCY`
clocks after `rst_n` rises, so a bench that counts cycles from its own
release is that many clocks early. No RTL is at fault. Routes to
`testbench`, which is the tb-writer's.

**Cheapest fix first:** reset through the helper, in the bench's one reset
helper, and keep every check as it is:

    from padreset import pad_reset

    await FallingEdge(dut.clk)
    await pad_reset(dut, dut.rst, cycles)

It waits out the latency and returns on the edge a block-level bench sees
its release, and with no pad in front of the block it waits nothing.
`corpus/vde/counter8/tb/test_counter8.py` uses it.

**Never:** add idle clocks after the reset to absorb the latency, or loosen
a cycle-exact check. A bench that hard-codes the latency misses a wrapper
with a flop too few or too many.

**Trap:** a reference model ticked during reset has to agree with
`pad_reset`'s timing. Reset the model when `pad_reset` returns, not while
the bench still counts its own reset clocks.

**Trap: a netlist hardened before the wrapper had the synchroniser.**
glsim takes the latency from the spec, not from the netlist. A block
hardened before the pad reset synchroniser went into the wrapper (#209)
has no `rst_n_sync_q*` flops, but its bench still waits the full latency,
and every cycle-exact check is that many clocks late at gate level while
RTL passes. Re-harden the block if you can. If the netlist is frozen (a
submitted tile), guard the wait on the hierarchy, not on the run kind.
`pad_reset` reads the latency itself, so a guard beside it does nothing:
in this bench's reset helper, drive the reset by hand in its place.

    from padreset import latency

    await FallingEdge(dut.clk)
    dut.rst.value = 1
    for _ in range(cycles):
        await FallingEdge(dut.clk)
    dut.rst.value = 0
    n = latency(dut)
    if n and not hasattr(dut.dut, "rst_n_sync_q2"):
        n = 0  # frozen netlist, hardened before the synchroniser
    for _ in range(n):
        await FallingEdge(dut.clk)

Go back to `pad_reset` when the block is hardened again: with the guard in
place, a new netlist that lost its synchroniser passes.

Gates added after a block's sign-off can fail a frozen block with no design
change too: glsim's ss and ff SDF passes, the bench clock check, `timing`'s
`async_release_untimed`. Where a bench samples too early for the ss pass,
size its wait at that corner. A wait does not help a hold race in the ff
pass or an untimed reset release: record those as known gaps rather than
editing the frozen netlist.
