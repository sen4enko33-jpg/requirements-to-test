"""The server log without personal data (task 4, step 3.1).

Every record of the API's loggers and of uvicorn passes PiiFilter on its way to a handler: the message and the text of
an exception pass the precise PII rules of agent/pii.py (mask_patterns: e-mails, phones, cards, IBANs, SSNs, tax
numbers) before they are written. Names are not looked for here: a log is code and identifiers, and the name detector
took API_KEYS in a traceback for a person. The question is masked fully at the entry of the API (api/runtime.py), so a
log line that quotes a request quotes the masks."""
from __future__ import annotations

import logging
import sys
from contextvars import ContextVar

from .settings import import_task3

import_task3()
from agent import pii  # noqa: E402

LOGGERS = ("api", "uvicorn", "uvicorn.error", "uvicorn.access")
FORMAT = "%(asctime)s %(levelname)s %(name)s [%(trace_id)s]: %(message)s"
# The trace id of the request being handled (step 4.1): the same id is the name of its trace file, the run_id of the
# answer and the X-Trace-Id header, so a log line leads to the trace and back. "-" outside a request.
trace_id: ContextVar[str] = ContextVar("trace_id", default="-")


def _m(text: str) -> str:
    return pii.mask_patterns(text)[0]


class PiiFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = trace_id.get()
        # the arguments stay separate: uvicorn's access formatter unpacks them (client, method, path, ...)
        if isinstance(record.msg, str):
            record.msg = _m(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_m(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _m(v) if isinstance(v, str) else v for k, v in record.args.items()}
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = pii.mask_patterns(record.exc_text)[0]
        if record.stack_info:
            record.stack_info = pii.mask_patterns(record.stack_info)[0]
        return True


def install() -> None:
    """The API's own loggers get a handler of their own (without it a warning goes to Python's last-resort handler,
    which no filter reaches); every handler of these loggers and of the root gets the filter. Safe to call twice."""
    api = logging.getLogger("api")
    if not any(getattr(h, "_pii", False) for h in api.handlers):
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter(FORMAT))
        h._pii = True
        api.addHandler(h)
        api.setLevel(logging.INFO)
        api.propagate = False
    for name in (*LOGGERS, ""):
        for h in logging.getLogger(name).handlers:
            if not any(isinstance(f, PiiFilter) for f in h.filters):
                h.addFilter(PiiFilter())
