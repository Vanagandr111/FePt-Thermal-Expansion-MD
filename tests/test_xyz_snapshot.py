# -*- coding: utf-8 -*-
"""MD visualisation: standard extended-XYZ frames + per-T snapshot PNG.

Guards the format every external program must read (OVITO/VMD/ASE)
and the orthorhombic box preset the customer asked for.
"""
import os
import sys

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ROOT, 'scripts'))

import run_main_mace as eng  # noqa: E402


def test_xyz_frame_is_standard_extended_xyz():
    symbols = ['Fe', 'Pt', 'Fe', 'Pt']
    pos = np.array([[0.0, 0.0, 0.0],
                    [1.8, 1.8, 1.8],
                    [1.8, 1.8, 0.0],
                    [0.0, 1.8, 1.8]])
    cell = np.diag([3.6, 3.6, 3.6])
    text = eng.xyz_frame(symbols, pos, cell, energy=-12.5)
    lines = text.splitlines()
    # line 1: atom count, line 2: the standard key line, then N atoms
    assert lines[0] == '4'
    assert len(lines) == 6
    key = lines[1]
    assert 'Lattice="3.600000 0.000000 0.000000 0.000000 3.600000' in key
    assert 'Properties=species:S:1:pos:R:3' in key
    assert 'pbc="T T T"' in key
    assert 'energy=-12.500000' in key
    # atom rows: symbol + three floats
    for row, sym in zip(lines[2:], symbols):
        parts = row.split()
        assert parts[0] == sym
        assert len(parts) == 4
        float(parts[1]), float(parts[2]), float(parts[3])
    # orthorhombic cell keeps all nine lattice numbers in row-major order
    text2 = eng.xyz_frame(['Cu'], np.zeros((1, 3)),
                          np.diag([3.0, 4.0, 5.0]))
    assert 'Lattice="3.000000 0.000000 0.000000 0.000000 4.000000' in \
        text2.splitlines()[1]
    assert '5.000000' in text2.splitlines()[1]


def test_render_snapshot_writes_png(tmp_path):
    from ase import Atoms
    atoms = Atoms('Fe2Pt2',
                  positions=[[0, 0, 0], [1.8, 1.8, 0],
                             [1.8, 0, 1.8], [0, 1.8, 1.8]],
                  cell=[3.6, 4.8, 4.8], pbc=True)
    out = str(tmp_path / 'snap.png')
    eng.render_snapshot(atoms, out)
    assert os.path.isfile(out)
    with open(out, 'rb') as f:
        head = f.read(8)
    assert head == b'\x89PNG\r\n\x1a\n'
    assert os.path.getsize(out) > 10_000      # a real picture, not a stub


def test_ortho_box_preset_is_in_the_ui():
    html = open(os.path.join(_ROOT, 'gui', 'static', 'index.html'),
                encoding='utf-8').read()
    # the preset sets three DIFFERENT axes (3 x 4 x 5)
    assert 'orthonew: [3, 4, 5]' in html
    assert "setBoxKind('orthonew')" in html
    assert 'Орторомбическая' in html
    # octagonal prism preset: square block, four vertical edges cut
    assert 'octa: [4, 4, 4]' in html
    assert "setBoxKind('octa')" in html
    assert 'Октагональная' in html
    # the XYZ download button exists and points at the server endpoint
    assert "location.href = '/api/xyz'" in html
    assert '⬇ XYZ (траектория)' in html
