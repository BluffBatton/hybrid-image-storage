# Звіт статичного аналізу та перевірки безпеки смартконтрактів (ЛР №2)

Цей документ фіксує результати виконання обов’язкових вимог **`REQ-T3`** (статичний аналіз **Slither** із розбором кожного зауваження) та **`REQ-T4`** (контрольний список **6 обов’язкових класів вразливостей**) методичних вказівок ЛР №2 для проєкту **«Гібридне сховище зображень із прогнозом звернень»**.

Усі результати отримано шляхом фактичного запуску інструментів без вимкнення детекторів, без приглушення попереджень (`slither-disable`) і без зміни архітектури.

---

## 1. Фактичні версії інструментів і середовища аналізу

Оскільки `slither-analyzer` вимагає `web3<8,>=7.10`, тоді як робоче середовище проєкту `.venv` зафіксоване на `web3==8.0.0` (таблиця 1.11 ЛР №1), інструменти безпеки встановлено в окреме ізольоване віртуальне середовище `runtime/.venv-security` (виключене з Git) без впливу на залежності проєкту.

| Компонент | Фактична версія | Призначення |
|---|---|---|
| `slither-analyzer` | `0.11.6` | Статичний аналізатор Solidity (102 детектори) |
| `crytic-compile` | `0.4.2` | Інтеграція компіляції зі Slither через Foundry |
| `solc-select` | `1.2.0` | Залежність `crytic-compile` |
| `web3` (у `.venv-security`) | `7.16.0` | Ізольована залежність Slither (робочий `.venv` залишився на `web3==8.0.0`) |
| Python | `3.14.5` | Середовище виконання |
| Solidity (`solc`) | `0.8.38` (`evmVersion: cancun`, optimizer `runs: 200`) | Компілятор смартконтрактів |
| Foundry (`forge`) | `1.10.1` (`runtime/tools/foundry/`) | Бекенд компіляції для `crytic-compile` та Branch Coverage |
| Hardhat | `3.21.2` | Основний фреймворк розробки й тестування |
| `@openzeppelin/contracts` | `5.6.1` | `AccessControl`, `Pausable`, `ReentrancyGuard` |

**Обґрунтування вибору `--compile-force-framework foundry`:** `crytic-compile 0.4.2` орієнтований на формат артефактів Hardhat 2, тоді як проєкт використовує Hardhat 3 (`3.21.2`). Ізольована конфігурація `contracts/foundry.toml` компілює **ті самі** production-вихідники `contracts/contracts/` з тими самими версіями `solc 0.8.38`, `evmVersion: cancun` і `node_modules/@openzeppelin/contracts/` (`5.6.1`) без жодного дублювання коду.

---

## 2. Відтворюване встановлення та команди запуску

### 2.1. Встановлення в окреме віртуальне середовище

```powershell
py -m venv runtime\.venv-security
.\runtime\.venv-security\Scripts\python.exe -m pip install -r requirements-security.txt
```

### 2.2. Точні команди запуску Slither

Запуск виконується з каталогу `contracts/` із `forge` у `PATH` (усі 102 детектори увімкнені, жодних `--exclude` чи `slither-disable`):

```powershell
# 1. Підтвердження завантаження та аналізу всіх трьох production-контрактів
slither . --compile-force-framework foundry --print contract-summary

# 2. Повний нефільтрований аналіз (усі 13 контрактів включно з OpenZeppelin і тестовим mock)
slither . --compile-force-framework foundry --json ../docs/lab2/security/slither-unfiltered.json

# 3. Основний звіт по production-коду (фільтрація лише сторонньої бібліотеки та тестових файлів)
slither . --compile-force-framework foundry --filter-paths "node_modules|contracts/mocks|foundry-test" --json ../docs/lab2/security/slither-production.json
```

**Пояснення використаного фільтра `--filter-paths "node_modules|contracts/mocks|foundry-test"`:**
- `node_modules` — стороння аудитована бібліотека `@openzeppelin/contracts@5.6.1` (її взаємодія з нашими контрактами все одно аналізується Slither під час побудови графа викликів і наслідування, а повний нефільтрований звіт збережено окремо);
- `contracts/mocks` — тестовий контракт `ReentrantAttacker.sol`, який не розгортається в production і навмисно містить функцію атаки повторного входу;
- `foundry-test` — тестові Solidity-файли для `forge coverage`.

### 2.3. Команди для майбутнього GitHub Actions CI (`OPT-6`)

Для подальшої інтеграції в CI (workflow створюється на окремому етапі):

```bash
python3 -m venv .venv-security
.venv-security/bin/pip install -r requirements-security.txt
cd contracts
../.venv-security/bin/slither . --compile-force-framework foundry \
  --filter-paths "node_modules|contracts/mocks|foundry-test" \
  --fail-high
```

---

## 3. Підтвердження аналізу трьох основних контрактів

Команда `--print contract-summary` ([slither-contract-summary.txt](security/slither-contract-summary.txt)) підтвердила завантаження й повний аналіз **13 контрактів із 102 детекторами**, серед яких усі три production-контракти з їхніми функціями та успадкованими базовими контрактами OpenZeppelin:
- **`ImageRegistry`** (13 зовнішніх/публічних функцій + `AccessControl`, `Pausable`, `IImageRegistry`);
- **`AccessPayment`** (12 зовнішніх/публічних функцій + `AccessControl`, `Pausable`, `ReentrancyGuard`);
- **`CacheAuditRegistry`** (13 зовнішніх/публічних функцій + `AccessControl`, `Pausable`).

---

## 4. Результати Slither та розбір кожного зауваження

### 4.1. Зведена статистика

| Зріз аналізу | Контрактів | Детекторів | High | Medium | Low | Informational | Optimization | Усього |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **Production-контракти** (`--filter-paths`) | 13 проаналіз. (3 prod у звіті) | 102 | **0** | **1** | **2** | **1** | **0** | **4** |
| **Повний нефільтрований прогін** (з OZ і mock) | 13 | 102 | **0** | **2** | **3** | **16** | **0** | **21** |

- У **`CacheAuditRegistry.sol`** не виявлено **жодного зауваження** серед усіх 102 детекторів.
- По виробничих контрактах виявлено **0 підтверджених вразливостей (`Confirmed vulnerability = 0`)**.

### 4.2. Повний розбір 4 зауважень у production-коді

| # | Детектор | Impact / Confidence | Контракт, функція, рядок | Опис проблеми Slither | Застосовність і можливі наслідки | Статус | Обґрунтування та підтверджувальні тести |
|---|---|---|---|---|---|---|---|
| **S-01** | `incorrect-equality` | `Medium` / `High` | `ImageRegistry.validImage(uint256)` (`contracts/ImageRegistry.sol#79-84`, рядок `80`) | `_images[imageId].status == ImageStatus.Unregistered` позначено як небезпечну строгу рівність | **Не застосовне.** Наслідки відсутні: `status` — дискретний 3-значний `enum`, який не залежить від часу чи балансу ETH | **False positive** | Надмірна апроксимація taint-аналізу Slither на рівні `struct`: оскільки `ImageRecord.registeredAt` записує `uint64(block.timestamp)` (рядок 116), Slither позначає всю структуру `_images[imageId]` як «забруднену часом» і хибно вважає `status == ImageStatus.Unregistered` порівнянням із міткою часу. Насправді `status` змінюється лише детерміновано (`Active` / `Suspended`). Виправлення не потрібне. Тести: `IR-03`, `IR-06`, `IR-07`, `IR-08`, `IR-10`. |
| **S-02** | `timestamp` | `Low` / `Medium` | `ImageRegistry.exists(uint256)` (`contracts/ImageRegistry.sol#172-174`, рядок `173`) | `_images[imageId].status != ImageStatus.Unregistered` позначено як порівняння з `block.timestamp` | **Не застосовне.** Функція взагалі не звертається до `block.timestamp` чи `registeredAt` | **False positive** | Та сама надмірна taint-апроксимація структури `ImageRecord` через поле `registeredAt`. Перевірка `status != ImageStatus.Unregistered` є точною перевіркою існування запису. Виправлення не потрібне. Тести: `IR-03`, `IR-06`, `IR-07`. |
| **S-03** | `timestamp` | `Low` / `Medium` | `AccessPayment.buyAccess(uint256,uint64)` (`contracts/AccessPayment.sol#201-232`, рядок `205`) | Порівняння `block.timestamp > deadline` | **Застосовне за специфікацією.** Невеликий зсув часу блоку валідатором (кілька секунд) на межі `deadline` може лише спричинити `revert DeadlineExpired` (із поверненням ETH) або виконання на 1 слот раніше; викрадення коштів чи обхід оплати неможливі | **Accepted risk** | Дедлайн у `buyAccess` введено навмисно згідно зі специфікацією (`docs/lab2/specification.md` §4.2) для захисту покупця від виконання застарілої транзакції. В Ethereum PoS інтервал слота фіксований (12 с), а типові дедлайни задаються у хвилинах/годинах (`+3600` с). Виправлення не потрібне. Тести: `AP-08`, `AP-09`, `AP-10`, `INT-05`. |
| **S-04** | `low-level-calls` | `Informational` / `High` | `AccessPayment.withdraw(uint256)` (`contracts/AccessPayment.sol#237-253`, рядок `249`) | Низькорівневий виклик `payable(msg.sender).call{value: amountWei}("")` | **Застосовне (свідомий безпечний патерн).** За відсутності CEI/guard міг би створити ризик повторного входу, але в нашому контракті всі передумови захисту дотримано | **Informational** | `.call{value: ...}("")` є рекомендованим сучасним способом переказу ETH (на відміну від застарілих `transfer`/`send` із фіксованим лімітом 2300 газу, який ламає смарт-гаманці). Ризики повністю закрито: `nonReentrant`, патерн CEI (зменшення `_balances[msg.sender]` та подія `FundsWithdrawn` **до** зовнішнього виклику), обов’язкова перевірка `if (!ok) revert TransferFailed()`, pull-payment лише на `msg.sender`. Тести: `AP-15`, `AP-16`, `AP-17a`, `AP-17b`. |

### 4.3. Розбір 17 зауважень нефільтрованого прогону поза production-кодом

| Детектор | Impact / Confidence | Кількість | Файли | Статус | Обґрунтування |
|---|---|---:|---|---|---|
| `locked-ether` | `Medium` / `High` | 1 | `contracts/mocks/ReentrantAttacker.sol` | **Informational** | Тестовий контракт-атакувальник із `receive()` для тестування `AccessPayment.withdraw`; ніколи не розгортається в production. |
| `reentrancy-benign` | `Low` / `Medium` | 1 | `contracts/mocks/ReentrantAttacker.sol` | **Informational** | Навмисна логіка повторного входу в `ReentrantAttacker.receive()` для перевірки `ReentrancyGuard` у тесті `AP-17a`. |
| `assembly` | `Informational` / `High` | 9 | `node_modules/@openzeppelin/contracts/utils/StorageSlot.sol` | **Informational** | Стандартна аудитована inline-assembly бібліотеки OpenZeppelin `5.6.1`. |
| `pragma` | `Informational` / `High` | 1 | Усі файли (`0.8.38` vs `^0.8.20` / `>=0.8.4` / `>=0.4.16` в OZ) | **Informational** | Усі власні контракти жорстко фіксують `pragma solidity 0.8.38;`; діапазони походять лише з OpenZeppelin, фактична компіляція виконується єдиним `solc 0.8.38`. |
| `solc-version` | `Informational` / `High` | 3 | OpenZeppelin (`IAccessControl`, `AccessControl`, `IERC165` тощо) | **Informational** | Стосується широких pragma-обмежень у коді OpenZeppelin, а не фактично використаного компілятора `solc 0.8.38`. |
| `unindexed-event-address` | `Informational` / `High` | 2 | `node_modules/@openzeppelin/contracts/utils/Pausable.sol` (`Paused`, `Unpaused`) | **Informational** | Стандартні події OpenZeppelin `Pausable` (`5.6.1`); усі власні події проєкту мають коректні `indexed` адреси. |

### 4.4. Виконані виправлення та повторний аналіз

- **Виправлено вразливостей у production Solidity:** `0` (жодної підтвердженої вразливості не виявлено; виробничі контракти та газова базова лінія не змінювалися).
- **Повторний аналіз:** після формування переносимих звітів і перевірки всіх тестів стан контрактів незмінний — результат Slither стабільно відтворюється (`0 High`, `1 Medium [False positive]`, `2 Low [1 False positive, 1 Accepted risk]`, `1 Informational`).

---

## 5. Обов’язковий аналіз шести класів вразливостей (`REQ-T4`)

### 5.1. Повторний вхід (*Reentrancy*)

- **Аналізовані точки:** єдиний зовнішній переказ ETH у всій системі — `AccessPayment.withdraw(uint256)` (`contracts/AccessPayment.sol#237-253`, рядок `249`). Також зовнішні staticcall-звернення до `immutable imageRegistry` відбуваються у `setSale`, `grantAccess`, `revokeAccess`, `buyAccess`, `hasAccess`.
- **Механізми захисту:**
  1. `AccessPayment` успадковує OpenZeppelin `ReentrancyGuard`; обидві фінансові функції (`buyAccess` і `withdraw`) захищені модифікатором `nonReentrant`.
  2. У `withdraw` суворо дотримано **Checks-Effects-Interactions**: спочатку перевірки `amountWei > 0` і `available >= amountWei`, далі обнулення/зменшення `_balances[msg.sender] = available - amountWei` та емісія `FundsWithdrawn`, і лише в кінці зовнішній виклик `payable(msg.sender).call{value: amountWei}("")`.
  3. При невдалому переказі (`!ok`) транзакція повністю відкочується з `TransferFailed()`, відновлюючи `_balances[msg.sender]`.
  4. **Міжфункціональний повторний вхід (cross-function reentrancy):** вхід із `receive()` назад у `withdraw` або `buyAccess` блокується спільним замком `ReentrancyGuard`. Інші мутуючі функції (`setSale`, `grantAccess`, `revokeAccess`) вимагають `onlyImageOwner` і не читають та не змінюють `_balances`, а сам баланс уже списаний до зовнішнього виклику — тому атакувальник не може вплинути на кошти інших власників або вивести понад власний баланс.
  5. У `buyAccess` зовнішніх ETH-переказів немає (pull-payment); взаємодія з довіреним `immutable imageRegistry` є лише `view`-викликами.
- **Підтверджувальні тести:** `AP-17a` (`ReentrantAttacker` із реальним заробленим балансом при наявності коштів іншого власника підтверджує `reentryAttempts == 1`, `reentryBlocked == true`, селектор `ReentrancyGuardReentrantCall()` і збереження `INV-01`), `AP-17b` (`TransferFailed` із відкатом `_balances`), `BranchCoverageTest.test_AccessPayment_BuyWithdrawReentrancyAndPauseBranches`.

### 5.2. Контроль доступу (*Access Control*)

- **Рольова модель:** рівно 3 службові ролі OpenZeppelin `AccessControl` (`DEFAULT_ADMIN_ROLE`, `PAUSER_ROLE` у всіх трьох контрактах; `ORACLE_ROLE` у `CacheAuditRegistry`) + контекстний власник зображення через `ImageRegistry.ownerOf(imageId)`.
- **Перевірені інваріанти авторизації:**
  - `tx.origin` не використовується ніде в контрактах (авторизація виключно за `msg.sender`).
  - `DEFAULT_ADMIN_ROLE` і `PAUSER_ROLE` не можуть призупиняти/активувати чужі зображення, змінювати умови продажу, надавати/відкликати дозволи, виводити чужі кошти чи публікувати аудит.
  - Власник зображення керує лише власним `imageId` (`NotOwner`); виведення коштів у `withdraw` здійснюється виключно з `_balances[msg.sender]`.
  - У `CacheAuditRegistry` прямі виклики `grantRole`, `revokeRole` та `renounceRole` для `ORACLE_ROLE` перевизначено і заблоковано помилкою `UseOracleManagementFunctions()` (`CacheAuditRegistry.sol#225-248`), що унеможливлює обхід інваріанта єдиного активного оракула.
  - Заміна оракула виконується лише `DEFAULT_ADMIN_ROLE` через атомарну `replaceOracle(newOracle)` (залишається доступною під час `pause()`).
- **Сценарій компрометації ключа оракула:**
  - *Що зможе зробити зловмисник:* до моменту блокування — публікувати нові записи аудиту (`publishAudit`) із недостовірними прогнозами `predictedRequestsScaled`, `shouldCache`, підробленими `reportHash`/`inputDataHash`/`reportURI` та реєструвати довільні `modelVersion` (спам записів у `CacheAuditRegistry`).
  - *Що залишиться йому недоступним:* він **не зможе** змінити або видалити жоден раніше опублікований `AuditRecord` (append-only), не зможе змінити адресу оракула (`DEFAULT_ADMIN_ROLE`), поставити чи зняти паузу (`PAUSER_ROLE`), отримати доступ до `ImageRegistry` чи `AccessPayment`, викрасти ETH або розшифрувати файли.
  - *Процедура реагування та її обмеження:* `PAUSER_ROLE` викликає `pause()` → `DEFAULT_ADMIN_ROLE` викликає `replaceOracle(newOracle)` → `PAUSER_ROLE` викликає `unpause()`. **Обмеження:** у вікні між виявленням компрометації та підтвердженням транзакції `pause()` у блоці (або при перебиванні газом у мемпулі) зловмисник ще може встигнути опублікувати додаткові записи; уже підтверджені хибні записи не видаляються з історії ланцюга і потребують позаланцюгового ігнорування/позначення.
- **Ризики адміністративних ключів (залишкові ризики):** втрата єдиного `DEFAULT_ADMIN_ROLE` (наприклад, через `renounceRole` без передачі іншому адміну) заблокує ротацію ролей та `replaceOracle`; компрометація `DEFAULT_ADMIN_ROLE` дозволяє призначити власного оракула/паузера (для production рекомендується мультипідпис, наприклад Safe, що поза межами навчального прототипу ЛР №2).
- **Підтверджувальні тести:** `IR-01`, `IR-09`, `IR-12`, `IR-14`; `AP-01a`, `AP-03a`, `AP-05b`, `AP-07`, `AP-16`, `AP-18b`; `CA-01`, `CA-05`, `CA-08`, `CA-09`, `CA-10a`, `CA-10b`, `CA-11a`, `CA-11b`; `INT-04`; `test_e2e_negative_integration_matrix`.

### 5.3. Точність обчислень і переповнення (*Arithmetic, Overflow & Precision*)

- **Компілятор:** Solidity `0.8.38` забезпечує вбудовану перевірку переповнення й втрати значущості для всіх арифметичних операцій (включно з лічильниками `_nextImageId` і `_nextAuditId`); єдиний блок `unchecked` у production-коді застосовано після газової оптимізації `OPT-GAS-3` у `AccessPayment.withdraw` безпосередньо після строгої перевірки `if (available < amountWei) revert InsufficientBalance(...)`, що математично виключає underflow.
- **Аналіз типів і перетворень:**
  - `uint128 priceWei` у `SaleTerms`: вміщує до $3.4 \times 10^{38}$ wei ($\approx 3.4 \times 10^{20}$ ETH), переповнення нереалістичне; при додаванні до `uint256 _balances[owner] += msg.value` виконується безпечне розширення до `uint256`.
  - `uint32 predictedRequestsScaled` із `PREDICTION_SCALE = 100`: точність до 2 знаків після коми без двійкової рухомої коми (`float`), максимум $42\,949\,672.95$ звернень/добу; у Python (`oracle/mock_oracle.py`) масштабування виконується виключно через `decimal.Decimal` (`ROUND_HALF_UP`) із забороною `float`/`bool` і перевіркою меж `0 <= scaled <= 2^32 - 1`.
  - `uint64` для `registeredAt`, `publishedAt`, `periodStart`, `periodEnd`, `deadline`: безпечний діапазон до ~584 млрд років.
  - Лічильники `_nextImageId`, `_nextAuditId` (`uint256`, старт із `1`): `totalImages() = _nextImageId - 1` і `totalAudits() = _nextAuditId - 1` ніколи не дають underflow, бо початкове значення `1`.
  - Віднімання у `withdraw`: перевірка `if (available < amountWei) revert InsufficientBalance(...)` гарантує відсутність underflow.
- **Фінансовий інваріант (`INV-01`):** `address(accessPayment).balance >= sum(_balances)`. Використано саме нерівність `>=` (а не `==`), оскільки в Ethereum можливе примусове надходження ETH поза `buyAccess` (через `selfdestruct` або coinbase-винагороду), хоча прямі перекази без calldata відхиляються через відсутність `receive()`/`fallback()`.
- **Підтверджувальні тести:** `AP-08`, `AP-11`, `AP-15`, `AP-17a`, `AP-18b`, `CA-03a`, `CA-03b`, `test_unit_scaling_zero_forecast_false_cache_and_uint32_bounds`.

### 5.4. Відмова в обслуговуванні (*Denial of Service*)

- **Відсутність необмежених циклів:** у жодному з трьох production-контрактів немає циклів `for`/`while` і динамічних масивів; усі структури (`_images`, `_saleTerms`, `_access`, `_balances`, `_audits`, `_auditIdsByHash`, `_knownModels`) є `mapping` зі складністю $O(1)$.
- **Обмеження розмірів рядків:** `MAX_CID_LENGTH = 128` байтів у `ImageRegistry` і `MAX_REPORT_URI_LENGTH = 256` байтів у `CacheAuditRegistry` запобігають роздуванню calldata/storage в одній транзакції.
- **Ізоляція виведення коштів (pull-payment):** якщо конкретний власник є контрактом, що відхиляє ETH (`rejectEth = true`), `withdraw` відкочується з `TransferFailed()` лише для цього власника й ніяк не блокує покупки або виведення коштів інших власників (`AP-15`, `AP-17b`).
- **Ризики ролей та глобальної паузи:**
  - глобальна `pause()` зупиняє відповідний контракт для всіх користувачів (свідомий аварійний механізм), при цьому `revokeAccess` у `AccessPayment` і `replaceOracle` у `CacheAuditRegistry` залишаються доступними;
  - компрометація `PAUSER_ROLE` може спричинити DoS через утримання контракту на паузі, доки `DEFAULT_ADMIN_ROLE` не відкличе роль і не призначить нового паузера (`IR-14`, `AP-18a`).
- **Позаланцюгові ризики доступності (не є вразливістю Solidity):** недоступність IPFS Kubo пом’якшується локальним холодним сховищем (`cold_storage` fallback перевірено в `test_e2e_negative_integration_matrix`), а недоступність Ethereum RPC свідомо призводить до fail-closed відмови у видачі (`AccessDeniedError`), що запобігає несанкціонованій видачі файлів.
- **Підтверджувальні тести:** `IR-05`, `IR-11`, `IR-14`, `AP-15`, `AP-17b`, `AP-18a`, `CA-06b`, `CA-11a`, `test_e2e_negative_integration_matrix`.

### 5.5. Залежність від часу (*Timestamp Dependence*)

- **Точки використання `block.timestamp`:**
  1. `AccessPayment.buyAccess` (рядок 205): `if (block.timestamp > deadline) revert DeadlineExpired(...)` — інклюзивна перевірка дедлайну виконання покупки.
  2. `ImageRegistry.registerImage` (рядок 116): фіксація метаданих `registeredAt = uint64(block.timestamp)`.
  3. `CacheAuditRegistry.publishAudit` (рядок 174): фіксація моменту публікації `publishedAt = uint64(block.timestamp)`.
  4. `periodStart` / `periodEnd` у `CacheAuditRegistry`: передаються оракулом як прогнозний інтервал і перевіряються лише на `periodStart > 0 && periodStart < periodEnd` без порівняння з `block.timestamp`.
- **Чому `block.timestamp` не підходить для криптографічної випадковості:** значення відоме й частково контрольоване пропонуючим валідатором (у межах протокольних обмежень), є публічним для всіх контрактів у блоці та передбачуваним. У нашій системі `block.timestamp` **ніколи** не використовується як джерело випадковості (ключі й nonce AES-256-GCM генеруються поза ланцюгом через `os.urandom`).
- **Оцінка безпеки та залишкові обмеження:** невеликий зсув `block.timestamp` не дає змоги викрасти кошти, обійти `msg.value == sale.priceWei`, підробити авторизацію або змінити історичний аудит. Залишкове обмеження — якщо покупець задасть занадто короткий дедлайн (кілька секунд), транзакція може відкотитися через затримку включення в блок.
- **Підтверджувальні тести:** `AP-09` (точна межа `block.timestamp == deadline`), `AP-10` (прострочення після `time.increase`), `INT-05` (`publishedAt` і майбутні прогнозні періоди після перемотування часу).

### 5.6. Випередження транзакцій (*Front-Running & Transaction Ordering*)

- **Аналіз критичних послідовностей у публічному мемпулі:**
  - *Зміна ціни власником перед виконанням `buyAccess`:* якщо власник підвищить (або змінить) ціну у `setSale` перед транзакцією покупця, сувора перевірка `msg.value == sale.priceWei` спричинить `WrongPayment` і поверне ETH покупцю (`AP-11`).
  - *Вимкнення продажу (`setSale(..., false)`) або призупинення зображення (`suspendImage`) перед `buyAccess`:* транзакція покупця відкочується з `SaleDisabled` або `ImageNotActive`, кошти не списуються.
  - *Відкликання дозволу (`revokeAccess`) одразу після `buyAccess`:* задокументоване обмеження навчального прототипу (власник технічно може відкликати доступ після оплати без автоматичного refund — `AP-19`, `INT-03`; escrow/суперечки поза обсягом ЛР №2).
  - *Затримка транзакції в мемпулі:* обмежується параметром `deadline` (`DeadlineExpired`).
  - *Публікація аудиту (`publishAudit`) та заміна оракула (`replaceOracle`):* функції захищені жорсткою авторизацією (`ORACLE_ROLE` / `DEFAULT_ADMIN_ROLE`), тому сторонній спостерігач у мемпулі не може «перехопити» публікацію того самого `reportHash` або виконати `replaceOracle`. Проте скомпрометований оракул у теорії може спробувати випередити транзакцію `pause()` / `replaceOracle()` у мемпулі до її підтвердження.
- **Залишкові ризики:** `msg.value == sale.priceWei` і `deadline` захищають покупця від переплати та виконання застарілого ордера, але **не усувають** усі форми перевпорядкування транзакцій: покупець втрачає газ за відкочену транзакцію при зміні стану (`setSale`/`suspendImage`), а дані транзакцій у публічному мемпулі відкриті до моменту включення у блок. Додаткові механізми (commit-reveal, приватні релеї) не додаються згідно з KISS/YAGNI.
- **Підтверджувальні тести:** `AP-11` (сценарій зміни ціни власником), `AP-10`, `AP-13`, `AP-19`, `INT-03`, `INT-04`.

---

## 6. Межі довіри та обмеження архітектури навчального прототипу

Наступні архітектурні обмеження зафіксовані свідомо та не маскуються:

1. **Точність ML-прогнозу:** блокчейн фіксує походження, час `publishedAt`, `modelVersion`, `inputDataHash`, `reportHash` і незмінність запису, але **не перевіряє** наукову коректність прогнозу чи фактичне наповнення RAM-кешу.
2. **Довіра до оракула:** авторизована адреса з `ORACLE_ROLE` технічно може опублікувати недостовірний прогноз або невідповідний звіт (до моменту її блокування через `pause` + `replaceOracle`).
3. **Доступність позаланцюгових даних:** збереження `cid` у `ImageRegistry` або `reportURI` у `CacheAuditRegistry` не гарантує вічну доступність файлу в IPFS без підтримки pinning і резервного сховища.
4. **Зміст SHA-256:** `originalHash` доводить байтову тотожність отриманого файлу зареєстрованому еталону, але не засвідчує автентичність чи законність початкового контенту, завантаженого власником.
5. **Незворотність уже переданих копій:** `revokeAccess` блокує нові видачі системою, але не може видалити розшифровані копії зображення, раніше збережені користувачем локально.
6. **Зберігання ключів AES-256-GCM:** сервер / локальний модуль із ключами шифрування (`runtime/keys/`) залишається довіреною стороною (без KMS/HSM у межах ЛР №2).
7. **Локальна автентифікація:** CLI-скрипти ЛР №2 використовують контрольовані тестові акаунти Hardhat і не замінюють серверну автентифікацію через криптографічний підпис гаманця (заплановано в ЛР №3–4).
8. **Межі аварійної паузи:** `pause()` блокує майбутні мутації, але не скасовує транзакції, уже підтверджені у блоках до активації паузи.

---

## 7. Зведена таблиця шести обов’язкових класів вразливостей

| № | Клас вразливості | Захищені функції / компоненти | Механізми захисту | Залишковий ризик | Підтверджувальні тести |
|---|---|---|---|---|---|
| 1 | **Повторний вхід** (*Reentrancy*) | `AccessPayment.withdraw`, `buyAccess` | `ReentrancyGuard` (`nonReentrant`), Checks-Effects-Interactions, pull-payment, перевірка `TransferFailed` | Відсутній для відомих векторів (включно з cross-function) | `AP-17a`, `AP-17b`, `BranchCoverageTest` |
| 2 | **Контроль доступу** (*Access Control*) | Усі 3 контракти (`AccessControl`, `onlyImageOwner`, `replaceOracle`, блокування обходу `ORACLE_ROLE`) | 3 ролі (`DEFAULT_ADMIN_ROLE`, `PAUSER_ROLE`, `ORACLE_ROLE`), відсутність `tx.origin`, `UseOracleManagementFunctions` | Втрата/компрометація `DEFAULT_ADMIN_ROLE`; вікно до підтвердження `pause()` при компрометації оракула | `IR-09/12/14`, `AP-03a/05b/07/16/18b`, `CA-05/08/09/10a/11a`, `INT-04` |
| 3 | **Точність обчислень і переповнення** (*Arithmetic / Overflow*) | `SaleTerms.priceWei`, `_balances`, `predictedRequestsScaled`, лічильники ID, `oracle/mock_oracle.py` | Solidity `0.8.38` checked arithmetic (лічильники ID із перевіркою; єдиний доведений `unchecked` у `withdraw` після `available >= amountWei`), `PREDICTION_SCALE = 100`, `Decimal` у Python, `INV-01` (`balance >= sum`) | Примусовий переказ ETH (`selfdestruct`) створює нерозподілений надлишок (не порушує платоспроможність) | `AP-08/11/15/18b`, `CA-03a/03b`, `test_unit_scaling_*` |
| 4 | **Відмова в обслуговуванні** (*DoS*) | Усі 3 контракти (`mapping`, `MAX_CID_LENGTH`, `MAX_REPORT_URI_LENGTH`, `withdraw`) | Відсутність циклів (`O(1)`), pull-payment ізолює відмови отримувачів, `revokeAccess`/`replaceOracle` відкриті в `pause` | Тимчасовий DoS при компрометації `PAUSER_ROLE`; зовнішня недоступність IPFS/RPC (пом’якшено fallback і fail-closed) | `IR-05/11/14`, `AP-15/17b/18a`, `CA-06b/11a`, `test_e2e_negative_integration_matrix` |
| 5 | **Залежність від часу** (*Timestamp Dependence*) | `AccessPayment.buyAccess` (`deadline`), `registeredAt`, `publishedAt` | Порівняння лише для `deadline` (`<=`), не використовується для випадковості чи розрахунку виплат | Можливий revert при занадто вузькому `deadline` на межі слота (~12 с) | `AP-09`, `AP-10`, `INT-05` |
| 6 | **Випередження транзакцій** (*Front-Running*) | `AccessPayment.buyAccess`, `setSale`, `suspendImage`, `CacheAuditRegistry.publishAudit` | Точна перевірка `msg.value == sale.priceWei`, `deadline`, ролевий доступ до `publishAudit`/`replaceOracle` | Втрата газу на revert при зміні ціни/стану до включення; публічність мемпулу; вікно компрометованого оракула до `pause()` | `AP-10`, `AP-11`, `AP-13`, `AP-19`, `INT-03`, `INT-04` |

---

## 8. Збережені машинні звіти та висновок

Переносимі звіти без абсолютних шляхів локальної машини та без секретів збережено в каталозі `docs/lab2/security/`:
- `docs/lab2/security/slither-production.json` — машинний JSON-звіт по production-контрактах (4 зауваження);
- `docs/lab2/security/slither-unfiltered.json` — повний нефільтрований JSON-звіт по всіх 13 контрактах (21 зауваження);
- `docs/lab2/security/slither-production.txt` — чистий вивід термінала для обов’язкового скріншота звіту ЛР №2;
- `docs/lab2/security/slither-contract-summary.txt` — підтвердження завантаження й аналізу `ImageRegistry`, `AccessPayment` і `CacheAuditRegistry`.

**Висновок щодо безпеки навчального прототипу:** статичний аналіз **Slither `0.11.6`** (102 детектори) та змістовна перевірка 6 обов’язкових класів вразливостей не виявили підтверджених критичних, високих або середніх вразливостей у трьох production-контрактах. Усі 4 зауваження по production-коду повністю розібрано (2 хибні спрацювання taint-аналізу структур, 1 свідомо прийнятий ризик дедлайну, 1 інформаційне повідомлення про рекомендований `.call{value}`), а межі довіри та залишкові ризики навчального прототипу прозоро задокументовано.
