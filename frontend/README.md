# Hybrid Storage — основа браузерного інтерфейсу

`LAB3-10A` охоплює оболонку, маршрути, стан сервісів і вхід підписом гаманця. `Overview` читає реальний стан FastAPI та публічні адреси активного розгортання. `Image Library`, `My Images`, `Image Details`, `ML Predictions`, `Cache Analytics`, `Blockchain Audit` і `Model Comparison` мають навігаційні заглушки з описом майбутнього вмісту. Місце для сповіщень зарезервовано в хедері.

## Структура

- `index.html`, `src/main.js` та `src/styles.css` — оболонка, керування подіями й дизайн-токени. Темна тема, англомовний UI, Inter, JetBrains Mono й Lucide. Ширина сайдбару 240 px, висота хедера 56 px на десктопі.
- `src/router.js`, `src/pages/` та `src/ui.js` — hash-маршрути, окремі подання та спільні компоненти.
- `src/config.js`, `src/api.js` і `src/health.js` — публічна конфігурація, `fetch` та послідовне опитування стану кожні 20 с після завершення попереднього запиту.
- `src/wallet.js`, `src/deployment.js` і `src/session.js` — `ethers.BrowserProvider`, публічний контекст розгортання, EIP-191 і Bearer у пам’яті. Адреси надходять із `/api/health`. Для Sepolia вони звіряються з опублікованим маніфестом. ABI використовуються з артефактів Hardhat.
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

## Перевірки

```powershell
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build
node --test frontend/test/live-auth.test.js
```

Остання команда потребує запущених локальних FastAPI, Hardhat і Kubo. Перевірку EIP-191 та CORS виконано через тестовий EIP-1193-адаптер із реальними підписами локального Hardhat. Вхід через розширення MetaMask очікує ручної перевірки. Інтерфейс відкрито в браузері на ширинах 1280 і 1024 px. Сім пунктів навігації та прямий маршрут деталей валідовано тестами. У браузері також перевірено Back/Forward, прямий маршрут із максимальним `uint256`, стан без гаманця, шість живих станів сервісів і повідомлення про недоступність після зупинки API. Знімок 1280 × 840 збережено в `runtime/frontend/lab3-10a-overview.jpg`.
