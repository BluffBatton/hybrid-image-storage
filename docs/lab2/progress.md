# Журнал розробки ЛР №2 (`progress.md`)

> Журнал фіксує лише фактичний стан репозиторію та реально виконані перевірки. Заплановані компоненти не позначаються як реалізовані.

## Поточний стан

Усю технічну частину ЛР №2 повністю реалізовано, перевірено локально, підтверджено hosted **GitHub Actions CI** (`OPT-6`), **розгорнуто та верифіковано в публічній тестовій мережі Ethereum Sepolia (`chainId = 11155111`)**, а також підтверджено проходженням `seed`, повного 17-крокового `demo` й аварійного сценарію (`REQ-D1..REQ-D3` виконано технічно). Залишилося оформлення фінального університетського звіту, оновлення UML-діаграм і зняття 5 обов’язкових скріншотів (`REQ-R1..REQ-R3`).

## Виконані задачі

- [x] Узгоджено технічну специфікацію (`docs/lab2/specification.md`), таблицю змін відносно ЛР №1 (`docs/lab2/changes-from-lab1.md`), тест-план (`docs/lab2/test-plan.md`) і підтверджено цілісність синтетичного датасету ЛР №1 (`generate_data.py --check` → `"checks": "OK"`).
- [x] Реалізовано три production-контракти (`ImageRegistry`, `AccessPayment`, `CacheAuditRegistry`) і мінімальний інтерфейс `IImageRegistry`, позаланцюгове сховище (`backend/`: IPFS Kubo `0.43.1`, AES-256-GCM, SHA-256, холодна копія, клієнт `web3.py`) та Python Mock Oracle (`oracle/mock_oracle.py`).
- [x] Пройдено **58 тестів Hardhat/Mocha** (включно з `INT-01..INT-05`), **32 Python-тести** (`pytest`, включно з 19-кроковим E2E й живим локальним EIP-1559 підписом), досягнуто **Line Coverage `100.00%`** і **Branch Coverage `100.00%`** (`REQ-T1`, `REQ-T2`).
- [x] Виконано статичний аналіз **Slither `0.11.6`** (`0 High/Critical`, `0` підтверджених вразливостей; 4 розібраних базових зауваження) та оформлено контрольний список 6 класів вразливостей (`REQ-T3`, `REQ-T4`, `docs/lab2/security-analysis.md`).
- [x] Проведено газовий benchmark (`baseline.json` незмінний), реалізовано 3 газові оптимізації (розгортання `−208 312 gas / −5.49%`, головний сценарій `−3 668 gas / −0.55%`), згенеровано SVG-діаграму й розрахунок вартості в ETH/USD (`REQ-G1..REQ-G4`, `docs/lab2/gas-analysis.md`).
- [x] Виконано **`OPT-1`**: 8 fuzz-тестів (`16 000` ітерацій на 2 seed) та 4 системні stateful-інваріанти `INV-01..INV-04` (`512` runs / `32 768` викликів, `0` revert, `fail_on_revert = true`), звіт у `docs/lab2/fuzz-analysis.md`.
- [x] Виконано **`OPT-6`**: реалізовано `.github/workflows/ci.yml` і підтверджено реальними hosted-запусками GitHub Actions у гілці `feature/lab2-blockchain` (runs `#46173695800`, `#46175103402`, `#46201588169`: усі 5/5 jobs `success`, 4 артефакти CI).
- [x] Виконано розгортання, верифікацію та повну демонстрацію в **Ethereum Sepolia (`chainId = 11155111`)** (`REQ-D1..REQ-D3` технічно):
  - `ImageRegistry`: `0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De` (верифіковано на Sepolia Etherscan);
  - `AccessPayment`: `0xD590989c767d0E0a72EFD822Dd6C05cB3Dd3fcc5` (верифіковано на Sepolia Etherscan);
  - `CacheAuditRegistry`: `0x85B26edFEE87AdBBF9b73623D31df04c6dd01E88` (верифіковано на Sepolia Etherscan);
  - виконано `seed_demo.py --network sepolia`, 17-кроковий `run_demo.py --network sepolia --include-incident-demo` (включно з `publishAudit` `auditId=1` та `pause → replaceOracle → unpause → restoreOracle`), збережено маніфест `contracts/deployments/sepolia.json` і протокол `docs/lab2/sepolia-deployment.md`.

- [x] Підготовлено технічні матеріали для фінального звіту ЛР №2: дві оновлені UML-діаграми (`docs/lab2/diagrams/01_contract_classes_lab2.*` і `02_image_states_lab2.*` у форматах `.mmd`, `.svg`, `.png`), зведений довідник таблиць, інструкцію отримання 5 обов’язкових скріншотів і структуру звіту (`docs/lab2/report-materials.md`), а також аналіз залишкових обмежень Sepolia (`imageId=1, 2`, розбіжність газу local vs Sepolia, особливості балансировника RPC) у `docs/lab2/sepolia-deployment.md`.

## Залишилися задачі (ЛР №2)

- [ ] Зняти 5 обов’язкових скріншотів за інструкцією `docs/lab2/report-materials.md` §5 та оформити фінальний університетський DOCX-звіт ЛР №2 (`REQ-R1..REQ-R3`).

## Ключові архітектурні рішення

- **Чіткий поділ відповідальності контрактів:** `ImageRegistry` (реєстрація, метадані, автомат станів), `AccessPayment` (продаж, дозволи, оплата, pull-виведення коштів, залежність через мінімальний `IImageRegistry`), `CacheAuditRegistry` (публікація результатів оракула, версії моделей, атомарна `replaceOracle`).
- **Єдиний скрипт розгортання (`contracts/scripts/deploy.ts`):** підтримує лише `localhost` (`31337` → `runtime/local-deployment.json`) і `sepolia` (`11155111` → `contracts/deployments/sepolia.json`), блокує Mainnet і стандартні ключі Hardhat у Sepolia, відмовляється перезаписувати існуючий маніфест Sepolia без `CONFIRM_OVERWRITE=true`, зберігає виключно публічні метадані без секретів.
- **Локальний EIP-1559 підпис (`backend/blockchain_client.py`):** на Sepolia приватні ключі зчитуються лише з локального `.env`/середовища (`signer_keys` із `repr=False`), перевіряється відповідність адреси маніфесту, формуються EIP-1559 транзакції (`type=2`), відправка через `send_raw_transaction` без сліпих повторів, fail-closed за відсутності ключа.
- **Мінімалізм залежностей:** завантаження `.env` реалізовано стандартними засобами Node.js і Python; `verify:sepolia` запускається напряму на Node `24.x` (`node scripts/verify-sepolia.ts`) без додаткових пакетів.

## Результати фактично проведених перевірок

| Перевірка | Дата | Фактичний результат |
|---|---|---|
| `npm --prefix contracts run deploy:local` (живий Hardhat `31337`) | 2026-11-28 | **PASS:** `ImageRegistry` (`1 048 188 gas`), `AccessPayment` (`1 326 430 gas`), `CacheAuditRegistry` (`1 209 746 gas`); збережено `runtime/local-deployment.json`. |
| `scripts/seed_demo.py --network localhost` + повтор без `--force` | 2026-11-28 | **PASS:** зареєстровано 2 синтетичні PNG (`imageId=1` `0.05 ETH`, `imageId=2` `0.1 ETH`), повторний запуск без `--force` заблоковано (`exit=1`). |
| `scripts/run_demo.py --network localhost --include-incident-demo` | 2026-11-28 | **PASS:** усі 17 кроків + інцидентний сценарій (`pause → replaceOracle → unpause → restoreOracle`) успішно пройдено на живих Hardhat Network і Kubo `0.43.1`. |
| `python -m pytest backend/tests oracle/tests -v` | 2026-11-28 | **PASS:** **32 passed, 0 failed, 0 skipped**, включно з живим тестом локального EIP-1559 підпису (`type=2`). |
| `generate_data.py --check`, `tsc --noEmit`, `compile`, `npm run test` | 2026-11-28 | **PASS:** датасет `"checks": "OK"`, `0` помилок TS, **58/58 Mocha-тестів**. |
| Hardhat + Foundry coverage, fuzz, invariants, Slither + CI gates | 2026-11-28 | **PASS:** Hardhat Line `100.00%` (`190/190`), Foundry Line `100.00%` (`201/201`) + Branch `100.00%` (`37/37`), Foundry `8` branch + `8` fuzz + `4` invariants (`0` reverts, `fail_on_revert = true`), Slither `4` розібраних базових зауваження (`0 High`, `0` нових). |
| `node scripts/verify-sepolia.ts` (без маніфесту Sepolia) | 2026-11-28 | **PASS (очікуваний захист):** коректно запускається на Node `24.16.0` і повідомляє про відсутність `contracts/deployments/sepolia.json`. |
| Hosted GitHub Actions CI (`feature/lab2-blockchain`, коміт `8d8e1045c3cdb03078cab9aa247b226bb11b9748`, run `#46173695800`) | 2026-11-28 | **PASS:** усі 5/5 jobs `success` (`dataset`, `contracts-hardhat`, `contracts-foundry`, `security-slither`, `python-integration`); Line `100.00%`, Branch `100.00%`, Slither gate `PASS`, 4 артефакти CI. |
| Реальне розгортання, верифікація, `seed`, 17-кроковий `demo` та аварійний сценарій у Ethereum Sepolia (`chainId=11155111`) | 2026-11-29 | **PASS:** 3/3 контракти розгорнуто й верифіковано на Sepolia Etherscan (`#code`), 17/17 транзакцій `status=1`, `auditId=1`, фінальний стан: контракти не на паузі, початкового оракула відновлено; деталі в `docs/lab2/sepolia-deployment.md`. |
