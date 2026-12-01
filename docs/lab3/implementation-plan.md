# Інженерний план реалізації ЛР №3 (`implementation-plan.md`)

> **Призначення:** послідовна дорожня карта реалізації ЛР №3, розбита на **14 етапів**, із визначенням цілей, цільових файлів, інструментів, залежностей, оцінки складності, ризиків, тестування, критеріїв завершення (DoD) та **розподілу робіт між Google Antigravity (основний розробник) і OpenAI Codex (незалежний аудит, тестування та окремі ізольовані задачі)**.

---

## 1. Принципи командної координації (Antigravity + Codex)

Щоб повністю виключити конфлікти та одночасне редагування спільних файлів:

1. **Правило єдиного власника файлу на етап:** у межах одного етапу жоден файл не редагується одночасно двома агентами.
2. **Розподіл ролей:**
   - **Antigravity (Primary Developer):** реалізує основні підсистеми (конвеєр даних, моделі, персистенція, БД, оракул, RAM-кеш, FastAPI, Frontend, OPT-4/OPT-5, Docker) і підтримує `docs/lab3/progress.md`.
   - **Codex (Independent Auditor & QA Engineer):** виконує незалежний код-рев’ю, аудит витоку даних (ML leakage audit), написання ізольованих негативних/граничних/fault-injection тестів у виділених тестових файлах (`*_audit_test.py` або чітко закріплених модулях), перевірку безпеки й E2E-сценаріїв.
3. **Протокол передачі (Handoff):** після завершення кожного етапу Antigravity оновлює `docs/lab3/progress.md` із переліком змінених файлів і результатами тестів; лише після цього Codex виконує аудит або свій тестовий етап (у власних файлах тестів/звітів).
4. **Незмінна база:** жоден агент не редагує файли ЛР №1 (`data/`, `generate_data.py`, `config.json`, `analysis_output/`), історичні документи `docs/lab2/` та смартконтракти `contracts/contracts/*.sol` без окремого дозволу користувача.

---

## 2. Послідовні етапи розробки (1–14)

### Етап 1 (`LAB3-00`). Підготовка проєкту
- **Мета:** перевірити стан Git і гілку `feature/lab3-ml`, провести повний аудит коду ЛР №1–2 та матеріалів ЛР №1–3, актуалізувати постійний контекст і сформувати стартову документацію `docs/lab3/`.
- **Файли:** `AGENTS.md`, `materials/PROJECT_CONTEXT.md`, `docs/README.md`, `README.md`, `docs/lab3/{specification,requirements-checklist,implementation-plan,frontend-design,progress}.md`.
- **Інструменти та залежності:** `git`, read-only інспекція файлів, `.venv` Python (лише для читання DOCX у scratch). Нові пакети не встановлюються.
- **Залежності від етапів:** завершений коміт ЛР №2 `2c0d535ebdcda48a18c75a23b2d134372811e7ca`.
- **Складність:** Низька.
- **Ризики:** пропуск прихованих вимог методички або неточностей макетів; випадкове редагування файлів ЛР №2.
- **Тестування / перевірка:** `git status`, `git diff`, перевірка `.gitignore` (виключення `.env`, `materials/`), ручна звірка з методичкою ЛР №3.
- **Критерії завершення:** усі документи створено, ЛР №1–2 не змінено, сформовано список рішень до погодження, виконання зупинено до схвалення користувачем.
- **Виконавець:** **Antigravity** (поточний етап); опціональний read-only огляд документації — **Codex**.

---

### Етап 2 (`LAB3-01`). Формалізація та погодження вимог і середовища
- **Мета:** зафіксувати остаточно погоджені рішення в документації, сформувати мінімальний `requirements-lab3.txt`, перевірити сумісність бібліотек (`NumPy`, `pandas`, `scikit-learn`, `LightGBM`, `Matplotlib`, `joblib`, `SHAP`, `FastAPI`, `Uvicorn`, `psycopg[binary]`, `python-multipart`, `Pillow`) в ізольованій та робочій `.venv` на Python `3.14.5`, мінімально актуалізувати `.env.example` і виконати регресійну перевірку ЛР №2.
- **Файли:** `requirements-lab3.txt`, `.env.example`, `AGENTS.md`, `materials/PROJECT_CONTEXT.md`, `README.md`, `docs/lab3/{specification,requirements-checklist,implementation-plan,frontend-design,progress}.md`.
- **Інструменти та залежності:** Python `3.14.5` `.venv`, `pip`, `node 24.16.0`, Docker CLI `29.9.1` / Compose `v5.6.0`, Hardhat `3.21.2`, IPFS Kubo `0.43.1`.
- **Залежності від етапів:** Етап 1 + затвердження інженерних рішень.
- **Складність:** Низька / Середня.
- **Ризики:** потенційна несумісність коліс Python `3.14.5` (перевірено: усі 12 пакетів включно з `shap==0.54.1` мають сумісні wheels); зупинений Docker Engine (потрібен для Етапу 7 і 13).
- **Тестування / перевірка:** `pip check`, smoke-імпорт усіх бібліотек, `python -B generate_data.py --check`, прогін 32 наявних Python-тестів ЛР №2 на локальних Kubo + Hardhat.
- **Критерії завершення:** усі залежності ЛР №3 встановлено без конфліктів із ЛР №2, `pip check` чистий, 32 Python-тести ЛР №2 проходять, функціональний код ЛР №3 не додавався.
- **Виконавець:** **Antigravity** (налаштування й фіксація); **Codex** (перевірка сумісності й ізольований review `requirements-lab3.txt`).

---

### Етап 3 (`LAB3-02`). Data Pipeline
- **Мета:** реалізувати відтворюваний однокомандний конвеєр підготовки даних без витоку (`python -m ml.prepare_data`), який перевіряє незмінний датасет ЛР №1 (SHA-256, типи, унікальність, лаги, відсутність NaN/Inf після виключення `warmup`), виключає `warmup` та атомарно зберігає **4 незалежні CSV** (`train.csv`, `val_select.csv`, `val_cal.csv`, `test.csv`, без Parquet і нових залежностей) та детермінований `data_manifest.json`.
- **Файли:** `ml/__init__.py`, `ml/config.py`, `ml/prepare_data.py`, `ml/tests/test_data_pipeline.py`.
- **Інструменти та залежності:** Python stdlib (`csv`, `hashlib`, `json`, `tempfile`, `pathlib`), повторне використання валідатора з `generate_data.py`, `pandas`, `numpy`, `pytest`.
- **Залежності від етапів:** Етап 2.
- **Складність:** Низька.
- **Ризики:** ненавмисна модифікація `data/*`, частково записані артефакти при помилці або прихований витік через `image_id`/лаги.
- **Тестування / перевірка:** `pytest ml/tests/test_data_pipeline.py` (побайтова детермінованість SHA-256 двох запусків, строга нерівність дат `train < val_select < val_cal < test`, `0` пропусків після `warmup`, атомарність при збої, інваріантність історичних ознак при зміні майбутнього попиту, збереження `data/`).
- **Критерії завершення:** `python -m ml.prepare_data` відпрацьовує побайтово детерміновано; усі тести проходять; `generate_data.py --check` повертає `OK`; `pip check` чистий.
- **Виконавець:** **Antigravity** (`ml/config.py`, `ml/prepare_data.py`, тести); **Codex** (незалежний leakage audit і додаткові тести у `ml/tests/test_leakage_audit.py`).

---

### Етап 4 (`LAB3-03`). Baseline, навчання, підбір і збереження кандидатів
- **Мета:** реалізувати `Baseline (lag1)`, `PoissonRegressor` (GLM із препроцесингом у `Pipeline`), `RandomForestRegressor` і `LGBMRegressor`, провести компактний стартовий сітковий підбір (**26 конфігурацій**: Poisson 6, RF 8, LightGBM 12; розширення лише за доведеної потреби й без `TEST`) виключно на `VAL_SELECT` із фіксованим `seed = 42` без залучення `VAL_CAL` і `TEST`, та **зберегти фактично навчені моделі-кандидати (`.joblib`) з їхніми SHA-256 у `model_manifest.json` уже на цьому етапі**; чітко зафіксувати чесну політику поведінки у разі перемоги baseline.
- **Файли:** `ml/features.py`, `ml/metrics.py`, `ml/persistence.py` (збереження + SHA-256), `ml/train.py`, `ml/tests/test_training.py`.
- **Інструменти та залежності:** `scikit-learn==1.9.1`, `lightgbm==4.7.0`, `numpy==2.5.4`, `pandas==3.1.0`, `joblib==1.6.0`.
- **Залежності від етапів:** Етап 3.
- **Складність:** Середня.
- **Ризики:** недостатній приріст якості проти baseline (`Р-02`, фіксується чесно без підгонки); надто довгий grid search на CPU (`НФВ-07`); випадкове залучення `VAL_CAL` або `TEST` у підбір.
- **Тестування / перевірка:** `pytest ml/tests/test_training.py` (відтворюваність за `seed = 42`, невід’ємність прогнозів, ізоляція `VAL_CAL`/`TEST`, формули `MAE`/`RMSE`/`WAPE`, збереження артефактів і SHA-256).
- **Критерії завершення:** сформовано `ml/artifacts/tuning_results.csv`, навчені моделі-кандидати збережено у `ml/artifacts/models/*.joblib` із SHA-256, вибрано найкращу конфігурацію кожної моделі строго за `VAL_SELECT`, `TEST` не відкривався.
- **Виконавець:** **Antigravity** (навчання, tuning і збереження); **Codex** (незалежна перевірка відсутності доступу до `TEST` і верифікація метрик `ml/tests/test_metrics_audit.py`).

---

### Етап 5 (`LAB3-04`). Фінальне оцінювання збережених моделей і візуалізація (≥ 8 графіків)
- **Мета:** завантажити **саме збережені на `LAB3-03` файли моделей** (без повторного перенавчання, з обов’язковою перевіркою SHA-256 проти незмінного `ml/artifacts/model_manifest.json`), відкалібрувати номінальні 80% інтервали прогнозу на ізольованому `VAL_CAL` через точну порядкову статистику залишків рангу $k = \min(n_s, \lceil 0.80(n_s + 1)\rceil)$ із `MIN_STRATUM_SIZE = 30` та детермінованим fallback-об’єднанням страт, виконати одноразове фінальне оцінювання всіх 4 моделей на `TEST` (`MAE`, `RMSE`, `WAPE`, спільна матриця 14-денного `day-block bootstrap` 95% CI для всіх моделей, фактичне покриття PICP і середня ширина MPIW, час навчання з `LAB3-03`, час 1 і 1 000 передбачень, розмір артефактів), визначити топ-10 популярних зображень для аналізу помилок виключно за `TRAIN`, побудувати допоміжні криві навчання на префіксах `TRAIN → VAL_SELECT` без зміни збережених моделей і без `TEST`, зберегти результати оцінювання в окремих `ml/artifacts/evaluation_summary.json` і `ml/artifacts/model_comparison.csv`, згенерувати **8 обов’язкових графіків** та оформити висновки (2–3 речення під кожним).
- **Файли:** `ml/evaluate.py`, `ml/plots.py`, `docs/lab3/ml-evaluation.md` (таблиці та висновки до 8 графіків), артефакти в `ml/artifacts/figures/01..08_*.png` та `ml/artifacts/evaluation_summary.json`.
- **Інструменти та залежності:** `matplotlib==3.11.2`, `scikit-learn==1.9.1`, `lightgbm==4.7.0`, `shap==0.54.1`.
- **Залежності від етапів:** Етап 4.
- **Складність:** Середня.
- **Ризики:** візуальна нечитабельність графіків на даних із 69,3% нулів і важким хвостом (вирішується `symlog`/стратифікацією); недосягнення `НФВ-02` або відхилення фактичного покриття від 80% (чесно фіксувати фактичні числа за `Р-02` без підгонки на `TEST`).
- **Тестування / перевірка:** перевірка оцінювання саме збережених файлів моделей, наявності всіх 8 PNG, коректності bootstrap CI, PICP і MPIW, ручний візуальний огляд кожного графіка.
- **Критерії завершення:** отримано `evaluation_summary.json`, `model_comparison.csv`, 8 читабельних графіків і по 2–3 речення висновку під кожним.
- **Виконавець:** **Antigravity** (`ml/evaluate.py`, `ml/plots.py`, графіки й таблиці); **Codex** (аудит числових таблиць і висновків на узгодженість із JSON).

---

### Етап 6 (`LAB3-05`). Безпечне завантаження, інтеграційний Inference, SHAP та Model Card
- **Мета:** фіналізувати безпечне завантаження моделей із перевіркою SHA-256 строго за довіреним локальним `model_manifest.json` (`З-09`, **без** циклічної залежності від on-chain `isModelRegistered`), реалізувати інтеграційний сервіс інференсу (`ml/inference.py`) для **фактично обраної моделі** (прогноз на наступну добу, номінальний 80% інтервал, індивідуальні значення **SHAP** для `OPT-4` з урахуванням log-link і групування 7 one-hot компонент `weekday` для `PoissonRegressor`, пост-обробки $\max(0, \hat{y}_{\text{raw}})$ та перевірки адитивності $< 10^{-5}$, валідація аномальних вхідних даних) і скласти Картку моделі (`ml/MODEL_CARD.md`).
- **Файли:** `ml/persistence.py` (безпечне завантаження), `ml/inference.py`, `ml/MODEL_CARD.md`, `ml/tests/test_inference.py`.
- **Інструменти та залежності:** `joblib==1.6.0`, `hashlib`, `hmac`, `pydantic`, `lightgbm==4.7.0`, `scikit-learn==1.9.1`, `shap==0.54.1`.
- **Залежності від етапів:** Етап 5.
- **Складність:** Середня.
- **Ризики:** розбіжність схеми ознак при інференсі; помилки агрегації one-hot `weekday` або log-link простору SHAP для `PoissonRegressor`.
- **Тестування / перевірка:** `pytest ml/tests/test_inference.py` (збіг SHA-256 за маніфестом, відхилення підміненого 1 байта файлу моделі, адитивність SHAP-пояснень $< 10^{-5}$ для фактичного переможця і `PoissonRegressor`, відхилення від’ємних/NaN/аномальних ознак, швидкість інференсу 1 000 зображень ≤ 5 с).
- **Критерії завершення:** моделі безпечно завантажуються за локальним маніфестом без циклічної залежності від блокчейну, інференс повертає прогноз + інтервал + SHAP, `ml/MODEL_CARD.md` заповнена фактичними метриками.
- **Виконавець:** **Antigravity** (`persistence.py`, `inference.py`, `MODEL_CARD.md`); **Codex** (тести підміни артефакту та граничних/аномальних входів у `ml/tests/test_inference_security.py`).

---

### Етап 7 (`LAB3-06`). PostgreSQL
- **Мета:** реалізувати мінімальну KISS/YAGNI SQL-схему (`schema.sql`: 7 основних таблиць + 2 мінімальні таблиці `OPT-5`, без ORM, DI та складних фреймворків міграцій) із **ізоляцією записів за `(chain_id, contract_address)`**, ідемпотентний ініціалізатор схеми, просте керування з’єднаннями через контекстний менеджер `psycopg.connect(...)` *(без `psycopg_pool`, оскільки додаткового пакета пулу в `requirements-lab3.txt` немає)* і прямі параметризовані функції доступу (`auth_nonces`, `pending_uploads`, `images`, `access_log`, `ml_forecasts`, `cache_plans`, `oracle_jobs`, `notifications`, `chain_sync_state`).
- **Файли:** `backend/db/__init__.py`, `backend/db/connection.py`, `backend/db/schema.sql`, `backend/db/queries.py`, `backend/tests/test_db_layer.py`.
- **Інструменти та залежності:** `PostgreSQL 18.6` (Docker `postgres:18-alpine`), `psycopg[binary]==3.3.6`.
- **Залежності від етапів:** Етап 2 + запущений Docker Engine.
- **Складність:** Середня.
- **Ризики:** race condition при погашенні `auth_nonces`, повторному підтвердженні `pending_uploads` або дублюванні `oracle_jobs`/`notifications` (вирішується `UNIQUE` індексами та атомарним `UPDATE ... RETURNING` / `ON CONFLICT DO NOTHING`); змішування даних між деплоями/мережами (вирішується scoping за `(chain_id, contract_address)`).
- **Тестування / перевірка:** `pytest backend/tests/test_db_layer.py` проти тестової БД PostgreSQL (ідемпотентність `schema.sql`, ізоляція між різними `(chain_id, contract_address)`, атомарне погашення nonce та `pending_uploads`, унікальність `idempotency_key` і `(chain_id, contract_address, tx_hash, log_index, recipient_address)`).
- **Критерії завершення:** схема піднімається на чистій БД `postgres:18` без помилок; усі DB-тести проходять.
- **Виконавець:** **Antigravity** (схема, запити); **Codex** (перевірка SQL-ін’єкцій, індексів і транзакційної цілісності).

---

### Етап 8 (`LAB3-07`). Oracle Service
- **Мета:** реалізувати request-driven сервіс-оракул із PostgreSQL (`oracle_jobs`, без Celery/Redis/RabbitMQ/Kafka), який викликає `ml/inference.py`, зберігає незмінні байти вхідних даних і звіту до публікації, пінить звіт в IPFS, зберігає локально підписані `(tx_hash, tx_nonce, status='submitted')` **до** виклику `send_raw_transaction`, публікує результат і **32-байтний SHA-256 фактичного файлу моделі** (`bytes32 modelVersion`) через існуючий `CacheAuditRegistry.publishAudit` (реєструючи нову модель у контракті саме при першій публікації) із обмеженим retry, ідемпотентністю, перевіркою `getAuditId(reportHash)`, `get_transaction_receipt(tx_hash)` та `eth_getTransactionByHash(tx_hash)` перед повторною відправкою (щоб не дублювати pending-транзакцію з новим nonce); зберегти `oracle/mock_oracle.py` та його 8 тестів без змін.
- **Файли:** `oracle/service.py`, `oracle/tests/test_oracle_service.py`. Індексатор для `OPT-5` реалізовано окремо на `LAB3-09D` у `backend/api/event_indexer.py`.
- **Інструменти та залежності:** `web3.py 8.0.0`, `backend/blockchain_client.py`, `backend/ipfs_client.py`, `ml/inference.py`, `backend/db/`.
- **Залежності від етапів:** Етапи 6 та 7.
- **Складність:** Висока.
- **Ризики:** дублювання транзакцій (зокрема pending у mempool) при рестарті/втраті RPC-відповіді; зміна байтів звіту при повторі; витік `ORACLE_PRIVATE_KEY` у логи.
- **Тестування / перевірка:** модульні fault-injection тести (втрата відповіді після broadcast → відновлення через `getAuditId(reportHash)` / `get_transaction_receipt`; pending tx у mempool → очікування без нового nonce; transient RPC error → обмежений retry; `EnforcedPause` / `DuplicateReport` → без циклу; незмінність байтів звіту при retry) + живі тести на Hardhat + Kubo + PostgreSQL + прогін старого `oracle/tests/test_mock_oracle.py`.
- **Критерії завершення:** модель зареєстрована на Hardhat (`isModelRegistered(sha256) == True`), оракул надійно переживає збої й перезапуски без дублікатів tx, 8/8 тестів `test_mock_oracle.py` залишаються зеленими.
- **Виконавець:** **Antigravity** (`oracle/service.py`); **Codex** (fault-injection тести надійності та lost-RPC recovery у `oracle/tests/test_oracle_resilience.py`).

---

### Етап 9 (`LAB3-08`). RAM Cache і Cache Planner
- **Мета:** реалізувати потокобезпечний байт-обмежений `RAM-кеш` зашифрованих копій (`used + reserved <= capacity`, `НФВ-04`), політику витіснення LRU, планувальник прогнозного попереднього кешування з бюджетом prefetch (`<= 20%`) і автоматичним fallback на LRU (`ФВ-14`), а також детермінований симулятор порівняння 5 стратегій (`LRU`, `Persistence`, `Poisson`, `RF`, `LightGBM`) на `TEST` (`ФВ-16`).
- **Файли:** `backend/cache/__init__.py`, `backend/cache/ram_cache.py`, `backend/cache/planner.py`, `backend/cache/simulator.py`, `backend/tests/test_ram_cache.py`.
- **Інструменти та залежності:** Python stdlib (`collections.OrderedDict`, `threading.Lock`), `backend/ipfs_client.py`, `backend/crypto_storage.py`.
- **Залежності від етапів:** Етапи 5 та 7.
- **Складність:** Середня / Висока.
- **Ризики:** перевищення місткості при паралельних перенесеннях або витік резерву при винятку; змішування зашифрованого й відкритого розмірів.
- **Тестування / перевірка:** `pytest backend/tests/test_ram_cache.py` (інваріант `used + reserved <= capacity` під конкурентними потоками, звільнення резерву при помилці IPFS, LRU eviction order, prefetch budget, fallback на LRU при відсутності моделі, відтворюваність симулятора).
- **Критерії завершення:** усі тести кешу, планувальника та симулятора проходять; симулятор видає фактичне порівняння стратегій.
- **Виконавець:** **Antigravity** (реалізація `ram_cache.py`, `planner.py`, `simulator.py`); **Codex** (конкурентні стрес-тести інваріанта `НФВ-04` у `backend/tests/test_cache_concurrency.py`).

---

### Етап 10 (`LAB3-09`). FastAPI Backend
- **Мета:** реалізувати HTTP API `FastAPI` з автогенерацією OpenAPI (`/docs`, `/openapi.json`), автентифікацією гаманцем (`nonce` + EIP-191 verify), двоетапним некастодіальним завантаженням (`prepare`/`confirm` + Pillow валідація ≤ 10 МіБ і ліміт пікселів + відновлення AES-ключа при збої між `registerImage` та `confirm` без сліпого видалення ключів зареєстрованих зображень за TTL + ізоляція ключів за `(chain_id, contract_address)`), fail-closed видачею зображень (`hasAccess` перед кожною видачею включно з RAM-кешем), ендпоінтами ML/SHAP, Cache, Oracle, Audit та ≥ 10 змістовними API-тестами.
- **Файли:** `backend/api/__init__.py`, `backend/api/main.py`, `backend/api/config.py`, `backend/api/auth.py`, `backend/api/schemas.py`, `backend/api/routes/{auth,images,ml,cache,oracle,notifications}.py`, `backend/tests/test_api.py`.
- **Інструменти та залежності:** `fastapi`, `uvicorn`, `python-multipart`, `Pillow`, `eth-account`, `httpx` (`TestClient`), `pytest`.
- **Залежності від етапів:** Етапи 6, 7, 8, 9.
- **Складність:** Висока.
- **Ризики:** витік відкритого зображення при влучанні в кеш після `revokeAccess` (`З-02`); replay-атака `nonce` (`З-01`); decompression bomb при завантаженні (`З-07`); поломка існуючих 32 тестів ЛР №2.
- **Тестування / перевірка:** `pytest backend/tests/test_api.py` (**≥ 15 змістовних API-тестів**: auth nonce/replay/expired, prepare/confirm/invalid MIME/oversize, download 200 vs 403 before buy/after revoke even on RAM hit, cache fallback to cold, ML predict & anomalous input 422, operator 403 for non-operator, oracle publish & audit verify, OpenAPI schema check) + повторний прогін 32 тестів ЛР №2.
- **Критерії завершення:** `/docs` і `/openapi.json` працюють, ≥ 10 (ціль ≥ 15) API-тестів і всі 32 тести ЛР №2 зелені.
- **Виконавець:** **Antigravity** (FastAPI routes/auth/schemas + базові тести); **Codex** (незалежний security-аудит API та негативні тести доступу/replay у `backend/tests/test_api_security.py`).

---

### Етап 11 (`LAB3-10`). Frontend (`Hybrid Storage`)
- **Мета:** реалізувати вебінтерфейс `Hybrid Storage` на `HTML + CSS + JS (ES modules) + Vite + ethers.js` строго за затвердженою дизайн-системою `docs/lab3/frontend-design.md` (Linear / Vercel Dark Mode, 8 екранів/подань, 3 ролі, підключення гаманця, перевірка мережі, статуси транзакцій, пряме читання `CacheAuditRegistry`, клієнтська перевірка SHA-256 через Web Crypto API).
- **Файли:** `frontend/package.json`, `frontend/vite.config.js`, `frontend/index.html`, `frontend/src/styles/*.css`, `frontend/src/api.js`, `frontend/src/wallet.js`, `frontend/src/contracts.js`, `frontend/src/integrity.js`, `frontend/src/state.js`, `frontend/src/views/{overview,library,myImages,imageDetails,predictions,cacheAnalytics,blockchainAudit,modelComparison}.js`, `frontend/src/components/*.js`.
- **Інструменти та залежності:** Node.js `24.x`, `vite 8.3.5`, `ethers 6.17.0`, `lucide`. (Без React/Vue/Angular/Tailwind!)
- **Залежності від етапів:** Етап 10.
- **Складність:** Висока.
- **Ризики:** розсинхронізація ABI або адрес контрактів; випадкове відображення прев’ю без доступу; погана обробка відмови MetaMask або неправильної мережі.
- **Тестування / перевірка:** `npm --prefix frontend run build`, ручні й автоматизовані перевірки всіх 8 екранів, декодування `bytes32 modelVersion` (`mock-v1.0` і `sha256`), Web Crypto SHA-256 `MATCH` vs `MISMATCH`, перемикання ролей (`Owner`/`User`/`Operator`).
- **Критерії завершення:** `vite build` проходить без помилок, усі 8 екранів працюють на реальних даних API та блокчейну, виправлено всі 7 концептуальних неточностей макетів.
- **Виконавець:** **Antigravity** (основна реалізація UI); **Codex** (аудит відповідності `frontend-design.md`, перевірка відсутності фейкових даних та витоку прев’ю).

---

### Етап 12 (`LAB3-11`). Додаткові завдання (`OPT-4` та `OPT-5`)
- **Мета:** прийняти вже реалізовані обрані додаткові завдання за наявними інтеграційними доказами:
  - **`OPT-4`:** індивідуальні пояснення SHAP для кожного окремого прогнозу безпосередньо на екранах `ML Predictions` та `Image Details → Predictions` (горизонтальна діаграма позитивних/негативних внесків 5 ознак + `base_value` + текстове пояснення);
  - **`OPT-5`:** повний цикл сповіщень за подіями контрактів (`ImageRegistry`, `AccessPayment`, `CacheAuditRegistry`) у PostgreSQL + дзвіночок із бейджем непрочитаних, фільтром і кнопкою `Mark all as read` у хедері UI.
- **Файли реалізації:** `frontend/src/ml-ui.js`, `frontend/src/pages/predictions.js`, `frontend/src/notifications.js`, `backend/api/event_indexer.py`, `backend/api/notifications_routes.py`.
- **Інструменти та залежності:** уже встановлені залежності попередніх етапів (жодних сторонніх SMTP/Telegram токенів).
- **Залежності від етапів:** Етапи 8, 10, 11.
- **Складність:** Середня.
- **Ризики:** дублювання при перезапуску індексатора (обмеження унікальності за мережею, розгортанням, контрактом, транзакцією, індексом логу та одержувачем; відновлення з `chain_sync_state`), округлення дуже малих внесків SHAP (експоненційний запис у UI).
- **Тестування / перевірка:** `ml.test.js`, `operations.test.js`, `test_api_notifications_indexer.py`, `live-ml.test.js` і `live-operations.test.js`. Звірити SHAP-декомпозицію, одержувачів, повторне індексування та `read/read-all`.
- **Критерії завершення:** обидва додаткові завдання працюють у браузері на реальних подіях і прогнозах та підтверджені тестами.
- **Виконавець:** **Antigravity** (інтеграція UI + backend); **Codex** (приймання на основі наявних тестів і браузерних доказів). **Стан:** `LAB3-11` прийнято. [Матриця приймання](requirements-checklist.md#приймання-opt-4-та-opt-5-lab3-11).

---

### Етап 13 (`LAB3-12`). Docker, CI та E2E-перевірка
- **Мета:** налаштувати запуск усієї системи однією командою `docker compose up`, розширити `.github/workflows/ci.yml` перевірками ЛР №3 без руйнування 5 існуючих jobs ЛР №2, і пройти повний наскрізний головний та негативні сценарії в браузері.
- **Файли:** `docker-compose.yml`, Dockerfile-и для контрактів, API і frontend, `docker/lab3-chain.mjs`, `scripts/bootstrap_lab3.py`, `scripts/setup_lab3.py`, `scripts/lab3_artifacts.py`, `.github/workflows/ci.yml` та інструкція у `README.md`. Оракул працює всередині одного FastAPI worker, щоб уникнути другого процесу підписання.
- **Інструменти:** Docker Engine `29.10.1`, Docker Compose `5.8.1`, GitHub Actions.
- **Залежності від етапів:** Етап 12.
- **Складність:** Середня / Висока.
- **Ризики:** мережева взаємодія контейнерів (IPFS/Hardhat/Postgres healthchecks, порядок старту, монтування `runtime/local-deployment.json` та `ml/artifacts/`); збільшення часу виконання CI.
- **Тестування / перевірка:** чистий запуск `docker compose up --build`, проходження всіх 10 кроків головного сценарію та 4 негативних сценаріїв у браузері, перевірка проходження всіх jobs у GitHub Actions (включно з 5 jobs ЛР №2).
- **Критерії завершення:** система піднімається однією командою `docker compose up`, усі тести (ЛР №2 + ЛР №3) і CI зелені, головний і негативні сценарії відтворюються в браузері без консолі.
- **Передача після LAB3-12B:** локальне приймання LAB3-12A та hosted CI пройшли. Опубліковано заморожений ML-пакет. Обидва запуски CI для коміту реалізації пройшли по 6 задач. На той момент відкритою залишалася ручна перевірка реального MetaMask. [Докази](progress.md)
- **Попередня звірка.** Нортон виконав ручний прогін у MetaMask. Транзакції, прогноз, аудит і стан оповіщення звірено незалежно. Проміжний статус був `LAB3_12_ACCEPTANCE_PENDING` до підтвердження блокування захищеної дії на неправильній мережі за REQ-U1. [Результати звірки](progress.md#звірка-ручного-приймання-metamask-2026-12-01)
- **Приймання завершено.** Після додаткового ручного прогону Нортон підтвердив блокування захищених дій на неправильній мережі й решту перевірок MetaMask. `REQ_U1_COMPLETED` і `LAB3_12_COMPLETED`. [Результати приймання](progress.md#закриття-ручного-приймання-metamask-2026-12-01)

#### LAB3-12C — Final Cleanup & Release Preparation

- **LAB3-12C.1.** Аудит архітектури, файлів і залежностей завершено. Підготовлено план зі збереженням доказів.
- **LAB3-12C.2.** Окремий локальний checkpoint ручного приймання, резервна копія, погоджене очищення, виправлення A-01 і цільові перевірки. Дослідження значень 747/783 виконано в ізольованому браузері. [Журнал](progress.md)
- **LAB3-12C.3.** Повну локальну регресію завершено на ізольованих Compose-стендах. `LAB3_12C_REGRESSION_COMPLETED`, `LAB3_RELEASE_CANDIDATE_READY`. Коміт релізу, push і нова hosted CI очікують окремого погодження. [Журнал регресії](progress.md#контрольна-регресія-lab3-12c3-2026-12-01)

---

### Етап 14 (`LAB3-13`). Документація та підготовка до захисту
- **Мета:** фіналізувати матеріали для звіту ЛР №3: розділ «Що змінилося порівняно з ЛР 2 і чому», оновлені діаграми компонентів і фактичної послідовності інтеграції (`.mmd`, `.svg`, `.png`), інструкцію скріншотів головного й негативних сценаріїв із хешами транзакцій, зведену таблицю самоперевірки, підготовку відповідей на 6 питань захисту й фінальне оновлення `docs/lab3/progress.md` та `requirements-checklist.md`.
- **Файли:** `docs/lab3/report-materials.md`, `docs/lab3/diagrams/{01_components_lab3,02_integration_sequence_lab3}.{mmd,svg,png}`, оновлення `docs/lab3/requirements-checklist.md` і `docs/lab3/progress.md`.
- **Інструменти та залежності:** Mermaid CLI / рендер діаграм, фактичні логи тестів і метрик.
- **Залежності від етапів:** Етап 13.
- **Складність:** Низька / Середня.
- **Ризики:** розбіжності між числами в тексті звіту й фактичними JSON-артефактами або відсутність 2–3 речень висновку під якимось графіком.
- **Тестування / перевірка:** повна звірка всіх чисел із фактичними артефактами, перевірка відсутності секретів у документації й репозиторії (`git status`, `git diff`).
- **Критерії завершення:** усі пункти `requirements-checklist.md` мають підтверджений фактичний статус, матеріали звіту готові до перенесення у DOCX і захисту.
- **Виконавець:** **Antigravity** (підготовка діаграм і `report-materials.md`); **Codex** (фінальний незалежний аудит звітності, чисел і вимог методички).

---

## 3. Зведена матриця розподілу відповідальності та володіння файлами

| Зона репозиторію | Основний власник (реалізація) | Незалежний аудит / додаткові тести |
|---|---|---|
| `ml/*.py`, `ml/MODEL_CARD.md`, `ml/tests/test_{data_pipeline,training,inference}.py` | Antigravity | Codex: `ml/tests/test_{leakage_audit,metrics_audit,inference_security}.py` |
| `backend/db/*`, `backend/cache/*`, `backend/api/*`, `backend/tests/test_{db_layer,ram_cache,api}.py` | Antigravity | Codex: `backend/tests/test_{cache_concurrency,api_security,opt4_opt5}.py` |
| `oracle/{service,event_indexer}.py`, `oracle/tests/test_oracle_service.py` | Antigravity | Codex: `oracle/tests/test_oracle_resilience.py` |
| `frontend/*` | Antigravity | Codex: read-only UI/security/spec audit (без паралельних правок JS/CSS) |
| `docker-compose.yml`, `docker/*`, `.github/workflows/ci.yml` | Antigravity | Codex: review + перевірка відтворюваності й секретів |
| `docs/lab3/*`, `README.md`, `AGENTS.md` | Antigravity (SSOT) | Codex: фактологічний і виможний аудит |
| `contracts/*`, `data/*`, `docs/lab2/*`, `oracle/mock_oracle.py` | **Заморожено (read-only)** | Перевірка відсутності регресій |
