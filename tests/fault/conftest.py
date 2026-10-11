"""Фикстуры тестов отказоустойчивости: агент отдельным процессом (можно убить/заморозить)."""
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from tests.integration.test_agent_runner import Fleet  # noqa: F401
from tests.integration.test_agent_runner import conf_mock, fleet  # noqa: F401
from tests.integration.conftest import live_coord, wait_for  # noqa: F401


class AgentProc:
    """Настоящий процесс агента: `python -m lc_agent …`."""

    def __init__(self, fleet_obj, name: str, tmp: Path):
        self.name = name
        st = tmp / name
        st.mkdir(parents=True, exist_ok=True)
        tok = st / "enroll.token"
        tok.write_text(fleet_obj.tokens.get(name, ""), encoding="utf-8")
        cmd = [sys.executable, "-m", "lc_agent", "--coordinator", str(fleet_obj.live), "--name", name,
               "--state-dir", str(st / "state"), "--storage", str((st / "storage").resolve())]
        if fleet_obj.tokens.get(name):
            cmd += ["--enroll-token-file", str(tok)]
        env = {**os.environ, "LC_LOG_LEVEL": "WARNING"}
        self.log = open(st / "agent.log", "wb")
        self.proc = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT, env=env)
        self.ps = psutil.Process(self.proc.pid)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def tree(self):
        """Лаунчер venv в Windows запускает настоящий интерпретатор дочерним процессом: действуем на всё дерево."""
        try:
            return [self.ps] + self.ps.children(recursive=True)
        except psutil.Error:
            return [self.ps]

    def kill(self):
        for p in self.tree():                  # аналог kill -9
            try:
                p.kill()
            except psutil.Error:
                pass
        self.proc.wait(timeout=10)

    def freeze(self):
        for p in self.tree():                  # аналог SIGSTOP
            p.suspend()

    def thaw(self):
        for p in self.tree():                  # аналог SIGCONT
            try:
                p.resume()
            except psutil.Error:
                pass

    def close(self):
        try:
            if self.alive() or self.tree():
                self.kill()
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.log.close()


@pytest.fixture()
def procs():
    items = []
    yield items
    for p in items:
        p.close()
