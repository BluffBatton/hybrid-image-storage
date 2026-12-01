# Сервіс-оракул (`oracle/`)

> **Поточний стан:**
> - **Реалізовано й укріплено реальний ML-оракул ЛР №3** (`oracle/reports.py`, `oracle/preparation.py`, `oracle/service.py`, `oracle/tests/test_oracle_service.py` — `14` тестів, та відтворюваний скрипт `scripts/run_lab3_07_live_suite.py`), що поєднує верифіковану заморожену модель LightGBM `lgbm_11`, PostgreSQL `18.7`, IPFS Kubo `0.43.1` та існуючий контракт `CacheAuditRegistry` на локальній Hardhat Network (`chainId=31337`) без змін Solidity.
> - **Збережено без змін** заглушку ЛР №2 (`oracle/mock_oracle.py`) та всі 8 її тестів (`oracle/tests/test_mock_oracle.py`).
> - Оракул інтегровано з FastAPI, Cache Planner, Event Indexer і фронтендом. Повний стенд запускається через [Docker Compose](../README.md#запуск-лр-3-у-docker-compose). Нативні CLI-команди нижче призначені для окремої перевірки оракула і відтворення ЛР №2.

## 1. Структура

### Реальний ML-оракул (ЛР №3, `LAB3-07`)
- `oracle/reports.py` — канонічна серіалізація JSON v2.0 (`allow_nan=False`, `sort_keys=True`, UTF-8, LF), пряме кодування 32-байтного SHA-256 моделі у `bytes32` (`model_sha256_to_bytes32`), масштабування `Decimal` (`ROUND_HALF_UP`, `×100` → `uint32`), валідація безпечного `deployment_id`, незмінний запис локальних артефактів (`write_immutable_artifacts`) та 11-польна перевірка позаланцюгового звіту проти `CacheAuditRegistry.getAudit(auditId)` (`verify_offchain_report_against_audit`).
- `oracle/preparation.py` — завантаження замороженої `lgbm_11` строго через `ml/persistence.py` (перевірка SHA-256 до десеріалізації + `EXPECTED_PRODUCTION_MODEL_SHA256`), чітке розділення режимів `live_runtime` (PostgreSQL `access_log` із метаданими cold-start) та `synthetic_demo` (незмінний `data/processed/daily_features.csv`, обмежений за замовчуванням діапазоном `VAL_SELECT` `2026-10-05..2026-10-11` без доступу до `TEST` і без `target_count`), збереження прогнозу в `ml_forecasts` та ідемпотентна постановка в `oracle_jobs`.
- `oracle/service.py` — request-driven воркер `OracleService` (один воркер на розгортання з lease-fencing, local-only guard `chainId == 31337`, ключ `ORACLE_PRIVATE_KEY` виключно з env, локальний EIP-1559 підпис із перевіркою відновленого підписанта/`keccak256`/`nonce`/`chainId`/`to`, `COMMIT` підписаних байтів у PostgreSQL **до** `send_raw_transaction`, обмежений exponential backoff retry, pre-broadcast/post-restart reconciliation через `getAuditId(reportHash)` / receipt / mempool навіть при `attempts == max_attempts`, окреме розрізнення `blocked_paused` і `failed_permanent`) + відтворюваний CLI `python -m oracle.service`.
- `oracle/tests/test_oracle_service.py` — 8 комплексних тестів (модульні, захист від підміни моделі/звіту, local-only guard, fault-injection проти реального PostgreSQL 18.7 та живий E2E проти PostgreSQL + Kubo + Hardhat з перевіркою ідемпотентності).

### Заглушка оракула (ЛР №2, збережено без змін)
- `oracle/mock_oracle.py` — детермінована заглушка `mock-v1.0` для сценаріїв ЛР №2 (`scripts/run_demo.py`).
- `oracle/tests/test_mock_oracle.py` — 6 модульних + 2 живих інтеграційних тести ЛР №2.

Повторно використовуються `backend/blockchain_client.py` (ABI напряму з `contracts/artifacts/`), `backend/ipfs_client.py`, `backend/crypto_storage.py`, `backend/db/` і `ml/inference.py` / `ml/persistence.py` без дублювання коду.

## 2. Формат вхідних даних та JSON-звіту реального ML-оракула (`schemaVersion: "2.0"`)

- **Вхідний JSON (`runtime/oracle/<chain_id>/<deployment_id>/input_<idempotency_prefix>.json`):**
  - `schemaVersion: "2.0"`, `chainId`, `deploymentId`, `contracts: {imageRegistry, cacheAuditRegistry}`, `onchainImageId`, `mode` (`"live_runtime"` | `"synthetic_demo"`), `featureSource`, `forecastDate`, `periodStart`, `periodEnd`, `features: {lag1, lag2, lag7, mean7, weekday}` (строго без `target_count`), а також `datasetImageId` (у `synthetic_demo`) або `historyMetadata` (у `live_runtime`).
  - `inputDataHash` = `SHA-256` точних канонічних UTF-8 байтів `input_*.json`.
- **Позаланцюговий JSON-звіт (`runtime/oracle/<chain_id>/<deployment_id>/report_<idempotency_prefix>.json` → `ipfs://<CID>`):**
  - містить метадані скоупу й ознак, `inputDataHash`, `model: {modelId, configId, algorithm, modelSha256}`, `prediction: {rawPrediction, predictedCount, predictionScale: 100, predictedRequestsScaled, clippedToZero, interval: {low, high, nominalCoverage: 0.8, stratum}}`, `shap: {baseValue, additivityError, contributions[5]}` та явне рішення кешування `cachingDecision: {shouldCache, decisionSource}` (`"cache_planner"` | `"operator_demo"`).
  - Не містить поля `reportHash` усередині себе (`reportHash` = `SHA-256` точних байтів звіту), не містить локальних шляхів ФС і секретів.
- **Кодування `modelVersion` у `bytes32`:**
  - У реальному ML-оракулі: рівно 32 сирі байти `SHA-256` файлу `lightgbm_best.joblib` (`0xd63a60414b0cea5ca2d82f23e13b227db1650fff9e90baefd6f2ddd6f8d07abc`). Перша публікація `publishAudit` автоматично реєструє версію в `CacheAuditRegistry` (`isModelRegistered == True`) без змін Solidity.
  - У збереженому `oracle/mock_oracle.py`: null-padded ASCII-рядок `"mock-v1.0"` (без змін).

## 3. Порядок запуску

### Реальний ML-оракул (`LAB3-07`, лише локальний Hardhat `chainId=31337`)

Передумови: запущені PostgreSQL `18` (`docker compose --env-file .env -f docker/docker-compose.postgres.yml up -d --wait`), нативний IPFS Kubo (`127.0.0.1:5001`), локальний вузол Hardhat (`npm --prefix contracts run node`), виконано `npm --prefix contracts run deploy:local` і `scripts/seed_demo.py --network localhost`, у змінних середовища або `.env` задано `DATABASE_URL`, `TEST_DATABASE_URL` і `ORACLE_PRIVATE_KEY` (ключ локального акаунта оракула Hardhat).

```powershell
# 1) Перший запуск CLI-демонстрації (режим synthetic_demo, VAL_SELECT 2026-10-05)
.\.venv\Scripts\python.exe -m oracle.service --mode synthetic_demo --image-id 1 --dataset-image-id 783 --forecast-date 2026-10-05 --should-cache true --decision-source operator_demo

# 2) Повторний запуск із тими самими параметрами (підтвердження ідемпотентності без дублювання tx)
.\.venv\Scripts\python.exe -m oracle.service --mode synthetic_demo --image-id 1 --dataset-image-id 783 --forecast-date 2026-10-05 --should-cache true --decision-source operator_demo

# 3) Усі тести реального ML-оракула (модульні + PostgreSQL fault-injection + регресії LAB3-07R + живий E2E)
.\.venv\Scripts\python.exe -m pytest oracle/tests/test_oracle_service.py -v
```

### Mock Oracle ЛР №2 (збережено для зворотної сумісності)

```powershell
# Єдина 17-крокова демонстрація ЛР №2 (localhost або sepolia)
.\.venv\Scripts\python.exe scripts/run_demo.py --network localhost

# Автономна демонстрація Mock Oracle (локальна мережа)
.\.venv\Scripts\python.exe -m oracle.mock_oracle

# Усі тести Mock Oracle ЛР №2
.\.venv\Scripts\python.exe -m pytest oracle/tests/test_mock_oracle.py -v
```

## 4. Межі довіри, безпека та обмеження

- Публікація запису в `CacheAuditRegistry` від адреси з `ORACLE_ROLE` засвідчує **походження** запису, часову мітку `publishedAt`, SHA-256 версію моделі, хеш вхідних даних та незмінність звіту, але **не доводить** фізичне перебування файлу в RAM-кеші.
- `ORACLE_PRIVATE_KEY` зчитується виключно зі змінних середовища / `.env`, не передається через аргументи командного рядка і не логується.
- На етапі `LAB3-07` реальний ML-оракул примусово відхиляє нелокальні мережі (`chainId != 31337`), щоб виключити масові експериментальні транзакції у Sepolia чи Mainnet.
- `oracle/service.py` не ухвалює фіктивних рішень кешування за хардкодним порогом: `should_cache` завжди передається явно разом із `decision_source` (`cache_planner` або `operator_demo`).
