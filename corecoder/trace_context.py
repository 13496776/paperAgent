"""Request correlation for the FastAPI workflow; never contains user input."""
from contextvars import ContextVar

trace_id = ContextVar("paperagent_trace_id", default=None)
