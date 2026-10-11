"""Экспорт описания API (OpenAPI) в docs/openapi.json и краткой таблицы методов в docs/api.md (раздел 22)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ("common", "coordinator", "agent", "mock"):
    sys.path.insert(0, str(ROOT / sub))

from lc_coordinator.app import create_app  # noqa: E402
from lc_coordinator.security import Settings  # noqa: E402

ROLE_HINT = {
    ("GET", "viewer"): "viewer", ("POST", "operator"): "operator",
}


def main() -> None:
    app = create_app(Settings(session_secret="doc"), background=False)
    spec = app.openapi()
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs" / "openapi.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    rows = []
    for path, ops in sorted(spec["paths"].items()):
        for method, op in ops.items():
            rows.append((path, method.upper(), op.get("summary", ""), ", ".join(op.get("tags", []))))
    md = ["# Справочник HTTP API (авто-сгенерирован из OpenAPI)", "",
          "Полная спецификация: [`openapi.json`](openapi.json); интерактивная — `/api/docs` на работающем координаторе.", "",
          "| Метод | Путь | Группа |", "|---|---|---|"]
    md += [f"| `{m}` | `{p}` | {t} |" for p, m, _s, t in rows]
    (ROOT / "docs" / "api-reference.md").write_text("\n".join(md) + "\n", encoding="utf-8", newline="\n")
    print(f"методов: {len(rows)}")


if __name__ == "__main__":
    main()
