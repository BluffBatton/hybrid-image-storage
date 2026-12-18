# Експерименти ЛР №4

Архітектура й код застосунку взяті з випуску ЛР №3 `a6115e059606c0396121a198369a7894895e3025`. Експериментальні вимірювачі живуть у цьому каталозі. Супровід протоколів і стан пілотів наведено в [методиці ЛР №4](../docs/lab4/methodology.md).

## Стенд

Робоча гілка `feature/lab4-experiments` має свій checkout. Compose-тег проєкту — `hybrid-lab4-experiments`. Порти loopback: API 8224, вебінтерфейс 5294, Hardhat 8664, централізований прототип 8225. Інші служби доступні у мережі проєкту. `stand/compose.yml` накладається на базовий Compose. Проєкт отримує власні томи, маніфест, окремі тестові гаманці й окремі ключі. ML-артефакти монтуються лише для читання.

Спільний CPU-набір контейнерів — `0,1,2,3`. Верхня межа суми hard memory caps конфігурації — 6 ГіБ, зі штатним runner і централізованим прототипом. Під час вимірювання deploy і seed завершені. Ця межа діє для зафіксованого набору контейнерів в одному екземплярі кожного сервісу. Docker Engine, WSL, процеси Windows і спостерігач `docker stats` працюють поза обліком цих caps. Окремий ресурсний режим потрібен для висновку про чотири фізичні ядра й 8 ГБ ЛР №1. Під час вимірювання виконуйте один workload у runner.

## Відтворення

Потрібні Git, Python 3.14 і Docker Desktop/Compose. Python-пакети вже є в API-образі ЛР №3. Експериментальний код не додає пакетів до production lock-файлів. Перед першим запуском відновіть 23 файли зі [замороженого випуску](https://github.com/BluffBatton/hybrid-image-storage/releases/tag/lab3-ml-lgbm-11-v1) штатним `scripts.lab3_artifacts unpack` або перенесіть їх за точним інвентарем `ml/frozen_package.json`. Для поточного worktree вони вже відновлені й верифіковані. Оригінальні ключі й конфігурація інших проєктів не потрібні.

```powershell
# Перший запуск в окремому worktree. Setup створює тільки новий env.
python -B experiments/stand/setup.py
$lab4 = @('--env-file','.env.lab4-experiments','-p','hybrid-lab4-experiments','-f','docker-compose.yml','-f','experiments/stand/compose.yml')
docker compose @lab4 --profile centralized up --build -d --wait --wait-timeout 240
docker compose @lab4 --profile centralized ps -a
.\experiments\stand\operate.ps1 -Action inventory -RunId my-inventory
```

Команда `up` повторно використовує чинний локальний ланцюг. Перезапуск Hardhat втрачає стан у пам’яті. API відхиляє попередній маніфест. Для відновлення спочатку звірте chain ID 31337, висоту 0, ідентифікатор проєкту і факт застарілого маніфесту. Зробіть копію попереднього публічного маніфесту й зафіксуйте ідентифікатор у checkpoint.

```powershell
docker compose @lab4 --profile centralized stop api frontend runner centralized
docker compose @lab4 run --no-deps --name hybrid-lab4-experiments-reinitialize-<unique> deploy node lab4-chain.mjs deploy reinitialize
docker compose @lab4 start api
docker compose @lab4 start seed
docker compose @lab4 --profile centralized start frontend runner centralized
```

Замініть `<unique>` на вільний суфікс. Дочекайтеся healthy API перед seed, а після seed перевірте його успішний код завершення. `reinitialize` перевіряє свіжий Hardhat, старий маніфест архівує до розгортання і працює зі штатним набором тестових гаманців ЛР №4. Новий deployment отримує окрему область записів у збережених PostgreSQL і cold storage. Старі контейнери, томи та результати лишаються. Для повтору використовуйте новий run ID.

### Короткі пілоти

Для нового виконання кожний `--run-id` має бути унікальний. Без параметра `--series` інструмент зберігає пілотний режим.

```powershell
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-chain latency
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-gas gas
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-flow flow
.\experiments\stand\operate.ps1 -Action load -RunId my-hot
.\experiments\stand\operate.ps1 -Action central -RunId my-sql
.\experiments\stand\operate.ps1 -Action load -Architecture centralized -RunId my-sql-hot
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-hash integrity
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-defence safety
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-ram capacity
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-path storage-paths
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-paired ml-paired
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-noise ml-robustness
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-learning ml-learning
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-seasonal cache-seasonal
docker compose @lab4 exec -T runner python -m experiments.run --run-id my-cache-control cache-live
.\experiments\stand\operate.ps1 -Action fault -Fault ipfs -RunId my-ipfs
docker compose @lab4 exec -T runner python -m experiments.analysis figures /results/my-figures /results/pilot/my-chain /results/pilot/my-gas
```

Для `-Action fault` дозволені значення `ipfs`, `postgres`, `oracle`. Сценарій фіксує стан до відмови, технічний статус і стан після відновлення. Він зупиняє лише відповідну службу цього Compose-проєкту або ставить на паузу лише його локальний реєстр аудиту. У `finally` відновлює складову. Повторний запуск обов’язковий після виправлення вимірювача. Не змінюйте оригінальні сценарії ЛР №3 для прискорення експерименту.

### Серії вимірювань

Після дозволу на LAB4-02 використайте `--series measurement --repeat N --seed S` перед підкомандою. Використайте новий `run-id` і незалежну фікстуру для кожної серії. Достатньо послідовного `exec` в єдиному обмеженому runner. НФВ-08 має 105 вимірюваних транзакцій підряд за серію з окремим підготовчим етапом. НФВ-05 має 20 контрольних випадків за повтор, НФВ-06 — 20 незалежних пар. П’ять повторів дають 100 негативних випадків та 100+100 хеш-звірок. Для E04 використовуйте рівні 10/20/50/100/150. Параметри НФВ-01 — `-Series measurement -Clients 20 -Mode ram -Warmup 30 -Seconds 120 -Minimum 1000`. Кожен успішний запит має містити повний payload і `X-Storage-Source: ram_cache`. Інші стани видно у сирих записах. Режим `mixed` виконує також каталог/ML/Oracle. Перед змішаною серією `-OracleFixtures` задає кількість окремих зображень і сім демонстраційних дат на кожне. Склад фіксується до вимірювань. Після вичерпання пулу прапор `oracle_unique_requested=false` дозволяє окремо виділити reuse.

## Результати

`runtime/lab4/pilot/<run-id>/` і `runtime/lab4/measurement/<run-id>/` мають окремі `manifest.json`, `samples.jsonl`, `samples.csv` та `outcome.json`. Маркування містить ID експерименту, запуск, повтор, seed, UTC, статус і помилку. Manifest фіксує параметри, базовий SHA, affinity, ліміт пам’яті й версії. Зовнішні спостереження Docker, окремі журнали відновлення та графіки записуються поруч. Маніфест належить кожному запуску, а незалежність повторів забезпечує протокол відновлення стану. `run.py` не перезаписує існуючий запуск.

`analysis.py` формує українські графіки з успішних запусків однієї серії. У звіті слід використовувати окремі файли відмов і невдалих пілотів. Для E15 команда `python -m experiments.analysis cost QUOTES.csv OUTPUT.csv` приймає `chain,utc,block,operation,gas_used,base_fee_wei,priority_fee_wei,l1_data_fee_wei,operator_fee_wei,eth_eur,source_url`. Read-only збір котирувань бере calldata та gasUsed зі штатних успішних локальних квитанцій. Він не потребує ключів, надсилає тільки JSON-RPC читання та фіксує блоки й джерело курсу. Для підсумку потрібні п’ять незалежних часових зрізів і окремі off-chain витрати. Зберігайте кожен ціновий зріз окремим CSV перед зведенням.

```powershell
docker compose @lab4 exec -T runner python -m experiments.cost_snapshot /results/my-quote.csv /results/pilot/my-chain /results/pilot/my-flow
docker compose @lab4 exec -T runner python -m experiments.analysis cost /results/my-quote.csv /results/my-cost.csv
```

Провайдери — публічні JSON-RPC Ethereum та OP Mainnet і публічний ETH/EUR spot. Для OP додаткові складові обчислює `GasPriceOracle` за локальним unsigned RLP-пакетом. Local gasUsed — апроксимація виконання для публічних мереж. [Ethereum JSON-RPC](https://ethereum.org/developers/docs/apis/json-rpc/) · [Optimism GasPriceOracle](https://github.com/ethereum-optimism/optimism/blob/develop/packages/contracts-bedrock/src/L2/GasPriceOracle.sol) · [Coinbase Spot](https://docs.cdp.coinbase.com/coinbase-app/track-apis/prices)

Пілотне навантаження й offline replay відповідають перевірці працездатності інструментів. Статистичні висновки та статус НФВ залежать від повних серій. Локальний Hardhat automining вимірює спостережувану квитанцію, а не підтвердження консенсусом або фіналізацію публічного Ethereum.

## Підсумкові вимірювання ЛР №4

Архітектуру, критерії приймання й висновки за E01–E15 описано в [результатах](../docs/lab4/results.md) та [протоколі повторів](../docs/lab4/protocol-freeze.md). Архів [lab4-measurements.zip](evidence/lab4-measurements.zip) містить сирі CSV/JSONL, маніфести, підсумкові таблиці, PNG/SVG і скрипти агрегування. SHA-256 архіву наведено у [файлі перевірки](evidence/lab4-measurements.sha256). Для E14 місцеві п’ять повторів є в серіях e09-path; опубліковані значення та посилання наведено в результатах. E02 містить два окремі набори для перерваного й повного вимірювання.

Для відтворення агрегації розпакуйте архів в окремий каталог. Після розпакування він має каталог runtime/lab4. Перевірте вкладені контрольні суми, а потім виконайте з кореня розпакованого архіву.

~~~powershell
python runtime/lab4/lab402-stats.py runtime/lab4 publication-check
python runtime/lab4/lab402-figures.py runtime/lab4/lab402-stats-final.json runtime/lab4/rebuilt-figures
~~~

Таблиці E02 та повні квитанції доступні в e02-sepolia-complete. Скрипт e02-complete-analysis.py можна повторно виконати в копії архіву зі свіжими вихідними шляхами: перед запуском перенесіть analysis.json, e02-receipts.csv, e02-windows.csv, e02-comparison.csv і e02-failures.jsonl до окремої папки. Для графіків установіть Matplotlib і NumPy у власному Python-середовищі. Г02 і графік розкиду E06 мають окремі побудовники, відповідно e02-complete-plot.py та [e06_refit_analysis.py](e06_refit_analysis.py). Г02 використовує збережені виміри E01/E02 з копії runtime/lab4, змонтованої до /results. Для побудовника E06 потрібні заморожений пакет ЛР №3 і відтворені моделі п’яти seed. Файли exp-артефактів joblib не потрібні для перегляду CSV і первинної агрегації. Відтворення повних навчань описано у параметрах і маніфестах seed 42–46 та реалізовано в [e06_refit.py](e06_refit.py). Оригінальні скрипти запуску стенду наведено вище.
