# Смартконтракти (`contracts/`)

Модуль блокчейн-частини проєкту **«Гібридне сховище зображень із прогнозом звернень»** на базі **Hardhat 3** (ESM + TypeScript + Mocha + `ethers.js`).

> Поточний стан (ЛР №2): усі три production-контракти (`ImageRegistry`, `AccessPayment`, `CacheAuditRegistry`) і мінімальний інтерфейс `IImageRegistry` реалізовано, скомпільовано й перевірено **58 тестами Hardhat/Mocha** (модульні + `INT-01..INT-05`) та **8 ізольованими Solidity-тестами Foundry** (`forge coverage`: Line `100.00%`, Statement `100.00%`, Branch `100.00%` по всіх трьох production-контрактах).

## 1. Фактичні версії інструментів і залежностей

| Компонент | Фактична версія | Призначення |
|---|---|---|
| Node.js | `24.16.0` (вимога: `>=22.10.0`) | Середовище виконання Hardhat 3 |
| npm | `11.13.0` | Керування пакетами (`npm ci`) |
| Hardhat | `3.21.2` | Компіляція, локальна EVM-мережа, тести, coverage, gas stats |
| Solidity (`solc`) | `0.8.38` | Компілятор смартконтрактів |
| `@openzeppelin/contracts` | `5.6.1` | `AccessControl`, `Pausable`, `ReentrancyGuard` |
| `@nomicfoundation/hardhat-ethers` | `4.2.2` | Інтеграція `ethers.js` у Hardhat 3 |
| `ethers` | `6.17.0` | Взаємодія з EVM і смартконтрактами |
| `@nomicfoundation/hardhat-mocha` | `4.0.2` | Тестовий раннер Mocha для Hardhat 3 |
| `@nomicfoundation/hardhat-ethers-chai-matchers` | `3.0.13` | Перевірки подій, custom errors і балансів |
| `@nomicfoundation/hardhat-network-helpers` | `3.0.12` | Керування часом мережі та fixtures |
| `@nomicfoundation/hardhat-verify` | `3.1.5` | Верифікація коду в Sepolia (Etherscan) |
| `mocha` / `chai` | `12.0.3` / `6.3.0` | Тестування та твердження |
| `typescript` | `5.9.3` | Типобезпечні тести та конфігурація |

## 2. Налаштування компілятора (`hardhat.config.ts`)

- **Версія Solidity:** `0.8.38`
- **Цільова версія EVM (`evmVersion`):** `cancun`
- **Оптимізатор:** `enabled: true`, `runs: 200`
- **Модульна система:** ESM (`"type": "module"`), TypeScript (`module: "nodenext"`)

## 3. Встановлення залежностей

Виконуйте відтворюване встановлення за зафіксованим `package-lock.json`:

```powershell
cd contracts
npm ci
```

## 4. Основні команди

Усі команди запускаються з каталогу `contracts/` (локальна компіляція та тести не потребують жодних секретів або змінних середовища):

```powershell
# Перевірка типів TypeScript
npx tsc --noEmit

# Компіляція смартконтрактів
npm run compile

# Запуск усіх тестів Hardhat (58 Mocha + ethers.js)
npm run test

# Звіт покриття коду (вбудований Hardhat 3 coverage: Line % і Statement %)
npm run coverage

# Звіт покриття гілок (ізольований Foundry forge coverage: Lines / Statements / Branches / Funcs)
..\runtime\tools\foundry\forge.exe coverage --match-contract BranchCoverageTest --no-match-coverage "(contracts/mocks|foundry-test)/.*" --report summary --report lcov --report-file ..\docs\lab2\coverage\forge-lcov.info

# Фазинг-тести (8 fuzz-функцій × 1000 runs) та 4 системні інваріанти (256 runs × depth 64)
..\runtime\tools\foundry\forge.exe test --match-contract FuzzTest --fuzz-seed 0x20261128 -vv
..\runtime\tools\foundry\forge.exe test --match-contract SystemInvariantsTest --fuzz-seed 0x20261128 -vv

# Звіт витрат газу по функціях і розгортанню
npm run gas

# Контрольований benchmark газу (receipt.gasUsed усіх функцій, розгортання та головного сценарію)
npm run benchmark:gas

# Запуск локального блокчейн-вузла Hardhat Network (http://127.0.0.1:8545)
npm run node

# Локальне розгортання всіх трьох контрактів (у другому терміналі після запуску node)
# Зберігає публічний маніфест у runtime/local-deployment.json
npm run deploy:local

# Розгортання в Ethereum Sepolia (після заповнення локального .env; зберігає contracts/deployments/sepolia.json)
# Захищено від випадкового перезапису без CONFIRM_OVERWRITE=true
npm run deploy:sepolia

# Автоматична верифікація всіх трьох контрактів на Sepolia Etherscan за даними contracts/deployments/sepolia.json
npm run verify:sepolia
```

> **Покриття гілок (Branch Coverage):** вбудований `--coverage` у Hardhat `3.21.2` (і навіть актуальному `main`/EDR) не формує `BRDA`/`BRF`/`BRH`. Для реального машинного вимірювання Branch Coverage збережено Hardhat 3 основним інструментом і додано мінімальну ізольовану конфігурацію `contracts/foundry.toml` + `contracts/foundry-test/` (без дублювання контрактів і без зовнішніх git-підмодулів). Машинні звіти LCOV збережено в `docs/lab2/coverage/hardhat-lcov.info` та `docs/lab2/coverage/forge-lcov.info`.

### Статичний аналіз безпеки (Slither)

Встановіть `slither-analyzer` в окреме ізольоване віртуальне середовище (щоб не порушувати `web3==8.0.0` у `.venv`):

```powershell
# Із кореня репозиторію
py -m venv runtime\.venv-security
.\runtime\.venv-security\Scripts\python.exe -m pip install -r requirements-security.txt

# Запуск із каталогу contracts/ (із forge у PATH)
slither . --compile-force-framework foundry --filter-paths "node_modules|contracts/mocks|foundry-test"
```

Повний розбір зауважень і контрольний список 6 обов’язкових класів вразливостей наведено у `docs/lab2/security-analysis.md`, а машинні звіти збережено в `docs/lab2/security/`.

### Локальна перевірка порогів CI (`scripts/ci/`)

Ті самі скрипти, що запускаються в `.github/workflows/ci.yml`, можна викликати локально з кореня репозиторію:

```powershell
# Перевірка Line Coverage >= 85% (Hardhat LCOV)
.\.venv\Scripts\python.exe scripts/ci/check_lcov.py docs/lab2/coverage/hardhat-lcov.info --min-line 85

# Перевірка Line >= 85% та Branch >= 85% (Foundry LCOV)
.\.venv\Scripts\python.exe scripts/ci/check_lcov.py docs/lab2/coverage/forge-lcov.info --min-line 85 --min-branch 85 --require-branches

# Перевірка звіту Slither (0 High, 0 нових нерозібраних зауважень)
.\.venv\Scripts\python.exe scripts/ci/check_slither.py docs/lab2/security/slither-production.json --summary-file docs/lab2/security/slither-contract-summary.txt
```

## 5. Налаштування та верифікація в Ethereum Sepolia

Для локальної розробки змінні середовища не потрібні. Для розгортання та верифікації в Sepolia налаштуйте змінні лише у локальному `.env` (файл виключено з Git):

- `SEPOLIA_RPC_URL` — HTTPS JSON-RPC URL тестової мережі Sepolia;
- `ETHERSCAN_API_KEY` — API-ключ Etherscan для `@nomicfoundation/hardhat-verify`;
- `SEPOLIA_PRIVATE_KEY` — приватний ключ тестового гаманця `deployer`/`admin` (стандартні ключі Hardhat автоматично блокуються);
- `ORACLE_PRIVATE_KEY` та `BUYER_PRIVATE_KEY` — окремі тестові гаманці оракула й покупця (або публічні адреси `SEPOLIA_ORACLE_ADDRESS` / `SEPOLIA_BUYER_ADDRESS` для самого етапу деплою).

Скрипт `npm run verify:sepolia` (`scripts/verify-sepolia.ts`) зчитує адреси та `constructorArgs` із `contracts/deployments/sepolia.json` і напряму запускає CLI Hardhat через `node` із явним `--build-profile default` (без виклику `npx.cmd` та без `shell: true`, що усуває помилку `EINVAL` у Node 24 під Windows; підтримується `VERIFY_DRY_RUN=true`). За потреби кожен контракт можна верифікувати вручну:

```powershell
npx hardhat verify etherscan --network sepolia --build-profile default --contract contracts/ImageRegistry.sol:ImageRegistry <IMAGE_REGISTRY_ADDRESS> <ADMIN_ADDRESS> <PAUSER_ADDRESS>
npx hardhat verify etherscan --network sepolia --build-profile default --contract contracts/AccessPayment.sol:AccessPayment <ACCESS_PAYMENT_ADDRESS> <IMAGE_REGISTRY_ADDRESS> <ADMIN_ADDRESS> <PAUSER_ADDRESS>
npx hardhat verify etherscan --network sepolia --build-profile default --contract contracts/CacheAuditRegistry.sol:CacheAuditRegistry <CACHE_AUDIT_ADDRESS> <ADMIN_ADDRESS> <PAUSER_ADDRESS> <ORACLE_ADDRESS>
```
