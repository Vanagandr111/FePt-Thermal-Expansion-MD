# -*- coding: utf-8 -*-
"""Phase transitions: melting/evaporation verdict + free cell shape (TDD).

Physics studied before implementation:
* Lindemann (1910 rule, review: Chem. Rev. 2023, 123, 13713): melting
  when thermal displacement exceeds ~10-15% of the interatomic distance.
* Steinhardt/Nelson/Ronchetti (PRB 28, 784, 1983): bond-orientational q6
  drops from ~0.575 (fcc) toward ~0.16 (liquid) at melting; the project
  threshold is order_params.Q_WARN_CRYSTAL = 0.35.
* NPT at P=0 above the boiling point: the cell EXPLODES/expands as vapor
  forms (J. Phys. Chem. B water NPT study; Langmuir liquid-film boiling
  isobaric MD) -> number density collapses. That is the periodic-cell
  image of evaporation.
* Perfect crystals SUPERHEAT above the tabulated T_m (homogeneous
  nucleation barrier, JPCC 2022 melting-kinetics study) -> a detected
  melt temperature above literature T_m is expected, not a bug.

What these tests pin down:
1. classify_phase(): solid / liquid / gas verdict from production q6+rho.
2. CTE fit must EXCLUDE non-solid points (alpha of a liquid is not CTE).
3. Default barostat = MTK 9 DoF: the cell SHAPE is physics-dictated,
   the chosen structure is only the starting position.
4. Nanoparticle evaporation fraction + Lindemann state helpers.
"""
import csv
import os

import numpy as np
import pytest
from ase import Atoms

import run_main_mace as eng


def _rows(q6, rho):
    return [{'step': i, 'S': None, 'q4': None, 'q6': q, 'rho': r,
             'mc_acc': None}
            for i, (q, r) in enumerate(zip(q6, rho))]


# ---------- 1. phase verdict ------------------------------------------

def test_classify_solid():
    v = eng.classify_phase(_rows([0.55, 0.56, 0.54, 0.55],
                                 [0.0585, 0.0584, 0.0586, 0.0585]))
    assert v is not None
    assert v['state'] == 'solid'
    assert v['q6_med'] == pytest.approx(0.55, abs=0.01)


def test_classify_liquid():
    # q6 collapsed below the crystal threshold, density stays liquid-like
    v = eng.classify_phase(_rows([0.12, 0.10, 0.14, 0.11],
                                 [0.056, 0.055, 0.057, 0.056]))
    assert v['state'] == 'liquid'


def test_classify_gas_evaporation():
    # q6 collapsed AND the cell density collapsed -> boiling/evaporation
    v = eng.classify_phase(_rows([0.10, 0.09, 0.11, 0.10],
                                 [0.056, 0.030, 0.020, 0.017]))
    assert v['state'] == 'gas'


def test_classify_needs_data():
    assert eng.classify_phase([]) is None
    assert eng.classify_phase([{'q6': None, 'rho': None}]) is None


# ---------- 2. CTE fit excludes non-solid points -----------------------

def test_cte_report_excludes_liquid_point(tmp_path, capsys):
    parsed = {
        (0.5, 300): {'a_mean': 3.930, 'state': 'solid'},
        (0.5, 600): {'a_mean': 3.945, 'state': 'solid'},
        (0.5, 900): {'a_mean': 3.960, 'state': 'solid'},
        # melted point: density jump would fake a giant CTE
        (0.5, 1200): {'a_mean': 4.400, 'state': 'liquid'},
    }
    eng.write_cte_full(parsed, [0.5], [300, 600, 900, 1200], str(tmp_path))
    path = os.path.join(str(tmp_path), 'cte_report.csv')
    with open(path, newline='') as f:
        rows = list(csv.reader(f, delimiter=';'))
    hdr, data = rows[0], rows[1]
    assert data[hdr.index('n_points')] == '3'
    out = capsys.readouterr().out
    assert 'excluded from the CTE fit' in out
    assert 'liquid' in out


def test_cte_report_keeps_unknown_state_points(tmp_path):
    # old rows without a state key must stay in the fit (backward compat)
    parsed = {
        (0.5, 300): {'a_mean': 3.930},
        (0.5, 600): {'a_mean': 3.945},
    }
    eng.write_cte_full(parsed, [0.5], [300, 600], str(tmp_path))
    path = os.path.join(str(tmp_path), 'cte_report.csv')
    with open(path, newline='') as f:
        rows = list(csv.reader(f, delimiter=';'))
    hdr, data = rows[0], rows[1]
    assert data[hdr.index('n_points')] == '2'


# ---------- 3. cell shape follows the physics --------------------------

@pytest.mark.skipif(eng._NPT_MODE != 'nhc', reason='needs ASE >= 3.29')
def test_default_barostat_is_mtk_9dof(monkeypatch):
    monkeypatch.delenv('FEPT_NPT', raising=False)
    atoms = Atoms('Pt4',
                  positions=[[0.0, 0.0, 0.0], [3.0, 0.0, 0.0],
                             [0.0, 3.0, 0.0], [0.0, 0.0, 3.0]],
                  cell=[8.0, 8.0, 8.0], pbc=True)
    dyn = eng._make_dynamics(atoms, 300, 1.0)      # no aniso argument
    assert isinstance(dyn, eng.MTKNPT)
    assert eng._LAST_BAROSTAT == 'mtk-9dof'


# ---------- 4. nanoparticle evaporation helpers ------------------------

def test_evaporation_fraction_counts_far_atoms():
    import nanoparticle as npart
    pos = np.zeros((10, 3))
    pos[0] = [20.0, 0.0, 0.0]          # one atom far beyond 1.5*r0
    frac = npart.evaporation_fraction(pos, r0=5.0)
    assert frac == pytest.approx(0.1)


def test_evaporation_fraction_zero_for_bound_cluster():
    import nanoparticle as npart
    rng = np.random.default_rng(0)
    pos = rng.normal(0.0, 1.0, size=(50, 3))     # r_max ~ 3-4 << 1.5*r0
    r0 = npart.initial_radius(pos)
    assert npart.evaporation_fraction(pos, r0) == 0.0


def test_state_from_lindemann():
    import nanoparticle as npart
    assert npart.state_from_lindemann(0.04) == 'solid'
    assert npart.state_from_lindemann(0.12) == 'liquid'
    assert npart.state_from_lindemann(None) is None
