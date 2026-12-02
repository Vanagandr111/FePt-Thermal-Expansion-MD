# -*- coding: utf-8 -*-
"""Cuboctahedron geometry check: eight corners cut, edges and centre kept."""
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, 'scripts'))

from gen_structure import generate_structure  # noqa: E402

out = os.path.join(tempfile.gettempdir(), 'cubocta_test.lmp')
if os.path.exists(out):
    os.remove(out)

# 4x4x4 cube: 256 atoms, cut 0.5 * min side -> regular cuboctahedron
generate_structure(4, 4, 4, 0.5, out, cubocta=0.5)
lines = open(out).read().splitlines()
n = None
for ln in lines:
    if ln.strip().endswith('atoms') and not ln.strip().endswith('atom types'):
        n = int(ln.split()[0])
        break
assert n, 'atom count line not found'
print('atoms kept:', n, 'of 256')

# parse box + atom coordinates (LAMMPS data: atoms section)
xs = ys = zs = None
coords = []
in_atoms = False
for ln in lines:
    if ln.strip() == 'Atoms':
        in_atoms = True
    elif ln.endswith('xlo xhi'):
        xs = float(ln.split()[1])
    elif ln.endswith('ylo yhi'):
        ys = float(ln.split()[1])
    elif ln.endswith('zlo zhi'):
        zs = float(ln.split()[1])
    elif in_atoms and ln.strip() and ln[0].isdigit():
        p = ln.split()
        if len(p) >= 5:
            coords.append((float(p[2]), float(p[3]), float(p[4])))

print('box: %.3f x %.3f x %.3f' % (xs, ys, zs))
assert n == len(coords), (n, len(coords))
s = 0.5 * min(xs, ys, zs)

# 1) no atom inside any of the eight corner pyramids
bad = [c for c in coords
       if min(c[0], xs - c[0]) + min(c[1], ys - c[1]) + min(c[2], zs - c[2])
       < s - 1e-9]
print('atoms left in corners:', len(bad))
assert not bad, bad[:3]

# 2) the centre survives (the solid is not hollowed out)
mid = (xs / 2, ys / 2, zs / 2)
d = min(((c[0] - mid[0]) ** 2 + (c[1] - mid[1]) ** 2 + (c[2] - mid[2]) ** 2)
        for c in coords)
print('closest atom to centre: %.3f A' % d ** 0.5)
assert d ** 0.5 < 1.5

# 3) an atom on each face centre survives (faces are not cut)
fc = min(((c[0] - xs / 2) ** 2 + (c[1] - ys / 2) ** 2 + (c[2] - 0.0) ** 2)
         for c in coords)
print('closest atom to bottom-face centre: %.3f A' % fc ** 0.5)
assert fc ** 0.5 < 1.6

# 4) an atom near a mid-edge survives (edges are not cut)
me = min(((c[0] - xs / 2) ** 2 + (c[1] - 0.0) ** 2 + (c[2] - 0.0) ** 2)
         for c in coords)
print('closest atom to bottom mid-edge: %.3f A' % me ** 0.5)
assert me ** 0.5 < 1.6

# 5) cutting removes about 1/6 of the cube (5/6 volume rule)
removed = 256 - n
print('removed: %d (%.1f%%)' % (removed, 100.0 * removed / 256))
assert 20 <= removed <= 60, removed

# 6) octagon and cuboctahedron never share a cache file
generate_structure(4, 4, 4, 0.5, out, chamfer=0.2929)
n_octa = None
for ln in open(out).read().splitlines():
    if ln.strip().endswith('atoms') and not ln.strip().endswith('atom types'):
        n_octa = int(ln.split()[0])
        break
print('octagon keeps:', n_octa, '| cuboctahedron keeps:', n)
assert n_octa != n

os.remove(out)
print('CUBOCTA OK')
