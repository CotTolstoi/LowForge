# LowForge v1.7.14 Docker REPL

REPL потребує Python 3.11+, Linux процесу оркестратора й локального Docker Engine, який бачить ту саму файлову систему для bind mount та Unix-сокетів. `tools/repl/Dockerfile` також додає Node.js 22 LTS (`ARG NODE_IMAGE=node:22-slim`) для JS/Node.js перевірок у REPL-контейнері. У Windows запускайте оркестратор у налаштованому Linux або WSL середовищі з доступним Docker. Native Windows Python у цьому середовищі не надає необхідного Unix-сокета. Для WSL спочатку перевірте спільні шляхи командою smoke нижче.

```sh
docker build -f tools/repl/Dockerfile -t lowforge-repl:1.7.14-wsl .
python -m tools.repl.smoke_session --image lowforge-repl:1.7.14-wsl
LOWFORGE_REPL_IMAGE=lowforge-repl:1.7.14-wsl python main.py
```

Якщо локальний базовий образ уже має pytest 8.4.2, його можна використати для збірки без мережі.

```sh
docker build --pull=false --network=none \
  --build-arg REPL_BASE=lowforge-bench-agent:2026-10-22 \
  -f tools/repl/Dockerfile -t lowforge-repl:1.5-dev .
```

- За замовчуванням LowForge шукає каталог `Skills` поруч із `LowForge-v1.5`. `LOWFORGE_REPL_SKILLS` дозволяє вказати інший каталог. До сесії копіюються звичайні файли `*.md` з безпечними іменами. `lf.skills.list()` повертає назви й описи, а `lf.skills.load(name)` читає вміст на запит.
- `LOWFORGE_REPL_EXPLORATION_LIMIT` задає поріг повідомлення про читання без правок. Типове значення становить 5.
- `LOWFORGE_PATCH_GATE_REASONING` (експериментально, типово `0` — вимкнено): після стількох токенів міркувань без жодної правки дослідження закривається і модель має подати правку. Для порівняння A/B: `12000`.
- Профілі з нативними інструментами додають `py_repl` і `py_poll` поряд із `submit_actions`. Текстові профілі передають виклик як об’єкт з полями `tool` і `arguments`. Налаштування `reasoning_effort` лишається властивістю профілю моделі.
- Звичайний цикл доступний, коли `LOWFORGE_REPL_IMAGE` не задано. Режим REPL потребує інтерактивного циклу з кількома викликами.

Робоча копія й каталог навичок доступні в контейнері лише для читання. Контейнер працює без мережі, від непривілейованого користувача з 2 CPU, 1 GiB і лімітом 64 процеси. Провайдер, налаштовані LSP та дозволені MCP сервери працюють на хості. `repl.sock` приймає команди REPL, а `host_rpc.sock` обслуговує дозволені MCP і LSP операції. Docker socket у REPL контейнері відсутній.

Усі правки проходять через звичайні пакети дій LowForge. Fast Gate виконує синхронну перевірку `ast.parse` (блокуюча) та `ruff` bug-rules (`E9,F63,F7,F82,B006,B007,B015`, неблокуюча); встановіть `ruff` у WSL host venv та перевірте командою `python -m tools.repl.check_host_tools`. Пост-патч LSP діагностика вимкнена за замовчуванням (`LOWFORGE_PATCH_LSP=0`) і вмикається через `LOWFORGE_PATCH_LSP=1`. `lf.test.run()` повертає JUnit підсумок з посиланням на повний лог, а `py_poll` отримує результат `lf.test.start()`. Для завершення фази з тестами потрібен повний актуальний прогін pytest. Якщо під час стартового збору тестів немає, діють Fast Gate і smoke імпорти. Артефакти REPL зберігаються в каталозі `repl/artifacts` відповідного запуску.

Smoke сценарій використовує локальні тестові LSP і MCP сервери та підставний транспорт провайдера. Він перевіряє обидва Unix-сокети, монтування, відновлення демона, збереження SQLite і повний цикл правки та перевірки. Для модульних тестів використовуйте `python -m pytest -q tests/test_repl_foundations.py`.

Статична перевірка нових модулів і smoke сценарію: `python -m mypy --config-file tools/repl/mypy.ini`.
