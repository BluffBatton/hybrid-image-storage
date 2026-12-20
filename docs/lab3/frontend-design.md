# Дизайн-система та специфікація вебінтерфейсу `Hybrid Storage` (`frontend-design.md`)

> **Статус:** затверджену дизайн-систему реалізовано у восьми екранах Hybrid Storage. Ручна перевірка MetaMask і чистий запуск Docker Compose залишаються окремими критеріями.
> Візуальні еталони: `materials/design/image-library.png` та `materials/design/design-board.png` (локальні файли поза Git). Макети задають **лише візуальний стиль і композицію**, але **не** є джерелом метрик, статусів або бізнес-логіки.

---

## 1. Затверджена дизайн-система та стек

### 1.1. Візуальні принципи

- **Назва застосунку:** `Hybrid Storage`
- **Стиль:** Linear / Vercel (інженерний мінімалізм, висока читабельність, фокус на даних і статусах)
- **Тема:** Dark Mode (єдина тема без перемикача light/dark за принципом YAGNI)
- **Мова інтерфейсу:** English (усі заголовки, кнопки, бейджі, помилки, тултіпи)
- **Щільність:** Balanced (достатньо повітря без перевантаження, 12-колонкова або адаптивна сітка)
- **Адаптивність:** Desktop-first (основна цільова ширина `1280px–1920px`, коректне масштабування від `1024px`)
- **Скруглення:** `6px` (бейджі, інпути, кнопки), `8px` (картки, таблиці, панелі), `10px` (модальні вікна, прев’ю-контейнери)
- **Анімації:** мінімальні (`120–180ms ease` для hover/focus/drawer transitions); **без** надлишкових градієнтів, неонового світіння, скляного блюру та декоративних ефектів

### 1.2. Колірна палітра (CSS custom properties)

| Токен CSS | HEX | Призначення |
|---|---|---|
| `--bg-canvas` | `#09090B` | Основний фон застосунку |
| `--bg-surface` | `#18181B` | Поверхні карток, сайдбару, хедера, панелей деталей, модалок |
| `--border-default` | `#27272A` | Тонкі `1px` межі карток, роздільники, обводки таблиць і полів вводу |
| `--text-primary` | `#FAFAFA` | Основні заголовки, значення KPI, активний текст |
| `--text-secondary` | `#A1A1AA` | Описи, підписи осей, неактивні пункти навігації, метадані |
| `--accent-primary` | `#6366F1` | Первинні кнопки (`Upload Image`, `Purchase Access`, `Run Forecast`), активний пункт меню, фокус |
| `--status-success` | `#22C55E` | `Active`, `In RAM Cache`, `Verified (MATCH)`, підтверджена транзакція, `All services online` |
| `--status-warning` | `#F59E0B` | `Suspended`, `Pending tx`, `Wrong network`, `Paused`, `Cold fallback`, `LRU fallback` |
| `--status-error` | `#EF4444` | `SHA-256 MISMATCH`, `Access Denied`, `Reverted tx`, негативні SHAP-чинники, недоступний сервіс |

### 1.3. Типографіка та іконки

- **Основний шрифт (UI, заголовки, мітки, таблиці):** `Inter`, fallback `-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`.
- **Моноширинний шрифт (хеші SHA-256, IPFS CID, адреси гаманців `0x...`, `txHash`, `bytes32 modelVersion`, числові метрики):** `JetBrains Mono`, fallback `ui-monospace, SFMono-Regular, monospace` (`font-variant-numeric: tabular-nums` для таблиць).
- **Іконки:** `Lucide` (`lucide` npm-пакет або чисті inline SVG іконки Lucide `16px`/`18px`, `stroke-width: 1.75`).

### 1.4. Технологічний стек фронтенду

- **Дозволено:** `HTML5`, `CSS3` (custom properties + модульна структура), `JavaScript` (ES-модулі), `Vite` (`8.3.5`), `ethers.js` (`6.17.0`), `lucide` (іконки) та легка візуалізація графіків (наприклад, чистий SVG для SHAP/bar/sparklines або мінімальна бібліотека без фреймворку).
- **Заборонено без окремого погодження:** React, Angular, Vue, Svelte, Tailwind CSS, Bootstrap, MUI або важкі state-менеджери.

---

## 2. Обов’язкові виправлення концептуальних неточностей макетів

Аудит `materials/design/image-library.png` та `materials/design/design-board.png` виявив неточності, які **заборонено** переносити в реалізацію:

| № | Елемент на макетах | Виявлена неточність | Коректна реалізація в `Hybrid Storage` |
|---|---|---|---|
| 1 | `05. ML Predictions` | Показано горизонт `Predicted Accesses (7 days)` (`4,820 +27%`) і вигадані ознаки SHAP (`past_accesses`, `recency`, `category (nature)`, `size`). | Горизонт — **одна календарна UTC-доба** (`target_count`). Для `live_runtime` API типово прогнозує поточну UTC-добу з ознак завершених попередніх діб; рівно **5 реальних ML-ознак**: `lag1`, `lag2`, `lag7`, `mean7`, `weekday`; замість вигаданого `%` показується **номінальний 80% інтервал прогнозу** (калібрований на окремому калібрувальному тижні `VAL_CAL` без використання `TEST`, із зазначенням фактичного покриття на `TEST`), SHAP-пояснення саме фактично обраної моделі, рекомендація `shouldCache` і фактичний `txHash`/`auditId` із `CacheAuditRegistry`. |
| 2 | `08. Model Comparison` | Показано моделі `XGBoost`, `Linear Regression` та вигадані метрики `R² = 0.927`, `MAE = 0.101`. | Відображати виключно **фактично реалізовані та оцінені моделі**: `Baseline (Persistence / lag1)`, `Poisson Regression`, `Random Forest`, `LightGBM` із реальними метриками **`MAE`, `RMSE`, `WAPE`** (+ 95% CI, час навчання, час інференсу, розмір файлу) із `/api/ml/models`. |
| 3 | `01..04` — змішування статусів | Одне поле `State: CACHED` / `Published` і кругова діаграма `Cache 25% + IPFS 62.1% + Cold 12.9% = 100%` подають рівні сховища як взаємовиключні. | Суворе розділення: **(а) On-chain статус** (`ImageRegistry.ImageStatus`: `Active` або `Suspended`); **(б) Постійні сховища** — кожен файл зберігається **одночасно** в `IPFS (Pinned)` і `Cold Storage`; **(в) Стан RAM-кешу** — окремий індикатор `In RAM Cache` або `Not Cached`. Замість хибної кругової діаграми показувати: `Storage Layer Presence` (IPFS / Cold / RAM count & bytes) + `Download Source Breakdown` (`RAM Cache` vs `IPFS` vs `Cold Storage` за фактичним `access_log`, які справді дають 100% звернень). |
| 4 | `image-library.png` і `02/04` — прев’ю зображень | Показано відкриті прев’ю фотографій для користувача, який бачить кнопку `Purchase Access` (ще не має доступу!). | **Fail-closed захист (`ФВ-03`, `З-02`):** для зображень без підтвердженого `AccessPayment.hasAccess(imageId, wallet) == true` відкритий вміст і мініатюри **ніколи не завантажуються й не відображаються**. Картка показує захищений зашифрований плейсхолдер (іконка замка, `MIME`, розмір, ціна в ETH, короткий CID, on-chain бейдж `Active`/`Suspended`, RAM-бейдж). Дешифроване прев’ю з’являється лише після авторизованого отримання й перевірки SHA-256. |
| 5 | `07. Blockchain Audit` | Показано неіснуючу подію `CacheUpdate` і одрук `CacheAudnRegistry`; відсутні поля `AuditRecord`. | Читати реальні записи безпосередньо з блокчейну (`ethers.js` → `CacheAuditRegistry.getAudit(1..totalAudits())` + події `AuditPublished`, `ModelVersionRegistered`, `OracleReplaced`), відображаючи `auditId`, `imageId`, `modelVersion` (`bytes32` SHA-256 + тег зі звіту), `predictedRequestsScaled` (відображення `predictedRequestsScaled / 100`, `PREDICTION_SCALE = 100`), `shouldCache`, `inputDataHash`, `reportHash`, `oracle`, `publishedAt`, плюс окрему вкладку подій `ImageRegistry` і `AccessPayment`. |
| 6 | Мережа та гаманець | Захардкоджено `Sepolia Testnet` (`0x7a3e...c819`). | Реальне підключення EIP-1193 (`MetaMask`), динамічне визначення мережі (`Hardhat Local 31337` або `Sepolia 11155111`), попередження при невідповідній мережі; **приватні ключі користувачів ніколи не передаються на сервер**. |
| 7 | Одруківки макета | `Sache Analytics`, `Acche Analytics`, `CacheAudnRegistry`. | Усунуто в назві всіх пунктів меню й контрактів: `Cache Analytics`, `CacheAuditRegistry`. |

---

## 3. Інформаційна архітектура, навігація та 8 основних екранів

Загальний каркас (Shell):
- **Лівий сайдбар (`240px`):** логотип `Hybrid Storage`, секція `WORKSPACE` (`Overview`, `Image Library`, `My Images`, `ML Predictions`, `Cache Analytics`, `Blockchain Audit`), секція `SYSTEM` (`Model Comparison`), нижній індикатор здоров’я сервісів (`API / PostgreSQL / IPFS / RPC / Oracle`).
- **Верхній хедер (`56px`):** селектор/індикатор мережі (`Hardhat Local` / `Sepolia`), іконка сповіщень із бейджем непрочитаних (**`OPT-5`** — відкриває висувну панель сповіщень за подіями контрактів), кнопка підключення гаманця / меню профілю з відображенням активних ролей (`User`, `Owner`, `Operator`) і кнопкою `Sign In` / `Disconnect`.
- **Права висувна панель / робоча область деталей (`Image Details`):** відкривається з `Image Library` або `My Images` (або за прямим маршрутом `#/images/:id`), що дозволяє зберегти компактність інтерфейсу без зайвого дроблення сторінок.

### Опис 8 основних екранів/подань

| № | Екран / подання | Формат | Доступ за ролями | Основні дані та інтерактивні дії |
|---|---|---|---|---|
| **1** | **Overview** | Окреме подання (`#/overview`) | `User`, `Owner`, `Operator` | KPI-картки за фактичними даними: Total Registered Images, Images in RAM Cache (count & MB/capacity), Total User Downloads, Cache Hit Rate (%), Active ML Model Tag/SHA-256; графік добових звернень (`access_log`); покриття шарів сховища (`IPFS` / `Cold` / `RAM`) і розподіл джерел видачі (`RAM` / `IPFS` / `Cold`); останні підтверджені події. |
| **2** | **Image Library** | Окреме подання (`#/library`) | `User`, `Owner`, `Operator` | Пошук за назвою/ID/CID, фільтри за on-chain статусом (`All` / `Active` / `Suspended`), станом RAM-кешу (`All` / `In RAM Cache` / `Not Cached`), доступом (`All` / `Accessible` / `Locked`), перемикач сітка/таблиця, кнопка `+ Upload Image` (модальне вікно). Картки показують захищений плейсхолдер (якщо немає доступу) або мініатюру (лише за наявності доступу після завантаження), бейджі `Active`/`Suspended` і `RAM Cache`, ціну в ETH, розмір. |
| **3** | **My Images** | Окреме подання (`#/my-images`) | `Owner` (порожній стан із CTA `Upload Image` для нового користувача) | KPI власника: My Images, Total Downloads of My Images, Withdrawable Balance (`AccessPayment.balanceOf(owner)` + кнопка **`Withdraw ETH`**), Active Access Grants. Вкладки: `Images` (таблиця власних зображень із швидкими діями `Set Sale`, `Suspend`/`Activate`, `Grant/Revoke Access`) і `Access Rights` (список виданих/куплених дозволів із кнопкою `Revoke`). |
| **4** | **Image Details** | Права панель (`420px`) або повна вкладка (`#/images/:id`) | `User`, `Owner`, `Operator` | 4 вкладки: **(a) `Details`** — Image ID, Owner, On-chain Status (`Active`/`Suspended`), Storage Layers (`IPFS Pinned` + `Cold Backup` + `RAM Cache`), CID (copy), On-chain SHA-256 (copy), Size, MIME, Price, CreatedAt; дії: `Purchase Access` (`buyAccess(id, deadline)`), `Download & Verify SHA-256` (обчислення SHA-256 у браузері + порівняння з `ImageRegistry.getImage(id).originalHash`), інструмент **`Verify Local File`** (перевірка довільного/підміненого файлу для `REQ-U5`/`REQ-E2`); **(b) `Access`** — для власника: `Set Sale`, `Grant Access`, `Revoke Access`, `Suspend`/`Activate`; **(c) `Predictions`** — останній прогноз за календарну UTC-добу, інтервал, `shouldCache`, SHAP-барчарт для цього зображення; **(d) `Audit`** — пов’язані `AuditRecord` із `CacheAuditRegistry`. |
| **5** | **ML Predictions** *(Обов’язковий екран ЛР №3)* | Окреме подання (`#/predictions`) | Read: усі; Trigger actions: `Operator` | Таблиця зображень із прогнозами на одну календарну UTC-добу. `live_runtime` за замовчуванням прогнозує поточну UTC-добу за фактичними попередніми зверненнями, `synthetic_demo` використовує історичні дані ЛР №1. Деталі показують точні межі доби, прогноз, номінальний 80% інтервал `[low, high]`, фактичне покриття й ширину моделі на `TEST`, рішення кешування та індивідуальний TreeSHAP (`OPT-4`) для п’яти ознак. Оператор може запустити прогноз через `Run Forecast`, за потреби застосувати Cache Planner і вибрати `Publish Audit via Oracle`. Після підтвердження оператор бачить `auditId`, `txHash` і посилання на Sepolia для відповідної мережі. |
| **6** | **Cache Analytics** | Окреме подання (`#/cache`) | Read: усі; Controls: `Operator` | KPI фактичного стану RAM-кешу: Cache Hit Rate (%), RAM Occupancy (`used / capacity bytes` + progress bar), Cached Images Count, Evictions Count, Prefetch Traffic Ratio (%). Графік розподілу джерел видачі (`RAM Cache` / `IPFS` / `Cold Storage`), список поточних закешованих об’єктів (LRU order), порівняння стратегій кешування (`LRU`, `Persistence`, `Poisson`, `Random Forest`, `LightGBM`) на спільному трафіку (`ФВ-16`) з кнопкою експорту JSON/CSV. Для `Operator`: кнопки `Execute Prefetch Plan` і `Clear RAM Cache`. |
| **7** | **Blockchain Audit** *(Обов’язковий екран ЛР №3)* | Окреме подання (`#/audit`) | `User`, `Owner`, `Operator` | **Читання напряму з блокчейну (`ethers.js`):** основна вкладка **`ML Audit Records`** (`CacheAuditRegistry.getAudit(1..totalAudits())` — `auditId`, `imageId`, `modelVersion` SHA-256 + тег, `predictedRequestsScaled / 100`, `shouldCache`, `inputDataHash`, `reportHash`, `oracle`, `publishedAt`, кнопка **`Verify IPFS Report SHA-256`**); друга вкладка **`Contract Events`** (події `ImageRegistry`, `AccessPayment`, `CacheAuditRegistry` із фільтрами за контрактом і типом події, `txHash`); блок стану оракула (`activeOracle()`, `paused()`, статуси `oracle_jobs` для `Operator`). |
| **8** | **Model Comparison** | Окреме подання (`#/models`) | Read: усі; Activate model: `Operator` | Порівняльна таблиця **фактичних** моделей (`Baseline lag1`, `Poisson Regression`, `Random Forest`, `LightGBM`): `MAE`, `RMSE`, `WAPE` (+ 95% CI), Train Time, Single & 1000-image Inference Latency, Model File Size, SHA-256, статус реєстрації `isModelRegistered(bytes32)` у `CacheAuditRegistry`. Вбудовані графіки (`01..08` з `ml/artifacts/figures/` або інтерактивні дані з `/api/ml/models`) і перегляд `MODEL_CARD.md`. |

---

## 4. Рольова матриця (`Owner`, `User`, `Operator`)

`Overview` показує успішні видачі за останні 14 UTC-діб. `Cache Analytics` розділяє лічильники процесу RAM, журнал видач PostgreSQL та офлайн-симуляцію. Частка prefetch обчислюється за байтами.

`Blockchain Audit` фільтрує послідовні діапазони ID й показує діапазон, який фактично перевірено. `Contract Events` читає до 512 блоків на сторінку. Якщо FastAPI зупинено, та сама відкрита вкладка може читати перевірене раніше розгортання через RPC. Для завантаження звіту з IPFS потрібен FastAPI. Вибрану локальну копію можна звірити через RPC без доступу до FastAPI.

Панель сповіщень очищується при зміні облікового запису, сеансу, мережі чи розгортання. Час події читається з блоку. Коли RPC недоступний, рядок показує окремо позначений час індексації.

`Total Downloads of My Images` відображає успішні видачі всіх зображень автентифікованого власника. `SaleChanged` отримує власник зображення, визначений через `ImageRegistry.ownerOf`.

Одна адреса гаманця може поєднувати ролі (наприклад, власник своїх зображень є звичайним користувачем для чужих). Права перевіряються незалежно як на бекенді, так і в смартконтрактах:

| Можливість / дія | `User` (підключений гаманець) | `Owner` (власник `imageId`) | `Operator` (`DEFAULT_ADMIN_ROLE` / `ORACLE_ROLE` / allowlist) |
|---|---|---|---|
| Перегляд метаданих каталогу, `Overview`, `Blockchain Audit`, `Model Comparison` | Так | Так | Так |
| Купівля доступу (`buyAccess`), завантаження дозволеного файлу, перевірка SHA-256 | Так | Так (до своїх автоматично) | Так |
| Завантаження й реєстрація нового зображення (`prepare → registerImage → confirm`) | Так (стає `Owner`) | Так | Так |
| `setSale`, `grantAccess`, `revokeAccess`, `suspendImage`, `activateImage`, `withdraw` | Ні | Лише для власних `imageId` / балансу | Лише якщо є власником |
| Запуск ML-прогнозу, публікація через Oracle, керування RAM-кешем і prefetch-планом | Ні (кнопки приховані / API повертає `403`) | Ні | Так |
| Перегляд журналу `oracle_jobs` та моніторинг паузи/оракула | Read-only (публічний аудит) | Read-only | Повний доступ |
| Сповіщення за подіями контрактів (`OPT-5`) | Події щодо власних доступів/покупок | Події щодо своїх зображень/продажів/виведень | Усі операційні події (`AuditPublished`, `ModelVersionRegistered`, `OracleReplaced`, `Paused`) |

---

## 5. Матриця станів інтерфейсу

Кожен екран і критична операція зобов’язані коректно опрацьовувати всі стани:

| Стан | Відображення та поведінка UI |
|---|---|
| **Wallet Disconnected** | Бейдж `Connect Wallet` у хедері; публічні read-only екрани (`Overview`, `Blockchain Audit`, `Model Comparison`, метадані `Image Library`) доступні, але транзакційні дії та завантаження файлів просять підключити гаманець. |
| **Wrong Network** | Попереджувальний банер кольору `--status-warning` (`#F59E0B`): вказано фактичний і очікуваний `chainId` (`31337` або `11155111`), кнопка `Switch Network` (`wallet_switchEthereumChain`); надсилання транзакцій заблоковано. |
| **Wallet Connected, Not Signed In** | Кнопка `Sign In with Wallet` (викликає `/api/auth/nonce` → `signer.signMessage` → `/api/auth/verify`). Захищені API-дії (upload prepare, download, notifications, operator actions) ініціюють підпис перед виконанням. |
| **Loading** | Спокійні скелетони (`#18181B` / `#27272A`) без агресивних спінерів; кнопки під час запиту переходять у disabled-стан із міткою дії. |
| **Empty State** | Коротке пояснення та цільова дія (наприклад, у `My Images` → `No images registered yet` + кнопка `Upload Image`; у `Notifications` → `No contract events yet`). |
| **Transaction Lifecycle** | Фіксований трекер транзакції (toast): `1. Confirm in wallet` → `2. Transaction pending (0x...)` → `3a. Confirmed in block #N` (зелений, copy/explorer link) або `3b. Transaction failed` (червоний, декодована назва й пояснення custom error). |
| **Contract Paused** | Попереджувальний банер із назвою призупиненого контракту; заблоковані дії вимикаються (`revokeAccess` залишається доступним для власника згідно з `docs/lab2/specification.md` §6). |
| **Access Denied / Revoked (`403`)** | Без розкриття файлу чи прев’ю; чітке повідомлення `Access denied by AccessPayment.hasAccess` + пропозиція `Purchase Access` (якщо продаж увімкнено і статус `Active`). |
| **SHA-256 Verification** | Зелений блок `Integrity Verified (SHA-256 MATCH)` із відображенням обох хешів (on-chain vs computed) або червоний блок `Integrity Check Failed (SHA-256 MISMATCH)` із застереженням не довіряти файлу. |
| **Backend / RPC / IPFS Offline** | Індикатор статусу у футері сайдбару переходить у `Degraded` / `Offline` із деталізацією, який саме сервіс недоступний; екран `Blockchain Audit` продовжує читати дані напряму з RPC, якщо RPC доступний. |

---

## 6. Користувацькі сценарії (для E2E та скріншотів ЛР №3)

### 6.1. Головний наскрізний сценарій у браузері (`REQ-E1`, без консолі)

1. **Підключення гаманця та автентифікація (`Owner`):** підключення MetaMask (Hardhat Local `31337`), підпис одноразового повідомлення (`nonce`), перехід у `My Images`.
2. **Завантаження й реєстрація зображення (`Upload Image`):** вибір PNG/JPEG ≤ 10 МіБ → `POST /api/images/prepare` → підпис `ImageRegistry.registerImage(cid, originalHash)` у MetaMask (скріншот із `txHash`) → `POST /api/images/confirm` → поява нового `imageId` зі статусом `Active`, копіями в `IPFS` + `Cold Storage`, станом RAM-кешу `Not Cached` і захищеним плейсхолдером.
3. **Налаштування продажу (`Image Details → Access`):** власник задає ціну (наприклад, `0.05 ETH`) і вмикає продаж → підпис `AccessPayment.setSale` (скріншот із `txHash`).
4. **Перемикання на гаманець `User` (Buyer):** у `Image Library` видно метадані, але **без** відкритого прев’ю; спроба завантаження до покупки відхиляється (`403 Access Denied`).
5. **Придбання доступу:** `User` натискає `Purchase Access` → підпис `AccessPayment.buyAccess(imageId, deadline)` (скріншот із `txHash`) → сповіщення `OPT-5` у дзвіночку.
6. **Прогнозування ML, пояснення SHAP (`OPT-4`) та аудит оракула (`Operator`, до першого скачування покупцем).** Оператор запускає `live_runtime` для зареєстрованого зображення на поточну UTC-добу, переглядає номінальний 80% інтервал і внески п’яти ознак. Якщо рішення кешування ще відсутнє, застосовує Cache Planner і перевіряє, що рішення збережене для того самого прогнозу. Після `Publish Audit via Oracle` інтерфейс звіряє `auditId` і `txHash` із блокчейном.
7. **Прогнозне попереднє кешування (`Cache Analytics`, `Operator`):** зображення досі має стан `Not Cached`; оператор виконує `Execute Prefetch Plan` → система завчасно завантажує зашифровану копію з `IPFS` у `RAM Cache` → індикатор зображення переходить у `In RAM Cache` саме внаслідок прогнозного prefetch (до першого звернення покупця).
8. **Завантаження файлу з `RAM Cache` та перевірка цілісності у браузері (`User`):** `User` уперше натискає `Download & Verify` для закешованого зображення → видача одразу обслуговується з `RAM Cache` (`X-Storage-Source: ram_cache`), оновлюється `Cache Hit Rate`, клієнтський Web Crypto API обчислює SHA-256 і звіряє з `ImageRegistry.getImage(id).originalHash` → `Integrity Verified (MATCH)` + показ розшифрованого зображення. *(Опціонально для перевірки холодного шляху: після `Clear RAM Cache` або на незакешованому зображенні повторне завантаження йде через `X-Storage-Source: ipfs`.)*
9. **Перевірка незалежного аудиту (`Blockchain Audit`):** перегляд запису безпосередньо з `CacheAuditRegistry` (`totalAudits()`, `getAudit(auditId)` — SHA-256 `modelVersion`, `predictedRequestsScaled / 100`, `inputDataHash`, `reportHash`) + натискання `Verify IPFS Report SHA-256` → `MATCH` (скріншот).
10. **Виведення коштів і відкликання доступу (`Owner`):** власник у `My Images` натискає `Withdraw ETH` (`AccessPayment.withdraw`, скріншот із `txHash`), а потім `Revoke Access` для покупця (`AccessPayment.revokeAccess`, скріншот із `txHash`).

### 6.2. Негативні сценарії в інтерфейсі (`REQ-E2`)

1. **Повторне завантаження після `Revoke Access` (навіть коли файл у RAM-кеші):** `User` намагається завантажити файл → API викликає `hasAccess == false` → `403 Access Denied`, вміст і ключ не видаються.
2. **Перевірка підміненого файлу (`Verify Local File`):** користувач змінює 1 байт локального файлу і подає його у форму перевірки SHA-256 в `Image Details` → `Integrity Check Failed (SHA-256 MISMATCH)`.
3. **Спроба не-оператора викликати операторську дію:** звичайний гаманець не бачить кнопок керування, а прямий виклик `/api/ml/predict` або `/api/oracle/publish` повертає `403 Forbidden`.
4. **Аномальні вхідні дані для ML-моделі:** подача від’ємних лагів (`lag1 = -5`) або невалідного `weekday = 9` у форму прогнозування відхиляється валідацією (`422 Unprocessable Entity`) зі зрозумілим поясненням помилки.
