# Hybrid Image Storage — гібридне сховище зображень із прогнозом звернень

Власник завантажує зображення, встановлює ціну й керує доступом через гаманець. Покупець може перевірити отриманий файл за хешем у блокчейні. Оператор бачить прогноз попиту на наступну добу й вирішує, які об’єкти завчасно завантажити в обмежений RAM-кеш.

[Запуск](#запуск-у-docker-compose) · [MetaMask](#використання) · [Модель](#машинне-навчання) · [Тести](#тестування) · [Експерименти](#експерименти)

## Архітектура

1. **Реєстрація.** Браузерний клієнт на JavaScript, Vite та ethers автентифікує користувача підписом одноразового повідомлення EIP-191. FastAPI приймає JPEG, PNG або WebP до 10 МіБ через `POST /api/images/prepare`. Власник підписує `registerImage` у MetaMask, а `POST /api/images/confirm` звіряє транзакцію й завершує реєстрацію.
2. **Зберігання.** Сервер обчислює SHA-256 оригіналу й один раз шифрує файл окремим ключем AES-256-GCM. IPFS Kubo та Cold Storage отримують однакові байти. Формат об’єкта — `HIMG`, версія `0x01`, 12 байтів nonce, шифротекст і 16 байтів тегу. Заголовок із версією є AAD. Ключі зберігаються окремо. У `ImageRegistry` записано CID і хеш оригіналу.
3. **Доступ.** `AccessPayment` обробляє купівлю, надання та відкликання прав і виведення коштів. Перед видачею сервер перевіряє права навіть для влучення в RAM. Порядок читання — RAM → IPFS → холодна копія. Невдала перевірка доступу або цілісності блокує видачу. PostgreSQL зберігає каталог, звернення, прогнози та сповіщення.
4. **Планування й аудит.** Cache Planner ранжує об’єкти за `predicted_count / encrypted_size_bytes`, враховує місткість RAM та бюджет попереднього завантаження. Резервна політика — LRU. Оператор може виконати план і звірити фактично перенесені байти. За запитом `OracleService` підписує локальну транзакцію для `CacheAuditRegistry`. Хеш звіту та версія моделі дають змогу перевірити аудит. Event Indexer перетворює події контрактів на сповіщення для відповідних гаманців.

## Структура репозиторію

```text
backend/          FastAPI, доступ, PostgreSQL, шифрування, сховища й кеш
contracts/        Solidity 0.8.38, Hardhat, Foundry, розгортання
frontend/         інтерфейс користувача та браузерні тести
ml/               ознаки, навчання, оцінювання, інференс і TreeSHAP
oracle/           OracleService та окремий Mock Oracle для ЛР2
data/             синтетичні CSV, метадані й ліцензія
analysis_output/  таблиці, графіки й висновки первинного аналізу
experiments/      стенд, вимірювачі та архів результатів ЛР4
docker/           образи й додаткові конфігурації Compose
scripts/          підготовка середовища, перевірки й демонстрації
docs/             специфікації, схеми, протоколи та докази перевірок
```

[Аналіз даних](analysis.ipynb) · [Контракти](docs/lab2/specification.md) · [Інтеграція й API](docs/lab3/specification.md) · [Екрани](docs/lab3/frontend-design.md) · [Методика](docs/lab4/methodology.md)

## Запуск у Docker Compose

Потрібні Python 3.14, Docker Engine з Compose v2.30 або новішим, близько 5 ГБ вільного місця й мережа для першої збірки. У Windows використовуйте Docker Desktop у режимі Linux containers. Команди нижче виконуйте в PowerShell із кореня репозиторію. Образи встановлюють залежності застосунку.

### 1. Підготуйте модель

Для чистого клону завантажте [заморожений випуск](https://github.com/BluffBatton/hybrid-image-storage/releases/tag/lab3-ml-lgbm-11-v1). Розпакування перевіряє SHA-256 архіву й 23 файлів за [маніфестом](ml/frozen_package.json).

```powershell
New-Item -ItemType Directory -Force runtime | Out-Null
curl.exe -fL -o runtime/lab3-ml-lgbm-11-v1.zip https://github.com/BluffBatton/hybrid-image-storage/releases/download/lab3-ml-lgbm-11-v1/lab3-ml-lgbm-11-v1.zip
python -B -m scripts.lab3_artifacts unpack runtime/lab3-ml-lgbm-11-v1.zip
```

Якщо `ml/artifacts/` уже існує, пропустіть завантаження й розпакування. Виконайте `python -B -m scripts.lab3_artifacts verify-files ml/artifacts`. Продовжуйте лише після успішної перевірки. Перенавчання для запуску не потрібне.

### 2. Створіть конфігурацію й запустіть сервіси

```powershell
if (-not (Test-Path .env.lab3-compose)) {
    python -B -m scripts.setup_lab3 --env-file .env.lab3-compose
}
docker compose --env-file .env.lab3-compose up --build -d --wait
docker compose --env-file .env.lab3-compose ps -a
Invoke-RestMethod http://127.0.0.1:8120/api/health
```

Збережіть згенерований файл разом із відповідними томами. Він містить локальні паролі PostgreSQL і секрет сесій. Для окремого стенда вкажіть новий env-файл та `--slot N`, де N від 1 до 254. Тоді зміняться проєкт і порти. Використовуйте той самий файл в усіх командах цього стенда.

| Сервіс | Очікуваний стан за стандартних налаштувань |
|---|---|
| `frontend` | [Hybrid Storage](http://127.0.0.1:5190), healthy |
| `api` | [Стан](http://127.0.0.1:8120/api/health), [Swagger UI](http://127.0.0.1:8120/docs), [OpenAPI](http://127.0.0.1:8120/openapi.json), healthy |
| `hardhat` | RPC `http://127.0.0.1:8560`, chain ID `31337`, healthy |
| `postgres` та `ipfs` | PostgreSQL 18.7 і Kubo 0.43.1 у внутрішній мережі, обидва healthy |
| `deploy` та `seed` | Одноразові процеси, код завершення 0 |

`deploy` розгортає три контракти й готує маніфест. FastAPI запускає один воркер із RAM Cache, Event Indexer та OracleService. Окремий процес оракула не потрібен. За замовчуванням `seed` реєструє приклад через upload/confirm та публікує аудит моделі. Для порожнього стенда додайте `--empty` під час створення конфігурації.

### 3. Повторний запуск і відновлення

Для короткої перерви зупиніть лише інтерфейс і API командою `docker compose --env-file .env.lab3-compose stop frontend api`. Поки решта сервісів працює, відновіть їх через `docker compose --env-file .env.lab3-compose up -d --wait --no-deps api frontend`. Після перезапуску API кеш порожній.

<details>
<summary>Що робити після втрати стану Hardhat</summary>

Hardhat тримає ланцюг у пам’яті. Після його перезапуску API відхиляє застарілий маніфест. Лише якщо потрібне **нове розгортання** в тому самому локальному проєкті й підтверджено втрату стану, виконайте

```powershell
docker compose --env-file .env.lab3-compose stop api frontend
docker compose --env-file .env.lab3-compose up -d --wait hardhat
docker compose --env-file .env.lab3-compose run --rm --no-deps deploy node lab3-chain.mjs deploy reinitialize
docker compose --env-file .env.lab3-compose up -d --wait
```

Попередній маніфест архівується. Записи, об’єкти й ключі лишаються в томах. Нове розгортання отримує окрему область даних, попередні права на нього не переносяться. Якщо seed перервався після транзакції, звірте квитанцію й незавершене завантаження до повтору.

</details>

## Використання

1. В окремому профілі браузера створіть два тестові акаунти [MetaMask](https://metamask.com/download/). Додайте Hardhat Local з RPC `http://127.0.0.1:8560`, chain ID `31337` та символом ETH. Для комісій і купівлі потрібні локальні тестові ETH.
2. Відкрийте Hybrid Storage, підключіть перший акаунт і підпишіть вхід. Завантажте зображення, підтвердьте реєстрацію в гаманці та як Owner увімкніть продаж і задайте ціну.
3. Увійдіть другим акаунтом як User, придбайте доступ, завантажте файл і перевірте SHA-256. Після відкликання доступу власником повторіть запит. Перевірте повідомлення обох акаунтів.
4. Для ролі Operator додайте публічну адресу до `OPERATOR_ADDRESSES` у `.env.lab3-compose`, зберігши наявні адреси. Виконайте `docker compose --env-file .env.lab3-compose up -d --wait --no-deps api` і ввійдіть знову. Для seed-зображення виберіть `synthetic_demo`, перегляньте прогноз та внески ознак, виконайте план і звірте хеш опублікованого звіту. Підписантом аудиту залишається локальний оракул.

<details>
<summary>Як поповнити тестовий акаунт через локальний RPC</summary>

Повторіть для кожної адреси. Команди надсилають 1 тестовий ETH із першого розблокованого акаунта Hardhat. Використовуйте тільки ізольований локальний вузол.

```powershell
$rpc = 'http://127.0.0.1:8560'
function Invoke-HybridLocalRpc($method, $params = @()) {
    $body = @{jsonrpc='2.0'; id=1; method=$method; params=$params} | ConvertTo-Json -Depth 5
    $reply = Invoke-RestMethod -Uri $rpc -Method Post -ContentType 'application/json' -Body $body
    if ($reply.error) { throw $reply.error.message }
    $reply.result
}
$to = Read-Host 'Публічна адреса MetaMask'
if ($to -notmatch '^0x[0-9a-f]{40}$' -or (Invoke-HybridLocalRpc 'eth_chainId') -ne '0x7a69') { throw 'Перевірте адресу та мережу' }
$from = @(Invoke-HybridLocalRpc 'eth_accounts')[0]
Invoke-HybridLocalRpc 'eth_sendTransaction' @(@{from=$from; to=$to; value='0xde0b6b3a7640000'})
```

</details>

## Машинне навчання

Модель прогнозує кількість звернень до зображення за добу. Ознаки `lag1`, `lag2`, `lag7`, `mean7` та `weekday` описують минулий попит і день тижня. ID зображення слугує для зв’язування даних. Режим `synthetic_demo` потребує прив’язки до каталогу набору даних. Для реальних звернень використовується історія поточного розгортання.

На TRAIN навчали Poisson, Random Forest і LightGBM. На VAL_SELECT обрали `lgbm_11`, на VAL_CAL відкалібрували номінальний 80% інтервал. На TEST із 14 000 рядків MAE становить **0,5824** проти **0,8402** у persistence (`lag1`), поліпшення на **30,69%**. Фактичне покриття інтервалу — 93,62%. TreeSHAP показує внесок кожної ознаки в конкретний прогноз. [Картка моделі](ml/MODEL_CARD.md) · [Метрики й обмеження](docs/lab3/ml-results.md) · [Довірені хеші](ml/trusted_artifacts.json)

## Контракти Sepolia

Верифіковане розгортання ЛР2 у мережі Ethereum Sepolia (chain ID `11155111`) відокремлене від локальної демонстрації. [Маніфест](contracts/deployments/sepolia.json) · [Транзакції та верифікація](docs/lab2/sepolia-deployment.md)

| Контракт | Адреса в Sepolia | Статус верифікації |
|---|---|---|
| `ImageRegistry` | `0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De` | [Верифіковано на Sepolia Etherscan](https://sepolia.etherscan.io/address/0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De#code) |
| `AccessPayment` | `0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5` | [Верифіковано на Sepolia Etherscan](https://sepolia.etherscan.io/address/0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5#code) |
| `CacheAuditRegistry` | `0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88` | [Верифіковано на Sepolia Etherscan](https://sepolia.etherscan.io/address/0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88#code) |

## Тестування

Для локальних перевірок потрібні Python 3.14 в активованому віртуальному середовищі, Node.js 24.x із npm та Forge у PATH. Для нативного запуску поза Compose створіть `.env` лише за його відсутності через `if (-not (Test-Path .env)) { Copy-Item .env.example .env }`. Задайте власні локальні URL, облікові дані БД, тестові ключі й випадковий `API_AUTH_SECRET` завдовжки щонайменше 32 символи. Не публікуйте секрети та файли ключів.

```powershell
python -m pip install -r requirements-lab3.txt
python -B generate_data.py --check
python -m pytest -q backend/tests/test_storage_unit.py
npm --prefix contracts ci
npm --prefix contracts run compile
npm --prefix contracts test
npm --prefix frontend ci
npm --prefix frontend test
npm --prefix frontend run build
Push-Location contracts
forge test --match-contract BranchCoverageTest -vv
forge test --match-contract FuzzTest --fuzz-seed 0x20261128 -vv
forge test --match-contract SystemInvariantsTest --fuzz-seed 0x20261128 -vv
Pop-Location
```

Повний набір Python із живими інтеграціями запускайте на **окремому** порожньому стенді. Виберіть вільний слот і новий env-файл.

```powershell
python -B -m scripts.setup_lab3 --env-file .env.test.local --empty --slot 37
$stack = @('--env-file','.env.test.local','-f','docker-compose.yml','-f','docker/compose.test.yml')
docker compose @stack build api
docker compose @stack up -d --wait --wait-timeout 120 postgres ipfs hardhat deploy
docker compose @stack run --rm --no-deps regression
```

[GitHub Actions](.github/workflows/ci.yml) містить окремі перевірки покриття, Slither та браузерні сценарії з EIP-1193. [Матриця контрактів](docs/lab2/requirements-checklist.md) · [Приймання інтерфейсу й MetaMask](docs/lab3/requirements-checklist.md#ручне-приймання-metamask)

<details>
<summary>Запуск окремих компонентів для розробки</summary>

Після встановлення залежностей підготуйте PostgreSQL 18, ізольований Kubo з API на порту 5001 та локальний `.env` за [зразком](.env.example). Запустіть `npm --prefix contracts run node` в окремому терміналі (порт 8545), потім `npm --prefix contracts run deploy:local`. Маніфест за замовчуванням — `runtime/local-deployment.json`. Для демонстрації ЛР2 передбачено `python scripts/seed_demo.py --network localhost` та `python scripts/run_demo.py --network localhost` із Mock Oracle.

Для ЛР3 із налаштованою БД, підписантом оракула й перевіреною моделлю виконайте кожну команду в окремому терміналі.

```powershell
python -m uvicorn backend.api.app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

```powershell
npm --prefix frontend run dev
```

Vite слухає `http://127.0.0.1:5173`. Іншу публічну адресу API задайте через `VITE_API_BASE_URL` до запуску Vite. Значення змінних із префіксом `VITE_` доступні клієнту.

</details>

## Експерименти

[Результати E01–E15](docs/lab4/results.md) охоплюють блокчейн, сховища, прогноз, кеш, відмови й вартість. Для перевірки чисел використовуйте [архів вимірювань](experiments/evidence/lab4-measurements.zip) і [SHA-256](experiments/evidence/lab4-measurements.sha256). Розпакуйте його окремо, звірте внутрішній `SHA256SUMS.txt` і працюйте з копією. [Команди стенда й агрегації](docs/lab4/methodology.md#відтворення-вимірювань) · [Початковий протокол](docs/lab4/protocol-freeze.md) · [Оцінка НФВ](docs/lab4/nfr-results.md)

## Відомі обмеження

- Це локальний навчальний стенд. Kubo працює offline, а реальний ML-оракул обмежений мережею 31337. Сервер має доступ до ключів розшифрування. Використовуйте тестові гаманці, дані та кошти.
- **НФВ-01 не виконано.** Історичний P95 видачі з RAM становив 1 316,269–3 477,172 мс за цілі 200 мс для 20 одночасних клієнтів.
- **НФВ-03 не виконано.** За місткості кешу 10% каталогу середній час видачі скоротився на 1,081–1,600% порівняно з LRU за цілі 15%. Зменшення похибки прогнозу саме по собі не гарантує такого ж прискорення видачі.

## Автори

Данченко Д. О. та Пархоменко О. А.
ХНУРЕ, ПЗПІ-23-9. Дисципліна «Технологія блокчейн та машинне навчання».

[CC0 1.0](data/LICENSE) поширюється лише на синтетичні CSV у `data/raw/` та `data/processed/`. Для первинного аналізу використано [ноутбук](analysis.ipynb) і [залежності EDA](requirements-eda.txt). ШІ допомагав у підготовці генератора даних, ноутбука, структури репозиторію та документації.
