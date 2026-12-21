"""Phase-3 diffusion (TDD): Einstein MSD per species + Arrhenius fit.

Written before diffusion_coefficients/arrhenius_fit existed (RED run).
"""
import numpy as np
import pytest

import run_main_mace as eng


def _synthetic(D_list, t_ps, axis=0):
    """Trajectory whose per-atom MSD is exactly 6*D_i*t along `axis`.

    Each atom sits at r0 + e*sqrt(6*D_i*t): MSD_i(t) = 6*D_i*t, so the
    Einstein slope recovers D_i without any fit error.
    """
    t = np.asarray(t_ps, float)
    pos = np.zeros((t.size, len(D_list), 3))
    for i, d in enumerate(D_list):
        pos[:, i, axis] = np.sqrt(6.0 * d * t)
    return pos


def test_diffusion_recovers_exact_d_per_species():
    t = np.linspace(0.0, 1.0, 11)              # ps
    species = ['Fe', 'Fe', 'Pt']
    out = eng.diffusion_coefficients(t, _synthetic([1e-3, 1e-3, 4e-3], t),
                                     species)
    assert out['Fe'] == pytest.approx(1e-3, rel=1e-9)
    assert out['Pt'] == pytest.approx(4e-3, rel=1e-9)


def test_diffusion_too_few_samples_returns_none():
    t = np.array([0.0, 0.1])
    out = eng.diffusion_coefficients(t, np.zeros((2, 2, 3)),
                                     ['Fe', 'Pt'])
    assert out['Fe'] is None and out['Pt'] is None


def test_diffusion_static_lattice_is_zero():
    t = np.linspace(0.0, 1.0, 5)
    out = eng.diffusion_coefficients(t, np.zeros((5, 4, 3)),
                                     ['Fe', 'Pt', 'Fe', 'Pt'])
    assert out['Fe'] == pytest.approx(0.0, abs=1e-15)
    assert out['Pt'] == pytest.approx(0.0, abs=1e-15)


def test_diffusion_negative_fit_slope_clamped_to_zero():
    # MSD peaks early then decays (the atom came back): the linear fit
    # slope is negative -> D must clamp to 0, never report < 0
    t = np.linspace(0.0, 1.0, 11)
    d2 = np.array([0, .5, 1, .6, .3, .15, .08, .04, .02, .01, .005])
    pos = np.zeros((11, 1, 3))
    pos[:, 0, 0] = np.sqrt(d2)                  # MSD(t) = d2(t)
    out = eng.diffusion_coefficients(t, pos, ['Fe'])
    assert out['Fe'] == 0.0


def test_arrhenius_fit_recovers_ea():
    kB = eng.units.kB                           # eV/K
    Ea_true, D0 = 0.65, 1.0e-3
    temps = np.array([300.0, 500.0, 700.0, 900.0])
    D = D0 * np.exp(-Ea_true / (kB * temps))
    Ea, lnD0 = eng.arrhenius_fit(temps, D)
    assert Ea == pytest.approx(Ea_true, rel=1e-9)
    assert lnD0 == pytest.approx(np.log(D0), abs=1e-9)


def test_arrhenius_fit_requires_two_usable_points():
    assert eng.arrhenius_fit(np.array([300.0]), np.array([1e-9])) == \
        (None, None)
    # zero/negative D entries are unusable for ln
    assert eng.arrhenius_fit(np.array([300.0, 400.0]),
                             np.array([0.0, 1e-9])) == (None, None)
