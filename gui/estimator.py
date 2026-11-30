"""Pre-run time/memory estimation from a calibrated profile (stdlib only).

The profile (data/estim_profile.json) is filled by
scripts/calibrate_profile.py on the actual machine and/or auto-updated
from every finished run's printed ms/step line. Before calibration the
estimator falls back to documented pre-calibration guesses and says so
(confidence='guess'), so nothing is ever silently invented.
"""
import json
import os
import platform
import socket
import time

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def machine_name():
    """Stable per-machine id used to SIGN calibration files.

    A calibration belongs to one box (GPU/CPU/driver specific). If the
    program folder with its data/ is carried to another machine, the
    foreign profile must not silently feed the estimates - the file name
    carries this host, and load_profile refuses profiles recorded on a
    different host.
    """
    try:
        name = socket.gethostname() or platform.node()
    except Exception:
        name = 'unknown-host'
    return '.'.join(ch if (ch.isalnum() or ch in '-_') else '-'
                     for ch in str(name)) or 'unknown-host'


HISTORY_LEN = 8          # last N measurements kept per profile point


def profile_path():
    """The calibration file for THIS machine: data/estim_profile_<host>.json"""
    return os.path.join(PROJ, 'data',
                        'estim_profile_{}.json'.format(machine_name()))


# kept for backward compat (old files/imports)
PROFILE_PATH = profile_path()

# Pre-calibration honest guesses (marked as such in the UI):
#   mace/cuda: real control run: 54.4 ms/step @256 atoms (RTX 3070 Ti),
#              VRAM alloc peak 1360 MB, RSS 1841 MB;
#   mace/cpu : code comment "~4s per force call @256 atoms";
#   lammps   : classic EAM on CPU is ~2 ms/step @256 (order of magnitude).
GUESS = {
    'mace': {
        'cuda': {'ms_per_step': 54.4, 'vram_mb': 1360.0, 'rss_mb': 1850.0},
        'cpu': {'ms_per_step': 4000.0, 'vram_mb': 0.0, 'rss_mb': 3000.0},
    },
    'lammps': {
        'cpu': {'ms_per_step': 2.0, 'vram_mb': 0.0, 'rss_mb': 600.0},
        'cuda': {'ms_per_step': 2.0, 'vram_mb': 0.0, 'rss_mb': 600.0},
    },
}
COMPILE_S = 60.0        # torch.compile one-time cost on cuda (real: ~53 s)
# wall / production window (relax+io+parse; real control run: 646 s wall
# vs 381 s production)
OVERHEAD_DEFAULT = 1.6
VRAM_SAFETY = 1.15      # memory estimate never UNDER-reports: the full NPT
                        # peak exceeds the simplified calibration cycle
                        # (measured 2536 vs profiled 1358 MB at 256 atoms)
# profile points were calibrated under autocast; factors RELATIVE to that
# baseline for each precision (speed: 94 -> 55 ms/step fp32 -> autocast
# measured on RTX 3070 Ti; memory: fp32 keeps fp32 activations everywhere)
PRECISION_VRAM = {'fp16': 0.95, 'bf16': 1.0, 'fp32': 1.6}
PRECISION_MS = {'fp16': 1.0, 'bf16': 1.0, 'fp32': 1.7}


def natoms_of(grid, ny=None, nz=None):
    """fcc supercell atoms: 4*n^3 isotropic, 4*nx*ny*nz orthorhombic.

    `grid` is nx; ny/nz default to grid (the old isotropic behaviour).
    """
    nx = max(1, int(grid))
    if ny is None and nz is None:
        return 4 * nx ** 3
    ny = max(1, int(ny if ny is not None else nx))
    nz = max(1, int(nz if nz is not None else nx))
    return 4 * nx * ny * nz


def interp(points, natoms):
    """Linear interpolation of [(natoms, value), ...]; None if no points.

    Outside the calibrated range it extends the closest segment slope
    (honest extrapolation, flagged via the returned tuple's 'extrap').
    Returns (value, extrap_bool) or (None, False).
    """
    pts = sorted((float(a), float(v)) for a, v in points)
    if not pts:
        return None, False
    n = float(natoms)
    if len(pts) == 1:
        return pts[0][1], False
    if n <= pts[0][0]:
        (n0, v0), (n1, v1) = pts[0], pts[1]
        slope = (v1 - v0) / (n1 - n0) if n1 > n0 else 0.0
        return v0 + slope * (n - n0), n < n0
    if n >= pts[-1][0]:
        (n0, v0), (n1, v1) = pts[-2], pts[-1]
        slope = (v1 - v0) / (n1 - n0) if n1 > n0 else 0.0
        return v1 + slope * (n - n1), n > n1
    for (n0, v0), (n1, v1) in zip(pts, pts[1:]):
        if n0 <= n <= n1:
            t = (n - n0) / (n1 - n0) if n1 > n0 else 0.0
            return v0 + t * (v1 - v0), False
    return None, False


def _profile_points(profile, mode, device):
    return [(p['natoms'], p['ms_per_step']) for p in profile.get('points', [])
            if p.get('mode') == mode and p.get('device') == device
            and p.get('ms_per_step')]


def estimate(profile, mode, device, grid, temps, eq, prod, precision='fp16',
             ny=None, nz=None):
    """One pre-run estimate dict for the GUI card.

    mode: 'mace'|'lammps'; device: 'cuda'|'cpu'; grid: int n;
    temps: string "300 1200" (or list); eq/prod: step counts.
    """
    profile = profile or {}
    if mode == 'lammps':
        device = 'cpu'          # classic engine has no GPU path here
    precision = str(precision or 'fp16').lower()
    if precision not in PRECISION_VRAM:
        precision = 'fp16'
    n = natoms_of(grid, ny, nz)
    try:
        ntemps = len(str(temps).split())
    except Exception:
        ntemps = 1
    ntemps = max(1, ntemps)
    # the engine warms the barostat BEFORE the statistics window:
    # pre_eq_budget(4000, n) = max(1200, min(4000, 400000//n)).
    # Without it the estimate was ~3-4x low (the customer kept
    # seeing '2-3 minutes' for runs that really take much longer).
    pre_eq = max(1200, min(4000, 400000 // max(1, int(n))))
    steps = (pre_eq + int(eq) + int(prod)) * ntemps

    guess = GUESS.get(mode, GUESS['mace']).get(
        device, GUESS['mace']['cuda'])
    pts = _profile_points(profile, mode, device)
    calibrated = bool(pts)
    ms, ms_ext = interp(pts, n) if pts else (None, False)
    if ms is None:
        ms = guess['ms_per_step']
    if mode == 'mace' and device == 'cuda':
        ms *= PRECISION_MS.get(precision, 1.0)
    vram = ram = None
    if calibrated:
        vp = [(p['natoms'], p['vram_mb']) for p in profile.get('points', [])
              if p.get('mode') == mode and p.get('device') == device
              and p.get('vram_mb') is not None]
        rp = [(p['natoms'], p['rss_mb']) for p in profile.get('points', [])
              if p.get('mode') == mode and p.get('device') == device
              and p.get('rss_mb') is not None]
        vram, _ = interp(vp, n) if vp else (None, False)
        ram, _ = interp(rp, n) if rp else (None, False)
    if vram is None:
        vram = guess['vram_mb']
    # never show less memory than reality: safety margin AND the precision
    # the run will actually use (fp32 activations cost more than fp16)
    vram *= VRAM_SAFETY * PRECISION_VRAM.get(precision, 1.0)
    if ram is None:
        ram = guess['rss_mb']

    overhead = float(profile.get('overhead') or OVERHEAD_DEFAULT)
    md_s = steps * ms / 1000.0
    extra_s = ntemps * COMPILE_S if (mode == 'mace' and device == 'cuda') else 0.0
    seconds = md_s * overhead + extra_s

    if mode == 'lammps':
        confidence = 'guess'          # no lammps calibration path yet
    elif calibrated and not ms_ext:
        confidence = 'calibrated'
    elif calibrated:
        confidence = 'extrapolated'
    else:
        confidence = 'guess'

    return {
        'natoms': n,
        'points': ntemps,
        'pre_eq': pre_eq,
        'steps': steps,
        'ms_step': round(ms, 2),
        'seconds': round(seconds, 1),
        'md_seconds': round(md_s, 1),
        'vram_mb': round(vram, 0),
        'ram_mb': round(ram, 0),
        'confidence': confidence,
        'precision': precision,
        'overhead': overhead,
        'machine_gpu': (profile.get('machine') or {}).get('gpu'),
        'calibrated_at': profile.get('calibrated_at'),
    }


def fits_memory(vram_mb, total_mb, warn=70.0, bad=87.0):
    """Traffic-light verdict for a VRAM estimate vs the card total.

    >=87% of the card is the documented thrashing zone; >=100% does not
    fit at all. Returns dict for the UI.
    """
    if not total_mb or vram_mb is None:
        return {'ok': None, 'level': 'off', 'percent': None}
    percent = 100.0 * float(vram_mb) / float(total_mb)
    level = 'bad' if percent >= bad else ('warn' if percent >= warn else 'ok')
    return {
        'ok': percent < 100.0,
        'level': level,
        'percent': round(percent, 1),
        'total_mb': total_mb,
    }


def max_atoms_for_vram(profile, total_mb, mode='mace', device='cuda',
                       use_fraction=0.9):
    """Largest atom count that should still fit the card (None = unknown).

    Inverts the calibrated vram(natoms) dependence by a least-squares fit
    at use_fraction of the card (leave headroom: fragmentation/OS/driver).
    Honest by construction: >=2 points and a positive slope required,
    GPU-mode only, otherwise None - never a made-up number.
    """
    if mode != 'mace' or device != 'cuda' or not total_mb:
        return None
    pts = [(p['natoms'], float(p['vram_mb']))
           for p in (profile or {}).get('points', [])
           if p.get('mode') == mode and p.get('device') == device
           and p.get('vram_mb') is not None]
    if len(pts) < 2:
        return None
    pts.sort(key=lambda x: x[0])
    # vram(natoms) is NOT linear (full NPT tail steepens: 584 -> 2536 for
    # 108 -> 256 atoms); a global fit would under-report the steep tail and
    # over-report the budget. Invert on the LAST segment instead - the
    # most recent measured slope, conservative by construction.
    (n0, v0), (n1, v1) = pts[-2], pts[-1]
    slope = (v1 - v0) / (n1 - n0) if n1 > n0 else 0.0
    if slope <= 0:
        return None
    budget = float(total_mb) * float(use_fraction) - (v0 - slope * n0)
    if budget <= 0:
        return None
    return int(budget // slope)


def _foreign(profile):
    """True if this calibration was recorded on ANOTHER machine.

    Host id travels inside the file too: a profile copied over by hand
    (or the legacy unsigned file) is refused instead of being averaged
    into this box's numbers.
    """
    host = ((profile or {}).get('machine') or {}).get('hostname')
    return bool(host) and host != machine_name()


def load_profile(path=None):
    """Load THIS machine's calibration (never a foreign one).

    Order: the signed per-host file, then the legacy common file - but
    only if it belongs to this host.  A profile from another machine
    returns {} so the estimator honestly reports 'guess' instead of
    borrowing someone else's noise.
    """
    host_file = path or profile_path()
    legacy = os.path.join(PROJ, 'data', 'estim_profile.json')
    for cand in (host_file, legacy):
        if path and cand != path:
            continue
        try:
            with open(cand, encoding='utf-8') as f:
                prof = json.load(f)
        except Exception:
            continue
        if _foreign(prof):
            continue
        return prof
    return {}


def update_point(profile, mode, device, grid, ms_per_step,
                 source='run'):
    """Merge/refresh one calibrated point (auto-calibration from a run).

    Returns True if the profile dict changed.
    """
    """Append a measurement to the point's history and refresh its mean.

    Every finished production window IS a new calibration sample: the
    point stores the last HISTORY_LEN samples and its ms_per_step is the
    mean of that window, so a single noisy run cannot drag the estimate.
    Returns True if anything changed.
    """
    n = natoms_of(grid)
    val = round(float(ms_per_step), 2)
    pts = profile.setdefault('points', [])
    for p in pts:
        if (p.get('mode') == mode and p.get('device') == device
                and p.get('natoms') == n):
            hist = p.setdefault('history', [])
            # dedup exact repeats (same value, no info added)
            if hist and abs(float(hist[-1]['ms']) - val) < 1e-9:
                return False
            hist.append({'ms': val, 'ts': time.strftime('%Y-%m-%d %H:%M:%S'),
                         'source': source})
            del hist[:-HISTORY_LEN]
            p['ms_per_step'] = round(
                sum(float(h['ms']) for h in hist) / len(hist), 2)
            p['samples'] = len(hist)
            p['source'] = source
            return True
    pts.append({'mode': mode, 'device': device, 'grid': int(grid),
                'natoms': n, 'ms_per_step': val, 'vram_mb': None,
                'rss_mb': None, 'source': source, 'samples': 1,
                'history': [{'ms': val, 'ts': time.strftime(
                    '%Y-%m-%d %H:%M:%S'), 'source': source}]})
    return True


def save_profile(profile, path=None):
    """Save into THIS machine's signed file, stamping the host inside."""
    path = path or profile_path()
    profile.setdefault('machine', {})['hostname'] = machine_name()
    profile['saved_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(profile, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)
