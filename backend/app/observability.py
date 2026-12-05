"""Structured logging, request-id context correlation, and runtime degradation tracking."""
import contextvars
import logging
import threading
import time
from typing import Dict, List, Optional

request_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("quorum_request_id", default=None)

_configured = False
_config_lock = threading.Lock()
_issues_lock = threading.Lock()
_runtime_issues: Dict[str, Dict[str, object]] = {}


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get() or "-"
        return True


def configure_logging(level: int = logging.INFO) -> None:
    """Attach a consistent formatter with request_id to the quorum logger hierarchy once."""
    global _configured
    with _config_lock:
        if _configured:
            return
        root = logging.getLogger("quorum")
        root.setLevel(level)
        if not root.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s [%(name)s] [req=%(request_id)s] %(message)s")
            )
            handler.addFilter(_RequestIdFilter())
            root.addHandler(handler)
        else:
            for handler in root.handlers:
                if not any(isinstance(f, _RequestIdFilter) for f in handler.filters):
                    handler.addFilter(_RequestIdFilter())
        _configured = True


def report_issue(key: str, message: str) -> None:
    """Record a degraded runtime subsystem so /api/health can surface it."""
    with _issues_lock:
        _runtime_issues[key] = {"message": message, "ts": int(time.time() * 1000)}


def clear_issue(key: str) -> None:
    with _issues_lock:
        _runtime_issues.pop(key, None)


def get_issues() -> List[str]:
    with _issues_lock:
        return [f"{k}: {v['message']}" for k, v in _runtime_issues.items()]
