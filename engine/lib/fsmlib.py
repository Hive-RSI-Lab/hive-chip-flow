"""fsmlib.py - the state-machine transitions Verilator's own fsm coverage
does not extract, counted from its elaborated tree (check_cover.py).

Verilator 5.052 extracts a transition only where a case item's whole body is
one state assignment. The tree of the same build (`--json-only`) still holds
every assignment to the state register, so this module lists the jumps from
there. bind_source() writes a module, bound into the design, that counts them:
a jump F->T is taken when the register went from F to T on a clock edge at
which the design ran the `case` and nothing after it wrote the register, so
neither a reset nor a flush passes for the jump. Then:

  two-block FSM   (`state <= nxt`, a combinational block assigns nxt) nxt must
                  have been T as well. The line counters of that block are no
                  help: it is evaluated several times a clock.
  one-block FSM   (the state is assigned in the clocked block) a branch that
                  holds `state <= T` must have run too, by its line/branch
                  counter in coverage.dat, where it has one.

What cannot be counted (a target that is not a constant, part of the state
register assigned, a state written through a task, a state picked by something
other than one `case` on it, a two-block FSM inside a generate block) is
reported as unseen, never guessed. So is a jump another write can pass for (a
flush before the `case`, say, where one case item serves two states), and a
state that an assignment outside the `case` singles out. A register Verilator
does not take for a state machine is counted too when one `case` on it gives
it constants only. One with a computed next state is left alone there, since a
plain counter looks the same; so is a `casez` with wildcard labels.

Limits. Verilator adds the counters of a module's copies together, so a jump
one copy takes counts for every copy, as a line or a condition already does.
A flush, an assignment outside the `case` for whatever state the machine is in,
is not a jump out of one state and is not listed; nor is one that picks its
state through another signal (`assign in_run = state == RUN;`). A reset or
flush whose condition _render() cannot write down (a function call, arithmetic,
a value the block itself computes) still counts as the jump when it lands on
the target of a jump that was asked for in the same cycle. A jump Verilator
extracts by itself keeps Verilator's count, which takes any reset that lands on
the target for the jump.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ARC_PREFIX = "cover_fsm_arcs"
ARC_FILE = ARC_PREFIX + ".sv"
CONST_RE = re.compile(r"^\d+'s?h([0-9a-f]+)$")
XCONST_RE = re.compile(r"^\d+'s?[bh][0-9a-fx]*x[0-9a-fx]*$")
BRANCH_PAGES = ("v_line", "v_branch")
IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
CODED_RE = re.compile(r"__(DOT|BRA|KET|PVT)__")
OPS = {"NOT": "~", "LOGNOT": "!", "REDOR": "|", "REDAND": "&",
       "AND": "&", "LOGAND": "&&", "OR": "|", "LOGOR": "||",
       "EQ": "==", "NEQ": "!=", "EQCASE": "===", "NEQCASE": "!==",
       "LT": "<", "LTE": "<=", "GT": ">", "GTE": ">="}


def _kids(node: dict):
    for v in node.values():
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    yield x


def _walk(node: dict):
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        todo += reversed(list(_kids(n)))


def _one(node: dict, key: str) -> dict:
    v = node.get(key) or [{}]
    return v[0]


def _var(node: dict) -> str | None:
    return node.get("name") if node.get("type") == "VARREF" else None


def _bare(rhs: dict) -> dict:
    """A register widened to fit unsized states, as itself."""
    x = _one(rhs, "lhsp") if rhs.get("type") == "EXTEND" else rhs
    return x if _var(x) else rhs


def _chosen(case: dict) -> dict:
    """What a case chooses on, less the widening unsized labels cause."""
    x = _one(case, "exprp")
    while x.get("type") in ("EXTEND", "EXTENDS"):
        x = _one(x, "lhsp")
    return x


def _not(a: str) -> str:
    return {"1": "0", "0": "1"}.get(a, f"!({a})")


def _and(a: str, b: str) -> str:
    return "0" if "0" in (a, b) else b if a == "1" else \
        a if b in ("1", a) else f"({a} && {b})"


def _or(a: str, b: str) -> str:
    return "1" if "1" in (a, b) else b if a == "0" else \
        a if b in ("0", a) else f"({a} || {b})"


def _known(cond: dict, var: str, src: int) -> bool | None:
    """What a condition is while var holds src, where that alone decides."""
    kind = cond.get("type", "")
    a, b = _one(cond, "lhsp"), _one(cond, "rhsp")
    if kind in ("NOT", "LOGNOT"):
        x = _known(a, var, src)
        return None if x is None else not x
    if kind in ("AND", "LOGAND", "OR", "LOGOR"):
        end = kind.endswith("OR")       # the value one side alone settles
        got = {_known(a, var, src), _known(b, var, src)}
        return end if end in got else None if None in got else not end
    if kind in ("EQ", "EQCASE", "NEQ", "NEQCASE"):
        if _var(b) == var:
            a, b = b, a
        if _var(a) == var and _value(b) is not None:
            return (_value(b) == src) == kind.startswith("EQ")
    return None


def _unread(cond: dict, var: str) -> bool:
    """Does a condition use var in a way _known() cannot tell?"""
    if cond.get("type", "") in ("EQ", "EQCASE", "NEQ", "NEQCASE") \
            and _known(cond, var, 0) is not None:
        return False                    # known for one state, so for each
    return _var(cond) == var or any(_unread(n, var) for n in _kids(cond))


def _choices(rhs: dict, on: tuple = ()) -> list[tuple]:
    """[(value, the (condition, side) pairs a ?: picks it by)]"""
    if rhs.get("type") == "SEL" and _value(_one(rhs, "lsbp")) == 0 \
            and _one(rhs, "fromp").get("type") == "COND":
        rhs = _one(rhs, "fromp")        # unsized states cut to the register
    if rhs.get("type") == "EXPRSTMT":
        rhs = _one(rhs, "resultp")
    if rhs.get("type") != "COND":
        return [(_bare(rhs), on)]
    c = _one(rhs, "condp")
    return [x for k, side in (("thenp", True), ("elsep", False))
            for x in _choices(_one(rhs, k), (*on, (c, side)))]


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

    def leaves(self, stmts: list[dict], var: str, key: tuple | None,
               at: tuple) -> list[tuple]:
        """Every assignment to var in a statement list while the machine is
        in state at = (register, value): (target node, counter or None, may a
        later write replace it)."""
        out = []
        for s in self._flat(stmts):
            new = self._leaves_of(s, var, key, at)
            if new:
                out = [] if self._always_assigns([s], var) else \
                    [(t, k, True) for t, k, _ in out]
                out += new
        return out

    def _branch(self, stmts, var, at) -> list[tuple]:
        stmts = stmts or []
        return self.leaves(stmts, var, self._counter(self._flat(stmts)), at)

    def _leaves_of(self, s: dict, var: str, key, at) -> list[tuple]:
        if not self.writes(s, var):
            return []
        kind = s.get("type")
        if kind in ("ASSIGNDLY", "ASSIGN"):
            if _var(_one(s, "lhsp")) != var:
                return [({}, None, False)]     # part of the register
            return self._value_leaves(_one(s, "rhsp"), key, at)
        if kind == "IF":
            cond = _known(_one(s, "condp"), *at)
            return [x for side, off in (("thensp", False), ("elsesp", True))
                    if cond is not off for x in self._branch(s.get(side), var,
                                                             at)]
        if kind == "CASE":
            return [x for item in s.get("itemsp") or []
                    for x in self._branch(item.get("stmtsp"), var, at)]
        # a loop: its assignments, which no counter of their own tells apart
        inside = [n for n in _walk(s) if n.get("type") in ("ASSIGNDLY",
                                                           "ASSIGN")
                  and _assigns(n, var)]
        out = [(t, None, True) for n in inside
               for t, _, _ in self._leaves_of(n, var, None, at)]
        tasks = [n for n in _walk(s) if n.get("taskp") in self.tasks]
        return out if out and not any(self.writes(n, var) for n in tasks) \
            else [({}, None, False)]

    def _full(self, case: dict) -> bool:
        """Does some item run whatever the case chooses on holds?"""
        items = case.get("itemsp") or []
        if any(not i.get("condsp") for i in items):
            return True
        labels = {_value(c) for i in items for c in i["condsp"]} - {None}
        dt = self._dtype(_chosen(case))
        if dt.get("type") == "ENUMDTYPE":
            return labels >= {_value(_one(i, "valuep"))
                              for i in dt.get("itemsp") or []}
        m = re.match(r"^(\d+):(\d+)$", dt.get("range", "0:0"))
        return dt.get("keyword") in ("logic", "bit", "reg") and bool(m) \
            and len(labels) == 2 ** (abs(int(m[1]) - int(m[2])) + 1)

    def _dtype(self, node: dict) -> dict:
        dt = self.idx.get(node.get("dtypep"), {})
        while dt.get("type") == "REFDTYPE" and dt.get("refDTypep") in self.idx:
            dt = self.idx[dt["refDTypep"]]
        return dt

    def _render(self, x: dict, hidden: set[str]) -> str | None:
        """A condition as SystemVerilog the bound module's ports can read, or
        None. hidden: what the block computes for itself, whose value at the
        clock edge need not be the one the condition saw."""
        kind = x.get("type", "")
        if kind == "VARREF":
            name = x["name"]
            return name if IDENT_RE.match(name) and name in self.vars \
                and name not in hidden else None
        if kind == "VARXREF":
            name = f"{x.get('dotted', '')}.{x['name']}"
            return name if CODED_RE.search(name) is None and all(
                map(IDENT_RE.match, name.split("."))) else None
        if kind == "CONST":
            v = _value(x)
            return x["name"] if v is not None else None
        if kind == "EXPRSTMT":
            return self._render(_one(x, "resultp"), hidden)
        if kind == "SEL":           # bits of a vector, counted from its lowest
            a, low = (self._render(_one(x, k), hidden)
                      for k in ("fromp", "lsbp"))
            return f"{x['widthConst']}'({a} >> {low})" \
                if a and low and x.get("widthConst") else None
        a = self._render(_one(x, "lhsp"), hidden) if kind in OPS else None
        if a is None:
            return None
        if "rhsp" not in x:
            return f"({OPS[kind]}{a})"
        b = self._render(_one(x, "rhsp"), hidden)
        return None if b is None else f"({a} {OPS[kind]} {b})"

    def _reach(self, stmts, var: str, hit, hidden: set[str],
               unknown: str = "1") -> str:
        """When a statement list runs a statement hit() picks and writes var
        nowhere after it, as SystemVerilog. unknown is the side to err on
        where a condition cannot be written down."""
        out = "0"
        for s in self._flat(stmts or []):
            if hit(s):
                out = "1"
            elif any(hit(n) for n in _walk(s)):
                out = _or(out, self._reach_in(s, var, hit, hidden, unknown))
            elif unknown == "1" and self.writes(s, var):
                out = _and(out, _not(self._reach(
                    [s], var, lambda n: n.get("type") in ("ASSIGN",
                                                          "ASSIGNDLY")
                    and _assigns(n, var), hidden, "0")))
        return out

    def _reach_in(self, s: dict, var, hit, hidden, unknown) -> str:
        if s.get("type") == "CASE" and unknown == "1":
            out = "0"
            for x in _lists(s):
                out = _or(out, self._reach(x, var, hit, hidden, unknown))
            return out
        if s.get("type") != "IF":
            return unknown
        a, b = (self._reach(s.get(k), var, hit, hidden, unknown)
                for k in ("thensp", "elsesp"))
        cond = self._render(_one(s, "condp"), hidden)
        if cond is None:
            return _or(a, b) if unknown == "1" else _and(a, b)
        return _or(_and(cond, a), _and(_not(cond), b))

    def _hidden(self, blk: dict) -> set[str]:
        return {_var(n) for s in _walk(blk) if s.get("type") == "ASSIGN"
                for n in _walk(_one(s, "lhsp")) if n.get("access") != "RD"} \
            - {None}

    def _always_assigns(self, stmts, var: str) -> bool:
        """Does every path through the list write var?"""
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
                if self._full(s) and all(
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

    def _given(self, stmts, var: str, hidden: set[str]) -> list[tuple]:
        """Every assignment to var in a list: (target, the (condition, side)
        pairs it hangs on, can each `if` of those be written down). The side
        is None for what a case chooses on and for its labels, any of which
        may be the one."""
        out = []
        for s in self._flat(stmts or []):
            if not self.writes(s, var):
                continue
            kind = s.get("type")
            if kind in ("ASSIGN", "ASSIGNDLY") \
                    and _var(_one(s, "lhsp")) == var:
                out += [(t, on, True) for t, on in _choices(_one(s, "rhsp"))]
            elif kind == "IF":
                c = _one(s, "condp")
                sure = self._render(c, hidden) is not None
                out += [(t, ((c, side), *on), sure and ok)
                        for k, side in (("thensp", True), ("elsesp", False))
                        for t, on, ok in self._given(s.get(k), var, hidden)]
            elif kind == "CASE":
                c = ((_one(s, "exprp"), None),
                     *((n, None) for i in s.get("itemsp") or []
                       for n in i.get("condsp") or []))
                out += [(t, (*c, *on), False) for x in _lists(s)
                        for t, on, _ in self._given(x, var, hidden)]
            else:
                out.append(({}, (), False))
        return out

    def _outside(self, stmts, case: dict, var: str,
                 hidden: set[str]) -> list[tuple]:
        """_given for what is not in the case, less the default before it. The
        third value is: does _reach() rule this write out?"""
        out, past = [], False
        for s in self._flat(stmts or []):
            if s is case:
                past = True
            elif _holds([s], case):
                past = True
                other = {**s, "itemsp": [
                    i for i in s.get("itemsp") or []
                    if not _holds(i.get("stmtsp"), case)]}
                for k in ("thensp", "elsesp"):
                    if _holds(s.get(k), case):
                        other[k] = []
                out += self._given([other], var, hidden)
                for x in _lists(s):
                    if _holds(x, case):
                        out += self._outside(x, case, var, hidden)
            else:
                plain = s.get("type") in ("ASSIGN", "ASSIGNDLY")
                out += [(t, on, past and ok) for t, on, ok in self._given(
                    [s], var, hidden) if past or on or not plain]
        return out

    def _singled(self, writes: list[tuple], var: str,
                 values: set) -> set[int]:
        """The states a write outside the case is for, where its conditions
        read the register. One that only spares the state it goes to is a
        flush, and one that holds the register is no jump."""
        out = set()
        for t, on, _ in writes:
            if _var(t) == var or not any(
                    _var(n) == var for c, _ in on for n in _walk(c)):
                continue
            off = {v for v in values
                   if any(side is not None and _known(c, var, v) is (not side)
                          for c, side in on)}
            if not off or off - {_value(t)} \
                    or any(_unread(c, var) for c, _ in on):
                out |= values - off - {_value(t)}
        return out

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

    def _value_leaves(self, rhs: dict, key, at) -> list[tuple]:
        if rhs.get("type") == "SEL" and _value(_one(rhs, "lsbp")) == 0 \
                and _one(rhs, "fromp").get("type") == "COND":
            rhs = _one(rhs, "fromp")    # unsized states cut to the register
        if rhs.get("type") == "COND":
            cond, out = _known(_one(rhs, "condp"), *at), []
            for side, off in (("thenp", False), ("elsep", True)):
                if cond is off:
                    continue
                x = _one(rhs, side)
                k = self._counter(x.get("stmtsp") or [])
                if x.get("type") == "EXPRSTMT":
                    x = _one(x, "resultp")
                out += self._value_leaves(x, k, at)
            return out
        return [(_bare(rhs), key, False)]

    def _consts(self, case: dict, var: str) -> list[dict]:
        """The constants that are states: the case's labels, then every
        constant the module assigns to var. Another constant in the case's
        body (a count, a limit) is not one."""
        labels = [c for i in case.get("itemsp") or []
                  for c in i.get("condsp") or []]
        given = [t for blk in self.always for n in _walk(blk)
                 if n.get("type") in ("ASSIGN", "ASSIGNDLY")
                 and _var(_one(n, "lhsp")) == var
                 for t, _, _ in self._value_leaves(
                     _one(n, "rhsp"), None, ("", 0))]
        return [n for n in labels + given if _value(n) is not None]

    def _names(self, case: dict, consts: list[dict]) -> dict[int, str]:
        """{value: state name}, as Verilator's fsm points name them."""
        out = {}
        dt = self._dtype(_chosen(case))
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

    def params(self) -> dict[str, str]:
        """{parameter: its value in this copy}, those that are not real."""
        return {n["name"]: _one(n, "valuep")["name"]
                for n in self.node.get("stmtsp") or []
                if n.get("varType") == "GPARAM" and IDENT_RE.match(n["name"])
                and _value(_one(n, "valuep")) is not None}

    def registers(self) -> list[str]:
        """The variables some `case` chooses on."""
        return sorted({_var(_chosen(n)) for n in _walk(self.node)
                       if n.get("type") == "CASE"} - {None})

    def fsm(self, var: str) -> dict | None:
        """{"clock": (edge, signal), "ran": when a clock edge acts on the
        case, "live": when no asynchronous reset is on, "next": nxt | None,
        "names", "values": the states, "after": is var written after the case,
        "at": {state or None for default: (file, line, column)}, "case": the
        case's place, "ways":
        {state: leaves}, "shared": the states whose case item serves others
        too, "loose": the targets (None for any) of writes outside the case
        that "ran" does not rule out, "singled": the states a write outside
        the case is for}, or None when no single `case` on var decides its next
        value."""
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
            consts = self._consts(cases[0], nxt or var) \
                + (self._consts(cases[0], var) if nxt else [])
            values = {_value(c) for c in consts}
            items = [(item, [_value(c) for c in item.get("condsp") or []])
                     for item in cases[0].get("itemsp") or []]
            named = {v for _, conds in items for v in conds}
            if None in named:
                return None
            ways, at, shared = {}, {}, set()
            for item, conds in items:
                body = item.get("stmtsp")
                at.update((c, self.at(item)) for c in conds or [None])
                srcs = conds or values - named
                if not conds or len(conds) > 1:
                    shared |= set(srcs)
                for src in srcs:
                    leaves = self._branch(body, nxt or var, (var, src))
                    if rest is not None and not self._always_assigns(
                            body, nxt or var):
                        leaves.append((rest, None, False))
                    ways.setdefault(src, leaves)
            clock, live = self._edges(blk, senses)
            outside = self._outside(home.get("stmtsp"), cases[0], nxt or var,
                                    self._hidden(home))
            direct = [w for w in self._given(blk.get("stmtsp"), var, set())
                      if _var(w[0]) != nxt] if nxt else []
            return {"clock": clock, "live": live, "var": var, "next": nxt,
                    "ran": self._ran(blk, home, cases[0], var, nxt),
                    "names": self._names(cases[0], consts),
                    "values": values, "at": at, "case": self.at(cases[0]),
                    "ways": ways, "shared": shared,
                    "loose": {_value(t) for t, _, ruled in outside
                              if not ruled and _var(t) != var},
                    "singled": self._singled(outside + direct, var, values),
                    "after": self._written_after(
                        home.get("stmtsp"), cases[0], nxt or var)}
        return None

    def _edges(self, blk: dict, senses: list[dict]) -> tuple[tuple, str]:
        """((edge, clock), when no asynchronous reset is on). The clock is
        the edge signal the block does not read."""
        read = {(n.get("dotted"), n.get("name")) for s in blk.get("stmtsp")
                or [] for n in _walk(s) if n.get("type") in ("VARREF",
                                                             "VARXREF")}
        sigs = [(s["edgeType"], _one(s, "sensp")) for s in senses
                if s.get("edgeType") in ("POS", "NEG")]
        edge, clk = next((x for x in sigs if (
            x[1].get("dotted"), x[1].get("name")) not in read), sigs[0])
        live, clock = "1", self._render(clk, set()) or ""
        for e, sig in sigs:
            on = self._render(sig, set())
            if on and on != clock:
                live = _and(live, _not(on) if e == "POS" else on)
        return (edge, clock), live

    def _ran(self, blk: dict, home: dict, case: dict, var: str,
             nxt: str | None) -> str:
        def is_case(n):
            return n is case
        out = self._reach(home.get("stmtsp"), nxt or var, is_case,
                          self._hidden(home))
        return out if not nxt else _and(out, self._reach(
            blk.get("stmtsp"), var, lambda n: n.get("type") == "ASSIGNDLY"
            and _var(_one(n, "rhsp")) == nxt and _var(_one(n, "lhsp")) == var,
            self._hidden(blk)))


def _decode(name: str) -> str:
    """A name as the source has it: Verilator writes the second of two
    underscores as `__05F` in some names, any odd character likewise."""
    return re.sub(r"__0([0-9A-F]{2})", lambda m: chr(int(m[1], 16)), name)


def _safe(name: str) -> str:
    """name with no `__` in it, which Verilator would rewrite."""
    return re.sub(r"_(?=_)", "_95", name)


def _plain(name: str) -> str:
    """An instance name as coverage.dat's `h` key writes it."""
    for code, ch in (("__DOT__", "."), ("__BRA__", "["), ("__KET__", "]")):
        name = name.replace(code, ch)
    return name


class Design:
    def __init__(self, tree: dict, meta: dict):
        # each `else if` of a chain is one level deeper in the tree
        sys.setrecursionlimit(max(sys.getrecursionlimit(), 50000))
        idx = {n["addr"]: n for n in _walk(tree) if "addr" in n}
        for n in idx.values():
            for k in ("name", "origName", "dotted"):
                if "__0" in n.get(k, ""):
                    n[k] = _decode(n[k])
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
        a one-block FSM), "clock", "ran", "live", "arcs": {(from, to)}}."""
        out: dict[tuple, dict] = {}
        copies: dict[tuple, list] = {}
        for name, mod in sorted(self.modules.items()):
            for var in mod.registers():
                f = mod.fsm(var)
                if not f or not all(IDENT_RE.match(x) for x in (
                        self.origin[name], var, f["next"] or var,
                        *f["clock"][1].split("."))):
                    continue
                row = out.setdefault((self.origin[name], var), {
                    "module": self.origin[name], "var": var,
                    "next": f["next"], "clock": f["clock"], "arcs": set()})
                row["arcs"] |= set(_arcs(f)[0])
                copies.setdefault((self.origin[name], var), []).append(
                    (mod.params(), {k: f[k] for k in ("ran", "live")}))
        for key, row in out.items():
            row.update(_per_copy(copies[key]))
        return [r for r in out.values() if r["arcs"] and "ran" in r]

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
            where = {s: f["at"].get(s, f["at"].get(None, f["case"]))[:2]
                     for s in {*lost, *f["singled"], *(a for a, _ in arcs)}}
            for s in lost | f["singled"]:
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
                elif f["loose"] & {dst, None}:
                    count = None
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


def _per_copy(copies: list[tuple[dict, dict]]) -> dict:
    """The conditions of one FSM over the parameterised copies of its module,
    from each copy's (parameters, conditions). They share one bound module, so
    where they differ each condition goes with its own parameter values. {} if
    the parameters cannot tell two of them apart."""
    if all(conds == copies[0][1] for _, conds in copies):
        return copies[0][1]
    told: dict[tuple, dict] = {}
    for params, conds in copies:
        if told.setdefault(tuple(sorted(params.items())), conds) != conds:
            return {}
    out = {}
    for k in copies[0][1]:
        out[k] = "0"
        for params, conds in told.items():
            mine = conds[k]
            for name, value in params:
                mine = _and(f"({name} == {value})", mine)
            out[k] = _or(out[k], mine)
    return out


def _label(module: str, var: str, src: int, dst: int) -> str:
    return _safe(f"arc_{module}_{var}_{src}_{dst}")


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
    """How often a one-block jump was taken: watched, which is how often the
    register made it, and no more than the branches that ask for it ran.
    Without watched (a generate block, which nothing can be bound into) the
    branches alone count, and only when each serves this one state and nothing
    after it writes the register."""
    counts = [_count(branches, module, key) for _, key, _ in ways]
    if watched is None:
        return None if None in counts or f["after"] or src in f["shared"] \
            or any(replaced for _, _, replaced in ways) else sum(counts)
    if (None in counts or src in f["shared"]) \
            and f["loose"] & {None, *(_value(t) for t, _, _ in ways)}:
        return None                 # another write can pass for this jump
    return watched if None in counts else min(sum(counts), watched)


def _arcs(f: dict) -> tuple[dict, set[int]]:
    """({(from, to): leaves}, states with a target that is not a constant).
    Staying in a state is no jump, and an `x` target is a path the design says
    is never taken."""
    arcs: dict[tuple, list] = {}
    unclear: set[int] = set()
    for src, leaves in f["ways"].items():
        for leaf in leaves:
            dst = _value(leaf[0])
            if dst is None:
                if _var(leaf[0]) != f["var"] \
                        and not XCONST_RE.match(leaf[0].get("name", "")):
                    unclear.add(src)
            elif dst != src:
                arcs.setdefault((src, dst), []).append(leaf)
    return arcs, unclear


def bind_source(fsms: list[dict]) -> str:
    """SystemVerilog that watches the jumps of these FSMs: a cover is hit
    when the register went F->T on a clock edge that acted on the case, with
    no asynchronous reset on. In a two-block FSM the next state must have been
    T as well. Each copy's condition is compiled into every copy, where a
    register may have another width, so those warnings are off."""
    out = ["/* verilator lint_off WIDTH */\n"
           "/* verilator lint_off CMPCONST */\n"
           "/* verilator lint_off UNSIGNED */\n"] if fsms else []
    for f in fsms:
        name = _safe(f"{ARC_PREFIX}_{f['module']}_{f['var']}")
        edge = {"POS": "posedge", "NEG": "negedge"}[f["clock"][0]]
        want = "want == W'({b}) && " if f["next"] else ""
        covers = "".join(
            f"    {_label(f['module'], f['var'], a, b)}: cover (did && live "
            f"&& was == W'({a}) && {want.format(b=b)}st == W'({b}));\n"
            for a, b in sorted(f["arcs"]))
        ran, live = (f"1'b{x}" if x in "01" else x
                     for x in (f["ran"], f["live"]))
        out.append(
            f"module {name} #(parameter W = 1)\n"
            "  (input clk, input ran, input live, input [W-1:0] st, "
            "input [W-1:0] nx);\n"
            "  reg [W-1:0] was = 0, want = 0;\n  reg did = 0;\n"
            f"  always @({edge} clk) begin was <= st; want <= nx; "
            "did <= ran; end\n"
            f"  always @(st) begin\n{covers}  end\n"
            "endmodule\n"
            f"bind {f['module']} {name} #(.W($bits({f['var']}))) "
            f"{_safe(ARC_PREFIX + '_' + f['var'])}\n"
            f"  (.clk({f['clock'][1]}), .ran({ran}), .live({live}), "
            f".st({f['var']}), .nx({f['next'] or f['var']}));\n")
    return "".join(out)
