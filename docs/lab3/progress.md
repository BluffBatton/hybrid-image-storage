# Журнал розробки ЛР №3 (`progress.md`)

> Журнал фіксує **виключно фактичний стан репозиторію та реально виконані дії й перевірки**. Заплановані компоненти не позначаються як реалізовані або перевірені.

## 1. Поточний стан

- **Активна гілка:** `feature/lab3-ml`
- **Базовий коміт ЛР №2:** `2c0d535ebdcda48a18c75a23b2d134372811e7ca` (`docs: prepare lab 2 report materials and updated UML diagrams`) — підтверджено точний збіг `HEAD`, локальної `feature/lab2-blockchain` та `origin/feature/lab2-blockchain`.
- **Поточний етап:** **ML-чекпоїнт ЛР №3 (`LAB3-ML-CHECKPOINT`, етапи `LAB3-00..LAB3-05R`)** — **завершено й підготовлено до локального коміту `feat(ml): complete lab3 forecasting pipeline and verified inference` у `feature/lab3-ml`**. Усі ML-компоненти, довірений маніфест `ml/trusted_artifacts.json`, `ml/MODEL_CARD.md`, документація `docs/lab3/` та `AGENTS.md` (видалено з локального `.git/info/exclude` після повторного аудиту на відсутність приватних даних) включено в контрольний ML-коміт. Заморожені позарепозиторні артефакти заархівовано поза Git у `runtime/ml-archives/`:
  - `lab3_ml_runtime_bundle.zip` (`3` файли, `63 193` Б, SHA-256 `500309e6f9b64f2feacd9711d9eefe199ea2a2f910b235fc4c17509cdb251d64`) — перевірено `testzip` і відновлення в ізольованому тимчасовому каталозі через `DemandForecaster.from_trusted_artifacts`;
  - `lab3_ml_scientific_archive.zip` (`23` файли, `7 898 688` Б, SHA-256 `40f7e9be4318c4306955bc396cf9d859d703ed2e3d8af99b4a1d36bd120da533`) — перевірено `testzip`.
  Пройдено **`59/59` ML-тестів**, повторний benchmark після `LAB3-05R` на `1 000` рядках `VAL_SELECT` (`prediction_only`: `5.145 мс`, `+interval`: `13.443 мс`, `+SHAP`: `507.246 мс`, load: `7.617 мс`, `НФВ-07: PASS`), усі 12 заморожених файлів зберегли ідентичні SHA-256.
- **Наступний етап (очікує окремого дозволу):** Етап 7 (`LAB3-06` — PostgreSQL, передумова: запустити Docker Desktop / Docker Engine).

## 2. Фактично зафіксоване середовище розробки (2026-11-29)

| Інструмент / середовище | Фактична версія / стан | Примітка |
|---|---|---|
| ОС / shell | Windows (PowerShell) | Локальна робоча станція |
| Git | `2.52.0.windows.1` | Активна гілка `feature/lab3-ml`; `origin/feature/lab3-ml` відсутня |
| Python (`.venv`) / pip | `Python 3.14.5` / `pip 26.1.1` | Установлено `requirements-lab2.txt` (без оновлень) + `requirements-lab3.txt` (`numpy==2.5.4`, `pandas==3.1.0`, `scikit-learn==1.9.1`, `lightgbm==4.7.0`, `matplotlib==3.11.2`, `joblib==1.6.0`, `shap==0.54.1`, `fastapi==0.162.0`, `uvicorn==0.54.0`, `psycopg[binary]==3.3.6`, `python-multipart==0.0.33`, `Pillow==13.0.0`) |
| Node.js / npm | `v24.16.0` / `11.13.0` | Готове середовище для `contracts/` і майбутнього `frontend/` |
| Hardhat / Foundry | `Hardhat 3.21.2` / `forge 1.10.1` | Локальна мережа `31337` і деплой підтверджені на `LAB3-01` |
| IPFS Kubo | `0.43.1` (`runtime/tools/kubo/ipfs.exe`) | Локальний демон `127.0.0.1:5001` підтверджений у живих тестах |
| Docker CLI / Compose | `Docker 29.9.1` / `Docker Compose v5.6.0` | Встановлено через Docker Desktop |
| **Docker Engine (daemon)** | **Не запущено (`STOPPED`)** | `docker info` повертає помилку підключення до `//./pipe/dockerDesktopLinuxEngine`. Потрібно запустити Docker Desktop перед Етапом 7 (PostgreSQL) і Етапом 13 (`docker compose up`). |
| Нативний `psql` | Не встановлено (і не потрібен) | PostgreSQL `18.6` планується запускати через Docker (`postgres:18-alpine`). |

## 3. Статус 14 етапів ЛР №3

| Етап | Назва | Статус | Фактичні результати |
|---|---|---|---|
| **1 (`LAB3-00`)** | Підготовка проєкту | **Виконано** | Перевірено Git, вивчено всі 10 джерел матеріалів ЛР №1–3 і дизайн-макети, актуалізовано `AGENTS.md`, `materials/PROJECT_CONTEXT.md`, `docs/README.md`, `README.md`, створено 5 документів у `docs/lab3/`. |
| **2 (`LAB3-01`)** | Формалізація вимог і налаштування середовища | **Виконано** | Зафіксовано затверджені рішення у `docs/lab3/*`, `AGENTS.md`, `materials/PROJECT_CONTEXT.md`, `README.md`; переглянуто БД до 9 таблиць (KISS/YAGNI); створено `requirements-lab3.txt` і перевірено в ізольованій та робочій `.venv` (`pip check`: `No broken requirements found.`); мінімально оновлено `.env.example`; пройдено `generate_data.py --check` (`OK`) та `32/32` Python-тести ЛР №2 (`0 failed`, `0 skipped`). |
| **3 (`LAB3-02`)** | Data Pipeline | **Виконано** | Перевірено й актуалізовано 16 пунктів у `docs/lab3/{specification,frontend-design,implementation-plan,requirements-checklist}.md` (включно зі звіркою з ABI `contracts/contracts/*.sol`); реалізовано `ml/__init__.py`, `ml/config.py`, `ml/prepare_data.py`, `ml/tests/test_data_pipeline.py`; два послідовні запуски `python -m ml.prepare_data` дали побайтово ідентичні 4 CSV (`49 000 / 7 000 / 7 000 / 14 000` рядків, `7 000` `warmup` виключено) і `data_manifest.json`; пройдено `12/12` pytest-тестів, `generate_data.py --check` (`OK`) і `pip check`. |
| **4 (`LAB3-03` / `LAB3-03R`)** | Baseline, навчання, підбір, збереження та передоціночне рев’ю | **Виконано** | Реалізовано `ml/metrics.py`, `ml/train.py`, `ml/tests/test_training.py`; оцінено `Baseline (lag1)` (`VAL_SELECT MAE = 0.8533`) і 26 конфігурацій (`Poisson`: `0.8031`, `+5.88%`; `RandomForest`: `0.7255`, `+14.97%`; `LightGBM lgbm_11`: `0.5992`, `+29.78%`, `107` ітерацій); збережено 3 `.joblib` моделі + `tuning_results.csv`, `model_selection.json`, `model_manifest.json`. На `LAB3-03R` укріплено `ml/prepare_data.py` (безпечні шляхи, UTC-нормалізація, діагностика `.backup_*`), додано `load_verified_model` у `ml/train.py`, уточнено специфікацію перед `LAB3-04`; SHA-256 усіх 5 підготовлених файлів і 3 моделей незмінні; `26/26` ML-тестів пройшли. |
| **5 (`LAB3-04`)** | Фінальне оцінювання та візуалізація | **Виконано** | Реалізовано `ml/calibration.py`, `ml/evaluate.py`, `ml/plot_results.py`, `ml/tests/test_evaluation.py` і `docs/lab3/ml-results.md`. Калібрування на `VAL_CAL` (`calibration.json`, без fallback, усі страти ≥ 130); оцінювання 4 заморожених моделей на `TEST`: `LGBMRegressor` (`MAE = 0.5824`, `RMSE = 3.3048`, `WAPE = 51.67%`, `+30.69%` vs baseline, `PICP = 93.62%` / `S1=79.75%`, `S2=79.78%`, `MPIW = 1.644`, `НФВ-02: PASS`, `НФВ-07: PASS` `5.60 мс`/1 000); `RandomForest` має найнижчий `RMSE = 2.8920`. TreeSHAP адитивність `max_err = 4.55e-13`; згенеровано 8 графіків 300 DPI з висновками (2–3 речення); `32/32` ML-тестів пройшли; SHA-256 заморожених моделей і даних незмінні. |
| **6 (`LAB3-05` / `LAB3-05R`)** | Model Persistence, Production Inference, Model Card та ML-чекпоїнт | **Виконано** | На `LAB3-05` закрито 6 зауважень `LAB3-04`, створено `ml/trusted_artifacts.json`, `ml/persistence.py`, `ml/inference.py`, `ml/MODEL_CARD.md`, `ml/tests/test_inference.py` (бенчмарк 1 000 рядків `VAL_SELECT`: `6.81 мс` pred, `5.95 мс` +interval, `477.7 мс` +SHAP, load median `5.55 мс`, `НФВ-07: PASS`). На `LAB3-05R` виправлено розбіжності валідації `object`-DataFrame/комплексних чисел/великих `int > 2^53`, додано перевірки скінченності виходів інференсу та `schema_version == "1.0"`, виправлено `zipf_exponent = 1.1` і формулювання в `ml/MODEL_CARD.md`, оновлено `.env.example`, підготовлено перелік першого Git-коміту ЛР №3 і схему передачі артефактів; `59/59` ML-тестів пройшли; SHA-256 усіх 12 заморожених файлів незмінні. |
| **7 (`LAB3-06`)** | PostgreSQL | Не розпочато | Очікує окремого дозволу користувача; передумова: запустити Docker Desktop (Docker Engine). |
| **8 (`LAB3-07`)** | Oracle Service | Не розпочато | — |
| **9 (`LAB3-08`)** | RAM Cache і Cache Planner | Не розпочато | — |
| **10 (`LAB3-09`)** | FastAPI | Не розпочато | — |
| **11 (`LAB3-10`)** | Frontend | Не розпочато | — |
| **12 (`LAB3-11`)** | Додаткові завдання (`OPT-4`, `OPT-5`) | Не розпочато | — |
| **13 (`LAB3-12`)** | Docker, CI та E2E | Не розпочато | Передумова: запустити Docker Desktop (Docker Engine). |
| **14 (`LAB3-13`)** | Документація та підготовка до захисту | Не розпочато | — |

## 4. Фактично виконані перевірки (`LAB3-00`..`LAB3-ML-CHECKPOINT`)

| Перевірка | Дата | Фактичний результат |
|---|---|---|
| `git status`, `git fetch origin`, `git branch -vv -a`, `git rev-parse` | 2026-11-29 | **PASS:** `feature/lab3-ml` на базовому коміті ЛР №2 `2c0d535ebdcda48a18c75a23b2d134372811e7ca` (`== origin/feature/lab2-blockchain`). |
| Аудит середовища (`python`, `pip`, `node`, `npm`, `hardhat`, `forge`, `ipfs`, `docker`, `docker compose`, `docker info`) | 2026-11-29 | **PASS (із зауваженням):** усі CLI-інструменти наявні; **Docker Engine не запущено** (`dockerDesktopLinuxEngine` недоступний). |
| Ізольована перевірка залежностей ЛР №3 + `shap==0.54.1` (окрема scratch venv на Python `3.14.5`) | 2026-11-29 | **PASS:** усі 12 нових пакетів + `-r requirements-lab2.txt` встановилися з prebuilt wheels (`shap-0.54.1-cp312-abi3-win_amd64.whl` без `numba`), `pip check` → `No broken requirements found.`, імпорти OK. |
| Встановлення `requirements-lab3.txt` у робочу `.venv` без оновлення ЛР №2 | 2026-11-29 | **PASS:** пакети ЛР №2 залишилися незмінними (`Requirement already satisfied`); `pip check` → `No broken requirements found.`; усі 16 імпортів (12 ЛР №3 + 4 ЛР №2) успішні. |
| `python -B generate_data.py --check` | 2026-11-29 | **PASS:** `"checks": "OK"`, `100 000` звернень, `1 000` зображень, `84 000` добових рядків, усі SHA-256 збігаються. |
| `pytest backend/tests oracle/tests -v` (живі локальні Kubo `0.43.1` + Hardhat `31337`) | 2026-11-29 | **PASS:** **`32 passed, 0 failed, 0 skipped`** за `18.80s` (усі модульні, локальний EIP-1559 підпис, 19-кроковий E2E, негативна матриця та 8 тестів Mock Oracle). |
| `python -m ml.prepare_data` (два послідовні запуски) + порівняння SHA-256 | 2026-11-29 | **PASS:** 100% побайтовий збіг усіх 5 артефактів (`train.csv`, `val_select.csv`, `val_cal.csv`, `test.csv`, `data_manifest.json`); `warmup` (`7 000` рядків) виключено; `ml/artifacts/` виключено в `.gitignore`. |
| `pytest ml/tests/test_data_pipeline.py -v` | 2026-11-29 | **PASS:** **`12 passed in 24.77s`**. |
| `python -m ml.train` (26 конфігурацій на `TRAIN` 49 000 + `VAL_SELECT` 7 000) | 2026-11-29 | **PASS:** 26/26 `ok`, `0` попереджень, `22.63 с`; переможець на `VAL_SELECT` — `LGBMRegressor` (`lgbm_11`, `MAE = 0.5992`, `+29.78%` vs baseline `0.8533`); збережено 3 `.joblib` артефакти, SHA-256 і reload-збіг (`max_abs_diff <= 5.68e-14`) підтверджено; `VAL_CAL`/`TEST` не читалися. |
| `python -m ml.evaluate` (калібрування `VAL_CAL` + оцінювання `TEST` + 8 графіків 300 DPI) | 2026-11-29 | **PASS:** збережено `calibration.json`, `evaluation_summary.json`, `model_comparison.csv`, `test_predictions.csv` та 8 PNG; **`НФВ-02: PASS`** (`+30.69%`), **`НФВ-07: PASS`** (`5.60 мс` / 1 000); TreeSHAP `max_err = 4.55e-13`; усі 11 заморожених файлів зберегли ідентичні SHA-256. |
| `pytest ml/tests -q` (`LAB3-ML-CHECKPOINT`) | 2026-11-29 | **PASS:** **`59 passed`** (`16` Data Pipeline + `10` Training/Tuning + `6` Calibration/Evaluation + `27` Persistence/Validation/Inference/SHAP). |
| Повторний benchmark інференсу після `LAB3-05R` (`1 000` рядків `VAL_SELECT`, без `TEST`) | 2026-11-29 | **PASS:** `shap_library_imported = false`; load median `7.617 мс`; `prediction_only` `5.145 мс`; `+interval` `13.443 мс` (**`НФВ-07: PASS`**); `+interval+SHAP` `507.246 мс`; `max_shap_additivity_error = 1.42e-13`. |
| Архівування заморожених артефактів + відновлення runtime bundle (`LAB3-ML-CHECKPOINT`) | 2026-11-29 | **PASS:** створено `runtime/ml-archives/lab3_ml_runtime_bundle.zip` (`3` файли, `63 193` Б, `testzip = OK`) і `runtime/ml-archives/lab3_ml_scientific_archive.zip` (`23` файли, `7 898 688` Б, `testzip = OK`); відновлення runtime bundle в ізольованому тимчасовому каталозі (без `val_cal.csv`) та інференс через `ml/trusted_artifacts.json` пройшли без помилок; усі 12 заморожених файлів зберегли ідентичні SHA-256. |
| `python -B generate_data.py --check`, `python -m pip check` та `git fetch origin` (`LAB3-ML-CHECKPOINT`) | 2026-11-29 | **PASS:** `"checks": "OK"`, `No broken requirements found.`, `feature/lab3-ml` базується на `2c0d535ebdcda48a18c75a23b2d134372811e7ca` (`== origin/feature/lab2-blockchain`). |

## 5. Відкриті питання та обмеження

- **Питання до викладача (не блокує `LAB3-02`):** уточнити трактування Кроку 1 методички ЛР №3 щодо одночасного часового й групового поділу для панельного часового ряду з фіксованим каталогом (`1 000` зображень, `image_id` не входить до ознак).
- **Інфраструктурна передумова (для Етапів 7 і 13):** необхідно запустити Docker Desktop (Docker Engine) перед роботою з PostgreSQL і `docker compose up`.
- **Відновлення ML-артефактів на іншій машині (поза Git):** каталог `ml/artifacts/` виключено з Git (`.gitignore`). Для запуску верифікованого інференсу потрібно розпакувати `lab3_ml_runtime_bundle.zip` (SHA-256 `500309e6f9b64f2feacd9711d9eefe199ea2a2f910b235fc4c17509cdb251d64`) у `ml/artifacts/` зі збереженням структури (`models/lightgbm_best.joblib`, `model_manifest.json`, `calibration.json`); для повного наукового відтворення — розпакувати `lab3_ml_scientific_archive.zip` (SHA-256 `40f7e9be4318c4306955bc396cf9d859d703ed2e3d8af99b4a1d36bd120da533`) у `ml/artifacts/`.
- **`AGENTS.md`:** правило виключення `AGENTS.md` видалено з локального `.git/info/exclude`; файл включено в ML-чекпоїнт як єдине джерело інструкцій для Antigravity і Codex.
