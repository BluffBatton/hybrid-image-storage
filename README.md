# Гібридне сховище зображень із прогнозом звернень

Навчальний проєкт з дисципліни «Технологія блокчейн та машинне навчання».
Команда: Данченко Д. О., Пархоменко О. А., група ПЗПІ-23-9.

Зображення зберігаються зашифрованими в IPFS і резервному файловому сховищі.
Ethereum реєструє метадані, права доступу, оплати та аудит кешування.
Модель LightGBM прогнозує добовий попит для попереднього заповнення RAM-кешу.

[Рекомендований запуск ЛР №3 у Docker Compose із замороженим ML-пакетом](#запуск-лр-3-у-docker-compose).

## Поточний стан

- **ЛР №1 (завершено):** підготовлено генератор, синтетичний набір даних (`100 000` звернень, `1 000` зображень, `84` доби), ноутбук первинного аналізу `analysis.ipynb`, діаграми в `docs/diagrams/` та базовий прогноз на VALIDATION (`MAE = 0.8305`).
- **ЛР №2 (блокчейн-частина — реалізовано, розгорнуто й верифіковано в Ethereum Sepolia):**
  - реалізовано, оптимізовано й перевірено три production-контракти (`ImageRegistry`, `AccessPayment`, `CacheAuditRegistry`) і мінімальний інтерфейс `IImageRegistry`;
  - реалізовано позаланцюгове сховище (`backend/`: AES-256-GCM, SHA-256, IPFS Kubo `0.43.1`, локальна холодна копія, клієнт `web3.py` із локальним EIP-1559 підписом транзакцій) та Python Mock Oracle (`oracle/mock_oracle.py`);
  - створено єдині скрипти розгортання (`contracts/scripts/deploy.ts`), верифікації (`contracts/scripts/verify-sepolia.ts`), наповнення даними (`scripts/seed_demo.py`) і повної 17-крокової демонстрації (`scripts/run_demo.py`);
  - пройшли всі тести й перевірки якості: **58 Mocha-тестів**, **32 Python-тести** (`pytest`), **8 Solidity branch-тестів**, **8 fuzz-тестів** та **4 інваріанти** Foundry, **Line Coverage `100.00%`**, **Branch Coverage `100.00%`**, статичний аналіз **Slither `0.11.6`** (`0 High`, `0` підтверджених вразливостей) та газовий benchmark;
  - підтверджено автоматичний GitHub Actions CI (`.github/workflows/ci.yml`, `OPT-6` — усі 5 jobs `success` у гілці `feature/lab2-blockchain`, run [#46201588169](https://github.com/BluffBatton/hybrid-image-storage/actions/runs/46201588169));
  - **усі три контракти розгорнуто та верифіковано в Ethereum Sepolia (`chainId = 11155111`)**, виконано `seed`, повний 17-кроковий `demo` та аварійний сценарій `pause → replaceOracle → unpause → restoreOracle` (повний протокол у `docs/lab2/sepolia-deployment.md`). Оформлення фінального звіту та обов’язкових скріншотів виконується окремим кроком.
- **ЛР №3 (гілка `feature/lab3-ml`):** реалізовано й прийнято ML-конвеєр, FastAPI з 25 операціями OpenAPI, PostgreSQL, RAM-кеш, Cache Planner, Oracle, TreeSHAP і сповіщення на восьми екранах Hybrid Storage. Модель `lgbm_11` дала TEST MAE 0,5824, що на 30,69% краще за baseline. У симуляції виграш затримки становить 1,07% за цілі 15%. LAB3-12 завершено після чистого Compose, hosted CI та ручного приймання MetaMask. Подальші зміни й перевірки зафіксовано в журналі. [Журнал ЛР №3](docs/lab3/progress.md)

## Структура

| Шлях | Призначення |
|---|---|
| `generate_data.py`, `config.json` | Генерація і перевірка синтетичного набору |
| `data/raw/` | Каталог ідентифікаторів і журнал успішних звернень |
| `data/processed/` | Добові спостереження, лагові й календарні ознаки |
| `data/metadata.json` | Параметри, хеші CSV та межі вибірок |
| `data/LICENSE` | Умови CC0-1.0 для синтетичних CSV |
| `analysis.ipynb` | Первинний аналіз даних і базовий прогноз |
| `requirements-eda.txt` | Залежності для запуску ноутбука |
| `analysis_output/` | Графіки, висновки та числові результати аналізу |
| `backend/` | Позаланцюгове сховище (AES-256-GCM, SHA-256, IPFS Kubo, `web3.py` + EIP-1559 підпис), PostgreSQL 18 (`backend/db/`: 9 таблиць), RAM-кеш + Cache Planner + симулятор (`backend/cache/`), FastAPI (`backend/api/`: `health`, `auth`, `images`, `ml`, `cache`, `oracle/audit`, індексатор подій, `notifications`, OpenAPI — `LAB3-09A..D`) та тести `pytest` |
| `docker/` | Мінімальний Docker Compose для локального PostgreSQL 18 (`docker-compose.postgres.yml`) та скрипт ініціалізації тестової БД |
| `contracts/` | `ImageRegistry`, `AccessPayment`, `CacheAuditRegistry`, тести Hardhat/Foundry, скрипти `deploy`/`verify`/`benchmark-gas` |
| `scripts/` | Єдині скрипти `seed_demo.py`, `run_demo.py`, `run_lab3_07_live_suite.py`, `run_lab3_08_demo.py`, `run_lab3_09a_live_check.py`, `run_lab3_09b_live_e2e.py`, `run_lab3_09c_live_e2e.py`, `run_lab3_09d_live_e2e.py` та CI-перевірки порогів (`scripts/ci/`) |
| `frontend/` | Вебінтерфейс Hybrid Storage і взаємодія з гаманцем (ЛР №3) |
| `ml/` | Конвеєр підготовки даних, навчання/підбір моделей, калібрування, оцінювання, верифікований інференс із TreeSHAP, `MODEL_CARD.md`, `trusted_artifacts.json` і `59` тестів (`pytest`) |
| `oracle/` | Реальний ML-оракул ЛР №3 (`reports.py`, `preparation.py`, `service.py`, `14` тестів `test_oracle_service.py`) і незмінний Mock Oracle ЛР №2 (`mock_oracle.py`, `8` тестів `test_mock_oracle.py`) |
| `docs/lab2/` | Специфікація, журнал, звіти тестів, покриття, безпеки Slither, газу та фазингу ЛР №2 |
| `docs/lab3/` | Технічна специфікація, матриця вимог, план реалізації, дизайн-система та журнал ЛР №3 |
| `docs/diagrams/` | Діаграми, експортовані з поточної версії звіту ЛР №1 |
| `.env.example` | Шаблон локальних налаштувань для нативних сценаріїв |

## Запуск аналізу у Windows

Відкрийте PowerShell у кореневому каталозі цього проєкту, де лежить `analysis.ipynb`.
Команди нижче використовують окреме віртуальне середовище та не потребують зміни політики виконання PowerShell.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-eda.txt
.\.venv\Scripts\python.exe generate_data.py --check
.\.venv\Scripts\python.exe -m notebook
```

У браузері відкрийте `analysis.ipynb`, виконайте всі клітинки згори вниз і збережіть ноутбук.
Генератор потребує Python 3.10 або новішого. Якщо команда `py` відсутня, для створення середовища використайте `python -m venv .venv`.

## Запуск аналізу у Linux / macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-eda.txt
.venv/bin/python generate_data.py --check
.venv/bin/python -m notebook
```

Готові CSV вже включено. Ноутбук оновлює лише `analysis_output/` і не змінює вихідні дані.
Для нового незалежного запуску генератора можна використати `python generate_data.py --output-dir data_local`.
Звичайний запуск `python generate_data.py` перезаписує каталог `data`.

## Набір даних і перевірка результатів

- 100 000 успішних користувацьких звернень, 1 000 ідентифікаторів зображень, 84 доби.
- Період: 10.08.2026–01.11.2026, UTC; seed = 42.
- Вхідні ознаки: `lag1`, `lag2`, `lag7`, `mean7`, `weekday`; ціль: `target_count`.
- Хронологічний поділ за спільними датами: 7 діб WARMUP, 49 TRAIN, 14 VALIDATION, 14 TEST.
- Основний аналіз виконано на TRAIN. MAE базового прогнозу на VALIDATION: 0,8305.
- [Оцінка на TEST](docs/lab3/ml-results.md) і [результати кешування](docs/lab4/nfr-results.md) наведені окремо.

CSV у комплекті збігаються за SHA-256 з файлами, використаними у наданих результатах аналізу.
`analysis_output/analysis_summary.json` зберігає версії середовища початкового аналізу;
позначення умов поширення в цьому файлі оновлено окремо від числових результатів.
Після власного запуску збережіть фактичні залежності командою
`.\.venv\Scripts\python.exe -m pip freeze > requirements-eda.lock.txt`.
Файл `requirements-eda.txt` містить діапазони сумісних версій, а не повний зафіксований знімок середовища.

## Запуск системи ЛР №2 (локальна мережа)

Цей нативний сценарій збережено для відтворення ЛР №2. Для повного запуску ЛР №3 використовуйте [Docker Compose](#запуск-лр-3-у-docker-compose).

### 1. Встановлення залежностей

```powershell
# Контракти (Hardhat 3, Solidity 0.8.38, OpenZeppelin 5.6.1, ethers.js 6.17.0)
npm --prefix contracts ci
npm --prefix contracts run compile

# Python-середовище (web3.py 8.0.0, httpx, cryptography, pytest)
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lab2.txt
```

### 2. Запуск локальних сервісів (IPFS Kubo та Hardhat Network)

У першому терміналі запустіть локальний демон IPFS Kubo `0.43.1` (`127.0.0.1:5001`, без зовнішніх портів):

```powershell
$env:IPFS_PATH = (Resolve-Path .\runtime\ipfs).Path
.\runtime\tools\kubo\ipfs.exe daemon
```

У другому терміналі запустіть локальний блокчейн-вузол Hardhat (`http://127.0.0.1:8545`, `chainId=31337`):

```powershell
npm --prefix contracts run node
```

### 3. Розгортання, наповнення даними та повна 17-крокова демонстрація

У третьому терміналі виконайте послідовно:

```powershell
# 1) Розгортання всіх трьох контрактів (зберігає публічний маніфест runtime/local-deployment.json)
npm --prefix contracts run deploy:local

# 2) Наповнення демо-даними (2 синтетичні PNG → AES-256-GCM → IPFS + cold → ImageRegistry + setSale)
.\.venv\Scripts\python.exe scripts/seed_demo.py --network localhost

# 3) Повний 17-кроковий головний сценарій (+ опційний --include-incident-demo для pause/replaceOracle/unpause)
.\.venv\Scripts\python.exe scripts/run_demo.py --network localhost --include-incident-demo
```

### 4. Запуск усіх автоматизованих тестів

```powershell
# Смартконтракти (58 тестів Hardhat/Mocha)
npm --prefix contracts run test

# Python-тести (32 тести: модульні, локальний EIP-1559 підпис та живі інтеграційні тести)
.\.venv\Scripts\python.exe -m pytest backend/tests oracle/tests -v

# Перевірка цілісності датасету ЛР №1
.\.venv\Scripts\python.exe -B generate_data.py --check
```

## Запуск PostgreSQL 18 і тестів БД (ЛР №3, `LAB3-06`)

Цей розділ і наступні нативні рецепти ЛР №3 призначені для запуску окремих компонентів та їхніх тестів.

Мінімальний локальний контейнер PostgreSQL `18` (`postgres:18-alpine`, фактично перевірено `18.7`) із постійним Docker volume (`hybrid_storage_pg18_data`), обмеженням доступу лише на `127.0.0.1` та окремою тестовою БД `image_storage_test`:

1. Скопіюйте `.env.example` у локальний `.env` (файл у `.gitignore`) і задайте реальний пароль у `POSTGRES_PASSWORD`, `DATABASE_URL` та `TEST_DATABASE_URL` *(у Windows, якщо порт `5432` зарезервований Hyper-V, встановіть `POSTGRES_PORT=5433` і відповідний порт у `DATABASE_URL` / `TEST_DATABASE_URL`)*.
2. Запустіть контейнер і дочекайтеся статусу `healthy`:

```powershell
docker compose --env-file .env -f docker/docker-compose.postgres.yml up -d --wait
docker ps --filter "name=hybrid-storage-postgres"
```

3. Ідемпотентно ініціалізуйте схему (9 таблиць `backend/db/schema.sql`) та запустіть тести реальної БД (використовується виключно `TEST_DATABASE_URL` із захистом від випадкового запуску проти робочої БД):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-lab3.txt
.\.venv\Scripts\python.exe -c "from pathlib import Path; from backend.blockchain_client import load_env_file; from backend.db import init_schema; load_env_file(Path('.env')); init_schema()"
.\.venv\Scripts\python.exe -m pytest backend/tests/test_db_layer.py -v
```

## Запуск реального ML-оракула (ЛР №3, `LAB3-07`)

Реальний request-driven сервіс-оракул (`oracle/{reports,preparation,service}.py`) працює **виключно на локальній Hardhat Network (`chainId=31337`)**, завантажує заморожену модель LightGBM `lgbm_11` через перевірку SHA-256 (`ml/persistence.py`), зберігає прогноз (`ml_forecasts`) і завдання (`oracle_jobs`) у PostgreSQL `18`, закріплює канонічний JSON-звіт v2.0 в IPFS Kubo та підписує транзакцію `CacheAuditRegistry.publishAudit` локально ключем `ORACLE_PRIVATE_KEY` зі змінних середовища.

Передумови: запущені PostgreSQL `18` (`hybrid-storage-postgres`), локальний IPFS Kubo (`127.0.0.1:5001`), локальний вузол Hardhat (`npm --prefix contracts run node`), виконано `deploy:local` і `scripts/seed_demo.py --network localhost`, а `DATABASE_URL`, `TEST_DATABASE_URL` та `ORACLE_PRIVATE_KEY` задано у змінних середовища або локальному `.env` (детальніше — в `oracle/README.md`).

```powershell
# 1) Перший запуск CLI-демонстрації (режим synthetic_demo, VAL_SELECT 2026-10-05, image #1 <-> dataset #783)
.\.venv\Scripts\python.exe -m oracle.service --mode synthetic_demo --image-id 1 --dataset-image-id 783 --forecast-date 2026-10-05 --should-cache true --decision-source operator_demo

# 2) Повторний запуск із тими самими параметрами (ідемпотентний: job_created=false, reused_existing_audit=true)
.\.venv\Scripts\python.exe -m oracle.service --mode synthetic_demo --image-id 1 --dataset-image-id 783 --forecast-date 2026-10-05 --should-cache true --decision-source operator_demo

# 3) Тести реального ML-оракула (unit + fault-injection + регресії LAB3-07R + live E2E)
.\.venv\Scripts\python.exe -m pytest oracle/tests/test_oracle_service.py -v
```

## Запуск RAM-кешу, Cache Planner і симулятора стратегій (ЛР №3, `LAB3-08`)

Потокобезпечний `RAMCache` (`OrderedDict` + `threading.Lock`, суворий облік місткості `НФВ-04`, fail-closed перевірка `hasAccess` навіть на cache hit), `Cache Planner` (верифікована LightGBM `lgbm_11`, density-ранжування `predicted_count / encrypted_size_bytes`, точний бюджет `НФВ-03` за минулими завершеними добами, graceful fallback на LRU, узгоджена публікація `decision_source="cache_planner"` через `OracleService`) та офлайн-симулятор 5 стратегій (`LRU`, `Persistence (lag1)`, `Poisson Regression`, `Random Forest`, `LightGBM`):

```powershell
# 1) Офлайн-симуляція 5 стратегій на замороженому TEST (14 діб, seed=42, експорт JSON і CSV)
.\.venv\Scripts\python.exe -m backend.cache.simulator --output-dir runtime/cache-sim

# 2) Відтворюване live CLI-демо на виділеному локальному Hardhat + IPFS Kubo + PostgreSQL 18
#    (prefetch -> перший user hit із RAM -> перевірка SHA-256 -> відмова без доступу -> Oracle audit)
.\.venv\Scripts\python.exe scripts/run_lab3_08_demo.py --run-tests

# 3) Окремий запуск Cache & Concurrency тестів (потрібен TEST_DATABASE_URL)
.\.venv\Scripts\python.exe -m pytest backend/tests/test_ram_cache.py backend/tests/test_cache_concurrency.py -v
```

## Запуск серверного FastAPI (ЛР №3, `LAB3-09A..D`)

Для підключення UI використовуйте локальний FastAPI на `http://127.0.0.1:8000` і схеми з `/openapi.json`. Формати ідентифікаторів, роботу з токеном, заголовки файлів та обробку помилок описано в [розділі 7.4 специфікації](docs/lab3/specification.md). Шлях до маніфесту `deploy:local` можна задати через `LOCAL_DEPLOYMENT_OUTPUT`. Типовий шлях залишається `runtime/local-deployment.json`.

На підтапах `LAB3-09A` і `LAB3-09B` реалізовано серверну основу HTTP API та роботу із зображеннями (`backend/api/`: валідація конфігурації з `API_WORKERS=1` і обов’язковим секретом сесій `API_AUTH_SECRET`, lifespan, `GET /api/health`, EIP-191 автентифікація `/api/auth/{nonce,verify,me}`, каталог і деталі `GET /api/images`, `GET /api/images/{image_id}`, некастодіальне завантаження `POST /api/images/prepare` → транзакція гаманця `registerImage` → `POST /api/images/confirm`, fail-closed видача `GET /api/images/{image_id}/content` із `RAM → IPFS → Cold`, перевірка `POST /api/images/{image_id}/verify-integrity`, OpenAPI `/docs` і `/openapi.json`):

1. Переконайтеся, що запущені PostgreSQL `18` (`hybrid-storage-postgres`), локальний IPFS Kubo (`127.0.0.1:5001`), локальний вузол Hardhat (`127.0.0.1:8545`) та виконано `npm --prefix contracts run deploy:local`.
2. Згенеруйте локальний високоентропійний секрет сесій (≥ 32 символи, без запису в Git) і вкажіть його в `API_AUTH_SECRET` у локальному `.env` або змінних середовища (ніколи не залишайте placeholder `CHANGE_ME_LOCAL_SESSION_SECRET` і не перезаписуйте наявний ключ Sepolia у `.env`):

```powershell
# Одноразова генерація локального API_AUTH_SECRET (збережіть лише локально)
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

3. Запустіть Uvicorn в однопроцесному режимі (`--workers 1`, обов’язково для in-process `RAMCache`):

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.api.app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

4. Відкрийте у браузері Swagger UI: **`http://127.0.0.1:8000/docs`** (схема OpenAPI: `http://127.0.0.1:8000/openapi.json`, стан сервісів: `http://127.0.0.1:8000/api/health`).
5. Самостійна перевірка завантаження й скачування через Swagger UI + локальний гаманець:
   - Викличте `GET /api/auth/nonce?address=<адреса_власника>`, підпишіть поле `message` локальним гаманцем (EIP-191), передайте `{address, signature, nonce}` у `POST /api/auth/verify` і вставте отриманий `access_token` у кнопку **Authorize (`BearerAuth`)** у Swagger UI.
   - Викличте `POST /api/images/prepare` (multipart JPEG/PNG/WebP ≤ 10 МіБ) → отримайте `upload_id`, `cid`, `original_hash` і `registry_address`.
   - Підпишіть транзакцію `ImageRegistry.registerImage(cid, original_hash)` локальним гаманцем власника та отримайте `tx_hash`.
   - Викличте `POST /api/images/confirm` із `{upload_id, tx_hash}` → перевірте появу запису в `GET /api/images` та завантажте файл через `GET /api/images/{image_id}/content` (перевірте заголовки `Cache-Control: no-store`, `X-Storage-Source`, `X-Original-SHA256`) або перевірте цілісність через `POST /api/images/{image_id}/verify-integrity`.
6. Самостійна перевірка ML, SHAP, Cache, Oracle та Audit (`LAB3-09C`) через Swagger UI:
   - Відкрийте `GET /api/ml/models` (порівняння 4 заморожених моделей) та `GET /api/cache/simulation` (`?format=json` або `?format=csv`).
   - Авторизуйтеся гаманцем оператора (`DEFAULT_ADMIN_ROLE` або `ORACLE_ROLE`) через `/api/auth/{nonce,verify}` → **Authorize (`BearerAuth`)**.
   - Викличте `POST /api/ml/predict`, `GET /api/ml/predictions/{image_id}`, `POST /api/cache/plan/execute`, `GET /api/cache/analytics`, `POST /api/oracle/publish`, `GET /api/oracle/jobs`, а потім публічні `GET /api/audit/reports/{audit_id}` і `POST /api/audit/reports/{audit_id}/verify`.
7. Запуск автотестів API `LAB3-09A..C` (`19` тестів на реальній `image_storage_test`) та живих HTTP E2E-сценаріїв (`14` і `17` кроків):

```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests/test_api_auth_health.py backend/tests/test_api_images.py backend/tests/test_api_ml_cache_oracle.py -v
.\.venv\Scripts\python.exe scripts/run_lab3_09b_live_e2e.py --port 8000
.\.venv\Scripts\python.exe scripts/run_lab3_09c_live_e2e.py --port 8000
```

### Перевірка сповіщень через Swagger UI

Індексатор запускається разом з однопроцесним FastAPI. `EVENT_INDEXER_ENABLED` типово має значення `true`, а `INDEXER_POLL_INTERVAL_SECONDS` — `3` (допустимі цілі значення від 1 до 60). Події читаються з підтверджених блоків і записуються в PostgreSQL разом із контрольною точкою. Правила доставки за подіями описано в [розділі 8 специфікації](docs/lab3/specification.md).

1. На локальній мережі `31337` зареєструйте зображення й увімкніть продаж через `AccessPayment.setSale`. Підтвердьте покупку `buyAccess` іншим локальним гаманцем.
2. Після найближчого циклу опитування авторизуйтеся у Swagger UI окремо як власник і покупець. Для кожного гаманця викличте `GET /api/notifications?unread_only=true`. Обидві відповіді міститимуть `AccessPurchased` з однаковим `tx_hash` та окремими `notification_id`.
3. Для одного гаманця викличте `POST /api/notifications/{notification_id}/read` зі своїм ідентифікатором. Повторний виклик залишає `is_read=true`. Спроба з ідентифікатором іншого гаманця повертає `404`.
4. Викличте `POST /api/notifications/read-all`. Перевірте `marked_read` та `unread_count`, а потім перегляньте історію через `GET /api/notifications` без фільтра.

Автоматизована перевірка використовує `TEST_DATABASE_URL` для локальної `image_storage_test` з виділеною тестовою роллю. Для живого сценарію порти `5001`, `8545` і вибраний порт FastAPI мають бути вільними. Сценарій сам запускає ізольований Kubo та Hardhat і зберігає санітизовані докази у `runtime/api/lab3_09d_live_e2e_evidence.json`.

```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests/test_api_notifications_indexer.py -v
.\.venv\Scripts\python.exe scripts/run_lab3_09d_live_e2e.py --port 8000
```

## Браузерний інтерфейс (`LAB3-10`)

Vite запускає `Hybrid Storage` за адресою [http://127.0.0.1:5173/](http://127.0.0.1:5173/). Вісім екранів використовують фактичні дані API та блокчейну. Інтерфейс підтримує вхід EIP-191, реєстрацію й купівлю, перевірку SHA-256, прогнози TreeSHAP, аналітику кешу, аудит і сповіщення. Інструкції запуску, тестового стенда та ручної перевірки MetaMask наведені в [інструкції frontend](frontend/README.md).

## Запуск ЛР №3 у Docker Compose

Потрібні Docker Engine з Compose v2.30+ (на Windows — Docker Desktop із Linux containers), Python 3.14 для підготовки конфігурації та ML-пакета, приблизно 5 ГБ вільного місця й доступ до реєстрів образів і залежностей під час першої збірки. Пакети Python і Node.js встановлюються всередині образів. Для ручної перевірки гаманця потрібен окремий профіль браузера з MetaMask.

1. Відкрийте корінь потрібної версії проєкту.
2. Завантажте `lab3-ml-lgbm-11-v1.zip` з [версіонованого GitHub Release](https://github.com/BluffBatton/hybrid-image-storage/releases/tag/lab3-ml-lgbm-11-v1). Чистий клон не містить комплекту. Очікуваний SHA-256 — `a3702492554f0ae32a54369fba4d19dad11883772858945d002c976fcb437b1a`. Команда нижче перевіряє архів за [індексом пакета](ml/frozen_package.json), а потім перевіряє кожен файл перед розпакуванням. Якщо каталог `ml/artifacts/` уже існує, використайте `python -B -m scripts.lab3_artifacts verify-files ml/artifacts` або вкажіть новий шлях через `--directory` і `LAB3_ML_ARTIFACTS`.
3. Згенеруйте окремий локальний файл конфігурації. Збережіть його для повторного запуску з тими самими томами PostgreSQL.

```sh
mkdir -p runtime
curl -fL -o runtime/lab3-ml-lgbm-11-v1.zip https://github.com/BluffBatton/hybrid-image-storage/releases/download/lab3-ml-lgbm-11-v1/lab3-ml-lgbm-11-v1.zip
python -B -m scripts.lab3_artifacts unpack runtime/lab3-ml-lgbm-11-v1.zip
python -B -m scripts.setup_lab3 --env-file .env.lab3-compose
docker compose --env-file .env.lab3-compose up --build
```

Для окремого стенда додайте до команди налаштування `--slot N` (1–254) і вкажіть новий env-файл. Використовуйте цей файл у всіх командах Compose. Слот задає назву проєкту й п’ять портів. Підмережа LAB3_SUBNET застосовується лише через додатковий мережевий файл Compose.

Для фонового запуску додайте `-d --wait`. `docker compose --env-file .env.lab3-compose ps -a` має показати п’ять healthy сервісів і два одноразові процеси з кодом 0. `deploy` готує перевірений публічний маніфест контрактів. Після перевірки PostgreSQL, Kubo, Hardhat і заморожених артефактів запускається FastAPI з одним воркером. У ньому працюють RAMCache, Event Indexer та OracleService. `seed` проходить звичайний upload/confirm, створює один синтетичний приклад і публікує його аудит для реєстрації SHA-256 `lgbm_11`. Для окремої браузерної перевірки створіть інший Compose-проєкт з опцією `setup_lab3 --empty`.

У Windows PowerShell для завантаження використайте `curl.exe` з тими самими аргументами.

| Компонент | Адреса |
|---|---|
| Hybrid Storage | http://127.0.0.1:5190 |
| Swagger UI | http://127.0.0.1:8120/docs |
| Readiness API | http://127.0.0.1:8120/api/health |
| Hardhat Local, chain ID 31337 | http://127.0.0.1:8560 |

Порти прив’язані до loopback. PostgreSQL і адміністративний API Kubo доступні лише в мережі стандартного Compose-проєкту. Окремий тестовий override додає loopback-порти. Kubo працює offline. Для окремих копій задайте інший project name через `-p`, а `LAB3_WEB_PORT`, `LAB3_API_PORT` і `LAB3_RPC_PORT` вкажіть у локальному файлі конфігурації. Вони визначають адреси в браузері й CORS одночасно. Після зміни портів перебудуйте frontend.

### Дані, повторний запуск і локальний Hardhat

Ізольовані іменовані томи зберігають PostgreSQL, IPFS, холодні копії та ключі файлів, публічний маніфест і окремий локальний ключ оракула. ML-пакет монтується лише для читання. Для зміни `OPERATOR_ADDRESSES` застосуйте налаштування лише до API через `up -d --wait --no-deps api` із фактичними іменем проєкту й env-файлом. RAM-кеш порожніє після перестворення API. [Команда й перевірка ролі](frontend/README.md#ручна-перевірка-metamask-на-compose)

Щоб тимчасово зупинити UI й API зі збереженням активного Hardhat, використайте `docker compose --env-file .env.lab3-compose stop frontend api`. Якщо Hardhat, PostgreSQL і Kubo працюють, відновіть лише ці два сервіси командою `docker compose --env-file .env.lab3-compose up -d --wait --no-deps api frontend`.

Hardhat втрачає стан після перезапуску свого процесу. FastAPI перевіряє ідентифікатор процесу, квитанції deployment, bytecode і підписанта оракула. Застарілий deployment блокує роботу API. Щоб свідомо створити новий локальний deployment, застосуйте до **того самого** Compose-проєкту:

```sh
docker compose --env-file .env.lab3-compose stop api frontend
docker compose --env-file .env.lab3-compose up -d --wait hardhat
docker compose --env-file .env.lab3-compose run --rm --no-deps deploy node lab3-chain.mjs deploy reinitialize
docker compose --env-file .env.lab3-compose up -d --wait
```

Попередній маніфест архівується. Новий deployment отримує іншу область PostgreSQL і сховища. Старі записи, ключі й об’єкти залишаються в томах, але попередні права доступу не переносяться на нову мережу. Зберігайте файл конфігурації разом із його томами. Якщо seed зупинився між on-chain реєстрацією і підтвердженням, перевірте квитанцію та незавершене завантаження перед повтором.

### Перевірки та діагностика

- `docker compose --env-file .env.lab3-compose ps -a`, `/api/health` та `/openapi.json` показують стан сервісів і API. Для перевірок ЛР №3 скористайтеся [порядком CI](.github/workflows/ci.yml), який будує окремі стенди для регресії та браузера.
- **Docker недоступний.** Запустіть Docker Desktop або Docker Engine і перевірте `docker version`. **Порт зайнято.** Виберіть вільні порти в локальній конфігурації та перебудуйте стек.
- **ML-файл відсутній або пошкоджений.** Перевірте `ml/artifacts/` командою `verify-files`, відновіть погоджений пакет. Артефакти не потрібно перенавчати.
- **PostgreSQL не готовий.** Перевірте стан контейнера і відповідність файлу конфігурації тому, з якого він був створений. Заміна пароля в env-файлі не змінює пароль у наявній БД.
- **Kubo не готовий.** Перевірте стан сервісу `ipfs` та його том. API в контейнері користується `http://ipfs:5001/api/v0`.
- **Помилка CORS чи MetaMask.** Відкривайте frontend за адресою, що відповідає `LAB3_WEB_PORT`, і використовуйте актуальні RPC URL та chain ID 31337. Для застарілого маніфесту виконайте явну переініціалізацію за інструкцією вище.
- Ручне приймання MetaMask завершено. Hosted CI для коміту реалізації LAB3-12 пройшов усі 6 задач для push і pull request. [Інструкція MetaMask](frontend/README.md#ручна-перевірка-metamask-на-compose) · [Результати приймання](docs/lab3/progress.md#закриття-ручного-приймання-metamask-2026-12-01)

## Розгортання та верифікація в Ethereum Sepolia

> **Статус:** усі три контракти розгорнуто в Ethereum Sepolia (`chainId = 11155111`), код верифіковано на Sepolia Etherscan (`Solidity v0.8.38+commit.1835d247`, `evmVersion: cancun`, `optimizer: 200`), виконано `seed`, повний 17-кроковий `demo` та аварійний сценарій `pause → replaceOracle → unpause → restoreOracle`. Детальний перелік транзакцій наведено у `docs/lab2/sepolia-deployment.md`, публічний маніфест — у `contracts/deployments/sepolia.json`.

### 1. Отримання тестового Sepolia ETH (faucet)

Використовуйте **лише окремі тестові гаманці без реальних коштів** (ніколи не використовуйте стандартні приватні ключі Hardhat або основний гаманець):

- Google Cloud Web3 Faucet: https://cloud.google.com/application/web3/faucet/ethereum/sepolia
- Alchemy Sepolia Faucet: https://www.alchemy.com/faucets/ethereum-sepolia
- Ethereum Sepolia PoW Faucet: https://sepolia-faucet.pk910.de/

Поповніть тестовим Sepolia ETH гаманці `deployer/owner`, `buyer` (потрібен для `buyAccess` + комісії газу) та `oracle` (потрібен для `publishAudit`).

### 2. Налаштування локального `.env`

Скопіюйте `.env.example` у локальний `.env` (файл у `.gitignore`, **ніколи не комітьте `.env`**) і заповніть:

- `SEPOLIA_RPC_URL` — HTTPS JSON-RPC URL тестової мережі Sepolia (Alchemy / Infura / QuickNode тощо);
- `ETHERSCAN_API_KEY` — API-ключ Etherscan для верифікації вихідного коду;
- `SEPOLIA_PRIVATE_KEY` — приватний ключ тестового гаманця `deployer`/`admin` (і за замовчуванням `pauser`/`owner`, якщо окремі ключі не задані);
- `ORACLE_PRIVATE_KEY` — приватний ключ окремого тестового гаманця оракула;
- `BUYER_PRIVATE_KEY` — приватний ключ окремого тестового гаманця покупця (має відрізнятися від `owner`).

### 3. Розгортання, верифікація та демонстрація в Sepolia

```powershell
# 1) Розгортання в Sepolia (створює публічний маніфест contracts/deployments/sepolia.json без секретів;
#    повторний запуск відхиляється без CONFIRM_OVERWRITE=true)
npm --prefix contracts run deploy:sepolia

# 2) Верифікація всіх трьох контрактів на Sepolia Etherscan
npm --prefix contracts run verify:sepolia

# 3) Наповнення демо-даними (потрібен локальний IPFS Kubo)
.\.venv\Scripts\python.exe scripts/seed_demo.py --network sepolia

# 4) Проходження головного 17-крокового сценарію в Sepolia
.\.venv\Scripts\python.exe scripts/run_demo.py --network sepolia
```

### Контракти в мережі Ethereum Sepolia (`chainId = 11155111`)

| Контракт | Адреса в Sepolia | Статус верифікації |
|---|---|---|
| `ImageRegistry` | `0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De` | [Верифіковано на Sepolia Etherscan](https://sepolia.etherscan.io/address/0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De#code) |
| `AccessPayment` | `0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5` | [Верифіковано на Sepolia Etherscan](https://sepolia.etherscan.io/address/0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5#code) |
| `CacheAuditRegistry` | `0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88` | [Верифіковано на Sepolia Etherscan](https://sepolia.etherscan.io/address/0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88#code) |

## Автоматична перевірка якості (GitHub Actions CI)

Конфігурацію CI визначено у `.github/workflows/ci.yml` (додаткове завдання `OPT-6` ЛР №2; без фіктивного статусного бейджа до реального запуску в GitHub Actions).

- **Події запуску:** `push` у всі гілки, `pull_request` та ручний запуск `workflow_dispatch` (без фільтрів шляхів, із мінімальними правами `contents: read` і без секретів).
- **Перевірки (5 окремих jobs на `ubuntu-24.04`):**
  1. `dataset` — перевірка цілісності датасету ЛР №1 (`python -B generate_data.py --check`);
  2. `contracts-hardhat` — `npm ci`, `tsc --noEmit`, `compile`, 58 Mocha-тестів, Hardhat coverage та поріг Line Coverage ≥ 85% (`scripts/ci/check_lcov.py`);
  3. `contracts-foundry` — Foundry `v1.10.1` (із перевіркою SHA-256), unit/branch-тести, 8 fuzz-тестів (`1 000` runs), 4 інваріанти `INV-01..INV-04` (`256 × 64`, `fail_on_revert = true`), `forge coverage` та пороги Line ≥ 85% і Branch ≥ 85%;
  4. `security-slither` — ізольований Slither `0.11.6` (`requirements-security.txt`) і перевірка відсутності `High`/нових нерозібраних зауважень (`scripts/ci/check_slither.py`);
  5. `python-integration` — живі локальні вузли Hardhat Network і IPFS Kubo `0.43.1` (із перевіркою SHA-512), `deploy:local` та всі 32 Python-тести (`python -m pytest backend/tests oracle/tests -v`).
- **Критерії успішності:** усі 5 jobs завершуються з кодом `0`, Line і Branch Coverage production-контрактів ≥ 85%, у Slither 0 `High` і 0 нових нерозібраних зауважень, жоден тест не пропущено.
- **Перегляд результатів і артефактів:** у вкладці **Actions → Lab 2 Blockchain CI** в інтерфейсі GitHub доступні журнали кожного job та артефакти (термін зберігання 14 днів): `hardhat-coverage-lcov`, `foundry-coverage-and-fuzz`, `slither-security-reports`, `python-test-results` (і знеособлені логи при помилці).
- **Локальне відтворення:** детальні команди наведено у `contracts/README.md`, `backend/README.md` та `oracle/README.md`.

## Умови поширення даних

Синтетичні CSV у `data/raw/` та `data/processed/` позначено CC0 1.0 Universal (CC0-1.0).
Зовнішні журнали, персональні дані та сторонні зображення не використовуються.
Повний текст наведено у `data/LICENSE`: https://creativecommons.org/publicdomain/zero/1.0/.
Це позначення стосується CSV; ліцензію для програмного коду й документації ним не встановлено.

## Використання ШІ

ШІ використовувався для допомоги з підготовкою генератора, ноутбука та структури репозиторію.
Результати аналізу перевіряються за CSV, контрольними хешами та повторним виконанням ноутбука.
Перед поданням звіту команда уточнює декларацію відповідно до фактично виконаної роботи.
