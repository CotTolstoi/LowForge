"""English task contracts and generated fixtures for both benchmark modes."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
MODE1 = ('py-bugfix', 'web-ui', 'dotnet-client', 'sqlite-app',
         'large-function', 'rename-callers', 'add-parameter')
MODE2 = ('autonomous-cli', 'autonomous-api', 'autonomous-site', 'autonomous-auth')
TASKS = {
    'large-function': '''Fix shipping_cost in shipping/rates.py: orders of at least 100 have free shipping; smaller nonnegative orders cost 7.5. Negative totals must raise ValueError. Preserve all other modules and public signatures. Run the tests.''',
    'rename-callers': '''Rename normalize_name in names.py to canonical_name and update all production callers. Preserve its trim-and-lowercase behavior. Remove the old production symbol. Keep the application working and run the tests.''',
    'add-parameter': '''Add keyword-only separator to join_names in names.py, defaulting to ", ". Preserve existing callers. Update the unit tests in test_names.py to cover the default, a custom separator, and empty input. Run the tests.''',
    'autonomous-cli': '''Create a Python standard-library task manager. Entry point: python app.py --db PATH COMMAND. Commands: add TITLE, list, done ID, delete ID. Emit one JSON value to stdout. add returns {"id":integer,"title":trimmed title,"done":false}; list returns an ID-ordered array of those objects; done and delete return {"ok":boolean}. Reject blank titles and invalid IDs with a nonzero exit code and an English error on stderr. Persist state across processes in SQLite at --db. Include unit tests and README usage instructions. Run your tests. Complete the whole application autonomously.''',
    'autonomous-api': '''Create a Python standard-library REST task API. Entry point: python server.py --port PORT --db PATH; bind 127.0.0.1. GET /health returns {"ok":true}. POST /tasks with JSON {"title":string} returns status 201 and {"id":integer,"title":trimmed string,"done":false}. GET /tasks returns an ID-ordered JSON array. PATCH /tasks/ID with {"done":boolean} returns the updated object or 404. Invalid JSON, blank titles, non-string titles, and non-boolean done values return 400 JSON errors. Use parameterized SQLite queries, persist across restarts, and include and run tests. Document startup. Complete autonomously.''',
    'autonomous-site': '''Create a responsive static contact site in index.html, styles.css, and app.js with no external dependencies. Include a heading, accessible form with labels Name, Email, Message and a Send button. Require a nonblank trimmed name, valid email, and a message of at least 10 non-whitespace characters. Display accessible inline validation errors. After valid submission show "Thank you" in a role=status element without navigation or a network request; reset the form. Support keyboard submission and 360px and 1280px widths without horizontal overflow. Add and run tests and document usage. Complete autonomously.''',
    'autonomous-auth': '''Create a Python standard-library web app with a static frontend and SQLite authentication. Entry: python server.py --port PORT --db PATH, bind 127.0.0.1. GET /health returns {"ok":true}. JSON endpoints: POST /api/register {"username":string,"password":string} returns 201; trim usernames, require at least 3 characters and passwords of at least 8 characters, reject duplicates with 409 and invalid input with 400. POST /api/login with those fields returns 200 and an HttpOnly SameSite=Lax session cookie, or 401. GET /api/me returns {"username":string} for the session or 401. POST /api/logout invalidates the session and returns 200. Store salted password hashes, never plaintext passwords. Serve / with accessible Register and Login forms labeled Username and Password, show the signed-in username and a Logout button. Include responsive CSS, tests, and README. Run tests and complete autonomously.''',
}
UKRAINIAN = {
    'py-bugfix': 'Виправте src/cart.py, щоб наявний API total_cents(items) використовував десяткову арифметику для цін, заданих рядками або цілими числами. Точно підсумуйте кожну ціну, помножену на кількість, а тоді округліть загальну суму до центів за звичайним правилом half-up. Для відсутньої, нескінченної, NaN або від’ємної ціни та для недодатної або нецілої кількості піднімайте ValueError. Збережіть підтримку цілих числових цін і публічну назву функції. Запустіть незалежні тести в tests/. Критерії: усі тести проходять, API лишається total_cents(items), сторонні залежності не додаються.',
    'large-function': 'Виправте shipping_cost у shipping/rates.py: для замовлень від 100 доставка безкоштовна; для менших невід’ємних сум вона коштує 7.5. Для від’ємних сум має виникати ValueError. Збережіть решту модулів і публічні сигнатури. Запустіть тести.',
    'rename-callers': 'Перейменуйте normalize_name у names.py на canonical_name та оновіть усі виклики у робочому коді. Збережіть обрізання пробілів і перетворення до нижнього регістру. Видаліть старий символ із робочого коду. Збережіть працездатність застосунку та запустіть тести.',
    'add-parameter': 'Додайте до join_names у names.py параметр separator, доступний лише за ім’ям, зі значенням за замовчуванням ", ". Збережіть наявні виклики. Оновіть модульні тести у test_names.py для стандартного й довільного роздільника та порожнього вводу. Запустіть тести.',
}


def write(folder, name, text):
    target = folder / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def generate():
    catalog = json.loads((ROOT/'tasks.json').read_text(encoding='utf-8'))
    for task, prompt in TASKS.items():
        folder = ROOT/'fixtures'/task
        folder.mkdir(parents=True, exist_ok=True)
        write(folder, 'task.md', prompt+'\n')
        if task == 'large-function':
            write(folder,'shipping/__init__.py','')
            write(folder,'shipping/rates.py','def shipping_cost(total):\n    return 7.5\n')
            for i in range(110):
                write(folder, f'catalog/item_{i:03}.py', f'ITEM_ID = {i}\n')
        elif task == 'rename-callers':
            write(folder,'names.py','def normalize_name(value):\n    return value.strip().lower()\n')
            for name in ('greeting','account','exporter'):
                write(folder,name+'.py','from names import normalize_name\n\ndef render(value):\n    return normalize_name(value)\n')
        elif task == 'add-parameter':
            write(folder,'names.py','def join_names(names):\n    return ", ".join(names)\n')
            write(folder,'app.py','from names import join_names\n\ndef render():\n    return join_names(["Ada", "Linus"])\n')
            write(folder,'test_names.py','import unittest\nfrom names import join_names\n\nclass NameTests(unittest.TestCase):\n    def test_default(self):\n        self.assertEqual(join_names(["A", "B"]), "A, B")\n')
        else:
            write(folder,'README.md','Implement the contract in task.md using only the stated dependencies.\n')
        # Hidden tests stay outside this directory and are never sent to an agent.
        command = '{python} -m compileall -q .'
        if task == 'add-parameter':
            command = '{python} -m unittest discover -p test_names.py -v'
        spec = {'id':task,'category':'autonomous' if task in MODE2 else 'edit',
            'stack':'web' if task == 'autonomous-site' else 'python','weight':1,
            'fixture':'fixtures/'+task,'task_file':'task.md','acceptance_command':command,
            'acceptance':['Independent hidden acceptance tests must pass.']}
        catalog['tasks'] = [row for row in catalog['tasks'] if row['id'] != task] + [spec]
    (ROOT/'tasks.json').write_text(json.dumps(catalog,indent=2)+'\n',encoding='utf-8')


if __name__ == '__main__':
    generate()
