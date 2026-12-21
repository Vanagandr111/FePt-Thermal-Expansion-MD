"""Phase-4 nanoparticle generators and Lindemann index (TDD, RED first)."""
import numpy as np
import pytest

import nanoparticle as npmod


def test_cuboctahedron_shells1_is_13_atoms():
    at = npmod.cuboctahedron(1, a=4.0, x_pt=0.5, seed=1)
    assert len(at) == 13
    assert not at.pbc.any()                     # free particle
    # nn distance of fcc = a/sqrt(2)
    d = at.get_all_distances(mic=False)
    d_pos = d[d > 0]
    assert d_pos.min() == pytest.approx(4.0 / np.sqrt(2.0), rel=1e-9)
    # centered in its vacuum box
    center = (at.cell.lengths() - 10.0) / 2.0 + 5.0
    com = at.get_positions().mean(axis=0)
    assert np.allclose(com, center, atol=1e-9)


def test_cuboctahedron_region_and_growth():
    at2 = npmod.cuboctahedron(2, a=4.0, x_pt=0.5, seed=1)
    assert len(at2) > 13
    # every site satisfies the defining region: reconstruct grid coords
    # relative to the box center (the cluster is inversion-symmetric,
    # so the box center IS the lattice origin of the region)
    a = 4.0
    pos = at2.get_positions() - at2.cell.lengths() / 2.0
    ijk = np.round(pos / (a / 2.0)).astype(int)
    assert np.allclose(ijk * (a / 2.0), pos, atol=1e-9)   # on the grid
    assert (ijk.sum(axis=1) % 2 == 0).all()               # fcc parity
    assert np.abs(ijk).max(axis=1).max() <= 2
    assert np.abs(ijk).sum(axis=1).max() <= 4


def test_truncated_octahedron_region():
    n = 2
    at = npmod.truncated_octahedron(n, a=4.0, x_pt=0.5, seed=1)
    assert len(at) > 13
    pos = at.get_positions() - at.cell.lengths() / 2.0
    ijk = np.round(pos / 2.0).astype(int)                 # a = 4.0
    assert (ijk.sum(axis=1) % 2 == 0).all()
    assert np.abs(ijk).sum(axis=1).max() <= 3 * n
    assert np.abs(ijk).max(axis=1).max() <= 2 * n


def test_composition_tracks_x_pt():
    at = npmod.cuboctahedron(3, a=4.0, x_pt=0.7, seed=7)
    frac = at.get_chemical_symbols().count('Pt') / len(at)
    assert abs(frac - 0.7) <= 1.0 / len(at)


def test_neighbor_pairs_shell_of_cuboctahedron():
    at = npmod.cuboctahedron(1, a=4.0, x_pt=0.5, seed=1)
    i, j = npmod.neighbor_pairs(at.get_positions())
    # cuboctahedron graph: 12 center bonds + 24 outer edges = 36
    assert len(i) == 36
    d = np.linalg.norm(at.get_positions()[i] - at.get_positions()[j], axis=1)
    assert np.allclose(d, 4.0 / np.sqrt(2.0), rtol=1e-9)


def test_lindemann_static_is_zero_and_hopping_is_large():
    pos0 = np.zeros((3, 2))
    assert npmod.lindemann_index(np.full((5, 3), 2.7)) == \
        pytest.approx(0.0, abs=1e-12)
    rng = np.random.default_rng(0)
    series = 2.7 + 0.01 * rng.standard_normal((50, 3))    # vibration
    assert npmod.lindemann_index(series) < 0.01
    hop = np.full((10, 3), 2.7)
    hop[5:] = 4.5                                         # melt-like hop
    assert npmod.lindemann_index(hop) > 0.1
    assert npmod.lindemann_index(np.array([])) is None
