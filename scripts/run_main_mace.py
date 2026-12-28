#!/usr/bin/env python3
"""
run_main_mace.py — Fe-Pt thermal expansion via MACE neural potential (ASE-MD).
Cross-platform (Windows/Linux) with CPU/GPU selection. No Windows-only code.

Part of the main project D:/projects/Nikolay (LAMMPS pipeline is untouched:
this runner is an independent alternative to scripts/run_main.py).

Differences vs client's run_main_mace.py:
  1. device: auto cuda->cpu (client hardcoded device='cuda' -> crash w/o GPU)
  2. model search: --model, scripts/, potentials/, project root
     (client looked only in project root -> FileNotFoundError)
  3. NPT: Langevin thermostat + MTKBarostat (client had pure Langevin NVT ->
     frozen cell -> zero CTE: no thermal expansion at all)
  4. full temperature grid by default (client had TEMPS=[300] test stub)
  5. reads LAMMPS data file itself (client's ase.io.read with 'atomic' style
     and no Masses section produces wrong/undefined elements)

Usage (Windows / .venv-mace, Linux / venv — same flags):
  python scripts/run_main_mace.py --quick                 # smoke test
  python scripts/run_main_mace.py --device cuda           # GPU (auto->cpu)
  python scripts/run_main_mace.py --device cpu            # CPU only
  python scripts/run_main_mace.py                         # full 6x6 grid, 256 atoms
  python scripts/run_main_mace.py --grid 4 --eq 50000 --prod 100000 \
      --device cuda --out results_mace_gpu   # production, GPU
  python scripts/run_main_mace.py --model potentials/FePt_potential.pt

Device: --device auto (default) picks cuda when available, else cpu;
explicit --device cuda on a machine without CUDA falls back to CPU
with a warning instead of crashing.
"""
import os
import glob
import json
# CUDA: avoid allocator fragmentation (parallel workers + inductor temp
# buffers OOM'd on an 8 GiB card with 5 GiB still "free").
# garbage_collection_threshold:0.8 = the allocator reclaims segment slack
# itself before hitting the physical cap.  If a torch/driver combo rejects
# this key (rare on WDDM), the except-fallback below swaps in
# max_split_size_mb:128 — same intent, coarser tool.
os.environ.setdefault('PYTORCH_CUDA_ALLOC_CONF',
                      'expandable_segments:True,'
                      'garbage_collection_threshold:0.8')
# F. Keep compiler caches inside the project: a clean machine / fresh clone
# must not recompile triton+inductor from scratch on every first run.
_PROJ_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('TRITON_CACHE_DIR',
                      os.path.join(_PROJ_ROOT, '.cache', 'triton'))
os.environ.setdefault('TORCHINDUCTOR_CACHE_DIR',
                      os.path.join(_PROJ_ROOT, '.cache', 'inductor'))
# torch 2.6 defaults weights_only=True; e3nn/o3 constants.pt legitimately
# need a plain pickle -> force the old behaviour, else import dies with
# UnpicklingError (or hangs in an unreadable traceback) in any shell where
# this variable was not preset.
os.environ.setdefault('TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD', '1')
import argparse
import math
import subprocess
import sys
import time
import threading

import numpy as np

from mace.calculators import MACECalculator  # noqa: E402 (needs torch env)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lmp_helper as lmp                      # noqa: E402
from traj_writer import TrajWriter, xyz_frame  # noqa: E402 (frame format + per-step writer)
import nanoparticle as npart                  # noqa: E402 (free-cluster generators)
from aniso_barostat import AnisoBerendsen, IsoBerendsen     # noqa: E402  (no torch)
from order_params import (corner_indices_from_scaled,    # noqa: E402
                            layer_indices_from_scaled,
                            bragg_williams, steinhardt_q, steinhardt_qs,
                            mc_swap_sweep, mc_attempts_eff,
                            number_density,
                            long_range_order, order_summary,
                            Q_WARN_CRYSTAL)  # noqa: E402
import lmpdata                                # noqa: E402
from gen_structure import generate_structure  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
    # stderr TOO: a traceback printed to the default cp1251 console on a
    # Russian Windows raises UnicodeEncodeError and HIDES the real error
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# third-party DeprecationWarnings (torch.jit on py3.14, ASE renames) leak
# into the GUI console on every run - keep OUR messages, silence THEIR noise
import warnings as _warnings                       # noqa: E402
# our env var TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD (set above on
# purpose: old .model files carry numpy objects) makes mace warn
# on EVERY load, and torch always complains about
# expandable_segments on Windows - both are noise for the run log
_warnings.filterwarnings(
    'ignore', message='.*TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD.*')
_warnings.filterwarnings(
    'ignore', message='.*expandable_segments not supported.*')
_warnings.filterwarnings("ignore", category=DeprecationWarning,
                         module=r"torch(\.|$)")

import ase.units as units                     # noqa: E402
from ase import Atoms                         # noqa: E402
from ase.md.velocitydistribution import (     # noqa: E402
    MaxwellBoltzmannDistribution as _mb_legacy,
)

try:  # ASE >= 3.29 renamed it; calling the old name emits a
      # DeprecationWarning on every single MD point -> console noise
    from ase.md.velocitydistribution import thermalize_momenta as _mb_init
except ImportError:  # older ASE keeps the legacy name
    _mb_init = _mb_legacy
from ase.optimize import BFGS                 # noqa: E402

# NPT engine differs across ASE versions:
#   ASE >= 3.29  -> ase.md.nose_hoover_chain.IsotropicMTKNPT (all-in-one)
#   ASE 3.23-3.28 -> Langevin + ase.md.npt.MTKBarostat
#   ASE < 3.23   -> Langevin + ase.md.npt.NPT barostat hook
try:
    from ase.md.nose_hoover_chain import IsotropicMTKNPT
    _NPT_MODE = 'nhc'
except ImportError:
    IsotropicMTKNPT = None
    _NPT_MODE = 'langevin'
    from ase.md.langevin import Langevin
    try:
        from ase.md.npt import MTKBarostat
        _NPT_MODE = 'langevin+mtk'
    except ImportError:
        MTKBarostat = None
# anisotropic 9-DoF MTK (same module, ASE >= 3.29); None on older ASE,
# where the aniso branch falls back to weak-coupling AnisoBerendsen.
try:
    from ase.md.nose_hoover_chain import MTKNPT
except ImportError:
    MTKNPT = None

# The anisotropic branch always needs a plain NVT propagator (the barostat
# rescales the cell itself), so import it unconditionally.
try:
    from ase.md.langevin import Langevin       # noqa: E402
except ImportError:                            # pragma: no cover
    Langevin = None

_PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DATA = os.path.join(_PROJ, 'data')
_OUT = os.path.join(_PROJ, 'results_mace')
_PLOTS = os.path.join(_PROJ, 'plots')
_LAT = 3.615


def _rss_mb():
    """Current process RSS in MB (no psutil dependency in the env)."""
    try:
        import psutil
        return psutil.Process().memory_info().rss / 2 ** 20
    except Exception:
        pass
    try:
        import ctypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ('cb', ctypes.c_uint32),
                ('PageFaultCount', ctypes.c_uint32),
                ('PeakWorkingSetSize', ctypes.c_size_t),
                ('WorkingSetSize', ctypes.c_size_t),
                ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                ('PagefileUsage', ctypes.c_size_t),
                ('PeakPagefileUsage', ctypes.c_size_t)]

        buf = _PMC()
        buf.cb = ctypes.sizeof(_PMC)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(
                h, ctypes.byref(buf), buf.cb):
            return buf.WorkingSetSize / 2 ** 20
    except Exception:
        pass
    return -1.0


def _print_weights(calc_obj):
    """Audit line: how many model params carry requires_grad (must be 0).

    Frozen weights mean inference builds no autograd nodes on the weight
    path, so no weight activations are retained for backprop.
    """
    try:
        params = [p for m in getattr(calc_obj, 'models', [])
                  for p in m.parameters()]
        if not params:
            return
        grad = sum(1 for p in params if p.requires_grad)
        print('  [audit] model weights: {} params, requires_grad={} '
              '(0 = frozen, correct for inference)'.format(len(params), grad))
    except Exception:
        pass


def mem_report(tag=''):
    """Memory telemetry line (audit lever; read-only, no math effect).

    torch counters: peak allocator demand this process ever made (MB).
    rss: resident set of this process.  Empty line when torch missing.
    """
    try:
        import torch
        parts = ['  [mem {}]'.format(tag) if tag else '  [mem]']
        if torch.cuda.is_available():
            parts.append('alloc={:.0f}MB'.format(
                torch.cuda.max_memory_allocated() / 2 ** 20))
            parts.append('reserved={:.0f}MB'.format(
                torch.cuda.max_memory_reserved() / 2 ** 20))
        parts.append('rss={:.0f}MB'.format(_rss_mb()))
        print(' '.join(parts))
    except Exception:
        pass


# ── LAMMPS data reader (atomic style, types 1=Fe 2=Pt) ─────────────
def read_lammps_data(path):
    """Parse atomic-style LAMMPS data file written by gen_structure.py.

    Returns ase.Atoms with correct Fe/Pt symbols and orthorhombic cell.
    Parsing itself lives in scripts/lmpdata.py (shared with the GUI
    structure view) — this wrapper only adapts the exception type so the
    runner's error handling stays as before.
    """
    try:
        return lmpdata.read_lammps_data(path)
    except lmpdata.DataFileError as e:
        raise RuntimeError('bad LAMMPS data file: {}'.format(path)) from e


# ── model search ───────────────────────────────────────────────────
def find_model(cli_model):
    cands = []
    if cli_model:
        cands.append(cli_model)
    cands += [
        os.path.join(_PROJ, 'scripts', 'FePt-potential.pt'),
        os.path.join(_PROJ, 'scripts', 'FePt_potential.pt'),
        os.path.join(_PROJ, 'potentials', 'FePt-potential.pt'),
        os.path.join(_PROJ, 'potentials', 'FePt_potential.pt'),
        os.path.join(_PROJ, 'FePt-potential.pt'),
        os.path.join(_PROJ, 'FePt_potential.pt'),
    ]
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    # any .model/.pt under potentials/ or potentials/gpu/ as last resort
    # (the GUI indexes potentials/gpu — keep the CLI search in sync)
    for sub in ('potentials', os.path.join('potentials', 'gpu')):
        pot = os.path.join(_PROJ, sub)
        if os.path.isdir(pot):
            for fn in sorted(os.listdir(pot)):
                if fn.endswith(('.model', '.pt', '.ckpt')):
                    return os.path.abspath(os.path.join(pot, fn))
    return None


# ── per-point MD ───────────────────────────────────────────────────
def pressure_bar(atoms):
    """Isotropic pressure in bar from ASE stress.

    ASE's get_stress() is tensile-positive (sigma = dE/deps / V), so the
    physical pressure is P = -trace(sigma)/3: a compressed cell has sigma < 0
    and a positive pressure. Getting this sign wrong made a stretched cell
    look compressed in every log, CSV and report row.
    """
    # include_ideal_gas=True is ESSENTIAL: ASE defaults to False, i.e. the
    # POTENTIAL part of the stress only. At 300 K the kinetic term of a
    # 108-atom cell is NkT/V = 3.5 kbar - exactly the "residual pressure"
    # that every barostat check used to report as a failure while the cell
    # was already at equilibrium.
    s = atoms.get_stress(voigt=True, include_ideal_gas=True)
    # 1 GPa = 1e4 bar (not 1e5): the old factor inflated every pressure 10x
    return -float(np.mean(s[:3])) / units.GPa * 1.0e4


# Which barostat the current run actually uses - recorded verbatim into
# the md_*.log header so every result file names its own ensemble.
_LAST_BAROSTAT = 'unset'


def _make_dynamics(atoms, T, timestep_fs, aniso=True):
    """Build NPT integrator for the installed ASE version.

    aniso=True (the DEFAULT): the cell SHAPE is free - 9 DoF MTK. The
    chosen structure (cubic/orthorhombic start) is only the starting
    position; every axis and shear relaxes as the physics demands.
    aniso=False (--iso-cell): shape fixed, isotropic MTK - explicit
    opt-out for comparisons with older runs.
    """
    global _LAST_BAROSTAT
    # Absolute-zero test points (T=0 in the form): thermostats are not
    # defined at exactly zero target temperature, so simulate at a 1 K
    # floor - the extrapolated 0 K lattice constant is unaffected.
    T_sim = float(T)
    if T_sim < 1.0:
        print('[gui] T={} K -> thermostat floor 1.0 K (0 K limit test)'.format(T))
        T_sim = 1.0
    if aniso and os.environ.get('FEPT_NPT') == 'berendsen':
        # fallback: explicit opt-out (dev/pre-eq style)
        dyn = Langevin(atoms, timestep_fs * units.fs,
                       temperature_K=T_sim, friction=0.01 / units.fs)
        baro = AnisoBerendsen(atoms, timestep_fs * units.fs,
                              pressure_au=0.0, taut_ps=2.0,
                              bulk_modulus_gpa=150.0)
        dyn.attach(baro, interval=1)
        _LAST_BAROSTAT = 'aniso-berendsen'
        print('[gui] barostat: ANISOTROPIC Berendsen (tau=2 ps, B=150 GPa) '
              '- weak coupling, NOT a correct NPT ensemble; dev/pre-eq only',
              flush=True)
        return dyn
    if aniso and MTKNPT is not None:
        # DEFAULT: real anisotropic NPT, 9 DoF (a, b, c AND shear
        # fluctuate). The starting structure defines nothing but the
        # first frame; the trajectory shape comes from the forces.
        dyn = MTKNPT(atoms, timestep_fs * units.fs,
                     temperature_K=T_sim, pressure_au=0.0,
                     tdamp=100.0 * units.fs, pdamp=1000.0 * units.fs)
        _LAST_BAROSTAT = 'mtk-9dof'
        print('[gui] barostat: MTK 9 DoF (free cell shape, tdamp=0.1 ps, '
              'pdamp=1 ps) -> the structure follows the physics', flush=True)
        return dyn
    if aniso:
        # old ASE without MTK 9 DoF: an honest isotropic NPT ensemble
        # beats a weak-coupling aniso fix - fall through with a note.
        print('[gui] this ASE has no MTK 9 DoF -> isotropic MTK NPT '
              '(cell shape fixed by the engine, not by us)', flush=True)
    if _NPT_MODE == 'nhc' and os.environ.get('FEPT_NPT') != 'berendsen':
        # Default: real NPT - all-in-one MTK thermostat+barostat. The
        # settle gate after eq absorbs the barostat ringing and the
        # pre_eq budget is sized for it (see pre_eq_budget).
        _LAST_BAROSTAT = 'mtk-isotropic'
        return IsotropicMTKNPT(
            atoms, timestep_fs * units.fs,
            temperature_K=T_sim, pressure_au=0.0,
            tdamp=100.0 * units.fs, pdamp=1000.0 * units.fs)
    if _NPT_MODE == 'nhc':
        # FEPT_NPT=berendsen opt-out (dev/pre-eq style): monotone volume
        # relaxation to 0 bar, no ringing - but NOT a correct NPT
        # ensemble; never use it for production statistics.
        _LAST_BAROSTAT = 'iso-berendsen'
        dyn = Langevin(atoms, timestep_fs * units.fs,
                       temperature_K=T_sim, friction=0.01 / units.fs)
        baro = IsoBerendsen(atoms, timestep_fs * units.fs,
                            pressure_au=0.0, taut_ps=1.5,
                            bulk_modulus_gpa=150.0, max_step=5.0e-4,
                            smooth_steps=150)
        dyn.attach(baro, interval=1)
        print('[gui] barostat: ISOTROPIC Berendsen (tau=0.5 ps, B=150 GPa) '
              '-> monotone volume relaxation to 0 bar', flush=True)
        return dyn
    # older ASE: Langevin thermostat, barostat attached separately
    dyn = Langevin(atoms, timestep_fs * units.fs,
                   temperature_K=T_sim, friction=0.01 / units.fs)
    if _NPT_MODE == 'langevin+mtk':
        barostat = MTKBarostat(atoms, temperature_K=T_sim, externalstress=0.0,
                               pressure_10to10Pa=0.0)
        dyn.attach(barostat, interval=10)
    else:
        raise RuntimeError(
            'This ASE has no barostat (need >= 3.23 for MTKBarostat, '
            'or >= 3.29 for IsotropicMTKNPT). NPT is mandatory: without '
            'it the cell is frozen and CTE = 0.')
    return dyn


def pre_eq_budget(requested, natoms):
    """Warm-up steps with a bounded steps*atoms budget.

    A barostat warm-up costs one force call per step, so 4000 steps on a
    256-atom cell is ~17 minutes per point. Keep the product roughly
    constant: 32 atoms -> 4000 steps, 256 atoms -> ~1500, floor 1200.
    Returns 0 when the caller asked for no warm-up.
    """
    req = int(requested or 0)
    if req <= 0:
        return 0
    return max(1200, min(req, 400000 // max(1, int(natoms))))


def _model_r_max(calc):
    """Neighbour cutoff of the active calculator (0.0 = unknown)."""
    cands = []
    for holder in (calc, getattr(calc, 'model', None)):
        if holder is None:
            continue
        cands.append(holder)
        cands.extend(getattr(holder, 'models', None) or [])
    for m in cands:
        v = getattr(m, 'r_max', None)
        if v:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
        fn = getattr(m, 'get_max_radius', None)
        if callable(fn):
            try:
                return float(fn())
            except Exception:            # noqa: BLE001
                pass
    return 0.0


def cell_cutoff_guard(L_min, r_max, allow_small=None):
    """Refuse to run when the box is shorter than 2*r_max.

    A cutoff larger than half the box puts every atom in touch with its
    own periodic images: the lattice constant is then biased by the CELL
    SIZE instead of by the physics (the "small cell swells" effect).
    Hard stop by default; FEPT_ALLOW_SMALL_BOX=1 downgrades it to a
    warning for demo runs.
    """
    if not r_max or L_min >= 2.0 * float(r_max):
        return
    if allow_small is None:
        allow_small = os.environ.get('FEPT_ALLOW_SMALL_BOX') == '1'
    msg = ('box {:.2f} A < 2*r_max {:.2f} A: atoms see their own periodic '
           'images, a(T) is biased by the cell size. Increase nx/ny/nz so '
           'the box exceeds {:.1f} A (grid=4 -> 15.68 A for r_max=5.0).'
           .format(L_min, 2.0 * float(r_max), 2.0 * float(r_max)))
    if allow_small:
        print('  [cell] WARNING: ' + msg + ' (FEPT_ALLOW_SMALL_BOX=1: '
              'running anyway - demo results only)', flush=True)
        return
    raise ValueError('[cell] REFUSED: ' + msg)


def nve_drift_check(atoms, calc, timestep_fs, steps=200, sample_every=10):
    """Max |E - E0| over a short NVE leg on a COPY, in eV/atom.

    Thermostat and barostat are OFF here: energy conservation tests the
    timestep and the potential, not the ensemble. Runs on a copy, so the
    production trajectory and the averages stay untouched.
    """
    if steps <= 0:
        return 0.0
    from ase.md.verlet import VelocityVerlet
    snap = atoms.copy()
    snap.calc = calc
    dyn = VelocityVerlet(snap, timestep_fs * units.fs)
    n = max(1, len(snap))
    e0 = snap.get_potential_energy() + snap.get_kinetic_energy()
    peak, done = 0.0, 0
    while done < steps:
        chunk = min(max(1, sample_every), steps - done)
        dyn.run(chunk)
        done += chunk
        e = snap.get_potential_energy() + snap.get_kinetic_energy()
        peak = max(peak, abs(e - e0))
    return peak / n


# a(T) must not move more than this when the timestep changes (dt sweep)
DT_CONVERGED_PCT = 0.1


def dt_sweep_report(rows):
    """Timestep-convergence verdict from --dt-sweep rows.

    rows: [{comp, T, dt, a_mean, a_std}, ...]. Reference = smallest dt
    (closest to the exact integrator); the verdict judges the dt nearest
    1.0 fs against it. Returns {lines, max_dev_pct, verdict} keyed by
    (comp, T); 'CONVERGED' when the nominal dt deviates <= 0.1 %.
    """
    out = {'lines': [], 'max_dev_pct': {}, 'verdict': {}}
    by_pt = {}
    for r in rows:
        by_pt.setdefault((r['comp'], r['T']), []).append(r)
    for key in sorted(by_pt):
        rs = sorted(by_pt[key], key=lambda r: r['dt'])
        ref = rs[0]
        devs = []
        for r in rs:
            dev = (100.0 * abs(r['a_mean'] - ref['a_mean']) / ref['a_mean']
                   if ref['a_mean'] else 0.0)
            devs.append((r['dt'], dev))
            out['lines'].append(
                '  x_Pt={:.2f} T={:d} dt={:g} fs: a={:.5f} A  '
                'dev={:.4f}%'.format(key[0], key[1], r['dt'],
                                     r['a_mean'], dev))
        nom = min(rs, key=lambda r: abs(r['dt'] - 1.0))
        dev_nom = dict(devs)[nom['dt']]
        out['max_dev_pct'][key] = dev_nom
        ok = dev_nom <= DT_CONVERGED_PCT
        out['verdict'][key] = 'CONVERGED' if ok else 'WARN'
        out['lines'].append(
            '  -> nominal dt={:g} fs vs dt={:g} fs: dev {:.4f}% {}'.format(
                nom['dt'], ref['dt'], dev_nom,
                'CONVERGED (<= {:.1f} %)'.format(DT_CONVERGED_PCT) if ok
                else 'WARN: timestep NOT converged (> {:.1f} %)'
                .format(DT_CONVERGED_PCT)))
    return out


def aggregate_seeds(pars):
    """Merge per-seed run_point dicts into one results row.

    a_mean = mean of the seed means, a_std = seed-to-seed spread
    (sample std), a_se = standard error, n_points summed. A single-seed
    input keeps the within-point a_std (thermo noise) untouched.
    """
    out = dict(pars[0])
    vals = [float(p['a_mean']) for p in pars
            if p.get('a_mean') is not None and p['a_mean'] == p['a_mean']]
    out['n_points'] = sum(int(p.get('n_points', 0)) for p in pars)
    out['seeds'] = len(vals)
    if len(vals) >= 2:
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)
        out['a_mean'] = mean
        out['a_std'] = var ** 0.5
        out['a_se'] = (var / len(vals)) ** 0.5
    else:
        out['a_se'] = None
    return out


def diffusion_coefficients(times_ps, positions, species):
    """Einstein relation per species: D = d(MSD)/dt / 6, in A^2/ps.

    times_ps: (S,) sample times rebased to the first production sample.
    positions: (S, N, 3) unwrapped Cartesian positions (Angstrom).
    species: length-N element labels.
    Returns {element: D}; None with fewer than 3 samples. A negative
    fitted slope (vibrational plateau inside the noise) is clamped to
    0: a diffusion coefficient cannot be negative.
    """
    t = np.asarray(times_ps, float)
    pos = np.asarray(positions, float)
    labels = list(species)
    out = {el: None for el in sorted(set(labels))}
    if t.size < 3 or pos.shape[0] < 3:
        return out
    if not np.isfinite(t).all() or float(t.max() - t.min()) <= 0.0:
        return out
    d2 = np.sum((pos - pos[0:1]) ** 2, axis=2)      # (S, N) vs t0
    for el in sorted(set(labels)):
        idx = [i for i, s in enumerate(labels) if s == el]
        if not idx:
            continue
        msd = d2[:, idx].mean(axis=1)
        slope = float(np.polyfit(t, msd, 1)[0])
        out[el] = max(0.0, slope / 6.0)
    return out


def arrhenius_fit(temps_K, D_cm2s):
    """Ea (eV) and ln D0 from ln D = ln D0 - Ea / (kB * T).

    D must be in cm^2/s. Returns (None, None) when fewer than 2 usable
    points remain (D <= 0 or non-finite entries are dropped first).
    """
    t = np.asarray(temps_K, float)
    d = np.asarray(D_cm2s, float)
    mask = np.isfinite(t) & np.isfinite(d) & (t > 0) & (d > 0)
    if int(mask.sum()) < 2:
        return None, None
    slope, intercept = np.polyfit(1.0 / t[mask], np.log(d[mask]), 1)
    return -float(slope) * units.kB, float(intercept)


# Density below this fraction of the production-start density, together
# with a collapsed q6, reads as VAPOUR: in NPT at P=0 boiling makes the
# cell expand until the vapour fills it, so the number density falls off
# a cliff (isobaric MD boiling/evaporation studies). Liquid keeps ~0.9+
# of the solid density, so 0.6 is the midpoint between the two plateaus.
# This is an INDICATOR threshold for the state column, not a coexistence
# calculation - see docs/PHYSICAL_VALIDATION.md section 7.
GAS_RHO_FRAC = 0.6


def classify_phase(prod_rows, rho_ref=None):
    """Phase verdict of a production window: solid / liquid / gas.

    `prod_rows` are the [order] rows of the production window only
    (each has 'q6' and 'rho', None when the observable failed).
    `rho_ref` is the density of the STARTING structure; without it the
    first production row serves as the reference.

    Physics:
    * q6 (Lechner-Dellago, order_params) is ~0.575 for ideal fcc and
      collapses below Q_WARN_CRYSTAL (0.35) when the bond-orientational
      order of the crystal is gone -> melted (Steinhardt et al. 1983).
    * density is the third witness: melting keeps it near the solid
      value, boiling/evaporation collapses it (cell expansion at P=0).
    * a perfect crystal SUPERHEATS above the tabulated melting point
      (nucleation barrier), so a verdict of liquid above literature T_m
      is expected physics, not an error.

    Returns dict(state, q6_med, rho_ratio) or None without usable data.
    """
    qs = [r.get('q6') for r in prod_rows if r.get('q6') is not None]
    rhos = [r.get('rho') for r in prod_rows if r.get('rho') is not None]
    if not qs or not rhos:
        return None
    q6_med = float(np.median(qs))
    rho0 = float(rho_ref) if (rho_ref and rho_ref > 0) else float(rhos[0])
    rho_med = float(np.median(rhos))
    ratio = rho_med / rho0 if rho0 > 0 else float('nan')
    if q6_med >= Q_WARN_CRYSTAL:
        state = 'solid'
    elif ratio == ratio and ratio >= GAS_RHO_FRAC:
        state = 'liquid'
    else:
        state = 'gas'
    return {'state': state, 'q6_med': q6_med, 'rho_ratio': ratio}


def render_snapshot(atoms, path, yaw=0.7, pitch=-0.4, dpi=150,
                   T=None, comp=None):
    """One PNG per temperature: cell frame + shaded atoms in the
    same isometric view as the GUI 3D card (orthorhombic boxes
    keep their real proportions - no cube illusion)."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import Circle

    cell = np.asarray(atoms.cell, dtype=float)
    frac = np.asarray(atoms.get_positions(), dtype=float) @ \
        np.linalg.inv(cell)
    frac -= np.floor(frac)                      # PBC wrap like 3D view
    pos = frac @ cell
    syw, cyw, sp, cp = np.sin(yaw), np.cos(yaw), np.sin(pitch), \
        np.cos(pitch)

    def project(p):
        x = p[0] * cyw + p[2] * syw
        z = -p[0] * syw + p[2] * cyw
        y = p[1] * cp - z * sp
        z = p[1] * sp + z * cp
        return x, y, z

    lengths = atoms.cell.lengths()
    diag = float(math.hypot(*lengths))   # math.hypot takes N args
    w_in, h_in = 6.4, 4.2
    scale = (min(w_in, h_in) * 0.60 / diag)     # inches per angstrom
    cx, cy = w_in / 2.0, h_in / 2.0

    fig = Figure(figsize=(w_in, h_in), dpi=dpi, facecolor='#070c17')
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    ax.set_facecolor('#070c17')
    ax.set_xlim(0, w_in)
    ax.set_ylim(0, h_in)
    ax.set_aspect('equal')
    ax.axis('off')

    # cell frame: 8 corners, 12 edges (behind the atoms)
    corners = []
    for i in range(8):
        f = np.array([0.5 if not (i & 1) else -0.5,
                      0.5 if not (i & 2) else -0.5,
                      0.5 if not (i & 4) else -0.5])
        x, y, z = project(f @ cell)
        corners.append((cx + x * scale, cy - y * scale, z))
    edges = [(0, 1), (0, 2), (0, 4), (1, 3), (1, 5), (2, 3),
             (2, 6), (3, 7), (4, 5), (4, 6), (5, 7), (6, 7)]
    for a, b in edges:
        ax.plot([corners[a][0], corners[b][0]],
                [corners[a][1], corners[b][1]],
                color='#7a96c4', lw=0.9, alpha=0.55, zorder=1)

    # atoms: painter's algorithm, radial shading via layered circles
    palette = ['#d8564f', '#ded6bc', '#5aa9e6', '#7bd389',
               '#f2c14e', '#c77dff', '#ff8fab', '#60d394']
    known = {'Fe': '#d8564f', 'Pt': '#ded6bc'}
    seen, items = [], []
    for i, (sym, p) in enumerate(zip(atoms.get_chemical_symbols(),
                                      pos)):
        if sym not in seen:
            seen.append(sym)
        col = known.get(sym) or palette[seen.index(sym) % len(palette)]
        x, y, z = project(p - cell.sum(axis=0) / 2.0)
        items.append((z, cx + x * scale, cy - y * scale, col))
    items.sort(key=lambda t: t[0])
    half = diag / 2.0
    for z, sx, sy, col in items:
        d = max(-1.0, min(1.0, z / half))
        r = max(0.012, scale * 0.92 * (1.0 + 0.16 * d))
        ax.add_patch(plt_circle(sx, sy, r, col, 0.55 + 0.45 * (d + 1) / 2))

    # report labels: temperature, composition, cell size, legend
    if T is not None:
        _head = 'T = {:d} K'.format(int(T))
        if comp is not None:
            _head += '   x_Pt = {:.2f}'.format(float(comp))
        fig.text(0.020, 0.965, _head, color='#e6edf3', fontsize=11,
                 family='monospace', va='top')
    fig.text(0.020, 0.030,
             '{} at   a x b x c = {:.3f} x {:.3f} x {:.3f} A'.format(
                 len(atoms), lengths[0], lengths[1], lengths[2]),
             color='#8b949e', fontsize=9, family='monospace',
             va='bottom')
    _sx = 0.980
    for _sym in reversed(seen):                 # legend, right-bottom
        _col = known.get(_sym) or palette[seen.index(_sym) %
                                              len(palette)]
        fig.text(_sx, 0.030, _sym, color='#c9d1d9', fontsize=9,
                 family='monospace', va='bottom', ha='right')
        _w = 0.016 + 0.011 * len(_sym)
        fig.add_artist(Circle((_sx - _w, 0.047), 0.008,
                              facecolor=_col, edgecolor='black',
                              lw=0.4, alpha=0.95,
                              transform=fig.transFigure))
        _sx -= _w + 0.030
    fig.savefig(path, dpi=dpi, facecolor=fig.get_facecolor())


def plt_circle(x, y, r, color, alpha):
    """Circle patch without importing pyplot (Agg-only, safe in
    any embedding state)."""
    from matplotlib.patches import Circle
    return Circle((x, y), r, facecolor=color, edgecolor='black',
                  lw=0.4, alpha=max(0.15, min(1.0, alpha)), zorder=3)


def run_point(calc, comp, T, eq_steps, prod_steps, thermo_interval,
              timestep_fs=1.0, seed=42, grid=4, prepare=True,
              md_log=None, nx=None, ny=None, nz=None, kind='a1',
    chamfer=None,
    cubocta=None,
              pre_eq_steps=4000, a_ang=None, b_ang=None, c_ang=None,
                  aniso=True, system='fept', resume=None, ckpt_dir=None,
                  mc_interval=0, mc_attempts=0,
              ckpt_every=200, ckpt_keep=5, model_path=None):
    """NPT run for one (composition, T) point.

    Client's version ran pure Langevin (NVT): cell frozen, CTE = 0.
    Here: NPT integrator at 0 bar -> volume expands with T.
    `grid`: legacy isotropic replication (used when nx/ny/nz are None).
    `nx`, `ny`, `nz`: per-axis replication -> orthorhombic cell when the
    three differ (box = nx*a x ny*a x nz*c).
    `kind`: 'a1' random fcc solution | 'l10' ordered CuAu-I (x_Pt = 0.5)
    | 'l12' ordered Cu3Au (x_Pt = 0.25 / 0.75).
    `pre_eq_steps`: barostat-only warm-up that relaxes the volume BEFORE the
    statistics window (0 = off). The MTK barostat moves the cell on the
    ~1 ps pdamp scale, so with eq=500 steps the production window samples a
    still-drifting volume and the result depends on the run length.
    `prepare=False`: structure must already exist (parallel workers must
    not regenerate the same file concurrently - torn reads).
    Returns dict in lmp_helper.parse_production() format.
    """
    t0 = time.time()
    nx = int(nx or grid)
    ny = int(ny or grid)
    nz = int(nz or grid)
    datafile = lmp.gen_structure(comp, nx=nx, ny=ny, nz=nz,
                                 a_ang=a_ang, b_ang=b_ang, c_ang=c_ang,
                                 force=prepare, kind=kind, system=system,
                                 chamfer=chamfer,
                                 cubocta=cubocta)
    atoms = read_lammps_data(datafile)
    atoms.calc = calc
    # Lattice sublattices must be identified on the structure AS WRITTEN:
    # the 0 K relaxation below moves atoms off the ideal sites, and the
    # corner/layer test (1e-4 tolerance) would then find nothing (S=None).
    _init_scaled = atoms.get_scaled_positions(wrap=True)
    os.environ['FEPT_SYSTEM'] = str(system or 'fept').lower()

    # Finite-size guard: the potential sees periodic images that fall inside
    # its neighbour cutoff. A box shorter than 2*r_max puts an atom in touch
    # with its own copies, and then a(T) is biased by the CELL SIZE through
    # the cutoff rather than by the physics - the "small cell swells, large
    # cell shrinks" effect. Say it out loud instead of hiding it.
    r_max = _model_r_max(calc)
    L_min = float(min(atoms.cell.lengths()))
    cell_cutoff_guard(L_min, r_max)   # hard stop (see cell_cutoff_guard)
    if r_max:
        print('  [cell] box {:.2f} A > 2*r_max {:.2f} A (no image bias)'
              .format(L_min, 2.0 * r_max), flush=True)

    # 1. relax internal coordinates (client had this, but cell was frozen).
    #    MACE force call on CPU is ~4s for 256 atoms -> hard cap the steps.
    dyn_opt = BFGS(atoms, logfile=None)
    dyn_opt.run(fmax=0.1, steps=100)

    # 2b. STATIC 0 K CELL RELAXATION. The tabulated seed lattice is not the
    #     minimum of the potential (Pt: 3.9242 table vs ~4.008 MACE-PBE), so
    #     starting MD from the seed injects a 60-80 kbar shock that the
    #     barostat then has to absorb for thousands of steps - and often
    #     fails to. Relax the CELL here instead: an isotropic volume solve
    #     on the pressure itself (the barostat only cares about P, and BFGS
    #     on a cell filter stops on forces with tens of kbar still standing),
    #     stop as soon as |P| < 0.3 kbar.
    a_seed = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
    cell_seed = atoms.get_cell().copy()
    if os.environ.get('FEPT_STATIC_RELAX', '1') != '0':
        try:
            # Isotropic volume solve instead of a cell filter. BFGS on
            # FrechetCellFilter stops when the FORCES are small, and on a
            # stiff metal that happens while the stress is still tens of
            # kbar (r2SCAN Cu: forces converged at P = -43 kbar). The
            # barostat only cares about pressure, so solve P(a) = 0
            # directly: da/a = +P/(3B), damped, at most 16 iterations.
            # Relax the ATOMIC positions first: on an alloy the seed
            # configuration is not at a force minimum, and scaling the cell
            # around strained positions biases a(0 K) upwards (MP-0 Pt-Fe:
            # 3.8431 A unrelaxed vs 3.8364 A at 300 K - a negative
            # expansion, which is impossible).
            try:
                from ase.optimize import BFGS as _BFGS
                _bf = _BFGS(atoms, logfile=None)
                _bf.run(fmax=0.02, steps=150)
            except Exception as _e:                 # noqa: BLE001
                print('  [0k] position relax skipped: {}'.format(_e),
                      flush=True)
            # Secant search on P(a): the cell is isotropic, pressure is
            # monotonic in a, so two probe points + secant steps find the
            # root in 4-6 force/stress evaluations. A damped Newton step
            # needs a bulk modulus and crawls: 40 iterations once stopped
            # at P = +2000 bar.
            def _press():
                return pressure_bar(atoms)

            def _set_a(a_target):
                a_now = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
                s = a_target / a_now
                s = max(0.90, min(1.10, s))
                atoms.set_cell(atoms.get_cell() * s, scale_atoms=True)

            def _a_now():
                return (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)

            def _move(a_target):
                s = max(0.90, min(1.10, a_target / _a_now()))
                atoms.set_cell(atoms.get_cell() * s, scale_atoms=True)

            # 1) bracket the root: walk in the direction that lowers P
            a_lo = _a_now()
            p_lo = _press()
            n_it = 0
            step = 1.01 if p_lo > 0 else 0.99
            a_hi, p_hi = a_lo, p_lo
            for _ in range(12):
                if abs(p_lo) < 100.0:
                    break
                a_hi = a_lo * step
                _move(a_hi)
                p_hi = _press()
                n_it += 1
                if p_hi * p_lo <= 0:
                    break
                a_lo, p_lo = a_hi, p_hi
            # 2) bisect inside the bracket
            if p_hi * p_lo < 0:
                for _ in range(14):
                    a_mid = 0.5 * (a_lo + a_hi)
                    _move(a_mid)
                    p_mid = _press()
                    n_it += 1
                    if abs(p_mid) < 100.0:
                        break
                    if p_mid * p_lo <= 0:
                        a_hi, p_hi = a_mid, p_mid
                    else:
                        a_lo, p_lo = a_mid, p_mid
            # 3) final touch-up: the acceptance wants |P| < 500 bar
            #    before MD starts. When the bracket walk never changed
            #    sign the bisection above never ran and the cell stays
            #    strained (Fe3Pt once stopped at +2141 bar): extend the
            #    bracket for at most 8 steps, then bisect 8 times.
            p_now = _press()
            n_touch = 0
            if abs(p_now) > 500.0:
                a_lo, p_lo = _a_now(), p_now
                step_t = 1.01 if p_lo > 0 else 0.99
                a_hi, p_hi = a_lo, p_lo
                for _ in range(8):
                    n_touch += 1
                    a_hi = a_lo * step_t
                    _move(a_hi)
                    p_hi = _press()
                    if p_hi * p_lo <= 0:
                        break
                    a_lo, p_lo = a_hi, p_hi
                if p_hi * p_lo < 0:
                    for _ in range(8):
                        n_touch += 1
                        a_mid = 0.5 * (a_lo + a_hi)
                        _move(a_mid)
                        p_mid = _press()
                        if abs(p_mid) < 100.0:
                            break
                        if p_mid * p_lo <= 0:
                            a_hi, p_hi = a_mid, p_mid
                        else:
                            a_lo, p_lo = a_mid, p_mid
                n_it += n_touch
                print('  [0k] touch-up: P {:+.0f} -> {:+.0f} bar '
                      '({} steps)'.format(p_now, _press(), n_touch),
                      flush=True)
            a0 = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
            p_static = pressure_bar(atoms)
            if abs(p_static) > 10000.0:
                # a half-converged solve must not decide where the MD starts
                atoms.set_cell(cell_seed, scale_atoms=True)
                print('  [0k] WARNING: static relaxation did not converge '
                      '(P {:+.0f} bar, {} iterations) - the seed cell is kept'
                      .format(p_static, n_it), flush=True)
            print('  [0k] static cell relaxation: a {:.4f} -> {:.4f} A, '
                  'P {:+0.0f} bar ({} iterations)'.format(
                      a_seed, a0, pressure_bar(atoms), n_it),
                  flush=True)
        except Exception as _e:                     # noqa: BLE001
            print('  [0k] static cell relaxation skipped: {}'.format(_e),
                  flush=True)

    # 2. thermal velocities (new ASE name; same rng stream -> identical MD)
    _mb_init(atoms, temperature_K=T, rng=np.random.default_rng(seed))

    # 3. NPT — THE fix: cell is free to expand
    dyn_md = _make_dynamics(atoms, T, timestep_fs, aniso=aniso)

    # 3b. per-step trajectory for OVITO: EVERY MD step (pre-eq + eq +
    # production), all atoms, extended XYZ. One file per point next to
    # the thermo log: <md_log base>_traj.xyz. A fresh run truncates it,
    # --resume appends to the frames already written. interval=1 is the
    # point of the feature — visualization for run verification.
    traj_fh = None
    if md_log:
        try:
            _tdir = os.path.dirname(md_log)
            if _tdir:
                os.makedirs(_tdir, exist_ok=True)
            traj_path = os.path.splitext(md_log)[0] + '_traj.xyz'
            traj_fh = open(traj_path, 'a' if resume else 'w',
                           newline='\n')
            dyn_md.attach(TrajWriter(atoms, traj_fh), interval=1)
            print('  [traj] per-step trajectory -> {}'.format(traj_path),
                  flush=True)
        except OSError as _e:
            traj_fh = None
            print('  [traj] open failed (run continues): {}'.format(_e),
                  flush=True)

    # Volume pre-equilibration: run the barostat before the statistics
    # window. The cell relaxes on the pdamp scale (~1 ps); the default
    # eq=500 steps is only 0.5 ps, so without this the production window
    # measures a drift and the answer depends on eq/prod instead of
    # converging. These steps never enter the averages.
    pre_eq = int(pre_eq_steps or 0)
    # one denominator for the [PROG] markers: the whole point in MD
    # steps, so the GUI bar can show life during pre-eq/eq/prod
    _plan_total = max(1, int(pre_eq) + int(eq_steps) + int(prod_steps))
    a_start = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
    # ---- resume from a checkpoint -------------------------------------
    if resume:
        try:
            from ase.io import read as _ase_read
            _ck = _ase_read(resume)
            atoms.set_cell(_ck.get_cell(), scale_atoms=False)
            atoms.set_scaled_positions(_ck.get_scaled_positions())
            if _ck.get_velocities() is not None:
                atoms.set_velocities(_ck.get_velocities())
            a_start = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
            print('  [ckpt] продолжили с ' + str(resume), flush=True)
        except Exception as _e:                     # noqa: BLE001
            print('  [ckpt] не удалось продолжить: {}'.format(_e),
                  flush=True)
    # ---- asynchronous autosave ---------------------------------------
    # Reference density: the STARTING structure the user chose. The phase
    # verdict measures how far the physics carried the system from it -
    # melting keeps ~0.9 of it, boiling/evaporation collapses the cell.
    _rho_init = number_density(atoms)
    _ckdir = (ckpt_dir or os.environ.get('FEPT_CKPT_DIR')
              or os.path.join(os.getcwd(), 'checkpoints'))
    _ck = {'dir': _ckdir, 'every': int(ckpt_every or 0),
           'keep': int(ckpt_keep or 5), 'busy': False, 'n': 0}
    _ck_meta = {'comp': comp, 'T': T, 'nx': nx, 'ny': ny, 'nz': nz,
                'kind': kind, 'system': system, 'model': model_path,
                'eq_steps': eq_steps, 'prod_steps': prod_steps,
                'pre_eq_steps': pre_eq, 'seed': seed,
                'thermo_interval': thermo_interval}

    def _save_ckpt_now(step_now, phase_now):
        if _ck['busy'] or not _ck['every']:
            return
        _ck['busy'] = True
        snap = atoms.copy()
        meta = dict(_ck_meta, step=int(step_now), phase=str(phase_now),
                    saved=time.strftime('%Y-%m-%d %H:%M:%S'))

        def _writer():
            try:
                os.makedirs(_ck['dir'], exist_ok=True)
                nm = 'автосейв_' + time.strftime('%Y%m%d_%H%M%S')
                p = os.path.join(_ck['dir'], nm)
                snap.write(p + '.traj')
                with open(p + '.json', 'w', encoding='utf-8') as fh:
                    json.dump(meta, fh, ensure_ascii=False, indent=1)
                trajs = sorted(glob.glob(os.path.join(
                    _ck['dir'], 'автосейв_*.traj')))
                for old in trajs[:max(0, len(trajs) - _ck['keep'])]:
                    for ext in ('.traj', '.json'):
                        try:
                            os.remove(old[:-5] + ext)
                        except OSError:
                            pass
                _ck['n'] += 1
            except Exception as _e:                 # noqa: BLE001
                print('  [ckpt] save failed: {}'.format(_e), flush=True)
            finally:
                _ck['busy'] = False

        threading.Thread(target=_writer, daemon=True).start()

    if pre_eq > 0:
        # Adaptive: the barostat overshoots, so run in 500-step chunks and
        # stop as soon as a stops moving. The cap is pre_eq_steps.
        a_prev, done, settled = None, 0, False
        while done < pre_eq:
            chunk = min(500, pre_eq - done)
            dyn_md.run(chunk)
            done += chunk
            print('  [PROG] pre-eq {}/{}'.format(
                done, _plan_total), flush=True)
            a_now = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
            p_now = pressure_bar(atoms)
            # settled: da below the barostat noise floor for this cell
            # size and P within warm-up tolerance. 1500 A-step floor +
            # 0.015 A delta keeps 32-atom cells from always hitting the
            # 4000 cap; [eq] extension still guards the production gate.
            if (a_prev is not None and done >= 1500
                    and abs(a_now - a_prev) < 1.5e-2
                    and abs(p_now) < 3000.0):
                settled = True
                break
            a_prev = a_now
        a_now = (4.0 * atoms.get_volume() / len(atoms)) ** (1.0 / 3.0)
        p_now = pressure_bar(atoms)
        print('  [pre-eq] a {:.4f} -> {:.4f} A in {} steps ({}), '
              'P {:+.0f} bar'
              .format(a_start, a_now, done,
                      'settled' if settled else 'cap reached', p_now),
              flush=True)

    records = []
    # unwrapped production positions for the Einstein MSD (Phase 3):
    # stride caps memory at ~1000 samples even with thermo_interval=1
    msd_samples = []
    _msd_stride = max(1, int(prod_steps) // 1000)
    _K_B = 8.617333262145e-5  # eV/K
    phase = {'name': 'eq'}
    emit = {'on': False}  # frames flow only after the collector attaches
    log_fh = None
    if md_log:
        try:
            d = os.path.dirname(md_log)
            if d:
                os.makedirs(d, exist_ok=True)
            log_fh = open(md_log, 'w', newline='')
            meta = {'x_Pt': '{:.2f}'.format(comp), 'T_K': T,
                    'atoms': len(atoms), 'grid': grid,
                    'nx': nx, 'ny': ny, 'nz': nz, 'cell_kind': kind,
                    'eq_steps': eq_steps, 'prod_steps': prod_steps,
                    'pre_eq_steps': pre_eq, 'r_max': r_max,
                    'dt_fs': timestep_fs, 'thermo_interval':
                    thermo_interval, 'seed': seed,
                    'barostat': _LAST_BAROSTAT}
            for h in lmp.md_log_header(meta):
                log_fh.write(h + '\n')
            log_fh.flush()
        except OSError:
            log_fh = None
    # standard extended-XYZ trajectory, one file per temperature
    xyz_fh = None
    if md_log:
        try:
            xyz_fh = open(os.path.splitext(md_log)[0] + '.xyz', 'a',
                          newline='\n')
        except OSError:
            xyz_fh = None

    # ---- phase-transition observables (v2.4.0) ----------------------
    # S(t)  : chemical sublattice order (Fe<->Pt). MC swaps are REQUIRED
    #         for it to move: plain heating cannot disorder an ordered
    #         crystal below melting, there are no vacancies in the cell.
    # q4/q6 : bond-orientational order. They stay high while the crystal
    #         is crystalline, so a falling S with q6 > 0.35 is real
    #         chemical disordering, not melting.
    # S comes from long_range_order(): the maximum over all
    # crystallographically equivalent sublattices (see order_params).
    # A pinned sublattice reported S = -1/3 for a perfectly ordered
    # L1_2 cell whose order simply lives on another sublattice.
    _ph = {'on': bool(mc_interval), 'mc_every': int(mc_interval or 0),
           'acc': float('nan'), 'rows': [],
           # v2.5.5 anti-freeze telemetry: sweep timing + window watchdog
           'sweep_logged': False, 'w_t': None, 'w_s': None}
    _rng = np.random.default_rng(seed)

    def _mc_sweep():
        sym = atoms.get_chemical_symbols()
        idx_fe = [i for i, s in enumerate(sym) if s == 'Fe']
        idx_pt = [i for i, s in enumerate(sym) if s == 'Pt']
        _n_att = mc_attempts_eff(mc_attempts, len(atoms))
        _t0 = time.time()
        _ph['acc'] = mc_swap_sweep(
            atoms, atoms.calc, max(1.0, float(T)),
            _n_att, idx_fe, idx_pt, _rng)
        # v2.5.5: one sweep = one energy eval per atom, so mc_every=1
        # costs 256 evals/step. Silence here made that look like a DEAD
        # process (the 4 h 'hang' of 28 Dec). Print the first sweep
        # always (cost projection), then every slow or 100th step.
        _dt = time.time() - _t0
        _ph['sweep_s'] = _dt
        _st = int(getattr(dyn_md, 'nsteps', 0))
        if (not _ph['sweep_logged']) or _dt >= 1.0 or _st % 100 == 0:
            _ph['sweep_logged'] = True
            print('[mc] step={} sweep {} attempts in {:.1f}s '
                  '({:.0f} ms/att) acc={:.1%} -> ~{:.2f} s/step at '
                  'mc_every={}'.format(
                      _st, _n_att, _dt, 1000.0 * _dt / max(1, _n_att),
                      float(_ph['acc']) if _ph['acc'] == _ph['acc'] else 0.0,
                      _dt / max(1, int(_ph['mc_every'])),
                      int(_ph['mc_every'])), flush=True)

    def collect():
        # xyz_fh is assigned below on write errors -> must be nonlocal,
        # otherwise Python treats it as collect()'s own local and the
        # first thermo sample dies with UnboundLocalError
        nonlocal xyz_fh
        # get_stress(voigt=True) already returns the 6-component voigt vector
        _st_now = int(getattr(dyn_md, 'nsteps', 0))
        if _ck['every'] and _st_now and _st_now % _ck['every'] == 0:
            _save_ckpt_now(_st_now, phase.get('name'))
        stress = atoms.get_stress(voigt=True)
        p_bar = pressure_bar(atoms)
        vol = atoms.get_volume()
        a_lat = (4.0 * vol / len(atoms)) ** (1.0 / 3.0)
        _L = atoms.cell.lengths()
        records.append((a_lat, p_bar, vol,
                        float(_L[0]) / nx, float(_L[1]) / ny,
                        float(_L[2]) / nz))
        # production-only MSD samples (swap-MC excluded: swaps carry the
        # chemical diffusion themselves and would poison positional MSD)
        if (phase['name'] == 'prod' and not _ph['mc_every']
                and _st_now % _msd_stride == 0):
            msd_samples.append((_st_now, atoms.get_positions().copy()))
        # one LAMMPS-style frame: console (live GUI stream) + md_*.log
        step = int(getattr(dyn_md, 'nsteps', 0))
        print('  [PROG] {} {}/{}'.format(
            phase['name'], step, _plan_total), flush=True)
        pe = float(atoms.get_potential_energy())
        ke = float(atoms.get_kinetic_energy())
        temp = 2.0 * ke / (3.0 * len(atoms) * _K_B)
        if xyz_fh:
            try:
                _fr = np.asarray(atoms.get_positions(), dtype=float) @ \
                    np.linalg.inv(np.asarray(atoms.cell, dtype=float))
                _fr -= np.floor(_fr)
                xyz_fh.write(xyz_frame(atoms.get_chemical_symbols(),
                                        _fr @ np.asarray(atoms.cell),
                                        atoms.cell, energy=pe))
                xyz_fh.flush()
            except Exception as _e:              # noqa: BLE001
                xyz_fh = None
                print('  [xyz] write failed: {}'.format(_e),
                      flush=True)
        if emit['on']:
            frame = lmp.md_log_line(step, step * timestep_fs / 1000.0,
                                    phase['name'], pe, ke, temp, p_bar,
                                    vol, a_lat)
            print(frame, flush=True)
            if log_fh:
                log_fh.write(frame + '\n')
                log_fh.flush()
        # --- observables: only on thermo samples, never per MD step ----
        _step = int(getattr(dyn_md, 'nsteps', 0))
        # (swap-MC sweeps live in their own dyn_md.attach, see below:
        #  they must fire every mc_every MD steps regardless of the
        #  thermo interval, otherwise mc_every < interval collapsed
        #  several buckets into one sweep and ordering crawled)
        # Chemical-order sublattice follows the COMPOSITION, not the
        # starting cell: at x_Pt=0.5 the L1_0 layers must be checked
        # even when the run STARTED from a random A1 cell - kind='a1'
        # has a single sublattice, so S there would sit at 0 forever
        # and an A1 -> L1_0 rearrangement could never be seen.
        if abs(float(comp) - 0.5) < 1e-6:
            _lro_kind = 'l10'
        elif min(abs(float(comp) - 0.25),
                 abs(float(comp) - 0.75)) < 1e-6:
            _lro_kind = 'l12'
        else:
            _lro_kind = kind
        _s_val = long_range_order(atoms, _lro_kind, float(comp),
                                  _init_scaled, int(nx or 1),
                                  int(ny or 1), int(nz or 1))
        _q4, _q6 = steinhardt_qs(atoms, (4, 6))   # один поиск соседей
        _rho = number_density(atoms)
        _row = {'step': _step, 'S': None if _s_val != _s_val else round(float(_s_val), 4),
                'q4': None if _q4 != _q4 else round(float(_q4), 4),
                'q6': None if _q6 != _q6 else round(float(_q6), 4),
                'rho': None if _rho != _rho else round(float(_rho), 5),
                'mc_acc': (None if _ph['acc'] != _ph['acc']
                           else round(float(_ph['acc']), 3))}
        _ph['rows'].append(_row)
        if _ph['on'] and _step % max(200, _ph['mc_every'] * 5) == 0:
            # v2.5.5 watchdog: window s/step + GPU memory keep a slow
            # point visibly alive and expose eval-time degradation.
            _now = time.time()
            _win = (float('nan') if _ph['w_t'] is None else
                    (_now - _ph['w_t']) / max(1, _step - int(_ph['w_s'])))
            _ph['w_t'], _ph['w_s'] = _now, _step
            _gpu = ''
            try:
                import torch
                if torch.cuda.is_available():
                    _gpu = ' gpu_mem={:.1f}GB'.format(
                        torch.cuda.max_memory_allocated() / 1e9)
            except Exception: # noqa: BLE001
                pass
            print('[order] step={} S={} q6={} rho={} mc_acc={} '
                  'win={:.2f} s/step mc_sweep={:.1f}s{}'.format(
                      _row['step'], _row['S'], _row['q6'], _row['rho'],
                      _row['mc_acc'], _win,
                      float(_ph.get('sweep_s') or 0.0), _gpu), flush=True)

    collect()  # t=0 point into records only (no frame yet: the attached
    # collector fires once more at nsteps==0 right when run() starts)
    emit['on'] = True
    dyn_md.attach(collect, interval=thermo_interval)
    if _ph['on'] and _ph['mc_every'] > 0:
        # own cadence: one Metropolis sweep every mc_every MD steps,
        # independent of the thermo sample interval
        dyn_md.attach(_mc_sweep, interval=_ph['mc_every'])
    try:
        dyn_md.run(eq_steps)
        # Barostat settle gate: production must not start while the cell is
        # still relaxing, otherwise the mean a(T) carries a pressure bias.
        # One instantaneous sample is meaningless: pressure in a 100-atom
        # cell fluctuates by tens of kbar. Average 200 steps (10 samples)
        # before deciding whether the barostat has settled.
        extra, p_eq = 0, None
        while extra < 4 * eq_steps:
            vals, temps = [], []
            for _ in range(10):
                dyn_md.run(20)
                vals.append(pressure_bar(atoms))
                temps.append(atoms.get_temperature())
                # v2.5.5: this gate can run up to 2000 extra steps;
                # without a line every 20 steps the point looks frozen.
                print('[eq] settle +{} steps: P_last={:+.0f} bar, '
                      'T_last={:.0f} K (gate |P|<=1500 bar, '
                      '|T-T0|<=20 K)'.format(
                          extra + 20 * (_ + 1), vals[-1], temps[-1]),
                      flush=True)
            extra += 200
            p_eq = float(np.mean(vals))
            t_eq = float(np.mean(temps))
            # Both gates: the cell must be at the target T as well, otherwise
            # the run leaves eq still heating and the volume drifts in prod.
            if abs(p_eq) <= 1500.0 and abs(t_eq - max(1.0, float(T))) <= 20.0:
                break
        if extra:
            print('  [eq] extended by {} steps to settle the barostat '
                  '(P {:+.0f} bar)'.format(extra, p_eq or 0.0), flush=True)
        n_eq = len(records)
        phase['name'] = 'prod'
        t_prod0 = time.time()
        dyn_md.run(prod_steps)
    except BaseException:
        if log_fh:
            log_fh.close()
        raise
    prod_wall = time.time() - t_prod0
    ms_step = 1000.0 * prod_wall / max(1, prod_steps)

    # parse production window
    a_vals = [r[0] for r in records[n_eq:]]
    p_vals = [r[1] for r in records[n_eq:]]
    ax_vals = [r[3] for r in records[n_eq:]]
    ay_vals = [r[4] for r in records[n_eq:]]
    az_vals = [r[5] for r in records[n_eq:]]
    ax_arr = np.array(ax_vals) if ax_vals else np.array([])
    ay_arr = np.array(ay_vals) if ay_vals else np.array([])
    az_arr = np.array(az_vals) if az_vals else np.array([])
    a_arr = np.array(a_vals)
    drift = float(a_arr[-1] - a_arr[0]) if len(a_arr) > 1 else 0.0
    if len(a_arr) > 3:
        _std = float(a_arr.std())
        _se = _std / float(np.sqrt(len(a_arr)))
        if abs(drift) > max(0.01, 3.0 * _se):
            print('  [conv] WARNING: a drifted {:+.4f} A across production '
                  '(std {:.4f}, se {:.4f}) -> the volume is still moving and '
                  'the mean is biased; raise eq/prod'
                  .format(drift, _std, _se), flush=True)
    wall = time.time() - t0

    _ca = ''
    if aniso and records and len(records[-1]) >= 6:
        _w = records[-max(1, len(a_arr)):]
        _ax = float(np.mean([r[3] for r in _w]))
        _ay = float(np.mean([r[4] for r in _w]))
        _az = float(np.mean([r[5] for r in _w]))
        if _ax > 0:
            _ca = '  c/a={:.4f} (a={:.4f} b={:.4f} c={:.4f} A)'.format(
                _az / _ax, _ax, _ay, _az)
    print('  comp={:.2f} T={:4d}K  a={:.5f} A  n={:d}  wall={:.0f}s  '
          'ms/step={:.1f}{}'
          .format(comp, T, float(a_arr.mean()), len(a_arr), wall, ms_step, _ca))
    mem_report('T{}'.format(T))

    # NVE sanity (no thermostat, no barostat): energy must be conserved
    # on the final configuration. A large drift means the timestep is too
    # big or the forces are noisy -> a(T) would be biased.
    nve_drift = float('nan')
    try:
        _nve_steps = int(os.environ.get('FEPT_NVE_STEPS', '200'))
    except ValueError:
        _nve_steps = 200
    if _nve_steps > 0:
        try:
            nve_drift = nve_drift_check(atoms, calc, timestep_fs,
                                        steps=_nve_steps)
            _mv = 1000.0 * nve_drift
            print('  [nve] {} steps: max|dE| = {:.3f} meV/atom{}'.format(
                _nve_steps, _mv,
                '  WARN > 10: dt too big or forces noisy'
                if _mv > 10.0 else ' (ok)'), flush=True)
        except Exception as _e:              # noqa: BLE001
            print('  [nve] check failed (run continues): {}'.format(_e),
                  flush=True)
            nve_drift = float('nan')

    # diffusion (Einstein MSD) from unwrapped production positions
    _D = {}
    try:
        if _ph['mc_every']:
            print('  [msd] skipped: swap-MC is on (chemical diffusion '
                  'is carried by the swaps, not by positions)',
                  flush=True)
        elif len(msd_samples) >= 3:
            _st = np.array([s for s, _ in msd_samples], float)
            _ps = np.stack([p for _, p in msd_samples])
            _tt = (_st - _st[0]) * timestep_fs / 1000.0   # fs -> ps
            _D = diffusion_coefficients(_tt, _ps,
                                        atoms.get_chemical_symbols())
    except Exception as _e:                  # noqa: BLE001
        print('  [msd] failed: {}'.format(_e), flush=True)
        _D = {}
    _d_fe, _d_pt = _D.get('Fe'), _D.get('Pt')
    if _d_fe is not None or _d_pt is not None:
        print('  [msd] D(Fe)={} D(Pt)={} cm^2/s ({} samples)'.format(
            '{:.3e}'.format(_d_fe * 1e-4) if _d_fe is not None else 'n/a',
            '{:.3e}'.format(_d_pt * 1e-4) if _d_pt is not None else 'n/a',
            len(msd_samples)), flush=True)

    # ---- phase verdict: did the starting structure survive? ----------
    # Melting and boiling are PHYSICS, not failures: above T_m the
    # thermal motion beats the cohesive binding and the atoms run apart.
    # The verdict makes it visible (and keeps the fake CTE out of the
    # fit); see classify_phase and docs/PHYSICAL_VALIDATION.md sec. 7.
    _prod_rows = (_ph['rows'][n_eq:]
                  if len(_ph['rows']) > n_eq else _ph['rows'])
    verdict = classify_phase(_prod_rows, rho_ref=_rho_init)
    if verdict:
        _q6m, _rr = verdict['q6_med'], verdict['rho_ratio']
        if verdict['state'] == 'solid':
            print('  [phase] solid: median q6={:.3f} (>= {:.2f}), '
                  'rho={:.2f}x start'.format(_q6m, Q_WARN_CRYSTAL, _rr),
                  flush=True)
        elif verdict['state'] == 'liquid':
            print('  [phase] WARNING: LIQUID - median q6={:.3f} < {:.2f}, '
                  'the crystal MELTED. a(T) here is a density measure, not '
                  'a lattice parameter; this point is excluded from the '
                  'CTE fit.'.format(_q6m, Q_WARN_CRYSTAL), flush=True)
        else:
            print('  [phase] WARNING: VAPOUR - q6={:.3f}, rho={:.2f}x '
                  'start: the cell expanded, atoms outran their mutual '
                  'attraction (boiling/evaporation). Excluded from the '
                  'CTE fit.'.format(_q6m, _rr), flush=True)

    # ---- chemical order verdict (A1 <-> L1_0/L1_2) ------------------
    # S is the Bragg-Williams long-range order of the production
    # window; the label makes the rearrangement visible in the log
    # and in all_results.csv. Swap-MC (mc_every) is what actually
    # MOVES S on a ps timescale: plain MD has no vacancies, so
    # A1 -> L1_0 needs swap attempts (see docs/PHYSICAL_VALIDATION.md
    # sec. 8 for the physics and the literature).
    _ord_name = ('L10' if abs(float(comp) - 0.5) < 1e-6
                 else ('L12' if min(abs(float(comp) - 0.25),
                                    abs(float(comp) - 0.75)) < 1e-6
                       else 'ordered'))
    _ords = order_summary(_prod_rows, ordered=_ord_name)
    print('  [order] S_med={} S_end={} -> {} (mc swaps: {})'.format(
        _ords['S_med'], _ords['S_end'], _ords['order_state'],
        'every {} steps'.format(_ph['mc_every']) if _ph['on'] else 'off'),
        flush=True)

    # # === FINAL === end-of-run summary: console tail AND md_*.log
    # (same stats block the client reads in their reference logs)
    all_press = [r[1] for r in records]
    for ln in lmp.md_log_final(
            total_steps=eq_steps + prod_steps,
            log_records=len(records),
            log_interval=thermo_interval,
            a_mean=float(a_arr.mean()) if len(a_arr) else 0.0,
            a_std=float(a_arr.std()) if len(a_arr) else 0.0,
            a_min=float(a_arr.min()) if len(a_arr) else 0.0,
            a_max=float(a_arr.max()) if len(a_arr) else 0.0,
            drift=drift,
            n_prod_points=len(a_vals),
            runtime_s=wall,
            mean_press_bar=float(np.mean(all_press)) if all_press
            else 0.0):
        print(ln, flush=True)
        if log_fh:
            log_fh.write(ln + '\n')
    if log_fh:
        log_fh.flush()
        log_fh.close()
    if xyz_fh:
        xyz_fh.close()
        xyz_fh = None
    if traj_fh:
        traj_fh.close()
        traj_fh = None
    if md_log:
        # one picture per temperature (customer request)
        try:
            render_snapshot(atoms,
                            os.path.splitext(md_log)[0] + '.png',
                            T=T, comp=comp)
            print('  [png] snapshot -> {}'.format(
                os.path.splitext(md_log)[0] + '.png'), flush=True)
        except Exception as _e:                  # noqa: BLE001
            print('  [png] snapshot failed: {}'.format(_e),
                  flush=True)

    if not len(a_arr):
        print('[gui] point has ZERO thermo records (prod {} steps) - '
              'stats are nan; raise prod or lower --interval'.format(
                  prod_steps), flush=True)
    return {
        'a_mean': float(a_arr.mean()) if len(a_arr) else float('nan'),
        'a_std': float(a_arr.std()) if len(a_arr) else 0.0,
        'a_min': float(a_arr.min()) if len(a_arr) else float('nan'),
        'a_max': float(a_arr.max()) if len(a_arr) else float('nan'),
        'drift': drift,
        'n_points': len(a_vals),
        'mean_press': float(np.mean(p_vals)) if p_vals else 0.0,
        'std_press': float(np.std(p_vals)) if p_vals else 0.0,
        'runtime': int(round(wall)),
        't_eq': 0, 't_prod': 0, 'wall_s': wall,
        'max_t': T, 'final_step': 0,
        'drift_pct': 100.0 * drift / float(a_arr.mean()) if len(a_arr) else 0.0,
        'a_x': float(ax_arr.mean()) if len(ax_arr) else float('nan'),
        'a_y': float(ay_arr.mean()) if len(ay_arr) else float('nan'),
        'a_z': float(az_arr.mean()) if len(az_arr) else float('nan'),
        'c_over_a': (float(az_arr.mean()) / float(ax_arr.mean()))
        if (len(az_arr) and len(ax_arr) and ax_arr.mean()) else float('nan'),
        'barostat': _LAST_BAROSTAT,
        'nve_drift_meV': (round(1000.0 * nve_drift, 3)
                          if nve_drift == nve_drift else None),
        'seeds': 1, 'a_se': None,
        'D_Fe_cm2s': (_d_fe * 1e-4) if _d_fe is not None else None,
        'D_Pt_cm2s': (_d_pt * 1e-4) if _d_pt is not None else None,
        'state': verdict['state'] if verdict else None,
        'q6_med': (round(verdict['q6_med'], 4) if verdict else None),
        'S_med': _ords['S_med'],
        'S_end': _ords['S_end'],
        'order_state': _ords['order_state'],
        'order': _ph['rows'],
        'mc_accept': (float(np.nanmean([r['mc_acc'] for r in _ph['rows']
            if r['mc_acc'] is not None]))
            if any(r['mc_acc'] is not None for r in _ph['rows'])
            else None),
        'pre_eq_steps': pre_eq, 'r_max': r_max, 'box_min': L_min,
        'a_start': a_start,
        'log': datafile,
    }


def run_nanoparticle(calc, comp, T, eq_steps, prod_steps, thermo_interval,
                     timestep_fs=1.0, seed=42, shape='cubocta',
                     shells=3, traj_path=None, a_lattice=3.92):
    """Free nanoparticle: static relax -> Langevin NVT -> observables.

    pbc is OFF (vacuum box): no barostat and no cell statistics, so
    a_mean is None and the periodic CSV rows stay empty. Outputs:
    E_pot per atom, Lindemann delta (melting marker: delta ~ 0.05-0.1),
    MSD diffusion per species with the COM drift removed - a free
    cluster translates, and rigid translation must not count as D.
    """
    import time as _time
    t0 = _time.time()
    _k_b = 8.617333262145e-5                   # eV/K
    if shape == 'tocta':
        atoms = npart.truncated_octahedron(shells, a=a_lattice,
                                           x_pt=comp, seed=seed)
    else:
        atoms = npart.cuboctahedron(shells, a=a_lattice,
                                    x_pt=comp, seed=seed)
    atoms.calc = calc
    n_at = len(atoms)
    print('  [np] {} shells={} N={} x_Pt={:.2f} T={}K pbc=off'.format(
        shape, shells, n_at, comp, T), flush=True)
    # static relax: positions only - a free cluster has no cell
    try:
        BFGS(atoms, logfile=None).run(fmax=0.05, steps=200)
    except Exception as _e:                      # noqa: BLE001
        print('  [np] relax skipped: {}'.format(_e), flush=True)
        # A failed first call leaves the ASE calculator half-initialized
        # (self.atoms cached, no neighbor list): drop the cache so the
        # next call re-runs initialize instead of dying on self.nl.
        try:
            calc.atoms = None
        except Exception:                        # noqa: BLE001
            pass
    pi, pj = npart.neighbor_pairs(atoms.get_positions())
    # bound-cluster reference radius (relaxed start) for evaporation
    _r0 = npart.initial_radius(atoms.get_positions())
    traj_fh = None
    if traj_path:
        try:
            traj_fh = open(traj_path, 'w')
        except OSError as _e:
            print('  [traj] open failed: {}'.format(_e), flush=True)
    dyn = Langevin(atoms, timestep_fs * units.fs, temperature_K=T,
                   friction=0.01 / units.fs)
    samples = []                                # (E_pot, pos, T_inst)

    def _obs():
        ke = atoms.get_kinetic_energy()
        t_inst = 2.0 * ke / (3.0 * n_at * _k_b)
        samples.append((atoms.get_potential_energy(),
                        atoms.get_positions().copy(), float(t_inst)))
        if traj_fh:
            try:
                traj_fh.write(xyz_frame(atoms.get_chemical_symbols(),
                                        atoms.get_positions(),
                                        atoms.cell))
                traj_fh.flush()
            except Exception:                    # noqa: BLE001
                pass

    dyn.attach(_obs, interval=max(1, int(thermo_interval)))
    # eq: temperature gate only (no cell -> no pressure gate)
    _eq_target = max(1, int(eq_steps))
    _cap = 4 * _eq_target
    _done = 0
    while _done < _cap:
        _chunk = min(500, _eq_target - _done) if _done < _eq_target else 500
        _chunk = min(_chunk, _cap - _done)        # never overshoot the cap
        dyn.run(_chunk)
        _done += _chunk
        if _done >= _eq_target:
            if not samples:
                break
            _tm = float(np.mean([s[2] for s in samples]))
            if abs(_tm - T) <= 20.0:
                break
            print('  [np-eq] extend to {} steps: <T>={:.1f} K '
                  '(target {} K)'.format(_done, _tm, T), flush=True)
    n_eq_samples = len(samples)
    dyn.run(max(0, int(prod_steps)))
    if traj_fh:
        traj_fh.close()
    prod = samples[n_eq_samples:]
    wall = _time.time() - t0
    out = {'a_mean': None, 'a_std': None, 'drift': None,
           'n_points': len(prod), 'mean_press': None, 'std_press': None,
           'runtime': wall, 'barostat': 'langevin-nvt',
           'nve_drift_meV': None, 'seeds': 1, 'a_se': None,
           'D_Fe_cm2s': None, 'D_Pt_cm2s': None,
           'shape': str(shape), 'shells': int(shells), 'n_atoms': n_at,
           'E_pot_eV_atom': None, 'E_std_eV_atom': None,
           'T_mean_K': None, 'lindemann': None,
           'state': None, 'evap_frac': None,
           'order': [], 'mc_accept': None,
           'a_x': None, 'a_y': None, 'a_z': None, 'c_over_a': None}
    if prod:
        ep = np.array([s[0] for s in prod]) / float(n_at)
        out['E_pot_eV_atom'] = float(ep.mean())
        out['E_std_eV_atom'] = float(ep.std())
        out['T_mean_K'] = float(np.mean([s[2] for s in prod]))
        if len(pi):
            dser = np.stack([np.linalg.norm(s[1][pi] - s[1][pj], axis=1)
                             for s in prod])
            out['lindemann'] = npart.lindemann_index(dser)
        # melting verdict (Lindemann >= 0.1) + evaporation: atoms that
        # outran the cohesive attraction sit beyond 1.5 * r0
        out['state'] = npart.state_from_lindemann(out['lindemann'])
        out['evap_frac'] = npart.evaporation_fraction(prod[-1][1], _r0)
        if out['state'] == 'liquid':
            print('  [np] WARNING: LIQUID (Lindemann {:.3f} >= 0.1): the '
                  'cluster melted'.format(out['lindemann']), flush=True)
        if out['evap_frac'] > 0.0:
            print('  [np] WARNING: EVAPORATION - {:.0%} of the atoms are '
                  'beyond 1.5*r0 from the centre'.format(out['evap_frac']),
                  flush=True)
        # MSD on COM-relative positions: no rigid translation in D
        pos = np.stack([s[1] for s in prod])
        pos = pos - pos.mean(axis=1, keepdims=True)
        _tt = (np.arange(len(prod), dtype=float)
               * max(1, int(thermo_interval)) * timestep_fs / 1000.0)
        _D = diffusion_coefficients(_tt, pos, atoms.get_chemical_symbols())
        _fe, _pt = _D.get('Fe'), _D.get('Pt')
        out['D_Fe_cm2s'] = _fe * 1e-4 if _fe is not None else None
        out['D_Pt_cm2s'] = _pt * 1e-4 if _pt is not None else None
        print('  [np] E_pot={:.4f} eV/atom  lindemann={}  '
              'D(Fe)={} D(Pt)={} cm^2/s ({} samples)'.format(
                  out['E_pot_eV_atom'],
                  '{:.4f}'.format(out['lindemann'])
                  if out['lindemann'] is not None else 'n/a',
                  '{:.3e}'.format(out['D_Fe_cm2s'])
                  if out['D_Fe_cm2s'] is not None else 'n/a',
                  '{:.3e}'.format(out['D_Pt_cm2s'])
                  if out['D_Pt_cm2s'] is not None else 'n/a',
                  len(prod)), flush=True)
    else:
        print('  [np] WARNING: zero production samples - raise --prod '
              'or lower --interval', flush=True)
    return out


def write_cte_full(parsed_all, comps, temps, out):
    """CTE report for ANY number of temperature points.

    lmp_helper.write_cte_csv only handles exactly 4 points (==4 magic);
    full grid has 6 -> client's CTE report was silently empty.
    """
    import csv as _csv
    path = os.path.join(out, 'cte_report.csv')
    with open(path, 'w', newline='') as f:
        w = _csv.writer(f, delimiter=';')
        w.writerow(['x_Pt', 'a_300K', 'a_maxT', 'dA', 'CTE_fit',
                    'CTE_chordal', 'CTE_300_1200', 'R2', 'n_points',
                    'seg_300_600', 'seg_600_900', 'seg_900_1200',
                    'CTE_x', 'CTE_y', 'CTE_z',
                    'c_over_a_lo', 'c_over_a_hi', 'barostat'])
        for comp in comps:
            pts, skipped = [], []
            for T in temps:
                if (comp, T) not in parsed_all:
                    continue
                p = parsed_all[(comp, T)]
                if p.get('a_mean') is None:
                    continue
                st = p.get('state')
                # None/missing state = old rows without a verdict -> keep
                if st and st != 'solid':
                    skipped.append((T, st))
                    continue
                pts.append((T, p['a_mean']))
            for T, st in skipped:
                print('  [phase] x_Pt={:.2f}: T={}K state={} -> excluded '
                      'from the CTE fit (alpha is defined for a solid '
                      'only)'.format(comp, T, st))
            if len(pts) < 2:
                if skipped:
                    print('  [phase] x_Pt={:.2f}: no solid points left '
                          'for the CTE fit'.format(comp))
                continue
            pts.sort(key=lambda p: p[0])
            rep = lmp.calc_cte_report(pts)
            if rep is None:
                continue

            def _axis_cte(key):
                """Chordal alpha along one axis over the whole T range."""
                vals = [(T, parsed_all[(comp, T)].get(key))
                        for T in temps if (comp, T) in parsed_all]
                vals = [(T, v) for T, v in vals
                        if v is not None and v == v]      # drop nan
                if len(vals) < 2:
                    return float('nan')
                vals.sort(key=lambda p: p[0])
                lo, hi = vals[0], vals[-1]
                if hi[1] <= 0 or hi[0] == lo[0]:
                    return float('nan')
                return (hi[1] - lo[1]) / (lo[1] * (hi[0] - lo[0]))

            def _ratio(tag):
                # physverify: lo/hi обязаны следовать за температурой,
                # а не за порядком перечисления temps (1800..300 не должен
                # переворачивать подписи).
                cand = [(T, parsed_all[(comp, T)].get('c_over_a'))
                        for T in temps if (comp, T) in parsed_all]
                cand = [(T, v) for T, v in cand if v is not None and v == v]
                if not cand:
                    return float('nan')
                cand.sort(key=lambda p: p[0])
                return cand[0][1] if tag == 'lo' else cand[-1][1]

            def _f(v):
                return '{:.6e}'.format(v) if v == v else ''

            def _chord(t_lo, t_hi):
                """Хордальный КТР строго между двумя температурами.

                NaN, если точки t_lo или t_hi нет: колонка не должна
                подставлять хорду всего диапазона (physverify).
                """
                lo = next((v for T, v in pts if abs(T - t_lo) < 1e-6), None)
                hi = next((v for T, v in pts if abs(T - t_hi) < 1e-6), None)
                if lo is None or hi is None or lo <= 0:
                    return float('nan')
                return (hi - lo) / (lo * (t_hi - t_lo))

            cte_300_1200 = _chord(300.0, 1200.0)
            if cte_300_1200 != cte_300_1200:
                print('  WARN: CTE_300_1200 пропущен для x_Pt={:.2f}: '
                      'нет точки 300 K или 1200 K в данных'.format(comp))
            a_lo, a_hi = rep['a_min'], rep['a_max']
            T_lo, T_hi = rep['T_min'], rep['T_max']
            chord = ((a_hi - a_lo) / (a_lo * (T_hi - T_lo))
                     if T_hi > T_lo else 0.0)
            # segmental CTE per grid interval: '300-600K' -> seg_300_600
            segs = dict(zip(rep.get('seg_labels') or [],
                            rep.get('alpha_segmental') or []))
            # grid-node intervals win over adjacent-pair labels (dense
            # temperature grids never match the bare 300-600K lookups)
            segs.update(rep.get('facet_seg') or {})

            def _seg(label):
                v = segs.get(label)
                return '{:.6e}'.format(v) if v is not None else ''

            w.writerow([
                '{:.2f}'.format(comp),
                '{:.6f}'.format(a_lo),
                '{:.6f}'.format(a_hi),
                '{:.6f}'.format(rep['delta_a_rise']),
                '{:.6e}'.format(rep['alpha_fit']),
                '{:.6e}'.format(chord),
                _f(cte_300_1200),
                '{:.6f}'.format(rep['r_squared']),
                rep['n_points'],
                _seg('300-600K'),
                _seg('600-900K'),
                _seg('900-1200K'),
                _f(_axis_cte('a_x')),
                _f(_axis_cte('a_y')),
                _f(_axis_cte('a_z')),
                ('{:.5f}'.format(_ratio('lo'))
                 if _ratio('lo') == _ratio('lo') else ''),
                ('{:.5f}'.format(_ratio('hi'))
                 if _ratio('hi') == _ratio('hi') else ''),
                parsed_all[(comp, temps[0])].get('barostat', 'iso'),
            ])
    print('  CTE: {}'.format(path))
    return path


class FastMACECalculator(MACECalculator):
    """MACECalculator + torch.compile (triton) + autocast (fp16/bf16).

    ~1.7x faster per step on consumer GPUs (measured: 94 -> 55 ms/step on
    RTX 3070 Ti, 256 atoms). bf16 outputs are cast back to fp32 before
    mace's numpy conversion (numpy has no bfloat16).
    """

    def __init__(self, *a, compile_mode='default', precision='fp16', **kw):
        kw.setdefault('default_dtype', 'float32')
        kw['compile_mode'] = compile_mode
        super().__init__(*a, **kw)
        # fp16: recommended default, works on Turing (T4) and newer;
        # bf16: Ampere+; fp32: no autocast, maximum accuracy
        cuda = str(self.device).startswith('cuda')
        self._autocast_dtype = {
            'fp16': 'float16', 'bf16': 'bfloat16', 'fp32': None,
        }.get(str(precision).lower(), 'float16') if cuda else None

    def calculate(self, *a, **k):
        if self._autocast_dtype:
            import torch
            with torch.autocast('cuda',
                                dtype=getattr(torch, self._autocast_dtype)):
                return super().calculate(*a, **k)
        return super().calculate(*a, **k)

    def _create_result_tensors(self, num_models, num_atoms, batch, out):
        import torch
        out = {k: (v.float() if torch.is_tensor(v)
                   and v.dtype in (torch.bfloat16, torch.float16) else v)
               for k, v in out.items()}
        with torch.autocast('cuda', enabled=False):
            return super()._create_result_tensors(
                num_models, num_atoms, batch, out)


# ---------------- D. Verlet-skin neighbour-list cache -------------------
# Off by default: --nl-skin <A>. The neighbour list is built once with
# cutoff+skin; later steps reuse it and filter pairs back to the model
# cutoff by CURRENT distances. Within skin/2 the pair set inside r_max is
# provably complete (classic Verlet), and the boolean filter preserves
# the matscipy edge order -> same pairs, same order (math unchanged).
_NL_CACHE = {'on': False, 'skin': 0.0, 'cutoff': None, 'pos0': None,
             'edge_index': None, 'unit_shifts': None,
             'hits': 0, 'rebuilds': 0}


# intent: monkey-patch mace's get_neighborhood with a skin-cached version
# allies: mace.data.atomic_data.get_neighborhood (target), main() (--nl-skin)
# sidefx: process-local patch of site-packages memory only (no files touched)
# purity: impure
# errors: falls back to the original builder on any non-PBC / shape case
def _install_nl_cache(skin):
    import mace.data.atomic_data as _ad
    orig = _ad.get_neighborhood

    def _gn(positions, cutoff, pbc=None, cell=None,
            true_self_interaction=False):
        c = _NL_CACHE
        if not c['on']:
            return orig(positions, cutoff, pbc, cell, true_self_interaction)
        import numpy as np
        pos = np.asarray(positions, dtype=float)
        if cell is None or np.asarray(cell).shape != (3, 3):
            cell_arr = np.eye(3)
        else:
            cell_arr = np.asarray(cell, dtype=float)
        pbc_arr = (np.zeros(3, bool) if pbc is None
                   else np.asarray(pbc, dtype=bool))
        hit = (c['pos0'] is not None
               and bool(pbc_arr.all())          # full-PBC fast path only
               and c['cutoff'] == cutoff
               and c['pos0'].shape == pos.shape)
        if hit:
            # max atomic displacement vs build positions (min-image w.r.t.
            # the current cell; isotropic cell growth adds ~0 at skin=1 A)
            d = pos - c['pos0']
            frac = d @ np.linalg.inv(cell_arr)
            frac -= np.round(frac)
            if np.linalg.norm(frac @ cell_arr, axis=1).max() > c['skin'] * 0.5:
                hit = False
        if hit:
            ei = c['edge_index']
            us = c['unit_shifts']
            dj = pos[ei[1]] - pos[ei[0]] + us @ cell_arr
            keep = np.einsum('ij,ij->i', dj, dj) <= cutoff * cutoff + 1e-8
            c['hits'] += 1
            return ei[:, keep], us[keep] @ cell_arr, us[keep], cell_arr
        # rebuild with the buffered cutoff, filter back to the model cutoff
        ei, shifts, us, c_out = orig(pos, cutoff + c['skin'], pbc, cell,
                                     true_self_interaction)
        dj = pos[ei[1]] - pos[ei[0]] + shifts
        keep = np.einsum('ij,ij->i', dj, dj) <= cutoff * cutoff + 1e-8
        c.update({'cutoff': cutoff, 'pos0': pos.copy(),
                  'edge_index': ei, 'unit_shifts': us})
        c['rebuilds'] += 1
        return ei[:, keep], shifts[keep], us[keep], c_out

    _ad.get_neighborhood = _gn
    _NL_CACHE['on'] = True
    _NL_CACHE['skin'] = float(skin)


_TRITON_BLOCK_HINTS = ('ptxas', 'triton', 'inductor', 'triton_heuristics')


def is_ptxas_block(exc):
    """True for the 'cannot start ptxas' class of failures.

    Real case from a client machine: PermissionError: [WinError 5]
    Access is denied on ptxas.exe while torch.compile built its first
    triton kernel -> the whole run died ~90 s in. Matched against the
    exception text AND its traceback (inductor frames may carry the
    file path even when the message is a bare 'Access is denied').
    """
    try:
        import traceback
        text = ''.join(traceback.format_exception(exc))
    except Exception:
        text = '{}: {}'.format(type(exc).__name__, exc)
    text = text.lower()
    denied = (isinstance(exc, PermissionError)
              or 'winerror 5' in text
              or 'permissionerror' in text
              or 'access is denied' in text
              or 'errno 13' in text)
    return denied and any(h in text for h in _TRITON_BLOCK_HINTS)


def triton_preflight():
    """Compile one trivial CUDA kernel for real. -> (ok, why).

    Runs BEFORE the grid so a blocked toolchain (AV/Policy denying
    ptxas on Windows) is found in the first seconds, not 90 s into the
    first production point. Any compile failure -> caller disables
    torch.compile and runs uncompiled (slower, but it finishes).
    """
    try:
        import torch
        if not torch.cuda.is_available():
            return True, ''
        fn = torch.compile(lambda x: x * 2.0 + 1.0)
        y = fn(torch.arange(32, device='cuda', dtype=torch.float32))
        torch.cuda.synchronize()
        del y
        return True, ''
    except Exception as e:                       # noqa: BLE001
        return False, '{}: {}'.format(type(e).__name__, str(e)[:400])


def rescue_or_raise(exc, compile_on):
    """True -> caller must rebuild the calculator WITHOUT torch.compile
    and retry that point once. False -> the failure is real, raise it.

    Keeps runs alive on machines where triton cannot start, without
    silently swallowing unrelated errors.
    """
    if not (compile_on and is_ptxas_block(exc)):
        return False
    print('[preflight] triton/ptxas blocked ({}) -> torch.compile '
          'switched OFF for this run, retrying the point uncompiled; '
          'typical cause on Windows: AV/Policy denying ptxas.exe'
          .format(type(exc).__name__), flush=True)
    return True


def _mp_worker(tasks, out_queue, model, device, compile_mode, precision,
               eq_steps, prod_steps, interval, nx, ny, nz, cell_kind,
               base_seed, outdir=None, pre_eq_steps=4000,
               a_ang=None, b_ang=None, c_ang=None, aniso=True,
               chamfer=0.0, cubocta=0.0, system='fept',
               mc_interval=0, mc_attempts=0):
    """Parallel worker: own compiled calculator on the shared GPU."""
    # Windows: spawned workers race on the shared triton cache (Permission
    # error on .cubin). Give each worker its own sub-cache; single-worker
    # runs keep the plain shared .cache/triton.
    for _ev in ('TRITON_CACHE_DIR', 'TORCHINDUCTOR_CACHE_DIR'):
        _base = os.environ.get(_ev)
        if _base:
            os.environ[_ev] = os.path.join(
                _base, 'pid{}'.format(os.getpid()))
    if str(model).startswith(('sevennet', '7net')):
        # (engine branch 1/3)
        # SevenNet (pip package 'sevenn'): weights download themselves on
        # first use into the user cache; fp16/bf16 are MACE-only -> float32
        from sevenn.calculator import SevenNetCalculator
        calc = SevenNetCalculator(model=str(model), device=device,
                                  precision='float32')
        print('[gui] SevenNet calculator: {} on {} (fp16 unsupported '
              '-> float32)'.format(model, device), flush=True)
    elif str(model).startswith('orb'):
        # ORB v3 (Orbital Materials, pip 'orb-models'): conservative model
        # provides forces+stress for NPT; weights download on first use
        from orb_models.forcefield.inference.calculator import ORBCalculator
        from orb_models.forcefield.pretrained import orb_v3_conservative_20_omat
        _om, _oa = orb_v3_conservative_20_omat(device=device)
        calc = ORBCalculator(_om, _oa, device=device)
        print('[gui] ORB v3 conservative-20-omat on {} (fp32; fp16 '
              'unsupported)'.format(device), flush=True)
    else:
        calc = FastMACECalculator(model_paths=model, device=device,
                                  compile_mode=compile_mode, precision=precision)
    _print_weights(calc)
    # one cleanup pass before this worker's heavy loop (never per-step)
    import gc
    gc.collect()
    try:
        import torch
        if str(device).startswith('cuda') and torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.reset_peak_memory_stats()
    except Exception:
        pass
    for comp, T in tasks:
        md_log = os.path.join(
            outdir, 'md_comp_{:.2f}_T{:d}.log'.format(comp, T)) \
            if outdir else None
        while True:
            try:
                parsed = run_point(
                    calc, comp, T, eq_steps, prod_steps, interval,
                    seed=base_seed, grid=max(nx, ny, nz), prepare=False,
                    md_log=md_log, nx=nx, ny=ny, nz=nz, kind=cell_kind,
                    chamfer=chamfer,
                    cubocta=cubocta,
                    pre_eq_steps=pre_eq_steps,
                    a_ang=a_ang, b_ang=b_ang, c_ang=c_ang, aniso=aniso,
                    system=system,
                    mc_interval=mc_interval,
                    mc_attempts=mc_attempts)
                break
            except Exception as e:               # noqa: BLE001
                if not rescue_or_raise(e, compile_mode):
                    raise
                compile_mode = None
                calc = FastMACECalculator(
                    model_paths=model, device=device,
                    compile_mode=None, precision=precision)
        out_queue.put(((comp, T), parsed))


def main():
    global _OUT
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', default=None, help='path to MACE .pt/.model')
    ap.add_argument('--device', default='auto',
                    choices=['auto', 'cuda', 'cpu'])
    ap.add_argument('--quick', action='store_true',
                    help='smoke test: 1 comp, 2 T, short runs')
    ap.add_argument('--temps', type=int, nargs='+', default=None)
    ap.add_argument('--comps', type=float, nargs='+', default=None)
    ap.add_argument('--eq', type=int, default=None)
    ap.add_argument('--prod', type=int, default=None)
    ap.add_argument('--interval', type=int, default=100,
                    help='thermo sample interval (steps)')
    ap.add_argument('--resume', default=None,
                    help='checkpoint .traj to continue from')
    ap.add_argument('--ckpt-every', type=int, default=200,
                    help='autosave every N MD steps (0 = off)')
    ap.add_argument('--ckpt-dir', default=None,
                    help='folder for autosaves')
    ap.add_argument('--mc-every', type=int, default=10,
                    help='hybrid MC/MD: swap Fe<->Pt every N MD steps '
                         '(default 10 = ON; 0 = off, plain MD keeps '
                         'MSD/D)')
    ap.add_argument('--mc-attempts', type=int, default=0,
                    help='Metropolis swap attempts per MC sweep '
                         '(0 = auto: one attempt per atom, a textbook '
                         'MC sweep)')
    ap.add_argument('--grid', type=int, default=None,
                    help='supercell replication N: atoms=4*N^3 '
                         '(4 -> 256 atoms, 2 -> 32; default 4, quick: 2)')
    ap.add_argument('--nx', type=int, default=None,
                    help='supercell replication along x (default: --grid)')
    ap.add_argument('--ny', type=int, default=None,
                    help='supercell replication along y (default: --grid)')
    ap.add_argument('--nz', type=int, default=None,
                    help='supercell replication along z (default: --grid)')
    ap.add_argument('--pre-eq', type=int, default=4000,
                    help='barostat-only warm-up steps before eq (0 = off); '
                         'relaxes the volume so the statistics window is '
                         'not taken while the cell is still moving')
    ap.add_argument('--chamfer', type=float, default=0.0,
                         help='octagonal prism: cut depth as fraction of '
                              'min(lx,ly); 0.2929 = regular octagon')
    ap.add_argument('--cubocta', type=float, default=0.0,
                    help='cuboctahedron: corner cut as fraction of '
                              'min(lx,ly,lz); 0.5 = regular solid')
    ap.add_argument('--kind', default='a1', choices=['a1', 'l10', 'l12'],
                    help="cell kind: 'a1' random fcc solid solution, "
                         "'l10' ordered CuAu-I (requires x_Pt=0.5)")
    ap.add_argument('--c-over-a', type=float, default=None,
                    help='L1_0 tetragonal ratio c/a (default 0.966)')
    for _ax in ('a', 'b', 'c'):
        ap.add_argument('--' + _ax + '-ang', type=float, default=None,
                        help='explicit lattice constant %s in Angstrom '
                             '(0/absent = seed); the box becomes '
                             'nx*a x ny*b x nz*c' % _ax)
    ap.add_argument('--aniso', action='store_true',
                    help='deprecated no-op: the free cell shape (MTK 9 DoF) '
                         'is the DEFAULT since v2.5.2')
    ap.add_argument('--iso-cell', action='store_true',
                    help='FIX the cell shape (isotropic MTK): cubic stays '
                         'cubic - only for comparison with older runs; '
                         'default lets the physics dictate the shape')
    ap.add_argument('--system', default='fept', choices=('fept', 'cu'),
                    help='fept = Fe-Pt binary (default), cu = pure copper')
    ap.add_argument('--lc', type=float, default=None,
                    help='seed lattice constant in Angstrom; default: '
                         'LC_TABLE by system (pt=experimental fcc 3.9242 A, '
                         'fe/MACE-EOS 3.5647, fept=historical 3.615 seed)')
    ap.add_argument('--nl-skin', type=float, default=1.0,
                    help='Verlet skin in Angstrom for the cached neighbour '
                         'list (D lever; merged after gate: 56.0->52.5 '
                         'ms/step). 0 = off, rebuild every step.')
    ap.add_argument('--out', default=None,
                    help='output directory (default <proj>/results_mace)')
    ap.add_argument('--precision', default='fp16',
                    choices=['fp16', 'bf16', 'fp32'],
                    help='compute/storage precision: fp16 (default, '
                         'recommended - works on Turing T4+), bf16 '
                         '(Ampere+), fp32 (no autocast, max accuracy)')
    ap.add_argument('--fp32', action='store_true',
                    help='legacy alias for --precision fp32')
    ap.add_argument('--no-compile', action='store_true',
                    help='disable torch.compile/triton (slower on GPU)')
    ap.add_argument('--compile-mode', default='default',
                    choices=['default', 'max-autotune-no-cudagraphs'],
                    help='torch.compile mode; A lever: '
                         'max-autotune-no-cudagraphs benchmarks triton '
                         'tiles (long first compile, no cuda graphs)')
    ap.add_argument('--workers', type=int, default=None,
                    help='parallel GPU workers (default: 2 on cuda when '
                         '>1 point; each worker owns a compiled calculator)')
    ap.add_argument('--seed', type=int, default=42,
                    help='RNG seed for the NPT initialization '
                    '(default 42)')
    ap.add_argument('--dt-sweep', default=None,
                    help='comma list of timesteps in fs (e.g. 0.5,1,2): '
                         'run every point at every dt, report a(T) '
                         'convergence vs the smallest dt, write '
                         'dt_sweep.csv; forces --workers 1')
    ap.add_argument('--seeds', type=int, default=1,
                    help='independent RNG seeds per point (sequential): '
                         'mean +/- SE in all_results.csv, per-seed rows '
                         'in seed_sweep.csv; forces --workers 1')
    ap.add_argument('--nanoparticle', action='store_true',
                    help='free nanoparticle mode: pbc off, Langevin NVT, '
                         'writes np_results.csv (E_pot, Lindemann, D); '
                         'a(T) statistics are skipped')
    ap.add_argument('--np-shape', choices=('cubocta', 'tocta'),
                    default='cubocta',
                    help='nanoparticle shape: cuboctahedron or truncated '
                         'octahedron (default cubocta)')
    ap.add_argument('--np-shells', type=int, default=3,
                    help='nanoparticle shells: 1 -> 13 atoms, '
                         '2 -> 55-ish, 3 -> bigger (default 3)')
    args = ap.parse_args()

    if args.quick:
        comps = [0.50]
        temps = [300, 1200]
        eq_steps, prod_steps = 300, 700
    else:
        comps = args.comps or [0.0, 0.20, 0.40, 0.50, 0.80, 1.00]
        temps = args.temps or [300, 600, 900, 1200, 1500, 1800]
        eq_steps = args.eq or 50_000
        prod_steps = args.prod or 100_000
        if args.interval and prod_steps and args.interval >= prod_steps:
            # thermo record every `interval` steps: interval >= prod would
            # leave the point with ZERO samples (nan stats, empty report)
            new_int = max(1, prod_steps // 3)
            print('[gui] thermo interval {} >= prod {} -> {} '
                  '(>=3 records per point)'.format(
                      args.interval, prod_steps, new_int), flush=True)
            args.interval = new_int
    grid = args.grid or (2 if args.quick else 4)
    # Per-axis replication: --nx/--ny/--nz override the isotropic --grid,
    # so an orthorhombic box is a first-class option (nx != ny != nz).
    nx = args.nx or grid
    ny = args.ny or grid
    nz = args.nz or grid
    cell_kind = args.kind
    # explicit lattice constants (0/None = seed) + barostat mode
    a_ang = getattr(args, 'a_ang', None)
    b_ang = getattr(args, 'b_ang', None)
    c_ang = getattr(args, 'c_ang', None)
    aniso = not bool(getattr(args, 'iso_cell', False))
    system = getattr(args, 'system', 'fept') or 'fept'
    if system != 'fept':
        print('[gui] system: {} (single-element cell)'.format(system), flush=True)
    if aniso:
        print('[gui] cell shape is FREE (MTK 9 DoF): the starting '
              'structure is only frame 0, the physics dictates the rest',
              flush=True)
    else:
        print('[gui] --iso-cell: cell shape FIXED (isotropic MTK) - '
              'not the physics-dictated default', flush=True)
    _nat = 4 * nx * ny * nz
    pre_eq = pre_eq_budget(getattr(args, 'pre_eq', 4000), _nat)
    if pre_eq:
        print('[gui] volume pre-equilibration: {} steps before eq '
              '({} atoms)'.format(pre_eq, _nat), flush=True)
    # Seed lattice constant (Angstrom): None = LC_TABLE by system
    # (pt = experimental fcc, fe = MACE-MP-0 EOS fit, fept = v1.5 seed).
    lmp.SEED_LC = args.lc
    lmp.SEED_KIND = cell_kind
    lmp.SEED_C_OVER_A = args.c_over_a
    # D lever: skin-cached neighbour list (process-local patch; workers>1
    # does not inherit it -> use --workers 1 when --nl-skin is on).
    if args.nl_skin > 0:
        _install_nl_cache(args.nl_skin)
        print('MACE nl-skin: {:.2f} A (cached neighbour list)'.format(
            args.nl_skin))

    # device
    import torch
    cuda_ok = torch.cuda.is_available()
    if args.device == 'auto':
        device = 'cuda' if cuda_ok else 'cpu'
    else:
        device = args.device
        if str(device).startswith('cuda') and not cuda_ok:
            print('WARNING: --device {} requested but CUDA is unavailable; '
                  'falling back to CPU'.format(device))
            device = 'cpu'
    extra = ''
    if device == 'cuda':
        extra = ' on {}'.format(torch.cuda.get_device_name(0))
    print('Device: {}{} (torch {})'.format(device, extra, torch.__version__))

    # model
    model = find_model(args.model)
    if model is None:
        print('ERROR: MACE model file not found.')
        print('  Put FePt-potential.pt into scripts/ or potentials/,')
        print('  or pass --model /path/to/model.pt')
        return 1
    print('Model: {}'.format(model))

    compile_mode = None
    precision = str(args.precision or 'fp16').lower()
    if getattr(args, 'fp32', False):
        precision = 'fp32'          # legacy flag wins
    if not str(device).startswith('cuda'):
        precision = 'fp32'          # autocast only makes sense on cuda
    if device.startswith('cuda'):
        compile_mode = None if args.no_compile else args.compile_mode
        if compile_mode:
            ok, why = triton_preflight()
            if not ok:
                print('[preflight] torch.compile disabled for this run: '
                      + why, flush=True)
                print('[preflight]   run continues WITHOUT triton '
                      '(slower on GPU but finishes); on Windows the usual '
                      'cause is AV/Policy blocking ptxas.exe', flush=True)
                compile_mode = None
    print('MACE speed mode: compile={} precision={}'.format(
        compile_mode or 'off', precision))

    if args.out:
        _OUT = os.path.abspath(args.out)
    os.makedirs(_OUT, exist_ok=True)
    print('Fe-Pt CTE — MACE NNP | {}x{} grid, EQ={} PROD={}, '
          '{} atoms/point ({}x{}x{} {} supercell)'
          .format(len(comps), len(temps), eq_steps, prod_steps,
                  4 * nx * ny * nz, nx, ny, nz, cell_kind))

    seed = args.seed
    dt_sweep = []
    if getattr(args, 'dt_sweep', None):
        dt_sweep = [float(x) for x in
                    str(args.dt_sweep).replace(' ', '').split(',') if x]
    n_seeds = max(1, int(getattr(args, 'seeds', 1) or 1))
    _seeds = [seed + i for i in range(n_seeds)]
    sweep_rows, seed_rows = [], []
    if dt_sweep:
        print('[gui] dt-sweep: {} fs (reference = smallest)'.format(
            dt_sweep), flush=True)
    if n_seeds > 1:
        print('[gui] seeds: {}'.format(', '.join(str(s) for s in _seeds)),
              flush=True)
    if (dt_sweep or n_seeds > 1) and getattr(args, 'resume', None):
        print('[gui] --resume cannot combine with --dt-sweep/--seeds',
              flush=True)
        return 1
    if args.nanoparticle and (dt_sweep or n_seeds > 1
                              or getattr(args, 'resume', None)):
        print('[gui] --nanoparticle cannot combine with '
              '--dt-sweep/--seeds/--resume', flush=True)
        return 1
    parsed_all = {}
    tasks = [(comp, T) for comp in comps for T in temps]
    workers = args.workers
    if workers is None:
        # 256-atom points already saturate the GPU (measured: 140s sequential
        # vs 147s with 2 workers) -> extra workers only help tiny systems.
        workers = 2 if (device.startswith('cuda')
                        and nx * ny * nz <= 8
                        and len(tasks) > 1) else 1
    workers = max(1, min(workers, len(tasks)))
    if dt_sweep or n_seeds > 1 or args.nanoparticle:
        workers = 1
        print('[gui] sweep/np mode: workers=1 (sequential)', flush=True)
    print('Workers: {}'.format(workers))

    if workers == 1:
        calc = FastMACECalculator(model_paths=model, device=device,
                                  compile_mode=compile_mode,
                                  precision=precision)
        _print_weights(calc)
        # memory audit baseline: ONE cleanup pass before the heavy loop
        # (never inside the step loop — empty_cache there syncs CPU/GPU
        # and drops the fast allocator pool, 2-3x slowdown).
        import gc
        gc.collect()
        if device.startswith('cuda'):
            torch.cuda.empty_cache()
            torch.cuda.reset_peak_memory_stats()
        for comp, T in tasks:
            print('comp x_Pt={:.2f}'.format(comp))
            _dt_parsed = {}
            for _dt in (dt_sweep or [None]):
                _seed_pars = []
                for _sd in _seeds:
                    _suf = ('' if _dt is None
                            else '_dt{:g}'.format(_dt)) + \
                        ('' if n_seeds == 1
                         else '_seed{:d}'.format(_sd))
                    md_log = os.path.join(
                        _OUT, 'md_comp_{:.2f}_T{:d}{}.log'.format(
                            comp, T, _suf))
                    while True:
                        try:
                            if args.nanoparticle:
                                parsed = run_nanoparticle(
                                    calc, comp, T, eq_steps, prod_steps,
                                    args.interval, timestep_fs=1.0,
                                    seed=_sd, shape=args.np_shape,
                                    shells=args.np_shells,
                                    traj_path=os.path.join(
                                        _OUT,
                                        'np_{}_s{}_x{:.2f}_T{:d}'
                                        '_traj.xyz'.format(
                                            args.np_shape, args.np_shells,
                                            comp, T)))
                            else:
                                parsed = run_point(
                                    calc, comp, T, eq_steps, prod_steps,
                                    args.interval,
                                    timestep_fs=(1.0 if _dt is None
                                                 else _dt),
                                    seed=_sd, grid=grid, md_log=md_log,
                                    nx=nx, ny=ny, nz=nz, kind=cell_kind,
                                    chamfer=getattr(args, 'chamfer',
                                                   0.0) or 0.0,
                                    cubocta=getattr(args, 'cubocta',
                                                   0.0) or 0.0,
                                    pre_eq_steps=pre_eq,
                                    a_ang=a_ang, b_ang=b_ang, c_ang=c_ang,
                                    aniso=aniso, system=system,
                                    resume=getattr(args, 'resume', None),
                                    ckpt_dir=getattr(args, 'ckpt_dir', None),
                                    mc_interval=getattr(args, 'mc_every',
                                                       0) or 0,
                                    mc_attempts=getattr(args, 'mc_attempts',
                                                       0),
                                    ckpt_every=getattr(args, 'ckpt_every',
                                                      200),
                                    model_path=model)
                            break
                        except Exception as e:       # noqa: BLE001
                            if not rescue_or_raise(e, compile_mode):
                                raise
                            compile_mode = None
                            calc = FastMACECalculator(
                                model_paths=model, device=device,
                                compile_mode=None, precision=precision)
                    _seed_pars.append(parsed)
                    _row = {'comp': comp, 'T': T,
                            'dt': (1.0 if _dt is None else _dt),
                            'seed': _sd,
                            'a_mean': parsed.get('a_mean'),
                            'a_std': parsed.get('a_std')}
                    if _dt is not None:
                        sweep_rows.append(_row)
                    if n_seeds > 1:
                        seed_rows.append(_row)
                if n_seeds > 1:
                    parsed = aggregate_seeds(_seed_pars)
                if _dt is not None:
                    _dt_parsed[_dt] = parsed
            if dt_sweep:
                _nom = min(_dt_parsed, key=lambda d: abs(d - 1.0))
                parsed = _dt_parsed[_nom]
                print('[dt-sweep] x_Pt={:.2f} T={:d}: all_results uses '
                      'dt={:g} fs'.format(comp, T, _nom), flush=True)
            parsed_all[(comp, T)] = parsed
    else:
        # spawn: each worker owns its compiled calculator on the GPU;
        # point seed stays fixed (42) so results do not depend on the
        # worker layout.
        # Pre-generate structures in the parent: workers must never
        # regenerate the same file concurrently (torn-read race).
        for comp in {c for c, _ in tasks}:
            lmp.gen_structure(comp, nx=nx, ny=ny, nz=nz, force=True,
                              kind=cell_kind, a_ang=a_ang, b_ang=b_ang,
                              c_ang=c_ang, system=system,
                              chamfer=getattr(args, 'chamfer', 0.0) or 0.0,
                              cubocta=getattr(args, 'cubocta', 0.0) or 0.0)
        from multiprocessing import get_context
        ctx = get_context('spawn')
        q = ctx.Queue()
        chunks = [tasks[i::workers] for i in range(workers)]
        procs = []
        for chunk in chunks:
            p = ctx.Process(
                target=_mp_worker,
                args=(chunk, q, model, device, compile_mode, precision,
                      eq_steps, prod_steps, args.interval, nx, ny, nz,
                      cell_kind, seed, _OUT, pre_eq,
                      getattr(args, 'a_ang', None),
                      getattr(args, 'b_ang', None),
                      getattr(args, 'c_ang', None),
                      bool(getattr(args, 'aniso', False)),
                      getattr(args, 'chamfer', 0.0) or 0.0,
                      getattr(args, 'cubocta', 0.0) or 0.0,
                      system,
                      getattr(args, 'mc_every', 0) or 0,
                      getattr(args, 'mc_attempts', 0) or 0))
            p.start()
            procs.append(p)
        # Collect with timeout: a dead worker must fail fast instead of
        # hanging forever in q.get().
        import queue as _queue
        owned = [set(c) for c in chunks]
        delivered = set()
        while len(delivered) < len(tasks):
            try:
                key, parsed = q.get(timeout=30)
            except _queue.Empty:
                dead = [(i, p.exitcode, sorted(owned[i] - delivered))
                        for i, p in enumerate(procs)
                        if not p.is_alive() and owned[i] - delivered]
                if dead:
                    raise RuntimeError(
                        'worker(s) died before delivering their points: {}'
                        .format(dead))
                continue
            parsed_all[key] = parsed
            delivered.add(key)
            print('  point done {}/{}'.format(len(parsed_all), len(tasks)))
        for p in procs:
            p.join()
            if p.exitcode != 0:
                print('WARNING: worker exited with code {}'.format(p.exitcode))

    # ---- dt-sweep / multi-seed reports ----------------------------
    if dt_sweep and sweep_rows:
        import csv as _csv
        rep = dt_sweep_report(sweep_rows)
        for ln in rep['lines']:
            print(ln, flush=True)
        for key in sorted(rep['verdict']):
            print('[dt-sweep] x_Pt={:.2f} T={:d}: {} (nominal dev '
                  '{:.4f}%)'.format(key[0], key[1], rep['verdict'][key],
                                    rep['max_dev_pct'][key]), flush=True)
        with open(os.path.join(_OUT, 'dt_sweep.csv'), 'w',
                  newline='') as _fh:
            _w = _csv.writer(_fh, delimiter=';')
            _w.writerow(['x_Pt', 'T_K', 'dt_fs', 'seed',
                         'a_mean_Angstrom', 'a_std_Angstrom'])
            for _r in sweep_rows:
                _w.writerow(['{:.2f}'.format(_r['comp']), _r['T'],
                             _r['dt'], _r['seed'],
                             '{:.6f}'.format(_r['a_mean'] or 0),
                             '{:.6f}'.format(_r['a_std'] or 0)])
        print('  CSV: dt_sweep.csv', flush=True)
    if n_seeds > 1 and seed_rows:
        import csv as _csv
        with open(os.path.join(_OUT, 'seed_sweep.csv'), 'w',
                  newline='') as _fh:
            _w = _csv.writer(_fh, delimiter=';')
            _w.writerow(['x_Pt', 'T_K', 'seed', 'a_mean_Angstrom',
                         'a_std_Angstrom'])
            for _r in seed_rows:
                _w.writerow(['{:.2f}'.format(_r['comp']), _r['T'],
                             _r['seed'],
                             '{:.6f}'.format(_r['a_mean'] or 0),
                             '{:.6f}'.format(_r['a_std'] or 0)])
        print('  CSV: seed_sweep.csv', flush=True)

    # ---- Arrhenius report: ln D vs 1/T per element (>= 2 temps) ----
    import numpy as _np
    for _comp in comps:
        for _el, _key in (('Fe', 'D_Fe_cm2s'), ('Pt', 'D_Pt_cm2s')):
            _ts, _ds = [], []
            for _T in temps:
                _p = parsed_all.get((_comp, _T), {})
                _v = _p.get(_key) if isinstance(_p, dict) else None
                if isinstance(_v, (int, float)) and _v == _v and _v > 0:
                    _ts.append(float(_T))
                    _ds.append(float(_v))
            if len(_ts) >= 2:
                _Ea, _lnD0 = arrhenius_fit(_np.array(_ts), _np.array(_ds))
                if _Ea is not None:
                    print('[arrhenius] x_Pt={:.2f} {}: Ea={:.4f} eV, '
                          'lnD0={:.3f} (D in cm^2/s, {} points)'.format(
                              _comp, _el, _Ea, _lnD0, len(_ts)),
                          flush=True)

    lmp.write_csv(parsed_all, comps, temps, _OUT, seed,
                  mode_label='mace', eq_steps=eq_steps,
                  prod_steps=prod_steps)
    if args.nanoparticle:
        # NP mode: E_pot / Lindemann / D per point; no cell -> no CTE
        import csv as _csv

        def _f(v, spec='{:.6f}'):
            return '' if v is None or v != v else spec.format(v)

        with open(os.path.join(_OUT, 'np_results.csv'), 'w',
                  newline='') as _fh:
            _w = _csv.writer(_fh, delimiter=';')
            _w.writerow(['shape', 'shells', 'x_Pt', 'T_K', 'N',
                         'E_pot_eV_atom', 'E_std_eV_atom', 'T_mean_K',
                         'lindemann', 'state', 'evap_frac',
                         'D_Fe_cm2s', 'D_Pt_cm2s',
                         'n_points', 'runtime_s'])
            for (_c, _t), _pr in sorted(parsed_all.items()):
                if not isinstance(_pr, dict):
                    continue
                _w.writerow([
                    _pr.get('shape', ''), _pr.get('shells', ''),
                    '{:.2f}'.format(_c), _t, _pr.get('n_atoms', ''),
                    _f(_pr.get('E_pot_eV_atom')),
                    _f(_pr.get('E_std_eV_atom')),
                    _f(_pr.get('T_mean_K'), '{:.1f}'),
                    _f(_pr.get('lindemann'), '{:.4f}'),
                    _pr.get('state') or '',
                    _f(_pr.get('evap_frac'), '{:.3f}'),
                    _f(_pr.get('D_Fe_cm2s'), '{:.3e}'),
                    _f(_pr.get('D_Pt_cm2s'), '{:.3e}'),
                    _pr.get('n_points', 0),
                    _f(_pr.get('runtime'), '{:.1f}')])
        print('  CSV: np_results.csv', flush=True)
    else:
        write_cte_full(parsed_all, comps, temps, _OUT)
    # Phase observables (S, q4, q6, rho, MC acceptance) - one file per
    # temperature so the GUI "Phases" tab can plot them without CSV hacks.
    for (_c_, _t_), _pr in parsed_all.items():
        _rows = _pr.get('order') if isinstance(_pr, dict) else None
        if not _rows:
            continue
        try:
            with open(os.path.join(
                    _OUT, 'order_T{:d}_x{:.2f}.json'.format(
                        int(_t_), float(_c_))),
                    'w', encoding='utf-8') as _fh:
                json.dump({'comp': float(_c_), 'T': int(_t_),
                           'mc_accept': _pr.get('mc_accept'),
                           'rows': _rows}, _fh, ensure_ascii=False)
        except Exception as _e:                 # noqa: BLE001
            print('  order json skipped: {}'.format(_e))
    try:
        lmp.make_plots(parsed_all, comps, temps, seed, _OUT,
                       title_prefix='Fe-Pt MACE')
    except Exception as e:
        print('  plots skipped: {}'.format(e))
    lmp.print_trends(parsed_all, comps, temps, seed)
    mem_report('end')
    print('DONE -> {}'.format(_OUT))
    return 0


if __name__ == '__main__':
    sys.exit(main())
