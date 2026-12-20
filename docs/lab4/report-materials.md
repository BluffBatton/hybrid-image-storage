# Матеріали для підсумкового звіту

Операційна архітектура розділяє верифіковані права і хеші в EVM від шифрованих файлів у Kubo, холодних копій і RAM. ML-прогноз керує попереднім кешуванням, Oracle публікує хеш стану й версію моделі. Цілісність файлу встановлюють відносно хешу ImageRegistry.

На фіксованій TEST-вибірці LightGBM зменшив MAE на 30.69%, а контрольований кеш дав 1.343% зниження середнього часу при порозі 15%. Підтверджена точність прогнозу залишає відкритим вибір політики попереднього кешування, оскільки hit rate, prefetch і затримки джерел визначають користь спільно.

Перевага блокчейн-підходу залежить від потреби в незалежному аудиті, публічному розмежуванні прав та реальному розрахунку. Для сценарію одного оператора централізований варіант зменшує кількість компонентів і усуває витрати на on-chain публікації. За наявності кількох сторін без спільного адміністратора додаткові витрати EVM мають обґрунтування через зовнішню перевірку історії. Дані затримок, пропускної здатності й комісій наведено у підсумкових таблицях.

## Дев’ять критеріїв E10

| Критерій | EVM | PostgreSQL | Підстава |
|---|---|---|---|
| Затримка | 2071.37 [2021.39–2331.17] мс | 614.02 [592.48–808.91] мс | Однакові кроки й межі, Г11. |
| Пропускна здатність | 12.27 [9.57–12.95] зап/с | 53.50 [48.32–53.84] зап/с | Ті самі PNG, 20 клієнтів, Г12. |
| Вартість | L1/OP мережеві комісії + off-chain | Спільний off-chain бюджет, без мережевих транзакцій | Фіксована місячна суміш і правила E15. |
| Ресурси | CPU 129.0 [128.7–141.5]% одного логічного CPU; RAM 298.6 [240.1–303.3] МіБ | CPU 47.6 [47.2–49.2]% одного логічного CPU; RAM 246.4 [241.9–250.8] МіБ | Медіана медіан ресурсних знімків у парних вікнах. Для всіх спільних і додаткових сервісів є окремі ряди. |
| Контроль доступу | On-chain hasAccess перед видачею | Політика дозволу в PostgreSQL | Обидві схеми повернули 403 після відкликання в прийнятих парних сценаріях. |
| Перевірність історії | Зовнішній читач може перевірити блок, хеш і квитанцію | Аудит зберігається в домені оператора БД | SHA-256 перевіряє байти відносно еталона. Зовнішній якір залишається різним. |
| Непомітні зміни | Потрібно змінити відповідний підтверджений еталон або довіру до мережі | Адміністратор може змінити запис разом з еталоном | Архітектурний аналіз межі довіри. Локальний Hardhat працює у довіреному тестовому процесі. |
| Супровід | Додаткові мережі, RPC, ключі, receipt, повтори Oracle | Менше зовнішніх залежностей та немає гаманця | Кількість і роль залежностей підтверджуються конфігурацією стенда. |
| Відмовостійкість | Перевірено cold fallback, паузу Oracle і недоступність PG | Спільні PG/Kubo і cold, централізований облік | E13 вимірює тільки EVM. Для прототипу цей рядок архітектурний. |


## Межі висновків

| Межа | Доказ | Вплив |
|---|---|---|
| Hardhat automining | 525 локальних підтверджень; перезапуск повернув height 0. | Час не переноситься на Sepolia, доступність прав після рестарту локальної мережі обмежена. |
| Профіль ресурсів | CPU 0–3 спільні, ліміти контейнерів — 6 ГіБ, одна машина й один API worker. | Пороги застосовуються до виміряного профілю. Вплив фонового навантаження не виділено. |
| Синтетичний попит | 14 діб TEST і п’ять сезонних трас одного генератора. | Інші каталоги та режими доступу можуть змінити точність і hit rate. |
| Відсутність цільової економії кешу | LightGBM 1.343% за цілі 15%. | Ефект основної симуляції та малого живого контролю не поширюється на інші розміри й RTT. |
| Окремі вимірювачі фаз | AES-GCM, I/O Kubo, валідація разом у фазі upload_prepare. | Окремі часові частки криптографії та сховища потребують трасування. |
| Межа довіри | Оракул має чинний ключ, а PG/Kubo мають по одному локальному екземпляру. | E13 перевіряє відомі відмови; компрометація ключа, регіональні відмови та довгий простій поза вимірюванням. |
| Цінова вибірка | 5 часових зрізів на двох мережах. | Сценарний бюджет не включає піковий попит, deploy, податки, RPC та людську працю. |


## Пріоритети розвитку

| № | Дослідницька дія | Підстава | Зусилля |
|---|---|---|---|
| 1 | Профілювати критичний шлях Cache Planner й авторизацію під навантаженням. | Медіана фази Planner у cold 5,988 с. E04 локалізує навантаження на компонентному рівні. | Середні |
| 2 | Оцінити рішення prefetch на незалежній трасі й профілях мережевої затримки. | Медіанна вигода первинної симуляції значно нижча за 15%. | Середні |
| 3 | Повторити виміри в ексклюзивному контрольному середовищі. | Чотири логічні CPU використовуються спільно, є фонові сервіси. | Середні |
| 4 | Додати до наступного експерименту довші збої й відмову RPC. | Короткі контрольовані зупинки E13 не охоплюють відмову зони або тривалу недоступність. | Високі |
| 5 | Оцінити OP Mainnet і приватність метаданих перед публічним запуском. | Витрати мережі залежать від складу операцій і L1 data. Публічний реєстр корелює адреси. | Високі |


## Підписи і висновки до рисунків

| Графік | Підпис | Висновок | Дані рисунка |
|---|---|---|---|
| G01 | Підтвердження Hardhat | 525 операцій у п’яти серіях. Ядро даних включає три типи транзакцій і видимі максимуми. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G01.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G01.svg`) |
| G02 | Затримка Sepolia | Порівняно три дії, по 175 локальних і 5 публічних спостережень на дію. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G02.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G02.svg`) |
| G03 | Витрата gas | 23 точки × 5. Межа 32 Б пояснює найбільший стрибок, а кількість записів не змінила gas у типових точках. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G03.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G03.svg`) |
| G04 | Масштабування | Успішні запити/с і P95 за окремими 120-секундними вікнами, позначено повтори на рівень. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G04.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G04.svg`) |
| G05 | Ресурси і помилки | Частота помилок та CPU/RAM сервісів. Локалізація черги потребує сукупного читання з G04. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G05.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G05.svg`) |
| G06 | Критичний шлях | Cold і hot по 5 прогонів. Основний внесок дав Cache Planner, а медіана повної видачі з RAM була нижча. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G06.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G06.svg`) |
| G07 | Парний контраст MAE | Один TEST, CI по блоках часу. У LightGBM 95% CI різниці з Persistence не охоплює нуль. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G07.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G07.svg`) |
| G08 | Стійкість | Чотири рівні маски, п’ять повних повторів. Погіршення на 20% підміни оцінене відносно чистого контролю. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G08.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G08.svg`) |
| G09 | Крива навчання | Один VAL_SELECT, п’ять розмірів TRAIN. Більший обсяг не гарантує монотонного зниження MAE. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G09.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G09.svg`) |
| G10 | П’ять стратегій кешу | П’ять парних сезонних трас, 10% каталогу. LightGBM не досяг 15% поліпшення часу за дотриманої межі трафіку. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G10.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G10.svg`) |
| G11 | Однаковий сценарій EVM і PostgreSQL | Пари з однаковим SHA-256 зберігають співставність байтів і функціональних кроків. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G11.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G11.svg`) |
| G12 | Парна RAM-видача | За 20 клієнтів показано пропускну здатність і P95. Лінії з’єднують результати на тих самих PNG та seed. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G12.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G12.svg`) |
| G13 | Контроль загроз | П’ять класів по 20 негативних перевірок і дві додаткові серії по п’ять контролів. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G13.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G13.svg`) |
| G14 | Відновлення залежностей | Розподіл RTO після команди відновлення. Якісна перевірка стану виконується окремо. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G14.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G14.svg`) |
| G15 | Зіставлення джерел | Опубліковані показники та місцеві виміри мають різні умови. Показано одиниці, окремі осі та однакові метрики, де це можливо. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G15.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G15.svg`) |
| G16 | Розрахункові комісії | Прив’язка до зафіксованих публічних блоків. Вартість одного сценарію та місячної суміші залежить від часу зрізу. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G16.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G16.svg`) |
| G17 | Паралельний резерв RAM | У кожній з 950 контрольних точок сума зайнятого та зарезервованого місця не перевищила 10 000 Б. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G17.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G17.svg`) |
| G18 | Матриця SHA-256 | 100 правильних MATCH та 100 правильних MISMATCH щодо on-chain еталона. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G18.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G18.svg`) |
| G19 | Час ML | П’ять повних повторів на 59 392 вихідних зверненнях. Пороги часу показано на логарифмічній шкалі. | [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G19.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/lab402-figures/G19.svg`) |


## Відтворюваність

Стартовий профіль і межі — [protocol-freeze.md](protocol-freeze.md). Стенд і запуск — [команди стенда](methodology.md#відтворення-вимірювань). Незалежні сирі дані та provenance — [results.md](results.md) і контрольна точка (`materials/lab4-checkpoint/RESUME.md`).

```powershell
$lab4=@('--env-file','.env.lab4-experiments','-p','hybrid-lab4-experiments','-f','docker-compose.yml','-f','experiments/stand/compose.yml')
docker compose @lab4 --profile centralized ps -a
python -B -m scripts.lab3_artifacts verify-files ml/artifacts
python -B runtime/lab4/lab402-stats.py runtime/lab4 reproduction
docker compose @lab4 exec -T runner python -B /results/lab402-figures.py /results/lab402-stats-reproduction.json /results/reproduction-figures
python -B runtime/lab4/lab402-docs.py runtime/lab4/lab402-stats-reproduction.json runtime/lab4/reproduction-figures
```

Підтверджено всі 19 запланованих пар PNG/SVG. Г02 містить діаграми розмаху й емпіричні розподіли трьох дій. Додатковий рисунок відображає розкид результатів повторних навчань. [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/G07-refits.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/G07-refits.svg`). Версії та ресурси збережено в маніфестах і профілі хоста (`materials/lab4-checkpoint/host-profile.json`).

Фактичний порядок і параметри оркестрації збережені у `runtime/lab4/lab402-run.ps1`, `runtime/lab4/lab402-resume.ps1` та `runtime/lab4/lab402-finish.ps1`. Для нового вимірювання починайте з вільних run ID. Параметри протоколу і 5 повторів наведено в протоколі. Скрипти з контрольної точки застосовують зафіксований серійний порядок.

Повноту доказів після завершення можна звірити за `runtime/lab4/lab402-evidence-sha256.txt`.

## Аудит матеріалів для фінального звіту

- Для E01–E15 звірено обсяг, повтори та критерії у [результатах](results.md) і [матриці М-01–М-23](requirements-checklist.md).
- Для НФВ-01 і НФВ-07 звірено фактичні розміри, навантаження й ресурсний профіль. Пороги та висновки збережено у [таблиці НФВ](nfr-results.md).
- Для E10 у кожній з 5 основних і 5 RAM-пар збігаються SHA-256 файлів. Обидві основні реалізації повернули HTTP 403 після відкликання. SQL використовує внутрішній облік без публічної квитанції, а EVM працює з перевіркою ончейн. Медіанні значення RAM і мережевого I/O описують фактичний стенд. Обидві серії мають однакову ціль обсягу, а пропускна здатність нормалізована до часу вікна.
- Статистику E06, коефіцієнти кешу E09, успішні запити та перцентилі E04, а також комісії E02 і кошториси E15 перераховано з вихідних чисел. У E14 інтерпретація зберігає відмінність зовнішніх і власних умов. [Trautwein та ін.](https://tysong.github.io/files/IPFS22.pdf) · [Rodríguez та ін.](https://users.cs.fiu.edu/~raju/WWW/publications/fast2021/paper.pdf) · [Kim і Park](https://www.mdpi.com/1424-8220/24/14/4559).
- Попередні 18 PNG повторно відтворено побайтно. Г02 додано з 15 нових успішних вимірювань. Старий неповний Г02 збережено у попередньому аудиті.

Виконано п’ять повторів з фіксованими seed 42–46. Для кожного повтору збережено конфігурацію, прогнози та час навчання. Хронологічні межі TRAIN / VAL_SELECT / VAL_CAL / TEST відповідають замороженому маніфесту. Навчання охопило 49 000 добових рядків і 59 392 вихідні звернення. LightGBM використовував початковий ранній зупин по VAL_SELECT, VAL_CAL лишився відокремленим. У E08 наявні оцінки VAL_SELECT і навчання LightGBM на фіксованих 107 ітераціях. Через ці відмінності E08 збережено як окремий експеримент.

| Модель | MAE, медіана [min–max] | RMSE, медіана [min–max] | WAPE, %, медіана [min–max] | Fit max, с | Batch 1000 max, с |
|---|---|---|---|---|---|
| Persistence | 0,8402 [0,8402–0,8402] | 5,0137 [5,0137–5,0137] | 74,548 [74,548–74,548] | 0,0000 | 0,0006 |
| Poisson Regression | 0,8047 [0,8047–0,8047] | 3,6054 [3,6054–3,6054] | 71,401 [71,401–71,401] | 1,0541 | 0,0343 |
| Random Forest | 0,6951 [0,6925–0,6958] | 2,8830 [2,8748–2,9082] | 61,673 [61,444–61,734] | 2,1267 | 0,2578 |
| LightGBM | 0,5824 [0,5824–0,5824] | 3,3048 [3,3048–3,3048] | 51,670 [51,670–51,670] | 2,0211 | 0,0086 |

Моделі вибрано за раніше визначеними конфігураціями. Persistence виконує правило lag1 і не має етапу fit. Рівні результати детермінованих або стабільних конфігурацій збережено. Усі повтори оцінено на одній TEST-вибірці з 14 діб і 14 000 випадків. Варіативність між seed характеризує навчання. Для статистичної невизначеності на TEST парні різниці усереднено за п’ятьма seed окремо для кожного методу, а потім ресемпльовано лише початкові добові блоки. Групи з різними seed не утворюють незалежних TEST-вибірок. Для LightGBM 95% CI різниці MAE з Persistence при блоці 1 доба [-0,3134, -0,2069].

[метрики п’яти seed](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/refit-metrics.csv`) · [розкид метрик](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/refit-summary.csv`) · прогнози, параметри й моделі за seed (`runtime/lab4/e06-refits`) · [парний bootstrap повторних навчань](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/bootstrap-refits.csv`) · [первинний bootstrap заморожених моделей](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/bootstrap-frozen.csv`). Г07, повторні навчання — [PNG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/G07-refits.png`) · [SVG](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/G07-refits.svg`).

### Єдиний перелік матеріалів

| Матеріал | Шлях |
|---|---|
| Результати, 8 НФВ, матриця та безпека | [results.md](results.md) · [nfr-results.md](nfr-results.md) · [requirements-checklist.md](requirements-checklist.md) · [security-analysis.md](security-analysis.md) |
| Протоколи, реалізація та середовище | [protocol-freeze.md](protocol-freeze.md) · [команди стенда](methodology.md#відтворення-вимірювань) · профіль хоста (`materials/lab4-checkpoint/host-profile.json`) |
| Сирі CSV/JSONL, маніфести і відхилені спроби | [локальні вимірювання](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/measurement/`) · відновлені й історичні журнали (`materials/lab4-checkpoint/RESUME.md`) |
| Рисунки та браузерні докази | 19 повних рисунків (`runtime/lab4/lab402-figures/`) · скриншоти (`runtime/lab4/browser/`) |
| E02 та межі порівняння | [підсумок E02](sepolia-measurement.md) · каталог доказів E02 (`runtime/lab4/e02-sepolia-complete`) · незавершене перше вікно (`runtime/lab4/e02-sepolia-final`) |
| Цілісність та відтворюваність | машиночитаний аудит (`runtime/lab4/e02-sepolia-final/audit.json`) · актуальні SHA-256 (`runtime/lab4/lab402-evidence-closure-sha256.txt`) · базовий індекс — `runtime/lab4/lab402-evidence-sha256.txt` |

Єдиний набір матеріалів оновлено. підсумковий аудит (`runtime/lab4/lab402-closure/audit.json`) · актуальні SHA-256 (`runtime/lab4/lab402-evidence-closure-sha256.txt`) · індекс попереднього аудиту (`runtime/lab4/lab402-evidence-audit-sha256.txt`). Попередні редакції оновлених файлів збережено під `lab402-closure/baseline`. Ще давніші копії містяться в `e02-sepolia-final/baseline`.


### Нові джерела доказів

[сирий журнал та контрольні читання](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e02-sepolia-complete/events.jsonl`) · [повні квитанції](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e02-sepolia-complete/rpc-receipts.json`) · [CSV квитанцій](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e02-sepolia-complete/e02-receipts.csv`) · [CSV зіставлення](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e02-sepolia-complete/e02-comparison.csv`) · [окремі помилки](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e02-sepolia-complete/e02-failures.jsonl`).

[метрики п’яти seed](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/refit-metrics.csv`) · [розкид метрик](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/refit-summary.csv`) · прогнози, параметри й моделі за seed (`runtime/lab4/e06-refits`) · [парний bootstrap повторних навчань](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/bootstrap-refits.csv`) · [первинний bootstrap заморожених моделей](../../experiments/evidence/lab4-measurements.zip) (ZIP, `runtime/lab4/e06-refits/bootstrap-frozen.csv`).
