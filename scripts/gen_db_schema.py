"""Генерирует docs/db-schema.md (ER-диаграмма и описание таблиц) из моделей SQLAlchemy: документ не расходится с кодом.

    python scripts/gen_db_schema.py --write
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ("common", "coordinator", "agent", "mock"):
    sys.path.insert(0, str(ROOT / sub))

from lc_coordinator.models import Base  # noqa: E402

HEADER = """# Схема базы данных

Документ **генерируется** из моделей (`coordinator/lc_coordinator/models.py`) командой
`python scripts/gen_db_schema.py --write`; тест `tests/unit/test_docs.py` проверяет, что он актуален.
Миграции Alembic: `coordinator/lc_coordinator/migrations/versions/` (`0001` — схема, `0002` — `retry_ids`, `0003` — `leased_at`).
Все моменты времени — `timestamptz` (UTC). PostgreSQL — единственный источник достоверного состояния.

Уникальные ограничения, защищающие от дублей (раздел 17): `items(job_id, external_id)`,
`range_chunks(job_id, range_start, range_end)`, `files(download_id, storage_path)`, а также
`downloads(item_id, attempt)` и `media_metadata(item_id)`.

"""


def _type(col) -> str:
    t = str(col.type).split("(")[0].replace(" ", "_").replace("WITH_TIME_ZONE", "TZ")
    return t or "TEXT"


def document() -> str:
    tables = sorted(Base.metadata.tables.values(), key=lambda t: t.name)
    out = [HEADER, "## ER-диаграмма\n", "```mermaid", "erDiagram"]
    rels = sorted({f"    {fk.column.table.name} ||--o{{ {t.name} : \"{fk.parent.name}\"" for t in tables for fk in t.foreign_keys})
    out.extend(rels)
    for t in tables:
        out.append(f"    {t.name} {{")
        for c in t.columns:
            tags = []
            if c.primary_key:
                tags.append("PK")
            if c.foreign_keys:
                tags.append("FK")
            out.append(f"        {_type(c)} {c.name}" + (f" {','.join(tags)}" if tags else ""))
        out.append("    }")
    out.append("```\n")
    out.append("## Таблицы\n")
    for t in tables:
        out.append(f"### `{t.name}`\n")
        out.append("| Колонка | Тип | Null | Ключ / ссылка |")
        out.append("|---|---|---|---|")
        for c in t.columns:
            key = []
            if c.primary_key:
                key.append("PK")
            for fk in c.foreign_keys:
                key.append(f"→ {fk.column.table.name}.{fk.column.name}")
            out.append(f"| `{c.name}` | {_type(c)} | {'да' if c.nullable else 'нет'} | {' '.join(key)} |")
        extra = []
        from sqlalchemy import CheckConstraint, UniqueConstraint
        for con in sorted(t.constraints, key=lambda x: str(x.name)):
            if isinstance(con, UniqueConstraint):
                extra.append(f"UNIQUE `{con.name}` ({', '.join(c.name for c in con.columns)})")
            elif isinstance(con, CheckConstraint) and con.name:
                extra.append(f"CHECK `{con.name}`")
        for ix in sorted(t.indexes, key=lambda x: x.name):
            extra.append(f"INDEX `{ix.name}` ({', '.join(c.name for c in ix.columns)})")
        if extra:
            out.append("\nОграничения и индексы: " + "; ".join(extra))
        out.append("")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    doc = document()
    if "--write" in sys.argv:
        p = ROOT / "docs" / "db-schema.md"
        p.write_text(doc, encoding="utf-8", newline="\n")
        print(f"записано: {p} ({len(Base.metadata.tables)} таблиц)")
    else:
        print(doc)
