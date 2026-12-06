# agent.md — FePt Thermal Expansion MD

Точка входа для ИИ-агентов и людей. Обновляй вместе с кодом.
**Полная архитектура (физика, модули, потоки, форматы, ловушки):
`docs/ARCHITECTURE.md`** — читай его, если задача глубже запуска.

## Что это

Настольный расчётник физики: **тепловое расширение сплава Fe–Pt**
методом молекулярной динамики. Два движка:

- **MACE** (основной, `mode=mace`) — нейропотенциал, GPU/CUDA
  (fp16/bf16/fp32), запасной путь — CPU. `torch.compile` ВЫКЛЮЧЕН
  (Triton на Windows виснет) — движок сам ставит `--no-compile`.
- **LAMMPS** (`mode=lammps`) — классический EAM/MEAM, CPU,
  `scripts/run_main.py`.

Протокол на точку (состав × температура): генерация ячейки →
статика 0 K → подогрев баростата (pre-eq) → eq → production MD →
среднее a(T) → CTE. Дальше — QHA-фазы, порядок (MC/MD), плавление.

Управление: локальный веб-GUI (`gui/server.py`, порт 8321,
переключается `FEPT_PORT`), HTTP API и MCP — агент делает то же,
что человек в браузере; всё видно в журнале с метками `[agent]`/`[UI]`.

## Стек и структура

```
gui/
  server.py        HTTP-сервер (stdlib), все /api/* роуты, argv движка,
                   pump() парсит stdout (точки, [PROG], ms/step)
  mcp_server.py    MCP stdio-мост (JSON-RPC), 20 тулов gui_*
  estimator.py     оценка времени/памяти (чистый, тестится)
  sysmetrics.py    CPU/RAM/VRAM/GPU-снимок (stdlib + nvidia-smi)
  elements.py      реестр элементов; potfile.py — запись потенциалов
  tray.py          трей/запуск frozen-сборки
  static/index.html  SPA: 7 вкладок (Расчёт, Результаты, Диагностика
                   [с журналом], Зависимости, Методика, Фазы, О программе)
scripts/
  run_main_mace.py ★ ядро MACE-MD (точка run_point, MC/MD, порядок,
                   чекпоинты, PNG/XYZ, итоги)
  lmp_helper.py    gen_structure — генерация/кэш .lmp (теги _octa/_cubocta)
  gen_structure.py fcc-суперячейка 4·n³, A1/L1₀/L1₂, угловые маски
  lmpdata.py       парсер .lmp (общий для MD и GUI)
  order_params.py  инвариантный S, q4/q6, ρ, mc_swap_sweep
  phase_stability.py  QHA: G(T) двух фаз, crossing → T_tr
  aniso_barostat.py, memwatch.py, calibrate_profile.py, eos_pt.py,
  regenerate_plots.py (make_release), verify_release.py (make_release),
  seed_manager.py, run_main.py (LAMMPS), run_mode.py (legacy run.bat)
tests/             pytest: unit 233 (`-m 'not slow'`), slow 4 (`-m slow`)
potentials/gpu/    веса MACE (gitignore) | potentials/cpu/ EAM/MEAM
data/              elements.json, *.lmp (кэш), qha_*.json и order_*.json
                   (данные вкладки «Фазы»), estim_profile_<host>.json
docs/              ARCHITECTURE.md ★, PHYSICAL_VALIDATION.md, REPORT.md
```

Python: `.venv-mace/Scripts/python.exe` (команды — из корня проекта).

## Запуск

```bash
./.venv-mace/Scripts/python.exe gui/server.py       # GUI, 127.0.0.1:8321
./.venv-mace/Scripts/python.exe -m pytest -q -m 'not slow'   # unit, 233
./.venv-mace/Scripts/python.exe -m pytest -q -m slow -s -u    # slow (45 мин!)
./.venv-mace/Scripts/python.exe -u scripts/calibrate_profile.py \
    --device cuda --grids 2 3 4                    # калибровка оценки
```

Переменные: `FEPT_PORT`, `FEPT_PROJECT_DIR` (нужна в frozen), `FEPT_NPT`.
**Один поток:** никогда не запускай два расчёта или pytest+расчёт
параллельно — OOM. Не убивай работающий расчёт: сначала `POST /api/stop`.

## HTTP API (главное)

| Роут | Что |
|---|---|
| `/api/form` GET/POST | форма: mode, model, device, comp, cell_kind, nx/ny/nz, chamfer, cubocta, temps, eq, prod, seed, precision |
| `/api/run` POST | старт расчёта (ошибка, если идёт); `/api/stop` — стоп |
| `/api/progress` GET | running, pct, ETA, точки, фаза |
| `/api/log` GET / `stream` | журнал (`?last=40`) / SSE |
| `/api/results` `/api/structure` `/api/xyz` | итоги / последняя .lmp / траектория (.xyz по стандарту, download) |
| `/api/phases` GET | QHA + порядок для вкладки «Фазы» |
| `/api/estimate` GET/POST | оценка времени (POST — «а если grid=8?» без смены формы) |
| `/api/checkpoints` + `/api/checkpoint_load` | автосейвы/возобновление; `/api/queue` — очередь точек |
| `/api/metrics` `/api/deps` | железо; зависимости (`?refresh=1`) |
| `/api/potentials` (+upload/copy) | архив потенциалов; `/api/elements` — реестр |
| `/api/calibrate` `/api/download_*` `/api/install_lib` | калибровка, загрузка модели/LAMMPS, pip |
| `/api/update` `/api/status_summary` `/api/lang` | авто-обновление, версия, язык |

Полный список: `grep -n "path == '/api/" gui/server.py`.
Ошибки: JSON `{"ok": false, "error": "..."}` при HTTP 200.

## MCP

20 тулов `gui_*` (status, get/set_form, start/stop_run, read_log,
get_results, structure, metrics, estimate, calibrate, potentials,
elements, downloads, install_lib…). Регистрация в
`~/.hermes/config.yaml` → `mcp_servers.fept_gui` (см. docs/ARCHITECTURE.md §6),
после правок `mcp_server.py` — `/reload-mcp`. Схему держит
`tests/test_mcp_registry.py`.

Сценарий агента:
```
gui_status → gui_set_form → gui_estimate → gui_start_run
→ gui_read_log → gui_get_results → gui_structure
```

## CLI движка (без GUI)

```bash
./.venv-mace/Scripts/python.exe -u scripts/run_main_mace.py \
    --device cuda --model potentials/gpu/<mace>.model \
    --comps 0.5 --temps 300 1200 --grid 4 --nx 4 --ny 4 --nz 4 \
    --kind a1 [--chamfer 0.2929] [--cubocta 0.5] --seed 42 --out results_xxx
```

`grid n` → `4·n³` атомов (2→32, 4→256, 8→2048).
Форма бокса = маска атомов: `--chamfer` (октагон), `--cubocta`
(кубооктаэдр); оба передаются в ОБОИХ путях (spawn и однопоток) —
если добавляешь новый параметр формы, прокинь и туда, и туда.

## Физика — коротко (подробно: docs/ARCHITECTURE.md §5)

- Pre-eq — главный по времени этап: `pre_eq_budget(4000, n)`,
  адаптивный выход `settled` (≥1500 шагов, |Δa|<0.015 Å, |P|<3000).
- Гейт eq/prod: `|⟨P⟩| ≤ 1500 бар`, `|T−T_sim| ≤ 20 K`;
  просадка → eq продлевается на 400 шагов.
- Без MC/MD-обменов S(t) не падает никогда; q4/q6/ρ — только на
  thermo-шагах; ΔE в MC — только энергия под `torch.no_grad()`.
- Эталоны q: ГЦК 0 K — `q6=0.5745±0.005`, `q4=0.1909±0.005`.
- G(T) только QHA (E₀+F_vib+F_conf); нельзя через флуктуации C_V;
  абсолютную S нельзя интегралом ∫C_V/T dT.
- Статика: `P=-tr(σ)/3`; при `|P|>500 бар` — авто-бисекция по a.

## Тесты и конвенции

- Unit: `-m 'not slow'` → **233 теста, ожидаем RC=0**.
  Slow: `-m slow -s -u` → **4, ~45 мин на CPU — это нормально**
  (признак жизни `[PROG] pre-eq N/5000`; без `-s` лог молчит).
- Правишь `.py` → сразу `py_compile`. Bulk-правки — python-батчер
  (`write_file` → запуск) с assert-якорями на фактический текст файла.
- Новый MCP-тул = запись в `TOOLS` + dispatch-ветка (иначе
  `test_mcp_registry` упадёт).
- Терминология: «расчёт», не «прогон».
- Проверки — глазами (скрин + vision) до отчёта.

## Ловушки (коротко; полный список — docs/ARCHITECTURE.md §9)

1. Один поток: два расчёта/pytest параллельно → OOM.
2. `torch.compile` виснет — не включать.
3. Windows: `pkill` нет (→ `ps -W` + WINPID + `taskkill /F`),
   PowerShell-WMI висит, команды с кавычками/кириллицей — через файл.
4. `data/*.lmp` — `force=True` перезаписывает: зондовые генерации
   удаляй сразу.
5. Не коммитить: `estim_profile_*`, веса `potentials/gpu/*`, секреты.
6. Сборка: `MSYS_NO_PATHCONV=1 cmd /c build_exe.bat`, сначала убить
   держащий `dist/FePt-GUI.exe` процесс.

## Данные и воспроизводимость

- `seed` — один seed → одна траектория; пишется в `seed.txt`.
- Профиль оценки (`data/estim_profile_<host>.json`) — автообновляется
  из строки `ms/step=` каждого расчёта; достоверность: `calibrated /
  extrapolated / guess` — не выдавай `guess` за измерение.
- `.lmp` читает `scripts/lmpdata.py` — единственный источник формата.
- Результаты — `results_mace_<stamp>/` (форматы: docs/ARCHITECTURE.md §7).
