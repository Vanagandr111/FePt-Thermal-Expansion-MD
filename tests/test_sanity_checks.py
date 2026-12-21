"""Phase-2 sanity checks (TDD: written before the implementation).

1. NVE drift: the integrator must conserve energy with the barostat off.
2. dt-sweep report: same point at several timesteps -> convergence verdict.
3. seed aggregation: mean +/- standard error across independent seeds.
4. write_csv must expose the new columns (nve_drift_meV, seeds, a_se).
"""
import math
import statistics

import pytest
from ase import Atoms
from ase.calculators.emt import EMT

import run_main_mace as eng


def _pt4():
    return Atoms('Pt4',
                 positions=[[0.0, 0.0, 0.0], [3.0, 0.0, 0.0],
                            [0.0, 3.0, 0.0], [0.0, 0.0, 3.0]],
                 cell=[8.0, 8.0, 8.0], pbc=True)


# ---------- 1. NVE drift ---------------------------------------------

def test_nve_drift_small_for_emt():
    atoms = _pt4()
    atoms.calc = EMT()
    before = atoms.get_positions().copy()
    drift = eng.nve_drift_check(atoms, EMT(), 1.0, steps=100)
    assert drift < 0.01                      # eV/atom over 100 steps
    # the check runs on a COPY: production state must be untouched
    assert (atoms.get_positions() == before).all()


def test_nve_zero_steps_is_noop():
    atoms = _pt4()
    assert eng.nve_drift_check(atoms, EMT(), 1.0, steps=0) == 0.0


# ---------- 2. dt-sweep report ---------------------------------------

def test_dt_sweep_report_converged_and_warn():
    rows = [
        # point A: dt=1.0 deviates 0.075% from dt=0.5 -> CONVERGED
        {'comp': 0.5, 'T': 300, 'dt': 0.5, 'a_mean': 4.00000, 'a_std': 1e-4},
        {'comp': 0.5, 'T': 300, 'dt': 1.0, 'a_mean': 4.00300, 'a_std': 1e-4},
        {'comp': 0.5, 'T': 300, 'dt': 2.0, 'a_mean': 4.01200, 'a_std': 1e-4},
        # point B: dt=1.0 deviates 1% -> WARN
        {'comp': 1.0, 'T': 300, 'dt': 0.5, 'a_mean': 4.00000, 'a_std': 1e-4},
        {'comp': 1.0, 'T': 300, 'dt': 1.0, 'a_mean': 4.04000, 'a_std': 1e-4},
    ]
    rep = eng.dt_sweep_report(rows)
    assert rep['verdict'][(0.5, 300)] == 'CONVERGED'
    assert rep['verdict'][(1.0, 300)] == 'WARN'
    assert abs(rep['max_dev_pct'][(0.5, 300)] - 0.075) < 1e-9
    assert abs(rep['max_dev_pct'][(1.0, 300)] - 1.0) < 1e-9
    assert any('dt=1' in ln or 'dt=1.0' in ln for ln in rep['lines'])


def test_dt_sweep_report_reference_is_smallest_dt():
    rows = [
        {'comp': 0.5, 'T': 300, 'dt': 2.0, 'a_mean': 4.10, 'a_std': 1e-4},
        {'comp': 0.5, 'T': 300, 'dt': 0.5, 'a_mean': 4.00, 'a_std': 1e-4},
        {'comp': 0.5, 'T': 300, 'dt': 1.0, 'a_mean': 4.02, 'a_std': 1e-4},
    ]
    rep = eng.dt_sweep_report(rows)
    # reference = 0.5 fs; nominal (closest to 1.0) deviates 0.5%
    assert abs(rep['max_dev_pct'][(0.5, 300)] - 0.5) < 1e-9
    assert rep['verdict'][(0.5, 300)] == 'WARN'


# ---------- 3. seed aggregation --------------------------------------

def test_aggregate_seeds_mean_and_se():
    pars = [{'a_mean': 4.00, 'a_std': 1e-4, 'n_points': 10},
            {'a_mean': 4.01, 'a_std': 1e-4, 'n_points': 12},
            {'a_mean': 3.99, 'a_std': 1e-4, 'n_points': 11}]
    out = eng.aggregate_seeds(pars)
    vals = [4.00, 4.01, 3.99]
    assert abs(out['a_mean'] - statistics.mean(vals)) < 1e-12
    assert abs(out['a_std'] - statistics.pstdev(vals) * math.sqrt(3 / 2)) < 1e-9 \
        or abs(out['a_std'] - statistics.stdev(vals)) < 1e-9  # sample std
    assert abs(out['a_se'] - statistics.stdev(vals) / math.sqrt(3)) < 1e-12
    assert out['seeds'] == 3
    assert out['n_points'] == 33


def test_aggregate_seeds_single_keeps_within_point_std():
    out = eng.aggregate_seeds([{'a_mean': 4.0, 'a_std': 2e-4,
                                'n_points': 5}])
    assert out['a_mean'] == 4.0
    assert out['a_std'] == 2e-4        # untouched: still thermo noise
    assert out['a_se'] is None
    assert out['seeds'] == 1


# ---------- 4. CSV columns -------------------------------------------

def test_write_csv_exposes_sanity_columns(tmp_path):
    import lmp_helper as lmp
    parsed = {
        (0.5, 300): {'a_mean': 4.0, 'a_std': 1e-4, 'drift': 0.0,
                     'n_points': 10, 'mean_press': 0.0, 'std_press': 1.0,
                     'runtime': 1, 'barostat': 'mtk-isotropic',
                     'nve_drift_meV': 1.234, 'seeds': 3, 'a_se': 0.0005},
    }
    lmp.write_csv(parsed, [0.5], [300], str(tmp_path), 42, mode_label='mace')
    text = (tmp_path / 'all_results.csv').read_text(encoding='utf-8')
    header, row = text.splitlines()[0].split(';'), text.splitlines()[1].split(';')
    assert 'nve_drift_meV' in header and 'a_se' in header
    assert 'seeds' in header
    assert row[header.index('nve_drift_meV')] == '1.234'
    assert row[header.index('a_se')] == '0.000500'
    assert row[header.index('seeds')] == '3'
