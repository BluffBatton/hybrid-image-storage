# Розгортання, верифікація та демонстрація в Ethereum Sepolia (`REQ-D2`, `REQ-D3`)

> Документ фіксує фактичні публічні результати реального розгортання, верифікації на Sepolia Etherscan, наповнення даними (`seed`), повного 17-крокового сценарію (`demo`) та аварійного сценарію (`pause → replaceOracle → unpause → restoreOracle`) у публічній тестовій мережі **Ethereum Sepolia (`chainId = 11155111`)**. Приватні ключі, AES-ключі, API-ключі та секретні RPC URL у документі відсутні.

## 1. Розгорнуті та верифіковані контракти

- **Мережа:** Ethereum Sepolia (`chainId = 11155111`)
- **Параметри компіляції:** `Solidity v0.8.38+commit.1835d247`, `evmVersion = cancun`, `optimizer = enabled (runs: 200)`, `buildProfile = default`, `@openzeppelin/contracts = 5.6.1`
- **Публічний маніфест розгортання:** `contracts/deployments/sepolia.json`

| Контракт | Адреса в Sepolia | Блок | Транзакція розгортання | `gasUsed` | Фактична комісія | Верифікація на Sepolia Etherscan |
|---|---|---:|---|---:|---:|---|
| `ImageRegistry` | `0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De` | `12233153` | [`0x0b1eb44b...63a93edd`](https://sepolia.etherscan.io/tx/0x0b1eb44be36ad3977fc9857b57a120d554a57418e0e0d9ab352cd96763a93edd) | `7 101 438` | `0.007101437993 ETH` | [Верифіковано (`#code`)](https://sepolia.etherscan.io/address/0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De#code) |
| `AccessPayment` | `0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5` | `12233154` | [`0x55981c84...e1c3c5251`](https://sepolia.etherscan.io/tx/0x55981c846ddb5fc01042bc138d8ae212e1c2b9118c7a2de5d7afdff41e3c5251) | `9 095 620` | `0.009095620000 ETH` | [Верифіковано (`#code`)](https://sepolia.etherscan.io/address/0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5#code) |
| `CacheAuditRegistry` | `0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88` | `12233155` | [`0x2500b1a9...93ee4798`](https://sepolia.etherscan.io/tx/0x2500b1a90b9c4e3e7044b40b5639cae8fd87df1d61955351bc7de03093ee4798) | `8 132 050` | `0.000172562150 ETH` | [Верифіковано (`#code`)](https://sepolia.etherscan.io/address/0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88#code) |

*(Підтверджено як `npm --prefix contracts run verify:sepolia`, так і Etherscan API v2 `getsourcecode`: у всіх трьох контрактах `Compiler = v0.8.38+commit.1835d247`, `OptimizationUsed = 1`, `Runs = 200`, `EVMVersion = cancun`.)*

## 2. Публічні тестові акаунти (EOA)

| Роль | Публична адреса (Sepolia) | Початковий баланс | Підсумковий баланс | Nonce |
|---|---|---:|---:|---:|
| **Owner / Deployer / Admin / Pauser** | [`0x97ef2AB0C68D957DEB13D4FAA9fF4BfF6D3CD2eF`](https://sepolia.etherscan.io/address/0x97ef2AB0C68D957DEB13D4FAA9fF4BfF6D3CD2eF) | `0.0500000000 ETH` | `0.0341303798 ETH` | `15` |
| **Buyer** | [`0xf7DBf073DD40D8851396F6CB1d2157Ab11819345`](https://sepolia.etherscan.io/address/0xf7DBf073DD40D8851396F6CB1d2157Ab11819345) | `0.0500000000 ETH` | `0.0495000000 ETH` | `1` |
| **Oracle** | [`0x0Bfc9f17a1FC4FB1164F003c16d321A1c3E6CA51`](https://sepolia.etherscan.io/address/0x0Bfc9f17a1FC4FB1164F003c16d321A1c3E6CA51) | `0.0500000000 ETH` | `0.0500000000 ETH` | `1` |

## 3. Результати наповнення даними (`seed_demo.py --network sepolia`)

Виконано на локальному ізольованому IPFS Kubo `0.43.1` (`127.0.0.1:5001`, Gateway вимкнено) із шифруванням AES-256-GCM та збереженням холодної копії:

- **`imageId = 3`** (синтетичний PNG, варіант 1):
  - `CID`: `bafkreica5wval7afn4sugxjougrzhuybabzum7hinrxatxtgfrhox2dk6y`
  - `SHA-256` оригіналу: `0x87e5181840fa3099c1e95ad99615426d41653f1432929ea2ae357c5302a8bb20`
  - Ціна доступу: `500 000 000 000 000 wei` (`0.0005 ETH`)
  - `registerImage`: [`0xad7f3f75...4eee4492`](https://sepolia.etherscan.io/tx/0xad7f3f75be3c9fc6ee5260f3349079f67cd54ba460d1034a35000f5f4eee4492) (`block 12233195`, `586 146 gas`)
  - `setSale`: [`0x868685f1...7fbd084c7`](https://sepolia.etherscan.io/tx/0x868685f13acd9aed1815ddeacfc060acd400be8e41aa3e7a8051e0e7fbd084c7) (`block 12233198`, `139 564 gas`)
- **`imageId = 4`** (синтетичний PNG, варіант 2):
  - `CID`: `bafkreia5svad6dcwdqbrrrkpg4c3jimpq53ffhn63pl6xk7asc5jrojzlu`
  - `SHA-256` оригіналу: `0x943bb42ad2c23d6ab8830603dd100e49a55d0e09853f463141f85c5fea10fcc9`
  - Ціна доступу: `1 000 000 000 000 000 wei` (`0.001 ETH`)
  - `registerImage`: [`0x707ce64c...f519ec8c`](https://sepolia.etherscan.io/tx/0x707ce64c7edb83a44caffb0ef2d47e219d5100a0a684bc2593465d13f519ec8c) (`block 12233201`, `586 146 gas`)
  - `setSale`: [`0x4eab541a...0ca86a020`](https://sepolia.etherscan.io/tx/0x4eab541af6d98bb2fc5921b869c99be94834548f08ed1b3954bcd3c0ca86a020) (`block 12233204`, `139 564 gas`)

*(Примітка щодо `imageId = 1` і `imageId = 2`: записи у блоках `12233175` та `12233185` залишилися від двох перших спроб seed до додавання очікування 2 підтверджень і read-only ретраїв `_call_read` у `backend/blockchain_client.py` для балансировника `publicnode.com`. Read-only перевірка підтвердила: обидва записи мають `status = Active`, `owner = Owner`, але продаж для них **вимкнено** (`sale.enabled = False`, `priceWei = 0`), доступ покупця відсутній (`hasAccess(buyer) = False`), а їхні ефемерні AES-ключі Sepolia не зберігалися в `runtime/keys/` — наявні файли `image_1.key`/`image_2.key` належать попередньому локальному прогону Hardhat. Очікування 2 підтверджень і короткі read-only ретраї суттєво знижують імовірність потрапити на відстаючу репліку публічного RPC, але **не гарантують** повної синхронізації всіх бекенд-реплік стороннього балансировника.)*

## 6. Порівняння витрат газу: локальна EVM (`cancun`) vs жива мережа Sepolia

Локальний benchmark (`docs/lab2/gas-analysis.md`) виконувався на локальній мережі Hardhat EVM (`evmVersion: cancun`), тоді як реальні транзакції в Ethereum Sepolia (блоки `12233153..12233229`) показали суттєво вищий `gasUsed` на операціях, що створюють новий стан (`CREATE` та запис нових storage-слотів), тоді як операції без виділення нового стану (`revokeAccess`, `unpause`, `withdraw`) мають близькі значення в обох середовищах. **Можливим поясненням** такої розбіжності є відмінності середовища виконання та актуального розкладу вартості операцій створення стану в поточній публічній мережі Sepolia порівняно з локальною моделлю Hardhat `cancun` (офіційна перевірка конкретної специфікації активації в Sepolia виходить за межі вимірювань ЛР №2, тому це фіксується саме як ймовірне пояснення):

| Операція | Hardhat local (`cancun`) | Ethereum Sepolia (живий запуск) | Спостережувана характеристика |
|---|---:|---:|---|
| Деплой 3 контрактів разом | `3 584 364` | `24 329 108` | Суттєво вищий `gasUsed` на операціях `CREATE` (ймовірна відмінність середовища/розкладу газу в Sepolia) |
| `registerImage` (нові слоти) | `145 146` | `586 146` | Суттєво вищий `gasUsed` при записі нових storage-слотів |
| `setSale` (новий слот) | `57 144` | `139 564` | Вищий `gasUsed` при записі нового слота `SaleTerms` |
| `buyAccess` (2 нові слоти) | `84 769` | `261 209` | Вищий `gasUsed` при записі `_access` і початкового `_balances` |
| `publishAudit` (1-й аудит) | `308 510` | `1 365 250` | Суттєво вищий `gasUsed` при записі 11 полів `AuditRecord` + індексів |
| `withdraw` (без нових слотів) | `34 977` | `42 622` | Близьке значення (обнулення існуючого слота + `call`) |
| `revokeAccess` (обнулення) | `30 037` | `29 150` | Майже ідентично (без виділення нового стану) |
| `unpause` (обнулення прапорця) | `25 166` | `24 933` | Майже ідентично (без виділення нового стану) |

Офіційна таблиця оптимізацій «до/після» та вартості в ETH/USD (`REQ-G1..G4`) базується на контрольованому локальному benchmark Hardhat (однакове середовище «до» і «після»), а реальні квитанції Sepolia наводяться окремо як фактичне підтвердження роботи в тестовій мережі.

## 4. Результати повного 17-крокового сценарію (`run_demo.py --network sepolia --include-incident-demo`)

1. **Перевірка мережі, контрактів і IPFS (Кроки 1–2):** `chainId = 11155111`, Kubo `0.43.1`, завантажено `imageId = 3` (`status = Active`).
2. **Первинна відмова в доступі (Крок 3):** `hasAccess(3, buyer) = False` → спробу отримання відхилено (`AccessDeniedError`, fail-closed).
3. **Читання ціни та купівля доступу (Кроки 4–5):** `enabled = True`, `price = 0.0005 ETH`; `buyAccess(3, deadline)` → [`0x35cf0b88...d3947389`](https://sepolia.etherscan.io/tx/0x35cf0b887c4a5d456fc48fc9f87e8e9c4324e4c294f7a82ff889ff62d3947389) (`block 12233208`, `261 209 gas`, `value = 0.0005 ETH`) → `hasAccess = True`.
4. **Отримання з IPFS, розшифрування AES-256-GCM та перевірка SHA-256 (Кроки 6–9):**
   - Оригінал (`117 B`, джерело `ipfs`): **PASS (MATCH)** — `0x87e5181840fa3099c1e95ad99615426d41653f1432929ea2ae357c5302a8bb20`.
   - Підмінена копія (змінено 1 біт у пам’яті, оригінал незмінний): **FAIL (MISMATCH)** — `0x4fd1d1bd1aa9a3f02067475ce83e8b8ca76e7b644bee3f7d25f0ac706fa74e07`.
5. **Публікація прогнозу Mock Oracle та верифікація звіту (Кроки 10–14):**
   - `auditId = 1`, `imageId = 3`, `modelVersion = mock-v1.0`, дата `2026-10-05` (`dataset_image_id = 783`), прогноз `204.29` (`predictedRequestsScaled = 20429`, `shouldCache = True`).
   - `inputDataHash`: `0xa02cbd5804780dcbc105031f279453660d257a3865731cd4f7daf143e89817bb` (**PASS / MATCH**).
   - `reportHash`: `0x0719b0d6839d211ebfdafbf9afa97b74bb1f1031c94c30a13ad9f1c7647e2250` (**PASS / MATCH**).
   - Підмінена копія звіту: **FAIL (MISMATCH)** — `0xac19cca2133a31ac203e981e4bb91366492312db25e1ef3a155bc06c872e7cbd`.
   - `reportURI`: `ipfs://bafkreiahdgynna45eepl7wx37gx2s63uxmpramojjqykcowz6hdwi7rcka`.
   - `publishAudit`: [`0xa9c41002...9866b528`](https://sepolia.etherscan.io/tx/0xa9c4100208a25cd077719fdd5b9921ec61d64bfc241fe05a2730fbda9866b528) (`block 12233211`, `1 365 250 gas`); усі 11 полів `AuditRecord` підтверджено (`publishedAt = 1795909656`).
6. **Виведення коштів, відкликання доступу та повторна відмова (Кроки 15–17):**
   - `withdraw(0.0005 ETH)`: [`0x0966083f...6ce62634`](https://sepolia.etherscan.io/tx/0x0966083f3e5e00db0c9d7a3b20c83cac15753afadba20681b0399a9d6ce62634) (`block 12233214`, `42 622 gas`, залишок у контракті `0 wei`).
   - `revokeAccess(3, buyer)`: [`0x6e8b9916...0faace4`](https://sepolia.etherscan.io/tx/0x6e8b99169e60118f4d65f768edd5b0eb6baeff0443e5f5c2072e6ef4d0faace4) (`block 12233217`, `29 150 gas`, `hasAccess = False`).
   - Повторна спроба отримання файлу покупцем відхилена (`AccessDeniedError`).
7. **Аварійний сценарій (`CacheAuditRegistry`):**
   - `pause()`: [`0x3f9c91ce...934a37b`](https://sepolia.etherscan.io/tx/0x3f9c91cea448c1e9a669ca87820532f18bd8de96e1e94f1c317f9c9fa934a37b) (`block 12233220`, `129 106 gas`).
   - `replaceOracle(buyer)`: [`0xa84b3163...59a389ca`](https://sepolia.etherscan.io/tx/0xa84b316321a6bfb4f699e1833688e83c3d46231c82a334fd1b14de9a59a389ca) (`block 12233223`, `148 248 gas`; старий оракул втратив `ORACLE_ROLE`).
   - `unpause()`: [`0x5e5f7785...cbca5fa8`](https://sepolia.etherscan.io/tx/0x5e5f7785de4184e9b4f8e971c5813e32361d00f573e250c222ac8666cbca5fa8) (`block 12233226`, `24 933 gas`).
   - `replaceOracle(originalOracle)`: [`0x9ea4e611...9cef5b8`](https://sepolia.etherscan.io/tx/0x9ea4e61116a8743d83b127581fda2957c496f0442bc31b28265f3ffdb9cef5b8) (`block 12233229`, `148 236 gas`).
   - **Підтверджений фінальний стан:** усі 3 контракти `paused = False`, `activeOracle = 0x0Bfc9f17a1FC4FB1164F003c16d321A1c3E6CA51` (`ORACLE_ROLE = True`), у `Buyer` `ORACLE_ROLE = False`.

## 5. Зведений реєстр транзакцій та витрат у Sepolia

| Блок | Акаунт | Операція | `gasUsed` | `effectiveGasPrice` | Комісія мережі | `value` | Посилання на Etherscan |
|---:|---|---|---:|---:|---:|---:|---|
| `12233153` | Owner | `deploy ImageRegistry` | `7 101 438` | `1.000000 Gwei` | `0.007101437993 ETH` | `0` | [`0x0b1eb44b...`](https://sepolia.etherscan.io/tx/0x0b1eb44be36ad3977fc9857b57a120d554a57418e0e0d9ab352cd96763a93edd) |
| `12233154` | Owner | `deploy AccessPayment` | `9 095 620` | `1.000000 Gwei` | `0.009095620000 ETH` | `0` | [`0x55981c84...`](https://sepolia.etherscan.io/tx/0x55981c846ddb5fc01042bc138d8ae212e1c2b9118c7a2de5d7afdff41e3c5251) |
| `12233155` | Owner | `deploy CacheAuditRegistry` | `8 132 050` | `0.021220 Gwei` | `0.000172562150 ETH` | `0` | [`0x2500b1a9...`](https://sepolia.etherscan.io/tx/0x2500b1a90b9c4e3e7044b40b5639cae8fd87df1d61955351bc7de03093ee4798) |
| `12233175` | Owner | `registerImage` *(спроба #1)* | `586 146` | `16 wei` | `0.000000000009 ETH` | `0` | [`0xe07ef589...`](https://sepolia.etherscan.io/tx/0xe07ef5898979e7f78ca894fc650af093cf3d631ea857910da2a30ecdc4561c7f) |
| `12233185` | Owner | `registerImage` *(спроба #2)* | `586 146` | `16 wei` | `0.000000000009 ETH` | `0` | [`0x1504f5a6...`](https://sepolia.etherscan.io/tx/0x1504f5a6196251966fbaf96e1a4387d306258f803401cc341139c0b10cd5efbc) |
| `12233195` | Owner | `registerImage` (`imageId=3`) | `586 146` | `17 wei` | `0.000000000010 ETH` | `0` | [`0xad7f3f75...`](https://sepolia.etherscan.io/tx/0xad7f3f75be3c9fc6ee5260f3349079f67cd54ba460d1034a35000f5f4eee4492) |
| `12233198` | Owner | `setSale` (`imageId=3`) | `139 564` | `16 wei` | `0.000000000002 ETH` | `0` | [`0x868685f1...`](https://sepolia.etherscan.io/tx/0x868685f13acd9aed1815ddeacfc060acd400be8e41aa3e7a8051e0e7fbd084c7) |
| `12233201` | Owner | `registerImage` (`imageId=4`) | `586 146` | `17 wei` | `0.000000000010 ETH` | `0` | [`0x707ce64c...`](https://sepolia.etherscan.io/tx/0x707ce64c7edb83a44caffb0ef2d47e219d5100a0a684bc2593465d13f519ec8c) |
| `12233204` | Owner | `setSale` (`imageId=4`) | `139 564` | `16 wei` | `0.000000000002 ETH` | `0` | [`0x4eab541a...`](https://sepolia.etherscan.io/tx/0x4eab541af6d98bb2fc5921b869c99be94834548f08ed1b3954bcd3c0ca86a020) |
| `12233208` | Buyer | `buyAccess` (`imageId=3`) | `261 209` | `16 wei` | `0.000000000004 ETH` | `0.0005 ETH` | [`0x35cf0b88...`](https://sepolia.etherscan.io/tx/0x35cf0b887c4a5d456fc48fc9f87e8e9c4324e4c294f7a82ff889ff62d3947389) |
| `12233211` | Oracle | `publishAudit` (`auditId=1`) | `1 365 250` | `16 wei` | `0.000000000022 ETH` | `0` | [`0xa9c41002...`](https://sepolia.etherscan.io/tx/0xa9c4100208a25cd077719fdd5b9921ec61d64bfc241fe05a2730fbda9866b528) |
| `12233214` | Owner | `withdraw` (`0.0005 ETH`) | `42 622` | `16 wei` | `0.000000000001 ETH` | `0` | [`0x0966083f...`](https://sepolia.etherscan.io/tx/0x0966083f3e5e00db0c9d7a3b20c83cac15753afadba20681b0399a9d6ce62634) |
| `12233217` | Owner | `revokeAccess` (`imageId=3`) | `29 150` | `16 wei` | `<0.000000000001 ETH` | `0` | [`0x6e8b9916...`](https://sepolia.etherscan.io/tx/0x6e8b99169e60118f4d65f768edd5b0eb6baeff0443e5f5c2072e6ef4d0faace4) |
| `12233220` | Owner | `pause` (`CacheAuditRegistry`) | `129 106` | `16 wei` | `0.000000000002 ETH` | `0` | [`0x3f9c91ce...`](https://sepolia.etherscan.io/tx/0x3f9c91cea448c1e9a669ca87820532f18bd8de96e1e94f1c317f9c9fa934a37b) |
| `12233223` | Owner | `replaceOracle` (`→ buyer`) | `148 248` | `16 wei` | `0.000000000002 ETH` | `0` | [`0xa84b3163...`](https://sepolia.etherscan.io/tx/0xa84b316321a6bfb4f699e1833688e83c3d46231c82a334fd1b14de9a59a389ca) |
| `12233226` | Owner | `unpause` (`CacheAuditRegistry`) | `24 933` | `16 wei` | `<0.000000000001 ETH` | `0` | [`0x5e5f7785...`](https://sepolia.etherscan.io/tx/0x5e5f7785de4184e9b4f8e971c5813e32361d00f573e250c222ac8666cbca5fa8) |
| `12233229` | Owner | `replaceOracle` (`→ original`) | `148 236` | `16 wei` | `0.000000000002 ETH` | `0` | [`0x9ea4e611...`](https://sepolia.etherscan.io/tx/0x9ea4e61116a8743d83b127581fda2957c496f0442bc31b28265f3ffdb9cef5b8) |
| **Разом** | — | **17 транзакцій (`status=1`)** | **`29 101 574`** | — | **`0.016369620221 ETH`** | **`0.0005 ETH`** | *(оплата `0.0005 ETH` виведена власником через `withdraw`)* |

> **Примітка для оформлення звіту (`REQ-R3`):** наведені вище посилання на Sepolia Etherscan (`#code` для верифікованих контрактів та `/tx/...` для транзакцій) призначені для зняття обов’язкових скріншотів у браузері; текстовий журнал скріншотів не замінює.
