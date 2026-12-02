"""Central logging configuration: console + rotating file, with secret redaction."""
from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_CONFIGURED = False

_SECRET_PATTERNS = [
    re.compile(r"(key=)[A-Za-z0-9_\-]{10,}"),
    re.compile(r"(access_token[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9_\-\.]{10,}"),
    re.compile(r"(refresh_token[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9_\-\.\/]{10,}"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]{10,}"),
    re.compile(r"(sk-ant-)[A-Za-z0-9_\-]{6,}"),
]


class RedactingFilter(logging.Filter):
    """Masks API keys and tokens that might appear in exception messages/URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        redacted = redact(msg)
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        return True


def redact(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(r"\1***REDACTED***", text)
    return text


def setup_logging(level: str = "INFO", log_dir: Path | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(RedactingFilter())
    root.addHandler(console)
    if log_dir:
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(log_dir / "ytga.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(RedactingFilter())
        root.addHandler(fh)
    # googleapiclient is noisy at INFO
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    _CONFIGURED = True
