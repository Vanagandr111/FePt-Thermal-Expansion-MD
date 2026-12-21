"""Phase-1 physics guards (TDD: written before the implementation).

1. Box-vs-cutoff refusal: a box shorter than 2*r_max biases a(T) by the
   cell size (atoms feel their own periodic images) -> hard stop unless
   FEPT_ALLOW_SMALL_BOX=1.
2. Real NPT ensembles: aniso must use MTK 9 DoF (not AnisoBerendsen);
   Berendsen everywhere is an explicit opt-out, never the default.
"""
import pytest
from ase import Atoms

import run_main_mace as eng


def _atoms():
    return Atoms('Pt4',
                 positions=[[0.0, 0.0, 0.0], [3.0, 0.0, 0.0],
                            [0.0, 3.0, 0.0], [0.0, 0.0, 3.0]],
                 cell=[8.0, 8.0, 8.0], pbc=True)


# ---------- 1. box >= 2*r_max is mandatory ----------------------------

def test_guard_refuses_box_below_two_rc():
    with pytest.raises(ValueError, match='r_max'):
        eng.cell_cutoff_guard(7.84, 5.0)   # grid=2, MACE rc=5.0 A


def test_guard_env_override_runs_with_warning(capsys, monkeypatch):
    monkeypatch.setenv('FEPT_ALLOW_SMALL_BOX', '1')
    eng.cell_cutoff_guard(7.84, 5.0)       # must not raise
    assert 'WARNING' in capsys.readouterr().out


def test_guard_passes_ok_box_and_unknown_cutoff():
    eng.cell_cutoff_guard(15.68, 5.0)      # grid=4, box > 2*rc
    eng.cell_cutoff_guard(7.84, 0.0)       # cutoff unknown -> no opinion


# ---------- 2. ensembles ---------------------------------------------

@pytest.mark.skipif(eng._NPT_MODE != 'nhc', reason='needs ASE >= 3.29')
def test_aniso_default_is_mtk_9dof(monkeypatch):
    monkeypatch.delenv('FEPT_NPT', raising=False)
    dyn = eng._make_dynamics(_atoms(), 300, 1.0, aniso=True)
    assert isinstance(dyn, eng.MTKNPT)


def test_aniso_berendsen_is_explicit_opt_out(monkeypatch):
    monkeypatch.setenv('FEPT_NPT', 'berendsen')
    dyn = eng._make_dynamics(_atoms(), 300, 1.0, aniso=True)
    assert type(dyn).__name__ == 'Langevin'
    names = [type(f).__name__ for f, *_ in dyn.observers]
    assert 'AnisoBerendsen' in names


@pytest.mark.skipif(eng._NPT_MODE != 'nhc', reason='needs ASE >= 3.29')
def test_isotropic_default_still_mtk(monkeypatch):
    monkeypatch.delenv('FEPT_NPT', raising=False)
    dyn = eng._make_dynamics(_atoms(), 300, 1.0, aniso=False)
    assert isinstance(dyn, eng.IsotropicMTKNPT)


# ---------- 3. run_point integration ---------------------------------

class _FakeRmaxCalc:
    """_model_r_max reads calc.r_max directly; no methods needed --
    the guard must fire BEFORE any force call."""
    r_max = 5.0


def test_run_point_refuses_small_box(tmp_path, monkeypatch):
    import lmp_helper as lmp
    monkeypatch.setattr(lmp, 'DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setattr(lmp, 'PROJDIR', str(tmp_path))
    monkeypatch.delenv('FEPT_ALLOW_SMALL_BOX', raising=False)
    with pytest.raises(ValueError, match='r_max'):
        eng.run_point(_FakeRmaxCalc(), 0.5, 300,
                      eq_steps=1, prod_steps=1, thermo_interval=1,
                      grid=2, prepare=True)
