"""Slack message style shared by Bungalo and the standalone Home Assistant mount."""

from html import escape
from urllib.parse import urlsplit


def notice(subject: str, status: str, detail: str = "", *, url: str = "") -> str:
    """Render a compact status line with an optional action and plain-text detail."""
    header = f"*{escape(subject, quote=False)}* · {escape(status, quote=False)}"
    if url and not any(c in url for c in "<>|\n\r "):
        try:
            link = urlsplit(url)
        except ValueError:
            pass
        else:
            if link.scheme in {"http", "https"} and link.hostname:
                header += f" · <{escape(url, quote=False)}|Open>"
    if detail:
        return f"{header}\n{escape(detail, quote=False)}"
    return header
