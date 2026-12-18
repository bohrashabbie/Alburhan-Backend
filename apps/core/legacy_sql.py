"""Read the previous system's database dump (a phpMyAdmin .sql file) without a MySQL server.

    tables = read_dump("u309717531_alburhan.sql")
    tables.rows("sales")  # [{"id": "1", "reference_no": "inv-1", ...}, ...]

Every value comes back as text, or None for NULL, exactly as the dump holds it.
"""

import re
from pathlib import Path

_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "Z": "\x1a"}
_INSERT = re.compile(r"INSERT INTO `(\w+)` \(([^)]*)\) VALUES\s*")


def _values(text: str, i: int) -> tuple[list[list[str | None]], int]:
    """The rows of one INSERT, starting at its first "(", up to the closing ";"."""
    rows = []
    while True:
        while text[i] in " \n\r\t,":
            i += 1
        if text[i] == ";":
            return rows, i + 1
        if text[i] != "(":
            raise ValueError(f"Unexpected text in the dump: {text[i : i + 60]!r}")
        i += 1
        row: list[str | None] = []
        while True:
            while text[i] in " \n\r\t":
                i += 1
            if text[i] == "'":
                i += 1
                parts = []
                while True:
                    char = text[i]
                    if char == "\\":
                        following = text[i + 1]
                        parts.append(_ESCAPES.get(following, following))
                        i += 2
                    elif char == "'":
                        if text[i + 1] == "'":
                            parts.append("'")
                            i += 2
                        else:
                            i += 1
                            break
                    else:
                        end = i
                        while text[end] not in "\\'":
                            end += 1
                        parts.append(text[i:end])
                        i = end
                row.append("".join(parts))
            else:
                end = i
                while text[end] not in ",)":
                    end += 1
                token = text[i:end].strip()
                row.append(None if token == "NULL" else token)
                i = end
            while text[i] in " \n\r\t":
                i += 1
            if text[i] == ",":
                i += 1
                continue
            i += 1  # ")"
            break
        rows.append(row)


class Dump:
    def __init__(self, tables: dict[str, tuple[list[str], list[list[str | None]]]]):
        self.tables = tables

    def rows(self, table: str) -> list[dict[str, str | None]]:
        columns, rows = self.tables.get(table, ([], []))
        return [dict(zip(columns, row, strict=False)) for row in rows]

    def by_id(self, table: str) -> dict[str, dict[str, str | None]]:
        return {row["id"]: row for row in self.rows(table)}

    def count(self, table: str) -> int:
        return len(self.tables.get(table, ([], []))[1])


def read_dump(path: str | Path) -> Dump:
    text = Path(path).read_text(encoding="utf-8")
    tables: dict[str, tuple[list[str], list[list[str | None]]]] = {}
    for match in _INSERT.finditer(text):
        columns = [name.strip(" `") for name in match.group(2).split(",")]
        rows, _end = _values(text, match.end())
        found = tables.setdefault(match.group(1), (columns, []))
        found[1].extend(rows)
    return Dump(tables)
