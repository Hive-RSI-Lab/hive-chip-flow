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
it constants only. Any other register that still works as a state machine (an
`if` chain on it, a one-hot `case (1'b1)`, a next state from a function) is
named by unfollowed(): its next value is one of several constants, chosen by
comparing it with some of them. A counter compares itself with a constant too,
but only with the one or two it wraps at.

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
from collections import Counter
from pathlib import Path

ARC_PREFIX = "cover_fsm_arcs"
ARC_FILE = ARC_PREFIX + ".sv"
CONST_RE = re.compile(r"^\d+'s?h([0-9a-f]+)$")
XCONST_RE = re.compile(r"^\d+'s?[bh][0-9a-fx]*x[0-9a-fx]*$")
WILD_RE = re.compile(r"^\d+'s?b([01xz?]+)$")
CALLS = ("FUNCREF", "TASKREF")
MAX_COPIES = 2000               # of functions, one for each call of one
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


def _variables(scope: dict) -> list[dict]:
    """The variables a scope declares, outside its generate blocks."""
    out, todo = [], [scope]
    while todo:
        for n in _kids(todo.pop()):
            if n.get("type") == "VAR":
                out.append(n)
            elif n.get("type") != "GENBLOCK":
                todo.append(n)
    return out


def _declared(scope: dict) -> set[str]:
    return {n["name"] for n in _variables(scope)}


class _Module:
    """One elaborated module (each parameterization is its own), or one
    generate block of it: a scope that declares state registers. name is the
    module's either way."""

    def __init__(self, node: dict, idx: dict, files: dict, name: str,
                 within: _Module | None = None):
        self.node, self.idx, self.files = node, idx, files
        self.owner = within.owner if within else node
        self.name, self.whole = name, node.get("type") == "MODULE"
        self.always = [n for n in _walk(node) if n.get("type") == "ALWAYS"]
        self.vars = _declared(node)
        for n in _walk(node):       # a name a generate block takes over
            if n is not node and n.get("type") == "GENBLOCK":
                self.vars -= _declared(n)
        if within:                  # a loop can make a thousand blocks
            self.tasks, self.side = within.tasks, within.side
            return
        self.tasks = {n["addr"]: n for n in _walk(node)
                      if n.get("type") in ("TASK", "FUNC")}
        # An if (or ?:) has one counter a side. Both are declared at the same
        # place, the taken side first, and only that order tells them apart:
        # Verilator turns `if (!a) X else Y` round after it placed them.
        self.side: dict[str, int] = {}
        placed: dict[str, int] = {}
        for n in _walk(node):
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
        if dt.get("keyword") not in ("logic", "bit", "reg") or not m:
            return False
        every = 2 ** (abs(int(m[1]) - int(m[2])) + 1)
        return len({v for v in labels if v < every}) == every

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


class _Unfollowed:
    """The registers of one module that work as a state machine by what their
    next value hangs on, whatever the source looks like. Expressions are
    traced back through the module's own wires, and through the functions
    and tasks it calls, to a comparison of the register with a constant. The
    module is read once, whichever of its scopes mod is, and found() then
    answers for one scope at a time."""

    def __init__(self, mod: _Module):
        self.mod = mod
        # name -> [(lhs, rhs, what the write hangs on, is it clocked)], what
        # it hangs on as (the IF or CASE condition, the branch taken). Each
        # call has its own copy of the function's variables, `name#7`.
        self.sets: dict[str, list[tuple]] = {}
        self.local: dict[str, int] = {}     # such a copy -> depth of its call
        self.shared: set[str] = set()
        self.calls = 0
        self.refs: dict[str, set[str]] = {}
        tree = self._told_apart(mod.owner)
        self.funcs = {n["addr"]: n for n in _walk(tree)
                      if n.get("type") in ("TASK", "FUNC")}
        blocks, rest = [], []               # rest: what no block holds
        todo = [tree]
        while todo:
            n = todo.pop()
            if n.get("type") == "ALWAYS":
                blocks.append(n)
            elif n.get("type") not in ("TASK", "FUNC", "COVERTOGGLE"):
                rest.append(n)
                todo += reversed(list(_kids(n)))
        used = Counter(v for n in blocks for v in self._uses(n))
        used.update({_var(n) for n in rest if _var(n)})
        for n in blocks:
            edge = any(s.get("edgeType") in ("POS", "NEG")
                       for s in _walk(_one(n, "sentreep")))
            passing = self._passing(n) if edge else set()
            if any(used[v] > 1 for v in passing):
                n, own = self._own_copies(n, {v for v in passing
                                              if used[v] > 1})
                passing = {v for v in passing if used[v] == 1} | own
            before = {v: len(self.sets.get(v, [])) for v in passing}
            self._gather(n.get("stmtsp"), (), edge, ())
            for v in passing:
                sets = self.sets.get(v, [])
                sets[before[v]:] = [(*w[:3], False) for w in sets[before[v]:]]
        self._gather([n for n in rest if n.get("type") == "ASSIGNW"], (),
                     False, ())
        self.wires = {name for name, sets in self.sets.items()
                      if not any(edge for *_, edge in sets)}
        self.given = {_var(n) for c in rest
                      if c.get("type") == "CELL" for n in _walk(c)
                      if n.get("access") not in (None, "RD")}
        self.aliases: dict[tuple, list[str]] = {}
        for name in self.sets:
            at = _place(_plain_value(self._only(name) or {}))
            if at[0]:
                self.aliases.setdefault(at, []).append(name)
        self.parts: dict[str, set] = {}     # the fixed parts that are read
        for n in _walk(tree):
            if n.get("type") == "SEL" and _place(n)[0]:
                self.parts.setdefault(_place(n)[0], set()).add(_place(n))

    def _told_apart(self, owner: dict) -> dict:
        """The module with a name of its own for each variable that shares
        one: every lane of a generate loop has its `state`. A function's own
        variables keep theirs, for each call of it renames them."""
        inside = {n["addr"] for f in _walk(owner)
                  if f.get("type") in ("TASK", "FUNC") for n in _walk(f)
                  if n.get("type") == "VAR"}
        every = [n for n in _walk(owner) if n.get("type") == "VAR"]
        often = Counter(n["name"] for n in every)
        self.renamed = {n["addr"]: f"{n['name']}@{n['addr']}" for n in every
                        if often[n["name"]] > 1 and n["addr"] not in inside}
        return _renamed(owner, self.renamed) if self.renamed else owner

    def _own_copies(self, block: dict, names: set[str]) \
            -> tuple[dict, set[str]]:
        """(a clocked block with a copy of its own of each named variable,
        the copies). Such a variable is a wire in the block and a register to
        whoever else reads it, so it gets one clocked write, from its copy.
        One that a function called here also names stays as it is."""
        names = names - {v for c in _walk(block) if c.get("type") in CALLS
                         for v in self._uses(c) - {_var(n) for n in _walk(c)}}
        refs = {n["varp"]: n for n in _walk(block) if _var(n) in names}
        own = {at: f"{n['name']}%{block['addr']}" for at, n in refs.items()}
        for at, n in refs.items():
            self._put(n, {**n, "name": own[at], "access": "RD"}, (), True)
        return (_renamed(block, own) if own else block), set(own.values())

    def _flat(self, stmts: list[dict]) -> list[dict]:
        """Statements in the order they run. A block's own variable gets the
        value it is declared with each time round, unless it is static: that
        one gets it once, before the first edge."""
        out = []
        for s in stmts:
            if s.get("type") in ("BEGIN", "INITIALAUTOMATICSTMT"):
                out += self._flat(s.get("stmtsp") or [])
            elif s.get("type") != "INITIALSTATICSTMT":
                out.append(s)
        return out

    def _gather(self, stmts, on: tuple, edge: bool, calls: tuple) -> None:
        for s in self._flat(stmts or []):
            kind = s.get("type", "")
            if kind in ("ASSIGN", "ASSIGNDLY", "ASSIGNW"):
                self._put(_one(s, "lhsp"), self._open(
                    _one(s, "rhsp"), on, edge, calls), on, edge)
            elif kind == "IF":
                c = self._open(_one(s, "condp"), on, edge, calls)
                for k in ("thensp", "elsesp"):
                    self._gather(s.get(k), (*on, (c, k)), edge, calls)
            elif kind == "CASE":
                c = {**s, "exprp": [self._open(_one(s, "exprp"), on, edge,
                                               calls)],
                     "itemsp": [{**i, "condsp": [
                         self._open(x, on, edge, calls)
                         for x in i.get("condsp") or []]}
                         for i in s.get("itemsp") or []]}
                for i, item in enumerate(s.get("itemsp") or []):
                    self._gather(item.get("stmtsp"), (*on, (c, i)), edge,
                                 calls)
            elif kind in CALLS:
                self._open(s, on, edge, calls)
            elif kind != "ALWAYS":          # a loop, or what holds a call
                self._gather(list(_kids(s)), on, edge, calls)

    def _put(self, lhs, rhs, on: tuple, edge: bool) -> None:
        name = _place(lhs)[0]
        if not name or rhs.get("type") == "CRESET":
            return
        if name in self.local:
            on, edge = on[self.local[name]:], False
        self.sets.setdefault(name, []).append((lhs, rhs, on, edge))

    def _open(self, x: dict, on: tuple, edge: bool, calls: tuple) -> dict:
        """x with each call in it replaced by the variable that holds what
        the call gives back."""
        if x.get("type") in CALLS:
            return self._call(x, on, edge, calls)
        if not any(n.get("type") in CALLS for n in _walk(x)):
            return x
        return {k: [self._open(n, on, edge, calls) if isinstance(n, dict)
                    else n for n in v] if isinstance(v, list) else v
                for k, v in x.items()}

    def _call(self, x: dict, on: tuple, edge: bool, calls: tuple) -> dict:
        at = x.get("taskp")
        func = self.funcs.get(at) or self.mod.idx.get(at)
        if not func or at in calls:
            return x
        self.calls += 1
        # past the limit every call of a function shares one copy of it
        tag = f"#{self.calls}" if self.calls <= MAX_COPIES else f"#{at}"
        names = {n["addr"]: n["name"] + tag for n in _walk(func)
                 if n.get("type") == "VAR"}
        self.local.update({n: len(on) for n in names.values()
                           if n not in self.local})
        formals = [n for n in func.get("stmtsp") or []
                   if n.get("type") == "VAR" and n["name"] != func["name"]
                   and n.get("direction") not in (None, "NONE")]
        args = x.get("argsp") or x.get("pinsp") or []
        by_name = {a["name"]: a for a in args if a.get("name")}
        for i, f in enumerate(formals):
            arg = by_name.get(f["name"]) or (args[i] if i < len(args) else {})
            arg = self._open(_one(arg, "exprp"), on, edge, calls)
            var = {"type": "VARREF", "name": names[f["addr"]],
                   "dtypep": f.get("dtypep")}
            if f["direction"] != "OUTPUT" and arg:
                self._put(var, arg, on, edge)
            if f["direction"] in ("OUTPUT", "INOUT", "REF"):
                self._put(arg, var, on, edge)
        if tag not in self.shared:
            self.shared.add(tag)
            self._gather([_renamed(n, names) for n in
                          func.get("stmtsp") or []], on, edge, (*calls, at))
        return {"type": "VARREF", "name": func["name"] + tag,
                "dtypep": x.get("dtypep")}

    def _uses(self, node: dict) -> set[str]:
        """The variables node names, in what it calls too."""
        out = set()
        for n in _walk(node):
            if _var(n):
                out.add(_var(n))
            at = n.get("taskp") if n.get("type") in CALLS else None
            func = self.funcs.get(at) or self.mod.idx.get(at)
            if func:
                if at not in self.refs:
                    self.refs[at] = set()       # a function in itself
                    self.refs[at] = self._uses(func) - {
                        v["name"] for v in _walk(func)
                        if v.get("type") == "VAR"}
                out |= self.refs[at]
        return out

    def _passing(self, block: dict) -> set[str]:
        """The variables a clocked block gives a value before it reads them,
        whichever way it runs: they keep nothing from one edge to the next,
        so they are wires."""
        given, late = set(), set()

        def run(stmts: list[dict], have: set[str]) -> set[str]:
            """What has a value after stmts, from what has one before."""
            for s in self._flat(stmts):
                if s.get("type") == "STMTEXPR":     # a call of a task
                    s = _one(s, "exprp")
                kind, before = s.get("type"), have
                if kind == "ASSIGN":
                    lhs = _one(s, "lhsp")
                    late.update(self._uses(_one(s, "rhsp")) - have)
                    if _var(lhs):
                        given.add(_var(lhs))
                        have = have | {_var(lhs)}
                    else:
                        late.update(self._uses(lhs) - have)
                elif kind == "IF":
                    late.update(self._uses(_one(s, "condp")) - have)
                    have = run(s.get("thensp") or [], before) \
                        & run(s.get("elsesp") or [], before)
                elif kind == "CASE":
                    items = s.get("itemsp") or []
                    for x in (_one(s, "exprp"),
                              *(c for i in items for c in i.get("condsp")
                                or [])):
                        late.update(self._uses(x) - have)
                    ends = [run(i.get("stmtsp") or [], before)
                            for i in items]
                    if ends and self.mod._full(s):
                        have = set.intersection(*ends)
                elif kind in CALLS:         # an output gets its value
                    args = s.get("argsp") or []
                    out = {_var(x) for a in args for x in [_one(a, "exprp")]
                           if x.get("access") == "WR"} - {None}
                    late.update(self._uses({**s, "argsp": [
                        a for a in args
                        if _one(a, "exprp").get("access") != "WR"]}) - have)
                    given.update(out)
                    have = have | out
                elif kind in ("ASSIGNDLY", "VARREF"):
                    late.update(self._uses(s) - have)
                else:                       # a loop may not run at all
                    run(list(_kids(s)), before)
            return have

        run(block.get("stmtsp") or [], set())
        return given - late

    def found(self, scope: dict) -> list[tuple[str, dict]]:
        """[(register, its declaration)] of a scope; `r[3:2]` for a field of
        a struct r. A one-bit register is left out: its two jumps are its two
        toggles, which toggle coverage counts."""
        out = []
        for decl in _variables(scope):
            name = self.renamed.get(decl["addr"], decl["name"])
            keys = {_place(lhs) for lhs, _, _, edge in self.sets.get(name, [])
                    if edge}
            whole = (name, None, 0)
            if whole in keys:               # and each field that is read
                keys |= self.parts.get(name, set())
            if not keys:
                continue
            if whole in keys and self._steers_itself(whole) \
                    or self._by_bits(name):
                out.append((decl["name"], decl))
                continue
            for _, low, width in sorted(k for k in keys - {whole}
                                        if k[2] != 1):
                if self._steers_itself((name, low, width)):
                    out.append((f"{decl['name']}[{low + width - 1}:{low}]",
                                decl))
        return out

    def _only(self, name: str) -> dict | None:
        """What a wire always is, if one place alone gives it a value."""
        sets = self.sets.get(name, [])
        if len(sets) == 1 and _var(sets[0][0]) and not sets[0][2] \
                and not sets[0][3]:
            return sets[0][1]
        return None

    def _names(self, key: tuple) -> set[tuple]:
        """key, and the wires that only repeat it."""
        out, todo = {key}, [key]
        while todo:
            name, low, width = todo.pop()
            more = [(x, None, 0) for x in
                    self.aliases.get((name, low, width), [])]
            if width:
                more += [(x, low, width) for x in
                         self.aliases.get((name, None, 0), [])]
            todo += [k for k in more if k not in out]
            out.update(more)
        return out

    def _steers_itself(self, key: tuple) -> bool:
        names = self._names(key)
        got = {"const": set(), "own": False, "other": False}
        test = {"const": set(), "bits": set(), "wild": []}
        self._trace(self._writes(key), names, got, test, set())
        states = got["const"]
        hit = {v for v in states if v in test["const"]
               or any(v & m == x for m, x in test["wild"])}
        if all(v & (v - 1) == 0 for v in states):
            hit |= {v for v in states if v and v.bit_length() - 1
                    in test["bits"]}
        if len(states) < 2:
            return False
        # A counter compares itself too, with the values it wraps at: one,
        # two when it counts both ways, four when it has two ranges. States
        # are numbered in a row, or one bit each.
        if got["own"]:
            return any({v + 1, v + 2} <= hit or v and {2 * v, 4 * v} <= hit
                       for v in hit)
        return len(hit) >= (2 if got["other"] else 1)

    def _writes(self, key: tuple) -> list[tuple]:
        """[(value, bits of it to take, conditions)] of the writes to key."""
        out = []
        for lhs, rhs, on, _ in self.sets.get(key[0], []):
            at = _place(lhs)
            if at == key:
                out.append((rhs, None, on))
            elif at[1] is None:             # the whole struct, for a field
                out.append((rhs, key[1:], on))
        return out

    def _by_bits(self, name: str) -> bool:
        """A one-hot register whose next value is cleared and then given one
        bit, by which bit is set now. Flags that are set and stay set are not
        cleared first, so they are not one."""
        names = self._names((name, None, 0))
        nexts = [name]
        for var in nexts:                   # through each wire it comes by
            nexts += {_var(rhs) for lhs, rhs, *_ in self.sets.get(var, [])
                      if _var(lhs) and _var(rhs) in self.wires} - {*nexts}
        for var in nexts:
            sets = self.sets[var]
            clear = [on for lhs, rhs, on, _ in sets
                     if _var(lhs) and _value(_plain_value(rhs)) == 0]
            given, done = set(), set()
            test = {"const": set(), "bits": set(), "wild": []}
            for lhs, rhs, on, _ in sets:
                _, low, width = _place(lhs)
                if width == 1 and _value(rhs) == 1 and any(
                        _same(on[:len(c)], c) for c in clear):
                    given.add(low)
                    for c, _ in on:
                        self._tests(c, names, test, done)
            if len(given & test["bits"]) > 1:
                return True
        return False

    def _trace(self, writes, names, got, test, done) -> None:
        for rhs, part, on in writes:
            for c, _ in on:
                self._tests(c, names, test, done)
            self._values(rhs, part, names, got, test, done)

    def _values(self, x, part, names, got, test, done) -> None:
        """Sort what a next value can be into got: a constant, something made
        from the register itself, or something else."""
        x = _plain_value(x)
        kind = x.get("type", "")
        if kind == "COND":
            self._tests(_one(x, "condp"), names, test, done)
            for k in ("thenp", "elsep"):
                self._values(_one(x, k), part, names, got, test, done)
            return
        if kind == "CONST":
            v = _value(x)
            if v is not None:
                got["const"].add(v if part is None else
                                 v >> part[0] & (1 << part[1]) - 1)
            return
        at = (_var(x), *part) if part and _var(x) else _place(x)
        if at in names:
            return                          # it holds
        if at[0] and at[0] in self.wires:
            if ("value", at) not in done:
                done.add(("value", at))
                self._trace(self._writes(at), names, got, test, done)
            return
        if at[0] in self.sets:              # `ret`, a state to go back to
            back = [_value(_plain_value(rhs)) for rhs, *_ in
                    self._writes(at)]
            got["const"].update(back if None not in back else ())
        self._tests(x, names, test, done)
        got["own" if self._made_from(x, names) else "other"] = True

    def _made_from(self, x: dict, names: set) -> bool:
        """Is x worked out from the register, or by a module below, which may
        be handed the register?"""
        todo, done = [x], set()
        while todo:
            for n in _walk(todo.pop()):
                if _place(n) in names or _var(n) in self.given:
                    return True
                if _var(n) not in done and _var(n) in self.wires:
                    done.add(_var(n))
                    todo += [rhs for _, rhs, *_ in self.sets[_var(n)]]
        return False

    def _tests(self, x, names, test, done) -> None:
        """Every comparison of the register that x reads, through wires."""
        if id(x) in done:                   # every arm of a `case` asks
            return
        done.add(id(x))
        if x.get("type") == "CASE":
            sel = _chosen(x)
            labels = [c for i in x.get("itemsp") or []
                      for c in i.get("condsp") or []]
            for part in self._within(sel, names):
                for c in labels:
                    self._constant(c, part, test)
            todo = [sel, *labels]
        else:
            todo = [x]
        for n in (n for t in todo for n in _walk(t)):
            kind, name = n.get("type", ""), _var(n)
            if kind in ("EQ", "EQCASE", "EQWILD", "NEQ", "NEQCASE",
                        "NEQWILD"):
                a, b = (_plain_value(_one(n, k)) for k in ("lhsp", "rhsp"))
                for p, q in ((a, b), (b, a)):
                    for part in self._within(p, names):
                        self._constant(q, part, test)
            elif kind == "SEL":
                at = _place(n)
                if at[2] == 1 and (at[0], None, 0) in names:
                    test["bits"].add(at[1])
            elif name in self.wires and ("test", name) not in done:
                done.add(("test", name))
                for _, rhs, on, _ in self.sets[name]:
                    for c in (*(c for c, _ in on), rhs):
                        self._tests(c, names, test, done)

    def _within(self, x: dict, names: set, low: int = 0,
                deep: int = 0) -> list[tuple]:
        """[(lowest bit, width)] of the register in x: x itself, or a part of
        `{state, go, stop}`. The width is None where it is all of x."""
        if _place(x) in names:
            return [(low, self._width(x) if deep else None)]
        if deep > 20:
            return []
        if x.get("type") == "CONCAT":
            right = _one(x, "rhsp")
            out = self._within(right, names, low, deep + 1)
            width = self._width(right)
            return out if width is None else out + self._within(
                _one(x, "lhsp"), names, low + width, deep + 1)
        only = self._only(_var(x)) if _var(x) else None
        return self._within(only, names, low, deep + 1) \
            if only and only.get("type") == "CONCAT" else []

    def _width(self, x: dict) -> int | None:
        if x.get("type") == "CONCAT":
            both = [self._width(_one(x, k)) for k in ("lhsp", "rhsp")]
            return None if None in both else sum(both)
        if x.get("widthConst"):
            return x["widthConst"]
        dt = self.mod._dtype(x)
        while dt.get("type") == "ENUMDTYPE":
            dt = self.mod._dtype({"dtypep": dt.get("refDTypep")})
        if dt.get("type") != "BASICDTYPE":
            return None
        m = re.match(r"(\d+):(\d+)$", dt.get("range", "0:0"))
        return abs(int(m[1]) - int(m[2])) + 1 if m else None

    def _constant(self, x: dict, part: tuple, test: dict) -> None:
        """Note the constant x, or the part of it that lines up with the
        register."""
        low, width = part
        x = _plain_value(x)
        for _ in range(20):                 # a function's argument, a wire
            only = self._only(_var(x)) if _var(x) else None
            if not only:
                break
            x = _plain_value(only)
        v = _value(x)
        if v is not None:
            test["const"].add(v >> low & (1 << width) - 1 if width else v)
            return
        m = WILD_RE.match(x.get("name", "")) if x.get("type") == "CONST" \
            else None
        if m:
            bits = m[1][:len(m[1]) - low][-width if width else 0:]
            mask = int("".join("01"[b in "01"] for b in bits) or "0", 2)
            if mask:
                test["wild"].append((mask, int(
                    "".join("01"[b == "1"] for b in bits), 2)))


def _renamed(node: dict, names: dict[str, str]) -> dict:
    """A copy of node whose variables have the names given for them."""
    out = {k: [_renamed(n, names) if isinstance(n, dict) else n for n in v]
           if isinstance(v, list) else v for k, v in node.items()}
    at = node.get("varp") if node.get("type") == "VARREF" else node.get("addr")
    if at in names:
        out["name"] = names[at]
    return out


def _same(a: tuple, b: tuple) -> bool:
    """Do two writes hang on the same branches?"""
    return len(a) == len(b) and all(
        p[0] is q[0] and p[1] == q[1] for p, q in zip(a, b))


def _plain_value(x: dict) -> dict:
    """x less what Verilator wraps round it: a widening, a cut to the
    register's width, a counter."""
    while True:
        kind = x.get("type")
        if kind in ("EXTEND", "EXTENDS"):
            x = _one(x, "lhsp")
        elif kind == "EXPRSTMT":
            x = _one(x, "resultp")
        elif kind == "SEL" and _value(_one(x, "lsbp")) == 0 \
                and _one(x, "fromp").get("type") in ("COND", "FUNCREF"):
            x = _one(x, "fromp")
        else:
            return x


def _place(x: dict) -> tuple:
    """(variable, None, 0), or (variable, lowest bit, width) for a fixed
    part of one; (None, None, 0) for anything else."""
    if _var(x):
        return (x["name"], None, 0)
    if x.get("type") == "SEL" and _var(_one(x, "fromp")):
        low = _value(_one(x, "lsbp"))
        if low is not None and x.get("widthConst"):
            return (_one(x, "fromp")["name"], low, x["widthConst"])
    return (None, None, 0)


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
                        n, idx, files, scope.name,
                        self.modules[scope.name])))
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

    def unfollowed(self, points: list[dict]) -> dict[tuple, str]:
        """{(file, line, register): full name} of the state machines whose
        jumps neither Verilator nor add_arcs() lists. The place is the
        register's declaration, so the copies of a module give one."""
        states = {p["var"]: {} for p in points if p["kind"] == "fsm_state"}
        # With the place of the declaration, where it is known: the lanes of
        # a generate loop need not hold the same `state`.
        known = set()
        for full, path, var, mod in self._machines(states):
            f = mod.fsm(var) if mod else None
            if full in states or f and not _arcs(f)[1]:
                at = [mod.at(n) for n in _variables(mod.node)
                      if n["name"] == var] if mod else []
                known |= {(re.sub(r"\[\d+\]", "", path), var, x)
                          for x in at or [None]}
        out: dict[tuple, str] = {}
        read: dict[int, _Unfollowed] = {}   # by module
        found: dict[int, list] = {}         # by scope, for all its copies
        for path, mod in sorted(self.hier.items()):
            if id(mod.owner) not in read:
                read[id(mod.owner)] = _Unfollowed(mod)
            if id(mod.node) not in found:
                found[id(mod.node)] = read[id(mod.owner)].found(mod.node)
            for var, node in found[id(mod.node)]:
                bare = re.sub(r"\[\d+\]", "", path)
                if not known & {(bare, var, None), (bare, var, mod.at(node))}:
                    name, line, _ = mod.at(node)
                    out.setdefault((name, line, var), f"{path}.{var}")
        return out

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
