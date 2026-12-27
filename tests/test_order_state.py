# -*- coding: utf-8 -*-
"""A1 <-> L10 chemical ordering: labels, summary, CSV, GUI knobs.

The physics guard for v2.6: S (Bragg-Williams) is measured on every
thermo sample; these tests pin the A1/transition/L10 verdict, its
aggregation over the production window, the all_results columns and
the GUI knobs that switch the swap-MC rearrangement on.
"""
import io
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))

import gen_structure as gs          # noqa: E402
import lmp_helper as lmp            # noqa: E402
import lmpdata                      # noqa: E402
import order_params as op           # noqa: E402


def test_order_label_thresholds():
    assert op.order_label(1.0) == 'L10'
    assert op.order_label(0.7) == 'L10'
    assert op.order_label(0.69) == 'transition'
    assert op.order_label(0.5) == 'transition'
    assert op.order_label(0.3) == 'A1'
    assert op.order_label(0.0) == 'A1'
    assert op.order_label(float('nan')) == 'n/a'
    assert op.order_label(None) == 'n/a'
    assert op.order_label(1.0, ordered='L12') == 'L12'
    assert op.order_label(0.05, ordered='L12') == 'A1'


def test_order_label_on_real_cells(tmp_path):
    out = str(tmp_path / 'l10.lmp')
    gs.generate_structure(3, 3, 3, 0.5, out, kind='l10', system='fept')
    a = lmpdata.read_lammps_data(out)
    sc = a.get_scaled_positions(wrap=True)
    s = op.long_range_order(a, 'l10', 0.5, sc, 3, 3, 3)
    assert s > 0.9, s
    assert op.order_label(s) == 'L10'

    out2 = str(tmp_path / 'a1.lmp')
    gs.generate_structure(3, 3, 3, 0.5, out2, kind='a1', system='fept')
    b = lmpdata.read_lammps_data(out2)
    sc2 = b.get_scaled_positions(wrap=True)
    s2 = op.long_range_order(b, 'l10', 0.5, sc2, 3, 3, 3)
    assert s2 < 0.3, s2
    assert op.order_label(s2) == 'A1'


def test_order_summary_aggregates_production_rows():
    rows = [{'S': None}, {'S': 0.91}, {'S': 0.93}]
    out = op.order_summary(rows)
    assert out['S_med'] == pytest.approx(0.92)
    assert out['S_end'] == pytest.approx(0.93)
    assert out['order_state'] == 'L10'

    empty = op.order_summary([])
    assert empty['S_med'] is None
    assert empty['order_state'] == 'n/a'

    none_rows = op.order_summary([{'S': None}])
    assert none_rows['S_med'] is None
    assert none_rows['order_state'] == 'n/a'


def test_all_results_csv_has_order_columns(tmp_path):
    parsed = {(0.5, 300): {
        'a_mean': 3.9, 'a_std': 0.01, 'drift': 0.0, 'n_points': 10,
        'mean_press': 0.0, 'std_press': 1.0, 'runtime': 5,
        'S_med': 0.91, 'S_end': 0.93, 'order_state': 'L10',
        'state': 'solid'}}
    lmp.write_csv(parsed, [0.5], [300], str(tmp_path), seed=1)
    path = os.path.join(str(tmp_path), 'all_results.csv')
    txt = io.open(path, encoding='utf-8').read()
    head = txt.splitlines()[0].split(';')
    assert 'S_med' in head, head
    assert 'S_end' in head
    assert 'order_state' in head
    row = txt.splitlines()[1].split(';')
    assert row[head.index('order_state')] == 'L10'
    assert row[head.index('S_med')] == '0.9100'


def test_gui_exposes_mc_knobs():
    srv = io.open(os.path.join(ROOT, 'gui', 'server.py'),
                  encoding='utf-8').read()
    assert "'mc_every'" in srv
    assert "'mc_attempts'" in srv
    mcp = io.open(os.path.join(ROOT, 'gui', 'mcp_server.py'),
                  encoding='utf-8').read()
    assert 'mc_every' in mcp
    assert 'mc_attempts' in mcp
    html = io.open(os.path.join(ROOT, 'gui', 'static', 'index.html'),
                   encoding='utf-8').read()
    assert 'mc_every' in html
