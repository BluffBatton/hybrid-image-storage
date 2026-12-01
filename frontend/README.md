# Hybrid Storage — браузерний інтерфейс

`LAB3-10A` охоплює оболонку й вхід підписом гаманця. `LAB3-10B` додає цикл роботи із зображеннями. `LAB3-10C` додає прогнози, індивідуальний TreeSHAP, публікацію через Oracle й порівняння моделей. `LAB3-10D` додає аналітику кешу, прямий блокчейн-аудит, клієнтську перевірку звітів і сповіщення.

Для повної демонстрації використовуйте [Docker Compose із замороженим ML-пакетом](../README.md#запуск-лр-3-у-docker-compose). Нативні команди нижче призначені для розробки й цільових перевірок інтерфейсу.

## Структура

- `index.html`, `src/main.js` та `src/styles.css` — оболонка, керування подіями й дизайн-токени. Темна тема, англомовний UI, Inter, JetBrains Mono й Lucide. Ширина сайдбару 240 px, висота хедера 56 px на десктопі.
- `src/router.js`, `src/pages/` та `src/ui.js` — hash-маршрути, окремі подання та спільні компоненти.
- `src/config.js`, `src/api.js` і `src/health.js` — публічна конфігурація, `fetch` та послідовне опитування стану кожні 20 с після завершення попереднього запиту.
- `src/wallet.js`, `src/deployment.js` і `src/session.js` — `ethers.BrowserProvider`, публічний контекст розгортання, EIP-191 і Bearer у пам’яті. Адреси надходять із `/api/health`. Для Sepolia вони звіряються з опублікованим маніфестом. ABI використовуються з артефактів Hardhat.
- `src/pages/catalog.js` і `src/images.js` — каталоги з пошуком за назвою, ID та CID, фільтрами за трьома незалежними станами, сіткою й таблицею. API віддає метадані блоками по 25 записів. UI фільтрує повну одержану вибірку й показує по 12 записів. Перегляд каталогу виконує тільки запити метаданих. Для оновлення метаданих з іншої сесії є кнопка `Refresh`.
- `src/pages/image-details.js`, `src/image-contracts.js` і `src/transaction-ui.js` — деталі з прямими читаннями контрактів, контроль власника, актуальна ціна, підпис транзакцій, підтвердження квитанцій та зрозумілі помилки. Для локального RPC типова адреса `http://127.0.0.1:8545`. Для окремого стенда задайте `VITE_LOCAL_RPC_URL` до запуску Vite. Локальний гаманець і RPC застосунку мають належати до тієї самої мережі Hardhat, яку додатково звірено за хешем genesis-блока.
- `src/upload.js` — `prepare → registerImage → receipt → confirm`. Перед передаванням транзакції гаманцю браузер зберігає в локальному сховищі тільки ідентифікатор завантаження, CID, SHA-256, початковий блок і доступний хеш транзакції. Запис прив’язано до адреси, chainId та deployment ID. `Retry Confirmation` підтверджує відому транзакцію або шукає відповідну подію `ImageRegistered`. Якщо результат ще невідомий, операція очікує повторної перевірки, а повторна реєстрація заблокована.
- `src/integrity.js` — Web Crypto SHA-256. Підтверджене завантаження звіряє байти з `ImageRegistry.getImage` та `X-Original-SHA256`, показує `X-Storage-Source` і повторно перевіряє доступ перед тим, як створити тимчасовий Blob URL. URL звільняється після зміни сесії, виходу зі сторінки, приховування вкладки чи втрати доступу. Для відкритої вкладки доступ повторно перевіряється кожні 4 с. `Verify Local File` читає байти безпосередньо у браузері.
- `My Images` показує кількість власних зображень, баланс, чинні гранти та `Total Downloads of My Images`. Показник охоплює всі успішні видачі зображень власника від сервера, незалежно від пагінації або збереження файлу на диск. Перевірене прев’ю використовує байти тієї самої видачі. За відсутності статистики відображається `Unavailable`.
- `src/pages/overview-metrics.js` — живі лічильники з health, `/api/cache/analytics`, каталогу та контрактів. Видачі, відмови, помилки й prefetch розділено. IPFS, Cold Storage і RAM відображають перетинні множини. Графік охоплює останні 14 UTC-діб.
- `src/pages/predictions.js`, `src/forecast-api.js`, `src/ml-ui.js` — фільтри, пагінація, календарна UTC-доба, номінальний інтервал і спільний індивідуальний TreeSHAP. Фактичні TEST PICP і MPIW відповідають версії та SHA-256 прогнозу. Прогноз зберігає рішення `Not evaluated`, поки планувальник не записав явне значення.
- `src/oracle-ui.js` та `src/ml-chain.js` — перевірка актуальної ролі, запуск Cache Planner для відповідного режиму й UTC-дати, публікація точного `existing_forecast_id`, опитування стану й перевірка підтвердженої квитанції та `AuditRecord` безпосередньо в контракті. Oracle підписує транзакцію на сервері. Стани завдань доступні операторам через чинний API.
- `src/pages/models.js` — чотири фактичні методи, метрики та довірчі інтервали, часи, SHA-256, картка моделі й on-chain статус. Активну модель визначає довірений маніфест розгортання. Зміна моделі через UI не підтримується.
- `test/` — тести Node.js без окремого тестового фреймворку. HTTP-клієнт приймає JSON, `FormData` і двійкові відповіді, повертає заголовки цілісності та підтримує `AbortSignal`. Широкі ідентифікатори зберігаються як рядки або `BigInt`.

## Локальний запуск на Windows

Команди запускайте з кореня репозиторію в PowerShell. Потрібні Node.js 24, проектна `.venv`, локальна PostgreSQL з виділеною `image_storage_test` та `TEST_DATABASE_URL` у `runtime/pg_local.env`, локальному `.env` або оточенні. Встановіть залежності контрактів командою `npm.cmd --prefix contracts ci`, якщо їх ще немає.

```powershell
npm.cmd --prefix contracts run compile
npm.cmd --prefix frontend ci
```

1. У першому терміналі запустіть локальний Hardhat.

   ```powershell
   npm.cmd --prefix contracts run node -- --hostname 127.0.0.1 --chain-id 31337
   ```

2. У другому терміналі запустіть Kubo з окремим репозиторієм і локальним API. Використайте наявний бінарний файл Kubo `0.43.1` проєкту.

   ```powershell
   $env:IPFS_PATH = Join-Path (Get-Location).Path 'runtime\frontend\manual-10a\ipfs'
   $kubo = '.\runtime\tools\kubo\ipfs.exe'
   if (-not (Test-Path -LiteralPath (Join-Path $env:IPFS_PATH 'config'))) {
       & $kubo init --profile=test
       & $kubo config Addresses.API /ip4/127.0.0.1/tcp/5001
       & $kubo config --json Addresses.Gateway '[]'
   }
   & $kubo --offline daemon
   ```

3. У третьому терміналі розгорніть контракти лише на `31337` і запустіть FastAPI. Наявний помічник `09A` перевіряє виділену тестову БД і бере тестового підписанта Hardhat у пам’ять дочірнього процесу. Локальний маніфест, шифровані копії та ключі цього стенда зберігаються під `runtime/frontend/manual-10a/`.

   ```powershell
   @'
   import os, secrets, subprocess, sys
   from pathlib import Path
   from backend.blockchain_client import load_env_file
   from scripts.run_lab3_07_live_suite import _npm_cmd
   from scripts.run_lab3_09a_live_check import _configure_local_api_check, _local_hardhat_keys

   root = Path.cwd()
   load_env_file(root / 'runtime/pg_local.env')
   if not os.environ.get('TEST_DATABASE_URL'):
       load_env_file(root / '.env')
   stand = root / 'runtime/frontend/manual-10a'
   env = os.environ.copy()
   _configure_local_api_check(env, stand / 'local-deployment.json')
   env.update(
       API_WORKERS='1', API_AUTH_SECRET=secrets.token_urlsafe(32),
       API_CORS_ORIGINS='http://127.0.0.1:5173,http://localhost:5173',
       DEPLOYMENT_ID='localhost-ui10a-' + secrets.token_hex(8),
       COLD_STORAGE_DIR=str(stand / 'cold'), FILE_KEYS_DIR=str(stand / 'keys'),
       ORACLE_ARTIFACTS_DIR=str(stand / 'oracle'), ORACLE_PRIVATE_KEY=_local_hardhat_keys()[3],
   )
   subprocess.run(_npm_cmd(['--prefix', 'contracts', 'run', 'deploy:local']), env=env, check=True)
   subprocess.run([sys.executable, '-m', 'uvicorn', 'backend.api.app:create_app', '--factory',
                   '--host', '127.0.0.1', '--port', '8000', '--workers', '1'], env=env, check=True)
   '@ | .\.venv\Scripts\python.exe -B -
   ```

4. У четвертому терміналі запустіть Vite та відкрийте [Hybrid Storage](http://127.0.0.1:5173/). API типово доступний на `http://127.0.0.1:8000`. Для іншого API задайте перед запуском Vite лише публічну адресу в `VITE_API_BASE_URL`. Під час завершення стенда зупиніть свої процеси в їхніх терміналах через `Ctrl+C`.

   ```powershell
   npm.cmd --prefix frontend run dev
   ```

## Ручна перевірка MetaMask

1. Додайте локальну мережу вручну. Назва — `Hardhat Local`, RPC URL — `http://127.0.0.1:8545`, Chain ID — `31337`, символ — `ETH`. [Поля мережі в документації MetaMask](https://support.metamask.io/networks-and-sidechains/managing-networks/verifying-custom-network-information/)
2. Відкрийте сайт, натисніть `Connect Wallet`, підтвердьте підключення й оберіть локальний тестовий гаманець. На іншій мережі має з’явитися `Wrong Network`. Натисніть `Switch Network` і підтвердьте перехід на додану мережу.
3. Натисніть `Sign In with Wallet`, відхиліть перший запит і перевірте повідомлення. Повторіть вхід та підпишіть повідомлення. У меню профілю перегляньте адресу й ролі від FastAPI. На типовому Hardhat-деплої тестовий акаунт №5 має роль `User`, а тестовий акаунт №3 — `User` і `Operator`. Для цієї перевірки використовуйте окремий тестовий профіль гаманця.
4. Змініть акаунт або мережу. Профіль сесії та Bearer очищаються. Після `Disconnect` або перезавантаження для захищеної сесії знову потрібен підпис. Роль `Owner` з’являється для гаманця зі збереженими зображеннями.
5. Під локальним тестовим гаманцем відкрийте `My Images → Upload Image`, виберіть PNG, JPEG чи WebP до 10 МіБ, введіть назву й натисніть `Prepare Upload`. Підтвердьте `registerImage` у MetaMask. Якщо API тимчасово недоступний після підтвердження транзакції, натисніть `Resume Upload → Retry Confirmation` у тому самому акаунті й розгортанні.
6. У картці відкрийте `Access`, укажіть ціну, увімкніть `Enable sale` і натисніть `Set Sale`. Перемкніться на другий тестовий гаманець та виконайте новий вхід. На сторінці зображення перевірте `Locked`, підтвердьте `Purchase Access` і дочекайтеся `Accessible`.
7. Натисніть `Download & Verify SHA-256` і перевірте `MATCH` та джерело видачі. Оберіть збережений файл і його копію зі зміненим байтом у `Verify Local File`. Поверніться до власника, відкличте доступ, перевірте відмову покупцеві. На сторінці `My Images` виконайте `Withdraw ETH`. У `Image Details → Access` перевірте `Suspend Image` і `Activate Image`.

## Ручна перевірка MetaMask на Compose

Відкрийте Hybrid Storage на `http://127.0.0.1:5190`. Swagger доступний на `http://127.0.0.1:8120/docs`. В окремому профілі браузера встановіть [офіційне розширення MetaMask](https://metamask.com/download), створіть новий локальний гаманець і додайте мережу **Hardhat Local** з RPC `http://127.0.0.1:8560`, chain ID **31337** та символом **ETH**. Використовуйте лише локальні тестові ETH. Адреси із чинного маніфесту можна отримати командою `docker compose --env-file .env.lab3-compose cp deploy:/deployment/local-deployment.json deployment-local.json`. Зберігайте копію поза Git.

| Початкова роль локального розгортання | Публічна адреса |
|---|---|
| Oracle / Operator | `0x90F79bf6EB2c4f870365E785982E1f101E93b906` |
| Власник seed-зображення | `0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65` |
| Покупець автоматичної перевірки | `0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc` |

Для ручного проходження створіть два власні тестові акаунти в MetaMask. Перший стане Owner після реєстрації зображення, другий виконуватиме дії User. Щоб додати Operator, допишіть його публічну адресу до наявних `OPERATOR_ADDRESSES` у конфігурації чинного Compose-проєкту. Для стандартного локального проєкту команда має такий вигляд.

```sh
docker compose -p hybrid-lab3 --env-file .env.lab3-compose up -d --wait --no-deps api
```

Підставте фактичні ім’я проєкту та env-файл. Команда оновлює лише API. Після його перестворення RAM-кеш починає роботу порожнім. Перевірте `/api/health`, повторіть вхід і перевірте роль Operator у профілі. Підписантом аудиту залишається вбудований локальний оракул.

Щоб поповнити нову адресу, виконайте локальну транзакцію з першого розблокованого тестового акаунта Hardhat. Замініть `ADDRESS` публічною адресою нового акаунта й повторіть для другого.

```sh
docker compose --env-file .env.lab3-compose exec -T hardhat node -e 'const rpc=async(method,params=[])=>{const r=await fetch("http://127.0.0.1:8545",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({jsonrpc:"2.0",id:1,method,params})});const j=await r.json();if(j.error)throw Error(j.error.message);return j.result};(async()=>{const to=process.argv[1];if(!/^0x[0-9a-f]{40}$/i.test(to)||await rpc("eth_chainId")!=="0x7a69")throw Error("Expected a public address and Hardhat Local");const [from]=await rpc("eth_accounts");console.log(await rpc("eth_sendTransaction",[{from,to,value:"0xde0b6b3a7640000"}]))})().catch(e=>{console.error(e.message);process.exitCode=1})' ADDRESS
```

1. Натисніть **Connect Wallet**, потім **Sign In with Wallet**. Перевірте активну адресу й роль User.
2. Відкрийте **Upload Image**, виберіть PNG або JPEG, підтвердьте реєстрацію в розширенні. Перевірте статус та своє зображення в **My Images**.
3. Встановіть ціну через **Set Sale**. Перемкніться на другий акаунт і повторно виконайте **Sign In with Wallet**.
4. Виконайте **Purchase Access**, погодьте транзакцію і натисніть **Download & Verify SHA-256**. Очікується **MATCH**.
5. Відхиліть один запит підпису в розширенні та перевірте повідомлення. Перемкніть розширення на іншу локальну тестову мережу або тимчасово задайте мережу з іншим chain ID, перевірте блокування дій без підтвердження будь-яких транзакцій, поверніться до **Hardhat Local** і натисніть **Disconnect**.

Ручне приймання `REQ-U1` завершено. Нортон підтвердив у реальному MetaMask на Microsoft Edge блокування дій при `Wrong Network`, очищення сесії після зміни акаунта й мережі, відхилення підпису входу та недоступність захищених дій після `Disconnect`. Знімки та незалежні перевірки транзакцій збережено з окремими позначками джерел. [Результати приймання](../docs/lab3/progress.md#закриття-ручного-приймання-metamask-2026-12-01)

Автоматичні браузерні тести використовують EIP-1193 адаптер і локальні тестові акаунти.

## Перевірки

```powershell
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build
node --test frontend/test/live-auth.test.js
node --test frontend/test/live-images.test.js
node --test frontend/test/live-ml.test.js
```

`live-auth` використовує локальний FastAPI на `8000` і Hardhat на `8545`. `live-images` вимагає окремого розгортання `localhost-frontend-lab3-10b` з мережею Hardhat `31337` на `8555`, Kubo на `5011`, FastAPI з тестовою БД на `8110` і Vite на `5180` з дозволеним CORS. Для Vite встановіть `VITE_API_BASE_URL=http://127.0.0.1:8110` і `VITE_LOCAL_RPC_URL=http://127.0.0.1:8555`, далі виконайте `npm.cmd --prefix frontend run dev -- --port 5180`. За замовчуванням драйвер запускає встановлений Edge у headless-режимі. Змінна `LAB3_BROWSER_EXECUTABLE` дозволяє вибрати інший локальний Chromium. Докази та знімки зберігаються в `runtime/frontend/lab3-10b/evidence/`.

Живі frontend-тести використовують EIP-1193-адаптер із підписами Hardhat. У браузерному `live-images` адаптер один раз імітує відхилення підпису й один раз перериває перший HTTP `confirm`. Повторний `confirm`, транзакції, видача файлу й перевірка цілісності використовують реальні сервіси. Вхід і транзакції через розширення MetaMask потребують ручної перевірки.

### Перевірка ML та Oracle

1. Використайте локальний Hardhat `31337` і увійдіть тестовим гаманцем оператора. У `ML Predictions → Run Forecast` виберіть `Live runtime` і вкажіть ID зареєстрованого зображення. Порожня дата означає поточну UTC-добу.
2. У збереженому прогнозі звірте UTC-межі, номінальне покриття, TEST PICP/MPIW та п’ять внесків TreeSHAP. Відкрийте `Image Details → Predictions` для тієї самої моделі й зображення. `Synthetic demo` працює для дати 5–11 жовтня 2026 UTC та зображень із наявним зіставленням історичного каталогу. Заповнення поля dataset ID саме по собі не створює такого зіставлення.
3. Для прогнозу `Not evaluated` виберіть `Run Cache Planner`. Він застосовується до режиму й дати в активному розгортанні та може виконати prefetch. Увімкніть `Include cold-start images`, якщо потрібно включити нові зображення. `Publish Audit` доступне після збереження рішення для точного прогнозу. Дочекайтеся `Confirmed on-chain` і звірте audit ID та хеш транзакції. Ad hoc використовується тільки для перевірки п’яти ознак.

`live-ml` використовує ізольований `localhost-frontend-lab3-10c` з Hardhat `8556`, Kubo `5012`, FastAPI `8111` та Vite `5181`. Підготуйте щонайменше два зображення в тестовій БД. У демонстраційній фікстурі `Demo Ocean` (`image_id=1`) зіставлений із `dataset_image_id=783`. Окремий негативний процес запускає FastAPI на `8112` і Vite на `5182` із порожнім `ML_ARTIFACTS_DIR`. Живий тест отримує фактичний HTTP `503`. Обидва URL API та RPC задаються в середовищі Vite. Докази й скриншоти збережено в `runtime/frontend/lab3-10c/evidence/`.

### Перевірка кешу, аудиту й сповіщень

- На `Cache Analytics` порівняйте телеметрію RAM і фактичні видачі з `Offline Simulation`. Експорт JSON/CSV завантажує байти з API. `Execute Prefetch Plan` показує рішення планувальника, результати перенесення, добовий бюджет і його використання. `Clear RAM Cache` потребує підтвердження.
- На `Blockchain Audit` відкрийте запис і виберіть `Verify IPFS Report SHA-256`. Для незалежної перевірки зміненої копії виберіть локальний звіт і натисніть `Verify Local Report`. Локальний файл залишається в браузері. Без FastAPI доступний прямий аудит через RPC у вкладці, яка вже отримала перевірене розгортання.
- Панель `Notifications` показує події поточного гаманця та оновлює лічильник після `Mark as read` або `Mark all as read`. Запити скасовуються, а панель очищується при зміні сеансу.

Для `node --test frontend/test/live-operations.test.js` запустіть окремі локальні Hardhat `8556` і Kubo `5012`. Розгорніть контракти через `npm --prefix contracts run deploy:local` із `ETHEREUM_RPC_URL=http://127.0.0.1:8556` і `LOCAL_DEPLOYMENT_OUTPUT`, що вказує на `runtime/frontend/lab3-10d/local-deployment.json`. За потреби задайте новий `LAB3_10D_DEPLOYMENT` з префіксом `localhost-frontend-lab3-10d` у всіх терміналах.

1. Запустіть у різних терміналах `.\.venv\Scripts\python.exe -B -m scripts.run_lab3_10d_fixture serve --port 8113` і ту саму команду з `--port 8114`. Другий процес використовує порожній каталог ML. Обидва використовують тестову PostgreSQL з `.env`.
2. В іншому терміналі виконайте `.\.venv\Scripts\python.exe -B -m scripts.run_lab3_10d_fixture seed`. Фікстура створює два зображення, зіставляє `Demo Ocean` із `dataset_image_id=783` та вмикає продаж.
3. Запустіть Vite на `5183` з `VITE_API_BASE_URL=http://127.0.0.1:8113` та на `5184` з `VITE_API_BASE_URL=http://127.0.0.1:8114`. Обидва використовують `VITE_LOCAL_RPC_URL=http://127.0.0.1:8556`.
4. Запустіть браузерний тест. Наприкінці він перевіряє PID слухача на `8113`, зупиняє лише цей тестовий FastAPI й читає аудит через RPC. Докази й знімки записуються в `runtime/frontend/lab3-10d/evidence/`.

### Попереднє наскрізне приймання LAB3-10R

Окремий локальний стенд використовує Hardhat `8557` (мережа `31337`), Kubo `5013`, FastAPI `8115` і Vite `5185`. Розгорніть свіжі контракти з `ETHEREUM_RPC_URL=http://127.0.0.1:8557` та `LOCAL_DEPLOYMENT_OUTPUT`, що вказує на `runtime/frontend/lab3-10r/local-deployment.json`. Налаштування `LAB3_10R_DEPLOYMENT` має збігатися для API і браузерного тесту. Команда `.\.venv\Scripts\python.exe -B -m scripts.run_lab3_10d_fixture serve --port 8115` підключає тестову БД. Для Vite задайте `VITE_API_BASE_URL=http://127.0.0.1:8115` і `VITE_LOCAL_RPC_URL=http://127.0.0.1:8557`.

`node --test frontend/test/live-acceptance.test.js` потребує порожнього розгортання. Він створює PNG у браузері та завантажує його через звичайний інтерфейс. Фікстура прив’язує створене зображення до історичного `dataset_image_id=783` лише в ізольованій БД для явно позначеного `synthetic_demo`. Метрика власника звіряється до й після видачі з RAM.

`node --test frontend/test/live-resilience.test.js` використовує аудит `1` з попереднього прогону. Запустіть за тією самою командою додаткові процеси `--port 8116` (недоступний PostgreSQL) та `--port 8117` (недоступний Kubo), а Vite на `5186` та `5187` спрямуйте на відповідні API. Браузер окремо блокує і відновлює власний доступ до RPC. Ці перевірки не змінюють основний стенд.

Для ручної перевірки відкрийте `http://127.0.0.1:5185` в окремому профілі з MetaMask. Додайте `Hardhat Local`, RPC `http://127.0.0.1:8557`, ID `31337`, символ `ETH`. Автоматичні сценарії використовують локальні рахунки Hardhat за індексами `4` (власник після реєстрації), `5` (покупець), `3` (оператор). Для власних тестових рахунків можна встановити баланс через локальний Hardhat, а оператора визначити конфігурацією `OPERATOR_ADDRESSES` ізольованого API. Ручне підтвердження MetaMask очікується.

### Одержувачі подій

| Подія | Контракт | Одержувач | Перевірка |
|---|---|---|---|
| `AccessPurchased` | `AccessPayment` | Покупець і власник | Браузер та індексатор |
| `AccessGranted` | `AccessPayment` | Гаманець, якому надано доступ | Індексатор |
| `AccessRevoked` | `AccessPayment` | Гаманець зі скасованим доступом | Браузер та індексатор |
| `SaleChanged` | `AccessPayment` | Власник за `ImageRegistry.ownerOf` | Браузер, restart, checkpoint, дедуплікація й ізоляція |
| `FundsWithdrawn` | `AccessPayment` | Власник | Індексатор, транзакція в браузері |
| `ImageStatusChanged` | `ImageRegistry` | Власник, який здійснив дію | Індексатор |
| `AuditPublished` | `CacheAuditRegistry` | Оператори | Браузер та індексатор |
| `ModelVersionRegistered` | `CacheAuditRegistry` | Оператори | Індексатор |
| `OracleReplaced` | `CacheAuditRegistry` | Оператори | Індексатор |
| `Paused`, `Unpaused` | Усі три контракти | Оператори | Індексатор |

Додавання `SaleChanged` зберігає наявні checkpoint. Події до поточного checkpoint автоматично не доставляються.
