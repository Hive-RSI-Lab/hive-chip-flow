"""ttship.py - the GDS a Tiny Tapeout tile ships is the GDS we signed off.

A digital TT project is shipped by a GitHub workflow in its repo. Either
the workflow re-hardens the RTL with `TinyTapeout/tt-gds-action@<ref>`
(LibreLane from pip at the action's `librelane-version`, the PDK that
LibreLane version pins, tt-support-tools at `tools-ref`), or it ships a
committed GDS as-is with `tt-gds-action/custom_gds@<ref>`. chip-flow signs
off one LibreLane run: harden/runs/run, on the toolchain image's own
LibreLane and PDK. If the workflow re-hardens with other versions, timing,
DRC, LVS, glsim and precheck all signed off a GDS nobody submits.

Two parts, both used by check_release for a hardened tile (a vde tile's run
is under harden/, an msde top's under top/harden/):

- `stage(ws, dest)` writes what the shuttle reads, in the TT repo layout:
  info.yaml, src/config.json (harden/config.json with its `dir::` files
  copied into src/), the RTL, wrapper and SDC it names, gds/ and lef/ (the
  signed-off run's final views), gl/<top>.v (final/pnl: the powered netlist
  TT's precheck reads and glsim's functional pass simulated), test/ (the
  block's cocotb suite, a Makefile for it and the glsim harness), docs/
  info.md (the block's docs/info.md, else ttlib.info_md of its spec), and a
  .github/workflows/gds.yaml that ships that GDS with custom_gds and runs the
  suite on the shipped netlist. It never overwrites a workflow already there:
  that is the workflow the release checks. info.yaml's author is written here
  (`stamped_info`), so no staged tree depends on a hand edit.
- `stage_analog(ws, dest, sign)` is the same for an msde tile, in the shape
  of TT's analog template: no src/config.json, since TT takes the committed
  GDS, and src/project.v as the netlist when it has power pins, else the
  run's final/pnl. It is what a block's hand-written assemble.py did, driven
  by top/.
- `ship_problems(repo, signoff)` reads every workflow under repo/.github/
  workflows and refuses unless each step that ships the tile reproduces
  the signoff: a re-harden step must install the signoff LibreLane, get
  the signoff PDK and use the vendored tt-support-tools commit; a
  custom_gds step must point at a GDS and LEF whose sha256 are the
  signed-off ones, and at a netlist (without one the action ships an empty
  .v, which TT's precheck fails: "Verilog doesn't contain VGND"). A vde
  tile's must be the run's final/pnl, by sha256, the one glsim recorded, and
  a job must run the test suite on it on the signoff PDK: custom_gds writes
  no PDK_VERSION, so TT's own gl_test action can't. The custom_gds step's PNG
  preview is optional but never quiet: the action swallows its failure, so
  every staged workflow (vde or msde, stock or kept) must report the outcome
  after it (PNG_REPORT_STEP). A
  blank author refuses too, and so does an info.yaml TT can't read the
  tile from (`_info_problems`): no clock_hz or one the spec's clock
  doesn't give, a tt_pins bit with no pinout entry naming its port, no
  docs/info.md or an empty test/, and one tt-support-tools' own
  ProjectInfo (vendored) refuses, or whose source_files are not in src/
  (`tt_info_rejected`, #645). Staging writes what harden doesn't
  (`completed_info`): yaml_version, description, language, source_files
  and a blank pinout entry for each unused pin (ua[1..5] once ua[0] is
  named).

`signoff(ws)` reads the signoff side from the run itself (resolved.json's
meta.librelane_version, its PDK and PDK_ROOT, the PDK's SOURCES), so it is
what ran, not what is installed now.
"""
from __future__ import annotations

import ast
import hashlib
import functools
import json
import os
import re
import shutil
from pathlib import Path

import yaml
import yamlio

import cocotblib
import speclib
import statelib
import ttlib

ENGINE_DIR = Path(__file__).resolve().parents[1]
VENDORED_MD = ENGINE_DIR / "reference" / "tt" / "VENDORED.md"
RUN_TAG = "run"
# Where each skill's tile is hardened.
HARDEN_DIR = {"vde": "harden", "msde": "top/harden"}
ACTION = "TinyTapeout/tt-gds-action"
CIEL_ACTION = "TinyTapeout/ciel-action"
# TT's analog template ships the tile's top as its netlist. An msde tile does
# when that top has power pins (a hand-kept tt/src/project.v); top_harden's own
# wrapper has none, so that tile ships its run's powered netlist instead.
ANALOG_NETLIST = "src/project.v"
# What the staged test job installs. cocotb is the image's, the one glsim
# runs on; pytest is the TT template's.
TEST_REQUIREMENTS = "pytest==8.4.2\ncocotb==2.1.0\n"
# The tt-gds-action ref chip-flow's TT tiles ship with (the ttgf26c shuttle).
DEFAULT_REF = "ttgf26c"
# What the re-harden action does when its inputs are left out, per ref
# (action.yml at that ref). A ref not listed here is refused: its defaults
# are not known, so what it would install is not known either.
ACTION_DEFAULTS = {
    "ttgf26c": {"librelane-version": "3.0.14", "tools-ref": "main"},
}
# LibreLane's pdk_hashes.yaml keys on the PDK family.
PDK_FAMILY = {"gf180mcuD": "gf180mcu", "gf180mcuC": "gf180mcu",
              "sky130A": "sky130", "sky130B": "sky130",
              "ihp-sg13g2": "ihp-sg13g2"}
_EXPR = re.compile(r"\$\{\{\s*([^}]*?)\s*\}\}")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)


# info.yaml's author when neither the spec nor the block's own file names one.
DEFAULT_AUTHOR = "Hive"

# custom_gds renders a preview with `tt_tool.py --create-png ... || echo WARNING`
# inside the action: a failure there, usage errors included, leaves the job
# green. The preview is not shipped and no gate reads it, so a failed render
# must not fail the job: it stays optional, and this step says what happened.
PNG_ARTIFACT = "gds_render.png"
PNG_REPORT_STEP = f"""
      - name: Report the optional PNG preview
        run: |
          if [ -s {PNG_ARTIFACT} ]; then
            echo "PNG preview: rendered (the gds_render artifact)." >> "$GITHUB_STEP_SUMMARY"
          else
            msg="PNG preview: NOT rendered. It is optional and nothing shipped depends on it; custom_gds's 'Render PNG from GDS' step has the error."
            echo "::warning title=PNG preview not rendered::$msg"
            echo "$msg" >> "$GITHUB_STEP_SUMMARY"
          fi
"""


class ShipError(RuntimeError):
    """The signoff side cannot be read (no run, no resolved.json)."""


class AuthorError(ShipError):
    """The spec asks for a blank author."""


class AuthorUnsetError(AuthorError):
    """info.yaml names an author the spec never chose."""


class WorkflowEditedError(ShipError):
    """A person edited a workflow release staged from an older template."""


# The first line after `name:` in a workflow release staged: the sha256 of the
# rest of the file, so a re-stage can tell its own output (refreshed) from
# one a person has since edited (kept, or refused when the template moved).
WF_MARKER = re.compile(r"^# chip-flow-staged sha256=([0-9a-f]{64})\n", re.M)
WF_HEADER = "# Staged by chip-flow release (engine/lib/ttship.py)"


def _wf_hash(text: str) -> str:
    return hashlib.sha256(WF_MARKER.sub("", text, count=1).encode("utf-8")).hexdigest()


def _marked(text: str) -> str:
    """`text`, a generated workflow, with its marker after the name line."""
    head, rest = text.split("\n", 1)
    return f"{head}\n# chip-flow-staged sha256={_wf_hash(text)}\n{rest}"


def _own(text: str) -> bool:
    """A workflow release did not stage: no marker and no header."""
    return WF_MARKER.search(text) is None and WF_HEADER not in text


def _refresh_generated(wf: Path, current) -> None:
    """Remove each workflow under `wf` that release staged and nobody edited,
    so staging writes the current template in its place. One a person edited
    stays when it was staged from one of the templates in `current` (the
    texts release stages now; None entries are skipped); one staged from
    an older template (or before the marker, so its edits can't be told
    apart) raises WorkflowEditedError. A workflow without the header is the
    person's own and stays."""
    if current is None or isinstance(current, str):
        current = [current]
    want = {_wf_hash(c) for c in current if c is not None}
    for p in sorted(wf.glob("*.y*ml")):
        text = p.read_text(encoding="utf-8")
        m = WF_MARKER.search(text)
        if m is None and WF_HEADER not in text:
            continue
        if m and m.group(1) == _wf_hash(text):
            p.unlink()
            continue
        if m and m.group(1) in want:
            continue
        rel = Path(*p.parts[-3:]).as_posix()
        why = ("was staged from an older template and then edited" if m else
               "was staged before release marked its workflows, so its edits "
               "can't be told apart from the template")
        raise WorkflowEditedError(
            f"{rel} {why}: merge your edits into the current template "
            f"(delete {rel} and re-run release to get it), or drop its "
            "chip-flow-staged and 'Staged by' lines to keep it as your own")


# What TT's template repo has beside the GDS workflow and release stages
# too, as the template has them (engine/reference/tt/VENDORED.md): its
# LICENSE, and the docs workflow (TT's datasheet build) and test workflow
# (the cocotb test on src/, with no GATES) under .github/workflows.
TEMPLATE_WORKFLOWS = ("docs.yaml", "test.yaml")


def template_workflows(test_makefile: str | None) -> dict[str, str]:
    """{name: marked text} of TEMPLATE_WORKFLOWS to stage. test.yaml runs a
    plain `make` in test/, so it is left out when there is no test/Makefile
    (`test_makefile` None) or it is the old GATES-guarded one, which stops
    any make without GATES=yes (`tt_gl_make_unguarded`)."""
    out = {}
    for name in TEMPLATE_WORKFLOWS:
        if name == "test.yaml" and (test_makefile is None
                                    or _GATES_GUARD.search(test_makefile)):
            continue
        out[name] = _marked((ttlib.TEMPLATE_DIR / ".github" / "workflows"
                             / name).read_text(encoding="utf-8"))
    return out


def license_source(ws: Path, *kept: Path) -> tuple[Path, str | None]:
    """(file, workspace path) for the staged LICENSE: the first of `kept`
    that exists (the block's own), else the vendored template's (None)."""
    for p in kept:
        if p.is_file():
            return p, p.relative_to(ws).as_posix()
    return ttlib.TEMPLATE_DIR / "LICENSE", None


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def vendored_tools_commit(vendored_md: Path = VENDORED_MD) -> str | None:
    """The tt-support-tools commit chip-flow vendors (VENDORED.md): the
    tile config (tech.py), DEF templates and precheck it signs off with."""
    text = vendored_md.read_text(encoding="utf-8")
    m = re.search(r"tt-support-tools/`.*?@ `([0-9a-f]{40})`", text, re.S)
    return m.group(1) if m else None


def _open_pdks_commit(pdk_root: str | None, pdk: str | None) -> str | None:
    if not pdk_root or not pdk:
        return None
    sources = Path(pdk_root) / pdk / "SOURCES"
    if not sources.is_file():
        return None
    for line in sources.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "open_pdks":
            return parts[1]
    return None


def librelane_pdk_hash(version: str, pdk: str) -> str | None:
    """The PDK (open_pdks commit, as ciel names it) LibreLane `version`
    fetches when the action runs it without a PDK of its own. Known only
    for the LibreLane installed here (its pdk_hashes.yaml); None for any
    other version, which the caller reads as "not the signoff PDK"."""
    try:
        from importlib import metadata
        import librelane
    except ImportError:
        return None
    try:
        if metadata.version("librelane") != version:
            return None
    except metadata.PackageNotFoundError:
        return None
    hashes = Path(librelane.__file__).parent / "pdk_hashes.yaml"
    if not hashes.is_file():
        return None
    data = yamlio.safe_load(hashes.read_text(encoding="utf-8")) or {}
    return data.get(PDK_FAMILY.get(pdk, pdk))


def signoff(ws: Path, pdk_hash=None, harden: str = "harden") -> dict:
    """What chip-flow signed off, read from the signed-off run."""
    pdk_hash = pdk_hash or librelane_pdk_hash
    run = Path(ws) / harden / "runs" / RUN_TAG
    resolved = run / "resolved.json"
    if not resolved.is_file():
        raise ShipError(f"no signed-off harden run: {resolved} is missing - "
                        "run the harden gate (and its signoff gates) first")
    cfg = json.loads(resolved.read_text(encoding="utf-8"))
    top = cfg.get("DESIGN_NAME")
    pdk = cfg.get("PDK")
    librelane = (cfg.get("meta") or {}).get("librelane_version")
    gds = run / "final" / "gds" / f"{top}.gds"
    lef = run / "final" / "lef" / f"{top}.lef"
    pnl = run / "final" / "pnl" / f"{top}.pnl.v"
    return {
        "top_module": top,
        "librelane": librelane,
        "pdk": pdk,
        # the run's own PDK_ROOT; else (a run copied from another checkout)
        # the PDK the toolchain carries, which release's attestation pins
        # and gate freshness already holds the signoff gates to (#138)
        "open_pdks": (_open_pdks_commit(cfg.get("PDK_ROOT"), pdk)
                      or statelib.pdk_version().get("open_pdks")),
        # the PDK the signoff LibreLane would fetch for itself: when it is
        # not the one the run used, even a matching LibreLane pin re-hardens
        # on another PDK
        "librelane_pdk": pdk_hash(librelane, pdk) if librelane and pdk else None,
        "tt_support_tools": vendored_tools_commit(),
        "gds": f"{harden}/runs/{RUN_TAG}/final/gds/{top}.gds",
        "gds_sha256": _sha256(gds),
        "lef": f"{harden}/runs/{RUN_TAG}/final/lef/{top}.lef",
        "lef_sha256": _sha256(lef),
        "gl": f"{harden}/runs/{RUN_TAG}/final/pnl/{top}.pnl.v",
        "gl_sha256": _sha256(pnl),
        # A vde tile ships its run's netlist, which glsim simulated. An msde
        # tile may ship TT's analog template's netlist (ANALOG_NETLIST).
        "gl_is_shipped": harden == HARDEN_DIR["vde"],
        "glsim_gl_sha256": _glsim_netlist(Path(ws)),
    }


def _glsim_netlist(ws: Path) -> str | None:
    """The sha256 of the powered netlist glsim's report says it simulated."""
    try:
        report = json.loads((ws / "reports" / "recorded" / "gate-glsim.json")
                            .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    facts = report.get("facts") or {}
    return (facts.get("netlists") or {}).get("pnl_sha256")


# --------------------------------------------------------------- staging

GL_TEST_JOB = """
  # Not TT's gl_test action: custom_gds writes pdk.json with no PDK_VERSION,
  # so that action would ask ciel for `null`. Same steps, on the PDK this GDS
  # was signed off on, against the netlist in the submission.
  gl_test:
    needs: gds
    runs-on: ubuntu-24.04
    env:
      PDK_ROOT: /home/runner/pdk
    steps:
      - name: checkout repo
        uses: actions/checkout@v6
        with:
          submodules: recursive

      - name: Download GDS artifact
        uses: actions/download-artifact@v7
        with:
          name: tt_submission

      - name: Install the signoff PDK
        uses: {ciel}@v1
        with:
          pdk_name: {pdk}
          pdk_version: {open_pdks}
          pdk_root: /home/runner/pdk

      - name: Setup python
        uses: actions/setup-python@v6
        with:
          python-version: '3.11'

      - name: Install Python packages
        run: pip install -r test/requirements.txt

      - name: Install iverilog
        run: |
          wget https://github.com/TinyTapeout/iverilog/releases/download/v13.0/iverilog_13.0-1_amd64.deb
          sudo apt-get update -y
          sudo apt-get install -y ./iverilog_13.0-1_amd64.deb

      - name: Run the tests on the submission's netlist
        run: |
          cp tt_submission/*.v test/gate_level_netlist.v
          cd test
          rm -f results.xml
          GATES=yes make clean
          GATES=yes make
          # make succeeds even when a test fails, so read results.xml
          test -f results.xml
          ! grep -E '<(failure|error)' results.xml

      - name: Upload test results
        if: always()
        uses: actions/upload-artifact@v7
        with:
          name: gatelevel_test_results
          path: test/results.xml
"""


def default_workflow(ref: str = DEFAULT_REF, tools_ref: str | None = None,
                     verilog_path: str = ANALOG_NETLIST,
                     gl_test_pdk: str | None = None, pdk: str = "gf180mcuD") -> str:
    """The workflow chip-flow stages: ship the signed-off GDS as-is with the
    netlist at `verilog_path`, then run the shuttle's precheck on it (tools-ref
    pinned to the vendored tt-support-tools, so it is the precheck we ran).
    `gl_test_pdk`, an open_pdks commit, adds the job that runs test/ on that
    netlist on that PDK. PNG_REPORT_STEP says whether the optional preview
    rendered."""
    tools = f"\n          tools-ref: {tools_ref}" if tools_ref else ""
    gl_test = (GL_TEST_JOB.format(ciel=CIEL_ACTION, pdk=pdk, open_pdks=gl_test_pdk)
               if gl_test_pdk else "")
    return f"""name: gds

# Staged by chip-flow release (engine/lib/ttship.py): ships the GDS chip-flow
# signed off, byte for byte, instead of re-hardening it with another
# LibreLane and PDK. check_release refuses any workflow here whose shipped
# GDS is not the signed-off one.
on:
  push:
  workflow_dispatch:

jobs:
  gds:
    runs-on: ubuntu-24.04
    steps:
      - name: checkout repo
        uses: actions/checkout@v6
        with:
          submodules: recursive

      - name: Read top module name
        id: top_module
        run: |
          echo TOP_MODULE=`yq '.project.top_module' info.yaml` | tee $GITHUB_OUTPUT

      - name: Create and publish the GDS artifact
        uses: {ACTION}/custom_gds@{ref}
        with:
          top_module: ${{{{ steps.top_module.outputs.TOP_MODULE }}}}
          gds_path: gds/${{{{ steps.top_module.outputs.TOP_MODULE }}}}.gds
          lef_path: lef/${{{{ steps.top_module.outputs.TOP_MODULE }}}}.lef
          verilog_path: {verilog_path}
          pdk: {pdk}{tools}
{PNG_REPORT_STEP}
  precheck:
    needs: gds
    runs-on: ubuntu-24.04
    steps:
      - name: Run Tiny Tapeout Precheck
        uses: {ACTION}/precheck@{ref}
        with:{tools if tools else " {}"}
{gl_test}"""


def gl_test_makefile(top: str, modules: list[str], harness: str,
                     rtl: tuple[list[str], str] | None = None) -> str:
    """test/Makefile: what glsim's functional pass builds, as TT's template
    spells it (GATES=yes, gate_level_netlist.v copied in by the workflow).
    `rtl` is (sources, toplevel) for the run without GATES, the one TT's
    template test job makes on every push: the sources are the staged src/
    files by name and test/ files (a sim frame) by `$(PWD)/` path. Without
    it, any make without GATES=yes stops with an error, as before."""
    if rtl is None:
        head = """ifneq ($(GATES),yes)
$(error this tile ships a hardened netlist: run with GATES=yes)
endif

"""
        tail = f"\nTOPLEVEL = {top}\n"
    else:
        sources, rtl_top = rtl
        lines = "".join(f"VERILOG_SOURCES += {s}\n" for s in sources)
        head = f"""SRC_DIR = $(PWD)/../src
COMPILE_ARGS += -I$(SRC_DIR)

ifneq ($(GATES),yes)

# RTL (TT's template test job runs `make` on every push): the staged src/,
# through the pad as chip-flow's RTL sim runs it
SIM_BUILD = sim_build/rtl
{lines}TOPLEVEL = {rtl_top}

else

"""
        tail = f"TOPLEVEL = {top}\n\nendif\n"
    return f"""# Staged by chip-flow release (engine/lib/ttship.py): the block's tb/ suite on
# the gate-level netlist (GATES=yes), as the glsim gate's functional pass runs it.
SIM ?= icarus
TOPLEVEL_LANG ?= verilog
COCOTB_HDL_TIMEUNIT = 1ns
COCOTB_HDL_TIMEPRECISION = 1ps

{head}SIM_BUILD = sim_build/gl
COMPILE_ARGS += -DGL_TEST
COMPILE_ARGS += -DFUNCTIONAL
COMPILE_ARGS += -DUSE_POWER_PINS
VERILOG_SOURCES += $(PWD)/{harness}
VERILOG_SOURCES += $(PDK_ROOT)/gf180mcuD/libs.ref/gf180mcu_fd_sc_mcu7t5v0/verilog/primitives.v
VERILOG_SOURCES += $(PDK_ROOT)/gf180mcuD/libs.ref/gf180mcu_fd_sc_mcu7t5v0/verilog/gf180mcu_fd_sc_mcu7t5v0.v
# copied in by the workflow from tt_submission
VERILOG_SOURCES += $(PWD)/gate_level_netlist.v
{tail}
COCOTB_TEST_MODULES = {",".join(modules)}

include $(shell cocotb-config --makefiles)/Makefile.sim
"""


def rtl_test_sources(spec: dict, src_names: list[str], put) -> tuple[list[str], str] | None:
    """(Makefile sources, toplevel) for test/'s RTL run: the staged src/ HDL
    and, when the tile has a pad reset synchroniser, ttlib's sim frame staged
    into test/ (ttlib.write_sim_frame's harness, so the bench sees the pad
    latency it sees in chip-flow's own RTL sim). None when the tile has hard
    macros: src/ has no model of them, so the RTL run keeps the GATES guard."""
    if spec.get("macros"):
        return None
    sources = [f"$(SRC_DIR)/{n}" for n in src_names]
    if not ttlib.pad_reset_latency(spec) or ttlib.wrapper_name(spec) == spec["top"]:
        return sources, spec["top"]
    if f"{ttlib.wrapper_name(spec)}.v" not in src_names:
        put(f"test/{ttlib.wrapper_name(spec)}.v",
            ttlib.generate_tt_wrapper(spec).encode("utf-8"))
        sources.append(f"$(PWD)/{ttlib.wrapper_name(spec)}.v")
    frame = ttlib.SIM_FRAME_PREFIX + spec["top"]
    try:
        text = ttlib.generate_glsim_harness(spec, module_name=frame)
    except ttlib.TTError as exc:
        raise ShipError(str(exc)) from exc
    put(f"test/{frame}.v", text.encode("utf-8"))
    sources.append(f"$(PWD)/{frame}.v")
    return sources, frame


def _project_author(doc) -> str:
    """info.yaml's project.author, '' when it has none."""
    project = doc.get("project") if isinstance(doc, dict) else None
    author = project.get("author") if isinstance(project, dict) else None
    return author.strip() if isinstance(author, str) else ""


def stamped_info(ws: Path, text: str) -> str:
    """info.yaml `text` with its author set, by line so its comments stay: the
    author in spec/spec.yaml when that has the key (blank is refused), else
    DEFAULT_AUTHOR (a file author other than that is refused, as nobody
    chose it in the spec). harden/info.yaml itself is a gate's
    input and stays as it is; only the staged copy carries this."""
    spec_path = Path(ws) / "spec" / "spec.yaml"
    try:
        spec = yamlio.safe_load(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else None
        doc = yamlio.safe_load(text)
    except yaml.YAMLError as exc:
        raise ShipError(f"cannot read the author's sources: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("project"), dict):
        raise ShipError("info.yaml has no project block to write the author in")
    if isinstance(spec, dict) and "author" in spec:
        author = spec["author"].strip() if isinstance(spec["author"], str) else ""
        if not author:
            raise AuthorError(f"spec/spec.yaml's author is {spec['author']!r}: "
                              "name one, or remove the key to use the default")
    else:
        author = _project_author(doc) or DEFAULT_AUTHOR
        if author != DEFAULT_AUTHOR:
            raise AuthorUnsetError(
                f"info.yaml names the author {author!r} but "
                "spec/spec.yaml has no author: set it there, or remove "
                "it from info.yaml to use the default")
    if doc["project"].get("author") == author:
        return text
    lines = text.splitlines(keepends=True)
    head = next((i for i, l in enumerate(lines) if re.match(r"project:\s*(#.*)?$", l)), None)
    if head is None:
        raise ShipError("info.yaml's project block is not in block style, "
                        "so the author can't be written by line")
    end = next((i for i in range(head + 1, len(lines))
                if re.match(r"[^\s#]", lines[i])), len(lines))
    children = [i for i in range(head + 1, end)
                if re.match(r"\s+[^\s#]", lines[i])]
    indent = re.match(r"\s*", lines[children[0]]).group() if children else "  "
    new = f"{indent}author: {json.dumps(author, ensure_ascii=False)}\n"
    found = [i for i in children if lines[i].startswith(indent + "author:")]
    tops = [i for i in children if lines[i].startswith(indent + "top_module:")]
    if found:
        lines[found[0]] = new
    else:
        at = tops[0] if tops else head
        if not lines[at].endswith("\n"):
            lines[at] += "\n"
        lines.insert(at + 1, new)
    out = "".join(lines)
    want = {**doc, "project": {**doc["project"], "author": author}}
    try:
        same = yamlio.safe_load(out) == want
    except yaml.YAMLError:
        same = False
    if not same:
        raise ShipError("writing the author into info.yaml changed more than "
                        "the author; make its author a single line")
    return out


# What TT's own reader of info.yaml (vendored project_info.py, YAML_VERSION)
# needs beyond what harden writes (#645).
INFO_YAML_VERSION = 6
TT_PIN_BUSES = ("ui", "uo", "uio")
TT_ANALOG_PINS = 6    # ua[0..5]: ProjectInfo._pins(yaml, "ua", 6, optional)
HDL_SUFFIXES = {".v": "Verilog", ".sv": "SystemVerilog"}


def info_language(source_files: list[str]) -> str:
    """info.yaml's project.language for these staged sources: SystemVerilog
    when any is .sv, else Verilog."""
    return "SystemVerilog" if any(f.endswith(".sv") for f in source_files) \
        else "Verilog"


def info_description(spec: dict | None) -> str:
    """info.yaml's project.description: the spec's `description`, else a
    line naming its top."""
    spec = spec if isinstance(spec, dict) else {}
    text = spec.get("description")
    if isinstance(text, str) and text.strip():
        return " ".join(text.split())
    return f"The {spec.get('top') or 'chip-flow'} design."


def completed_info(text: str, project: dict) -> str:
    """info.yaml `text` with what TT reads and harden does not write added by
    line, so its comments stay (#645): yaml_version, each `project` key it
    lacks (description, language, source_files) and a blank pinout entry for
    each ui/uo/uio bit it has none for, and for ua[1..5] when it has ua[0]. A key already there is kept as it is
    (release's tt_info_rejected judges it)."""
    try:
        doc = yamlio.safe_load(text)
    except yaml.YAMLError as exc:
        raise ShipError(f"info.yaml is not valid YAML: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("project"), dict):
        raise ShipError("info.yaml has no project block to complete")
    pin = doc.get("pinout")
    if pin is not None and not isinstance(pin, dict):
        raise ShipError("info.yaml's pinout is not a mapping")
    add_project = {k: v for k, v in project.items() if k not in doc["project"]}
    add_pinout = {f"{bus}[{k}]": "" for bus in TT_PIN_BUSES for k in range(8)
                  if f"{bus}[{k}]" not in (pin or {})}
    if "ua[0]" in (pin or {}):
        # TT's ProjectInfo: ua is optional, but once ua[0] is there it
        # wants every one of the TT_ANALOG_PINS
        add_pinout.update({f"ua[{k}]": "" for k in range(1, TT_ANALOG_PINS)
                           if f"ua[{k}]" not in pin})
    add_version = "yaml_version" not in doc
    if not (add_project or add_pinout or add_version):
        return text
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"

    def block(name: str):
        head = next((i for i, l in enumerate(lines)
                     if re.match(rf"{name}:\s*(#.*)?$", l)), None)
        if head is None:
            return None, None, "  "
        end = next((i for i in range(head + 1, len(lines))
                    if re.match(r"[^\s#]", lines[i])), len(lines))
        while end > head + 1 and not lines[end - 1].strip():
            end -= 1
        child = next((lines[i] for i in range(head + 1, end)
                      if re.match(r"\s+[^\s#]", lines[i])), "  x")
        return head, end, re.match(r"\s*", child).group()

    def put(name: str, items: dict) -> None:
        if not items:
            return
        head, end, indent = block(name)
        new = [f"{indent}{json.dumps(k) if '[' in k else k}: "
               f"{json.dumps(v, ensure_ascii=False)}\n" for k, v in items.items()]
        if head is None:
            lines.extend([f"{name}:\n"] + new)
        else:
            lines[end:end] = new

    put("project", add_project)
    put("pinout", add_pinout)
    if add_version:
        lines.append(f"yaml_version: {INFO_YAML_VERSION}\n")
    out = "".join(lines)
    want = {**doc, "project": {**doc["project"], **add_project}}
    if add_pinout:
        want["pinout"] = {**(pin or {}), **add_pinout}
    if add_version:
        want["yaml_version"] = INFO_YAML_VERSION
    try:
        same = yamlio.safe_load(out) == want
    except yaml.YAMLError:
        same = False
    if not same:
        raise ShipError("completing info.yaml changed more than the keys it "
                        "adds; write its project and pinout blocks in block "
                        "style")
    return out


def _project_set(text: str, key: str, value, what: str) -> str:
    """info.yaml `text` with project.`key` set to `value` by line, so its
    comments stay; `what` names it in the errors. A file already holding
    `value` is returned as it is."""
    try:
        doc = yamlio.safe_load(text)
    except yaml.YAMLError as exc:
        raise ShipError(f"info.yaml is not valid YAML: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("project"), dict):
        raise ShipError(f"info.yaml has no project block to write the {what} in")
    if doc["project"].get(key) == value:
        return text
    lines = text.splitlines(keepends=True)
    head = next((i for i, l in enumerate(lines)
                 if re.match(r"project:\s*(#.*)?$", l)), None)
    if head is None:
        raise ShipError(f"info.yaml's project block is not in block style, "
                        f"so the {what} can't be written by line")
    end = next((i for i in range(head + 1, len(lines))
                if re.match(r"[^\s#]", lines[i])), len(lines))
    children = [i for i in range(head + 1, end)
                if re.match(r"\s+[^\s#]", lines[i])]
    indent = re.match(r"\s*", lines[children[0]]).group() if children else "  "
    new = f"{indent}{key}: {json.dumps(value, ensure_ascii=False)}\n"
    found = [i for i in children if re.match(
        rf"{re.escape(indent)}([\"']?){re.escape(key)}\1:", lines[i])]
    if found:
        lines[found[0]] = new
    else:
        at = children[-1] if children else head
        if not lines[at].endswith("\n"):
            lines[at] += "\n"
        lines.insert(at + 1, new)
    out = "".join(lines)
    want = {**doc, "project": {**doc["project"], key: value}}
    try:
        same = yamlio.safe_load(out) == want
    except yaml.YAMLError:
        same = False
    if not same:
        raise ShipError(f"writing the {what} into info.yaml changed more than "
                        f"{key}; make its {key} a single line")
    return out


def clocked_info(text: str, spec: dict | None) -> str:
    """info.yaml `text` with project.clock_hz set to the spec's
    clock.operating_hz, by line so its comments stay. statelib leaves the
    signed-off passes fresh when operating_hz is declared or changed (#648),
    so harden/info.yaml can still carry the clock harden was constrained at;
    only the staged copy takes the clock the design runs at. A spec without
    operating_hz leaves `text` as it is (its clock_hz is period_ns's, which
    harden wrote and freshness tracks)."""
    clock = spec.get("clock") if isinstance(spec, dict) else None
    hz = clock.get("operating_hz") if isinstance(clock, dict) else None
    if isinstance(hz, bool) or not isinstance(hz, int) or hz <= 0:
        return text
    return _project_set(text, "clock_hz", hz, "clock")


def titled_info(text: str, spec: dict | None) -> str:
    """info.yaml `text` with project.title set to the spec's `title` (#662),
    the heading of TT's datasheet, by line so its comments stay. statelib
    leaves the signed-off passes fresh when title changes, so harden/info.yaml
    may still carry the top's name; only the staged copy needs the title. A
    spec without one leaves `text` as it is."""
    if not (isinstance(spec, dict) and spec.get("title") is not None):
        return text
    return _project_set(text, "title", ttlib.info_title(spec), "title")


_PIN_KEY = re.compile(r"(ui|uo|uio)\[[0-7]\]")


def pin_names(spec: dict | None) -> dict[str, str]:
    """The spec's `pin_names` ({'ui[0]': 'ROLL_SW'}): the signal on each TT
    pin, for TT's datasheet. A key that is not a ui/uo/uio bit or a name
    that is not one non-empty line raises (spec_lint refuses them too)."""
    names = spec.get("pin_names") if isinstance(spec, dict) else None
    if names is None:
        return {}
    if not isinstance(names, dict):
        raise ShipError("spec's pin_names is not a mapping of TT pin to name")
    for k, v in names.items():
        if not (isinstance(k, str) and _PIN_KEY.fullmatch(k)):
            raise ShipError(f"spec's pin_names key {k!r} is not a TT pin "
                            "(ui[0]..ui[7], uo[0]..uo[7], uio[0]..uio[7])")
        if not (isinstance(v, str) and v.strip() and "\n" not in v.strip()):
            raise ShipError(f"spec's pin_names {k} is {v!r}, not one line "
                            "naming its signal")
    return {k: " ".join(v.split()) for k, v in names.items()}



def named_info(text: str, spec: dict | None) -> str:
    """info.yaml `text` with each pinout entry the spec's `pin_names` names
    written as `NAME (what harden wrote)`, or NAME alone for an entry harden
    left blank, by line so its comments stay. The port stays in the entry,
    so tt_info_mismatch still finds it; an entry already naming NAME is
    kept. statelib leaves the signed-off passes fresh when pin_names
    changes, so only the staged copy carries the names. Run after
    `completed_info`, which writes a line for every pin."""
    names = pin_names(spec)
    if not names:
        return text
    try:
        doc = yamlio.safe_load(text)
    except yaml.YAMLError as exc:
        raise ShipError(f"info.yaml is not valid YAML: {exc}") from exc
    pin = doc.get("pinout") if isinstance(doc, dict) else None
    if not isinstance(pin, dict):
        raise ShipError("info.yaml has no pinout block to name the pins in")
    want = {}
    for key, name in names.items():
        entry = pin.get(key)
        entry = entry.strip() if isinstance(entry, str) else ""
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", entry):
            continue
        want[key] = f"{name} ({entry})" if entry else name
    if not want:
        return text
    lines = text.splitlines(keepends=True)
    head = next((i for i, l in enumerate(lines)
                 if re.match(r"pinout:\s*(#.*)?$", l)), None)
    end = len(lines) if head is None else next(
        (i for i in range(head + 1, len(lines))
         if re.match(r"[^\s#]", lines[i])), len(lines))
    done = set()
    for i in range(head + 1 if head is not None else 0, end):
        m = re.match(r"(\s+)(\"?)((?:ui|uo|uio)\[[0-7]\])\2:", lines[i])
        if head is None or not m or m.group(3) not in want:
            continue
        key = m.group(3)
        lines[i] = (f"{m.group(1)}{m.group(2)}{key}{m.group(2)}: "
                    f"{json.dumps(want[key], ensure_ascii=False)}\n")
        done.add(key)
    out = "".join(lines)
    try:
        same = done == set(want) and yamlio.safe_load(out) == {
            **doc, "pinout": {**pin, **want}}
    except yaml.YAMLError:
        same = False
    if not same:
        raise ShipError("naming info.yaml's pins changed more than their "
                        "entries; write its pinout block in block style, "
                        "one pin a line")
    return out


def info_source_files(repo: Path, first: str | None = None) -> list[str]:
    """info.yaml's project.source_files: the HDL files in repo/src, by name,
    `first` (when there) ahead of the rest."""
    src = Path(repo) / "src"
    names = sorted(p.name for p in src.iterdir()
                   if p.is_file() and p.suffix in HDL_SUFFIXES) if src.is_dir() else []
    return sorted(names, key=lambda n: n != first)


def staged_info(ws: Path, text: str, repo: Path, skill: str = "vde") -> str:
    """The info.yaml release stages from `text` into `repo` (whose src/ is
    already written): its author written (`stamped_info`), then what TT
    reads and harden does not write (`completed_info`, #645) - an msde
    tile's language is Analog, its project.v first among the sources."""
    ws = Path(ws)
    msde = skill == "msde"
    hdl = info_source_files(repo, Path(ANALOG_NETLIST).name if msde else None)
    spec = _load_spec(ws / ("top" if msde else "") / "spec" / "spec.yaml")
    return named_info(completed_info(titled_info(clocked_info(
        stamped_info(ws, text), spec), spec), {
        "description": info_description(spec),
        "language": "Analog" if msde else info_language(hdl),
        "source_files": hdl}), spec)


def stage(ws: Path, dest: Path, sign: dict,
          sources: dict | None = None) -> list[str]:
    """Write the TT repo tree for this tile at `dest`; return the paths
    written (relative to dest). It carries LICENSE (`license_source`) and,
    beside gds.yaml, the template's docs and test workflows
    (`template_workflows`). A workflow release staged and nobody edited is
    rewritten from the current template; any other is kept, except one edited
    after staging from an older template (`_refresh_generated`). `sources`,
    if given, gets tree path -> the workspace file it came from."""
    ws, dest = Path(ws), Path(dest)
    sources = {} if sources is None else sources
    harden = ws / "harden"
    src = dest / "src"
    src.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    copied: dict[str, Path] = {}

    def put(rel: str, data: bytes, source: str | None = None) -> None:
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        written.append(rel)
        sources[rel] = source

    def sub(v):
        # harden/config.json names its files `dir::<relative to harden/>`;
        # the TT repo's design dir is src/, so each moves there by name.
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        if not isinstance(v, str) or not v.startswith("dir::"):
            return v
        p = (harden / v[len("dir::"):]).resolve()
        if not p.is_file():
            return v
        if copied.setdefault(p.name, p) != p:
            raise ShipError(f"two files named {p.name} in harden/config.json: "
                            f"{copied[p.name]} and {p}")
        put(f"src/{p.name}", p.read_bytes(),
            Path(os.path.relpath(p, ws.resolve())).as_posix())
        return f"dir::{p.name}"

    cfg = json.loads((harden / "config.json").read_text(encoding="utf-8"))
    put("src/config.json",
        (json.dumps(sub(cfg), indent=2) + "\n").encode("utf-8"),
        "harden/config.json")
    sdc = harden / "constraints.sdc"
    if sdc.is_file() and "constraints.sdc" not in copied:
        put("src/constraints.sdc", sdc.read_bytes(), "harden/constraints.sdc")
    if (harden / "info.yaml").is_file():
        put("info.yaml", staged_info(
            ws, (harden / "info.yaml").read_text(encoding="utf-8"), dest)
            .encode("utf-8"), "harden/info.yaml")
    _stage_docs(ws, put, ws / "docs" / "info.md", ws / "spec" / "spec.yaml")
    top = sign["top_module"]
    for kind in ("gds", "lef"):
        f = ws / sign[kind]
        if f.is_file():
            put(f"{kind}/{top}.{kind}", f.read_bytes(), sign[kind])
    if (ws / sign["gl"]).is_file():
        put(f"gl/{top}.v", (ws / sign["gl"]).read_bytes(), sign["gl"])
    _stage_gl_test(ws, put, info_source_files(dest))
    lic, lic_src = license_source(ws, ws / "LICENSE")
    put("LICENSE", lic.read_bytes(), lic_src)
    wf = dest / ".github" / "workflows"
    current = _marked(default_workflow(
        tools_ref=sign.get("tt_support_tools"),
        verilog_path="gl/${{ steps.top_module.outputs.TOP_MODULE }}.v",
        gl_test_pdk=sign["open_pdks"], pdk=sign["pdk"])) if sign.get("open_pdks") else None
    mk = dest / "test" / "Makefile"
    extra = template_workflows(mk.read_text(encoding="utf-8")
                               if "test/Makefile" in sources else None)
    _refresh_generated(wf, [current, *extra.values()])
    # A workflow of the person's own means they keep the workflows: none
    # is added beside it. Otherwise each missing one is staged.
    if not any(_own(p.read_text(encoding="utf-8")) for p in wf.glob("*.y*ml")):
        if not (wf / "gds.yaml").exists():
            if current is None:
                raise ShipError("no open_pdks commit for the signed-off run, so "
                                "there is no PDK to run its gate-level test on")
            put(".github/workflows/gds.yaml", current.encode("utf-8"))
        for name, text in extra.items():
            if not (wf / name).exists():
                put(f".github/workflows/{name}", text.encode("utf-8"))
    return written


def _load_spec(path: Path) -> dict | None:
    """The spec at `path` as a dict, None when it is missing or unreadable."""
    try:
        spec = yamlio.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return spec if isinstance(spec, dict) else None


def _stage_docs(ws: Path, put, kept: Path, spec_path: Path) -> None:
    """docs/info.md: the block's own `kept`, else the one ttlib.info_md
    writes from its spec (#508). Nothing without either; ship_problems
    then refuses."""
    if kept.is_file():
        put("docs/info.md", kept.read_bytes(),
            kept.relative_to(ws).as_posix())
        return
    spec = _load_spec(spec_path)
    if spec is not None:
        put("docs/info.md", ttlib.info_md(spec).encode("utf-8"))


ENGINE_LIB = ENGINE_DIR / "lib"
_PADRESET_TTLIB_IMPORT = "from ttlib import PAD_RESET_LATENCY_NET\n"


def _engine_imports_text(text: str) -> set[str]:
    """The engine/lib modules this Python source imports by top-level name.
    TT's gl_test runner has only test/ on its path, not engine/lib."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif (isinstance(node, ast.ImportFrom) and node.module
              and not node.level):
            names.add(node.module.split(".")[0])
    return {n for n in names if (ENGINE_LIB / f"{n}.py").is_file()}


def _engine_imports(files) -> set[str]:
    names: set[str] = set()
    for f in files:
        names |= _engine_imports_text(Path(f).read_text(errors="replace"))
    return names


def standalone_padreset() -> str:
    """engine/lib/padreset.py for test/: the same helper with ttlib's net
    name written in, so the bench's pad_reset runs where engine/lib is not
    on the path (TT's gl_test job)."""
    text = (ENGINE_LIB / "padreset.py").read_text()
    if text.count(_PADRESET_TTLIB_IMPORT) != 1:
        raise ShipError("padreset.py no longer imports PAD_RESET_LATENCY_NET "
                        "from ttlib alone: update ttship.standalone_padreset")
    text = text.replace(
        _PADRESET_TTLIB_IMPORT,
        "# staged by chip-flow release: ttlib.PAD_RESET_LATENCY_NET\n"
        f"PAD_RESET_LATENCY_NET = {ttlib.PAD_RESET_LATENCY_NET!r}\n")
    if _engine_imports_text(text):
        raise ShipError("staged padreset.py still imports engine/lib modules")
    return text


def engine_helpers(tests: list[Path]) -> dict[str, str]:
    """{test/NAME.py: source} for each engine/lib module the Python files
    `tests` import (and the modules those import) that isn't already among
    them: TT's runner has only test/ on its path. padreset is
    standalone_padreset; any other module goes as it is, and one that
    imports ttlib (or a module this can't make standalone) is left out,
    so release's tt_gl_test_engine_import still refuses the tree."""
    have = {Path(t).name for t in tests}
    out: dict[str, str] = {}
    todo = sorted(_engine_imports(tests))
    while todo:
        name = todo.pop(0)
        rel = f"{name}.py"
        if rel in have or f"test/{rel}" in out:
            continue
        text = (standalone_padreset() if name == "padreset"
                else (ENGINE_LIB / rel).read_text())
        deeper = _engine_imports_text(text)
        if "ttlib" in deeper:
            continue
        out[f"test/{rel}"] = text
        todo.extend(sorted(deeper))
    return out


def _stage_gl_test(ws: Path, put, src_names: list[str]) -> None:
    """test/: tb/, the glsim harness and a Makefile that runs them on the
    netlist with GATES=yes and on src/ (`src_names`, the staged HDL) without
    it. Nothing when the block has no test modules or pin map; ship_problems
    then refuses."""
    tb = ws / "tb"
    spec_path = ws / "spec" / "spec.yaml"
    if not tb.is_dir() or not spec_path.is_file():
        return
    modules = cocotblib.test_modules(tb)
    spec = speclib.load_spec(spec_path)
    if not modules or not spec.get("tt_pins"):
        return
    try:
        harness = ttlib.generate_glsim_harness(spec)
    except ttlib.TTError as exc:
        raise ShipError(str(exc)) from exc
    for p in sorted(tb.iterdir()):
        if p.is_file():
            put(f"test/{p.name}", p.read_bytes(), f"tb/{p.name}")
    for rel, text in engine_helpers(sorted(tb.glob("*.py"))).items():
        put(rel, text.encode("utf-8"), f"engine/lib/{rel[len('test/'):]}")
    name = "glsim_harness.v"
    put(f"test/{name}", harness.encode("utf-8"))
    rtl = rtl_test_sources(spec, src_names, put)
    put("test/Makefile",
        gl_test_makefile(spec["top"], modules, name, rtl).encode("utf-8"))
    put("test/requirements.txt", TEST_REQUIREMENTS.encode("utf-8"))


def powered_project(ws: Path, top: str) -> str | None:
    """The analog template's src/project.v for an msde top: the hardened
    wrapper with VGND/VDPWR ports and the macros' power tied to them
    (ttlib.generate_tt_project). None unless top/spec/spec.yaml regenerates
    top/harden/<top>.v byte for byte, so it holds the same logic the gates
    signed and differs from it only in the power lines (#165)."""
    spec_path = Path(ws) / "top" / "spec" / "spec.yaml"
    wrapper = Path(ws) / "top" / "harden" / f"{top}.v"
    if not (spec_path.is_file() and wrapper.is_file()):
        return None
    try:
        spec = yamlio.safe_load(spec_path.read_text(encoding="utf-8")) or {}
        if (ttlib.wrapper_name(spec) != top
                or ttlib.generate_tt_wrapper(spec) != wrapper.read_text(encoding="utf-8")):
            return None
        return ttlib.generate_tt_project(spec)
    except (ttlib.TTError, yaml.YAMLError, KeyError, TypeError, ValueError):
        return None


def stage_analog(ws: Path, dest: Path, sign: dict,
                 sources: dict | None = None) -> list[str]:
    """Write an msde tile's TT analog-project tree at `dest`.

    gds/ and lef/ are the signed-off top's. src/ is the wrapper top_harden
    generated (as project.v, with the template's power ports and the macros'
    power ties when powered_project can derive them) and the macro
    blackboxes from top/macros, or the
    block's hand-kept tt/src/*.v instead when it has them, plus digital/rtl.
    info.yaml is tt/info.yaml, else top/harden/info.yaml, with its author
    written (`stamped_info`); docs/info.md is tt/docs/info.md, else
    ttlib.info_md of top/spec/spec.yaml; test/ is tt/test/*, else tb/*,
    with the engine/lib helpers they import (`engine_helpers`);
    LICENSE is tt/LICENSE, else the block's LICENSE, else the analog
    template's;
    the workflow is tt/workflows/*, else the custom_gds default; one already
    in the tree is kept or refreshed as stage() does. Also removes what only the digital
    template uses: src/config.json and the fpga workflow, which can't build a
    design with an analog macro."""
    ws, dest = Path(ws), Path(dest)
    sources = {} if sources is None else sources
    top = sign["top_module"]
    tt = ws / "tt"
    plan: dict[str, Path] = {}
    powered = None

    def want(rel: str, src: Path) -> None:
        if rel in plan and plan[rel].read_bytes() != src.read_bytes():
            raise ShipError(f"two different files for {rel}: {plan[rel]} and {src}")
        plan[rel] = src

    for kind in ("gds", "lef"):
        want(f"{kind}/{top}.{kind}", ws / sign[kind])
    kept = sorted((tt / "src").glob("*.v")) if (tt / "src").is_dir() else []
    if kept:
        for p in kept:
            want(f"src/{p.name}", p)
    else:
        want("src/project.v", ws / "top" / "harden" / f"{top}.v")
        powered = powered_project(ws, top)
        for p in sorted((ws / "top" / "macros").glob("*.v")):
            want(f"src/{p.name}", p)
    for p in sorted((ws / "digital" / "rtl").glob("*.v")):
        want(f"src/{p.name}", p)
    info = tt / "info.yaml"
    want("info.yaml", info if info.is_file() else ws / "top" / "harden" / "info.yaml")
    tests = tt / "test" if (tt / "test").is_dir() else ws / "tb"
    for p in sorted(tests.iterdir()) if tests.is_dir() else []:
        if p.is_file():
            want(f"test/{p.name}", p)
    helpers = engine_helpers(sorted(tests.glob("*.py"))) if tests.is_dir() else {}
    if (tt / "docs" / "info.md").is_file():
        want("docs/info.md", tt / "docs" / "info.md")
    missing = sorted(rel for rel, p in plan.items() if not p.is_file())
    if missing:
        raise ShipError("nothing to stage for " + ", ".join(missing)
                        + " - run top_harden first")
    written: list[str] = []
    for rel, p in plan.items():
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if rel == ANALOG_NETLIST and powered is not None:
            out.write_text(powered, encoding="utf-8")
        elif rel == "info.yaml":
            out.write_text(staged_info(ws, p.read_text(encoding="utf-8"),
                                       dest, "msde"), encoding="utf-8")
        else:
            shutil.copyfile(p, out)
        written.append(rel)
        sources[rel] = p.relative_to(ws).as_posix()
    for rel, text in helpers.items():
        (dest / rel).write_text(text, encoding="utf-8")
        written.append(rel)
        sources[rel] = f"engine/lib/{rel[len('test/'):]}"
    if "docs/info.md" not in plan:
        spec = _load_spec(ws / "top" / "spec" / "spec.yaml")
        if spec is not None:
            out = dest / "docs" / "info.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(ttlib.info_md(spec), encoding="utf-8")
            written.append("docs/info.md")
            sources["docs/info.md"] = None
    if not _has_power_pins(dest / ANALOG_NETLIST) and (ws / sign["gl"]).is_file():
        out = dest / "gl" / f"{top}.v"
        out.parent.mkdir(exist_ok=True)
        shutil.copyfile(ws / sign["gl"], out)
        written.append(f"gl/{top}.v")
        sources[f"gl/{top}.v"] = sign["gl"]
        verilog_path = "gl/${{ steps.top_module.outputs.TOP_MODULE }}.v"
    else:
        verilog_path = ANALOG_NETLIST
    lic, lic_src = license_source(ws, tt / "LICENSE", ws / "LICENSE")
    if lic_src is None:
        lic = ttlib.TT_DIR / "ttgf-analog-template" / "LICENSE"
    shutil.copyfile(lic, dest / "LICENSE")
    written.append("LICENSE")
    sources["LICENSE"] = lic_src
    wf = dest / ".github" / "workflows"
    kept_wf = sorted((tt / "workflows").glob("*.y*ml")) if (tt / "workflows").is_dir() else []
    current = _marked(default_workflow(tools_ref=sign.get("tt_support_tools"),
                                       verilog_path=verilog_path, pdk=sign["pdk"]))
    _refresh_generated(wf, current)
    if not any(wf.glob("*.y*ml")):
        wf.mkdir(parents=True, exist_ok=True)
        for p in kept_wf:
            shutil.copyfile(p, wf / p.name)
            written.append(f".github/workflows/{p.name}")
        if not kept_wf:
            (wf / "gds.yaml").write_text(current, encoding="utf-8")
            written.append(".github/workflows/gds.yaml")
    (dest / "src" / "config.json").unlink(missing_ok=True)
    (wf / "fpga.yaml").unlink(missing_ok=True)
    return written


# --------------------------------------------------------------- checking

def _jobs(repo: Path):
    """(workflow file, [its steps]) for every job in repo's workflows."""
    for wf in sorted((repo / ".github" / "workflows").glob("*.y*ml")):
        doc = yamlio.safe_load(wf.read_text(encoding="utf-8")) or {}
        for job in (doc.get("jobs") or {}).values():
            yield wf.relative_to(repo).as_posix(), [
                s for s in (job or {}).get("steps") or [] if isinstance(s, dict)]


def _steps(repo: Path):
    """(workflow file, step) for every step in repo's workflows."""
    for wf in sorted((repo / ".github" / "workflows").glob("*.y*ml")):
        doc = yamlio.safe_load(wf.read_text(encoding="utf-8")) or {}
        for job in (doc.get("jobs") or {}).values():
            for step in (job or {}).get("steps") or []:
                if isinstance(step, dict):
                    yield wf.relative_to(repo).as_posix(), step


def _parse_uses(uses: str):
    """(subaction or '', ref) for a tt-gds-action step, else None."""
    m = re.match(rf"^{re.escape(ACTION)}(?:/([\w-]+))?@(\S+)$", uses.strip())
    return (m.group(1) or "", m.group(2)) if m else None


def _same_commit(a: str | None, b: str | None) -> bool:
    if not a or not b or not _SHA.match(a) or not _SHA.match(b):
        return False
    return a.startswith(b) or b.startswith(a)


def _resolve_path(path: str, top: str | None) -> str | None:
    """A workflow path input with its expressions substituted: the TT
    workflow's top-module output is info.yaml's top_module; any other
    expression cannot be resolved here (None)."""
    def rep(m):
        if m.group(1).endswith("TOP_MODULE") and top:
            return top
        raise KeyError(m.group(1))
    try:
        return _EXPR.sub(rep, path)
    except KeyError:
        return None


def _has_power_pins(path: Path) -> bool:
    """What TT's precheck asks of the netlist (precheck.py power_pin_check)."""
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    text = _COMMENT.sub("", text).replace("VPWR", "VDPWR")
    return "VGND" in text and "VDPWR" in text


_LEF_PIN = re.compile(r"^\s*PIN\s+(\S+)", re.M)
_DIRECTION = re.compile(r"\b(input|output|inout)\b")
_RANGE = re.compile(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]")
_ANY_RANGE = re.compile(r"\[[^\]]*\]")
_LAST_NAME = re.compile(r"([A-Za-z_][\w$]*)\s*$")


def _power_name(name: str) -> str:
    # TT's pin_check reads VPWR as VDPWR (precheck.py power_pin_check)
    return "VDPWR" if name == "VPWR" else name


def lef_pins(text: str) -> set[str]:
    """The PIN names of a LEF macro, one per bit (`ui_in[0]`)."""
    return {_power_name(n.replace("\\", ""))
            for n in _LEF_PIN.findall(text)}


def _balanced(text: str, i: int) -> int | None:
    """The index just past the `)` closing the `(` at text[i]."""
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "(":
            depth += 1
        elif text[j] == ")":
            depth -= 1
            if depth == 0:
                return j + 1
    return None


def _port_bits(name: str, rng: tuple | None) -> list[str]:
    if rng is None:
        return [name]
    hi, lo = int(rng[0]), int(rng[1])
    step = 1 if hi >= lo else -1
    return [f"{name}[{b}]" for b in range(lo, hi + step, step)]


def module_ports(text: str, top: str) -> tuple[set[str], set[str]] | None:
    """The ports of Verilog module `top`, one per bit, and the names of
    ports whose width this can't read (a parameter range); None when the
    text declares no module `top`."""
    text = _COMMENT.sub("", text)
    text = re.sub(r"\(\*.*?\*\)", "", text, flags=re.S)
    m = re.search(rf"\bmodule\s+{re.escape(top)}\b\s*", text)
    if not m:
        return None
    i = m.end()
    if text.startswith("#", i):
        k = text.find("(", i)
        end = _balanced(text, k) if k >= 0 else None
        if end is None:
            return None
        i = end
        while i < len(text) and text[i].isspace():
            i += 1
    if not text.startswith("(", i):
        return set(), set()
    end = _balanced(text, i)
    if end is None:
        return None
    entries = [e.strip() for e in text[i + 1:end - 1].split(",")]
    entries = [e for e in entries if e]
    ansi = any(_DIRECTION.search(e) for e in entries)
    body = text[end:text.find("endmodule", end)]
    bits: set[str] = set()
    unread: set[str] = set()
    rng = None
    decl = ""
    for e in entries:
        name = _LAST_NAME.search(e)
        if not name:
            continue
        name = name.group(1)
        if ansi:
            if _DIRECTION.search(e):
                decl = e
                r = _RANGE.search(e)
                rng = r.groups() if r else None
                if not r and _ANY_RANGE.search(e):
                    rng = "?"
        else:
            d = re.search(rf"\b(?:input|output|inout)\b([^;]*?)"
                          rf"\b{re.escape(name)}\b[^;]*;", body)
            decl = d.group(1) if d else ""
            r = _RANGE.search(decl)
            rng = r.groups() if r else None
            if not r and _ANY_RANGE.search(decl):
                rng = "?"
        name = _power_name(name)
        if rng == "?":
            unread.add(name)
        else:
            bits.update(_port_bits(name, rng))
    return bits, unread


def _some(names: list[str], most: int = 12) -> str:
    """Up to ``most`` names, then how many more."""
    if len(names) <= most:
        return ", ".join(names)
    return f"{', '.join(names[:most])} and {len(names) - most} more"


def _ports_problems(repo: Path, where: str, rel: str, sign: dict,
                    rec: dict) -> list[str]:
    """The ports of the shipped msde netlist's top module against the PIN
    names of the LEF that ships beside it (#506): TT wires the tile by the
    LEF, so a port only the netlist has is a pin nothing connects."""
    top = sign.get("top_module")
    lef = rec.get("lef_path")
    if not top or not lef or not (repo / lef).is_file():
        return []   # tt_lef_missing already says so
    ports = module_ports((repo / rel).read_text(errors="replace"), top)
    if ports is None:
        return [f"tt_ports_mismatch: {where} ships {rel}, which declares no "
                f"module {top}, the signed-off top"]
    bits, unread = ports
    pins = lef_pins((repo / lef).read_text(errors="replace"))
    pins = {p for p in pins if p.split("[")[0] not in unread}
    only_v = sorted(bits - pins)
    only_lef = sorted(pins - bits)
    if not (only_v or only_lef):
        return []
    said = []
    if only_v:
        said.append(f"ports not in {lef}: {_some(only_v)}")
    if only_lef:
        said.append(f"{lef} pins not in the module: {_some(only_lef)}")
    return [f"tt_ports_mismatch: {where} ships {rel}, whose module {top} "
            f"differs from the signed-off LEF - {'; '.join(said)} (VPWR "
            "read as VDPWR)"]


def _netlist_problems(repo: Path, where: str, raw: str | None, sign: dict,
                      rec: dict) -> list[str]:
    """A custom_gds step's verilog_path against the signoff."""
    if not raw:
        return [f"tt_verilog_missing: {where} has no verilog_path, so custom_gds "
                "ships an empty .v and TT's precheck fails (\"Verilog doesn't "
                "contain VGND\") - remove the workflow from the tree so release "
                "stages one, or set verilog_path"]
    rel = _resolve_path(raw, sign.get("top_module"))
    digest = _sha256(repo / rel) if rel else None
    rec["verilog_path"] = rel
    rec["verilog_sha256"] = digest
    if digest is None:
        return [f"tt_verilog_missing: {where} ships verilog_path {raw!r}, which "
                "is not a file in the repo"]
    if not _has_power_pins(repo / rel):
        return [f"tt_verilog_unpowered: {where} ships {rel} with no VGND or no "
                "VPWR/VDPWR, which TT's precheck fails - it must be the powered "
                "netlist"]
    if sign.get("gl_is_shipped"):
        if digest != sign.get("gl_sha256"):
            return [f"tt_verilog_mismatch: {where} ships {rel} (sha256 "
                    f"{digest[:12]}), not the signed-off {sign.get('gl')} "
                    f"({(sign.get('gl_sha256') or 'none')[:12]})"]
        rec["glsim_sha256"] = sign.get("glsim_gl_sha256")
        if digest != sign.get("glsim_gl_sha256"):
            return [f"tt_verilog_not_simulated: {rel} (sha256 {digest[:12]}) is "
                    "not the netlist glsim's report says it simulated "
                    f"({(sign.get('glsim_gl_sha256') or 'none')[:12]}) - run "
                    "the glsim gate"]
    elif rel != ANALOG_NETLIST and digest != sign.get("gl_sha256"):
        return [f"tt_verilog_mismatch: {where} ships {rel} (sha256 {digest[:12]}), "
                f"neither {ANALOG_NETLIST} nor the signed-off {sign.get('gl')}"]
    elif rel == ANALOG_NETLIST:
        return _ports_problems(repo, where, rel, sign, rec)
    return []


def _gl_test_problems(repo: Path, sign: dict, ships_custom_gds: bool) -> list[str]:
    """The test job of a custom_gds workflow: TT's gl_test action can't run,
    any PDK it installs must be the signoff's, and a vde tile must have one."""
    if not ships_custom_gds:
        return []
    problems = []
    pinned = False
    ran = False
    for wf, step in _steps(repo):
        uses = str(step.get("uses", ""))
        parsed = _parse_uses(uses)
        where = f"{wf} ({step.get('name') or uses})"
        if parsed and parsed[0] == "gl_test":
            problems.append(
                f"tt_gl_test_no_pdk: {where} runs gl_test, which reads "
                "PDK_VERSION from pdk.json; custom_gds writes none, so it asks "
                "ciel for `null` - install the signoff PDK in a job of its own")
        if re.match(rf"^{re.escape(CIEL_ACTION)}@", uses):
            version = str((step.get("with") or {}).get("pdk_version") or "")
            if _same_commit(version, sign.get("open_pdks")):
                pinned = True
            else:
                problems.append(
                    f"tt_gl_pdk_mismatch: {where} installs PDK {version!r}, "
                    f"signed off on open_pdks {sign.get('open_pdks')}")
        if "GATES=yes" in str(step.get("run", "")):
            ran = True
    if not sign.get("gl_is_shipped"):
        return problems
    if not (ran and pinned):
        problems.append(
            "tt_gl_test_missing: no workflow installs the signoff PDK with "
            f"{CIEL_ACTION} and runs `GATES=yes make`, so nothing tests the "
            "shipped netlist on the PDK it was signed off on")
    if not (repo / "test" / "Makefile").is_file():
        problems.append(
            "tt_gl_test_missing: no test/Makefile - the block has no tb/test_*.py "
            "or no tt_pins, so there is nothing to run on the shipped netlist")
    return problems


def _test_import_problems(repo: Path) -> list[str]:
    """test/*.py run on TT's runner with only test/ on the path: an import
    of an engine/lib module test/ doesn't carry dies there (it passes here,
    where glsim puts engine/lib on the path)."""
    test = repo / "test"
    problems = []
    for f in sorted(test.glob("*.py")) if test.is_dir() else []:
        missing = sorted(n for n in _engine_imports([f])
                         if not (test / f"{n}.py").is_file())
        if missing:
            problems.append(
                f"tt_gl_test_engine_import: test/{f.name} imports "
                f"{', '.join(missing)} from chip-flow's engine/lib, which "
                "TT's runner does not have - the test job dies on "
                "ModuleNotFoundError before any test runs")
    return problems


# the old GL-only test/Makefile: any make without GATES=yes stops here
_GATES_GUARD = re.compile(r"^\s*\$\(error\b[^\n]*GATES=yes", re.M)
_SHELL_SEP = re.compile(r"&&|\|\||[;|&\n]")
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")


def _bare_makes(run: str, env_gates: bool) -> list[str]:
    """The make commands in a run step that reach make without GATES=yes:
    no prefix of their own, no step env, no earlier export in the step."""
    bare = []
    exported = env_gates
    for line in run.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for cmd in _SHELL_SEP.split(line):
            words = cmd.split()
            if words[:1] == ["export"]:
                exported = exported or "GATES=yes" in words[1:]
                continue
            if words[:1] == ["env"]:
                words = words[1:]
            assigns = []
            while words and _ASSIGN.match(words[0]):
                assigns.append(words.pop(0))
            if words and words[0].rsplit("/", 1)[-1] == "make":
                if "GATES=yes" not in assigns and not exported:
                    bare.append(cmd.strip())
    return bare


def _gl_make_problems(repo: Path) -> list[str]:
    """Every make in a job that runs the netlist test (any step of it with
    GATES=yes) carries GATES=yes too, or the step sets it: a bare make there
    runs test/Makefile's RTL branch on src/ and passes without testing the
    netlist. A test/Makefile staged with the old GATES guard (no RTL branch)
    dies on any make without it, a `make clean` included (#551), so with
    that one every run step of every staged workflow is held to it."""
    mk = repo / "test" / "Makefile"
    if not mk.is_file():
        return []
    guarded = bool(_GATES_GUARD.search(mk.read_text(encoding="utf-8")))
    problems = []
    for wf, steps in _jobs(repo):
        def gates(step):
            env = step.get("env") or {}
            return str(env.get("GATES", "")).strip() == "yes"
        if not guarded and not any(gates(s) or "GATES=yes" in str(s.get("run", ""))
                                   for s in steps):
            continue
        for step in steps:
            where = f"{wf} ({step.get('name') or step.get('uses') or 'run'})"
            for cmd in _bare_makes(str(step.get("run", "")), gates(step)):
                problems.append(
                    f"tt_gl_make_unguarded: {where} runs `{cmd}` without "
                    "GATES=yes, " + (
                        "and test/Makefile stops any make without it"
                        if guarded else
                        "so in the job that tests the netlist it runs "
                        "test/Makefile's RTL branch on src/ instead") +
                    " - prefix it `GATES=yes`")
    return problems


def _png_report_problems(repo: Path) -> list[str]:
    """Each custom_gds step needs a later step that reports the optional PNG:
    the action itself lets the render fail with the job still green."""
    problems = []
    pending: dict[str, str] = {}
    for wf, step in _steps(repo):
        parsed = _parse_uses(str(step.get("uses", "")))
        if parsed and parsed[0] == "custom_gds":
            pending[wf] = f"{wf} ({step.get('name') or step['uses']})"
        run = str(step.get("run", ""))
        if PNG_ARTIFACT in run and "GITHUB_STEP_SUMMARY" in run:
            pending.pop(wf, None)
    for where in pending.values():
        problems.append(
            f"tt_png_unreported: {where} lets its PNG render fail quietly, and "
            f"no later step reports whether {PNG_ARTIFACT} exists - stage the "
            "workflow again, or add ttship.PNG_REPORT_STEP")
    return problems


def _author_problems(repo: Path) -> list[str]:
    """A tree is not ready for a public repo without an author in info.yaml."""
    info = repo / "info.yaml"
    if not info.is_file():
        return [f"tt_author_blank: no info.yaml in {repo}"]
    try:
        doc = yamlio.safe_load(info.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [f"tt_author_blank: info.yaml is not valid YAML: {exc}"]
    if not _project_author(doc):
        return ["tt_author_blank: info.yaml's project.author is blank - "
                "staging writes it from spec.yaml or the flow default"]
    return []


TT_SUPPORT_TOOLS = ENGINE_DIR / "reference" / "tt" / "tt-support-tools"
TT_MODULE_RE = re.compile(r"(?:^|[\s])module[\s]{1,}([\w]+)")


@functools.lru_cache(maxsize=None)
def _tt_tile_sizes(pdk: str) -> dict:
    """TT's tile sizes for `pdk`, from the vendored tech/ (VENDORED.md)."""
    return yamlio.safe_load((TT_SUPPORT_TOOLS / "tech" / pdk / "tile_sizes.yaml")
                          .read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=None)
def _tt_project_info():
    """The vendored tt-support-tools project_info module (VENDORED.md)."""
    import importlib.util
    path = TT_SUPPORT_TOOLS / "project_info.py"
    spec = importlib.util.spec_from_file_location("tt_project_info", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tt_info_errors(repo: Path, pdk: str = "gf180mcuD") -> list[str]:
    """What TT's own loader says of repo/info.yaml (#645): tt-support-tools'
    ProjectInfo on it with the PDK's tile sizes, then project.py's two
    source checks - each source_files entry is a file in src/, and exactly
    one of them declares top_module. [] when TT would load it."""
    repo = Path(repo)
    try:
        doc = yamlio.safe_load((repo / "info.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        return [f"info.yaml can't be read: {exc}"]
    if not isinstance(doc, dict):
        return ["info.yaml is not a mapping"]
    pi = _tt_project_info()
    try:
        info = pi.ProjectInfo(doc, _tt_tile_sizes(pdk))
    except pi.ProjectYamlError as exc:
        return list(exc.errors)
    except (AttributeError, TypeError, ValueError) as exc:
        return [f"ProjectInfo can't read it: {exc}"]
    if getattr(info, "language", "") == "Wokwi":
        return []
    errors: list[str] = []
    found: list[str] = []
    for name in info.source_files:
        if not isinstance(name, str) or "*" in name:
            errors.append(f"source_files entry {name!r} is not one file name")
            continue
        try:
            text = (repo / "src" / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            errors.append(f"{name} doesn't exist in the repo (src/{name})")
            continue
        if any(m.group(1) == info.top_module
               for line in text.splitlines() for m in TT_MODULE_RE.finditer(line)):
            found.append(name)
    if not errors and len(found) != 1:
        errors.append(
            f"top module '{info.top_module}' is declared in "
            + (f"{len(found)} source files ({', '.join(found)})" if found
               else "none of the project's source files"))
    return errors


def _info_problems(repo: Path, spec: dict | None) -> list[str]:
    """What TT reads beside the GDS (#508): info.yaml's clock_hz and a
    pinout line on every bit tt_pins uses, each as the spec says, a
    docs/info.md and a test/ with a file in it, and an info.yaml TT's own
    ProjectInfo loads (tt_info_rejected, #645). Without `spec` only what
    needs none is checked."""
    problems: list[str] = []

    def lack(what: str) -> None:
        problems.append(f"tt_info_incomplete: {what}")

    try:
        doc = yamlio.safe_load((repo / "info.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        doc = None
    if not isinstance(doc, dict):
        lack("no readable info.yaml")
        doc = {}
    project, pinout = ({} if not isinstance(doc.get(k), dict) else doc[k]
                       for k in ("project", "pinout"))
    hz = project.get("clock_hz")
    if isinstance(hz, bool) or not isinstance(hz, int):
        lack(f"info.yaml's project.clock_hz is {hz!r}, not a whole number "
             "of hertz - stage it from a harden that wrote it")
    elif spec is not None and hz != ttlib.info_clock_hz(spec):
        problems.append(
            f"tt_info_mismatch: info.yaml's project.clock_hz is {hz}, the "
            f"spec's clock is {ttlib.info_clock_hz(spec)} Hz "
            "(clock.operating_hz, else round(1e9 / clock.period_ns))")
    if isinstance(spec, dict) and spec.get("title") is not None \
            and project.get("title") != ttlib.info_title(spec):
        problems.append(
            f"tt_info_mismatch: info.yaml's project.title is "
            f"{project.get('title')!r}, the spec's title is "
            f"{ttlib.info_title(spec)!r} - stage it again")
    for key, names in (ttlib.tt_pinout_ports(spec) if spec else {}).items():
        entry = pinout.get(key)
        if not isinstance(entry, str) or not entry.strip():
            lack(f"info.yaml has no pinout entry for {key}, which tt_pins "
                 f"maps {', '.join(label for _, label in names)} to")
            continue
        for name, label in names:
            if not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", entry):
                problems.append(
                    f"tt_info_mismatch: info.yaml's pinout {key} is "
                    f"{entry!r}, without {name}, which tt_pins maps "
                    f"{label} to it")
    try:
        doc_md = (repo / "docs" / "info.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        doc_md = ""
    if not doc_md.strip():
        lack("docs/info.md is missing or empty")
    test = repo / "test"
    if not (test.is_dir() and any(p.is_file() for p in test.rglob("*"))):
        lack("test/ has no file in it")
    if isinstance(doc.get("project"), dict):
        problems += [f"tt_info_rejected: TT's ProjectInfo refuses info.yaml: "
                     f"{err} - stage it again, which writes yaml_version, "
                     "description, language, source_files and blank pins; "
                     "what staging doesn't write (tiles, top_module) "
                     "goes in harden's info.yaml"
                     for err in tt_info_errors(repo)]
    return problems


def ship_problems(repo: Path, sign: dict,
                  spec: dict | None = None) -> tuple[list[str], dict]:
    """(problems, shipped) for the workflows in `repo` against `sign`. A
    problem is "<rule>: <message>"; `shipped` records what each shipping
    step would produce, for the release record. `spec` is the spec the
    tile was hardened from, which info.yaml is held to."""
    repo = Path(repo)
    problems: list[str] = []
    shipped: list[dict] = []
    for wf, step in _steps(repo):
        parsed = _parse_uses(str(step.get("uses", "")))
        if parsed is None:
            continue
        sub, ref = parsed
        with_ = {k: str(v) for k, v in (step.get("with") or {}).items()}
        where = f"{wf} ({step.get('name') or step['uses']})"
        if sub == "":
            defaults = ACTION_DEFAULTS.get(ref)
            if defaults is None:
                problems.append(
                    f"tt_action_unknown: {where} uses {ACTION}@{ref}, whose "
                    "defaults chip-flow does not know (engine/lib/ttship.py "
                    "ACTION_DEFAULTS) - so what it installs is unknown")
                shipped.append({"workflow": wf, "mode": "reharden", "ref": ref})
                continue
            ll = with_.get("librelane-version", defaults["librelane-version"])
            tools = with_.get("tools-ref", defaults["tools-ref"])
            pdk = sign.get("librelane_pdk") if ll == sign.get("librelane") else None
            rec = {"workflow": wf, "mode": "reharden", "ref": ref,
                   "librelane": ll, "open_pdks": pdk, "tt_support_tools": tools}
            shipped.append(rec)
            if ll != sign.get("librelane"):
                problems.append(
                    f"tt_librelane_mismatch: {where} re-hardens with LibreLane "
                    f"{ll}, signed off with {sign.get('librelane')} - set "
                    f"`librelane-version: {sign.get('librelane')}`, or ship "
                    "the signed-off GDS with custom_gds")
            elif not _same_commit(pdk, sign.get("open_pdks")):
                problems.append(
                    f"tt_pdk_mismatch: {where} re-hardens on the PDK LibreLane "
                    f"{ll} fetches (open_pdks {pdk}), signed off on open_pdks "
                    f"{sign.get('open_pdks')}; the action cannot pin a PDK - "
                    "ship the signed-off GDS with custom_gds")
            if not _same_commit(tools, sign.get("tt_support_tools")):
                problems.append(
                    f"tt_tools_mismatch: {where} uses tt-support-tools "
                    f"{tools}, signed off with the vendored "
                    f"{sign.get('tt_support_tools')} - set `tools-ref` to it")
        elif sub == "custom_gds":
            top = with_.get("top_module")
            top = _resolve_path(top, sign.get("top_module")) if top else None
            rec = {"workflow": wf, "mode": "custom_gds", "ref": ref,
                   "top_module": top, "pdk": with_.get("pdk")}
            if top != sign.get("top_module"):
                problems.append(
                    f"tt_top_mismatch: {where} ships top_module {top}, "
                    f"signed off {sign.get('top_module')}")
            if with_.get("pdk") != sign.get("pdk"):
                problems.append(
                    f"tt_pdk_mismatch: {where} ships for PDK "
                    f"{with_.get('pdk')}, signed off on {sign.get('pdk')}")
            for kind in ("gds", "lef"):
                raw = with_.get(f"{kind}_path")
                rel = _resolve_path(raw, sign.get("top_module")) if raw else None
                digest = _sha256(repo / rel) if rel else None
                rec[f"{kind}_path"] = rel
                rec[f"{kind}_sha256"] = digest
                if digest is None:
                    problems.append(
                        f"tt_{kind}_missing: {where} ships {kind}_path "
                        f"{raw!r}, which is not a file in the repo")
                elif digest != sign.get(f"{kind}_sha256"):
                    problems.append(
                        f"tt_{kind}_mismatch: {where} ships {rel} (sha256 "
                        f"{digest[:12]}), not the signed-off {sign.get(kind)} "
                        f"({(sign.get(f'{kind}_sha256') or 'none')[:12]})")
            problems.extend(_netlist_problems(
                repo, where, with_.get("verilog_path"), sign, rec))
            shipped.append(rec)
    if not any(s["mode"] in ("reharden", "custom_gds") for s in shipped):
        problems.append(
            f"tt_not_shipped: no workflow under {repo}/.github/workflows "
            f"ships the tile ({ACTION}@<ref> or {ACTION}/custom_gds@<ref>)")
    problems.extend(_gl_test_problems(
        repo, sign, any(s["mode"] == "custom_gds" for s in shipped)))
    # every staged workflow, stock or kept, vde or msde (#507): a kept
    # msde workflow's custom_gds step hides a failed render the same way
    problems.extend(_png_report_problems(repo))
    problems.extend(_gl_make_problems(repo))
    problems.extend(_test_import_problems(repo))
    problems.extend(_author_problems(repo))
    problems.extend(_info_problems(repo, spec))
    return problems, {"steps": shipped}


def gds_top_cells(path: Path) -> set[str] | None:
    """The top cells of a GDSII stream (cells no other cell places), read
    record by record with no layout tool; None when it is not GDSII."""
    defined: set[str] = set()
    placed: set[str] = set()
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    i, n = 0, len(data)
    while i + 4 <= n:
        size = int.from_bytes(data[i:i + 2], "big")
        if size < 4 or i + size > n:
            return None
        rec = data[i + 2]
        if rec in (0x06, 0x12):          # STRNAME, SNAME
            name = data[i + 4:i + size].rstrip(b"\0").decode(
                "ascii", "replace")
            (defined if rec == 0x06 else placed).add(name)
        elif rec == 0x04:                # ENDLIB
            return defined - placed
        i += size
    return None


def _committed_gds_problems(ws: Path, repo: Path, sign: dict) -> list[str]:
    """Every .gds the block keeps under its own gds/ and tt/ (outside the
    staged repo) that holds the signed-off top must be the signoff
    harden's GDS (#548): an assemble step that commits gds/ can leave an
    older harden's tile there after a new harden."""
    top, want = sign.get("top_module"), sign.get("gds_sha256")
    staged = repo.resolve()
    problems = []
    for sub in ("gds", "tt"):
        root = ws / sub
        if not root.is_dir():
            continue
        for gds in sorted(root.rglob("*.gds")):
            res = gds.resolve()
            if not gds.is_file() or res == staged or staged in res.parents:
                continue
            digest = _sha256(gds)
            if digest == want:
                continue
            tops = gds_top_cells(gds)
            ours = (top in tops) if tops is not None else gds.stem == top
            if not ours:
                continue
            rel = gds.relative_to(ws).as_posix()
            problems.append(
                f"tt_gds_mismatch: {rel} holds top cell {top} but is not "
                f"the signed-off {sign.get('gds')} (sha256 {digest[:12]} "
                f"vs {(want or 'none')[:12]}) - copy the signoff harden's "
                "GDS over it, or remove it")
    return problems


def release_check(ws: Path, repo: Path | None = None, pdk_hash=None,
                  skill: str = "vde") -> tuple[list[str], dict]:
    """Stage the TT repo for a hardened tile and check what its workflows
    ship against the signoff. (problems, record)."""
    ws = Path(ws)
    repo = Path(repo) if repo else ws / "release" / "tt"
    sources: dict = {}
    try:
        sign = signoff(ws, pdk_hash=pdk_hash, harden=HARDEN_DIR[skill])
        staged = (stage_analog if skill == "msde" else stage)(ws, repo, sign, sources)
    except AuthorUnsetError as exc:
        return [f"tt_author_unset: {exc}"], {}
    except AuthorError as exc:
        return [f"tt_author_blank: {exc}"], {}
    except WorkflowEditedError as exc:
        return [f"tt_workflow_edited_stale: {exc}"], {}
    except ShipError as exc:
        return [f"tt_no_signoff: {exc}"], {}
    spec = _load_spec(ws / ("top" if skill == "msde" else "") / "spec"
                      / "spec.yaml")
    problems, shipped = ship_problems(repo, sign, spec)
    problems.extend(_committed_gds_problems(ws, repo, sign))
    try:
        repo_rel = repo.resolve().relative_to(ws.resolve()).as_posix()
    except ValueError:
        repo_rel = str(repo)
    return problems, {"repo": repo_rel, "staged": sorted(staged),
                      "sources": sources, "signoff": sign,
                      "shipped": shipped["steps"]}
