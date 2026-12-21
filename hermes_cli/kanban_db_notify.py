"""Notification subscriptions consumed by the gateway kanban-notifier: per-(task, platform, chat, thread) rows with delivery metadata, unseen-event cursors and purge of stale done-task subs.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from typing import Iterable
from typing import Mapping
from typing import Optional
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Event


# Notifier reaction to a terminal event: "notify" = passive adapter.send only
# (default); "notify+wake" = send AND wake the destination agent; "wake" = wake only.
from hermes_cli.kanban_constants import NOTIFY_DELIVERY_MODES as _NOTIFY_DELIVERY_MODES

_NOTIFY_RETRY_POLICIES = ("default", "durable")
# The sole transport whose delivery can confirm persistence (its wake self-post
# carries the X-Hermes-Turn-Persisted ack), so the only one on which a 'durable'
# retry_policy is deliverable. Mirrors gateway.config.Platform.API_SERVER as a
# string — the adapter object is not in scope at add_notify_sub, and hermes_cli
# must not import the gateway layer.
_DURABLE_RETRY_PLATFORM = "api_server"

_SCALAR_TYPES = (str, int, float, bool)

# Subscription primary key predicate; every per-row statement below binds
# ``(task_id, platform, chat_id, thread_id or "")`` against it.
_SUB_KEY_WHERE = "WHERE task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?"


def _sub_key(task_id: str, platform: str, chat_id: str, thread_id: Optional[str]) -> tuple:
    return (task_id, platform, chat_id, thread_id or "")


def _encode_notify_delivery_metadata(metadata: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Serialize platform send metadata stored on notification subscriptions."""
    if not isinstance(metadata, Mapping):
        return None
    clean = {
        str(key): value
        for key, value in metadata.items()
        if value is not None and isinstance(value, _SCALAR_TYPES)
    }
    if not clean:
        return None
    return json.dumps(clean, sort_keys=True, separators=(",", ":"))


def _decode_notify_delivery_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, _SCALAR_TYPES)}


def add_notify_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    user_id: Optional[str] = None,
    user_id_alt: Optional[str] = None,
    chat_type: Optional[str] = None,
    notifier_profile: Optional[str] = None,
    delivery_mode: Optional[str] = None,
    delivery_metadata: Optional[Mapping[str, Any]] = None,
    retry_policy: Optional[str] = None,
) -> None:
    """Register a gateway source wanting terminal-state notifications for
    ``task_id``; idempotent on (task, platform, chat, thread).

    ``user_id_alt`` (Signal UUID, Feishu union_id, ...) and ``chat_type`` are
    replayed on active wake: ``build_session_key`` prefers the alt id, so
    omitting it would key the wake into a different session. ``None`` keeps an
    existing row's value. ``delivery_mode``: ``None`` leaves an existing row
    untouched, an explicit valid value is last-write-wins, unknown falls back
    to ``"notify"``. ``delivery_metadata`` merges supplied routing anchors
    into an existing row so re-subscribing never discards them. New subs start
    caught up (``last_event_id`` =
    ``MAX(task_events.id)``) so the notifier never replays history at boot.

    ``retry_policy`` (see ``_NOTIFY_RETRY_POLICIES``) selects the notifier's
    delivery-failure handling: ``'default'`` keeps stock delete-on-repeated-
    failure, ``'durable'`` never deletes the sub or advances past an unseen
    event (capped backoff + operator alert instead). ``None`` leaves an
    existing row's policy untouched (and inserts ``'default'`` for a fresh
    row); an explicit value is last-write-wins. An unknown value falls back
    to ``'default'``. ``retry_policy='durable'`` is accepted ONLY on the
    ``api_server`` platform — the sole transport whose delivery confirms
    persistence (its wake self-post carries the ``X-Hermes-Turn-Persisted``
    ack). A push-capable transport cannot confirm delivery, so a durable sub
    on it would be retained forever and never delivered; requesting one raises
    ``ValueError`` here rather than creating a silently-undeliverable row.
    """
    valid_mode = delivery_mode if delivery_mode in _NOTIFY_DELIVERY_MODES else None
    valid_retry = retry_policy if retry_policy in _NOTIFY_RETRY_POLICIES else None
    # A 'durable' sub is only ever deliverable on a transport that can confirm
    # persistence (api_server, via the wake self-post's X-Hermes-Turn-Persisted
    # ack). On a push-capable transport the delivery path refuses it before any
    # cursor advance, so it would be retained forever and never delivered —
    # reject it at the source with an actionable error instead of accepting a
    # silently-undeliverable sub. Validated on the platform string because the
    # adapter object (whose supports_async_delivery is the real capability) is
    # not in scope here.
    if retry_policy == "durable" and platform != _DURABLE_RETRY_PLATFORM:
        raise ValueError(
            f"retry_policy='durable' requires a confirmable transport "
            f"({_DURABLE_RETRY_PLATFORM}); platform {platform!r} is push-capable "
            f"and cannot confirm persistence, so a durable sub on it would be "
            f"retained forever and never delivered."
        )
    # api_server is stateless: the adapter has no send(), the wake self-post IS
    # the delivery. A plain 'notify' default would leave those subs with no
    # delivery mechanism at all. Explicit modes still win.
    insert_mode = valid_mode or ("notify+wake" if platform == "api_server" else "notify")
    key = _sub_key(task_id, platform, chat_id, thread_id)
    with _kb.write_txn(conn):
        existing = conn.execute(
            "SELECT delivery_metadata FROM kanban_notify_subs " + _SUB_KEY_WHERE,
            key,
        ).fetchone()
        existing_metadata = _decode_notify_delivery_metadata(existing["delivery_metadata"]) if existing else {}
        merged_metadata = dict(existing_metadata)
        if delivery_metadata:
            merged_metadata.update(delivery_metadata)
        if chat_type:
            # The column defaults to 'dm' when no type is given; the metadata copy records that a
            # caller really supplied one, which the notifier's route gate takes as evidence.
            merged_metadata["chat_type"] = chat_type
        metadata_json = _encode_notify_delivery_metadata(merged_metadata) if merged_metadata else None
        conn.execute(
            """
            INSERT OR IGNORE INTO kanban_notify_subs
                (task_id, platform, chat_id, thread_id, user_id, user_id_alt,
                 chat_type, notifier_profile, delivery_mode, delivery_metadata,
                 retry_policy, created_at, last_event_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    COALESCE((SELECT MAX(id) FROM task_events WHERE task_id = ?), 0))
            """,
            (
                *key, user_id, user_id_alt, chat_type or "dm", notifier_profile,
                insert_mode, metadata_json, valid_retry or "default", int(time.time()), task_id,
            ),
        )
        # chat_type / delivery_mode are last-write-wins; delivery metadata
        # preserves existing routing fields while supplied fields overwrite them.
        # user_id, user_id_alt and notifier_profile only self-heal legacy rows lacking one.
        for column, value, fill_only in (
            ("chat_type", chat_type, False),
            ("user_id", user_id, True),
            ("user_id_alt", user_id_alt, True),
            ("notifier_profile", notifier_profile, True),
            ("delivery_mode", valid_mode, False),
            ("delivery_metadata", metadata_json, False),
            # Explicit retry_policy is last-write-wins; None leaves it unchanged.
            ("retry_policy", valid_retry, False),
        ):
            if not value:
                continue
            guard = f" AND ({column} IS NULL OR {column} = '')" if fill_only else ""
            conn.execute(
                f"UPDATE kanban_notify_subs SET {column} = ? " + _SUB_KEY_WHERE + guard,
                (value, *key),
            )


def _notify_profile_filter(
    notifier_profiles: Optional[Iterable[str]],
    *,
    include_unowned: bool,
) -> tuple[str, list[str]]:
    """Build an optional SQL predicate for notification profile ownership."""
    if notifier_profiles is None:
        return "", []

    profiles = sorted({str(p).strip() for p in notifier_profiles if str(p).strip()})
    clauses: list[str] = []
    params: list[str] = []
    if profiles:
        clauses.append("notifier_profile IN (" + ",".join("?" for _ in profiles) + ")")
        params.extend(profiles)
    if include_unowned:
        clauses.append("notifier_profile IS NULL OR notifier_profile = ''")
    if not clauses:
        return "0", []
    return "(" + ") OR (".join(clauses) + ")", params


def list_notify_subs(
    conn: sqlite3.Connection,
    task_id: Optional[str] = None,
    *,
    notifier_profiles: Optional[Iterable[str]] = None,
    include_unowned: bool = False,
) -> list[dict]:
    """List subscriptions, optionally restricted to notifier profile owners.

    No ``notifier_profiles`` -> all subscriptions. Gateway notifiers pass the
    profiles they own so they cannot claim another gateway's events;
    ``include_unowned`` (dispatch owner) covers legacy rows without a stamp.
    """
    owner_where, owner_params = _notify_profile_filter(
        notifier_profiles, include_unowned=include_unowned,
    )
    where: list[str] = []
    params: list[Any] = []
    if task_id is not None:
        where.append("task_id = ?")
        params.append(task_id)
    if owner_where:
        where.append(owner_where)
        params.extend(owner_params)
    sql = "SELECT * FROM kanban_notify_subs"
    if where:
        sql += " WHERE " + " AND ".join(f"({clause})" for clause in where)
    out: list[dict] = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        if "delivery_metadata" in item:
            item["delivery_metadata"] = _decode_notify_delivery_metadata(item.get("delivery_metadata"))
        out.append(item)
    return out


def count_notify_subs(
    db_path: Optional[Path] = None,
    *,
    board: Optional[str] = None,
    notifier_profiles: Optional[Iterable[str]] = None,
    include_unowned: bool = False,
    platform: Optional[str] = None,
    chat_id: Optional[str] = None,
    thread_id: Optional[str] = None,
) -> int:
    """Count ``kanban_notify_subs`` rows via a read-only connection — the
    notifier's cheap zero-subscription early exit. Unlike :func:`connect` it
    never creates the file, runs init/migration or opens writable; WAL rows are
    still visible so a fresh sub is never missed. Missing DB / missing table
    counts as zero; platform matches case-insensitively (as notifier routing),
    chat/thread exactly. Raises :class:`sqlite3.Error` if the DB exists but is
    unreadable — callers pick their own fallback.
    """
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    if not path.exists():
        return 0
    owner_where, owner_params = _notify_profile_filter(
        notifier_profiles, include_unowned=include_unowned,
    )
    clauses: list[str] = []
    params: list[Any] = []
    if owner_where:
        clauses.append(f"({owner_where})")
        params.extend(owner_params)
    for clause, value in (
        ("LOWER(platform) = LOWER(?)", platform),
        ("chat_id = ?", chat_id),
        ("thread_id = ?", thread_id),
    ):
        if value is not None:
            clauses.append(clause)
            params.append(value)
    query = "SELECT COUNT(*) FROM kanban_notify_subs"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        try:
            row = conn.execute(query, params).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return 0
            raise
        return int(row[0]) if row else 0
    finally:
        conn.close()


def remove_notify_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
) -> bool:
    with _kb.write_txn(conn):
        cur = conn.execute(
            "DELETE FROM kanban_notify_subs " + _SUB_KEY_WHERE,
            _sub_key(task_id, platform, chat_id, thread_id),
        )
    return cur.rowcount > 0


def retarget_notify_subs(
    conn: sqlite3.Connection, *, platform: str, from_chat_ids: Iterable[str], to_chat_id: str,
) -> int:
    """Re-key subscriptions bound to any of ``from_chat_ids`` onto ``to_chat_id`` (cursor kept), returning
    how many moved. A row whose new key already exists is dropped: the owner's own subscription wins."""
    ids = sorted({c for c in from_chat_ids if c and c != to_chat_id})
    if not ids:
        return 0
    moved = 0
    with _kb.write_txn(conn):
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            where = f"LOWER(platform) = LOWER(?) AND chat_id IN ({','.join('?' * len(chunk))})"
            moved += conn.execute(
                f"UPDATE OR IGNORE kanban_notify_subs SET chat_id = ? WHERE {where}", (to_chat_id, platform, *chunk),
            ).rowcount
            conn.execute(f"DELETE FROM kanban_notify_subs WHERE {where}", (platform, *chunk))
    return moved


def purge_stale_done_notify_subs(conn: sqlite3.Connection, *, max_age_days: int = 30) -> int:
    """Delete notify subs whose task sat in ``done``/``blocked`` untouched for
    longer than ``max_age_days`` (``<= 0`` disables); returns rows deleted.

    Subs survive ``done`` because a reopened task must still notify its origin,
    which accumulates forever on never-archiving boards. ``blocked`` is
    abandoned (unlike ``backlog``/``ready``) so it reaps on the same clock. Age
    = latest event, else ``completed_at``, else ``created_at`` — any activity,
    including a reopen, exempts the sub.

    The notifier keeps subscriptions alive through ``done`` because a completed task can be reopened (review
    corrections, continuation) and the reopened cycle must still notify its origin session. On boards that
    never archive, that retention would otherwise accumulate subscription rows forever — each one scanned
    every notifier tick. This GC bounds that: a task that has been ``done`` with no new events for the
    retention window is treated as settled and its subscriptions are purged. ``blocked`` tasks
    (circuit-breaker trips, dead workers) are reaped on the same clock — they are abandoned, not idle,
    unlike a ``backlog``/``ready`` card that is merely waiting for pickup (#100955).
    """
    try:
        days = int(max_age_days)
    except (TypeError, ValueError):
        days = 30
    if days <= 0:
        return 0
    cutoff = int(time.time()) - days * 86400
    with _kb.write_txn(conn):
        cur = conn.execute(
            "DELETE FROM kanban_notify_subs WHERE retry_policy != 'durable' AND task_id IN ("
            " SELECT t.id FROM tasks t"
            " WHERE t.status IN ('done', 'blocked')"
            " AND COALESCE("
            "  (SELECT MAX(e.created_at) FROM task_events e"
            "   WHERE e.task_id = t.id),"
            "  t.completed_at, t.created_at, 0"
            " ) < ?)",
            (cutoff,),
        )
    return int(cur.rowcount or 0)


def _notify_cursor(
    conn: sqlite3.Connection, task_id: str, platform: str, chat_id: str, thread_id: Optional[str],
) -> Optional[int]:
    """``last_event_id`` of one subscription row, or ``None`` when unsubscribed."""
    row = conn.execute(
        "SELECT last_event_id FROM kanban_notify_subs " + _SUB_KEY_WHERE,
        _sub_key(task_id, platform, chat_id, thread_id),
    ).fetchone()
    return None if row is None else int(row["last_event_id"])


def unseen_events_for_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    kinds: Optional[Iterable[str]] = None,
) -> tuple[int, list[Event]]:
    """Return ``(new_cursor, events)`` with ``id > last_event_id``. The cursor
    is NOT advanced here; call :func:`advance_notify_cursor` after delivery.
    """
    cursor = _notify_cursor(conn, task_id, platform, chat_id, thread_id)
    if cursor is None:
        return 0, []
    kind_list = list(kinds) if kinds else None
    q = (
        "SELECT * FROM task_events WHERE task_id = ? AND id > ? "
        + ("AND kind IN (" + ",".join("?" * len(kind_list)) + ") " if kind_list else "")
        + "ORDER BY id ASC"
    )
    params: list[Any] = [task_id, cursor]
    if kind_list:
        params.extend(kind_list)
    rows = conn.execute(q, params).fetchall()
    out = [_kb.Event.from_row(r) for r in rows]
    max_id = max([cursor, *(int(r["id"]) for r in rows)])
    return max_id, out


def claim_unseen_events_for_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    kinds: Optional[Iterable[str]] = None,
) -> tuple[int, int, list[Event]]:
    """Atomically claim unseen events for one subscription.

    Returns ``(old_cursor, new_cursor, events)``; when events are returned the
    row's ``last_event_id`` has already been advanced inside ``BEGIN IMMEDIATE``,
    so concurrent gateway watchers on the same board DB serialize on SQLite's
    writer lock and only the first claims a given event range. Callers send the
    events, then leave the cursor or call :func:`rewind_notify_cursor` on
    delivery failure.
    """
    with _kb.write_txn(conn):
        row = conn.execute(
            "SELECT last_event_id, retry_policy, claimed_by, lease_until "
            "FROM kanban_notify_subs " + _SUB_KEY_WHERE,
            _sub_key(task_id, platform, chat_id, thread_id),
        ).fetchone()
        if row is None:
            return 0, 0, []
        old_cursor = int(row["last_event_id"])
        # The default claim path (advance-at-claim) must never touch a durable
        # sub: durable delivery uses peek-then-advance via the owner-fenced
        # lease, advancing only after a persist ack. Re-check the row's current
        # policy/lease inside this txn so a policy switch after this watcher's
        # poll snapshot cannot leak an event onto the wrong path:
        #  - retry_policy == 'durable' (a default->durable switch) → leave it for
        #    the durable path, do not pre-advance without an ack;
        #  - an active lease (a durable->default switch mid-delivery) → leave it
        #    for the lease holder.
        if str(row["retry_policy"] or "default").lower() == "durable":
            return old_cursor, old_cursor, []
        lease_until = row["lease_until"]
        if (
            row["claimed_by"] is not None
            and lease_until is not None
            and int(lease_until) > int(time.time())
        ):
            return old_cursor, old_cursor, []
        new_cursor, events = unseen_events_for_sub(
            conn, task_id=task_id, platform=platform, chat_id=chat_id,
            thread_id=thread_id, kinds=kinds,
        )
        if not events:
            return old_cursor, old_cursor, []
        _cas_cursor(conn, _sub_key(task_id, platform, chat_id, thread_id), new_cursor, old_cursor)
        return old_cursor, new_cursor, events


def _cas_cursor(conn: sqlite3.Connection, key: tuple, new_cursor: int, expected: int) -> sqlite3.Cursor:
    """Move ``last_event_id`` only if it still equals ``expected``."""
    return conn.execute(
        "UPDATE kanban_notify_subs SET last_event_id = ? " + _SUB_KEY_WHERE + " AND last_event_id = ?",
        (int(new_cursor), *key, int(expected)),
    )


def advance_notify_cursor(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    new_cursor: int,
) -> None:
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE kanban_notify_subs SET last_event_id = ? " + _SUB_KEY_WHERE,
            (int(new_cursor), *_sub_key(task_id, platform, chat_id, thread_id)),
        )


def claim_notify_sub_lease(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    expected_cursor: int,
    token: str,
    lease_until: int,
    now: int,
) -> bool:
    """Owner-fenced CAS claim of a durable sub's short-lived delivery lease.

    Grants ONE drainer exclusive delivery of the event range that begins at
    ``expected_cursor`` WITHOUT advancing the cursor, so the durable path keeps
    its peek-then-advance crash-safety while gaining the single-active-delivery
    guarantee the default (``claim_unseen_events_for_sub``) path gets from the
    writer lock. Succeeds only when the row is still at ``expected_cursor`` and
    is either unclaimed or its prior lease has expired (``lease_until <= now``,
    reclaim after a dead drainer), AND the row is still ``retry_policy='durable'``
    — so a sub switched to a non-durable policy after this drainer's snapshot
    cannot be claimed here. Returns ``True`` iff this call took the lease.
    """
    with _kb.write_txn(conn):
        cur = conn.execute(
            "UPDATE kanban_notify_subs "
            "SET claimed_by = ?, lease_until = ? "
            + _SUB_KEY_WHERE
            + " AND last_event_id = ?"
            " AND LOWER(retry_policy) = 'durable'"
            " AND (claimed_by IS NULL OR lease_until <= ?)",
            (token, int(lease_until), *_sub_key(task_id, platform, chat_id, thread_id),
             int(expected_cursor), int(now)),
        )
        return cur.rowcount > 0


def advance_and_release_notify_sub(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    expected_cursor: int,
    new_cursor: int,
    token: str,
) -> bool:
    """Advance the cursor and release the lease in one CAS after a confirmed
    durable delivery. Applies only when THIS drainer still holds the lease
    (``claimed_by = token``) and the cursor has not moved (``last_event_id =
    expected_cursor``); returns ``True`` iff it advanced."""
    with _kb.write_txn(conn):
        cur = conn.execute(
            "UPDATE kanban_notify_subs "
            "SET last_event_id = ?, claimed_by = NULL, lease_until = NULL "
            + _SUB_KEY_WHERE
            + " AND last_event_id = ? AND claimed_by = ?",
            (int(new_cursor), *_sub_key(task_id, platform, chat_id, thread_id),
             int(expected_cursor), token),
        )
        return cur.rowcount > 0


def release_notify_sub_lease(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    token: str,
) -> None:
    """Release a delivery lease held by ``token`` WITHOUT advancing the cursor.

    Used after a handled delivery failure (process still alive) so the very
    next notifier tick re-delivers, rather than waiting out ``lease_until``.
    Scoped to ``claimed_by = token`` so it can never free a lease another
    drainer has since taken."""
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE kanban_notify_subs "
            "SET claimed_by = NULL, lease_until = NULL "
            + _SUB_KEY_WHERE
            + " AND claimed_by = ?",
            (*_sub_key(task_id, platform, chat_id, thread_id), token),
        )


def publish_task_notification(
    conn: sqlite3.Connection,
    task_id: str,
    message: str,
    *,
    metadata: Optional[Mapping[str, Any]] = None,
) -> None:
    """Append a generic ``notification`` event carrying ``message`` for ``task_id``.

    Public, plugin-facing writer for the gateway kanban-notifier: ``notification``
    is claimed by both ``TERMINAL_KINDS`` (delivery) and ``_WAKE_KINDS`` (wake),
    and the payload's ``message`` is rendered as the passive-delivery body and
    carried into the synthetic wake turn. Unlike ``add_comment`` (which emits a
    non-notifiable ``commented`` event), this lets any caller resume a task's
    subscribers with arbitrary content through the existing claim/cursor/wake
    machinery — no bespoke event kind, no new delivery mechanism.
    """
    if not message or not str(message).strip():
        raise ValueError("notification message is required")
    # Flatten metadata into the event payload alongside the message, so a
    # consumer reads e.g. payload["idempotency_key"] directly (never nested).
    payload: dict = {"message": str(message)}
    if metadata:
        payload.update(metadata)
    with _kb.write_txn(conn, allow_nested=True):
        if not conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (task_id,)
        ).fetchone():
            raise ValueError(f"unknown task {task_id}")
        _kb._append_event(conn, task_id, "notification", payload)


def record_notify_ping(
    conn: sqlite3.Connection, *, task_id: str, platform: str, chat_id: str,
    thread_id: Optional[str] = None, event_id: int,
) -> None:
    """Checkpoint a sent ping independently of the retryable wake cursor."""
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE kanban_notify_subs SET last_ping_event_id = MAX(last_ping_event_id, ?) "
            + _SUB_KEY_WHERE,
            (int(event_id), *_sub_key(task_id, platform, chat_id, thread_id)),
        )


def rewind_notify_cursor(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    claimed_cursor: int,
    old_cursor: int,
) -> bool:
    """Undo a claim when delivery fails. The CAS guard only rewinds if no later
    notifier advanced the row, so retries never clobber newer progress.
    """
    with _kb.write_txn(conn):
        cur = _cas_cursor(conn, _sub_key(task_id, platform, chat_id, thread_id), old_cursor, claimed_cursor)
    return cur.rowcount > 0


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
