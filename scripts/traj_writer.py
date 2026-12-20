# -*- coding: utf-8 -*-
"""Per-step extended-XYZ trajectory writer for OVITO / VMD / ASE.

Contract (visualization for run verification):
  * one FILE per (composition, temperature) point,
  * one FRAME per MD step, all atoms in every frame,
  * standard extended-XYZ layout — count line, key line with
    Lattice/Properties/pbc, then one symbol + x y z row per atom,
  * positions wrapped into the periodic box (compact trajectory,
    every frame renders directly in OVITO Basic).

Usage in the engine::

    fh = open(path, 'w')
    dyn_md.attach(TrajWriter(atoms, fh), interval=1)

xyz_frame() also lives here (moved from run_main_mace): it is the
single source of the frame format for BOTH writers — the per-step
trajectory and the existing thermo-interval .xyz export. The public
name keeps resolving as run_main_mace.xyz_frame.
"""
import numpy as np


def xyz_frame(symbols, positions, cell, energy=None):
    """One extended-XYZ frame (the standard OVITO/VMD/ASE read).

    Layout every XYZ program accepts: atom count, then one key
    line with Lattice/Properties/pbc, then symbol + x y z rows.
    """
    lat = ' '.join('{:.6f}'.format(float(v))
                   for v in np.asarray(cell).reshape(-1))
    key = ('Lattice="{}" Properties=species:S:1:pos:R:3 '
           'pbc="T T T"').format(lat)
    if energy is not None:
        key += ' energy={:.6f}'.format(float(energy))
    out = [str(len(symbols)), key]
    for sym, p in zip(symbols, positions):
        out.append('{} {:.6f} {:.6f} {:.6f}'.format(
            sym, float(p[0]), float(p[1]), float(p[2])))
    return '\n'.join(out) + '\n'


class TrajWriter:
    """Append one extended-XYZ frame per call (one MD step).

    Attach with ``interval=1`` to record EVERY step. Frames carry
    positions + cell only (no energy): getting the potential energy
    would force a second calculator evaluation per step and double
    the MD cost. A write error disables the writer instead of
    killing the run — the simulation is more valuable than the
    trajectory.
    """

    def __init__(self, atoms, fh, flush_every=1000):
        self.atoms = atoms
        self.fh = fh
        self.flush_every = max(1, int(flush_every))
        self.frames = 0
        self.failed = False

    def __call__(self):
        if self.failed or self.fh is None:
            return
        try:
            cell = np.asarray(self.atoms.cell, dtype=float)
            pos = np.asarray(self.atoms.get_positions(), dtype=float)
            frac = pos @ np.linalg.inv(cell)
            pos = (frac - np.floor(frac)) @ cell
            self.fh.write(xyz_frame(
                self.atoms.get_chemical_symbols(), pos, cell))
            self.frames += 1
            if self.frames % self.flush_every == 0:
                self.fh.flush()
        except Exception as exc:        # noqa: BLE001 - never kill MD
            self.failed = True
            try:
                self.fh.close()
            except Exception:           # noqa: BLE001
                pass
            print('  [traj] disabled after write error: {}'.format(exc),
                  flush=True)
