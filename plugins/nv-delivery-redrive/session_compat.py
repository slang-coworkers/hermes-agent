"""Two session-store reads across Hermes releases.

v0.23.x keeps ``hermes_state.SessionDB`` as a compatibility shim without ``get_session_by_title`` and
``get_compression_tip``; the storage interface behind it (``SessionDB._store``) answers both. Older releases
answer them on ``SessionDB`` itself.
"""

from __future__ import annotations

from typing import Any, Optional


def session_by_title(db: Any, title: str) -> Optional[dict]:
    """The session row titled exactly ``title`` (a dict with ``"id"``), or None."""
    legacy = getattr(db, "get_session_by_title", None)
    if callable(legacy):
        return legacy(title)
    record = db._store.sessions.get_by_title(title)
    return record.as_session_row() if record is not None else None


def compression_tip(db: Any, session_id: str) -> str:
    """The live end of ``session_id``'s compression chain (the id itself when nothing continued it)."""
    legacy = getattr(db, "get_compression_tip", None)
    if callable(legacy):
        return legacy(session_id) or session_id
    return db._store.lineage.tip(session_id) or session_id
