"""fsmlib.py - the state-machine transitions Verilator's own fsm coverage
does not extract, counted from its elaborated tree (check_cover.py).

Verilator 5.052 extracts a transition only where a case item's whole body is
one state assignment. The tree of the same build (`--json-only`) still holds
every assignment to the state register, so this module lists the jumps from
there and counts each one exactly:

  one-block FSM   the state is assigned in the clocked block. Every branch
                  has its own line/branch counter in coverage.dat, and it
                  runs once per clock, so the counter of the branch that
                  holds `state <= T` says how often the jump was asked for.
                  bind_source() also watches the register itself, because a
                  branch may serve two states (`IDLE, DONE:`) or lose to a
                  write after the case. A jump needs both.
  two-block FSM   the clocked block has `state <= nxt` and a combinational
                  block assigns nxt. That block is evaluated several times
                  per clock on passing values, so its branch counters are
                  not transitions: only bind_source()'s module, bound into
                  the design with one SV cover per jump, counts them. A cover
                  is hit when the register changes from F to T.

What neither can count (a target that is not a constant, part of the state
register assigned, a state written through a task, a branch with coverage
turned off, a state picked by something other than one `case` on it, a
two-block FSM inside a generate block) is reported as unseen, never guessed.
A register Verilator does not take for a state machine is counted too when one
`case` on it gives it constants only. One with a computed next state is left
alone there, since a plain counter looks the same.
Verilator adds the counters of a module's copies together, so a jump one copy
takes counts for every copy, as a line or a condition already does.
A conditional assignment outside the `case`, a flush say, is not a jump out of
one state and is not listed. A synchronous reset that lands on a jump's target
in the cycle that jump was asked for counts as the jump.
"""

from __future__ import annotations

import re
from pathlib import Path

ARC_PREFIX = "cover_fsm_arcs"
ARC_FILE = ARC_PREFIX + ".sv"
CONST_RE = re.compile(r"^\d+'s?h([0-9a-f]+)$")
BRANCH_PAGES = ("v_line", "v_branch")
WATCH = ("watch",)      # a jump no branch holds: only the bound module sees it
IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")


def _kids(node: dict):
    for v in node.values():
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    yield x


def _walk(node: dict):
    yield node
    for k in _kids(node):
        yield from _walk(k)


def _one(node: dict, key: str) -> dict:
    v = node.get(key) or [{}]
    return v[0]


def _var(node: dict) -> str | None:
    return node.get("name") if node.get("type") == "VARREF" else None


def _chosen(case: dict) -> dict:
    """What a case chooses on, less the widening unsized labels cause."""
    x = _one(case, "exprp")
    while x.get("type") in ("EXTEND", "EXTENDS"):
        x = _one(x, "lhsp")
    return x


def _value(node: dict) -> int | None:
    m = CONST_RE.match(node.get("name", "")) \
        if node.get("type") == "CONST" else None
    return int(m.group(1), 16) if m else None


def _assigns(node: dict, var: str) -> bool:
    """Is any of `var` (a bit of it too) written under node?"""
    return any(_var(n) == var and n.get("access") != "RD"
               for n in _walk(node))


def _holds(stmts, node: dict) -> bool:
    return any(n is node for s in stmts or [] for n in _walk(s))


def _lists(s: dict) -> list[list[dict]]:
    """The statement lists an if or a case chooses between."""
    return [s.get("thensp") or [], s.get("elsesp") or []] + [
        i.get("stmtsp") or [] for i in s.get("itemsp") or []]


def _declared(scope: dict) -> set[str]:
    """The variables a scope declares, outside its generate blocks."""
    out, todo = set(), [scope]
    while todo:
        for n in _kids(todo.pop()):
            if n.get("type") == "VAR":
                out.add(n["name"])
            elif n.get("type") != "GENBLOCK":
                todo.append(n)
    return out


class _Module:
    """One elaborated module (each parameterization is its own), or one
    generate block of it: a scope that declares state registers. name is the
    module's either way."""

    def __init__(self, node: dict, idx: dict, files: dict, name: str,
                 owner: dict | None = None):
        self.node, self.idx, self.files = node, idx, files
        self.owner = owner or node
        self.name, self.whole = name, node.get("type") == "MODULE"
        self.tasks = {n["addr"]: n for n in _walk(self.owner)
                      if n.get("type") in ("TASK", "FUNC")}
        self.always = [n for n in _walk(node) if n.get("type") == "ALWAYS"]
        self.vars = _declared(node)
        for n in _walk(node):       # a name a generate block takes over
            if n is not node and n.get("type") == "GENBLOCK":
                self.vars -= _declared(n)
        # An if (or ?:) has one counter a side. Both are declared at the same
        # place, the taken side first, and only that order tells them apart:
        # Verilator turns `if (!a) X else Y` round after it placed them.
        self.side: dict[str, int] = {}
        placed: dict[str, int] = {}
        for n in _walk(self.owner):
            if n.get("page", "").split("/")[0] in BRANCH_PAGES:
                k = placed[n["loc"]] = placed.get(n["loc"], -1) + 1
                self.side[n["addr"]] = k % 2

    def writes(self, node: dict, var: str) -> bool:
        """_assigns, through the tasks node calls as well."""
        todo, done = [node], set()
        while todo:
            n = todo.pop()
            if _assigns(n, var):
                return True
            for c in _walk(n):
                t = c.get("taskp")
                if t in self.tasks and t not in done:
                    done.add(t)
                    todo.append(self.tasks[t])
        return False

    def at(self, node: dict) -> tuple[str, int, int]:
        letter, start = node["loc"].split(",")[:2]
        line, col = start.split(":")
        return self.files.get(letter, ""), int(line), int(col)

    def _counter(self, stmts: list[dict]) -> tuple | None:
        """(file, line, column, side) of a statement list's own counter;
        side 1 is the else side of the if or ?: at that place."""
        for s in stmts:
            if s.get("type") != "COVERINC":
                continue
            decl = self.idx.get(s.get("declp"), {})
            if decl.get("page", "").split("/")[0] in BRANCH_PAGES:
                return (*self.at(decl), self.side.get(s["declp"], 0))
        return None

    def _flat(self, stmts: list[dict]) -> list[dict]:
        out = []
        for s in stmts:
            if s.get("type") == "BEGIN":
                out += self._flat(s.get("stmtsp") or [])
            else:
                out.append(s)
        return out

    def leaves(self, stmts: list[dict], var: str,
               key: tuple | None) -> list[tuple]:
        """Every assignment to var in a statement list: (target node,
        counter or None, counters of the later writes that may replace it)."""
        stmts, out = self._flat(stmts), []
        for s in stmts:
            new = self._leaves_of(s, var, key)
            if new:
                over = tuple(k for _, k, _ in new)
                out = [(t, k, o + over) for t, k, o in out] + new
        return out

    def _branch(self, stmts, var) -> list[tuple]:
        stmts = stmts or []
        return self.leaves(stmts, var, self._counter(self._flat(stmts)))

    def _leaves_of(self, s: dict, var: str, key) -> list[tuple]:
        if not self.writes(s, var):
            return []
        kind = s.get("type")
        if kind in ("ASSIGNDLY", "ASSIGN"):
            if _var(_one(s, "lhsp")) != var:
                return [({}, None, ())]        # part of the register
            return self._value_leaves(_one(s, "rhsp"), key)
        if kind == "IF":
            return self._branch(s.get("thensp"), var) \
                + self._branch(s.get("elsesp"), var)
        if kind == "CASE":
            return [x for item in s.get("itemsp") or []
                    for x in self._branch(item.get("stmtsp"), var)]
        return [({}, None, ())]

    def _always_assigns(self, stmts, var: str) -> bool:
        """Does every path through the list write var? (A case without a
        default is taken as one that may not.)"""
        for s in self._flat(stmts or []):
            kind = s.get("type")
            if kind in ("ASSIGNDLY", "ASSIGN"):
                if _var(_one(s, "lhsp")) == var:
                    return True
            elif kind == "IF":
                if self._always_assigns(s.get("thensp"), var) \
                        and self._always_assigns(s.get("elsesp"), var):
                    return True
            elif kind == "CASE":
                items = s.get("itemsp") or []
                if any(not i.get("condsp") for i in items) and all(
                        self._always_assigns(i.get("stmtsp"), var)
                        for i in items):
                    return True
        return False

    def _default(self, stmts, case: dict, var: str) -> dict | None:
        """The value the statements before the case give var."""
        found = None
        for s in self._flat(stmts or []):
            if _holds([s], case):
                inner = [self._default(x, case, var)
                         for x in _lists(s) if _holds(x, case)]
                return inner[0] if inner and inner[0] is not None else found
            if self.writes(s, var):
                found = _one(s, "rhsp") \
                    if s.get("type") in ("ASSIGN", "ASSIGNDLY") \
                    and _var(_one(s, "lhsp")) == var else {}
        return found

    def _written_after(self, stmts, case: dict, var: str) -> bool:
        """Can a statement after the case replace what the case gave var?"""
        past = False
        for s in self._flat(stmts or []):
            if past and self.writes(s, var):
                return True
            if _holds([s], case):
                past = True
                if any(self._written_after(x, case, var)
                       for x in _lists(s) if _holds(x, case)):
                    return True
        return False

    def _value_leaves(self, rhs: dict, key) -> list[tuple]:
        if rhs.get("type") == "COND":
            out = []
            for side in ("thenp", "elsep"):
                x = _one(rhs, side)
                k = self._counter(x.get("stmtsp") or [])
                if x.get("type") == "EXPRSTMT":
                    x = _one(x, "resultp")
                out += self._value_leaves(x, k)
            return out
        return [(rhs, key, ())]

    def _consts(self, case: dict, var: str) -> list[dict]:
        """The constants that are states: the case's labels, then every
        constant the module assigns to var. Another constant in the case's
        body (a count, a limit) is not one."""
        labels = [c for i in case.get("itemsp") or []
                  for c in i.get("condsp") or []]
        given = [t for blk in self.always for n in _walk(blk)
                 if n.get("type") in ("ASSIGN", "ASSIGNDLY")
                 and _var(_one(n, "lhsp")) == var
                 for t, _, _ in self._value_leaves(_one(n, "rhsp"), None)]
        return [n for n in labels + given if _value(n) is not None]

    def _names(self, case: dict, consts: list[dict]) -> dict[int, str]:
        """{value: state name}, as Verilator's fsm points name them."""
        out = {}
        dt = self.idx.get(_chosen(case).get("dtypep"), {})
        while dt.get("type") == "REFDTYPE" and dt.get("refDTypep") in self.idx:
            dt = self.idx[dt["refDTypep"]]
        if dt.get("type") == "ENUMDTYPE":
            for item in dt.get("itemsp") or []:
                out[_value(_one(item, "valuep"))] = item["name"]
        for n in consts:
            if n.get("origParamName"):
                out.setdefault(_value(n), n["origParamName"])
        return out

    def _cases(self, block: dict, var: str, target: str) -> list[dict]:
        return [n for n in _walk(block) if n.get("type") == "CASE"
                and _var(_chosen(n)) == var
                and self.writes(n, target)]

    def registers(self) -> list[str]:
        """The variables some `case` chooses on."""
        return sorted({_var(_chosen(n)) for n in _walk(self.node)
                       if n.get("type") == "CASE"} - {None})

    def fsm(self, var: str) -> dict | None:
        """{"clock": (edge, name), "next": nxt | None, "names", "values":
        the states, "after": is var written after the case, "at": {state or
        None for default: (file, line, column)}, "items": [(state values or
        None for default, leaves)]}, or None when no single `case` on var
        decides its next value."""
        if var not in self.vars:
            return None
        for blk in self.always:
            senses = [n for n in _walk(_one(blk, "sentreep"))
                      if n.get("type") == "SENITEM"]
            if not any(s.get("edgeType") in ("POS", "NEG") for s in senses) \
                    or not self.writes(blk, var):
                continue
            nxt, home, cases = None, blk, self._cases(blk, var, var)
            if not cases:
                nexts = {_var(_one(n, "rhsp")) for n in _walk(blk)
                         if n.get("type") == "ASSIGNDLY"
                         and _var(_one(n, "lhsp")) == var} - {None, var}
                if len(nexts) != 1:
                    return None
                nxt = nexts.pop()
                homes = [(b, c) for b in self.always if b is not blk
                         for c in self._cases(b, var, nxt)]
                home, cases = homes[0][0] if homes else None, \
                    [c for _, c in homes]
            if len(cases) != 1:
                return None
            # what a path that writes nothing leaves as the next state
            rest = self._default(home.get("stmtsp"), cases[0], nxt or var)
            if not nxt and rest is not None and _value(rest) is None:
                rest = None             # a flush, not a default
            items, at = [], {}
            for item in cases[0].get("itemsp") or []:
                conds = [_value(c) for c in item.get("condsp") or []]
                if None in conds:
                    return None
                leaves = self._branch(item.get("stmtsp"), nxt or var)
                if rest is not None and not self._always_assigns(
                        item.get("stmtsp"), nxt or var):
                    leaves.append((rest, WATCH, ()))
                items.append((conds or None, leaves))
                at.update((c, self.at(item)) for c in conds or [None])
            consts = self._consts(cases[0], nxt or var) \
                + (self._consts(cases[0], var) if nxt else [])
            first = senses[0]
            return {"clock": (first["edgeType"],
                              _var(_one(first, "sensp")) or ""),
                    "var": var, "next": nxt,
                    "names": self._names(cases[0], consts),
                    "values": {_value(c) for c in consts},
                    "after": self._written_after(
                        home.get("stmtsp"), cases[0], nxt or var),
                    "at": at, "items": items}
        return None


def _plain(name: str) -> str:
    """An instance name as coverage.dat's `h` key writes it."""
    for code, ch in (("__DOT__", "."), ("__BRA__", "["), ("__KET__", "]")):
        name = name.replace(code, ch)
    return name


class Design:
    def __init__(self, tree: dict, meta: dict):
        idx = {n["addr"]: n for n in _walk(tree) if "addr" in n}
        files = {k: Path(v.get("filename", "")).name
                 for k, v in (meta.get("files") or {}).items()}
        self.modules = {n["name"]: _Module(n, idx, files, n["name"])
                        for n in idx.values() if n.get("type") == "MODULE"}
        self.origin = {k: m.node.get("origName", k)
                       for k, m in self.modules.items()}
        used = {idx.get(n.get("modp"), {}).get("name")
                for m in self.modules.values() for n in _walk(m.node)
                if n.get("type") == "CELL"}
        self.hier: dict[str, _Module] = {}
        todo = [(k, m) for k, m in self.modules.items() if k not in used]
        while todo:
            path, scope = todo.pop()
            self.hier[path] = scope
            stack = list(_kids(scope.node))
            while stack:
                n = stack.pop()
                name = f"{path}.{_plain(n.get('name', ''))}"
                if n.get("type") == "CELL":
                    child = idx.get(n.get("modp"), {}).get("name")
                    if child in self.modules:
                        todo.append((name, self.modules[child]))
                elif n.get("type") == "GENBLOCK":
                    own = path.rpartition(".")     # a loop: g holds g[0]
                    if n["name"].startswith(own[2] + "["):
                        name = f"{own[0]}.{n['name']}"
                    todo.append((name, _Module(
                        n, idx, files, scope.name, scope.owner)))
                else:
                    stack += _kids(n)

    def watchable(self) -> list[dict]:
        """The FSMs whose jumps a bound cover module can watch, one per
        source module and state register: {"module", "var", "next" (None for
        a one-block FSM), "clock", "arcs": {(from, to)}}."""
        out: dict[tuple, dict] = {}
        for name, mod in sorted(self.modules.items()):
            for var in mod.registers():
                f = mod.fsm(var)
                if not f or not all(IDENT_RE.match(x) for x in (
                        self.origin[name], var, f["next"] or var,
                        f["clock"][1])):
                    continue
                row = out.setdefault((self.origin[name], var), {
                    "module": self.origin[name], "var": var,
                    "next": f["next"], "clock": f["clock"], "arcs": set()})
                row["arcs"] |= set(_arcs(f)[0])
        return [r for r in out.values() if r["arcs"]]

    def add_arcs(self, points: list[dict],
                 branches: dict[tuple, int]) -> tuple[list[dict], set, dict]:
        """For each state register: (points of the jumps Verilator did not
        extract, {(register, state)} this tree accounts for, {(register,
        state): (file, line)} with a jump nothing can count).
        branches is {(module, file, line, column): count}."""
        states: dict[str, dict[str, dict]] = {}
        have: dict[str, set] = {}
        for p in points:
            if p["kind"] == "fsm_state":
                states.setdefault(p["var"], {})[p["to"]] = p
            elif p["kind"] == "fsm_arc" and not p["reset"]:
                have.setdefault(p["var"], set()).add((p["from"], p["to"]))
        watched: dict[str, int] = {}
        for p in points:
            if p["kind"] == "user" and Path(p["file"]).name == ARC_FILE:
                watched[p["label"]] = watched.get(p["label"], 0) + p["count"]
        extra: list[dict] = []
        seen: set = set()
        unclear: dict[tuple, tuple] = {}
        for full, path, var, mod in self._machines(states):
            f = mod.fsm(var) if mod else None
            if not f:
                continue
            found = states.get(full, {})
            names = dict(f["names"])
            for label in found:        # a state written as a plain number
                m = CONST_RE.match(label)
                if m:
                    names[int(m.group(1), 16)] = label
            arcs, lost = _arcs(f)
            if not found and lost:
                continue               # a counter, as far as anyone can tell
            seen |= {(full, s) for s in found}
            where = {s: f["at"].get(s, f["at"].get(None))[:2]
                     for s in {*lost, *(a for a, _ in arcs)}}
            for s in lost:
                unclear[full, names.get(s, str(s))] = where[s]
            for (src, dst), ways in sorted(arcs.items()):
                a, b = names.get(src, str(src)), names.get(dst, str(dst))
                if (a, b) in have.get(full, ()):
                    continue
                count = watched.get(_label(
                    self.origin[mod.name], var, src, dst)) \
                    if mod.whole else None
                if not f["next"]:
                    count = _taken(f, src, ways, branches, mod.name, count)
                if count is None:
                    unclear[full, a] = where[src]
                    continue
                name, line, _ = mod.at(ways[0][0])
                extra.append({
                    "kind": "fsm_arc", "file": name, "line": line,
                    "label": f"{full}::{a}->{b}", "count": count,
                    "var": full, "from": a, "to": b, "reset": False,
                    "hier": path})
        return extra, seen, unclear

    def _machines(self, found) -> list[tuple]:
        """(full name, path, register, scope) of the state registers
        Verilator found, then of every other one a `case` chooses on."""
        out, done = [], set()
        for full in found:
            path, _, var = full.rpartition(".")
            bare = re.sub(r"\[\d+\]", "", path)    # an array of instances
            at = path if path in self.hier else bare
            out.append((full, path, var, self.hier.get(at)))
            done.add((at, var))
        return out + [(f"{path}.{var}", path, var, mod)
                      for path, mod in sorted(self.hier.items())
                      for var in mod.registers() if (path, var) not in done]


def _instance(var: str) -> str:
    return f"{ARC_PREFIX}_{var}"


def _label(module: str, var: str, src: int, dst: int) -> str:
    return f"arc_{module}_{var}_{src}_{dst}"


def _count(branches: dict, module: str, key: tuple | None) -> int | None:
    """The count of one counter. coverage.dat writes an else side one column
    past its if; a place with one counter has it at either column."""
    if not key:
        return None
    name, line, col, side = key
    here = [branches.get((module, name, line, c)) for c in (col, col + 1)]
    return here[side] if None not in here else \
        here[0] if here[1] is None else here[1]


def _taken(f: dict, src: int, ways: list[tuple], branches: dict,
           module: str, watched: int | None) -> int | None:
    """How often a one-block jump was taken, over every branch that makes
    it. A later write in the same pass replaces an earlier one, so its count
    comes off: exact, or too low when two later writes run together. watched
    is how often the register itself made the jump. Without it (a generate
    block, which nothing can be bound into) a branch two states share and a
    case with a write after it have no count."""
    if watched is None and (f["after"] or any(
            src not in (conds or ()) or len(conds) > 1
            for conds, leaves in f["items"]
            if any(leaf is w for leaf in leaves for w in ways))):
        return None
    total = 0
    for _, key, over in ways:
        if key is WATCH:
            return watched
        counts = [_count(branches, module, k) for k in (key, *over)]
        if None in counts:
            return None
        total += max(0, counts[0] - sum(counts[1:]))
    return total if watched is None else min(total, watched)


def _arcs(f: dict) -> tuple[dict, set[int]]:
    """({(from, to): [(target node, counter, later counters)]}, states with
    a target that is not a constant). Staying in a state is no jump."""
    named = {v for conds, _ in f["items"] for v in conds or ()}
    arcs: dict[tuple, list] = {}
    unclear: set[int] = set()
    for conds, leaves in f["items"]:
        for src in (conds if conds is not None else f["values"] - named):
            for leaf in leaves:
                dst = _value(leaf[0])
                if dst is None:
                    if _var(leaf[0]) != f["var"]:
                        unclear.add(src)
                elif dst != src:
                    arcs.setdefault((src, dst), []).append(leaf)
    return arcs, unclear


def bind_source(fsms: list[dict]) -> str:
    """SystemVerilog that watches the jumps of these FSMs: a cover is hit
    when the register went F->T on a clock edge. In a two-block FSM the next
    state must have been T as well, so a reset out of F is only taken for a
    jump when F was about to jump there anyway."""
    out = []
    for f in fsms:
        name = f"{ARC_PREFIX}_{f['module']}_{f['var']}"
        edge = {"POS": "posedge", "NEG": "negedge"}[f["clock"][0]]
        want = "want == W'({b}) && " if f["next"] else ""
        covers = "".join(
            f"    {_label(f['module'], f['var'], a, b)}: cover (was == W'({a}) "
            f"&& {want.format(b=b)}st == W'({b}));\n"
            for a, b in sorted(f["arcs"]))
        out.append(
            f"module {name} #(parameter W = 1)\n"
            "  (input clk, input [W-1:0] st, input [W-1:0] nx);\n"
            "  reg [W-1:0] was = 0, want = 0;\n"
            f"  always @({edge} clk) begin was <= st; want <= nx; end\n"
            f"  always @(st) begin\n{covers}  end\n"
            "endmodule\n"
            f"bind {f['module']} {name} #(.W($bits({f['var']}))) "
            f"{_instance(f['var'])}\n"
            f"  (.clk({f['clock'][1]}), .st({f['var']}), "
            f".nx({f['next'] or f['var']}));\n")
    return "".join(out)
