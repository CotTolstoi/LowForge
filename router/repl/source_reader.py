"""Host-side source reads with an explicit response budget."""
from ..workspace import safe

READ_BUDGET = 32_000


def read_files(root, paths, start_line=None, end_line=None):
    resolved = [(name, safe(root, name)) for name in dict.fromkeys(paths)]
    sections, omitted = [], []
    continuation = ""
    for name, path in resolved:
        try:
            if not path.is_file():
                raise ValueError("Expected a regular file")
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as error:
            raise ValueError(f"Cannot read {name}: {type(error).__name__}") from error
        start = start_line or 1
        end = min(end_line or len(lines), len(lines))
        header = f"--- {name} ---\n"
        numbered = [f"{n}: {lines[n-1]}\n" for n in range(start, end + 1)]
        section = header + "".join(numbered)
        # Reserve room for the omission list and an oversized-file continuation.
        available = READ_BUDGET - sum(map(len, sections)) - (
            len(repr(list(dict.fromkeys(paths)))) + 512)
        if len(section) <= available:
            sections.append(section)
        elif sections:
            omitted.append(name)
        else:
            section = header
            for n, line in enumerate(numbered, start):
                if len(section) + len(line) > available:
                    if n == start:
                        raise ValueError(f"{name}:{n} exceeds the budget for a single numbered line")
                    continuation = f"\nremaining_lines: {name}, start_line={n}, end_line={end}. Call read_files again.\n"
                    break
                section += line
            sections.append(section)
    note = f"\nomitted_due_to_budget: {omitted!r}. Call read_files again for these paths.\n" if omitted else ""
    return "".join(sections) + continuation + note
