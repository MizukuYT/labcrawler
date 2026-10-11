"""Документация не расходится с кодом: диаграмма состояний, ссылки матрицы тестов, файлы состава поставки."""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def test_job_state_diagram_is_up_to_date():
    from gen_state_diagram import document

    on_disk = (ROOT / "docs" / "diagrams" / "job-states.md").read_text(encoding="utf-8")
    assert on_disk == document(), "обновите: python scripts/gen_state_diagram.py --write"


def _test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_every_reference_in_test_matrix_exists():
    text = (ROOT / "docs" / "test-matrix.md").read_text(encoding="utf-8")
    refs = set(re.findall(r"`(tests/[\w/]+\.py)::(test_\w+)`", text))
    assert len(refs) > 60
    missing = []
    for file, name in sorted(refs):
        p = ROOT / file
        if not p.exists() or name not in _test_names(p):
            missing.append(f"{file}::{name}")
    assert not missing, missing


def test_deliverables_exist():
    for rel in ("docs/architecture.md", "docs/api.md", "docs/install.md", "docs/operator-guide.md", "docs/limitations.md",
                "docs/diagrams/components.md", "docs/diagrams/lease-sequence.md", "docs/diagrams/job-states.md",
                "docs/test-matrix.md", "docs/openapi.json", "deploy/compose.demo.yml", "deploy/Dockerfile",
                "coordinator/lc_coordinator/migrations/versions/0001_initial_schema.py", "scripts/demo.py"):
        assert (ROOT / rel).exists(), rel


def test_openapi_export_is_current():
    import json

    from lc_coordinator.app import create_app
    from lc_coordinator.security import Settings

    spec = create_app(Settings(session_secret="doc"), background=False).openapi()
    on_disk = json.loads((ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    assert set(on_disk["paths"]) == set(spec["paths"]), "обновите: python scripts/export_openapi.py"


def test_spec_api_paths_are_all_implemented():
    """Минимальный набор методов из раздела 16 спецификации."""
    from lc_coordinator.app import create_app
    from lc_coordinator.security import Settings

    paths = create_app(Settings(session_secret="doc"), background=False).openapi()["paths"]
    norm = {re.sub(r"\{[^}]+\}", "{}", p): set(ops) for p, ops in paths.items()}
    required = {
        ("POST", "/api/jobs"), ("GET", "/api/jobs"), ("GET", "/api/jobs/{}"), ("POST", "/api/jobs/{}/start"),
        ("POST", "/api/jobs/{}/pause"), ("POST", "/api/jobs/{}/resume"), ("POST", "/api/jobs/{}/stop"),
        ("GET", "/api/jobs/{}/items"), ("GET", "/api/jobs/{}/events"), ("POST", "/api/workers/register"),
        ("POST", "/api/workers/{}/heartbeat"), ("POST", "/api/workers/{}/lease"), ("POST", "/api/workers/{}/progress"),
        ("POST", "/api/workers/{}/complete"), ("POST", "/api/workers/{}/fail"), ("GET", "/api/workers"),
        ("GET", "/api/workers/{}"), ("PATCH", "/api/workers/{}"), ("GET", "/api/workers/{}/metrics"),
    }
    for method, path in required:
        assert method.lower() in norm.get(path, set()), (method, path)


def test_db_schema_doc_is_up_to_date():
    from gen_db_schema import document

    on_disk = (ROOT / "docs" / "db-schema.md").read_text(encoding="utf-8")
    assert on_disk == document(), "обновите: python scripts/gen_db_schema.py --write"
    for t in ("users", "roles", "user_roles", "workers", "worker_metrics", "jobs", "job_workers", "range_chunks", "items",
              "media_metadata", "downloads", "files", "events", "audit_log"):
        assert f"### `{t}`" in on_disk
