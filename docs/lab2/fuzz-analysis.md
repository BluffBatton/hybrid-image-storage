# Звіт фазинг-тестування та перевірки системних інваріантів (`OPT-1`, ЛР №2)

Цей документ фіксує виконання обраного додаткового завдання **`OPT-1`** методичних вказівок ЛР №2: генеративне фазинг-тестування (*stateless fuzzing*) та перевірку чотирьох системних інваріантів (*stateful invariant testing*) для смартконтрактів `ImageRegistry`, `AccessPayment` і `CacheAuditRegistry`.

---

## 1. Призначення, інструменти та конфігурація

Фазинг і stateful-інваріанти доповнюють детерміновані модульні й інтеграційні тести (58 тестів Hardhat/Mocha), перевіряючи поведінку контрактів на тисячах автоматично згенерованих комбінацій вхідних даних і довільних послідовностей викликів функцій.

- **Фактичні версії інструментів:**
  - Foundry (`forge`): **`1.10.1`** (`runtime/tools/foundry/`, SHA-256 перевірено)
  - Solidity (`solc`): **`0.8.38`** (`evmVersion: cancun`, optimizer `runs: 200`)
  - OpenZeppelin Contracts: **`5.6.1`**
  - Hardhat (основний інструмент проєкту): **`3.21.2`**
- **Конфігурація (`contracts/foundry.toml`):**
  ```toml
  [fuzz]
  runs = 1000
  seed = "0x20261128"
  max_test_rejects = 65536

  [invariant]
  runs = 256
  depth = 64
  fail_on_revert = false
  show_metrics = true
  ```
- **Відтворювані команди запуску (з каталогу `contracts/`):**
  ```powershell
  # Усі тести Foundry (unit/branch + fuzz + invariant) із фіксованим seed
  ..\runtime\tools\foundry\forge.exe test --fuzz-seed 0x20261128 -vv

  # Окремий запуск stateless fuzz-тестів (2 незалежні seed)
  ..\runtime\tools\foundry\forge.exe test --match-contract FuzzTest --fuzz-seed 0x20261128 -vv
  ..\runtime\tools\foundry\forge.exe test --match-contract FuzzTest --fuzz-seed 0xDEADBEEF -vv

  # Окремий запуск stateful invariant-тестів (2 незалежні seed)
  ..\runtime\tools\foundry\forge.exe test --match-contract SystemInvariantsTest --fuzz-seed 0x20261128 -vv
  ..\runtime\tools\foundry\forge.exe test --match-contract SystemInvariantsTest --fuzz-seed 0xDEADBEEF -vv
  ```

---

## 2. Перелік stateless фазинг-тестів (`contracts/foundry-test/Fuzz.t.sol`)

Реалізовано **8 параметризованих fuzz-функцій** (по `1 000` ітерацій на кожну функцію за один seed = **`8 000` ітерацій на seed**, разом **`16 000` ітерацій** на двох seed):

| # | Контракт | Функція | Що перевіряється (позитивні, граничні та негативні випадки) |
|---|---|---|---|
| 1 | `ImageRegistry` | `testFuzz_ImageRegistry_RegisterMetadataAndTransitions` | Довільні власники, довжини CID (`1..128`), ненульові `originalHash`, унікальність ID, чергування `Active ↔ Suspended`, незмінність `owner`/`originalHash`/`registeredAt`/`cid`. |
| 2 | `ImageRegistry` | `testFuzz_ImageRegistry_RejectsInvalidDataUnauthorizedAndInvalidTransitions` | Порожній та наддовгий CID (`129..300`), нульовий хеш (`InvalidImageData`), сторонні адреси (`NotOwner`), повторні невалідні переходи (`InvalidImageTransition`), відсутні ID (`ImageNotFound`). |
| 3 | `AccessPayment` | `testFuzz_AccessPayment_BuyWithdrawAndOwnerIsolation` | Довільні ціни (`1 wei..5 ETH`), дедлайни (`0..30 діб`), два незалежні власники, точна оплата, відхилення дубліката купівлі (`AlreadyHasAccess`), відхилення перевищення виведення (`InsufficientBalance`), часткове й повне виведення, `INV-01`. |
| 4 | `AccessPayment` | `testFuzz_AccessPayment_NegativePaymentsDeadlinesAndUpperBounds` | `priceWei == 0` при `enabled == true` (`InvalidParameters`), верхня межа `type(uint128).max`, неточна сума оплати (`WrongPayment`), прострочений `deadline` (`DeadlineExpired`), `NotOwner`, `withdraw(0)`. |
| 5 | `AccessPayment` | `testFuzz_AccessPayment_GrantRevokeAndRepurchase` | Видача доступу довільному користувачу, дублікат видачі (`AlreadyHasAccess`), відкликання, повторне відкликання (`AccessNotGranted`), подальша успішна купівля після відкликання. |
| 6 | `CacheAuditRegistry` | `testFuzz_CacheAuditRegistry_PublishValid` | Повний діапазон `imageId` (`1..uint256.max`), ненульові `modelVersion`/`inputDataHash`/`reportHash`, `periodStart < periodEnd` до `uint64.max`, повний діапазон `uint32` для `predictedRequestsScaled`, `shouldCache`, довжини `reportURI` (`1..256`), звірка всіх 11 полів `AuditRecord`. |
| 7 | `CacheAuditRegistry` | `testFuzz_CacheAuditRegistry_ZeroAndUint32MaxBoundaries` | Явні граничні значення: нульовий прогноз (`0`, `shouldCache = false`) і верхня межа `type(uint32).max` (`42 949 672.95`, `periodEnd = type(uint64).max`). |
| 8 | `CacheAuditRegistry` | `testFuzz_CacheAuditRegistry_RejectsInvalidDuplicateAndUnauthorized` | Неавторизовані відправники (`AccessControlUnauthorizedAccount`), некоректні періоди (`periodEnd <= periodStart`), наддовгі URI (`257..400`, `InvalidReport`), повторний `reportHash` (`DuplicateReport`). |

---

## 3. Формальне визначення інваріантів і будова `SystemHandler` (`contracts/foundry-test/Invariants.t.sol`)

### 3.1. Чотири системні інваріанти

1. **`INV-01` (`invariant_INV01_AccessPaymentSolvency`):** для всіх 5 відстежуваних учасників пулу виконується `payment.balanceOf(a) == handler.ghostBalance(a)`, `sum(_balances) == ghostTotalEarned - ghostTotalWithdrawn`, `address(payment).balance >= sum(_balances)` і `address(payment).balance == sum(_balances) + ghostForcedEth` (включно з примусовим надходженням ETH).
2. **`INV-02` (`invariant_INV02_FailClosedAccessAndRevocationPersistence`):** для будь-якого неіснуючого ID (`999_999`), призупиненого зображення (`Suspended`) або паузи `ImageRegistry`/`AccessPayment` функція `hasAccess` повертає `false` для всіх учасників (включно з власником); для активного зображення без пауз власник має доступ (`true`), а раніше відкликаний не-власник (`ghostRevoked == true`) залишається без доступу навіть після `activateImage` і `unpause` до нової видачі чи купівлі.
3. **`INV-03` (`invariant_INV03_SingleActiveOracle`):** `audit.activeOracle() != address(0)` і `hasRole(ORACLE_ROLE, addr)` істинне **лише** для єдиного поточного `activeOracle` по всьому пулу оракулів (4 адреси), `ADMIN`, `PAUSER` та 5 користувачах; після кожної заміни попередній оракул негайно отримує відмову при спробі `publishAudit`, а прямі `grantRole`/`revokeRole`/`renounceRole` для `ORACLE_ROLE` завжди відхиляються.
4. **`INV-04` (`invariant_INV04_AuditImmutabilityAndUniqueness`):** `audit.totalAudits() == handler.ghostAuditCount()`, кожен збережений `AuditRecord` (усі 11 полів) точно збігається з незалежним знімком `ExpectedAudit`, зафіксованим у `SystemHandler` у момент публікації, а `getAuditId(record.reportHash) == auditId` і `isModelRegistered(record.modelVersion) == true`.

### 3.2. Будова `SystemHandler` та обробка очікуваних revert

`SystemHandler` містить **13 цільових дій** (`targetSelector`): `action_registerImage`, `action_suspendImage`, `action_activateImage`, `action_setSale`, `action_grantAccess`, `action_revokeAccess`, `action_buyAccess`, `action_withdraw`, `action_forceEth`, `action_togglePause`, `action_publishAudit`, `action_replaceOracle`, `action_attemptOracleRoleBypass`.

- У позитивних діях передумови стану (наприклад, `paused()`, наявність балансу) відфільтровуються всередині handler, щоб не витрачати глибину послідовності на порожні відкати.
- У навмисно негативних перевірках (`action_attemptOracleRoleBypass`, перевірка старого оракула в `action_replaceOracle`, відкликання неіснуючого дозволу в `action_revokeAccess`) очікувані відкати перехоплюються через `try/catch` (і якщо заборонена операція раптом пройшла б, handler негайно виконує `revert(...)`, провалюючи інваріант!).

---

## 4. Фактичні результати запусків і розподіл викликів

### 4.1. Stateless fuzzing (`FuzzTest`)

- **Seed `0x20261128`:** **8/8 PASS** (`1 000` runs × 8 = **`8 000` ітерацій**, `263.24 ms`).
- **Seed `0xDEADBEEF`:** **8/8 PASS** (`1 000` runs × 8 = **`8 000` ітерацій**, `268.19 ms`).
- Помилок і пропусків: **0**.

### 4.2. Stateful invariant testing (`SystemInvariantsTest`: `runs = 256`, `depth = 64`)

| Seed | Інваріанти | Runs | Depth | Загалом викликів | Неочікуваних revert | Статус |
|---|---|---:|---:|---:|---:|---|
| `0x20261128` | `INV-01..INV-04` (4/4) | `256` | `64` | **`16 384`** | **`0`** | **PASS** (`17.13 s`) |
| `0xDEADBEEF` | `INV-01..INV-04` (4/4) | `256` | `64` | **`16 384`** | **`0`** | **PASS** (`14.13 s`) |
| **Разом (2 seed)** | **4 системні інваріанти** | **`512`** | **`64`** | **`32 768`** | **`0`** | **PASS** |

**Розподіл викликів по 13 діях `SystemHandler` (Seed `0x20261128` / Seed `0xDEADBEEF`, `0` discards, `0` unexpected reverts):**
- `action_registerImage`: `1 300` / `1 300`
- `action_suspendImage`: `1 303` / `1 285`
- `action_activateImage`: `1 265` / `1 236`
- `action_setSale`: `1 280` / `1 246`
- `action_grantAccess`: `1 220` / `1 307`
- `action_revokeAccess`: `1 221` / `1 260`
- `action_buyAccess`: `1 257` / `1 252`
- `action_withdraw`: `1 243` / `1 208`
- `action_forceEth`: `1 234` / `1 277`
- `action_togglePause`: `1 277` / `1 228`
- `action_publishAudit`: `1 307` / `1 244`
- `action_replaceOracle`: `1 252` / `1 281`
- `action_attemptOracleRoleBypass`: `1 225` / `1 260`

---

## 5. Виявлені під час розробки контрприклади та їхня причина

- **У production-контрактах (`ImageRegistry`, `AccessPayment`, `CacheAuditRegistry`):** **0 порушень інваріантів і 0 дефектів**.
- **У тестовій обв’язці (`Fuzz.t.sol` і `SystemHandler`):** виявлено й усунено 4 дефекти тестового коду, знайдені безпосередньо Foundry під час першого прогону:
  1. `Fuzz.t.sol` (`testFuzz_AccessPayment_BuyWithdrawAndOwnerIsolation`, seed `0x20261128`, run 8): нестача тестового балансу `buyer` (`OutOfFunds`) перед перевіркою дубліката купівлі при `price1 > 1 ETH` → виправлено `vm.deal(buyer, price1 * 2 + price2)`.
  2. `Fuzz.t.sol` (`testFuzz_CacheAuditRegistry_RejectsInvalidDuplicateAndUnauthorized`): memory-аліасинг структури `AuditInput` мутував базовий зразок → замінено фабричним хелпером `_sampleAudit(...)`.
  3. `SystemHandler.action_togglePause`: перевірка метрик показала `1 277/1 277` revert, бо зовнішній `view`-виклик `paused()` споживав `vm.prank(pauser)` до виклику `pause()`/`unpause()` → `vm.prank(pauser)` перенесено після читання `paused()` (результат: `0` revert, 100% реальних перемикань паузи).
  4. `SystemHandler.action_replaceOracle`: `6` revert на межі `oracleSeed == type(uint256).max` через переповнення `(oracleSeed + 1)` → виправлено на `((oracleSeed % _oracles.length) + 1) % _oracles.length` (результат: `0` revert).

---

## 6. Межі тестового простору та збережені звіти

- **Межі простору:** інваріант `INV-01` перевіряється на скінченному пулі з 5 учасників (`0x1001..0x1005`), які охоплюють 100% адрес, що заробляють кошти у згенерованих сценаріях; `INV-03` перевіряється на всіх 11 відстежуваних адресах (4 оракули, `ADMIN`, `PAUSER`, 5 користувачів), а не на всіх $2^{160}$ можливих адресах Ethereum; кількість зображень на один run обмежена `12` для збереження швидкості перевірки `INV-02`.
- **Збережені переносимі звіти Foundry:**
  - `docs/lab2/fuzz/fuzz-seed-0x20261128.txt`
  - `docs/lab2/fuzz/fuzz-seed-0xDEADBEEF.txt`
  - `docs/lab2/fuzz/invariants-seed-0x20261128.txt`
  - `docs/lab2/fuzz/invariants-seed-0xDEADBEEF.txt`

**Підсумок:** додаткове завдання **`OPT-1`** виконано повністю; усі 8 фазинг-тестів (`16 000` ітерацій на 2 seed) та всі 4 системні інваріанти (`512` запусків, `32 768` stateful-викликів на 2 seed, `0` неочікуваних revert) підтверджують коректність і стабільність усіх трьох смартконтрактів.
