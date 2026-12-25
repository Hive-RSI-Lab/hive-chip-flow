# tt_gl_test_engine_import

TT's test job runs `test/*.py` with only `test/` on the Python path. A staged
test module imports a chip-flow `engine/lib` module that `test/` doesn't
carry, so the job dies on `ModuleNotFoundError` before any test runs, though
every local run passed with `engine/lib` on the path
(`engine/lib/ttship.py`). The message names the file and the modules.

`padreset` is staged for you: release writes a standalone
`test/padreset.py` whenever `tb/` imports it, so this fires for it only on a
hand-edited tree. For any other engine module, drop the import from `tb/`
(copy what the bench needs into a file of its own in `tb/`, under a name no
engine module has) and re-run release. Never point the Makefile or the workflow at a chip-flow checkout.
