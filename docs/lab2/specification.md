# Технічна специфікація блокчейн-частини (ЛР №2)

Цей документ однозначно визначає мінімально достатню архітектуру, структури даних, ролі, скінченний автомат, інтерфейси, події, власні помилки, дедлайн купівлі, аварійну зупинку, процедуру заміни оракула та позаланцюгову інтеграцію для реалізації ЛР №2 проєкту **«Гібридне сховище зображень із прогнозом звернень»**.

Усі зміни відносно початкового проєкту ЛР №1 обґрунтовано в [changes-from-lab1.md](changes-from-lab1.md).

## 1. Загальна архітектура та межі компонентів

Блокчейн-частина складається з трьох production-контрактів і одного мінімального інтерфейсу для усунення циклічних залежностей:

| Компонент | Файл | Відповідальність | Залежності |
|---|---|---|---|
| `IImageRegistry` | `contracts/contracts/interfaces/IImageRegistry.sol` | Мінімальний інтерфейс читання власника, існування та статусу зображення + `enum ImageStatus`. | Немає |
| `ImageRegistry` | `contracts/contracts/ImageRegistry.sol` | Реєстрація метаданих зображень ЛР №1 (`cid`, `originalHash`, `owner`, `registeredAt`), мінімальний скінченний автомат (`ImageStatus`), аварійна зупинка. | `IImageRegistry`, OpenZeppelin `AccessControl`, `Pausable` |
| `AccessPayment` | `contracts/contracts/AccessPayment.sol` | Умови продажу (`SaleTerms`), безстрокові (до відкликання) дозволи доступу, купівля з `deadline`, pull-payment баланси й часткове/повне виведення коштів, аварійна зупинка. | `IImageRegistry`, OpenZeppelin `AccessControl`, `Pausable`, `ReentrancyGuard` |
| `CacheAuditRegistry` | `contracts/contracts/CacheAuditRegistry.sol` | Фіксація результату ML-моделі, версії моделі, SHA-256 вхідних даних і повного звіту, посилання на звіт та прогнозного періоду оракулом; атомарна заміна оракула; аварійна зупинка. | OpenZeppelin `AccessControl`, `Pausable` |

Напрямок міжконтрактної залежності односторонній: `AccessPayment → IImageRegistry ← ImageRegistry`. `CacheAuditRegistry` є незалежним. Циклічних залежностей і дублювання стану немає.

**Підтверджений технологічний стек ЛР №2:** Ethereum / EVM, Solidity, Hardhat 3 (у каталозі `contracts/`), Mocha + `ethers.js`, OpenZeppelin Contracts, нативний IPFS Kubo під Windows, Python + `web3.py` (заглушка оракула), Python + `httpx` (інтеграція з IPFS), `cryptography` (AES-256-GCM), `hashlib` (SHA-256), Slither (статичний аналіз). Docker і WSL на поточному етапі не потрібні; точні версії залежностей фіксуються під час налаштування середовища.

**Обов’язкові стандарти Solidity:** custom errors замість рядків `require`, події на кожну зміну стану, повний NatSpec для всіх публічних/зовнішніх функцій, подій і помилок, Checks-Effects-Interactions (CEI), відсутність необмежених циклів, персональних даних, ключів шифрування та великих файлів у блокчейні.

## 2. Рольова модель (3 службові ролі)

У системі використовуються рівно три службові ролі OpenZeppelin `AccessControl`:

| Роль (`bytes32`) | Контракти | Повноваження | Обмеження |
|---|---|---|---|
| `DEFAULT_ADMIN_ROLE` | Усі 3 контракти | Керування ролями (`PAUSER_ROLE`, `DEFAULT_ADMIN_ROLE`), виклик `replaceOracle` у `CacheAuditRegistry`. | Не публікує аудит, не керує чужими зображеннями та коштами. |
| `PAUSER_ROLE` | Усі 3 контракти | Виклик `pause()` та `unpause()` для аварійної зупинки. | Не змінює ролі, не замінює оракула, не розпоряджається коштами. |
| `ORACLE_ROLE` | `CacheAuditRegistry` | Виклик `publishAudit(...)` для фіксації результату моделі й аудиту. | Не може змінювати чи видаляти попередні записи; не має доступу до `ImageRegistry` і `AccessPayment`. |

Контекстні учасники без глобальної ролі:
- **Власник зображення (`owner`)** — адреса `msg.sender`, що зареєструвала запис у `ImageRegistry` (перевіряється через `imageRegistry.ownerOf(imageId)`); переводить своє зображення між `Active` і `Suspended`, налаштовує продаж, надає/відкликає дозволи та виводить власний баланс.
- **Звичайний користувач / покупець** — будь-яка адреса без ролі; переглядає стан, купує доступ (`buyAccess`), перевіряє `hasAccess` і цілісність файлу за `originalHash`.

## 3. Контракт `ImageRegistry` та скінченний автомат

### 3.1. Мінімальний скінченний автомат (`ImageStatus`)

Позаланцюгові стани RAM-кешу залишаються в API (ADR-002, ADR-005). У контракті реалізується мінімальний автомат життєвого циклу запису:

```solidity
enum ImageStatus {
    Unregistered, // 0: значення за замовчуванням у mapping — зображення не зареєстроване
    Active,       // 1: активне зображення; дозволено продаж, надання/купівлю доступу та видачу
    Suspended     // 2: тимчасово призупинено власником; нові покупки та видача блокуються
}
```

Дозволені переходи:

| Початковий стан | Цільовий стан | Функція | Хто має право |
|---|---|---|---|
| `Unregistered` | `Active` | `registerImage(cid, originalHash)` | Будь-яка адреса (стає `owner`) |
| `Active` | `Suspended` | `suspendImage(imageId)` | Лише `owner` зображення |
| `Suspended` | `Active` | `activateImage(imageId)` | Лише `owner` зображення |

**Неприпустимі переходи:**
- виклик `suspendImage` або `activateImage` для неіснуючого (`Unregistered`) `imageId` → `ImageNotFound(imageId)`;
- повторний перехід у поточний стан (`Active → Active` через `activateImage`, `Suspended → Suspended` через `suspendImage`) → `InvalidImageTransition(imageId, currentStatus, targetStatus)`;
- повернення у `Unregistered` (видалення), архівування та передача права власності не передбачені.

### 3.2. Структури даних і змінні стану

```solidity
uint16 public constant MAX_CID_LENGTH = 128;

struct ImageRecord {
    address owner;        // 20 байтів \
    uint64 registeredAt;  //  8 байтів  |-- упаковано в 1 слот (29 байтів)
    ImageStatus status;   //  1 байт   /
    bytes32 originalHash; // SHA-256 початкового незашифрованого зображення
    string cid;           // IPFS CID зашифрованого об’єкта
}
```

- `uint256 private _nextImageId = 1;` — послідовний ідентифікатор (`0` не використовується).
- `mapping(uint256 => ImageRecord) private _images;`

### 3.3. Сигнатури функцій `ImageRegistry`

- `constructor(address admin, address pauser)` — перевіряє `admin != address(0)` і `pauser != address(0)` (`InvalidAddress`), призначає `DEFAULT_ADMIN_ROLE` та `PAUSER_ROLE`.
- `registerImage(string calldata cid, bytes32 originalHash) external whenNotPaused returns (uint256 imageId)` — перевіряє `0 < bytes(cid).length <= MAX_CID_LENGTH` і `originalHash != bytes32(0)` (`InvalidImageData`). Створює запис одразу у стані `Active`, емітує `ImageRegistered`.
- `suspendImage(uint256 imageId) external whenNotPaused` — перевіряє існування (`ImageNotFound`), право власника (`NotOwner`), перехід `Active → Suspended` (`InvalidImageTransition`), емітує `ImageStatusChanged`.
- `activateImage(uint256 imageId) external whenNotPaused` — перевіряє існування (`ImageNotFound`), право власника (`NotOwner`), перехід `Suspended → Active` (`InvalidImageTransition`), емітує `ImageStatusChanged`.
- `pause() external onlyRole(PAUSER_ROLE)` / `unpause() external onlyRole(PAUSER_ROLE)`.
- View-функції: `getImage(uint256 imageId) external view returns (ImageRecord memory)` (`ImageNotFound`), `ownerOf(uint256 imageId) external view returns (address)` (`ImageNotFound`), `exists(uint256 imageId) external view returns (bool)`, `getImageStatus(uint256 imageId) external view returns (ImageStatus)` (`ImageNotFound`), `isImageActive(uint256 imageId) external view returns (bool)` (повертає `false` для неіснуючих, `Suspended` записів або коли `ImageRegistry` перебуває в стані `paused()` — fail-closed без revert), `totalImages() external view returns (uint256)`.

### 3.4. Події та власні помилки `ImageRegistry`

- **Події:**
  - `event ImageRegistered(uint256 indexed imageId, address indexed owner, bytes32 indexed originalHash, string cid);`
  - `event ImageStatusChanged(uint256 indexed imageId, ImageStatus previousStatus, ImageStatus newStatus, address indexed actor);`
  - успадковані `Paused`, `Unpaused`, `RoleGranted`, `RoleRevoked`, `RoleAdminChanged`.
- **Помилки:**
  - `error InvalidAddress();`
  - `error InvalidImageData();`
  - `error ImageNotFound(uint256 imageId);`
  - `error NotOwner(uint256 imageId, address caller);`
  - `error InvalidImageTransition(uint256 imageId, ImageStatus currentStatus, ImageStatus targetStatus);`

## 4. Контракт `AccessPayment`

### 4.1. Структури даних і змінні стану

```solidity
struct SaleTerms {
    uint128 priceWei; // 16 байтів \ упаковано в 1 слот (17 байтів)
    bool enabled;     //  1 байт   /
}
```

- `IImageRegistry public immutable imageRegistry;`
- `mapping(uint256 => SaleTerms) private _saleTerms;`
- `mapping(uint256 => mapping(address => bool)) private _access;` — дозвіл діє безстроково до моменту відкликання власником (підписки й тимчасові дозволи не реалізуються).
- `mapping(address => uint256) private _balances;` — накопичені кошти власника для часткового або повного виведення.

### 4.2. Сигнатури функцій `AccessPayment`

- `constructor(address registry, address admin, address pauser)` — перевіряє ненульові адреси (`InvalidAddress`), ініціалізує `imageRegistry` та ролі `DEFAULT_ADMIN_ROLE`, `PAUSER_ROLE`.
- `setSale(uint256 imageId, uint128 priceWei, bool enabled) external whenNotPaused` — перевіряє існування (`ImageNotFound`), право власника (`NotOwner`), статус `Active` (`ImageNotActive`). При `enabled == true` вимагає `priceWei > 0` (`InvalidParameters`). Оновлює `_saleTerms[imageId]`, емітує `SaleChanged`.
- `grantAccess(uint256 imageId, address user) external whenNotPaused` — лише власник активного зображення. Перевіряє `user != address(0)` і `user != msg.sender` (`InvalidParameters`), відсутність наявного дозволу (`AlreadyHasAccess`). Встановлює `_access[imageId][user] = true`, емітує `AccessGranted`.
- `revokeAccess(uint256 imageId, address user) external` — лише власник існуючого зображення. **Дозволено під час паузи та у стані `Suspended`** (fail-safe безпека). Перевіряє `user != address(0)` (`InvalidParameters`) і наявність дозволу `_access[imageId][user] == true` (`AccessNotGranted`). Встановлює `_access[imageId][user] = false`, емітує `AccessRevoked`.
  - *Задокументоване обмеження навчального прототипу:* відкликання раніше оплаченого дозволу припиняє доступ без автоматичного повернення коштів (узгоджено з ФВ-06 ЛР №1; додаткові механізми refund/escrow не вводяться).
- `buyAccess(uint256 imageId, uint64 deadline) external payable whenNotPaused nonReentrant`:
  1. `block.timestamp <= deadline` (інакше `DeadlineExpired(deadline, uint64(block.timestamp))`) — `deadline` обмежує **лише час виконання транзакції купівлі**.
  2. Існування (`ImageNotFound`) та статус `Active` (`ImageNotActive`).
  3. Власник зображення та користувач із чинним дозволом отримують `AlreadyHasAccess(imageId, msg.sender)`.
  4. Перевірка умов продажу: `sale.enabled` (`SaleDisabled`) і точна оплата `msg.value == sale.priceWei` (`WrongPayment`).
  5. CEI: `_access[imageId][msg.sender] = true; _balances[owner] += msg.value;`.
  6. Емісія `AccessPurchased`.
- `withdraw(uint256 amountWei) external whenNotPaused nonReentrant` — дозволяє часткове або повне виведення у межах `_balances[msg.sender]`:
  1. `amountWei > 0` (`InvalidParameters`), `_balances[msg.sender] >= amountWei` (`InsufficientBalance`).
  2. CEI: `unchecked { _balances[msg.sender] -= amountWei; }`, емісія `FundsWithdrawn`.
  3. Переказ `payable(msg.sender).call{value: amountWei}("")`; при невдачі — `TransferFailed()`.
- `pause() external onlyRole(PAUSER_ROLE)` / `unpause() external onlyRole(PAUSER_ROLE)`.
- View-функції:
  - `hasAccess(uint256 imageId, address user) external view returns (bool)` — повертає `false`, якщо `user == address(0)`, `AccessPayment` перебуває в стані `paused()`, або `!imageRegistry.isImageActive(imageId)` (зокрема коли `ImageRegistry` у стані `paused()` — узгоджена fail-closed поведінка). Повертає `true`, якщо `user == imageRegistry.ownerOf(imageId)` (власник автоматично має доступ до свого активного зображення) або `_access[imageId][user] == true`.
  - `getSale(uint256 imageId) external view returns (SaleTerms memory)`.
  - `balanceOf(address account) external view returns (uint256)`.

> Функції `receive()` і `fallback()` відсутні, тому прямі перекази ETH на адресу контракту автоматично відхиляються.

### 4.3. Події та власні помилки `AccessPayment`

- **Події:**
  - `event SaleChanged(uint256 indexed imageId, uint128 priceWei, bool enabled);`
  - `event AccessGranted(uint256 indexed imageId, address indexed user);`
  - `event AccessRevoked(uint256 indexed imageId, address indexed user);`
  - `event AccessPurchased(uint256 indexed imageId, address indexed buyer, address indexed owner, uint256 priceWei);`
  - `event FundsWithdrawn(address indexed owner, uint256 amountWei);`
- **Помилки:** `InvalidAddress()`, `ImageNotFound(uint256 imageId)`, `ImageNotActive(uint256 imageId)`, `NotOwner(uint256 imageId, address caller)`, `InvalidParameters()`, `SaleDisabled(uint256 imageId)`, `WrongPayment(uint256 expectedWei, uint256 actualWei)`, `AlreadyHasAccess(uint256 imageId, address user)`, `AccessNotGranted(uint256 imageId, address user)`, `DeadlineExpired(uint64 deadline, uint64 currentTimestamp)`, `InsufficientBalance(uint256 availableWei, uint256 requestedWei)`, `TransferFailed()`.

## 5. Контракт `CacheAuditRegistry` (точка підключення ML-оракула)

### 5.1. Семантика результату моделі та зв’язок із позаланцюговим звітом

Регресійні моделі проєкту (`RandomForestRegressor` і `LGBMRegressor` із ЛР №1) прогнозують невід’ємну кількість звернень до конкретного зображення `imageId` на прогнозний період `[periodStart, periodEnd)` (зазвичай наступна доба), на основі чого формується рекомендація щодо попереднього кешування.

У смартконтракті результат моделі представлено однозначно й без втрати точності через цілочисельний фіксований формат:
- `imageId` (`uint256`, `> 0`) — ідентифікатор зображення, для якого зафіксовано прогноз (відповідає `image_id` у наборі даних і `ImageRegistry`);
- `predictedRequestsScaled` (`uint32`) — прогнозована кількість звернень, помножена на константу `PREDICTION_SCALE = 100` (точність до 2 знаків після коми; наприклад, `1245` означає `12.45` прогнозованих звернень; максимум — `42 949 672.95`);
- `shouldCache` (`bool`) — рекомендація щодо кешування (`true` — включити до плану попереднього завантаження в RAM-кеш, `false` — не кешувати).

**Зв’язок із повним позаланцюговим звітом, `ImageRegistry` і майбутніми моделями (ЛР №3–4):**
- `CacheAuditRegistry` **не викликає** `ImageRegistry` для перевірки існування `imageId` (зберігається незалежність контракту за діаграмою ЛР №1 і відсутність зайвого міжконтрактного виклику); на рівні контракту перевіряється `imageId > 0`, а валідність каталогового ідентифікатора забезпечується довіреним сервісом із `ORACLE_ROLE` (модель довіри ЛР №1, п. 1.2.6.1).
- Один `AuditRecord` відповідає одному самодостатньому позаланцюговому JSON-звіту за `reportURI` для конкретного `imageId` із унікальним `reportHash = SHA-256(reportBytes)`. Якщо один цикл прогнозування формує прогнози для кількох зображень, кожен звіт публікується окремим записом `AuditRecord` зі своїм унікальним `reportHash`, при цьому записи одного циклу можуть спільно використовувати однакові `modelVersion`, `inputDataHash` і `[periodStart, periodEnd)` (унікальність для `inputDataHash` не вимагається, пакетна публікація не вводиться).
- Вхідні дані моделі (зріз ознак `lag1`, `lag2`, `lag7`, `mean7`, `weekday` за відповідний період) засвідчуються `inputDataHash = SHA-256(inputPayloadBytes)`.
- Версія регресійної моделі фіксується у `modelVersion` (наприклад, `bytes32("rf-v1.0.0")` або `bytes32("lgbm-v1.0.0")`).
- **Розрізнення часових міток:** `[periodStart, periodEnd)` — це прогнозний період (може бути як майбутньою добою під час публікації прогнозу/плану, так і завершеною добою під час аудиту виконання плану); `publishedAt = block.timestamp` — момент фіксації запису в блокчейні; час фактичного завершення перенесень у кеш фіксується всередині позаланцюгового звіту. Тому контракт перевіряє лише `periodStart > 0 && periodStart < periodEnd` і не блокує публікацію прогнозів на майбутню добу.

### 5.2. Структури даних і змінні стану

```solidity
uint16 public constant PREDICTION_SCALE = 100;
uint16 public constant MAX_REPORT_URI_LENGTH = 256;

struct AuditInput {
    uint256 imageId;                // ідентифікатор зображення (> 0)
    bytes32 modelVersion;           // версія ML-моделі
    bytes32 inputDataHash;          // SHA-256 вхідних даних моделі
    bytes32 reportHash;             // SHA-256 повного позаланцюгового звіту
    uint64 periodStart;             // початок прогнозного періоду (UTC)
    uint64 periodEnd;               // кінець прогнозного періоду (UTC)
    uint32 predictedRequestsScaled; // прогноз популярності * 100
    bool shouldCache;               // рекомендація щодо кешування
    string reportURI;               // посилання на повний звіт (IPFS CID або URI)
}

struct AuditRecord {
    uint256 imageId;
    bytes32 modelVersion;
    bytes32 inputDataHash;
    bytes32 reportHash;
    uint64 periodStart;             //  8 байтів \
    uint64 periodEnd;               //  8 байтів  |-- упаковано в 1 слот (21 байт)
    uint32 predictedRequestsScaled; //  4 байти   |
    bool shouldCache;               //  1 байт   /
    address oracle;                 // 20 байтів \ упаковано в 1 слот (28 байтів)
    uint64 publishedAt;             //  8 байтів /
    string reportURI;
}
```

- `uint256 private _nextAuditId = 1;`
- `address private _activeOracle;` — єдина активна адреса оракула (завжди ненульова та синхронізована з `ORACLE_ROLE`).
- `mapping(bytes32 => bool) private _knownModels;`
- `mapping(uint256 => AuditRecord) private _audits;`
- `mapping(bytes32 => uint256) private _auditIdsByHash;`

### 5.3. Сигнатури функцій `CacheAuditRegistry`

- `constructor(address admin, address pauser, address initialOracle)` — перевіряє ненульові адреси (`InvalidAddress`), призначає `DEFAULT_ADMIN_ROLE`, `PAUSER_ROLE`, `ORACLE_ROLE`, встановлює `_activeOracle = initialOracle`.
- `publishAudit(AuditInput calldata data) external whenNotPaused onlyRole(ORACLE_ROLE) returns (uint256 auditId)`:
  1. Валідація полів: `data.imageId > 0`, `data.modelVersion != bytes32(0)`, `data.inputDataHash != bytes32(0)`, `data.reportHash != bytes32(0)`, `0 < bytes(data.reportURI).length <= MAX_REPORT_URI_LENGTH`, `data.periodStart > 0 && data.periodStart < data.periodEnd` → інакше `InvalidReport()`.
  2. Захист від дублікатів: `_auditIdsByHash[data.reportHash] == 0` → інакше `DuplicateReport(data.reportHash)`.
  3. Якщо `!_knownModels[data.modelVersion]`, позначає версію відомою та емітує `ModelVersionRegistered(data.modelVersion)`.
  4. Зберігає незмінний запис `AuditRecord` (append-only) із `oracle = msg.sender`, `publishedAt = uint64(block.timestamp)`, оновлює `_auditIdsByHash[data.reportHash] = auditId`, емітує `AuditPublished`.
- `replaceOracle(address newOracle) external onlyRole(DEFAULT_ADMIN_ROLE)`:
  - **Дозволено під час паузи** (інваріант реагування на компрометацію: `pause() → replaceOracle(newOracle) → unpause()`).
  - Перевіряє `newOracle != address(0)` (`InvalidAddress`) і `newOracle != _activeOracle` (`SameOracleAddress`).
  - Атомарно відкликає `ORACLE_ROLE` у `_activeOracle`, надає `ORACLE_ROLE` адресі `newOracle`, оновлює `_activeOracle`, емітує `OracleReplaced`.
  - Окрему функцію `revokeActiveOracle` виключено як надлишкову: екстрене блокування скомпрометованого оракула до підготовки нового ключа виконується через `pause()`, що зберігає простіший інваріант «завжди рівно 1 активна адреса оракула».
- Перевизначення `grantRole`, `revokeRole`, `renounceRole`: якщо `role == ORACLE_ROLE`, виклик відхиляється з `UseOracleManagementFunctions()` для унеможливлення обходу інваріанта єдиного оракула.
- `pause() external onlyRole(PAUSER_ROLE)` / `unpause() external onlyRole(PAUSER_ROLE)`.
- View-функції: `getAudit(uint256 auditId) external view returns (AuditRecord memory)` (`AuditNotFound`), `getAuditId(bytes32 reportHash) external view returns (uint256)` (`0`, якщо відсутній), `isModelRegistered(bytes32 modelVersion) external view returns (bool)`, `activeOracle() external view returns (address)`, `totalAudits() external view returns (uint256)`.

### 5.4. Події та власні помилки `CacheAuditRegistry`

- **Події:**
  - `event ModelVersionRegistered(bytes32 indexed modelVersion);`
  - `event AuditPublished(uint256 indexed auditId, uint256 indexed imageId, bytes32 indexed modelVersion, bytes32 inputDataHash, bytes32 reportHash, uint32 predictedRequestsScaled, bool shouldCache, address oracle);`
  - `event OracleReplaced(address indexed previousOracle, address indexed newOracle, address indexed admin);`
- **Помилки:** `InvalidAddress()`, `InvalidReport()`, `DuplicateReport(bytes32 reportHash)`, `AuditNotFound(uint256 auditId)`, `SameOracleAddress(address oracle)`, `UseOracleManagementFunctions()`.

## 6. Політика аварійної зупинки (`Pausable`)

| Контракт | Блокується під час `pause()` | Залишається доступним під час `pause()` |
|---|---|---|
| `ImageRegistry` | `registerImage`, `suspendImage`, `activateImage`; `isImageActive` повертає `false` (fail-closed) | Інші `view`-функції (`getImage`, `getImageStatus`, `ownerOf`, `exists`, `totalImages`), `unpause()`, керування ролями (`DEFAULT_ADMIN_ROLE`) |
| `AccessPayment` | `setSale`, `grantAccess`, `buyAccess`, `withdraw`; `hasAccess` повертає `false` (fail-closed) | `revokeAccess` (негайне відкликання доступу), інші `view`-функції (`getSale`, `balanceOf`), `unpause()`, керування ролями |
| `CacheAuditRegistry` | `publishAudit` | `replaceOracle`, усі `view`-функції, `unpause()`, керування ролями |

## 7. Позаланцюгова інтеграція та заглушка оракула (ЛР №2)

1. **IPFS Kubo + AES-256-GCM + SHA-256 (Python: `httpx`, `cryptography`, `hashlib`):**
   - Скрипт обчислює `originalHash = SHA-256(originalBytes)` (`hashlib`), шифрує зображення AES-256-GCM (`cryptography`, 256-бітний ключ + 96-бітний nonce, ADR-003), додає зашифрований об’єкт у нативний локальний IPFS Kubo через HTTP RPC API (`httpx`, pinning) для отримання `cid` і реєструє `(cid, originalHash)` у `ImageRegistry`.
   - Під час перевірки цілісності скрипт отримує зашифрований об’єкт за `cid`, розшифровує його та звіряє `SHA-256` отриманих байтів із `ImageRegistry.getImage(imageId).originalHash`.
   - Демонструються обидва випадки: справжній файл проходить перевірку (`MATCH`), підмінений файл (зміна ≥ 1 байта) виявляється та відхиляється (`MISMATCH`).
2. **Заглушка оракула (`oracle/`, Python + `web3.py` + `hashlib`):**
   - Без реальної ML-моделі та без PostgreSQL формує тестовий JSON-звіт (для конкретного `imageId`: `modelVersion`, `[periodStart, periodEnd)`, `predictedRequestsScaled`, `shouldCache`, вхідні ознаки), обчислює `inputDataHash` і `reportHash` за SHA-256, зберігає звіт поза ланцюгом і викликає `CacheAuditRegistry.publishAudit(...)` від адреси з `ORACLE_ROLE`, перевіряючи квитанцію (`status == 1`).
3. **Скрипти розгортання та демонстрації (`contracts/scripts/`):**
   - `deploy` — розгортання трьох контрактів і збереження адрес/конфігурації мережі;
   - `seed` — наповнення демонстраційними зображеннями, умовами продажу й тестовим записом аудиту;
   - `demo` — наскрізний головний сценарій ЛР №2 (реєстрація → продаж → купівля → перевірка цілісності справжнього й підміненого файлу → виведення коштів → публікація результату заглушкою оракула → заміна оракула → аварійна зупинка).

## 8. Напрями газових оптимізацій (≥ 2 з вимірюванням «до» і «після»)

1. **Упакування полів структур у слоти storage (storage packing):** `ImageRecord` (`owner + registeredAt + status` у 1 слот), `SaleTerms` (`uint128 priceWei + bool enabled` у 1 слот), `AuditRecord` (`periodStart + periodEnd + predictedRequestsScaled + shouldCache` у 1 слот та `oracle + publishedAt` у 1 слот).
2. **Зменшення витрат пам’яті, міжконтрактних викликів і storage-операцій:** `calldata` для `string` і `AuditInput`, усунення зайвого `exists()` у `AccessPayment`, прямий запис у storage у `registerImage`/`setSale`, кешування повторних читань storage у локальні змінні стеку та математично доведений `unchecked` лише у `AccessPayment.withdraw` після перевірки `available >= amountWei` (лічильники `_nextImageId`/`_nextAuditId` залишено з перевіряною арифметикою Solidity `0.8.38`).

Фактичні вимірювання газу «до» і «після» фіксуються після реалізації в Hardhat.
