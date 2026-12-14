# -*- coding: utf-8 -*-
"""write_cte_full — фиксы из проверки physverify (github.com/rcgiri-physics):

1. CTE_300_1200 — хорда строго 300 K -> 1200 K, а не весь диапазон.
   Аналитическая кривая a(T) = 3.85 [1 + 8e-6 (T-300) + 2e-9 (T-300)^2]:
   хорда 300->1200 = 9.8e-6 K^-1, хорда 300->1800 = 1.1e-5 K^-1.
2. c_over_a_lo / c_over_a_hi привязаны к температуре, а не к порядку
   перечисления temps (обратный порядок не переворачивает подписи).
"""
import csv
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                '..', 'scripts'))
import run_main_mace as eng  # noqa: E402

TEMPS = [300, 600, 900, 1200, 1500, 1800]
X_PT = 0.5


def a_of_t(t):
    """Тестовая кривая из отчёта physverify (Å)."""
    x = t - 300
    return 3.85 * (1 + 8e-6 * x + 2e-9 * x * x)


def _parsed(with_ratio=False):
    out = {}
    for t in TEMPS:
        rec = {'a_mean': a_of_t(t), 'barostat': 'iso'}
        if with_ratio:
            # строго растёт с T: lo(300) = 1.000, hi(1800) = 1.150
            rec['c_over_a'] = 1.0 + (t - 300) * 1e-4
        out[(X_PT, t)] = rec
    return out


def _write(tmp_path, parsed, temps):
    out = str(tmp_path)
    eng.write_cte_full(parsed, [X_PT], temps, out)
    path = os.path.join(out, 'cte_report.csv')
    with open(path, newline='') as f:
        rows = list(csv.DictReader(f, delimiter=';'))
    assert rows, 'cte_report.csv пуст'
    return rows[0]


def test_cte_300_1200_is_strict_300_to_1200_chord(tmp_path):
    row = _write(tmp_path, _parsed(), TEMPS)
    cte_300_1200 = float(row['CTE_300_1200'])
    chordal = float(row['CTE_chordal'])
    # хорда 300->1200: 9.8e-6, а не вся сетка
    assert abs(cte_300_1200 - 9.8e-6) < 1e-9, cte_300_1200
    # хорда 300->1800 (весь диапазон): 1.1e-5
    assert abs(chordal - 1.1e-5) < 1e-9, chordal
    # раньше обе колонки были 1.1e-5 — теперь различаются
    assert cte_300_1200 != chordal


def test_c_over_a_lo_hi_follow_temperature_not_list_order(tmp_path):
    ratio = _parsed(with_ratio=True)
    lo_expected, hi_expected = 1.0 + 0 * 1e-4, 1.0 + (1800 - 300) * 1e-4

    row = _write(tmp_path, ratio, TEMPS)
    assert abs(float(row['c_over_a_lo']) - lo_expected) < 1e-9
    assert abs(float(row['c_over_a_hi']) - hi_expected) < 1e-9

    # обратный порядок температур — lo/hi НЕ должны перевернуться
    row_rev = _write(tmp_path, ratio, list(reversed(TEMPS)))
    assert abs(float(row_rev['c_over_a_lo']) - lo_expected) < 1e-9
    assert abs(float(row_rev['c_over_a_hi']) - hi_expected) < 1e-9


def test_cte_300_1200_is_empty_without_anchor_points(tmp_path):
    parsed = _parsed()
    parsed.pop((X_PT, 300))          # сетка без 300 K
    row = _write(tmp_path, parsed, [600, 900, 1200, 1500, 1800])
    # пусто (не хорда всего диапазона!)
    assert row['CTE_300_1200'] == '', repr(row['CTE_300_1200'])
    # CTE_chordal при этом остаётся — это его работа
    assert float(row['CTE_chordal']) > 0
