"""The service's own INFO lines reach the log (src/api/app.py).

They did not: uvicorn configures only its own loggers, so a ``src.*``
logger's INFO fell to Python's last-resort handler, which drops anything
below WARNING. The assistant's per-turn lines had never appeared anywhere.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import io
import logging

from src.api.app import route_service_logs


def _written(logger_name: str, message: str) -> str:
    """What the service handler writes for one INFO line from ``logger_name``."""
    [handler] = logging.getLogger("src").handlers
    buffer = io.StringIO()
    previous = handler.setStream(buffer)
    try:
        logging.getLogger(logger_name).info(message)
    finally:
        handler.setStream(previous)
    return buffer.getvalue()


def test_a_service_info_line_is_written():
    route_service_logs()
    line = _written("src.assistant.pydantic_ai_client", "assistant turn started: model m")
    assert line.startswith("INFO:") and "assistant turn started: model m" in line


def test_routing_twice_keeps_one_handler():
    route_service_logs()
    route_service_logs()
    assert len(logging.getLogger("src").handlers) == 1
    assert _written("src.services.feed_runner", "one line").count("one line") == 1
