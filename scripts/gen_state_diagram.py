"""Генерирует диаграмму состояний задания (Mermaid) из JOB_TRANSITIONS: документ не расходится с кодом.

    python scripts/gen_state_diagram.py            # печатает диаграмму
    python scripts/gen_state_diagram.py --write    # обновляет docs/diagrams/job-states.md
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "common"))

from lc_common.states import JOB_TRANSITIONS, TERMINAL, JobState  # noqa: E402

EVENT_RU = {
    "start": "запуск", "validated": "конфигурация корректна", "validation_failed": "конфигурация некорректна",
    "pause": "мягкая пауза", "paused_done": "текущие блоки завершены", "resume": "возобновить",
    "stop": "немедленная остановка", "stopped_done": "активные операции отменены", "finish": "диапазон/условие завершены",
    "fail": "критическая ошибка", "restart": "перезапуск (новая попытка)", "retry": "повтор ошибочных",
}

HEADER = """# Диаграмма состояний задания

Диаграмма **генерируется** из таблицы переходов `JOB_TRANSITIONS` (`common/lc_common/states.py`) командой
`python scripts/gen_state_diagram.py --write`; тест `tests/unit/test_docs.py` проверяет, что файл актуален.

Правило: завершённое задание (`completed`, `failed`) нельзя вернуть в `running` без явной операции — «перезапуск»
(новая попытка) либо «повторить ошибочные» (только из `completed`). Остановленное (`stopped`) сохраняет контрольные
точки блоков и может быть возобновлено.

"""


def diagram() -> str:
    lines = ["```mermaid", "stateDiagram-v2", f"    [*] --> {JobState.created.value}"]
    for (src, ev), dst in sorted(JOB_TRANSITIONS.items(), key=lambda kv: (list(JobState).index(kv[0][0]), kv[0][1])):
        lines.append(f"    {src.value} --> {dst.value}: {EVENT_RU.get(ev, ev)} ({ev})")
    for s in sorted(TERMINAL, key=lambda x: list(JobState).index(x)):
        if s == JobState.completed:
            lines.append(f"    {s.value} --> [*]")
    lines.append("```")
    return "\n".join(lines) + "\n"


def document() -> str:
    return HEADER + diagram()


if __name__ == "__main__":
    out = document()
    if "--write" in sys.argv:
        p = ROOT / "docs" / "diagrams" / "job-states.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(out, encoding="utf-8", newline="\n")
        print(f"записано: {p}")
    else:
        print(out)
