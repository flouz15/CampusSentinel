"""Write browser-side rosbridge diagnostics to the project log directory."""

from __future__ import annotations

import json
import logging
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from django.conf import settings

TASK_FINISHED_TOPIC = "/bt_task_manager/task_finished"
_LOGGER = logging.getLogger("campus_security.rosbridge_diagnostics")
_LOCK = threading.Lock()
_CONFIGURED = False


def _configure_logger() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    with _LOCK:
        if _CONFIGURED:
            return
        log_dir = Path(settings.BASE_DIR).resolve().parent / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_dir / "rosbridge.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        _LOGGER.addHandler(handler)
        _LOGGER.setLevel(logging.INFO)
        _LOGGER.propagate = False
        _CONFIGURED = True


def write_rosbridge_diagnostic(payload: dict[str, Any]) -> None:
    topic = str(payload.get("topic") or "")
    if topic != TASK_FINISHED_TOPIC:
        raise ValueError("Only task-finished topic diagnostics are accepted")
    _configure_logger()
    record = {
        "timestamp": str(payload.get("timestamp") or ""),
        "event": str(payload.get("event") or "unknown")[:64],
        "client": str(payload.get("client") or "")[:64],
        "topic": topic,
        "messageType": str(payload.get("messageType") or "")[:128],
        "data": str(payload.get("data") or "")[:4096],
        "expected": str(payload.get("expected") or "")[:256],
        "matched": payload.get("matched") if isinstance(payload.get("matched"), bool) else None,
        "rosbridgeUrl": str(payload.get("rosbridgeUrl") or "")[:512],
        "detail": str(payload.get("detail") or "")[:512],
    }
    _LOGGER.info(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
