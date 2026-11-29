# regmap fixture (#95)

A four-register block for `tests/test_regmap.py`: `demo_regs.rdl` (rw
fields with resets, a read-only status register driven by hardware, a w1c
interrupt bit and a 32-bit scratch register), its `spec.yaml`, and one
hand-written block test (`test_top.py`) so check_sim has a bench of its
own besides the generated register tests.

The address map the test checks against, worked out by hand from the .rdl:

| Offset | Register | Reset      | Fields                                 |
|--------|----------|------------|----------------------------------------|
| 0x0    | ctrl     | 0x00001001 | en[0] rw reset 1, div[15:8] rw reset 0x10 |
| 0x4    | status   | 0x00000000 | busy[0] ro, count[11:4] ro             |
| 0x8    | irq      | 0x00000000 | done[0] w1c (set by hardware)          |
| 0xC    | scratch  | 0xCAFE0000 | v[31:0] rw reset 0xCAFE0000            |
