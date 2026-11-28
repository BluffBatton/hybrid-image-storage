# Позаланцюгове сховище та інтеграція з блокчейном (`backend/`)

> Поточний стан (ЛР №2): реалізовано мінімальні Python-модулі шифрування AES-256-GCM, перевірки цілісності SHA-256, клієнта IPFS Kubo, локального холодного сховища, інтеграції з `ImageRegistry`/`AccessPayment` через `web3.py`, демонстраційний CLI-скрипт та тести `pytest`. Повноцінний FastAPI-сервер, автентифікація підписом гаманця, PostgreSQL і RAM-кеш заплановано для ЛР №3–4.

## 1. Структура модулів

| Файл | Призначення |
|---|---|
| `backend/crypto_storage.py` | AES-256-GCM (`cryptography`), SHA-256 (`hashlib`), шлях-безпечне локальне холодне сховище й сховище ключів, генерація синтетичного тестового PNG |
| `backend/ipfs_client.py` | Мінімальний клієнт Kubo HTTP RPC API (`httpx`, `127.0.0.1:5001/api/v0`): `version`, `add?pin=true`, `pin/ls`, `cat` |
| `backend/blockchain_client.py` | Взаємодія з `ImageRegistry`, `AccessPayment` і `CacheAuditRegistry` (`web3.py`), читання ABI з артефактів Hardhat (`contracts/artifacts/`), декодування custom errors, підтримка локального EIP-1559 підпису транзакцій (`send_raw_transaction`) та мережевих маніфестів (`localhost` / `sepolia`) |
| `backend/image_flow.py` | Функції сценаріїв завантаження (`upload_and_register_image`) та отримання з перевіркою прав і цілісності (`retrieve_and_verify_image`) |
| `backend/demo_storage_flow.py` | Демонстраційний CLI-сценарій сховища (справжній vs підмінений файл, AES-GCM, fallback на холодне сховище, пауза/відкликання) |
| `scripts/seed_demo.py` | Єдиний скрипт наповнення демо-даними (2 синтетичні PNG → IPFS + cold + `ImageRegistry` + `setSale`) для `localhost` і `sepolia` |
| `scripts/run_demo.py` | Єдиний 17-кроковий наскрізний демонстраційний сценарій системи (+ опційний `--include-incident-demo`) для `localhost` і `sepolia` |
| `backend/tests/test_storage_unit.py` | Модульні тести `pytest` (12 тестів, без зовнішніх сервісів) |
| `backend/tests/test_storage_integration.py` | Інтеграційні тести `pytest` сховища й доступу із реальним Kubo та локальним вузлом Hardhat (2 тести) |
| `backend/tests/test_e2e_integration.py` | Повний 19-кроковий наскрізний сценарій системи та матриця негативних інтеграційних перевірок із живими Kubo та Hardhat (2 тести) |
| `backend/tests/test_deployment_and_signing.py` | Тести вибору мережі/маніфестів, захистів Sepolia (блокування ключів Hardhat, fail-closed без ключа) та живої локальної EIP-1559 підписи (8 тестів) |

## 2. Формат зашифрованого об’єкта

Файл шифрується **один раз** (однакові зашифровані байти зберігаються в IPFS Kubo і в локальному холодному сховищі):

- `[0:4]` — `MAGIC = b"HIMG"` (4 байти);
- `[4:5]` — `FORMAT_VERSION = 0x01` (1 байт);
- `[5:17]` — унікальний випадковий 96-бітний `nonce` (12 байтів, `os.urandom(12)`);
- `[17:]` — шифротекст AES-256-GCM + 16-байтний тег автентифікації (AAD = `MAGIC || FORMAT_VERSION`).

Для кожного зображення генерується окремий випадковий 256-бітний ключ (`os.urandom(32)`). SHA-256 обчислюється за оригінальними байтами **до шифрування** і записується в `ImageRegistry.originalHash`.

## 3. Локальне середовище та запуск

### Python (`.venv`)

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lab2.txt
```

### Нативний IPFS Kubo `0.43.1` (ізольований репозиторій `runtime/ipfs`)

```powershell
$env:IPFS_PATH = (Resolve-Path .\runtime\ipfs).Path
.\runtime\tools\kubo\ipfs.exe daemon
```

RPC API слухає лише `127.0.0.1:5001`; HTTP-шлюз (`Addresses.Gateway`) вимкнено (`""`), оскільки клієнт використовує виключно локальний RPC API, а порт `8080` на локальній Windows-машині може бути зарезервований системою. У зовнішню мережу порти не публікуються.

### Локальна мережа Hardhat та розгортання контрактів

В окремому терміналі:

```powershell
npm --prefix contracts run node
```

Після запуску вузла розгорніть усі три контракти (зберігає адреси й `chainId` у `runtime/local-deployment.json`):

```powershell
npm --prefix contracts run deploy:local
```

### Демонстраційний сценарій та тести

```powershell
# Єдине наповнення демо-даними та повний 17-кроковий сценарій (localhost або sepolia)
.\.venv\Scripts\python.exe scripts/seed_demo.py --network localhost
.\.venv\Scripts\python.exe scripts/run_demo.py --network localhost --include-incident-demo

# Окрема демонстрація сховища (fallback на холодне сховище, AES-GCM, SHA-256)
.\.venv\Scripts\python.exe -m backend.demo_storage_flow

# Усі 32 Python-тести (модульні + EIP-1559 підпис + живі інтеграційні)
.\.venv\Scripts\python.exe -m pytest backend/tests oracle/tests -v
```

## 4. Розташування локальних даних і обмеження прототипу

- Локальний репозиторій Kubo, бінарник `ipfs.exe`, `runtime/local-deployment.json`, холодні копії (`runtime/cold/`) і ключі шифрування (`runtime/keys/`) зберігаються в `runtime/` і виключені з Git (`.gitignore`).
- **Обмеження навчального прототипу ЛР №2:** ключі зберігаються у локальному каталозі без KMS/HSM; демонстраційний CLI використовує контрольовані тестові акаунти Hardhat і не реалізує серверну автентифікацію через підпис гаманця (заплановано для ЛР №3–4).
