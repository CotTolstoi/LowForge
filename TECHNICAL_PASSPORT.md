# Технічний паспорт LowForge v1.4.0-dev

Документ описує реалізацію в каталозі LowForge-v1.4. Бенчмарки та модельні запити не запускалися для підготовки цього паспорта.

## 1. Точки входу та архітектура виконання

- У вихідному checkout немає START.bat. Збирач tools/dev/build_beta.py додає його до beta ZIP. Launcher переходить до своєї теки, видаляє router\__pycache__ і виконує python main.py.
- main.py:main() розбирає --data-dir, --port (типово 8876), --no-browser. Він створює InstanceLock, SQLite Store, Engine і HTTP Server, після чого запускає serve_forever(). За замовчуванням сервер прив’язаний до 127.0.0.1. Токен API генерується при старті й друкується в термінал.
- Вебфайли лежать у web/. router/server.py:Handler віддає UI та API. Проєкт і профіль зберігаються через POST /api/project та /api/model; POST /api/start запускає/поновлює задачу, POST /api/stop просить зупинити її. POST потребує локального bearer-токена.
- Проєкт задає ціль, кореневу папку, команди перевірки, ліміти та параметри виконання. Engine.start() перевіряє конфігурацію і запускає один фоновий потік _execute(). Workspace створює робочу копію та checkpoint-и; наприкінці зміни контрольовано публікуються. Опційно використовується Git worktree.
- benchmarks/run_lowforge.py запускає справжній Engine на fixture. Це benchmark runner, не CLI для користувацької розробки. main.py не приймає задачу з командного рядка.

## 2. Життєвий цикл задачі

1. Engine.start() перевіряє проєкт, наявність хоча б однієї команди перевірки, активні профілі потрібних ролей і, за Docker sandbox, доступність Docker.
2. _execute() створює Router. Якщо ввімкнений model_preflight, виконується короткий виклик ролі code. Планування відбувається лише якщо fast_path вимкнений, існує роль plan і план ще не збережений. План містить 1–12 рядків, валідація обмежена трьома спробами.
3. Створюються Workspace, початковий snapshot і checkpoint. Для репозиторію до 12 файлів initial_observations() може завантажити невеликі файли коду в контекст.
4. Основний цикл викликає Router.complete('code', ...). Відповідь містить JSON action contract із діями read/search/symbols/write/write_chunk/edit/delete/lsp/mcp та прапорцями verify/finish. До 12 дій застосовуються послідовно.
5. Число кроків обмежує max_steps, кількість модельних викликів — max_calls і Router.limit. Зупиняють цикл finish, успішне завершення staged work, зупинка користувача, ліміти, помилка провайдера, чотири кроки без прогресу або повтор однакової дії на незмінному дереві. Необовʼязковий другий прохід (`second_pass`, `router/second_pass.py`) перевіряє готову зміну новою розмовою: він має власний ліміт max_calls, а ліміти ціни й часу спільні; перше рішення зберігається в `first_pass/` робочої папки запуску й публікується, якщо другий прохід не дав кращого.
6. benchmark_stages додає host-side entry checks і перевірку поточного етапу після редагування, verify або finish. Це команди, не фіксовані виклики моделі.
7. finish=true запускає Verification.run_all(final=True). Після невдачі звичайний режим допускає до двох repair-turn. Опційний review використовує окрему роль review. При publish_approval система чекає рішення користувача. Зміна дерева після перевірки блокує публікацію.

Фіксованої кількості API-запитів немає. Preflight і planner необов’язкові; основні запити залежать від кількості кроків. Retry, structured-output fallback, продовження обрізаної відповіді, review, supervisor і ремонт додають запити в межах бюджету.

## 3. Контекст і бюджети

- router/workspace.py:files() рекурсивно обходить дерево у стабільному порядку, ігнорує приватні/службові шляхи, посилання та кеші. Папки `dist`, `build`, `venv`, `target`, `obj`, `coverage` не відкидаються цілком: до проєкту входять їхні файли, які збережені в git або лежать поруч із кодом і не ігноруються git. Межі: 30 000 файлів, 256 MiB разом, 2 MiB на текстовий файл (512 KiB на JSON, HTML і CSS), 16 MiB на інший ресурс.
- Workspace.index() створює обмежену карту символів/імпортів, а не додає повний вміст репозиторію: Python AST, JS/TS оголошення, HTML IDs, API/schema/config символи, SQL-таблиці й заголовки документації. Ліміт залежить від resource_profile: 5 000, 12 000 або 24 000 символи.
- Модель бачить список файлів та індекс, а релевантні джерела отримує через read з діапазонами рядків, search, symbols, LSP або MCP. Workspace.search() упорядковує збіги за релевантністю запиту. Тому upstream-запити часто містять вибрані уривки, а не всі файли.
- initial_observations() preload-ить лише малий кодовий проєкт до 12 файлів і загального розміру 8 000 символів; файли, які змінює redaction, пропускаються. Нові/прочитані файли мають пріоритет у контексті.
- context.fit_context() намагається вкластися у 80% символьного та байтового бюджету. Input оцінюється приблизно як UTF-8 bytes / 3; також перевіряються context_chars і max_input_tokens, для жорсткої межі лишається резерв 512. Старі спостереження вилучаються. Часткові рядки мають явний маркер PARTIAL FILE; повний файл не видається за повний, якщо його обрізано. Етап може задавати фокусовані context_files.

## 4. Застосування правок і edit recovery

- providers.json_object() розбирає JSON без дублікатів ключів; protocol.decode_answer() нормалізує action contract. Доступні JSON object/schema та native submit_actions function call.
- Fast path protocol.fast_path_answer() підтримує SUMMARY: та завершені блоки FILE: path з code fence. Незакритий fence відхиляється. Блок стає дією write.
- Workspace.apply() підтримує write, write_chunk, edit, delete та інструментальні read/search/symbols/LSP/MCP. edit замінює тільки непорожній old, який зустрічається рівно один раз. Unified diff не є форматом дій моделі; diff генерується для перегляду змін.
- Неоднозначний edit кидає EditMatchError, batch не застосовується. Engine просить перечитати рядки та надіслати унікальний exact old. Для однакового fingerprint джерела й помилки recovery видається один раз.
- Помилки дій повертаються моделі як feedback. Чотири помилкові кроки завершують запуск. Fingerprint тієї самої дії на незмінному дереві виявляє повторний цикл і зупиняє його. Тести test_edit_recovery.py і test_edit_recovery_feedback.py перевіряють неоднозначні заміни, повтори та bounded stop.
- Workspace.capture_step() зберігає checkpoint; rollback_last() і rollback_to_step() дають відкотити робочу копію. Записи робляться через тимчасовий файл із подальшою атомарною заміною.

## 5. Перевірки та self-check

- Verification.static() парсить Python через ast.parse, перевіряє JSON, локальні ресурси HTML та запускає node --check для змінених JS. На фінальній перевірці статичний прохід охоплює дерево файлів. required_files і required_identifiers можуть додати structural checks.
- Команди перевірки задаються в проєкті. checks.detect() лише пропонує команди для unittest/pytest, dotnet, npm, Cargo і Go. run_checks() виконує збережені команди з timeout; Docker sandbox може використовувати --network=none, read-only bind mount та обмеження ресурсів.
- auto_verify запускає вибрані швидкі checks після змін. verify=true може запустити всі. Кожне свідчення прив’язується до fingerprint; зміна дерева під час перевірки анулює результат.
- Порожній список команд блокує старт. Успішна компіляція без тестового свідчення не позначається як поведінково перевірене завершення. Якщо є проєктні тести, код вимагає test runner на поточному fingerprint та пробує знайти runner автоматично. Якщо тестових файлів немає, можливі згенеровані тести з повних декларативних behavioral_test_specs.
- За compile-only перевірки legacy шлях може завершити задачу зі статусом done, але verification_status/completion_status лишаються unverified. Якщо налаштовано обов’язковий host final verifier, невдала перевірка блокує таку публікацію.

## 6. Провайдери, моделі та паралельність

- Router приймає профілі з ролями plan/code/review/supervisor, сортує за priority, а за adaptive routing може впорядковувати за локальними latency/failure/quality metrics. Профілі однієї ролі пробуються послідовно.
- providers.request() використовує Python urllib для HTTP(S). Connect timeout — 8 секунд; загальний timeout задається в профілі; streaming додатково має idle timeout. Redirect-и заборонені. Streaming декодує router/streaming.py.
- Chat Completions є основним API. router/responses.py перетворює payload та відповідь Responses API у спільний внутрішній формат. Валідація Responses вимагає stream=false та text/JSON response protocol.
- Повтори обмежені. Engine має retry paths для планувальника, помилок протоколу та ремонту після перевірок, з exponential backoff, jitter та Retry-After. Router.complete() переходить до наступного профілю, structured output має один tolerant-text fallback, обрізана code-відповідь допускає максимум два продовження у межах бюджету.
- Token usage сумується лише з provider usage.prompt_tokens і completion_tokens; cached input записується окремо. Якщо провайдер не повернув usage, точна кількість невідома. Локальна оцінка bytes/3 зберігається окремо.
- Один активний Engine task виконується в одному фоновому потоці. Модельні запити в основному циклі послідовні. Потік у Router._dispatch() потрібен для контролю timeout/cancel, це не паралельний виклик кількох моделей. Паралельного model fan-out у коді немає.
- router/mcp.py і router/lsp.py — інтегровані stdio-клієнти, активуються конфігурацією. router/provider_pause.py зберігає паузу endpoint/model. router/responses.py є API-адаптером runtime. Harness-сценарії в benchmarks не є паралельним runtime LowForge.

## 7. Структура директорій і ключові файли

    LowForge-v1.4/
    ├── main.py
    ├── router/          # backend і механізми виконання
    ├── web/             # локальний статичний інтерфейс
    ├── benchmarks/      # runner-и, scorer-и, fixtures, перевірки середовища
    ├── tests/            # offline unit/integration та UI tests
    ├── tools/dev/       # beta build і dev-команди
    ├── BUILDING.md
    └── документація/provenance

### Runtime-модулі

| Файл | Призначення |
|---|---|
| main.py | CLI-параметри, instance lock, створення Store/Engine/Server та завершення процесу. |
| router/__init__.py | Версія застосунку. |
| router/server.py | Loopback HTTP API, авторизація bearer-токеном, UI static assets і маршрути API. |
| router/engine.py | Валідація проєкту, task loop, planner/executor/review, етапи, repair і publication. |
| router/store.py | SQLite/WAL записи project/model/run/event, schema migration і recovery. |
| router/workspace.py | Snapshot, безпечний доступ до файлів, індекс, apply, checkpoint, rollback, publication. |
| router/context.py | Preload спостережень, історія, excerpts і compaction контексту. |
| router/protocol.py | JSON action contract, native function call і FILE-block fast path. |
| router/providers.py | Профілі провайдерів, HTTP/API, routing, retries, telemetry та token usage. |
| router/responses.py | Конвертація Responses API в спільну chat-подібну форму та назад. |
| router/schemas.py | JSON schemas для structured output. |
| router/streaming.py | SSE parsing, output caps та streaming result assembly. |
| router/telemetry.py | Безпечне вилучення і нормалізація полів запитів/відповідей. |
| router/redaction.py | Маскування секретів у тексті журналу/помилок. |
| router/checks.py | Виявлення й запуск команд, timeout/process kill, Docker sandbox. |
| router/verification.py | Статичні/behavioral checks, test evidence і fingerprint-и. |
| router/provider_pause.py | Збережена пауза для endpoint і model після provider signals. |
| router/gitops.py | Task worktree та користувацький Git commit для перевірених змін. |
| router/mcp.py | MCP stdio-клієнт, каталог інструментів і tool invocation. |
| router/lsp.py | LSP stdio-клієнт для символів і позицій у коді. |
| web/index.html | DOM-скелет дашборду. |
| web/app.js | UI, локальний API-клієнт і подання стану задач. |
| web/app.css | Візуальні стилі дашборду. |

### Benchmark і development файли

- benchmarks/run_lowforge.py — запускає справжній Engine на підготовленій задачі, фіксує метрики та snapshot.
- benchmarks/run_codex.py, run_claude.py, run_opencode.py — окремі адаптери зовнішніх harness для порівняльних запусків.
- benchmarks/run_luna_pair.py, run_matrix.py, run_extended.py, run_v13_paired_series.py, run_v133_old_readiness.py — paired, matrix, extended і legacy кампанії.
- benchmarks/score_task.py, baseline_acceptance.py, hidden_acceptance.py, compare.py — acceptance scoring та порівняння результатів.
- benchmarks/prepare.py, verify_prepared.py, record_run.py, profile_workspace.py — підготовка, аудит і реєстрація задач та вимірювання workspace.
- benchmarks/safe_environment.py, network_preflight.py, audit_environment.py, audit_integrity.py, audit_swift_snapshot.py — перевірки мережі та цілісності середовища.
- benchmarks/strata_responses_bridge.py, native_responses_bridge.py, anthropic_protocol.py — bridge/protocol код для benchmark-експериментів, поза main runtime.
- Інші benchmarks/*.py — fixture generators, звітність/rescoring, SSE/network probes та допоміжні утиліти кампаній.
- benchmarks/container-bench/ — Docker image/build context, container runners та isolation checks.
- benchmarks/fixtures/ — підготовлені репозиторії для окремих benchmark задач.
- tests/test_edit_recovery.py і tests/test_edit_recovery_feedback.py — offline tests точного edit recovery та зупинки повторів.
- Інші tests/test_*.py — offline перевірки API, router, workspace, context, verification, budgets, MCP/LSP, streaming і benchmark tooling; tests/ui_e2e.js — UI E2E.
- tools/dev/build_beta.py — пакує application-файли з Git і генерує START.bat, README та build manifest; вимагає чистого checkout.
- tools/dev/lowforge-dev.ps1 — команди status/start/check для локальної розробницької Git-гілки.
- tools/dev/run_tests.py — запускає кожен tests/test_*.py окремим процесом pytest, кілька одночасно (`-j N`); решта аргументів іде до pytest.
- tools/dev/run_offline_container.ps1 — запуск контейнерної offline перевірки.