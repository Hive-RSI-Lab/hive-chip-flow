import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

# req: REQ-RESET
@cocotb.test()
async def test_reset(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.rst.value = 1
    dut.wr_en.value = 0
    dut.addr.value = 0
    dut.wdata.value = 0
    dut.status_busy.value = 0
    dut.status_count.value = 0
    dut.irq_done_set.value = 0
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    assert int(dut.ctrl_en.value) == 1
