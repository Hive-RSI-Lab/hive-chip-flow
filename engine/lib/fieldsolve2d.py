"""fieldsolve2d - a 2D field solver for straight parallel wires (issue #395).

pexlib's cross-check compares magic with OpenRCX, and #77 measured the two
apart by about 2x on coupling with no third figure to say which was off.
This is that third figure: the capacitance per unit length of straight
rectangular wires over a grounded substrate in a uniform dielectric,
from a finite-volume Laplace solve on a non-uniform grid.

  - The grid is h-spaced around the wires and grows geometrically out to
    a far boundary; every conductor edge is a grid line.
  - Each wire in turn is held at 1 V with the others and the substrate
    (z = 0) at 0 V; C[a][b] = phi_a . K phi_b (K the conductance matrix),
    so the result is the Maxwell capacitance matrix: C[a][a] a wire's
    total, -C[a][b] the coupling between two.
  - The far boundary is a zero-flux (Neumann) edge 40 um out, far enough
    that moving it changes no figure below by more than 0.1 %.

It is checked against the one exact case with a closed form, a round wire
over a ground plane (tests/test_fieldsolve2d.py), to 1 %.

What it leaves out: other metal layers (each case is one layer's wires
alone over the substrate), the dielectric's layering (klayout-pex's gf180
stack is k = 4 from the substrate to the top of Metal5, so only the
passivation above Metal5 is missing - Metal5's figures are the least
exact), and the metal's trapezoidal profile. Numbers are aF/um.
"""
from __future__ import annotations

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as sla

EPS0_AF_UM = 8.854187817         # vacuum permittivity, aF/um

# gf180mcuD's metal stack as klayout-pex models it (its gf180mcuD tech
# protobuf): bottom z, thickness, the tech LEF's minimum width and
# spacing, um. The oxide is k = 4 from the substrate to above Metal5.
STACK = {
    "Metal1": {"z": 1.23, "t": 0.55, "w": 0.23, "s": 0.23},
    "Metal2": {"z": 2.38, "t": 0.55, "w": 0.28, "s": 0.28},
    "Metal3": {"z": 3.53, "t": 0.55, "w": 0.28, "s": 0.28},
    "Metal4": {"z": 4.68, "t": 0.55, "w": 0.28, "s": 0.28},
    "Metal5": {"z": 6.13, "t": 1.1925, "w": 0.44, "s": 0.46},
}
K_OXIDE = 4.0


def _axis(edges, h: float, lo: float, hi: float, grow: float = 1.08):
    """Grid lines: h apart within 1 um of the conductors, then growing by
    `grow` out to [lo, hi], with every conductor edge on a line."""
    a, b = min(edges) - 1.0, max(edges) + 1.0
    pts = set(np.round(np.arange(a, b + h / 2, h), 6))
    pts |= {round(e, 6) for e in edges}
    x, d = a, h
    while x > lo:
        d *= grow
        x -= d
        pts.add(round(max(x, lo), 6))
    x, d = b, h
    while x < hi:
        d *= grow
        x += d
        pts.add(round(min(x, hi), 6))
    return np.array(sorted(pts))


def solve(wires, k: float = K_OXIDE, h: float = 0.01, far: float = 40.0):
    """Maxwell capacitance matrix (aF/um) of `wires`, each (x0, x1, z0, z1)
    in um above a grounded plane at z = 0, in a uniform dielectric k.
    Several rectangles may be one conductor: pass them as a list of
    rectangles in place of one tuple."""
    groups = [w if isinstance(w[0], (tuple, list)) else [w] for w in wires]
    rects = [r for g in groups for r in g]
    xs = _axis([e for r in rects for e in r[:2]], h, -far, far)
    zs = _axis([e for r in rects for e in r[2:]], h, 0.0, far)
    zs = zs[zs >= 0]
    nx, nz = len(xs), len(zs)
    eps = k * EPS0_AF_UM
    dx, dz = np.diff(xs), np.diff(zs)
    # dual-cell widths: half of each neighbouring interval
    hx = np.zeros(nx)
    hx[:-1] += dx / 2
    hx[1:] += dx / 2
    hz = np.zeros(nz)
    hz[:-1] += dz / 2
    hz[1:] += dz / 2
    idx = np.arange(nx * nz).reshape(nz, nx)
    # horizontal links (i, j)-(i+1, j) and vertical links (i, j)-(i, j+1)
    p_h, q_h = idx[:, :-1].ravel(), idx[:, 1:].ravel()
    g_h = (eps * hz[:, None] / dx[None, :]).ravel()
    p_v, q_v = idx[:-1, :].ravel(), idx[1:, :].ravel()
    g_v = (eps * hx[None, :] / dz[:, None]).ravel()
    p = np.concatenate([p_h, p_v])
    q = np.concatenate([q_h, q_v])
    g = np.concatenate([g_h, g_v])
    n = nx * nz
    K = sp.coo_matrix((np.concatenate([g, g, -g, -g]),
                       (np.concatenate([p, q, p, q]),
                        np.concatenate([p, q, q, p]))),
                      shape=(n, n)).tocsr()
    X, Z = np.meshgrid(xs, zs)
    X, Z = X.ravel(), Z.ravel()
    owner = np.full(n, -1)
    tol = 1e-9
    for c, grp in enumerate(groups):
        for x0, x1, z0, z1 in grp:
            owner[(X >= x0 - tol) & (X <= x1 + tol)
                  & (Z >= z0 - tol) & (Z <= z1 + tol)] = c
    fixed = (owner >= 0) | (Z <= 1e-12)
    free = ~fixed
    Kfree = K[free]
    lu = sla.splu(Kfree[:, free].tocsc())
    Kfix = Kfree[:, fixed]
    phis = []
    for c in range(len(groups)):
        phi = np.zeros(n)
        phi[owner == c] = 1.0
        phi[free] = lu.solve(-(Kfix @ phi[fixed]))
        phis.append(phi)
    return np.array([[pa @ (K @ pb) for pb in phis] for pa in phis])


def layer_case(layer: str, spacing_x: float | None, h: float = 0.01):
    """{'ctot', 'cc', 'cg'} in aF/um for one STACK layer's min-width wire,
    alone (spacing_x None: cc 0) or beside a second at spacing_x times the
    layer's min spacing."""
    m = STACK[layer]
    z0, z1, w = m["z"], m["z"] + m["t"], m["w"]
    if spacing_x is None:
        C = solve([(-w / 2, w / 2, z0, z1)], h=h)
        return {"ctot": float(C[0, 0]), "cc": 0.0, "cg": float(C[0, 0])}
    s = m["s"] * spacing_x
    C = solve([(-s / 2 - w, -s / 2, z0, z1), (s / 2, s / 2 + w, z0, z1)],
              h=h)
    return {"ctot": float(C[0, 0]), "cc": float(-C[0, 1]),
            "cg": float(C[0, 0] + C[0, 1])}


def round_wire_over_ground(r: float, hc: float, k: float = K_OXIDE,
                           h: float = 0.01, slices: int = 40):
    """(solved, exact) aF/um for a round wire of radius r, centre hc over
    the ground plane, the wire drawn as `slices` stacked rectangles."""
    zs = np.linspace(hc - r, hc + r, slices + 1)
    rects = []
    for a, b in zip(zs[:-1], zs[1:]):
        zm = (a + b) / 2
        hw = float(np.sqrt(max(r * r - (zm - hc) ** 2, 0.0)))
        rects.append((-hw, hw, float(a), float(b)))
    C = solve([rects], k=k, h=h)
    exact = 2 * np.pi * k * EPS0_AF_UM / np.arccosh(hc / r)
    return float(C[0, 0]), float(exact)
