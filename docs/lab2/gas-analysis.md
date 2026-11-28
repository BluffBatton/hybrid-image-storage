# Аналіз витрат газу та оптимізації смартконтрактів (ЛР №2)

Цей документ фіксує виконання обов’язкових вимог **`REQ-G1`..`REQ-G4`** методичних вказівок ЛР №2 для проєкту **«Гібридне сховище зображень із прогнозом звернень»**: вимірювання базової лінії, реалізацію трьох ізольовано перевірених оптимізацій газу з вимірюванням «до» і «після», стовпчикову діаграму газу та розрахунок вартості головного сценарію в ETH і USD за двох цін газу.

---

## 1. Методика вимірювання та налаштування компілятора

Для коректного відтворюваного порівняння створено детермінований benchmark-скрипт `contracts/scripts/benchmark-gas.ts` (`npm --prefix contracts run benchmark:gas`), який фіксує фактичний **`receipt.gasUsed`** для кожної контрольованої успішної транзакції в однакових початкових станах контрактів і на однакових вхідних даних.

- **Компілятор і середовище (незмінні «до» і «після»):**
  - Solidity `solc`: **`0.8.38`**
  - Цільова EVM (`evmVersion`): **`cancun`**
  - Оптимізатор: **`enabled: true`**, **`runs: 200`**
  - OpenZeppelin Contracts: **`5.6.1`**
  - Hardhat: **`3.21.2`** | `ethers.js`: **`6.17.0`** | Node.js: **`v24.16.0`**
- **Фіксовані вхідні параметри:** довжина `cid` = **59 байтів** (`bafy...`), довжина `reportURI` = **66 байтів** (`ipfs://bafk...`), `modelVersion = "mock-v1.0"`, ціна `0.1 ETH`.
- **Збережені машинні результати:**
  - Незмінна базова лінія «до оптимізації»: [docs/lab2/gas/baseline.json](gas/baseline.json)
  - Підсумкові результати «після оптимізації»: [docs/lab2/gas/after-optimizations.json](gas/after-optimizations.json)

---

## 2. Реалізовані оптимізації (3 окремо перевірені етапи)

Усі три оптимізації перевірено послідовно й ізольовано без зміни ABI, сигнатур публічних функцій, структури подій, порядку custom errors або механізмів безпеки (`AccessControl`, `Pausable`, `ReentrancyGuard`). Для лічильників `_nextImageId` і `_nextAuditId` збережено перевіряну арифметику Solidity `0.8.38` (теоретичне переповнення `uint256` не ігнорується); блок `unchecked` застосовано **виключно** в `AccessPayment.withdraw` за строго доведеної умови `available >= amountWei`.

> **Відхилені експерименти (за фактичними замірами):**
> 1. Прямий попольний запис `AuditRecord storage` у `CacheAuditRegistry.publishAudit` збільшив виконання `publishAudit` на `+115 gas` через 6 окремих `SLOAD+mask+SSTORE` на 2 упакованих слотах — **відхилено**.
> 2. Заміна `SaleTerms memory` на `SaleTerms storage` у `AccessPayment.buyAccess` збільшила газ на `+7 gas` через повторне читання упакованого слота — **відхилено**.

### Оптимізація 1 (`OPT-GAS-1`): усунення зайвого міжконтрактного виклику `imageRegistry.exists()` у `AccessPayment`

- **Контракт і функції:** `AccessPayment.sol` — модифікатор `onlyImageOwner` (`setSale`, `grantAccess`, `revokeAccess`) та `buyAccess`.
- **Причина зайвого газу:** `onlyImageOwner` виконував два послідовні зовнішні `STATICCALL` (`imageRegistry.exists(imageId)` і `imageRegistry.ownerOf(imageId)`), а `buyAccess` — три (`exists`, `isImageActive`, `ownerOf`), хоча `ImageRegistry.ownerOf(imageId)` вже викликає `validImage(imageId)` і відхиляє неіснуюче зображення з ідентичним custom error `ImageNotFound(imageId)`.
- **Вплив на storage / ABI / безпеку:** storage layout, ABI (`error ImageNotFound(uint256)` збережено) та порядок перевірок custom errors залишилися повністю ідентичними (`DeadlineExpired → ImageNotFound → ImageNotActive → AlreadyHasAccess → SaleDisabled → WrongPayment`).
- **Ізольований ефект (`OPT-GAS-1`):** розгортання `AccessPayment` **−143 230 gas (−9.66%)**, `setSale`/`grantAccess`/`revokeAccess` **−1 017 gas**, `buyAccess` **−1 014 gas**, головний сценарій **−3 048 gas**.

### Оптимізація 2 (`OPT-GAS-2`): прямий запис полів у storage без проміжної memory-структури (`ImageRegistry`, `AccessPayment`)

- **Контракти і функції:** `ImageRegistry.registerImage` та `AccessPayment.setSale`.
- **Причина зайвого газу:** літерали `_images[imageId] = ImageRecord({...})` і `_saleTerms[imageId] = SaleTerms({...})` спершу виділяли структуру в `memory` та копіювали `string calldata cid` через `memory`, а потім у `storage`.
- **Додатковий ефект (`OPT-GAS-2`):** розгортання `ImageRegistry` **−31 356 gas**, `AccessPayment` **−4 796 gas**, `registerImage` **−392 gas**, `setSale` **−73 gas**, головний сценарій **−465 gas**.

### Оптимізація 3 (`OPT-GAS-3`): кешування слотів/calldata та математично доведений `unchecked` у `withdraw`

- **Контракти і функції:** `ImageRegistry` (`suspendImage`, `activateImage` — одноразове читання слота 0 замість подвійного через `validImage` + тіло), `AccessPayment` (`withdraw` — `unchecked { _balances[msg.sender] = available - amountWei; }` одразу після `if (available < amountWei) revert InsufficientBalance(...)`), `CacheAuditRegistry` (`publishAudit` — кешування `modelVersion` і `reportHash` із calldata).
- **Математичне доведення безпеки `unchecked` у `withdraw`:** перевірка `if (available < amountWei) revert InsufficientBalance(available, amountWei);` безпосередньо передує відніманню, що строго гарантує $available \ge amountWei \Rightarrow available - amountWei \ge 0$ (underflow математично неможливий).
- **Додатковий ефект (`OPT-GAS-3`):** розгортання `ImageRegistry` **−13 829 gas**, `AccessPayment` **−7 965 gas**, `CacheAuditRegistry` **−7 136 gas**; `suspendImage`/`activateImage` **−178 gas** кожна; `withdraw` **−75 gas**; `publishAudit` **−80 / −62 gas**; головний сценарій **−155 gas**.

---

## 3. Підсумкова таблиця витрат газу («до» і «після»)

### 3.1. Одноразова вартість розгортання контрактів

| Контракт | Газ до | Газ після | Зекономлено (gas) | Економія (%) | Байткод (до → після) |
|---|---:|---:|---:|---:|---|
| `ImageRegistry` | `1 093 373` | `1 048 188` | `45 185` | **4.13%** | `4 445 B → 4 236 B` |
| `AccessPayment` | `1 482 421` | `1 326 430` | `155 991` | **10.52%** | `6 252 B → 5 526 B` |
| `CacheAuditRegistry` | `1 216 882` | `1 209 746` | `7 136` | **0.59%** | `4 790 B → 4 757 B` |
| **Разом (розгортання 3 контрактів)** | **`3 792 676`** | **`3 584 364`** | **`208 312`** | **5.49%** | **`15 487 B → 14 519 B`** |

### 3.2. Усі публічні функції, що змінюють стан

| Контракт | Функція | Варіант / стан | Gas before | Gas after | Gas saved | Saving % |
|---|---|---|---:|---:|---:|---:|
| `ImageRegistry` | `registerImage` | 1-ше зображення (cold) | `145 538` | `145 146` | `392` | `0.27%` |
| `ImageRegistry` | `registerImage` | 2-ге зображення (warm) | `145 526` | `145 134` | `392` | `0.27%` |
| `ImageRegistry` | `suspendImage` | `Active → Suspended` | `31 587` | `31 409` | `178` | `0.56%` |
| `ImageRegistry` | `activateImage` | `Suspended → Active` | `31 566` | `31 388` | `178` | `0.56%` |
| `ImageRegistry` | `pause` / `unpause` | `PAUSER_ROLE` | `46 998` / `25 100` | `46 998` / `25 100` | `0` | `0.00%` |
| `ImageRegistry` | `grantRole` / `revokeRole` / `renounceRole` | `PAUSER_ROLE` | `51 521` / `29 512` / `24 954` | `51 521` / `29 512` / `24 954` | `0` | `0.00%` |
| `AccessPayment` | `setSale` | 1-ше увімкнення (`0 → >0`) | `58 234` | `57 144` | `1 090` | `1.87%` |
| `AccessPayment` | `setSale` | оновлення ціни (warm) | `41 134` | `40 044` | `1 090` | `2.65%` |
| `AccessPayment` | `setSale` | вимкнення (reset to `0`) | `36 224` | `35 134` | `1 090` | `3.01%` |
| `AccessPayment` | `grantAccess` | безоплатний дозвіл | `58 306` | `57 289` | `1 017` | `1.74%` |
| `AccessPayment` | `revokeAccess` | відкликання дозволу | `31 054` | `30 037` | `1 017` | `3.27%` |
| `AccessPayment` | `buyAccess` | 1-ша купівля (баланс `0 → >0`) | `85 783` | `84 769` | `1 014` | `1.18%` |
| `AccessPayment` | `buyAccess` | 2-га купівля (баланс `>0 → >0`) | `68 683` | `67 669` | `1 014` | `1.48%` |
| `AccessPayment` | `withdraw` | часткове (`>0 → >0`) | `39 852` | `39 777` | `75` | `0.19%` |
| `AccessPayment` | `withdraw` | повне (`>0 → 0`) | `35 052` | `34 977` | `75` | `0.21%` |
| `AccessPayment` | `pause` / `unpause` | `PAUSER_ROLE` | `46 998` / `25 100` | `46 998` / `25 100` | `0` | `0.00%` |
| `AccessPayment` | `grantRole` / `revokeRole` / `renounceRole` | `PAUSER_ROLE` | `51 550` / `29 519` / `24 983` | `51 550` / `29 519` / `24 983` | `0` | `0.00%` |
| `CacheAuditRegistry` | `publishAudit` | 1-й аудит + нова `modelVersion` | `308 590` | `308 510` | `80` | `0.03%` |
| `CacheAuditRegistry` | `publishAudit` | 2-й аудит + відома `modelVersion` | `287 240` | `287 178` | `62` | `0.02%` |
| `CacheAuditRegistry` | `replaceOracle` | `DEFAULT_ADMIN_ROLE` | `58 644` | `58 644` | `0` | `0.00%` |
| `CacheAuditRegistry` | `pause` / `unpause` | `PAUSER_ROLE` | `47 086` / `25 166` | `47 086` / `25 166` | `0` | `0.00%` |
| `CacheAuditRegistry` | `grantRole` / `revokeRole` / `renounceRole` | `PAUSER_ROLE` | `51 570` / `29 650` / `25 136` | `51 570` / `29 650` / `25 136` | `0` | `0.00%` |

Жодна функція не стала дорожчою.

---

## 4. Стовпчикова діаграма витрат газу (`REQ-G3`)

![Порівняння витрат газу смартконтрактів до та після оптимізації](gas/gas-comparison.svg)

Файл діаграми: [docs/lab2/gas/gas-comparison.svg](gas/gas-comparison.svg).

---

## 5. Вартість головного сценарію в ETH і USD (`REQ-G4`)

**Склад головного сценарію ЛР №2** (6 транзакцій, що змінюють стан; безкоштовні локальні `eth_call` і сума `priceWei` за доступ не включаються; одноразове розгортання обліковується окремо):

| Крок | Контракт і функція | Gas before | Gas after | Gas saved |
|---:|---|---:|---:|---:|
| 1 | `ImageRegistry.registerImage` | `145 538` | `145 146` | `392` |
| 2 | `AccessPayment.setSale` | `58 234` | `57 144` | `1 090` |
| 3 | `AccessPayment.buyAccess` | `85 783` | `84 769` | `1 014` |
| 4 | `CacheAuditRegistry.publishAudit` (1-й запис + нова версія моделі) | `308 590` | `308 510` | `80` |
| 5 | `AccessPayment.withdraw` (повне виведення) | `35 052` | `34 977` | `75` |
| 6 | `AccessPayment.revokeAccess` | `31 054` | `30 037` | `1 017` |
| **Разом** | **Головний сценарій (6 транзакцій)** | **`664 251`** | **`660 583`** | **`3 668` (`0.55%`)** |

**Розрахункові параметри:** умовні ціни газу **10 Gwei** і **30 Gwei**; підтверджений курс **ETH/USD = \$1 652.70** (CoinGecko API, `last_updated_at = 1795884692`, **2026-11-28 16:51:32 UTC**).

| Сценарій | Ціна газу | До оптимізації (ETH / USD) | Після оптимізації (ETH / USD) | Економія (ETH / USD) |
|---|---:|---:|---:|---:|
| **Головний сценарій** (`664 251 → 660 583 gas`) | **10 Gwei** | `0.006643 ETH` / **\$10.98** | `0.006606 ETH` / **\$10.92** | `0.000037 ETH` / **\$0.06** |
| **Головний сценарій** (`664 251 → 660 583 gas`) | **30 Gwei** | `0.019928 ETH` / **\$32.93** | `0.019817 ETH` / **\$32.75** | `0.000110 ETH` / **\$0.18** |
| *Одноразове розгортання 3 контрактів* (`3 792 676 → 3 584 364 gas`) | *10 Gwei* | *`0.037927 ETH` / \$62.68* | *`0.035844 ETH` / \$59.24* | *`0.002083 ETH` / \$3.44* |
| *Одноразове розгортання 3 контрактів* (`3 792 676 → 3 584 364 gas`) | *30 Gwei* | *`0.113780 ETH` / \$188.04* | *`0.107531 ETH` / \$177.72* | *`0.006249 ETH` / \$10.33* |

---

## 6. Повторна перевірка після уточнення оптимізацій

- `npx tsc --noEmit`, `npm run compile`, `npm run test` (**58 passing**), `npm run coverage` (**100.00% Line & Statement**).
- `forge test` (**8** branch + **8** fuzz × 1 000 runs + **4** invariants × 256×64), `forge coverage` (**100.00% Lines `201/201`**, **100.00% Statements `204/204`**, **100.00% Branches `37/37`**).
- `pytest backend/tests oracle/tests -v` (живі Kubo `0.43.1` + Hardhat `31337`): **24 passed in 17.96s**.
- Повторний Slither `0.11.6`: **4 зауваження** (0 High, 0 Confirmed vulnerabilities; ідентично попередньому звіту).
- `python -B generate_data.py --check`: **`"checks": "OK"`**.
