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


_NATIVE = None  # None = not tried yet; False = no native; else ctypes lib


def _native_lib():
    """ctypes-мост к native/bin/fept_native.dll (Rust, fast-anything a1)."""
    global _NATIVE
    if _NATIVE is None:
        _NATIVE = False
        try:
            import ctypes
            import os
            here = os.path.dirname(os.path.abspath(__file__))
            path = os.path.normpath(os.path.join(
                here, '..', 'native', 'bin', 'fept_native.dll'))
            lib = ctypes.CDLL(path)
            lib.fept_xyz_frame.restype = ctypes.c_void_p
            lib.fept_xyz_frame.argtypes = [
                ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t,
                ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_double, ctypes.c_int]
            lib.fept_free.argtypes = [ctypes.c_void_p]
            lib.fept_free.restype = None
            _NATIVE = lib
        except Exception:
            _NATIVE = False
    return _NATIVE


def xyz_frame(symbols, positions, cell, energy=None):
    """One extended-XYZ frame (the standard OVITO/VMD/ASE read).

    Layout every XYZ program accepts: atom count, then one key
    line with Lattice/Properties/pbc, then symbol + x y z rows.
    """
    lib = _native_lib()
    if lib is not None:
        try:
            import ctypes
            n = min(len(symbols), len(positions))
            pos = np.asarray(positions, dtype=np.float64)
            cell_a = np.asarray(cell, dtype=np.float64).reshape(-1)
            if (pos.ndim == 2 and pos.shape[0] >= n and pos.shape[1] == 3
                    and cell_a.size == 9
                    and all(isinstance(s, str) and '\n' not in s
                            for s in symbols[:n])):
                pos_n = np.ascontiguousarray(pos[:n], dtype=np.float64)
                cell_n = np.ascontiguousarray(cell_a, dtype=np.float64)
                syms = '\n'.join(symbols[:n]).encode('utf-8')
                ptr = lib.fept_xyz_frame(
                    syms, len(symbols), n,
                    pos_n.ctypes.data, cell_n.ctypes.data,
                    0.0 if energy is None else float(energy),
                    0 if energy is None else 1)
                if ptr:
                    out = ctypes.string_at(ptr).decode('utf-8')
                    lib.fept_free(ptr)
                    return out
        except Exception:
            pass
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
