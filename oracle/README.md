# Заглушка сервісу оракула (`oracle/`)

> Поточний стан (ЛР №2): реалізовано відтворювану Python-заглушку оракула (`oracle/mock_oracle.py`) та тести `pytest` (`oracle/tests/test_mock_oracle.py`) для публікації тестових прогнозів і позаланцюгових JSON-звітів у `CacheAuditRegistry` без реального навчання Random Forest/LightGBM, PostgreSQL і фізичного RAM-кешу (заплановано для ЛР №3–4).

## 1. Структура

- `oracle/mock_oracle.py` — формування вхідних ознак із датасету ЛР №1 (`data/processed/daily_features.csv`), детермінована побудова mock-звіту, обчислення SHA-256 за точними байтами файлів, завантаження звіту в IPFS Kubo (`ipfs://<CID>`), публікація в `CacheAuditRegistry` через `web3.py`, перевірка квитанції (`status == 1`), події `AuditPublished`, повторне читання `AuditRecord` і перевірка цілісності звіту.
- `oracle/tests/test_mock_oracle.py` — 6 модульних тестів + 2 живих інтеграційних тести проти Kubo та Hardhat Network.

Повторно використовуються `backend/blockchain_client.py` (ABI напряму з `contracts/artifacts/`), `backend/ipfs_client.py` і функції SHA-256 з `backend/crypto_storage.py` без дублювання коду.

## 2. Формат вхідних даних та JSON-звіту

- **Вхідні дані (`runtime/oracle/input_*.json`):** беруться лише історичні ознаки завершених діб (`lag1`, `lag2`, `lag7`, `mean7`, `weekday`, `date`, `split`) із `data/processed/daily_features.csv` **без** `target_count`; явно зберігається відповідність між `datasetImageId` і реально зареєстрованим on-chain `onchainImageId`. `inputDataHash` обчислюється як SHA-256 точних байтів збереженого JSON-файлу (канонічна серіалізація: `sort_keys=True, indent=2`, LF).
- **Позаланцюговий JSON-звіт (`runtime/oracle/report_*.json` → `ipfs://<CID>`):** містить `schemaVersion`, `mode: "mock"`, `scenarioType: "retrospective_demo"`, `mockDisclaimer`, `imageId`, `datasetSource`, `modelVersion: "mock-v1.0"`, `periodStart`, `periodEnd`, `predictionScale: 100`, `predictedRequestsScaled` (`uint32`, фіксована кома через `Decimal`, без `float`), `shouldCache` та `inputDataHash`. Демонстраційна дата `2026-10-05` є **ретроспективним відтворенням** історичного запису набору даних ЛР №1, а не прогнозом на наступну добу відносно `publishedAt`. Під час верифікації (`verify_published_report`) перевіряються не лише SHA-256 звіту й вхідних даних, а й узгодженість полів JSON із полями on-chain `AuditRecord`.
- **Кодування `modelVersion` у `bytes32`:** UTF-8 рядок довжиною `1..31` байт без нульових байтів усередині, доповнений `0x00` праворуч до 32 байтів (`ljust(32, b"\x00")`, повна еквівалентність `ethers.encodeBytes32String` / `decodeBytes32String`).

## 3. Порядок запуску

Передумови: запущені нативний IPFS Kubo (`127.0.0.1:5001`), локальний вузол Hardhat (`npm --prefix contracts run node`) і виконано локальне розгортання (`npm --prefix contracts run deploy:local`).

```powershell
# Єдина 17-крокова демонстрація всієї системи разом із Mock Oracle (localhost або sepolia)
.\.venv\Scripts\python.exe scripts/run_demo.py --network localhost

# Автономна демонстрація публікації тестового прогнозу та перевірки цілісності звіту (локальна мережа)
.\.venv\Scripts\python.exe -m oracle.mock_oracle

# Модульні тести оракула (без Kubo/Hardhat)
.\.venv\Scripts\python.exe -m pytest oracle/tests/test_mock_oracle.py -k "not test_integration" -v

# Усі тести оракула разом із живими інтеграційними (потребують Kubo + Hardhat + deploy:local)
.\.venv\Scripts\python.exe -m pytest oracle/tests/test_mock_oracle.py -v
```

> Під час запуску в мережі Sepolia (`--network sepolia`) клієнт `backend/blockchain_client.py` автоматично підписує транзакцію `publishAudit` локально за форматом EIP-1559 ключем `ORACLE_PRIVATE_KEY` із локального `.env` (перевіряючи збіг адреси з `contracts/deployments/sepolia.json`).

## 4. Межі довіри та обмеження

- Публікація запису в `CacheAuditRegistry` від адреси з `ORACLE_ROLE` засвідчує **походження** запису, часову мітку `publishedAt`, версію моделі, хеш вхідних даних та незмінність звіту, але **не доводить** наукову точність прогнозу чи фактичне фізичне кешування в RAM.
- Заглушка `mock-v1.0` не виконує навчання Random Forest або LightGBM і не обчислює метрики MAE.
- Для локальної демонстрації використовується окремий тестовий акаунт оракула з `runtime/local-deployment.json`; приватні ключі в коді не зберігаються і в консоль не виводяться.
