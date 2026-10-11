"""Политика команд SSH-шлюза (раздел 11.4: «команды повышенного риска должны контролироваться политиками доступа»).

Это эшелон защиты в глубину, а не песочница: основной контур — только администраторы, ограниченная системная
учётная запись на сервере, короткие сессии и полный аудит. Чёрный список не может быть исчерпывающим.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_LINE = 1000


@dataclass(frozen=True)
class Decision:
    allowed: bool
    rule: str = ""
    message: str = ""


# (идентификатор правила, регулярное выражение, сообщение)
RULES: list[tuple[str, str, str]] = [
    ("rm_root", r"\brm\b(?=[^|;&]*\s-[a-zA-Z]*[rRfF])[^|;&]*\s(/|/\*|~|~/|\$HOME|\*|\.\.?/?)(\s|$)",
     "рекурсивное удаление корня/домашнего каталога запрещено"),
    ("rm_no_preserve", r"--no-preserve-root", "запрещено отключать защиту корня"),
    ("mkfs", r"\b(mkfs(\.\w+)?|mke2fs|wipefs|fdisk|sfdisk|parted|mkswap)\b", "работа с файловыми системами/разделами запрещена"),
    ("dd_device", r"\bdd\b[^|;&]*\bof=/dev/", "запись на блочные устройства запрещена"),
    ("power", r"\b(shutdown|reboot|halt|poweroff)\b|\binit\s+[016]\b|\bsystemctl\s+(poweroff|reboot|halt|kexec)\b",
     "выключение/перезагрузка сервера запрещены"),
    ("chmod_root", r"\b(chmod|chown)\s+-R\b[^|;&]*\s/(\s|$)", "рекурсивная смена прав на / запрещена"),
    ("forkbomb", r":\s*\(\s*\)\s*\{", "fork-бомба запрещена"),
    ("sensitive_write", r"(>>?|\btee\b|\bcp\b|\bmv\b)[^|;&]*(/etc/|authorized_keys|/dev/sd|/dev/nvme|/boot/)",
     "запись в системные файлы и authorized_keys запрещена"),
    ("secrets_read", r"(id_rsa|id_ed25519|id_ecdsa|\.ssh/|/run/secrets|/etc/shadow|/etc/sudoers|\.pem\b|\.env\b)",
     "доступ к ключам и секретам запрещён"),
    ("escalation", r"(^|[;&|]\s*)(sudo|su|doas|passwd|chpasswd|visudo)\b", "повышение привилегий и смена паролей запрещены"),
    ("lateral", r"(^|[;&|]\s*)(ssh|scp|sftp|rsync\s+[^|;&]*:)\b", "переходы на другие серверы запрещены"),
    ("pipe_shell", r"\|\s*(sh|bash|zsh|dash|python3?|perl|ruby)\b", "выполнение загруженного кода запрещено"),
    ("reverse_shell", r"(\bnc\b|\bncat\b|\bsocat\b)[^|;&]*(-e|exec)|/dev/tcp/|bash\s+-i", "обратные оболочки запрещены"),
    ("eval", r"\b(eval|exec)\b|`|\$\(|\bbase64\s+(-d|--decode)\b|\b(python3?|perl|ruby|node)\s+-[ce]\b",
     "динамическое выполнение кода запрещено"),
    ("kill_init", r"\bkill(all)?\b[^|;&]*\s(-9\s+)?1(\s|$)", "завершение init запрещено"),
]
_COMPILED = [(rid, re.compile(rx, re.IGNORECASE), msg) for rid, rx, msg in RULES]


class CommandPolicy:
    def __init__(self, extra_deny: list[tuple[str, str, str]] | None = None):
        self.rules = list(_COMPILED) + [(r, re.compile(x, re.IGNORECASE), m) for r, x, m in (extra_deny or [])]

    def check(self, line: str) -> Decision:
        s = line.strip()
        if not s:
            return Decision(True)
        if len(s) > MAX_LINE:
            return Decision(False, "too_long", f"строка длиннее {MAX_LINE} символов")
        if any(ord(c) < 32 and c not in "\t" for c in s):
            return Decision(False, "control_chars", "управляющие символы запрещены")
        for rid, rx, msg in self.rules:
            if rx.search(s):
                return Decision(False, rid, msg)
        return Decision(True)


# Разрешённые управляющие символы ввода: Enter, Backspace, Ctrl-C, Ctrl-D. Всё остальное (стрелки, Tab, ESC)
# отбрасывается: иначе оболочка могла бы подставить из истории/автодополнения строку, которую мы не проверили.
ALLOWED_CONTROL = {"\r", "\n", "\x7f", "\x08", "\x03", "\x04"}
ESC_SEQ = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|[@-Z\\-_])")


def sanitize_input(data: str) -> str:
    """Убирает escape-последовательности и недопустимые управляющие символы из ввода браузера."""
    data = ESC_SEQ.sub("", data)
    return "".join(c for c in data if c >= " " or c in ALLOWED_CONTROL or c == "\t" and False)


def strip_ansi(text: str) -> str:
    return ESC_SEQ.sub("", text)
