# -*- coding: utf-8 -*-
"""Per-step trajectory writer: OVITO-readable extended-XYZ frames.

Guards the visualization contract requested for the project:
one file, one frame PER MD STEP, all atoms, standard extended-XYZ
layout (count / Lattice+Properties key line / atom rows), positions
wrapped into the periodic box. A write error must disable the
writer, never kill the MD run.
"""
import io
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ROOT, 'scripts'))

import traj_writer as tw  # noqa: E402  (module created by this task)


def _atoms():
    from ase import Atoms
    return Atoms('Fe2Pt2',
                 positions=[[0.0, 0.0, 0.0],
                            [1.8, 1.8, 0.0],
                            [1.8, 0.0, 1.8],
                            [0.0, 1.8, 1.8]],
                 cell=[3.6, 3.6, 3.6], pbc=True)


def test_one_frame_per_call_extended_xyz_layout():
    atoms = _atoms()
    fh = io.StringIO()
    w = tw.TrajWriter(atoms, fh)
    for _ in range(3):
        w()
    lines = fh.getvalue().splitlines()
    # 3 frames x (count line + key line + 4 atom rows)
    assert len(lines) == 3 * 6
    assert lines[0] == '4'
    assert 'Lattice="3.600000 0.000000 0.000000 0.000000 3.600000' in lines[1]
    assert 'Properties=species:S:1:pos:R:3' in lines[1]
    assert 'pbc="T T T"' in lines[1]
    # frame boundaries: each next frame restarts with the atom count
    assert lines[6] == '4'
    assert lines[12] == '4'
    assert w.frames == 3
    for row in lines[2:6]:
        parts = row.split()
        assert parts[0] in ('Fe', 'Pt')
        float(parts[1]), float(parts[2]), float(parts[3])


def test_positions_are_wrapped_into_the_box():
    from ase import Atoms
    atoms = Atoms('Fe', positions=[[4.1, -0.3, 7.5]],
                  cell=[3.6, 3.6, 3.6], pbc=True)
    fh = io.StringIO()
    tw.TrajWriter(atoms, fh)()
    row = fh.getvalue().splitlines()[2].split()
    x, y, z = float(row[1]), float(row[2]), float(row[3])
    assert 0.0 <= x < 3.6 and 0.0 <= y < 3.6 and 0.0 <= z < 3.6
    assert abs(x - 0.5) < 1e-9
    assert abs(y - 3.3) < 1e-9
    assert abs(z - 0.3) < 1e-9


def test_write_error_disables_writer_without_raising():
    class BrokenFh:
        def write(self, _s):
            raise OSError('disk full')

        def flush(self):
            pass

        def close(self):
            pass

    w = tw.TrajWriter(_atoms(), BrokenFh())
    w()                       # must NOT raise
    assert w.failed
    w()                       # stays silent afterwards
    assert w.failed


def test_periodic_flush_not_per_frame():
    class CountingFh(io.StringIO):
        def __init__(self):
            super().__init__()
            self.flushes = 0

        def flush(self):
            self.flushes += 1
            super().flush()

    fh = CountingFh()
    w = tw.TrajWriter(_atoms(), fh, flush_every=100)
    for _ in range(250):
        w()
    assert fh.flushes == 2     # frames 100 and 200 only
    assert w.frames == 250


def test_attaches_to_ase_dynamics_one_frame_per_step():
    """Real ASE dynamics: interval=1 -> exactly one frame per MD step."""
    from ase import Atoms, units
    from ase.calculators.emt import EMT
    from ase.md.langevin import Langevin

    atoms = Atoms('Pt4',
                  positions=[[0.0, 0.0, 0.0], [3.0, 0.0, 0.0],
                             [0.0, 3.0, 0.0], [0.0, 0.0, 3.0]],
                  cell=[8.0, 8.0, 8.0], pbc=True)
    atoms.calc = EMT()
    fh = io.StringIO()
    w = tw.TrajWriter(atoms, fh)
    dyn = Langevin(atoms, 1.0 * units.fs, temperature_K=300.0,
                   friction=0.01 / units.fs)
    dyn.attach(w, interval=1)
    dyn.run(10)
    # ASE fires observers once at nsteps==0 (initial-structure frame)
    # and then once per MD step -> 1 + 10 frames
    assert w.frames == 11
    assert len(fh.getvalue().splitlines()) == 11 * (2 + 4)


def test_xyz_frame_helper_lives_here_and_keeps_public_api():
    """xyz_frame moved from run_main_mace; public API must not break."""
    import numpy as np
    text = tw.xyz_frame(['Fe'], np.zeros((1, 3)), np.diag([3.0, 3.0, 3.0]),
                        energy=-1.0)
    lines = text.splitlines()
    assert lines[0] == '1'
    assert 'energy=-1.000000' in lines[1]
