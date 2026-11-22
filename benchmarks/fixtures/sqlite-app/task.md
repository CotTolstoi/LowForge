# Benchmark task: SQLite task store

Implement the functions in `todo_store.py`: `add_task(path, title) -> int`, `list_tasks(path) -> list[dict]`, and `set_done(path, task_id, done=True) -> bool`. Initialize the database schema on every public call; trim titles and reject empty ones with ValueError; store completion as an integer; return tasks ordered by ID with fields id/title/done; return false when set_done references a missing task. Use parameterized SQL and close every connection. The acceptance tests are in `tests/`.

Acceptance: `python -m unittest discover -s tests -v` passes using only the standard library.
