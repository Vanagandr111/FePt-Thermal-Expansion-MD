# -*- coding: utf-8 -*-
"""Order parameters for the phase-transition block.

Three independent observables, each answering a different question:

* S(t)  -- Bragg-Williams long-range order of the CHEMICAL sublattices
           (Fe <-> Pt swapping). It says whether the crystal is
           chemically ordered (L1_0/L12) or disordered (A1).
* q4/q6 -- Steinhardt bond-orientational order. It says whether the
           crystal still has crystalline symmetry, i.e. whether a drop
           in S is chemical disordering or actual melting.
* rho   -- number density, the third melting/collapse witness.

Melting must not be reported as disordering: the acceptance test needs
S to fall while q6 stays above Q_WARN_CRYSTAL.

Physics notes (v2.4.5 customer review):

* S is taken as the MAXIMUM over all crystallographically equivalent
  sublattices, clipped to [0, 1]. Pinning a single sublattice makes an
  ordered cell that merely moved its order to another equivalent
  sublattice (or drifted its centre of mass) read S = -1/3 - worse
  than random - while the crystal is still perfectly ordered L1_2.
* Bond vectors MUST include the periodic image shift
  (neighbour_list 'S'): pos[j] - pos[i] alone points across the box in
  a periodic cell, which made q6 depend on the supercell size and rise
  above the fcc reference when heated.
* Neighbours are exactly the 12 nearest of each atom (adaptive to the
  thermally expanded cell), then q_lm is Lechner-Dellago averaged over
  the atom and its neighbours: ideal fcc gives q6 = 0.5745 +- 0.005
  and q4 = 0.1909 +- 0.005 at any cell size.
"""
import math

import numpy as np

# First coordination shell of fcc/a1 sits near 4.6 A at a ~ 3.9 A. The
# neighbour search itself uses a generous fixed radius; the strict
# top-12 selection afterwards is what defines the shell.
R_CUT_DEFAULT = 5.0
Q_WARN_CRYSTAL = 0.35        # q6 below this means "not a crystal anymore"
Q6_FCC_REF = 0.5745          # ideal fcc reference (acceptance test)


def corner_indices_from_scaled(sc, nx, ny, nz):
    """Corner sublattice from ALREADY KNOWN scaled positions.

    Must be evaluated on the structure AS GENERATED: the 0 K relaxation
    in run_point nudges the atoms off the ideal sites by more than the
    1e-4 tolerance, and then every corner index is lost (S came back
    as None for a perfect L1_2 cell).
    """
    n = np.array([nx, ny, nz], dtype=float)
    prod = sc * n
    frac = np.abs(prod - np.round(prod))
    return np.where((frac < 1e-4).all(axis=1))[0]


def sublattice_corner_indices(atoms, nx, ny, nz):
    """Corner indices of the AS-IS structure (see corner_indices_from_scaled)."""
    return corner_indices_from_scaled(atoms.get_scaled_positions(wrap=True),
                                      nx, ny, nz)


def layer_indices_from_scaled(sc, nz):
    """Even z-layers for L1_0 from known scaled positions."""
    layer = np.round(np.asarray(sc)[:, 2] * nz).astype(int) % 2
    return np.where(layer == 0)[0]


def sublattice_layer_indices(atoms, nz):
    """Indices of the even z-layers for L1_0 (layers alternate A/B)."""
    return layer_indices_from_scaled(atoms.get_scaled_positions(wrap=True),
                                     nz)


def sublattice_sites(kind, sc, nx, ny, nz):
    """One index array per crystallographically equivalent sublattice.

    L1_2 has 4: the corner site plus the three face sites (0.5,0,0),
    (0,0.5,0), (0,0,0.5). L1_0 has 2 layers per axis (6 total). A1 has
    no sublattice at all - the whole cell is one, so S sits at 0.
    """
    sc = np.asarray(sc, dtype=float)
    n = np.array([nx, ny, nz], dtype=float)
    prod = sc * n
    frac = np.abs(prod - np.round(prod))
    whole = frac < 1e-4
    if kind == 'l12':
        # fcc/L1_2 basis: corner (0,0,0) + the three FACE centres
        # (0.5,0.5,0), (0.5,0,0.5), (0,0.5,0.5) - two coordinates at
        # 0.5, one whole. (The edge midpoints (0.5,0,0) etc. are NOT
        # lattice sites: they made the face sublattices empty.)
        sites = [np.where(whole.all(axis=1))[0]]
        half = np.abs(frac - 0.5) < 1e-4
        for ax in range(3):
            mask = whole[:, ax].copy()
            for other in range(3):
                if other != ax:
                    mask &= half[:, other]
            sites.append(np.where(mask)[0])
        return sites
    if kind == 'l10':
        sites = []
        for ax in range(3):
            # fcc (001) has TWO sub-planes per cell: basis z=0 and
            # z=0.5. Plain round(prod)%2 merged them (np.round(0.5)
            # is 0), so a perfect L1_0 read S=0: every mixed parity
            # held Pt_frac 0.500. Index the half-planes instead:
            # round(2*prod)%2 puts the alternating Fe/Pt planes of
            # L1_0 on different parities (verified: 0.000 / 1.000).
            layer = np.round(2.0 * prod[:, ax]).astype(int) % 2
            for parity in (0, 1):
                sites.append(np.where(layer == parity)[0])
        return sites
    return [np.arange(len(sc))]


def bragg_williams(atoms, site_idx, element):
    """Long-range order S = (c_site - x) / (1 - x).

    `site_idx` are the sites that hold `element` in the perfectly ordered
    structure (corners for L1_2, even layers for L1_0). For a random A1
    solid solution c_site == x, so S == 0; for the perfect ordered cell
    c_site == 1, so S == 1.
    """
    if len(site_idx) == 0:
        return float('nan')
    x = sum(1 for s in atoms.get_chemical_symbols()
            if s == element) / float(len(atoms))
    if abs(1.0 - x) < 1e-9:
        return float('nan')
    c_site = sum(1 for i in site_idx
                 if atoms[int(i)].symbol == element) / float(len(site_idx))
    return (c_site - x) / (1.0 - x)


def long_range_order(atoms, kind, comp, init_scaled, nx, ny, nz):
    """Best-matching sublattice order, clipped to [0, 1].

    Fixes the customer bug S = -1/3 at 1600 K: a single pinned
    sublattice reports -1/3 when the order simply lives on one of the
    other equivalent sublattices (a fully ordered L1_2 cell!). The
    invariant answer is the maximum over all equivalent sublattices.
    """
    if abs(1.0 - comp) < 1e-9 or abs(comp) < 1e-9:
        return float('nan')
    element = 'Pt' if comp <= 0.5 else 'Fe'   # minority species
    best = float('-inf')
    for idx in sublattice_sites(kind, init_scaled, nx, ny, nz):
        if len(idx) == 0:
            continue
        s = bragg_williams(atoms, idx, element)
        if s == s:                            # not NaN
            best = max(best, s)
    if best == float('-inf'):
        return float('nan')
    return max(0.0, min(1.0, best))


# Bragg-Williams S verdict thresholds (indicators, not a coexistence
# calculation): ideal L1_0/L1_2 reads 1.0, a random A1 solution reads
# ~0 with a sampling spread that shrinks with cell size; 0.7 / 0.3 sit
# in the empty gap between them. Documented in
# docs/PHYSICAL_VALIDATION.md sec. 8.
ORDERED_MIN = 0.7
DISORDERED_MAX = 0.3


def order_label(s, ordered='L10'):
    """A1 / transition / L10 verdict from a Bragg-Williams S value.

    `ordered` names the ordered phase for this composition ('L10' at
    x=0.5, 'L12' at x=0.25/0.75). None/NaN -> 'n/a'.
    """
    if s is None:
        return 'n/a'
    try:
        s = float(s)
    except (TypeError, ValueError):
        return 'n/a'
    if s != s:
        return 'n/a'
    if s >= ORDERED_MIN:
        return str(ordered)
    if s <= DISORDERED_MAX:
        return 'A1'
    return 'transition'


def order_summary(rows, ordered='L10'):
    """Aggregate the production S(t) rows into end-state numbers.

    rows: the `_ph['rows']` dicts ({'S': ...} or None). Returns
    S_med / S_end over the rows that carry a value, plus the
    order_label verdict of the median.
    """
    vals = [float(r['S']) for r in (rows or [])
            if isinstance(r, dict) and r.get('S') is not None]
    if not vals:
        return {'S_med': None, 'S_end': None, 'order_state': 'n/a'}
    med = float(np.median(vals))
    return {'S_med': round(med, 4), 'S_end': round(vals[-1], 4),
            'order_state': order_label(med, ordered)}


def _bonds_top12(atoms, r_max):
    """Bond vectors WITH periodic image shifts, strictly 12 nearest."""
    from ase.neighborlist import neighbor_list
    n = len(atoms)
    i_idx, j_idx, shift, d = neighbor_list('ijSd', atoms, r_max)
    good = d > 1e-8
    i_idx, j_idx, shift, d = (i_idx[good], j_idx[good],
                              shift[good], d[good])
    if len(i_idx) == 0:
        return None
    pos = atoms.get_positions()
    cell = np.asarray(atoms.cell)
    vec = pos[j_idx] + shift.dot(cell) - pos[i_idx]
    order = np.lexsort((d, i_idx))
    i_idx, j_idx, vec, d = (i_idx[order], j_idx[order],
                            vec[order], d[order])
    # exactly the 12 nearest neighbours of every atom: adaptive to the
    # thermally expanded cell, never swallows the second shell and
    # never loses neighbours to a shrinking 1.25*min cutoff
    cnt = np.bincount(i_idx, minlength=n)
    starts = np.repeat(np.cumsum(cnt) - cnt, cnt)
    rank = np.arange(len(i_idx)) - starts
    keep = rank < 12
    i_idx, j_idx, vec, d = (i_idx[keep], j_idx[keep],
                            vec[keep], d[keep])
    if len(i_idx) == 0:
        return None
    return i_idx, j_idx, vec, d, n


_NATIVE = None  # None = not tried; False = unavailable; else ctypes lib


def _native_lib():
    """ctypes-мост к native/bin/fept_native.dll (Rust, fast-anything a3)."""
    global _NATIVE
    if _NATIVE is None:
        _NATIVE = False
        try:
            import ctypes
            import os
            path = os.path.normpath(os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                '..', 'native', 'bin', 'fept_native.dll'))
            lib = ctypes.CDLL(path)
            lib.fept_bonds.restype = ctypes.c_longlong
            lib.fept_bonds.argtypes = [
                ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_double, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
            _NATIVE = lib
        except Exception:
            _NATIVE = False
    return _NATIVE


def _native_bonds(atoms, r_max):
    """Rust-поиск пар (замена ase.neighbor_list('ijSd')); None -> fallback."""
    lib = _native_lib()
    if lib is None:
        return None
    try:
        n = len(atoms)
        if n == 0:
            return None
        pos = np.ascontiguousarray(atoms.get_positions(), dtype=np.float64)
        cell = np.ascontiguousarray(np.asarray(atoms.cell), dtype=np.float64)
        cap = 128 * n
        i_idx = np.empty(cap, dtype=np.int32)
        j_idx = np.empty(cap, dtype=np.int32)
        sv = np.empty(cap * 3, dtype=np.int32)
        dv = np.empty(cap, dtype=np.float64)
        m = lib.fept_bonds(n, pos.ctypes.data, cell.ctypes.data, float(r_max),
                           i_idx.ctypes.data, j_idx.ctypes.data,
                           sv.ctypes.data, dv.ctypes.data, cap)
        if m < 0 or m > cap:
            return None
        return (i_idx[:m].astype(np.int64), j_idx[:m].astype(np.int64),
                sv[:m * 3].reshape(m, 3).astype(np.int64), dv[:m])
    except Exception:
        return None


def _bonds_native(atoms, r_max):
    """Тот же результат, что _bonds_top12, но пары ищет Rust."""
    native = _native_bonds(atoms, r_max)
    if native is None:
        return None
    i_idx, j_idx, shift, d = native
    good = d > 1e-8
    i_idx, j_idx, shift, d = (i_idx[good], j_idx[good],
                              shift[good], d[good])
    if len(i_idx) == 0:
        return None
    pos = atoms.get_positions()
    cell = np.asarray(atoms.cell)
    vec = pos[j_idx] + shift.dot(cell) - pos[i_idx]
    order = np.lexsort((d, i_idx))
    i_idx, j_idx, vec, d = (i_idx[order], j_idx[order],
                            vec[order], d[order])
    n = len(atoms)
    cnt = np.bincount(i_idx, minlength=n)
    starts = np.repeat(np.cumsum(cnt) - cnt, cnt)
    rank = np.arange(len(i_idx)) - starts
    keep = rank < 12
    i_idx, j_idx, vec, d = (i_idx[keep], j_idx[keep],
                            vec[keep], d[keep])
    if len(i_idx) == 0:
        return None
    return i_idx, j_idx, vec, d, n


def steinhardt_q(atoms, l, r_cut=None):
    """Lechner-Dellago averaged q_l over all atoms with neighbours.

    Bond vectors include the periodic image shift (see module doc);
    neighbours are the strict 12 nearest; then

      q_lm(i)  = (1/12) sum_j Y_lm(theta_j, phi_j),
      q_bar_lm(i) = (q_lm(i) + sum_j q_lm(j)) / 13,
      q_l(i) = sqrt( 4*pi/(2l+1) * sum_m |q_bar_lm(i)|^2 ),

    and q_l is averaged over atoms. Ideal fcc: q6 = 0.5745, q4 = 0.1909
    (independent of the supercell size - verified 2x2x2 / 3x3x3 / 4x4x4).
    """
    from scipy.special import sph_harm_y
    r_max = float(r_cut) if r_cut else R_CUT_DEFAULT
    got = _bonds_native(atoms, r_max)
    if got is None:
        got = _bonds_top12(atoms, r_max)
    if got is None:
        return float('nan')
    return _q_from_bonds(got, l)


def _q_from_bonds(got, l):
    """q_l по уже найденным связям (общая часть steinhardt_q / steinhardt_qs)."""
    from scipy.special import sph_harm_y
    i_idx, j_idx, vec, d, n = got
    theta = np.arccos(np.clip(vec[:, 2] / d, -1.0, 1.0))
    phi = np.arctan2(vec[:, 1], vec[:, 0])
    counts = np.bincount(i_idx, minlength=n).astype(float)
    q_lm = np.zeros((2 * l + 1, n), dtype=complex)
    for k, m in enumerate(range(-l, l + 1)):
        np.add.at(q_lm[k], i_idx, sph_harm_y(l, m, theta, phi))
    nz = counts > 0
    q_lm[:, nz] /= counts[nz]
    # Lechner-Dellago: average each atom with its own neighbours
    acc = np.zeros_like(q_lm)
    for k in range(2 * l + 1):
        np.add.at(acc[k], i_idx, q_lm[k, j_idx])
    q_bar = (q_lm + acc) / (counts + 1.0)
    per_atom = np.sqrt((4.0 * np.pi / (2 * l + 1)) *
                       np.sum(np.abs(q_bar[:, nz]) ** 2, axis=0))
    return float(per_atom.mean())


def steinhardt_qs(atoms, ls=(4, 6), r_cut=None):
    """Несколько q_l за ОДИН поиск соседей (q4 и q6 на thermo-шагах).

    Результат совпадает с последовательными steinhardt_q(atoms, l)
    бит-в-бит: те же связи, те же операции, тот же порядок.
    """
    r_max = float(r_cut) if r_cut else R_CUT_DEFAULT
    got = _bonds_native(atoms, r_max)
    if got is None:
        got = _bonds_top12(atoms, r_max)
    if got is None:
        return tuple(float('nan') for _ in ls)
    return tuple(_q_from_bonds(got, int(l)) for l in ls)


def steinhardt_q6_real(atoms, r_cut=R_CUT_DEFAULT):
    """Alias kept for callers that ask for q6 explicitly."""
    return steinhardt_q(atoms, 6, r_cut)


def mc_attempts_eff(requested, natoms):
    """Resolve the swap attempts per sweep: <=0/None -> one per atom.

    A textbook MC sweep is one trial move per atom; the old fixed default
    of 10 attempts could not rearrange a 256-atom cell in any reasonable
    run length, so ordering never converged. Explicit positive values are
    honoured unchanged (tests and tuned runs pass them).
    """
    try:
        req = int(requested)
    except (TypeError, ValueError):
        req = 0
    if req <= 0:
        return max(1, int(natoms))
    return req


def mc_swap_sweep(atoms, calc, temp_k, attempts, idx_a, idx_b, rng):
    """K Metropolis Fe<->Pt swap attempts, energy only (no forces).

    Returns the acceptance fraction. Delta E is evaluated with the
    calculator in energy-only mode: no stress, no autograd - on the RTX
    3070 Ti a stress evaluation costs several times an energy one.
    """
    if temp_k <= 0 or attempts <= 0 or len(idx_a) == 0 or len(idx_b) == 0:
        return float('nan')
    k_b = 8.617333262145e-5          # eV/K
    beta = 1.0 / (k_b * float(temp_k))
    symbols = atoms.get_chemical_symbols()
    acc = 0
    try:
        e0 = atoms.get_potential_energy()
    except Exception:                 # noqa: BLE001
        return float('nan')
    for _ in range(int(attempts)):
        i = int(rng.choice(idx_a))
        j = int(rng.choice(idx_b))
        if symbols[i] == symbols[j]:
            continue
        symbols[i], symbols[j] = symbols[j], symbols[i]
        atoms.set_chemical_symbols(symbols)
        try:
            e1 = atoms.get_potential_energy()
        except Exception:             # noqa: BLE001
            symbols[i], symbols[j] = symbols[j], symbols[i]
            atoms.set_chemical_symbols(symbols)
            continue
        de = e1 - e0
        if de <= 0.0 or rng.random() < math.exp(-beta * de):
            e0 = e1
            acc += 1
        else:
            symbols[i], symbols[j] = symbols[j], symbols[i]
            atoms.set_chemical_symbols(symbols)
    return acc / float(attempts)


def number_density(atoms):
    """Atoms per A^3 (the melting witness together with q6)."""
    v = atoms.get_volume()
    return float(len(atoms) / v) if v > 0 else float('nan')
