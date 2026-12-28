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


# ---- wiring: swap-MC must actually REACH the engine -------------------
def _runner_src():
    return io.open(os.path.join(ROOT, 'scripts', 'run_main_mace.py'),
                   encoding='utf-8').read()


def test_worker_branch_passes_mc_knobs():
    """The spawn worker must carry mc_interval/mc_attempts into run_point.

    On GPU grids (workers=2) the knobs were silently dropped before, so
    swap-MC never ran where most production runs actually execute.
    The worker also referenced the module globals `args`/`system` that do
    not exist inside a spawned process -> NameError; they must be plain
    parameters now.
    """
    src = _runner_src()
    i0 = src.index('def _mp_worker(')
    i1 = src.index('\ndef ', i0)
    body = src[i0:i1]
    assert 'mc_interval=mc_interval' in body, 'mc knobs not passed to run_point'
    assert 'mc_attempts=mc_attempts' in body
    assert 'getattr(args,' not in body, 'worker reads module-global args (NameError)'
    assert 'system=system' in body
    # spawn site must forward the CLI values
    j = src.index('target=_mp_worker')
    window = src[j:j + 1200]
    assert 'mc_every' in window, 'spawn args do not forward --mc-every'
    assert 'mc_attempts' in window


def test_mc_sweep_runs_on_its_own_interval():
    """Sweeps fire every mc_every MD steps, not once per thermo sample.

    The old bucket logic lived inside collect(), which is attached at
    thermo_interval: with mc_every < interval several buckets collapsed
    into ONE sweep and the rearrangement crawled.
    """
    src = _runner_src()
    assert 'dyn_md.attach(_mc_sweep' in src, 'no dedicated MC attach'
    assert '_bucket' not in src, 'bucket-in-collect throttling is back'


def test_mc_attempts_auto_rule():
    """mc_attempts=0 -> one trial move per atom (textbook MC sweep)."""
    assert op.mc_attempts_eff(0, 256) == 256
    assert op.mc_attempts_eff(None, 32) == 32
    assert op.mc_attempts_eff(-5, 32) == 32
    assert op.mc_attempts_eff(10, 256) == 10
    assert op.mc_attempts_eff('17', 64) == 17


def test_gui_mc_attempts_defaults_to_auto():
    srv = io.open(os.path.join(ROOT, 'gui', 'server.py'),
                  encoding='utf-8').read()
    assert "'mc_attempts': 0" in srv, 'FORM default must be 0 (auto)'
    mcp = io.open(os.path.join(ROOT, 'gui', 'mcp_server.py'),
                  encoding='utf-8').read()
    import re
    m = re.search(r"'mc_attempts': \{'type': 'integer', 'minimum': (\d+)",
                  mcp)
    assert m and m.group(1) == '0', 'mcp mc_attempts must allow 0 (auto)'
    assert re.search(r"'mc_attempts': \{[^}]*'default': 0", mcp, re.S), \
        'mcp mc_attempts default must be 0 (auto)'
    html = io.open(os.path.join(ROOT, 'gui', 'static', 'index.html'),
                   encoding='utf-8').read()
    assert 'id="mc_attempts" type="number" min="0"' in html, \
        'GUI input must accept 0 = auto'


def test_mc_every_defaults_on():
    """Rearrangement must be ON by default (v2.5.4, user rule).

    Atoms frozen in place with no exchange channel are unphysical.
    The 900 K proof run with mc_every=0 produced a flat S=0.0781
    (random A1 baseline) and mc_acc=null: pure MD orders nothing.
    0 stays the explicit opt-out for pure-MSD/D validation runs.
    """
    srv = io.open(os.path.join(ROOT, 'gui', 'server.py'),
                  encoding='utf-8').read()
    assert "'mc_every': 10" in srv, 'FORM default must be 10 (reorder on)'
    mcp = io.open(os.path.join(ROOT, 'gui', 'mcp_server.py'),
                  encoding='utf-8').read()
    import re
    ms = re.findall(r"'mc_every': \{'type': 'integer', 'minimum': 0, "
                    r"'default': (\d+)", mcp)
    assert len(ms) >= 2 and all(d == '10' for d in ms), \
        'both mcp schemas must default mc_every to 10 (on): %r' % (ms,)
    html = io.open(os.path.join(ROOT, 'gui', 'static', 'index.html'),
                   encoding='utf-8').read()
    m = re.search(r'id="mc_every"[^>]*value="(\d+)"', html)
    assert m and m.group(1) == '10', 'GUI input default must be 10 (on)'
    src = _runner_src()
    m = re.search(r"--mc-every', type=int, default=(\d+)", src)
    assert m and m.group(1) == '10', 'CLI --mc-every default must be 10'


def test_mc_sweep_telemetry_and_settle_liveness():
    """mc_every=1 must never look frozen (the 4 h 'hang' of 28 Dec).

    With mc_every=1 every MD step costs a full 256-attempt sweep
    (~256 energy evals, ~+4 s/step on the RTX 3070 Ti), and the
    barostat settle gate after eq can add up to 2000 more steps.
    The engine used to stay silent between thermo rows (100 steps),
    so a slow point looked like a dead process. Now it prints:
    per-sweep timing with an s/step cost projection, a window
    s/step + GPU-memory watchdog on [order] lines, and progress
    inside the settle gate.
    """
    src = _runner_src()
    assert '[mc] step=' in src, 'no per-sweep telemetry line'
    assert 'ms/att' in src, 'no per-attempt cost in the telemetry'
    assert 'win=' in src, 'no window s/step watchdog'
    assert 'max_memory_allocated' in src, 'no GPU-memory watchdog'
    assert '[eq] settle' in src, 'silent barostat settle gate'
