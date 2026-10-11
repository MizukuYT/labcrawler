# Диаграмма состояний задания

Диаграмма **генерируется** из таблицы переходов `JOB_TRANSITIONS` (`common/lc_common/states.py`) командой
`python scripts/gen_state_diagram.py --write`; тест `tests/unit/test_docs.py` проверяет, что файл актуален.

Правило: завершённое задание (`completed`, `failed`) нельзя вернуть в `running` без явной операции — «перезапуск»
(новая попытка) либо «повторить ошибочные» (только из `completed`). Остановленное (`stopped`) сохраняет контрольные
точки блоков и может быть возобновлено.

```mermaid
stateDiagram-v2
    [*] --> created
    created --> validating: запуск (start)
    validating --> running: конфигурация корректна (validated)
    validating --> failed: конфигурация некорректна (validation_failed)
    running --> failed: критическая ошибка (fail)
    running --> completed: диапазон/условие завершены (finish)
    running --> pausing: мягкая пауза (pause)
    running --> stopping: немедленная остановка (stop)
    pausing --> failed: критическая ошибка (fail)
    pausing --> paused: текущие блоки завершены (paused_done)
    pausing --> stopping: немедленная остановка (stop)
    paused --> running: возобновить (resume)
    paused --> stopping: немедленная остановка (stop)
    stopping --> failed: критическая ошибка (fail)
    stopping --> stopped: активные операции отменены (stopped_done)
    stopped --> created: перезапуск (новая попытка) (restart)
    stopped --> running: возобновить (resume)
    completed --> created: перезапуск (новая попытка) (restart)
    completed --> running: повтор ошибочных (retry)
    failed --> created: перезапуск (новая попытка) (restart)
    completed --> [*]
```
