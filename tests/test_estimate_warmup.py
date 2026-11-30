# -*- coding: utf-8 -*-
"""Estimate must count the warm-up (pre-eq): the customer's 'always
2-3 minutes' came from a formula that ignored 4000 warm-up steps."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), 'gui'))

import estimator  # noqa: E402


def test_estimate_counts_warmup_steps():
    # 256-atom cell, one temperature: warm-up = 400000//256 = 1562 steps
    e = estimator.estimate({}, 'mace', 'cuda', 4, '300', 500, 1000)
    assert e['pre_eq'] == 1562, e['pre_eq']
    assert e['steps'] == (1562 + 500 + 1000), e['steps']


def test_estimate_warmup_floor_for_small_cells():
    # 32-atom cell: the budget caps at 4000 warm-up steps
    e = estimator.estimate({}, 'mace', 'cuda', 2, '300 900', 200, 400)
    assert e['pre_eq'] == 4000, e['pre_eq']
    # two temperatures -> the whole point budget is counted twice
    assert e['steps'] == (4000 + 200 + 400) * 2, e['steps']
    # and the warm-up alone must already dwarf eq+prod (the old bug:
    # estimates sat at 2-3 minutes while runs took much longer)
    assert e['steps'] > 4 * (200 + 400) * 2
