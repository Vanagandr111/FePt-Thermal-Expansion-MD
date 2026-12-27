"""Free bimetallic nanoparticles: fcc cluster generators (Phase 4).

Clusters are built from fcc sites on the i+j+k even integer grid
(positions in units of a/2), shifted into a vacuum box, pbc OFF -
a free particle, not a periodic cell.

Shapes (region definitions on the grid):
  cuboctahedron(n) : max(|i|,|j|,|k|) <= n  AND  |i|+|j|+|k| <= 2n
                     n=1 -> 13 atoms (center + 12 vertices).
  truncated_octahedron(n): |i|+|j|+|k| <= 3n  AND  max(|i|,|j|,|k|) <= 2n
                     (octahedron cut by a cube = truncated octahedron).
"""
import numpy as np


def _fcc_grid(n_max):
    """All fcc sites with |i|,|j|,|k| <= n_max and i+j+k even."""
    rng = range(-n_max, n_max + 1)
    pts = [(i, j, k) for i in rng for j in rng for k in rng
           if (i + j + k) % 2 == 0]
    return np.array(pts, dtype=float)


def _assign_species(n_atoms, x_pt, seed):
    """Random Fe/Pt alloy labels with n_pt = round(x_pt * n_atoms)."""
    rng = np.random.default_rng(int(seed))
    n_pt = int(round(float(x_pt) * n_atoms))
    n_pt = max(0, min(n_atoms, n_pt))
    labels = ['Pt'] * n_pt + ['Fe'] * (n_atoms - n_pt)
    rng.shuffle(labels)
    return labels


def _build(pts, a, x_pt, seed, margin=10.0):
    """Grid points (a/2 units) -> centered Atoms in a vacuum box."""
    from ase import Atoms
    pos = np.asarray(pts, dtype=float) * (float(a) / 2.0)
    labels = _assign_species(len(pos), x_pt, seed)
    lo, hi = pos.min(axis=0), pos.max(axis=0)
    cell = np.diag((hi - lo) + margin)
    pos = pos - lo + margin / 2.0
    atoms = Atoms(labels, positions=pos, cell=cell, pbc=False)
    return atoms


def cuboctahedron(n_shells, a=3.92, x_pt=0.5, seed=42):
    """Cuboctahedral fcc cluster (see module docstring for the region)."""
    n = max(1, int(n_shells))
    pts = _fcc_grid(n)
    keep = (np.abs(pts).max(axis=1) <= n) & \
        (np.abs(pts).sum(axis=1) <= 2 * n)
    return _build(pts[keep], a, x_pt, seed)


def truncated_octahedron(n_shells, a=3.92, x_pt=0.5, seed=42):
    """Truncated-octahedral fcc cluster (region in the docstring)."""
    n = max(1, int(n_shells))
    pts = _fcc_grid(2 * n)
    keep = (np.abs(pts).sum(axis=1) <= 3 * n) & \
        (np.abs(pts).max(axis=1) <= 2 * n)
    return _build(pts[keep], a, x_pt, seed)


def neighbor_pairs(positions, factor=1.2):
    """Index pairs (i<j) closer than factor * shortest distance.

    For an fcc cluster the shortest distance is the nn distance a/sqrt(2)
    and the second shell sits at sqrt(2) ~ 1.41x, so factor=1.2 keeps
    exactly the first shell.
    """
    pos = np.asarray(positions, float)
    diff = pos[:, None, :] - pos[None, :, :]
    d = np.sqrt((diff ** 2).sum(axis=-1))
    iu = np.triu_indices(len(pos), k=1)
    dd = d[iu]
    d_min = float(dd[dd > 0].min()) if (dd > 0).any() else 0.0
    if d_min <= 0:
        return np.array([], dtype=int), np.array([], dtype=int)
    mask = (dd > 0) & (dd < factor * d_min)
    return np.array(iu[0][mask], dtype=int), np.array(iu[1][mask], dtype=int)


def lindemann_index(distances):
    """Lindemann delta = std(d) / mean(d) over pairs x time.

    distances: (S, P) NN-pair distances in Angstrom.
    delta ~ 0.05-0.1 marks melting of a metallic cluster.
    Returns None with no usable data.
    """
    d = np.asarray(distances, float)
    if d.size == 0 or not np.isfinite(d).all():
        return None
    mean = float(d.mean())
    if mean <= 0:
        return None
    return float(d.std() / mean)


def initial_radius(positions):
    """Max distance from the centre of mass: the bound-cluster radius.

    Measured on the relaxed starting cluster; the reference for the
    evaporation fraction below.
    """
    pos = np.asarray(positions, float)
    if pos.size == 0:
        return 0.0
    com = pos.mean(axis=0)
    return float(np.linalg.norm(pos - com, axis=1).max())


def evaporation_fraction(final_positions, r0, factor=1.5):
    """Fraction of atoms beyond `factor` * r0 from the centre of mass.

    In a free cluster (pbc off, vacuum box) the bound phase keeps its
    radius within ~10-20% of r0 (thermal expansion of the drop); an
    atom past 1.5*r0 has outrun the cohesive attraction - it evaporated.
    `factor` = 1.5 is an indicator threshold, documented in
    docs/PHYSICAL_VALIDATION.md section 7; returns 0.0 without data.
    """
    pos = np.asarray(final_positions, float)
    if pos.size == 0 or not np.isfinite(r0) or r0 <= 0:
        return 0.0
    com = pos.mean(axis=0)
    r = np.linalg.norm(pos - com, axis=1)
    return float(np.count_nonzero(r > factor * r0) / len(r))


def state_from_lindemann(delta, threshold=0.1):
    """'solid' / 'liquid' from the Lindemann index (classic criterion:
    thermal displacements above ~10% of the NN distance = melted).
    None when delta is unavailable.
    """
    if delta is None or delta != delta:
        return None
    return 'liquid' if float(delta) >= threshold else 'solid'
