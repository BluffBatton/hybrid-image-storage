# Матеріали для оформлення фінального звіту ЛР №2 (`report-materials.md`)

> Цей документ об’єднує вказівники на готові таблиці й артефакти в `docs/lab2/`, додаткові зведені таблиці, яких не було в окремих звітах, покрокову інструкцію зняття 5 обов’язкових скріншотів для Windows / VS Code / Git Bash та структуру звіту ЛР №2 відповідно до методичних вказівок і стилю ЛР №1.

---

## 1. Індекс готових таблиць і артефактів для звіту (без дублювання)

| Необхідна таблиця / матеріал звіту | Готове першоджерело в репозиторії | Статус |
|---|---|---|
| Що змінилося порівняно з ЛР №1 і чому (`REQ-R1`) | `docs/lab2/changes-from-lab1.md` | Готово до перенесення |
| Оновлена UML-діаграма класів контрактів | `docs/lab2/diagrams/01_contract_classes_lab2.png` (`.svg`, `.mmd`) | Готово |
| Оновлена UML-діаграма станів сутності `Image` | `docs/lab2/diagrams/02_image_states_lab2.png` (`.svg`, `.mmd`) | Готово |
| Таблиця функцій, ролей, подій та custom errors кожного контракту | §2 цього документа + `docs/lab2/specification.md` | Готово |
| Тест-план і матриця покриття вимог | `docs/lab2/test-plan.md` | Готово |
| Зведені результати всіх автоматизованих тестів і покриття (Line & Branch) | §3 цього документа + `docs/lab2/coverage/hardhat-lcov.info`, `forge-lcov.info` | Готово |
| Результати Slither та розбір кожного зауваження (`REQ-T3`) | `docs/lab2/security-analysis.md` §4 + `docs/lab2/security/` | Готово |
| Контрольний список 6 класів вразливостей (`REQ-T4`) | `docs/lab2/security-analysis.md` §5–§7 | Готово |
| Таблиця газу «до/після» і 3 оптимізації (`REQ-G1`, `REQ-G2`) | `docs/lab2/gas-analysis.md` §2–§3 + `docs/lab2/gas/*.json` | Готово |
| Стовпчикова діаграма газу по функціях (`REQ-G3`) | `docs/lab2/gas/gas-comparison.svg` | Готово |
| Вартість головного сценарію в ETH і USD за 10 та 30 Gwei (`REQ-G4`) | `docs/lab2/gas-analysis.md` §5 | Готово |
| Фактичні результати Sepolia та порівняння газу local vs Sepolia (`REQ-D2`, `REQ-D3`) | `docs/lab2/sepolia-deployment.md` + `contracts/deployments/sepolia.json` | Готово |
| Результати `OPT-1` (фазинг і 4 системні інваріанти) | `docs/lab2/fuzz-analysis.md` + `docs/lab2/fuzz/*.txt` | Готово |
| Результати `OPT-6` (GitHub Actions CI, 5 jobs) | `.github/workflows/ci.yml` + `README.md` + run `#46204154051` | Готово |
| Таблиця самоперевірки за методичкою ЛР №2 | §4 цього документа + `docs/lab2/requirements-checklist.md` | Готово |

---

## 2. Зведена таблиця функцій, ролей, подій і власних помилок контрактів

### 2.1. `ImageRegistry` (`contracts/contracts/ImageRegistry.sol`)

| Функція | Хто може викликати | Що змінює в стані | Події | Custom errors |
|---|---|---|---|---|
| `constructor(admin, pauser)` | Deployer | Призначає `DEFAULT_ADMIN_ROLE` і `PAUSER_ROLE` | `RoleGranted` (×2) | `InvalidAddress` |
| `registerImage(cid, originalHash)` | Будь-який акаунт (`!paused`) | Створює `ImageRecord` (`Active`), `_nextImageId++` | `ImageRegistered` | `EnforcedPause`, `InvalidImageData` |
| `suspendImage(imageId)` | `owner` (`!paused`) | `record.status`: `Active → Suspended` | `ImageStatusChanged` | `EnforcedPause`, `ImageNotFound`, `NotOwner`, `InvalidImageTransition` |
| `activateImage(imageId)` | `owner` (`!paused`) | `record.status`: `Suspended → Active` | `ImageStatusChanged` | `EnforcedPause`, `ImageNotFound`, `NotOwner`, `InvalidImageTransition` |
| `pause()` / `unpause()` | `PAUSER_ROLE` | Глобальний прапорець `_paused` (`Pausable`) | `Paused` / `Unpaused` | `AccessControlUnauthorizedAccount`, `EnforcedPause` / `ExpectedPause` |
| `getImage` / `ownerOf` / `getImageStatus` | Будь-хто (`view`) | — | — | `ImageNotFound` |
| `exists` / `isImageActive` / `totalImages` | Будь-хто (`view`) | — | — | — (`isImageActive` fail-closed при паузі) |

### 2.2. `AccessPayment` (`contracts/contracts/AccessPayment.sol`)

| Функція | Хто може викликати | Що змінює в стані | Події | Custom errors |
|---|---|---|---|---|
| `constructor(imageRegistry, admin, pauser)` | Deployer | Фіксує `immutable imageRegistry`, ролі `ADMIN`/`PAUSER` | `RoleGranted` (×2) | `InvalidAddress` |
| `setSale(imageId, priceWei, enabled)` | `owner` (`!paused`) | Оновлює `_saleTerms[imageId]` | `SaleChanged` | `EnforcedPause`, `ImageNotFound`, `NotOwner`, `ImageNotActive`, `InvalidParameters` |
| `grantAccess(imageId, user)` | `owner` (`!paused`) | `_access[imageId][user] = true` | `AccessGranted` | `EnforcedPause`, `ImageNotFound`, `NotOwner`, `ImageNotActive`, `InvalidAddress`, `AlreadyHasAccess` |
| `revokeAccess(imageId, user)` | `owner` *(працює і під паузою)* | `_access[imageId][user] = false` | `AccessRevoked` | `ImageNotFound`, `NotOwner`, `InvalidAddress`, `AccessNotGranted` |
| `buyAccess(imageId, deadline)` | Будь-хто крім `owner` (`payable`, `!paused`, `nonReentrant`) | `_access[imageId][buyer] = true`, `_balances[owner] += msg.value` | `AccessPurchased` | `EnforcedPause`, `ReentrancyGuardReentrantCall`, `DeadlineExpired`, `ImageNotFound`, `ImageNotActive`, `AlreadyHasAccess`, `SaleDisabled`, `WrongPayment` |
| `withdraw(amountWei)` | Будь-хто з балансом (`!paused`, `nonReentrant`) | `_balances[msg.sender] -= amountWei` (CEI), переказ ETH | `FundsWithdrawn` | `EnforcedPause`, `ReentrancyGuardReentrantCall`, `InvalidParameters`, `InsufficientBalance`, `TransferFailed` |
| `pause()` / `unpause()` | `PAUSER_ROLE` | Глобальний прапорець `_paused` | `Paused` / `Unpaused` | `AccessControlUnauthorizedAccount`, `EnforcedPause` / `ExpectedPause` |
| `hasAccess` / `getSale` / `balanceOf` | Будь-хто (`view`) | — | — | — (`hasAccess` fail-closed при паузі чи `Suspended`) |

### 2.3. `CacheAuditRegistry` (`contracts/contracts/CacheAuditRegistry.sol`)

| Функція | Хто може викликати | Що змінює в стані | Події | Custom errors |
|---|---|---|---|---|
| `constructor(admin, pauser, initialOracle)` | Deployer | Призначає `ADMIN`, `PAUSER`, `ORACLE_ROLE`, `_activeOracle` | `RoleGranted` (×3) | `InvalidAddress` |
| `publishAudit(AuditInput)` | `ORACLE_ROLE` (`!paused`) | Зберігає `AuditRecord`, `_auditIdsByHash`, `_knownModels`, `_nextAuditId++` | `ModelVersionRegistered` (1-й раз), `AuditPublished` | `EnforcedPause`, `AccessControlUnauthorizedAccount`, `InvalidReport`, `DuplicateReport` |
| `replaceOracle(newOracle)` | `DEFAULT_ADMIN_ROLE` *(працює і під паузою)* | Атомарно знімає `ORACLE_ROLE` зі старого, видає новому, оновлює `_activeOracle` | `RoleRevoked`, `RoleGranted`, `OracleReplaced` | `AccessControlUnauthorizedAccount`, `InvalidAddress`, `SameOracleAddress` |
| `grantRole` / `revokeRole` / `renounceRole` | `DEFAULT_ADMIN_ROLE` / власник ролі (`override`) | Керує лише ролями крім `ORACLE_ROLE` | `RoleGranted` / `RoleRevoked` | `UseOracleManagementFunctions` (для `ORACLE_ROLE`) |
| `pause()` / `unpause()` | `PAUSER_ROLE` | Глобальний прапорець `_paused` | `Paused` / `Unpaused` | `AccessControlUnauthorizedAccount`, `EnforcedPause` / `ExpectedPause` |
| `getAudit` / `getAuditId` / `isModelRegistered` / `activeOracle` / `totalAudits` | Будь-хто (`view`) | — | — | `AuditNotFound` (лише для `getAudit`) |

---

## 3. Зведена таблиця тестів та покриття production-контрактів

| Набір перевірок | Інструмент | Кількість | Результат |
|---|---|---:|---|
| Модульні й інтеграційні тести контрактів (`IR`, `AP`, `CA`, `INT-01..05`) | Hardhat `3.21.2` + Mocha + `ethers.js` | **58** | 58/58 PASS |
| Solidity branch-тести (`BranchCoverage.t.sol`) | Foundry `1.10.1` (`forge test`) | **8** | 8/8 PASS |
| Stateless fuzz-тести (`Fuzz.t.sol`, 1 000 runs × 2 seed = 16 000 ітерацій) | Foundry `1.10.1` (`OPT-1`) | **8** | 8/8 PASS |
| Stateful системні інваріанти (`INV-01..INV-04`, 256×64 × 2 seed, `fail_on_revert=true`) | Foundry `1.10.1` (`OPT-1`) | **4** | 4/4 PASS (`0` reverts) |
| Python-тести (`backend/` + `oracle/`: unit, EIP-1559 signing, Kubo/Hardhat E2E) | `pytest 9.2.0` (`Python 3.14.5`) | **32** | 32/32 PASS (`0` skipped) |
| **Разом автоматизованих тестів і інваріантів** | — | **110** | **100% PASS** |

| Production-контракт | Hardhat Line % | Foundry Line % | Foundry Statement % | Foundry Branch % | Foundry Func % |
|---|---:|---:|---:|---:|---:|
| `contracts/ImageRegistry.sol` | `100.00%` (`48/48`) | `100.00%` (`59/59`) | `100.00%` (`57/57`) | **`100.00%`** (`9/9`) | `100.00%` (`13/13`) |
| `contracts/AccessPayment.sol` | `100.00%` (`64/64`) | `100.00%` (`73/73`) | `100.00%` (`78/78`) | **`100.00%`** (`18/18`) | `100.00%` (`12/12`) |
| `contracts/CacheAuditRegistry.sol` | `100.00%` (`78/78`) | `100.00%` (`69/69`) | `100.00%` (`69/69`) | **`100.00%`** (`10/10`) | `100.00%` (`13/13`) |
| **Разом production** | **`100.00%`** (`190/190`) | **`100.00%`** (`201/201`) | **`100.00%`** (`204/204`) | **`100.00%`** (`37/37`) | **`100.00%`** (`38/38`) |

---

## 4. Таблиця самоперевірки (за методичкою ЛР №2)

| Вимога методички ЛР №2 | Фактичне виконання | Статус |
|---|---|---|
| ≥ 3 контракти за діаграмою ЛР №1 + таблиця змін | `ImageRegistry`, `AccessPayment`, `CacheAuditRegistry` + `IImageRegistry`; `docs/lab2/changes-from-lab1.md` | Виконано |
| ≥ 3 ролі включно з роллю оракула | `DEFAULT_ADMIN_ROLE`, `PAUSER_ROLE`, `ORACLE_ROLE` (+ контекстний `owner`) | Виконано |
| Головна сутність як скінченний автомат + тести неприпустимих переходів | `ImageStatus` (`Unregistered → Active ↔ Suspended`), `InvalidImageTransition`, тести `IR-07..IR-10`, `Fuzz` | Виконано |
| Функції оракула зберігають результат, версію моделі та хеш вхідних даних | `CacheAuditRegistry.publishAudit(AuditInput)` (11 полів `AuditRecord`) | Виконано |
| Події на кожну зміну стану, custom errors, NatSpec | Усі 3 контракти + `IImageRegistry` | Виконано |
| Аварійна зупинка і заміна адреси оракула | OpenZeppelin `Pausable` + атомарна `replaceOracle` (перевірено локально й у Sepolia) | Виконано |
| Немає персональних даних і великих файлів у ланцюгу | Лише CID, SHA-256, адреси, ціни, часові мітки, числові поля прогнозу | Виконано |
| Позаланцюгове сховище (IPFS) + перевірка справжнього й підміненого файлу | IPFS Kubo `0.43.1` + AES-256-GCM + SHA-256 (`MATCH` vs `MISMATCH`) | Виконано |
| ≥ 35 тестів, Line ≥ 85%, Branch ≥ 85% | 58 Mocha + 20 Foundry + 32 Python; Line `100.00%`, Branch `100.00%` | Виконано |
| Slither із розбором кожного зауваження + 6 класів вразливостей | `0 High`, 4 розібраних зауваження; `docs/lab2/security-analysis.md` | Виконано |
| Таблиця газу, ≥ 2 оптимізації, діаграма, вартість у ETH і USD | 3 оптимізації (`−5.49%` deploy), SVG-діаграма, розрахунок 10/30 Gwei (`docs/lab2/gas-analysis.md`) | Виконано |
| Скрипти `deploy`, `seed`, `demo` + заглушка оракула | `deploy.ts`, `verify-sepolia.ts`, `seed_demo.py`, `run_demo.py`, `mock_oracle.py` | Виконано |
| Sepolia: розгортання, верифікація, адреси в `README.md` та звіті | 3/3 контракти розгорнуті й верифіковані (`#code`), додані в `README.md` | Виконано технічно *(додати у DOCX-звіт)* |
| Додаткове завдання `OPT-1` (фазинг + ≥ 3 інваріанти) | 8 fuzz-тестів + 4 інваріанти (`INV-01..INV-04`), `docs/lab2/fuzz-analysis.md` | Виконано |
| Додаткове завдання `OPT-6` (CI на кожен коміт) | `.github/workflows/ci.yml`, hosted run `#46204154051` (`5/5` jobs `success`) | Виконано |
| Звіт ЛР №2 та 5 обов’язкових скріншотів (`REQ-R1..REQ-R3`) | Матеріали, діаграми та інструкції підготовлено | Очікує оформлення DOCX і скріншотів |

---

## 5. Покрокова інструкція для отримання 5 обов’язкових скріншотів (Windows / VS Code / PowerShell / Git Bash)

> **Правило безпеки перед зняттям скріншотів:**
> - **НЕ** повторюйте `seed` або `demo` у Sepolia — усі транзакції Sepolia вже виконані та доступні в Sepolia Etherscan.
> - **НЕ** відкривайте `.env` у вікні терміналу або редактора на скріншоті.
> - Для скріншота №5 (локальний `demo`) використовуйте **окремі тимчасові змінні** `FILE_KEYS_DIR` і `COLD_STORAGE_DIR`, щоб гарантовано не торкатися ключів `runtime/keys/image_3.key` і `image_4.key` від Sepolia.

### Скріншот 1 — Запуск тестів (`01_tests_passed.png`)
- **Каталог:** корінь репозиторію `hybrid-image-storage` (термінал VS Code PowerShell).
- **Команди:**
  ```powershell
  npm --prefix contracts run test
  ..\runtime\tools\foundry\forge.exe --version # перевірка з contracts/
  Push-Location contracts; ..\runtime\tools\foundry\forge.exe test --fuzz-seed 0x20261128; Pop-Location
  ```
  *(Альтернативно в Git Bash: `npm --prefix contracts run test && (cd contracts && ../runtime/tools/foundry/forge.exe test --fuzz-seed 0x20261128)`.)*
- **Очікуваний результат:** `58 passing` (Hardhat/Mocha) та `Suite result: ok` для `BranchCoverageTest` (`8 passed`), `FuzzTest` (`8 passed`, 1000 runs) і `SystemInvariantsTest` (`4 invariants`, `0 reverts`).
- **Що зберегти:** підсумкову частину виводу `58 passing` і таблицю/підсумок Foundry (за потреби 2 скріншоти: `01a_mocha_tests.png` та `01b_foundry_fuzz_invariants.png`).
- **Що підтверджує:** виконання `REQ-T1` (≥ 35 тестів) і `OPT-1` (фазинг та 4 інваріанти).

### Скріншот 2 — Звіт покриття Line Coverage і Branch Coverage (`02_coverage_report.png`)
- **Каталог:** `contracts/`.
- **Команда (PowerShell):**
  ```powershell
  ..\runtime\tools\foundry\forge.exe coverage --match-contract BranchCoverageTest --no-match-coverage "(contracts/mocks|foundry-test)/.*" --report summary
  ```
  *(Додатково за бажанням: `npm run coverage` для таблиці Hardhat Line/Statement.)*
- **Очікуваний результат:** зведена таблиця `forge coverage` із **100.00%** у всіх 4 колонках (`% Lines`, `% Statements`, `% Branches`, `% Funcs`) для `AccessPayment.sol`, `CacheAuditRegistry.sol`, `ImageRegistry.sol` і `Total (201/201, 204/204, 37/37, 38/38)`.
- **Що зберегти:** усю таблицю покриття разом із рядком `Total`.
- **Що підтверджує:** виконання `REQ-T2` (покриття рядків і гілок ≥ 85%, фактично `100.00%`).

### Скріншот 3 — Звіт статичного аналізатора Slither (`03_slither_report.png`)
- **Каталог:** `contracts/`.
- **Команда (PowerShell):**
  ```powershell
  $env:PATH = (Resolve-Path ..\runtime\tools\foundry).Path + ";" + $env:PATH
  ..\runtime\.venv-security\Scripts\slither.exe . --compile-force-framework foundry --filter-paths "node_modules|contracts/mocks|foundry-test"
  ..\.venv\Scripts\python.exe ..\scripts\ci\check_slither.py ..\docs\lab2\security\slither-production.json --summary-file ..\docs\lab2\security\slither-contract-summary.txt
  ```
- **Очікуваний результат:** вивід Slither `0.11.6` (`4 result(s) found`, `0 High`, без зауважень у `CacheAuditRegistry.sol`) та `Slither gate PASSED: zero High/Critical and zero new untriaged production findings.`
- **Що зберегти:** вивід зауважень Slither і фінальний рядок `Slither gate PASSED`.
- **Що підтверджує:** виконання `REQ-T3` (реальний запуск статичного аналізатора без приглушень).

### Скріншот 4 — Верифіковані контракти та транзакції в Sepolia Etherscan (`04_sepolia_etherscan.png`)
- **Середовище:** браузер (без запуску будь-яких нових транзакцій).
- **Сторінки для відкриття та збереження (рекомендовано 2 скріншоти: `04a_sepolia_verified_code.png` і `04b_sepolia_transactions.png`):**
  1. Верифікований код (зелена позначка `Contract Source Code Verified`, Solidity `v0.8.38+commit.1835d247`, `cancun`):
     - `ImageRegistry`: https://sepolia.etherscan.io/address/0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De#code
     - `AccessPayment`: https://sepolia.etherscan.io/address/0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5#code
     - `CacheAuditRegistry`: https://sepolia.etherscan.io/address/0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88#code
  2. Списки реальних транзакцій та ключові tx (`buyAccess`, `publishAudit`, `withdraw`, `revokeAccess`, `replaceOracle`):
     - `Owner`: https://sepolia.etherscan.io/address/0x97ef2AB0C68D957DEB13D4FAA9fF4BfF6D3CD2eF
     - `publishAudit`: https://sepolia.etherscan.io/tx/0xa9c4100208a25cd077719fdd5b9921ec61d64bfc241fe05a2730fbda9866b528
     - `buyAccess`: https://sepolia.etherscan.io/tx/0x35cf0b887c4a5d456fc48fc9f87e8e9c4324e4c294f7a82ff889ff62d3947389
- **Що підтверджує:** виконання `REQ-D2` і `REQ-D3` у публічній тестовій мережі Sepolia.

### Скріншот 5 — Перевірка цілісності оригінального та підміненого файлу (`05_integrity_check.png`)
- **Каталог:** корінь репозиторію (3 вкладки терміналу VS Code PowerShell; використовується **локальна** мережа та ізольовані каталоги ключів, щоб не чіпати Sepolia-ключі!).
- **Термінал 1 (IPFS Kubo):**
  ```powershell
  $env:IPFS_PATH = (Resolve-Path .\runtime\ipfs).Path
  .\runtime\tools\kubo\ipfs.exe daemon
  ```
- **Термінал 2 (локальна мережа Hardhat):**
  ```powershell
  npm --prefix contracts run node
  ```
- **Термінал 3 (ізольований локальний `deploy → seed → demo`):**
  ```powershell
  $env:FILE_KEYS_DIR = ".\runtime\keys-local-demo"
  $env:COLD_STORAGE_DIR = ".\runtime\cold-local-demo"
  npm --prefix contracts run deploy:local
  .\.venv\Scripts\python.exe scripts/seed_demo.py --network localhost --force
  .\.venv\Scripts\python.exe scripts/run_demo.py --network localhost --include-incident-demo
  ```
- **Очікуваний результат:** у виводі чітко видно:
  - `[Steps 6-8] ... Original SHA-256 : PASS (MATCH: 0x87e51818...)`
  - `[Step 9] Tampered image copy SHA-256 check: FAIL (MISMATCH: 0x4fd1d1bd...)`
  - `[Steps 13-14] ... Input SHA-256 : PASS (MATCH)`, `Report SHA-256 : PASS (MATCH)`, `Tampered report : FAIL (MISMATCH)`
  - `DEMO RESULT: ALL 17 STEPS PASSED`.
- **Що зберегти:** фрагмент терміналу з кроками `[Steps 6-8]`..`[Step 17]` та `DEMO RESULT: ALL 17 STEPS PASSED` (після скріншота зупинити термінали 1–2 і за бажанням видалити `runtime\keys-local-demo` і `runtime\cold-local-demo`).
- **Що підтверджує:** виконання `REQ-S1`, `REQ-S2`, `REQ-D1`, `REQ-D3`.

*(Додатково для підтвердження `OPT-6` рекомендовано зробити бонусний скріншот `06_github_actions_ci.png` сторінки https://github.com/BluffBatton/hybrid-image-storage/actions/runs/46204154051 із 5 зеленими jobs.)*

---

## 6. Пропонована структура звіту ЛР №2 (українською мовою, за методичкою та стилем ЛР №1)

1. **Титульний аркуш** (за зразком ЛР №1: ХНУРЕ, кафедра ПІ, тема «Гібридне сховище зображень із прогнозом звернень», розподіл внеску учасників команди, Харків 2026).
2. **Що змінилося порівняно з ЛР №1 і чому** *(обов’язковий початковий розділ за методичкою!)* — таблиця з `docs/lab2/changes-from-lab1.md` (10 узгоджених змін із обґрунтуванням).
3. **Мета роботи та межі реалізації ЛР №2** — з `docs/lab2/specification.md` та `README.md`.
4. **Оновлені архітектурні діаграми смартконтрактів:**
   - Рисунок 2.1 — Оновлена UML-діаграма класів (`docs/lab2/diagrams/01_contract_classes_lab2.png`);
   - Рисунок 2.2 — Оновлена UML-діаграма станів сутності `Image` (`docs/lab2/diagrams/02_image_states_lab2.png`).
5. **Специфікація та реалізація смартконтрактів:**
   - Таблиці функцій, ролей, подій та власних помилок (`§2` цього документа);
   - Короткі ключові фрагменти коду з поясненням рішень: скінченний автомат (`suspendImage`/`activateImage`), pull-виведення CEI + `ReentrancyGuard` + доведений `unchecked` (`withdraw`), атомарна заміна оракула + захист `ORACLE_ROLE` (`replaceOracle`, `grantRole` override), `publishAudit`.
6. **Позаланцюгове сховище (IPFS Kubo, AES-256-GCM, SHA-256) та заглушка оракула:**
   - Формат зашифрованого об’єкта (`HIMG` v1), fallback на холодне сховище, канонічний JSON-звіт `mock-v1.0`, перевірка справжнього й підміненого файлу + **Скріншот 5**.
7. **Автоматизоване тестування та покриття коду:**
   - Тест-план (`docs/lab2/test-plan.md`), зведення 58 Mocha + 20 Foundry + 32 Python тестів + **Скріншот 1**;
   - Таблиця покриття 100.00% Lines & Branches (`§3` цього документа) + **Скріншот 2**.
8. **Статичний аналіз безпеки (Slither) та контрольний список 6 класів вразливостей:**
   - Таблиця результатів Slither і розбір `S-01..S-04` (`docs/lab2/security-analysis.md` §4) + **Скріншот 3**;
   - Розбір 6 обов’язкових класів вразливостей (`docs/lab2/security-analysis.md` §5–§7).
9. **Аналіз витрат газу, оптимізації та вартість сценарію:**
   - 3 оптимізації (`OPT-GAS-1..3`) і таблиця газу «до/після» (`docs/lab2/gas-analysis.md` §2–§3);
   - Стовпчикова діаграма (`docs/lab2/gas/gas-comparison.svg`);
   - Вартість головного сценарію в ETH і USD за 10 та 30 Gwei (`docs/lab2/gas-analysis.md` §5);
   - Порівняння локального газу (`cancun`) з фактичним газом у Sepolia (`docs/lab2/sepolia-deployment.md` §6).
10. **Розгортання, верифікація та демонстрація в Ethereum Sepolia:**
    - Таблиця 3 верифікованих контрактів, посилання Etherscan, реєстр 17 транзакцій, `seed`, `demo`, аварійний сценарій і аналіз залишкових обмежень прототипу (`imageId=1, 2`, балансировник RPC, локальне сховище ключів) (`docs/lab2/sepolia-deployment.md`) + **Скріншот 4**.
11. **Додаткові завдання (`OPT-1` і `OPT-6`):**
    - `OPT-1`: 8 fuzz-тестів (16 000 ітерацій) і 4 інваріанти `INV-01..INV-04` (`docs/lab2/fuzz-analysis.md`);
    - `OPT-6`: `.github/workflows/ci.yml`, 5 jobs у hosted GitHub Actions (`#46204154051`) + бонусний скріншот CI.
12. **Висновки, обмеження прототипу, джерела та посилання на репозиторій:**
    - Репозиторій GitHub (`https://github.com/BluffBatton/hybrid-image-storage`, гілка `feature/lab2-blockchain`).
13. **Таблиця самоперевірки** (`§4` цього документа) та підготовка до 6 питань захисту з методички.
