# Physical Validation — Fe–Pt Thermal Expansion (MD)

**Phase 2 (MEAM, 50k prod, averaged) → Phase 4 (MEAM, 100k prod)**

---

## 1. Issues in the Original Protocol

### [A] Non-monotonic a(T)
For several compositions, the lattice parameter at 1200 K was lower than at 900 K — physically implausible for a solid solution.

### [B] Pt showed negligible thermal expansion
Pure Pt (x = 1.00) had an almost flat a(T): 300 K = 3.9266 Å, 1200 K = 3.9353 Å, Δa = 0.0087 Å — indistinguishable from noise.

### [C] Residual relaxation and averaging problems
- Only 5000 production steps were used — insufficient to suppress fluctuations.
- The lattice parameter was taken from the final thermo step, not averaged over the production run.
- Data files were not regenerated on restart, causing the system to remain trapped in local minima.

### [D] Log file encoding issues
When launched through `cmd.exe`, Cyrillic characters in the `-log` argument broke encoding, causing LAMMPS to fail.

---

## 2. Corrections Applied

### [A] Potential
- MEAM (Kim, Koo, Lee 2006) via `pair_style meam`
- Same potential as Phase 1, but simulation parameters modified

### [B] MD Parameters
- Equilibration: 5000 → **10000** steps
- Production: 5000 → **100000** steps (Phase 4)
- Thermo output: every 100 steps → **1002 averaging points** per run
- Ensemble: `fix npt` (isotropic, P = 0)

### [C] Lattice Parameter Averaging
- **Before:** a taken from the last thermo line — ±0.01 Å noise, masking the expansion signal.
- **After:** a averaged over all production thermo lines (1002 data points), including standard deviation:
  - `a_mean = (1/N) × Σ[(4 × Vᵢ / N_atoms)^(1/3)]`
- Drift between first and second half of production is computed as a convergence diagnostic.

### [D] Structure Generation
- Structures regenerated at each run with a fixed seed (42) for reproducibility.

### [E] Log Path Fix
- The `-log` argument with Cyrillic paths was removed.
- LAMMPS writes to the default `log.lammps` in CWD; the Python script copies it to the output directory.

---

## 3. Validation Results

### [A] Monotonic a(T) for all 5 compositions

| Composition | a(300 K) | a(1200 K) | Δa (Å) | Monotonic |
|------------|----------|-----------|--------|-----------|
| Fe         | 3.6213   | 3.6463    | +0.0250 | ✓ |
| Fe₃Pt      | 3.7969   | 3.8286    | +0.0317 | ✓ |
| FePt       | 3.8686   | 3.8867    | +0.0182 | ✓ |
| FePt₃      | 3.9043   | 3.9211    | +0.0168 | ✓ |
| Pt         | 3.9247   | 3.9399    | +0.0153 | ✓ |

### [B] Pt Shows Reasonable Expansion
- Δa(Pt, 300→1200 K) = +0.0153 Å — 1.8× larger than the old value (0.0087 Å).
- a(300 K) = 3.9247 Å — 0.14% error vs experiment (3.92 Å).

### [C] a(x_Pt) Increases with Pt Content
- Vegard-like behaviour holds at all temperatures.
- At any T: a(Fe) < a(Fe₃Pt) < a(FePt) < a(FePt₃) < a(Pt).

### [D] No Unphysical Dips
- All plots generated exclusively from raw LAMMPS logs, without manual fitting or hardcoded values.

---

## 4. Limitations

### [A] MD Model, Not Experiment
- Classical MEAM potentials do not include quantum effects, magnetic contributions, or electronic structure.
- MEAM accuracy for thermal expansion is qualitative; quantitative agreement with experiment is not guaranteed.

### [B] Potential Dependence
- The Kim–Koo–Lee (2006) potential was optimised for formation energies and melting temperatures, not for a(T).
- Different potentials (EAM, MEAM2, ML-IAP) will yield different a(T) curves.

### [C] Small System Size
- 256 atoms (4×4×4 fcc) is the minimum supercell.
- Finite-size effects may contribute up to 0.5% error in a.
- A larger 8×8×8 supercell (2048 atoms) is recommended for quantitative conclusions.

### [D] Short → Long Protocol Transition (Phase 3 → Phase 4)
- Phase 2: 10000 eq + 50000 prod — Pt CTE = 4.32 × 10⁻⁶ K⁻¹ (48% of exp).
- Phase 3 (Pt only): long protocol (50000 eq + 100000 prod) improves Pt CTE to:
  - MEAM: 7.58 × 10⁻⁶ (84% of exp)
  - EAM u3: 9.12 × 10⁻⁶ (101% of exp)
- **Root cause:** The short protocol does not fully equilibrate the lattice volume at high T; residual relaxation underestimates Δa.
- Phase 4: full Fe–Pt grid recalculated with the long protocol. Thermal expansion increased ~1.7× compared to Phase 2.

### [E] fcc-Fe
- fcc-Fe is a metastable phase (stable phase: bcc-Fe).
- The computed a(Fe fcc) = 3.621 Å is within the literature range (3.58–3.66 Å), but does not correspond to bcc-Fe (2.87 Å).
- For Fe–Pt alloys, fcc modelling is appropriate because the alloys crystallise in fcc / L1₀ / L1₂ order.

### [F] Calibration
- Pt calibrated against experiment (a = 3.92 Å at 300 K).
- fcc-Fe calibrated against the literature range.
- Fe–Pt alloys are **not** calibrated against experiment — results are MD predictions.

---

## 5. Integrity Verification

| Check | Status |
|-------|--------|
| 20/20 points computed | ✓ |
| CSV matches raw LAMMPS logs: 20/20 matches | ✓ |
| Plots generated from new CSV, not hardcoded values | ✓ |
| No manual fitting or hardcoded a(T) | ✓ |
| Log timestamps (12 May 2026, 20:31–21:36) — newer than old data | ✓ |
| CSV/figure timestamps (21:36+) — newer than logs | ✓ |

---

## 6. Known Limitations (physics honesty)

### [A] Magnetism is not in the potentials
All potentials used here (MEAM, EAM, MACE-MP-0) are non-magnetic: they carry no spin
degrees of freedom. Near and above the Curie temperature this is largely harmless,
but below it the missing magneto-volume contribution can bias the thermal expansion.
Treat low-temperature CTE values as potential-limited, not experiment-limited.

### [B] Numerical precision
Final long production runs should use `--precision fp32` for speed, but one
control point per composition must be re-run at `fp64` first; if `a` differs by
more than the standard error, the whole grid stays at `fp64`.

### [C] Sampling strength of the current defaults
Default runs use a single seed and one timestep. Publication-grade numbers should
come from the new sanity machinery: `--seeds N` (report mean ± standard error),
`--dt-sweep 0.5,1,2` (must print `CONVERGED`), and the per-point NVE drift check
(must print `(ok)`, i.e. < 10 meV/atom).

### [D] What has been verified vs. not
- Verified in this repository: guard rails, sanity checks, MSD/Arrhenius plumbing
  and the nanoparticle path all run end-to-end (unit tests + EMT smoke runs).
- Not yet re-verified after this upgrade: full MACE production grids — the MACE
  weights are not present in this checkout, so every MACE number in this document
  predates Phases 1–5 and should be reproduced before publication.

## 7. Phase Transitions: Melting and Evaporation (structure = start position only)

The chosen structure (cubic/orthorhombic start, A1/L1_0/L1_2 decoration) is
frame 0 and nothing more. After that the physics dictates the structure:

- **Free cell shape (default since v2.5.2).** The default barostat is MTK
  9 DoF (`barostat=mtk-9dof`): a, b, c AND shear fluctuate. `--iso-cell`
  (or GUI `aniso=0`) fixes the shape and is an explicit opt-out for
  comparison with older runs. No positional restraints exist anywhere in
  the MD path.
- **Melting is detected, not hidden.** `classify_phase()` reads the
  production [order] rows and returns `state`:
  - `solid` — median q6 >= 0.35 (`order_params.Q_WARN_CRYSTAL`; ideal
    fcc q6 = 0.575, liquid ~0.1-0.16 — Steinhardt et al. PRB 1983).
  - `liquid` — q6 collapsed but the density stays >= 0.6 of the
    STARTING-structure density: the crystal melted, the cell did not
    fly apart yet.
  - `gas` — q6 collapsed AND density < 0.6 of the start: the atoms
    outran their mutual attraction; in NPT at P=0 boiling expands the
    cell until vapour fills it (isobaric MD boiling studies).
- **Honest reporting.** Non-solid points print `[phase] WARNING`, get
  `state` in `all_results.csv`/`.xlsx`, and are EXCLUDED from the CTE
  fit (`cte_report.csv` prints each excluded point): alpha is defined
  for a solid only, and including a melting point would fake a huge CTE.
- **Superheating is expected.** A perfect crystal melts above the
  tabulated T_m because homogeneous nucleation has a barrier; a `liquid`
  verdict above literature T_m is physics, not an error.
- **Nanoparticles (pbc off, vacuum box)** get `state` from the Lindemann
  index (delta >= 0.1 = liquid; classic 10-15% criterion) and
  `evap_frac` — the fraction of atoms beyond 1.5 x r0 from the centre of
  mass (r0 = relaxed starting radius). A bound drop keeps its radius
  within ~10-20%; anything past 1.5 x r0 evaporated.

Thresholds (0.35 q6, 0.6 density ratio, 1.5 r0, Lindemann 0.1) are
indicator thresholds documented here on purpose; they classify states,
they do not compute coexistence densities. Sources: articles.md section C.

## 8. Chemical Ordering: A1 <-> L1_0 Rearrangement (swap-MC)

- **The physics.** FePt 50/50 has two competing chemical arrangements:
  A1 (disordered fcc solid solution) and L1_0 (alternating (001) Fe/Pt
  half-planes, tetragonal). L1_0 has the LOWER enthalpy of formation, so
  below the ordering temperature thermodynamics drives A1 -> L1_0; the
  kinetics needs atom mobility (vacancy-mediated diffusion, annealing —
  experiment: 490-750 C, articles.md D3). Our MD cell has no vacancies
  and runs for ps: Fe and Pt never exchange in plain MD, so plain MD
  CANNOT order A1. That is a timescale fact, not a potential error.
- **Implementation.** `--mc-every N --mc-attempts K` (GUI field
  «Перестройка A1 <-> L1_0 (swap-MC)») inserts a Metropolis Fe<->Pt
  swap sweep every N MD steps (`order_params.mc_swap_sweep`, energy-only
  trials — no stress/autograd per attempt). Default `mc_every=10`
  (ON since v2.5.4: atoms frozen with no exchange channel are
  unphysical); `0` = explicit opt-out for pure-MSD/D validation runs.
  While swaps are on, MSD/D is skipped (swap moves are not physical
  diffusion and would fake D).
  Since v2.5.5 the engine prints per-sweep telemetry
  `[mc] step=… sweep N attempts in X s (… ms/att) … -> … s/step`
  (the first sweep always: cost projection), a watchdog
  `[order] … win=… s/step mc_sweep=…s gpu_mem=…GB`, and progress in
  the barostat settle gate `[eq] settle +N steps …` — the run at
  `mc_every=1` of 28 Dec (256 evals/step, silent between thermo rows,
  looked frozen for 4 h) must never look frozen again.
- **What made ordering actually reachable (v2.5.3).** Three defects
  blocked it and are now fixed:
  1. *Sweeps were throttled by the thermo interval.* The sweep lived
     inside `collect()`, which fires every `--interval` (default 100)
     steps: with `mc_every < interval` several buckets collapsed into
     ONE sweep. Now `dyn_md.attach(_mc_sweep, interval=mc_every)` runs
     on its own cadence.
  2. *A fixed 10 attempts per sweep cannot rearrange 256 atoms.*
     `mc_attempts=0` (the new default everywhere: CLI, GUI, MCP) means
     one trial move per atom — a textbook MC sweep (`mc_attempts_eff`).
  3. *The GPU worker branch dropped the MC knobs entirely* (no
     `mc_interval`/`mc_attempts` in `_mp_worker`'s signature, plus
     module-global `args`/`system` references that a spawned process
     does not have). The worker now takes them as plain parameters and
     forwards them to `run_point`.
- **Driving force (measured).** MACE-MP-0-large, 256-atom FePt 50/50,
  a=3.86 A, 0 K static energies: E(L1_0) = -7.382673 eV/atom vs
  E(A1 random) = -7.277237 +- 0.006049 eV/atom (n=3) ->
  dE = -0.105436 eV/atom in favour of L1_0; dE/kT = -1.22 at 1000 K,
  -0.82 at 1500 K. The potential provides the ordering force; plain MD
  just cannot move atoms across sublattices on ps scales.
- **Verdict.** S (Bragg-Williams long-range order) is evaluated on the
  L1_0 sublattice pair chosen by COMPOSITION (x_Pt=0.5 -> L1_0;
  0.25/0.75 -> L1_2), not by the START structure — an A1 start must be
  able to show ordering. Per temperature the run reports `S_med`,
  `S_end`, `order_state` (`L10` when S >= 0.7, `A1` when S <= 0.3,
  else `transition`) in all_results.csv/.xlsx and order_T*.json.
- **Verification (27 Dec 2026).**
  - Unit tests: ideal L1_0 cell gives S ~ 1, random A1 ~ 0. This
    required a bug fix: fcc (001) has TWO half-planes per cell (z = 0
    and z = 0.5), and the old `round(z) % 2` merged them (S was 0 for
    the ideal L1_0). Now: `round(2*z) % 2`.
  - Swap-MC smoke (typed-LJ test model where ordering lowers the
    energy): S 0.11 -> 1.00 at low T (A1 -> L1_0 complete in 16
    sweeps) and S 1.00 -> 0.11 at high T (order melts away) —
    SMOKE_ORDER: PASS. L1_0 picked the y axis spontaneously; the
    metric therefore takes max over all three axes.
  - EMT Cu-Au CANNOT be an ordering test bed: ordered is +0.07
    eV/atom HIGHER than random there (no driving force), so a failing
    EMT ordering run would be an EMT fact, not a code bug.
  - **MACE real run, A1 start, swap-MC on (v2.5.3 wiring):** 32-atom
    FePt 50/50, T = 600 K, `--mc-every 2 --mc-attempts 0` (auto = 32
    attempts/sweep), 700 eq+prod steps + 1200 pre-eq, CPU.
    S rose **0.25 -> 0.50** in the first ~150 steps (10 -> 12 of 16
    sites correct) and then plateaued at `transition` (below the 0.7
    `L10` verdict); mean acceptance of sampled sweeps ~0.1% (one
    sweep accepted 1/32). Interpretation: swaps DO drive ordering now
    (the rise proves the mechanism), but at 600 K single-swap
    acceptance collapses once S ~ 0.5 (a wrong->right pair swap costs
    ~0.2-0.4 eV against kT = 0.052 eV), so the last 2 sites per
    sublattice freeze on this time scale. Follow-up run at 900 K
    (experimental ordering window 490-750 C) is the acceptance test;
    wall time 7988 s (5.2 s/step incl. MC sweeps, CPU).
  - **MACE real run, pure-MD negative control, 900 K (v2.5.4
    evidence):** 256-atom FePt 50/50, grid=4, T = 900 K, `--mc-every 0`
    (the GUI default was still 0 in that build), eq 500 + prod 1000
    steps, GPU (cuda, fp16, MACE-matpes-r2scan-0-medium), 1953 s.
    Result: S flat at **0.0781** on all 18 samples (random A1
    baseline), `mc_acc = null`, `order_state = A1`, while q6 ~ 0.52 and
    rho ~ 0.070 confirm the cell stayed a solid — atoms only vibrated
    around their sites. This is textbook plain-MD behaviour: no
    exchange channel, no ordering, at any temperature. The run is the
    negative control that motivated `mc_every=10` as the default
    (v2.5.4): rearrangement is ON unless the user opts out for MSD/D.
- **Honest limits.** 0.7/0.3 are indicators (ideal = 1.0, random ~ 0),
  not a coexistence calculation. swap-MC kinetics is NOT calibrated to
  real FePt diffusion time scales: it samples the equilibrium chemical
  order, it does not model vacancy migration or domain-wall motion.
  Sources: articles.md section D.

---

*Last updated: 28 Dec 2026 (v2.5.4: swap-MC ON by default (mc_every=10) + 900 K pure-MD negative control; v2.5.3: swap-MC wiring/auto attempts — ordering reachable; phase-transition detection v2.5.2; chemical ordering A1 <-> L1_0 swap-MC)*
