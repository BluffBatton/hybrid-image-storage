# План тестування та системні інваріанти (ЛР №2)

План тестування відповідає `docs/lab2/specification.md`, обов’язковим вимогам методички ЛР №2 (**≥ 35 автоматизованих тестів**, **покриття рядків ≥ 85%**, **покриття гілок ≥ 85%**) та обраному додатковому завданню **OPT-1** (фазинг-тестування і ≥ 3 системні інваріанти).

Усього заплановано **58 обов’язкових тест-кейсів** (модульні, інтеграційні, негативні, на події, reentrancy, керування часом локальної мережі) + **4 фазинг/інваріантні набори** (`INV-01..INV-04`). Стек тестів: Hardhat 3 + Mocha + `ethers.js`.

> Статус на поточний момент: **усі 58 обов’язкових тестів Hardhat/Mocha (`ImageRegistry` 14 + `AccessPayment` 24 + `CacheAuditRegistry` 15 + `Integration INT-01..INT-05` 5) реалізовано й успішно пройдено (58/58)**; додатково реалізовано **8 ізольованих Solidity-тестів Foundry** (`BranchCoverage.t.sol`, Line `100.00%`, Branch `100.00%`), **8 fuzz-тестів** (`Fuzz.t.sol`, 1 000 ітерацій × 2 seed = 16 000) і **4 stateful-інваріанти `INV-01..INV-04`** (`Invariants.t.sol`, 256 runs × depth 64 × 2 seed = 32 768 викликів, `fail_on_revert = true`, **OPT-1 виконано**), а також **32 Python-тести** (`25` модульних + `7` живих інтеграційних проти IPFS Kubo `0.43.1` і Hardhat Network, включно з живою локальною EIP-1559 транзакцією).

## 1. Структура тестів і fixtures

- `contracts/test/ImageRegistry.test.ts` — модульні тести `ImageRegistry` (14 кейсів, **реалізовано й пройдено**).
- `contracts/test/AccessPayment.test.ts` — модульні та інтеграційні тести `AccessPayment` із реальним `ImageRegistry` (24 кейси, **реалізовано й пройдено**).
- `contracts/test/CacheAuditRegistry.test.ts` — модульні тести `CacheAuditRegistry` (15 кейсів, **реалізовано й пройдено**).
- `contracts/test/Integration.test.ts` — наскрізні інтеграційні сценарії взаємодії трьох контрактів `INT-01..INT-05` (5 кейсів, **реалізовано й пройдено**).
- `contracts/foundry-test/BranchCoverage.t.sol` — ізольовані Solidity-тести Foundry (`forge coverage`) для реального машинного вимірювання Branch Coverage (`BRDA`/`BRF`/`BRH`, 8 тестів, **реалізовано й пройдено**).
- `contracts/foundry-test/Fuzz.t.sol` — 8 stateless fuzz-тестів усіх трьох контрактів (`1 000` runs на тест, **реалізовано й пройдено**).
- `contracts/foundry-test/Invariants.t.sol` — `SystemHandler` (13 дій) і 4 системні stateful-інваріанти `INV-01..INV-04` (`OPT-1`, `256` runs × `depth 64`, **реалізовано й пройдено**).
- `backend/tests/test_storage_unit.py` (12 модульних), `backend/tests/test_storage_integration.py` (2 живих інтеграційних), `backend/tests/test_e2e_integration.py` (2 живих інтеграційних: 19-кроковий головний сценарій і матриця негативних сценаріїв), `backend/tests/test_deployment_and_signing.py` (7 модульних + 1 живий локальний EIP-1559 тест підпису), `oracle/tests/test_mock_oracle.py` (6 модульних + 2 живих інтеграційних) — **32/32 пройдено**.
- Тестовий mock (лише для тестів, не production): `contracts/contracts/mocks/ReentrantAttacker.sol` (**реалізовано**) для перевірки захисту `withdraw` від повторного входу та обробки `TransferFailed`.
- Спільні fixtures із розділеними акаунтами: `admin`, `pauser`, `oracle`, `newOracle`, `owner`, `buyer`, `otherUser`.

## 2. Модульні тести `ImageRegistry` (14 кейсів — реалізовано)

| ID | Категорія | Сценарій | Очікуваний результат / подія / помилка |
|---|---|---|---|
| IR-01 | Позитивний / Розгортання | Коректне розгортання з `admin` і `pauser` | Призначено `DEFAULT_ADMIN_ROLE` і `PAUSER_ROLE`; `totalImages() == 0` |
| IR-02 | Негативний / Розгортання | Передача `address(0)` для `admin` або `pauser` у конструктор | Revert `InvalidAddress()` |
| IR-03 | Позитивний / FSM / Подія | `registerImage` із валідними `cid` і `originalHash` | `imageId == 1`, статус одразу `Active`, `ownerOf(1) == owner`, `exists(1) == true`, `isImageActive(1) == true`, збережено `registeredAt`, подія `ImageRegistered` |
| IR-04 | Позитивний / Граничний | Послідовна реєстрація кількох зображень різними власниками та дозволена повторна реєстрація того самого CID/хешу | Ідентифікатори зростають `1, 2, 3`, `totalImages()` відповідає кількості |
| IR-05 | Негативний / Валідація | Порожній `cid`, `cid` довший за `MAX_CID_LENGTH` (128), або `originalHash == bytes32(0)`; гранична довжина 128 байтів | Revert `InvalidImageData()` без зміни стану; рівно 128 байтів приймається |
| IR-06 | Негативний / Граничний | Виклики `getImage`, `ownerOf`, `getImageStatus` для неіснуючого (`Unregistered`) `imageId` (`0`, `1`, `999`) | Revert `ImageNotFound(imageId)`; `exists == false`, `isImageActive == false` |
| IR-07 | Позитивний / FSM / Подія | `suspendImage` власником: `Active → Suspended` | Статус `Suspended`, `isImageActive == false`, подія `ImageStatusChanged` |
| IR-08 | Позитивний / FSM / Подія | `activateImage` власником: `Suspended → Active` | Статус `Active`, `isImageActive == true`, подія `ImageStatusChanged` |
| IR-09 | Негативний / Роль | Спроба сторонньої адреси (зокрема `admin` чи `pauser`) викликати `suspendImage` або `activateImage` | Revert `NotOwner(imageId, caller)` |
| IR-10 | Негативний / FSM | Неприпустимі переходи: `activateImage` для вже `Active`, `suspendImage` для вже `Suspended`; виклик для `Unregistered` (`0`, `999`) | Revert `InvalidImageTransition(imageId, current, target)` для повторних переходів; `ImageNotFound` для `Unregistered` |
| IR-11 | Позитивний / Пауза | `pause()` та `unpause()` від `PAUSER_ROLE` | Події `Paused`/`Unpaused`; під час паузи мутації відхиляються з `EnforcedPause()`, читання та збережені стани доступні, `isImageActive == false`, ролі керуються, після `unpause()` робота відновлюється |
| IR-12 | Негативний / Роль | Спроба викликати `pause()` або `unpause()` без `PAUSER_ROLE` | Revert `AccessControlUnauthorizedAccount` |
| IR-13 | Позитивний / FSM / Метадані | Багаторазові переходи `Active ↔ Suspended` | Незмінні поля (`owner`, `registeredAt`, `originalHash`, `cid`) зберігаються без змін |
| IR-14 | Позитивний і негативний / Ролі | Відкликання `PAUSER_ROLE` через `DEFAULT_ADMIN_ROLE` та спроба керування ролями не адміном | Відкликаний акаунт більше не може викликати `pause()`; не адмін отримує `AccessControlUnauthorizedAccount` |

## 3. Модульні та інтеграційні тести `AccessPayment` (24 кейси — реалізовано)

| ID | Категорія | Сценарій | Очікуваний результат / подія / помилка |
|---|---|---|---|
| AP-01a | Позитивний / Розгортання | Ініціалізація `immutable imageRegistry`, ролей `DEFAULT_ADMIN_ROLE` і `PAUSER_ROLE`, початкового стану | Коректні ролі, `paused() == false`, баланс і умови продажу нульові |
| AP-01b | Негативний / Розгортання | Передача `address(0)` для `registry`, `admin` або `pauser` у конструктор | Revert `InvalidAddress()` |
| AP-02 | Позитивний / Подія | `setSale` власником: увімкнення, зміна ціни й вимкнення продажу без скасування наявних дозволів | Зберігаються `SaleTerms`, подія `SaleChanged`, раніше виданий доступ зберігається |
| AP-03a | Негативний / Роль і валідація | `enabled = true` з `priceWei = 0`; виклик `setSale` не власником (`otherUser`, `admin`, `pauser`) | Revert `InvalidParameters` і `NotOwner` без зміни стану |
| AP-03b | Негативний / FSM і пауза | `setSale` для неіснуючого, `Suspended` або призупиненого `ImageRegistry` зображення | Revert `ImageNotFound` або `ImageNotActive` |
| AP-04 | Позитивний / Подія | `grantAccess` власником для активного зображення; відмова сторонньому користувачу | `hasAccess == true` (діє до відкликання), подія `AccessGranted` |
| AP-05a | Негативний / Валідація | `grantAccess` для `address(0)`, самого власника та повторна видача | Revert `InvalidParameters`, `AlreadyHasAccess` |
| AP-05b | Негативний / Роль і FSM | `grantAccess` не власником (`otherUser`, `admin`, `pauser`), для неіснуючого або `Suspended` зображення | Revert `NotOwner`, `ImageNotFound`, `ImageNotActive` |
| AP-06 | Позитивний / Подія і FSM | `revokeAccess` у `Active` і `Suspended`, відновлення невідкликаного дозволу після `activateImage`, збереження відкликання | Подія `AccessRevoked`; відкликаний доступ не повертається, невідкликаний повертається |
| AP-07 | Негативний / Повторний виклик | `revokeAccess` для `address(0)`, без дозволу, повторний виклик, не власником, для неіснуючого зображення | Revert `InvalidParameters`, `AccessNotGranted`, `NotOwner`, `ImageNotFound` |
| AP-08 | Позитивний / Оплата / Подія | `buyAccess(imageId, deadline)` до дедлайну за точну ціну (pull-payment) | `hasAccess == true`, `balanceOf(owner) == priceWei`, гаманець власника не змінюється, подія `AccessPurchased` |
| AP-09 | Позитивний / Час / Граничний | Виклик `buyAccess` точно на межі `block.timestamp == deadline` | Успішна купівля (дедлайн включний) |
| AP-10 | Негативний / Час і дедлайн | Перемотування часу локальної мережі за `deadline` (`time.increase`) | Revert `DeadlineExpired` без зміни стану |
| AP-11 | Негативний / Оплата і front-running | Вимкнений продаж, недоплата, переплата та зміна ціни власником до виконання купівлі | Revert `SaleDisabled` або `WrongPayment` без зміни стану |
| AP-12 | Негативний / Повторний виклик | Повторний `buyAccess` (після купівлі або `grantAccess`) та спроба власника купити власне зображення | Revert `AlreadyHasAccess(imageId, user)` |
| AP-13 | Негативний / FSM | `buyAccess` для неіснуючого (`Unregistered`) або `Suspended` зображення | Revert `ImageNotFound` або `ImageNotActive` |
| AP-14 | Позитивний / Власник і граничний | Автоматичний доступ власника для `Active`, `false` при `Suspended`, відсутньому ID або `address(0)` | Повна узгодженість із `ImageRegistry` |
| AP-15 | Позитивний / Виведення / Подія | Частковий і повний `withdraw`, точний облік газу в ETH-балансі, ізоляція балансів кількох власників, `INV-01` | Подія `FundsWithdrawn`, точний ETH-баланс, `contractBalance >= sum(_balances)` |
| AP-16 | Негативний / Виведення | `withdraw(0)`, перевищення балансу, спроба вивести чужі кошти (`admin`, `otherUser`, `buyer`) | Revert `InvalidParameters`, `InsufficientBalance` |
| AP-17a | Негативний / Reentrancy | Атака через `ReentrantAttacker` із реальним заробленим балансом при наявності коштів іншого власника | `reentryAttempts == 1`, `reentryBlocked == true` (`ReentrancyGuardReentrantCall`), інші кошти не зачеплено, `INV-01` збережено |
| AP-17b | Негативний / Невдалий переказ | Отримувач відхиляє ETH (`rejectEth = true`) | Revert `TransferFailed()` із повним відкатом `_balances` |
| AP-18a | Позитивний / Пауза `AccessPayment` | `pause()` блокує `setSale`, `grantAccess`, `buyAccess`, `withdraw` і робить `hasAccess == false`, але залишає `revokeAccess`, читання і ролі; `unpause()` відновлює | Точна відповідність політиці паузи |
| AP-18b | Позитивний і негативний / Пауза `ImageRegistry` і прямий ETH | Пауза `ImageRegistry` робить `hasAccess == false` і блокує `buyAccess`, залишаючи `withdraw`; неавторизований `pause`/`unpause` → revert; прямий переказ ETH → revert | Fail-closed взаємодія обох контрактів і захист від випадкового ETH |
| AP-19 | Позитивний / Обмеження прототипу | Відкликання платного доступу без автоматичного refund та повторна купівля цим самим покупцем | Баланс власника зберігається; повторна купівля успішна |

## 4. Модульні тести `CacheAuditRegistry` (15 кейсів — реалізовано)

| ID | Категорія | Сценарій | Очікуваний результат / подія / помилка |
|---|---|---|---|
| CA-01 | Позитивний / Розгортання | Валідне розгортання з `admin`, `pauser`, `initialOracle` | Ролі призначено, `activeOracle() == initialOracle`, `PREDICTION_SCALE == 100`, `MAX_REPORT_URI_LENGTH == 256`, `totalAudits() == 0` |
| CA-02 | Негативний / Розгортання | Передача `address(0)` для `admin`, `pauser` або `initialOracle` | Revert `InvalidAddress()` |
| CA-03a | Позитивний / Оракул / Події | Перша публікація `publishAudit` від `ORACLE_ROLE` | `auditId == 1`, збережено всі 11 полів `AuditRecord` (включно з `oracle` і `publishedAt`), `isModelRegistered == true`, події `ModelVersionRegistered` та `AuditPublished` |
| CA-03b | Позитивний / Граничний | Нульовий прогноз (`0`), `shouldCache = false`, майбутній прогнозний період і кілька зображень зі спільними `modelVersion`/`inputDataHash`/періодом | Усі записи збережено з унікальними `reportHash`, `totalAudits() == 2` |
| CA-04 | Позитивний / Версії моделей | Повторна публікація з тією самою `modelVersion` і нова публікація іншої версії | `ModelVersionRegistered` не дублюється для відомої версії й емітується один раз для нової |
| CA-05 | Негативний / Роль | Виклик `publishAudit` без `ORACLE_ROLE` (`otherUser`, `admin`, `pauser`) | Revert `AccessControlUnauthorizedAccount` без зміни стану |
| CA-06a | Негативний / Валідація | Нульові `imageId`, `modelVersion`, `inputDataHash` або `reportHash` | Revert `InvalidReport()` без зміни стану |
| CA-06b | Негативний і граничний / Валідація | Порожній або > 256 байтів `reportURI`, `periodStart == 0` або `periodStart >= periodEnd`; гранична довжина 256 байтів | Некоректні → `InvalidReport()`; рівно 256 байтів приймається |
| CA-07 | Негативний / Повторний виклик | Повторна публікація з тим самим `reportHash` | Revert `DuplicateReport(reportHash)` без зміни стану |
| CA-08 | Позитивний / Заміна оракула | `replaceOracle(newOracle)` від `DEFAULT_ADMIN_ROLE` | Подія `OracleReplaced`; старий оракул відхиляється, новий публікує, історичний запис незмінний |
| CA-09 | Негативний / Заміна оракула | `replaceOracle` не адміном, з `address(0)` або на поточну адресу оракула | Revert `AccessControlUnauthorizedAccount`, `InvalidAddress`, `SameOracleAddress` |
| CA-10a | Негативний / Інваріант ролі | Прямі `grantRole`, `revokeRole`, `renounceRole` для `ORACLE_ROLE` | Revert `UseOracleManagementFunctions()` |
| CA-10b | Позитивний / Інші ролі | Стандартні `grantRole`, `revokeRole`, `renounceRole` для `PAUSER_ROLE` | Штатна робота OpenZeppelin `AccessControl` |
| CA-11a | Позитивний / Пауза | `pause()` блокує `publishAudit`, залишає читання й `replaceOracle`, `unpause()` відновлює публікацію для нового оракула | Повна працездатність сценарію інцидентного реагування |
| CA-11b | Негативний / Пауза і читання | `pause`/`unpause` без `PAUSER_ROLE`; `getAudit(0/1/999)` → `AuditNotFound`; невідомі `reportHash`/`modelVersion` → `0`/`false` | Точна відповідність специфікації |

## 5. Інтеграційні тести (5 кейсів — реалізовано)

| ID | Сценарій | Що перевіряється |
|---|---|---|
| INT-01 | Повний наскрізний сценарій ЛР №2 | Реєстрація (`Active`) → `setSale` → `buyAccess` → перевірка `hasAccess` і `originalHash` → `withdraw` → `publishAudit` оракулом |
| INT-02 | Життєвий цикл `Active → Suspended → Active` | Після `suspendImage` `hasAccess` стає `false` (fail-closed) і нові покупки/налаштування блокуються, але власник може викликати `withdraw` і `revokeAccess`; після `activateImage` невідкликаний дозвіл знову діє |
| INT-03 | Відкликання платного дозволу та повторна купівля | `buyAccess` → `revokeAccess` (`hasAccess == false`, баланс власника не зменшується — задокументоване обмеження прототипу) → повторна купівля доступу цим самим користувачем успішна |
| INT-04 | Інцидент компрометації оракула | `PAUSER_ROLE` викликає `pause()` → старий оракул заблокований → `DEFAULT_ADMIN_ROLE` викликає `replaceOracle(newOracle)` → `unpause()` → новий оракул публікує запис; попередні записи аудиту незмінні зі старою адресою `oracle` |
| INT-05 | Керування часом мережі | Після перемотування часу (`evm_increaseTime`) прострочений `buyAccess` відхиляється (`DeadlineExpired`), свіжий `deadline` проходить, а `AuditRecord.publishedAt` відповідає поточному `block.timestamp` при збереженні довільного майбутнього `[periodStart, periodEnd)` |

## 6. Фазинг-тестування та системні інваріанти (`OPT-1`)

На випадкових (детермінованих за seed) послідовностях операцій реєстрації, зміни стану, продажу, купівлі, відкликання, часткового виведення, публікації аудиту та заміни оракула перевіряються 4 системні інваріанти:

1. **`INV-01` (Платоспроможність `AccessPayment`):** у будь-якому стані `address(accessPayment).balance >= sum(_balances[account])` по всіх учасниках (нерівність `>=`, оскільки в Ethereum можливе примусове надходження ETH поза штатними функціями; окремий production-механізм виведення надлишку не додається).
2. **`INV-02` (Fail-closed доступ):** для будь-якого `imageId` і будь-якої адреси `user`, якщо `imageRegistry.getImageStatus(imageId) != ImageStatus.Active`, або `imageRegistry.paused() == true`, або `accessPayment.paused() == true`, то `accessPayment.hasAccess(imageId, user) == false`.
3. **`INV-03` (Єдиний активний оракул `CacheAuditRegistry`):** `activeOracle() != address(0)` і для кожної перевіреної адреси `a` виконується `hasRole(ORACLE_ROLE, a) ⇔ (a == activeOracle())`.
4. **`INV-04` (Незмінність і унікальність аудиту):** для кожного збереженого `auditId` поля `AuditRecord` ніколи не змінюються, `getAuditId(record.reportHash) == auditId`, а `totalAudits()` монотонно не спадає.

## 7. Перевірка позаланцюгової цілісності (IPFS Kubo + AES-256-GCM + SHA-256)

Окремий Python-сценарій перевіряє:
1. Обчислення `originalHash = SHA-256(originalBytes)`, шифрування AES-256-GCM, додавання в локальний нативний Kubo (`cid`), реєстрація `(cid, originalHash)` у `ImageRegistry`.
2. Отримання об’єкта за `cid`, розшифрування та звірка SHA-256 із `ImageRegistry` → **успішний збіг (`MATCH`)**.
3. Зміна 1 байта отриманого файлу (підміна) і повторна звірка SHA-256 з еталоном у `ImageRegistry` → **виявлення підміни (`MISMATCH`)**.
