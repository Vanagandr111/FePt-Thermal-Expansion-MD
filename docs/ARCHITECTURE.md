# ARCHITECTURE — FePt Thermal Expansion MD

Полная карта проекта для ИИ-агентов и людей. Обновляй вместе с кодом.
Точка входа агента — `AGENTS.md` (как работать), здесь — как устроено.

---

## 1. Что это

Настольный расчётник физики: **тепловое расширение сплава Fe–Pt**
(а также Fe, Pt, Cu) методом молекулярной динамики. Два движка:

| Движок | Режим | Обвязка | Вычислитель |
|---|---|---|---|
| **MACE** (основной) | `mode=mace` | ASE + нейропотенциал MACE-MP-0 / MACE-MatPES | GPU CUDA (fp16/bf16/fp32), CPU как запасной |
| **LAMMPS** (классический) | `mode=lammps` | `scripts/run_main.py` + инпут-файлы | CPU, EAM/MEAM-потенциалы |

Протокол: для каждой пары (состав x_Pt, температура T) —
генерация ячейки → статика 0 K → подогрев баростата → eq → production MD →
усреднение a(T) → CTE α = Δa/(a·ΔT). Сверху — пост-обработка:
фазовая стабильность (QHA), порядок (MC/MD), диагностика плавления.

Сборка: PyInstaller one-file `dist/FePt-GUI.exe` (torch/mace НЕ пакуются —
тянутся в `.venv-mace` на машине пользователя).

---

## 2. Стек

- Python 3.14 (`.venv-mace/Scripts/python.exe` — все команды оттуда)
- torch 2.11 + cu128, CUDA на RTX 3070 Ti (на офисных — CPU-режим)
- ASE (баростаты: `AnisoBerendsen`, `IsoBerendsen`, `MTKBarostat` ≥3.23,
  `IsotropicMTKNPT` ≥3.29 — выбор в `_make_dynamics`)
- MACE (`mace-torch`), matplotlib (рендер PNG), openpyxl (экспорт .xlsx)
- GUI: Python stdlib HTTP-сервер + один SPA-файл `gui/static/index.html`
- Сборка: PyInstaller + `build_exe.bat`, спека `FePt-GUI.spec`
- Тесты: pytest (`-m slow` отдельно; медленные идут на CPU ~45 мин)

---

## 3. Карта файлов

```
gui/
  server.py          HTTP-сервер stdlib, все /api/* роуты; формирует argv
                     движка; pump() парсит stdout (строки точки, [PROG],
                     ms/step) и пишет журнал/прогресс/калибровку
  static/index.html  SPA целиком: 7 вкладок, форма, 3D-вид, прогресс, оценка
  estimator.py        ОЦЕНКА времени/памяти (чистый, тестится):
                     шаги = pre_eq + eq + prod, профиль ms/step
                     data/estim_profile_<host>.json, авто-свежесть из
                     строки ms/step каждого расчёта
  mcp_server.py       MCP stdio-мост к /api/* (20 тулов gui_*)
  sysmetrics.py       CPU/RAM/VRAM/GPU-снимок (stdlib + nvidia-smi)
  elements.py         реестр элементов (data/elements.json: lc, label)
  potfile.py          санитайз имён + атомарная запись потенциалов
  tray.py             трей/запуск (frozen-режим)

scripts/
  run_main_mace.py    ★ ЯДРО MACE-MD (CLI, запускается сервером как дочерний
                     процесс): main() → точка run_point() → параллель
                     (_mp_worker, spawn) или однопоток; сюда входят статика,
                     pre-eq, eq/prod, MC/MD, S/q4/q6/ρ, чекпоинты,
                     рендер PNG, extended-XYZ, write_cte_full (итоги CSV/xlsx)
  lmp_helper.py       gen_structure() — генерация/кэш .lmp (в том же процессе,
                     retry при залоченном файле; теги _octa/_cubocta/ax)
  gen_structure.py     fcc-суперячейка 4·nx·ny·nz, базис A1/L1₀/L1₂,
                     угловые маски chamfer (октагон) и cubocta (кубооктаэдр)
  lmpdata.py          парсер .lmp (единый источник формата для MD и GUI)
  order_params.py     ПАРАМЕТРЫ ПОРЯДКА: инвариантный S (Bragg–Williams по
                      подрешёткам/слоям, max по перестановкам), q4/q6
                      (Steinhardt), ρ, mc_swap_sweep (обмены Fe↔Pt)
  phase_stability.py  QHA: E₀(V) релаксации + F_vib(гармоника) + F_conf;
                      G(T)-кривые двух фаз, crossing → T_tr
  aniso_barostat.py   анизотропные баростатные корректировки
  memwatch.py         мониторинг RSS/VRAM (тест-покрытие)
  calibrate_profile.py  калибровка оценщика (--grids 2 3 4)
  eos_pt.py           ручной EOS-прогон (подгонка a под эталон)
  regenerate_plots.py перегенерация графиков (вызывается make_release)
  verify_release.py   проверка релизных артефактов (вызывается make_release)
  seed_manager.py     воспроизводимость seed (используется lmp_helper/run_main)
  run_main.py         LAMMPS-движок (классический EAM/MEAM, CPU)
  run_mode.py         legacy-запуск (run.bat)
tests/                35 файла pytest (см. §8)
data/                 elements.json, *.lmp (кэш ячеек), qha_*.json,
                      order_*.json (результаты для вкладки «Фазы»),
                      estim_profile_<host>.json (НЕ коммитить)
potentials/gpu/       .model / .pt веса MACE (НЕ коммитить; gitignore)
potentials/cpu/       EAM/MEAM для LAMMPS
docs/                 ARCHITECTURE.md, PHYSICAL_VALIDATION.md, REPORT.md
reports/              финальные отчёты (pt_ptfe_final.md)
checkpoints/          автосейвы .traj + .meta.json (НЕ коммитить)
results_mace_*/       папки результатов расчётов (НЕ коммитить)
```

---

## 4. Поток данных (один расчёт)

```
форма вкладки «Расчёт»
  → POST /api/form (collectForm: mode, cell_kind, nx/ny/nz, chamfer,
    cubocta, temps, eq, prod, comp, model, seed, precision, ...)
  → POST /api/run
      сервер: клампы полей → argv (в т.ч. --chamfer/--cubocta/--kind)
      → дочерний процесс run_main_mace.py (один! см. «Один поток»)
  → main(): pre-generate структуры (force=True) → точка (спавн или
    однопоточный цикл) → run_point():
        lmp_helper.gen_structure(...)   # кэш .lmp, угловые маски
        read_lammps_data → ASE Atoms
        СТАТИКА 0 K: релакс объёма (P = -tr(σ)/3, бар + бисекция по a,
          если |P| > 500 бар после решателя)
        PRE-EQ: чанки по 500 шагов, выход по settled
          (≥1500 шагов, |Δa| < 0.015 Å, |P| < 3000 бар), cap =
          pre_eq_budget(requested=4000, natoms) = max(1200, min(4000,
          400000/natoms))
        EQ → PRODUCTION: гейт |⟨P⟩| ≤ 1500 бар и |T−T_sim| ≤ 20 K,
          при просадке [eq] продлевается на 400 шагов
        THERMO-ШАГИ: a, P, ρ, S, q4/q6 → строки лога и JSON
        На каждой T: рендер PNG (подписи T/x_Pt/размеры/легенда) +
          extended-XYZ кадры траектории
  → stdout дочернего читает pump() в server.py:
        [PROG] pre-eq/eq/prod N/M → прогресс-бар и ETA
        comp=... wall=... ms/step=... → точка + обновление профиля
          оценщика (авто-калибровка)
        [gui] run finished (exit 0) → итоги
  → write_cte_full: all_results.csv, a_vs_T.png, cte_report.csv,
    calculation_report.md, .xlsx; по желанию — .xyz (кнопка)
  → GET /api/results|/api/structure|/api/xyz отдают папку последнего
    расчёта (fallback — самая новая results_mace_*)
```

**Ветка фаз** (вкладка «Фазы», `/api/phases`): глоб-поиск `qha_*.json`
(эталон `qha_l12_vs_a1.json`) и `order_*.json` (из MC/MD-прогонов).

---

## 5. Физика: что считается и какие ограничения

### 5.1 Ячейка и формы
- fcc-суперячейка `4·nx·ny·nz` атомов (`grid n` → `4n³`: 2→32, 4→256).
- Виды: `a1` (случайный твёрдый раствор), `l10` (слои), `l12` (Cu₃Au-тип).
- Формы бокса (пресеты «Тип бокса»): Кубический, Орторомбический (3×4×4),
  Плёнка, Столбик, **Орторомбическая (3×4×5)**, **Октагональная**
  (chamfer=0.2929 — 4 вертикальных угла срезаны → знак STOP),
  **Кубооктаэдр** (cubocta=0.5 — срезаны все 8 углов до середин рёбер).
  Форма = МАСКА атомов; периодический бокс остаётся прямоугольным.
  Кэш структуры несёт тег (`*_octa.lmp`, `*_cubocta.lmp`).

### 5.2 Термостат/баростат (`_make_dynamics`)
- По умолчанию — **настоящий NPT**, all-in-one MTK (термостат + баростат):
  изотропия → `IsotropicMTKNPT` (ASE ≥ 3.29, tdamp=0.1 ps, pdamp=1 ps);
  анизотропия (`aniso=true`, нужна для c/a и α по осям) → `MTKNPT` **9 DoF**
  (a, b, c и сдвиги) — корректный ансамбль и для α_z/α_x L1₀.
- Старый ASE: изотропия → Langevin + `MTKBarostat` (3.23–3.28); анизотропия →
  Langevin + `AnisoBerendsen` (слабая связка, **не** корректный ансамбль NPT —
  в консоли и логе помечено как dev/pre-eq).
- `FEPT_NPT=berendsen` — явный opt-out: Langevin + Iso/AnisoBerendsen.
  Монотонный спуск к 0 бар без дребезга, но флуктуации не соответствуют
  NPT → для production-статистики не использовать.
- Термостат: пол T<1 K → 1 K (предел 0 K). Имя фактически выбранного
  баростата пишется в шапку `md_*.log` строкой `barostat=...`.
- **Проверка ячейки (`cell_cutoff_guard`)**: обязана `L_min ≥ 2·r_max`,
  иначе атомы видят собственные периодические образы и a(T) смещён
  размером ячейки. По умолчанию отказ запуска; `FEPT_ALLOW_SMALL_BOX=1`
  понижает до WARNING (только демо-прогоны).
- Без баростата NPT не работает вовсе — ошибка намеренная.

### 5.3 Статика 0 K
- Релакс объёма под нулём; давление `P = -tr(σ)/3`, 1 ГПа = 1e4 бар.
- Если после решателя `|P| > 500 бар` — автоматическая бисекция по a
  (5–8 шагов) до скобки.

### 5.4 Подогрев (pre-eq) — главный по времени этап (~70 % точки)
- Бюджет: `pre_eq_budget(4000, n) = max(1200, min(4000, 400000/n))`.
- Адаптивный выход: чанки 500 шагов; `settled` если прошло ≥1500 шагов,
  `|Δa| < 0.015 Å` и `|P| < 3000 бар`. Раньше критерий был ниже шума
  ячейки и ВСЕГДА добирал кап — это было ×3–4 замедление (v2.4.10).

### 5.5 Eq и production
- Гейт: `|⟨P⟩| ≤ 1500 бар` и `|T − T_sim| ≤ 20 K`; просадка →
  `[eq] продлён на 400 шагов` (страховка качества, дублирует pre-eq).
- `a(T)` — среднее по production; `α = Δa/(a·ΔT)`.

### 5.6 Гибрид MC/MD и порядок
- Обмены Fe↔Pt (`mc_swap_sweep`): ΔE только под `torch.no_grad()`,
  только энергия (без сил и stress) — иначе катастрофа по скорости.
- Без обменов и вакансий параметр порядка S(t) не падает никогда
  (остаётся 1.000 вплоть до плавления) — поэтому спонтанного
  разупорядочения ждать нельзя, только MC/MD-режим.
- `S` — инвариант по подрешёткам/слоям (max по перестановкам), с
  вычетом дрейфа центра масс.
- `q4/q6` (Steinhardt) и `ρ` считаются ТОЛЬКО на thermo-шагах (не каждый
  шаг МД) — иначе тормоз.
- Эталоны: идеальный ГЦК 0 K — `q6 = 0.5745 ± 0.005`, `q4 = 0.1909 ± 0.005`;
  при 1600 K у твёрдого `q6 < 0.5745`, но `> 0.30`.
- Падение S при живых q6 = химическое разупорядочение; совместное падение
  q6 и ρ = плавление.

### 5.7 Фазовая стабильность (QHA)
- `G(T) = E₀(V) + F_vib(T) + F_conf(T)`; `F_conf = 0` для упорядоченных
  фаз, для x=0.5 ~ −0.09 эВ/атом при 1500 K.
- **Запрещено**: считать G(T) через флуктуации C_V; считать абсолютную
  энтропию интегралом ∫C_V/T dT (расходится при T→0 и теряет S_conf).
- Баростат/термостат Берендсена подавляют флуктуации энергии — это не
  канонический ансамбль, на них нельзя строить флуктуационные формулы.
- `T_tr` — точка пересечения G(T) двух фаз одного состава.

### 5.8 Плавление
- Детектор: совместное падение q6 и ρ (единичного признака мало).

---

## 6. GUI-слой

### Вкладки (7)
1. **Расчёт** — форма (тип бокса, вид ячейки, температуры, eq/prod),
   пресеты, кнопки «Сгенерировать/Запустить/Стоп», прогресс-бар,
   карточка «Факт» (прошло/осталось/скорость), консоль, ⬇XYZ.
2. **Результаты** — таблицы a(T)/CTE, графики, 3D-вид структуры,
   отчёт, экспорт (CSV/PNG).
3. **Диагностика** — профиль системы, точки калибровки, предупреждения
   и **Журнал расчёта** (фильтры ВСЕ/INFO/PHYSICS-CHECK/WARNING/ERROR,
   поиск) — журнал СЛИТ сюда в v2.4.10.
4. **Зависимости** — установка библиотек (pip в интерпретатор движка).
5. **Методика расчёта** — формулы и этапы (паспорт `--passport`).
6. **Фазы** — G(T), S(t), q4/q6, ρ (пустые состояния объясняют, чего нет).
7. **О программе** — версия, авто-обновление.

### Время и прогресс
- **Оценка** (`/api/estimate`): шаги = `pre_eq + eq + prod`, профиль
  `ms/step` по (mode, device, natoms); пометки `calibrated / extrapolated /
  guess` — не выдавать `guess` за измерение.
- **Во время расчёта карточка оценки СКРЫТА** — только факт (прошло,
  осталось, скорость) + прогресс-бар (градиент+штрихи+свечение).
- ETA живой: по фактическому темпу; после финиша оценка
  пересчитывается (каждый расчёт обновляет профиль по `ms/step=`).

### API (главные; полный список — grep `path == '/api/` в `gui/server.py`)
`/api/form` `/api/run` `/api/stop` `/api/progress` `/api/log` (+stream)
`/api/results` `/api/structure` `/api/xyz` `/api/phases` `/api/estimate`
`/api/metrics` `/api/deps` `/api/potentials`(+upload/copy) `/api/elements`
`/api/checkpoints`(+load) `/api/queue`(+add/remove) `/api/passport`
`/api/files` `/api/status_summary` `/api/lang` `/api/update`
`/api/calibrate` `/api/download_lammps|model` `/api/install_lib`
`/api/open_folder|path` `/api/boot*` `/api/app/restart|shutdown`
Ошибки: JSON `{"ok": false, "error": ...}` при HTTP 200.

### MCP (`gui/mcp_server.py`)
20 тулов `gui_*` (status/form/run/log/results/structure/metrics/estimate/
calibrate/potentials/elements/download/install...). Регистрация в
`~/.hermes/config.yaml` (`mcp_servers.fept_gui`), после правок —
`/reload-mcp`. Схему держит `tests/test_mcp_registry.py` (каждый тул —
dispatch-ветка и обратно).

---

## 7. Итоги расчёта (форматы)

Папка `results_mace_<stamp>/`:
- `all_results.csv` / `.xlsx` — все точки (x_Pt, T, a, α, P, статусы)
- `a_vs_T.png`, `a_vs_T_facets.png`, `a_vs_comp.png`, `cte_report.csv`
- `calculation_report.md` — отчёт
- `md_comp_<x>_T<T>.log` — термо-лог точки; `.xyz` (extended: N,
  `Lattice=... Properties=species:S:1:pos:R:3 pbc="T T T"`) — для
  OVITO/VMD/ASE; `.png` — рендер той же T (подписи T/x_Pt/размеры/легенда)
- `order_T<x>_x<comp>.json` — S/q4/q6/ρ ряды (для «Фаз»)
- `seed.txt`, `meta.json`
Корень проекта (глоб-поиск): `qha_*.json` (вкладка «Фазы»).

**`.lmp`-файлы (`data/`)** — кэш ячеек; `force=True` ПЕРЕЗАПИСЫВАЕТ:
зондовые/тестовые генерации удаляй сразу после проверки.

---

## 8. Тесты и проверки

- `pytest -m 'not slow'` — unit (быстрые, включая геометрию фигур,
  оценку времени, XYZ, MCP-реестр). Ожидание: RC=0.
- `pytest -m slow -s -u` — интеграционные (статика/barostat/фазы),
  **~45 мин на CPU — это нормально**; признак жизни: `[PROG] pre-eq N/5000`.
  НЕ убивать как «зависшие». Без `-s` pytest держит вывод в каптуре
  (лог молчит — не путать с зависанием).
- Конвенция правок: правишь `.py` → сразу `py_compile`; bulk-правки —
  python-батчер `write_file` → запуск, с assert-якорями на текст файла.
- Замеры скорости: одна и та же точка до/после (wall, ms/step).

---

## 9. Ловушки (прочитай перед правками)

1. **Один поток расчётов.** Никогда не запускать параллельно несколько
   фоновых расчётов или pytest — MemoryError / CUDA OOM.
2. **`torch.compile` виснет** (Triton 3.8 на Windows) — движок уже
   запускает `--no-compile`; не включать.
3. **Не убивать шлюз/консоли Hermes** (порт-наследники, HTTP-прокси).
4. **Windows-процессы**: `pkill` в git-bash не работает → `ps -W`,
   реальный PID = колонка WINPID, `taskkill /F /PID`; PowerShell-WMI
   (Get-Process/Get-CimInstance) висит — не использовать.
5. **Команды через файл** (не инлайн), если кавычки/кириллица/`$(...)`;
   SSH — всегда scp + `sh file.sh`.
6. **Секреты не коммитить**: ключи/токены — никогда; в git не попадают
   `estim_profile_*.json`, веса `potentials/gpu/*.model`.
7. **Сборка exe**: перед `build_exe.bat` убить держащий `dist/FePt-GUI.exe`
   процесс; запуск `MSYS_NO_PATHCONV=1 cmd /c build_exe.bat`.
8. **Терминология**: в UI/логах/доках — «расчёт(ы)», НЕ «прогон».
9. **Скриншоты после правок — глазами** (vision) до отчёта; мокапы не
   считаются.
10. **Не запускать длительные расчёты без явной команды** («проверь» =
    планирование).
11. **Правки UI-вёрстки** — проверять в TDD после `setCompact(false,false)`.
12. **`/api/structure` — POST**, `/api/xyz` — GET с fallback на самую
    новую папку результатов (после рестарта GUI `RUN['outdir']` пуст).

---

## 10. Чек-лист новой фичи

1. Разведка: grep фактического кода (не памяти).
2. Правки — батчером с assert-якорями → `py_compile` каждого файла.
3. Тест в `tests/` на чистую функцию; прогнать unit (RC=0).
4. Живая проверка: dev-сервер `FEPT_PORT=8361 .venv-mace/Scripts/python.exe
   gui/server.py` → API/UI-прогон → скрин глазами.
5. `APP_VERSION` → сборка → smoke exe (version + живой прогон).
6. Коммит (конвенция `vX.Y.Z: суть`), тег, GitHub release + exe.
7. Отчёт: таблица результатов + verify одной строкой + скриншоты MEDIA.
