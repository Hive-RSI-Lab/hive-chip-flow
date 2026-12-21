"""The tile's power feed to a hard macro, solved for its current (#700).

check_top_harden's other gates see the top's power grid only through
LibreLane's own IR report, which loads the standard cells and never the
analog macro: a macro that draws milliamps through one stripe passes. Here
OpenROAD's PSM writes each supply net of the final ODB as a resistor
netlist (write_pg_spice; no liberty is needed, the macro is marked with a
power of its own and nothing else draws). The netlist is solved again
here with the macro's supply current shared over the grid nodes its pin
ties to, every full-height port of the net held at its rail at both ends,
and each wire and via segment held to engine/reference/em_limits.yaml and
the worst drop at the macro to the signoff IR budget.

A segment's width comes from its own resistance (W = sheet * L / R, the
same number PSM made R from) and a via's cut count from its resistance
over one cut's (em_limits.yaml's cut_ohm). Nothing here is a pass by
default: a grid PSM can't write, a net with no full-height port, a macro
pin no source reaches or a layer em_limits.yaml doesn't rate raises
FeedError, and the caller refuses.
"""
from __future__ import annotations

import re
from pathlib import Path

import emirlib
import layoutlib

PSM_TIMEOUT_S = 900.0
NODE_RE = re.compile(r"^(Node|BPinNode|ITermNode)_([A-Za-z]+\d+)_(-?\d+)_(-?\d+)$")
R_RE = re.compile(r"^R\S*\s+(\S+)\s+(\S+)\s+R=(\S+)\s*$", re.I)
I_RE = re.compile(r"^I\S*\s+(\S+)\s+(\S+)\s+DC\s+(\S+)", re.I)


class FeedError(Exception):
    """The feed could not be solved; the gate did not run."""


def probe_tcl(odb: Path, instance: str, nets: list[str], out_dir: Path) -> str:
    """The OpenROAD script: the die, the layers' sheet resistance, each
    net's port boxes, then each net's PSM netlist with only `instance`
    drawing (its ITermNode is then the netlist's one current source)."""
    lines = [
        f"read_db {{{odb}}}",
        "set b [ord::get_db_block]",
        "set d [$b getDieArea]",
        'puts "FEED_DBU [$b getDbUnitsPerMicron]"',
        'puts "FEED_DIE [$d xMin] [$d yMin] [$d xMax] [$d yMax]"',
        "foreach l [[ord::get_db_tech] getLayers] {",
        '  puts "FEED_LAYER [$l getName] [$l getType] [$l getResistance]"',
        "}",
        f"if {{[$b findInst {{{instance}}}] eq \"NULL\"}} {{",
        f'  puts "FEED_NO_INST"; exit 1',
        "}",
    ]
    for net in nets:
        lines += [
            f"set n [$b findNet {{{net}}}]",
            f'if {{$n eq "NULL"}} {{ puts "FEED_NO_NET {net}"; exit 1 }}',
            "foreach bt [$n getBTerms] { foreach bp [$bt getBPins] {",
            "  foreach bx [$bp getBoxes] {",
            f'    puts "FEED_PORT {net} [[$bx getTechLayer] getName] '
            '[$bx xMin] [$bx yMin] [$bx xMax] [$bx yMax]"',
            "} } }",
            f"set_pdnsim_net_voltage -net {{{net}}} -voltage 1.0",
        ]
    lines.append(f"set_pdnsim_inst_power -inst {{{instance}}} -power 1.0")
    for net in nets:
        lines += [f"analyze_power_grid -net {{{net}}}",
                  f"write_pg_spice -net {{{net}}} {{{out_dir / (net + '.sp')}}}"]
    lines.append('puts "FEED_END"')
    return "\n".join(lines) + "\n"


def probe(odb: Path, instance: str, nets: list[str], out_dir: Path) -> dict:
    """{dbu, die: (x0, y0, x1, y1), sheet: {layer: ohm/sq}, ports: {net:
    [(layer, x0, y0, x1, y1)]}, netlists: {net: text}} of the final ODB."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for net in nets:
        layoutlib.fresh(out_dir / f"{net}.sp")
    tcl = out_dir / "feed.tcl"
    tcl.write_text(probe_tcl(odb.resolve(), instance, nets, out_dir.resolve()),
                   encoding="utf-8")
    try:
        proc = layoutlib.run_eda(["openroad", "-no_splash", "-no_init",
                                  "-exit", str(tcl.resolve())], cwd=out_dir,
                                 timeout=PSM_TIMEOUT_S)
    except layoutlib.LayoutError as exc:
        raise FeedError(str(exc)) from exc
    out = (proc.stdout or "") + (proc.stderr or "")
    (out_dir / "feed.log").write_text(out, encoding="utf-8")
    if "FEED_NO_INST" in out:
        raise FeedError(f"the final ODB has no instance {instance}")
    if proc.returncode != 0 or "FEED_END" not in out:
        raise FeedError(f"OpenROAD's PSM did not write the power grid of "
                        f"{odb.name} (exit {proc.returncode}): {out[-1500:]}")
    facts: dict = {"sheet": {}, "ports": {n: [] for n in nets}, "netlists": {}}
    for line in out.splitlines():
        tok = line.split()
        if not tok:
            continue
        if tok[0] == "FEED_DBU":
            facts["dbu"] = int(tok[1])
        elif tok[0] == "FEED_DIE":
            facts["die"] = tuple(int(t) for t in tok[1:5])
        elif tok[0] == "FEED_LAYER" and len(tok) == 4:
            facts["sheet"][tok[1]] = float(tok[3])
        elif tok[0] == "FEED_PORT" and len(tok) == 7:
            facts["ports"][tok[1]].append(
                (tok[2], *(int(t) for t in tok[3:7])))
    for net in nets:
        path = out_dir / f"{net}.sp"
        if not path.is_file():
            raise FeedError(f"PSM wrote no netlist for {net}: {out[-1500:]}")
        facts["netlists"][net] = path.read_text(encoding="utf-8")
    if "dbu" not in facts or "die" not in facts:
        raise FeedError(f"OpenROAD printed no die for {odb.name}")
    return facts


def parse_netlist(text: str) -> tuple[list[tuple[str, str, float]], list[str]]:
    """(resistors (a, b, ohm), the nodes a current source draws from) of a
    write_pg_spice netlist. Its voltage sources (PSM's own guess at where
    the rail comes in) are dropped: solve() holds the ports instead."""
    edges, marks = [], []
    for line in text.splitlines():
        m = R_RE.match(line.strip())
        if m:
            edges.append((m.group(1), m.group(2), float(m.group(3))))
            continue
        m = I_RE.match(line.strip())
        if m:
            marks += [n for n in (m.group(1), m.group(2)) if n != "0"]
    return edges, marks


def node(name: str):
    """(kind, layer, x, y) of a PSM node name, or None."""
    m = NODE_RE.match(name)
    return None if m is None else (m.group(1), m.group(2), int(m.group(3)),
                                   int(m.group(4)))


def full_ports(ports, die, dbu: int, edge_um: float):
    """The ports that run the die's height (to within edge_um of each
    edge): the rail comes into the tile there."""
    edge = edge_um * dbu
    return [p for p in ports if p[2] <= die[1] + edge and p[4] >= die[3] - edge]


def source_nodes(names, ports) -> set[str]:
    """The grid nodes on each port's layer inside its box, lowest and
    highest: the port's two ends."""
    out: set[str] = set()
    for layer, x0, y0, x1, y1 in ports:
        inside = []
        for n in names:
            p = node(n)
            if (p and p[0] == "Node" and p[1] == layer
                    and x0 <= p[2] <= x1 and y0 <= p[3] <= y1):
                inside.append((p[3], n))
        if inside:
            inside.sort()
            out |= {inside[0][1], inside[-1][1]}
    return out


def solve(edges, marks, sources: set[str], current_a: float):
    """(potential per node (V above the rail), current per edge (A),
    taps): the macro's current shared equally over the nodes its pin ties
    to, every source held at 0. A tap that reaches no source raises."""
    import numpy as np
    import scipy.sparse as sp
    import scipy.sparse.linalg as sla
    from scipy.sparse.csgraph import connected_components

    mark = set(marks)
    taps = sorted({b if a in mark else a for a, b, _r in edges
                   if (a in mark) != (b in mark)} - mark)
    grid = [(a, b, r) for a, b, r in edges
            if a not in mark and b not in mark
            and not a.startswith("BPinNode") and not b.startswith("BPinNode")]
    if not taps:
        raise FeedError("the macro's pin ties to no grid node in PSM's "
                        "netlist")
    names = sorted({n for a, b, _r in grid for n in (a, b)})
    index = {n: i for i, n in enumerate(names)}
    # A pin shape PSM gave a node of its own that no wire or via reaches
    # carries nothing; the shapes the grid does reach share the current.
    taps = [t for t in taps if t in index]
    if not taps:
        raise FeedError("no shape of the macro's pin is joined to the "
                        "net's grid")
    a_i = np.array([index[a] for a, _b, _r in grid])
    b_i = np.array([index[b] for _a, b, _r in grid])
    g = 1.0 / np.maximum(np.array([r for _a, _b, r in grid]), 1e-9)
    n = len(names)
    adj = sp.coo_matrix((np.ones(len(grid)), (a_i, b_i)), shape=(n, n))
    _k, comp = connected_components(adj, directed=False)
    fed = {comp[index[s]] for s in sources if s in index}
    unfed = [t for t in taps if comp[index[t]] not in fed]
    if unfed:
        raise FeedError(f"the macro's grid node {unfed[0]} reaches no "
                        "full-height port of the net")
    live = np.isin(comp, list(fed))
    fixed = np.zeros(n, dtype=bool)
    fixed[[index[s] for s in sources if s in index]] = True
    lap = sp.coo_matrix(
        (np.concatenate([g, g, -g, -g]),
         (np.concatenate([a_i, b_i, a_i, b_i]),
          np.concatenate([a_i, b_i, b_i, a_i]))), shape=(n, n)).tocsr()
    inj = np.zeros(n)
    for t in taps:
        inj[index[t]] += current_a / len(taps)
    free = np.flatnonzero(live & ~fixed)
    v = np.zeros(n)
    if len(free):
        v[free] = sla.spsolve(lap[free][:, free].tocsc(), inj[free])
    pot = {name: float(v[i]) for name, i in index.items() if live[i]}
    amps = [float(abs(v[index[a]] - v[index[b]])) / max(r, 1e-9)
            for a, b, r in grid]
    return pot, list(zip(grid, amps)), taps


def cut_table(path=emirlib.REFERENCE) -> dict:
    """{(lower metal, upper metal): {name, limit (A per cut), ohm}} from
    em_limits.yaml's metal-to-metal cuts, layer names lower case."""
    import yaml
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    out = {}
    for name, row in data["cuts"].items():
        lo, hi = (str(x).lower() for x in row["between"])
        out[(lo, hi)] = {"name": name, "limit": float(row["limit_ma"]) * 1e-3,
                         "ohm": float(row["cut_ohm"])}
    return out


def judge(net: str, facts: dict, current_a: float, edge_um: float,
          limits: dict, cuts: dict) -> dict:
    """The solved feed of one net: {current_ma, taps, sources, drop_mv,
    wires_over, cuts_over, worst_wire, worst_cut} (each worst a dict with
    `ratio`, its current over its limit)."""
    edges, marks = parse_netlist(facts["netlists"][net])
    if not marks:
        raise FeedError(f"PSM's {net} netlist has no current source: the "
                        "macro's pin is not on the net's grid")
    dbu, die = facts["dbu"], facts["die"]
    ports = full_ports(facts["ports"].get(net, []), die, dbu, edge_um)
    if not ports:
        raise FeedError(f"{net} has no port running the die's height, so "
                        "there is nowhere the rail comes in")
    names = {n for a, b, _r in edges for n in (a, b)}
    sources = source_nodes(names, ports)
    if not sources:
        raise FeedError(f"no grid node of {net} lies on its full-height ports")
    pot, flows, taps = solve(edges, marks, sources, current_a)
    worst_wire = worst_cut = None
    wires_over = cuts_over = 0
    for (a, b, r), amps in flows:
        pa, pb = node(a), node(b)
        if pa is None or pb is None:
            continue
        la, lb = pa[1].lower(), pb[1].lower()
        x0, y0, x1, y1 = (pa[2] / dbu, pa[3] / dbu, pb[2] / dbu, pb[3] / dbu)
        if la == lb:
            length = abs(x1 - x0) + abs(y1 - y0)
            if length <= 0 or amps <= 0:
                continue
            rate = limits["layers"].get(la)
            sheet = facts["sheet"].get(pa[1])
            if rate is None or rate.get("limit") is None or not sheet:
                raise FeedError(f"{net} has {pa[1]} wire and em_limits.yaml "
                                f"or the ODB gives it no limit or sheet "
                                "resistance")
            width = sheet * length / r
            limit = rate["limit"] * 1e-6 * width  # A/m -> A per this width
            ratio = amps / limit
            wires_over += int(ratio > 1)
            if worst_wire is None or ratio > worst_wire["ratio"]:
                worst_wire = {"layer": pa[1], "from_um": [x0, y0],
                              "to_um": [x1, y1], "ma": amps * 1e3,
                              "width_um": width,
                              "limit_ma": limit * 1e3, "ratio": ratio}
        else:
            pair = tuple(sorted((la, lb), key=lambda s: (len(s), s)))
            cut = cuts.get(pair)
            if cut is None:
                raise FeedError(f"{net} has a via {pa[1]}-{pb[1]} "
                                "em_limits.yaml rates no cut for")
            count = max(1, round(cut["ohm"] / r))
            ratio = amps / count / cut["limit"]
            cuts_over += int(ratio > 1)
            if worst_cut is None or ratio > worst_cut["ratio"]:
                worst_cut = {"cut": cut["name"], "at_um": [x0, y0],
                             "cuts": count, "ma": amps * 1e3,
                             "limit_ma": cut["limit"] * count * 1e3,
                             "ratio": ratio}
    drop = max(pot[t] for t in taps)
    return {"current_ma": current_a * 1e3, "taps": len(taps),
            "sources": len(sources), "drop_mv": drop * 1e3,
            "wires_over": wires_over, "cuts_over": cuts_over,
            "worst_wire": worst_wire, "worst_cut": worst_cut}
