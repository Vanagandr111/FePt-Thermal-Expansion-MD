# -*- coding: utf-8 -*-
"""Legacy LAMMPS engine must dump a per-step trajectory for OVITO.

write_input() generates the input script; this test pins the dump
contract: one snapshot per MD step, atom IDs (OVITO tracks atoms
consistently only with IDs), element names via dump_modify, box-aware
scaled coordinates, output file next to the run results.
"""
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ROOT, 'scripts'))

import lmp_helper as lmp  # noqa: E402


def _input_text(tmp_path, pair_style_type='meam',
                pot_line='pair_coeff * * library.meam Fe Pt PtFe.meam Fe Pt',
                monkeypatch=None, single_run=False):
    # PROJDIR is on the project drive; pytest tmp_path lives on another
    # mount -> relpath() would raise. Point PROJDIR at tmp_path so the
    # test is drive-independent and paths stay relative (as in prod).
    if monkeypatch is not None:
        monkeypatch.setattr(lmp, 'PROJDIR', str(tmp_path))
    datafile = str(tmp_path / 'data.fept.lmp')
    out = str(tmp_path / 'out')
    infile = lmp.write_input(datafile, 0.5, 300.0, out, pot_line,
                             100, 200, pair_style_type=pair_style_type,
                             single_run=single_run)
    with open(infile, encoding='utf-8') as f:
        return f.read()


def test_write_input_dumps_every_step(tmp_path, monkeypatch):
    text = _input_text(tmp_path, monkeypatch=monkeypatch)
    # one dump snapshot per MD step, native LAMMPS format (OVITO reads
    # .lammpstrj natively: box bounds + atom IDs)
    m = re.search(r'dump\s+1\s+all\s+custom\s+1\s+(\S*traj_\S+\.lammpstrj)\s+'
                  r'id\s+type\s+element\s+x\s+y\s+z', text)
    assert m, 'per-step dump command missing:\n' + text
    assert 'dump_modify' in text and 'element Fe Pt' in text
    # dump must be defined BEFORE the first run so every step is captured
    assert text.index('dump ') < text.index('run ')


def test_dump_filename_is_ascii_per_point(tmp_path, monkeypatch):
    text = _input_text(tmp_path, monkeypatch=monkeypatch)
    m = re.search(r'traj_([0-9.]+)_([0-9]+)\.lammpstrj', text)
    assert m, 'traj_<comp>_<T>.lammpstrj not found'
    assert m.group(1) == '0.50' and m.group(2) == '300'
    # relative path (LAMMPS runs with cwd=PROJDIR, same as the data file)
    assert not re.search(r'dump\s+1\s+all\s+custom\s+1\s+[A-Za-z]:', text)


def test_dump_present_in_both_run_shapes(tmp_path, monkeypatch):
    # eq + prod = two `run` commands, but exactly ONE dump definition
    # (it spans both phases in a single file)
    text = _input_text(tmp_path, monkeypatch=monkeypatch)
    assert len(re.findall(r'dump\s+1\s+all\s+custom', text)) == 1
    assert len(re.findall(r'^run\s', text, re.M)) == 2
    # merged single_run shape also keeps one dump before its single run
    text1 = _input_text(tmp_path, monkeypatch=monkeypatch, single_run=True)
    assert len(re.findall(r'dump\s+1\s+all\s+custom', text1)) == 1
    assert text1.index('dump ') < text1.index('run ')
