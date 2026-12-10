"""Static single-page console for the AgentMemoryOS Web UI.

The HTML shell, CSS, and JavaScript live as standalone static assets under
``agent_memory_os.static`` and are assembled at import time so the zero-build,
zero-packaging deployment story is preserved while keeping frontend code
editable and lintable in native ``.html`` / ``.css`` / ``.js`` files.
"""

from __future__ import annotations

from importlib import resources

from .assets import WEB_UI_LOGO_DATA_URI
from .constants import (
    RETENTION_MIN_HALF_LIVES,
    WEB_UI_GRAPH_SETTLE_FRAME_THRESHOLD,
    WEB_UI_TOAST_DURATION_MILLISECONDS,
)


def _build_page() -> str:
    static = resources.files("agent_memory_os.static")
    html = (static / "console.html").read_text(encoding="utf-8")
    css = (static / "console.css").read_text(encoding="utf-8")
    js = (static / "console.js").read_text(encoding="utf-8")
    page = (
        html.replace("__AMOS_CONSOLE_CSS__", css)
        .replace("__AMOS_CONSOLE_JS__", js)
        .replace("__AMOS_LOGO_DATA_URI__", WEB_UI_LOGO_DATA_URI)
        .replace("__AMOS_RETENTION_MIN_HALF_LIVES__", format(RETENTION_MIN_HALF_LIVES, "g"))
        .replace("__AMOS_TOAST_DURATION_MILLISECONDS__", str(WEB_UI_TOAST_DURATION_MILLISECONDS))
        .replace("__AMOS_GRAPH_SETTLE_FRAME_THRESHOLD__", str(WEB_UI_GRAPH_SETTLE_FRAME_THRESHOLD))
    )
    if "__AMOS_" in page:
        raise RuntimeError("Web UI contains an unresolved template placeholder")
    return page


PAGE = _build_page()
