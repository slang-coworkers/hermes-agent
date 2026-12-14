"""Per-profile session-state store for nv-fleet-gates.

``plugin_db("nv-fleet-gates")`` resolves through ``get_hermes_home()`` to
``<HERMES_HOME>/plugin-data/nv-fleet-gates/data.db`` — per-profile, which is
correct because a session runs in exactly one profile. Each call opens a fresh
WAL connection, so every write is committed and the connection closed before
return (a later read on a new connection then sees it).

Freshness (LOOP-F37-1): critique and file-mutation events share ONE
autoincrement id space, so "the critique is fresh for a required stage" == the
latest critique event for that stage has a higher id than the latest mutation
event for the session. This ports NanoClaw's finish-writes-then-critique
invariant: a mutation after a critique restales it.

Verdicts (LOOP-F37): for PLAN_REVIEW and OUTPUT_REVIEW the NEWEST critique of the
stage must also have approved (NanoClaw gate-critique-on-deliver.sh:361-387, strict
mode): a must-fix keeps the delivery shut until a later critique of that stage
approves, and a critique with no recorded verdict fails closed. Other stages
(CODE_REVIEW) count by presence and freshness only, as in NanoClaw.
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Iterable, NamedTuple, Optional

from plugins.plugin_storage import plugin_db

_PLUGIN = "nv-fleet-gates"


def _conn():
    conn = plugin_db(_PLUGIN)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_id TEXT NOT NULL, "
        "kind TEXT NOT NULL, "
        "stage TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS plans (session_id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS critique_texts (event_id INTEGER NOT NULL, verdict TEXT NOT NULL, "
                 "digest TEXT NOT NULL)")
    # CRITIQUE ROUNDS: one row per well-formed critique (verdict + findings), so the tool can cap the must-fix
    # rounds of one draft and show the reviewer its previous findings.
    conn.execute("CREATE TABLE IF NOT EXISTS critique_rounds (event_id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, "
                 "stage TEXT NOT NULL, verdict TEXT NOT NULL, findings TEXT NOT NULL, created_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS critique_in_flight (session_id TEXT NOT NULL, stage TEXT NOT NULL, "
                 "claimed_at REAL NOT NULL, token TEXT NOT NULL, PRIMARY KEY (session_id, stage))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS invitations ("
        "repo TEXT NOT NULL, pr INTEGER NOT NULL, PRIMARY KEY (repo, pr))"
    )
    conn.commit()
    _migrate_critique_texts(conn)
    return conn


def _migrate_critique_texts(conn) -> None:
    """A critique_texts table from before the verdict column (event_id, digest) gains a nullable verdict: its old
    rows keep an unknown verdict, which the verdict rule fails closed on, and a new critique can record again.
    Serialized (BEGIN IMMEDIATE, re-checked inside) so two processes do not both add it; on failure the connection
    is closed and the error raised (the gate fails closed)."""
    if "verdict" in {r[1] for r in conn.execute("PRAGMA table_info(critique_texts)")}:
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
        if "verdict" not in {r[1] for r in conn.execute("PRAGMA table_info(critique_texts)")}:
            conn.execute("ALTER TABLE critique_texts ADD COLUMN verdict TEXT")
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        finally:
            conn.close()
        raise


def text_digest(text: str) -> str:
    """sha256 of the exact text (only final line breaks dropped): the key a reviewed artifact and the text later
    sent are compared by (nv-slang-chain ci_taint keeps the same rule). No other normalization: a trailing space can
    change what a copied command does."""
    import hashlib
    return hashlib.sha256(str(text).rstrip("\r\n").encode("utf-8")).hexdigest()


class ClaimLost(RuntimeError):
    """The critique's claim expired and another call holds it now: this call may not record."""


class StaleReview(RuntimeError):
    """The session changed a file while the review ran: the review saw older content, so it may not count."""


def mutation_mark(session_id: str) -> int:
    """The id of the session's newest mutation event (0 when none): taken when a review starts and handed to
    record_critique as ``since_mutation``."""
    conn = _conn()
    try:
        return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events WHERE session_id = ? AND kind = 'mutation'",
                                (session_id,)).fetchone()[0])
    finally:
        conn.close()


def record_critique(session_id: str, stage: str, verdict: str = "", contents: Iterable[str] = (),
                    findings=None, claim: Optional[str] = None, usable: bool = True,
                    since_mutation: Optional[int] = None) -> bool:
    """One critique event; with ``verdict`` and ``contents`` also the reviewed artifacts' digests (same transaction),
    so a delivery can be held to the exact text an approving critique saw; with ``verdict`` also its round row
    (verdict + findings) for the round cap. ``claim``: the token claim_critique gave; the write happens only while
    that claim is still this call's (checked in the same transaction), else ClaimLost. ``usable=False``: a must-fix
    whose fixes stayed directions counts as a round but is NOT a critique (kind ``critique-unusable``: no digest, and
    critique_fresh does not count it). ``since_mutation``: the session's mutation_mark when the review started; when
    the session has a newer mutation (checked in the same transaction) the review saw older content, and its event
    would pass for a review of content it never saw: an approve is not recorded (StaleReview); a must-fix is recorded
    as unusable (a round that keeps the delivery shut, no fresh critique). Returns whether it was recorded usable."""
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if claim is not None and conn.execute(
                "SELECT 1 FROM critique_in_flight WHERE session_id = ? AND stage = ? AND token = ?",
                (session_id, stage, claim)).fetchone() is None:
            raise ClaimLost("the critique claim expired and another call holds it")
        if usable and since_mutation is not None and conn.execute(
                "SELECT 1 FROM events WHERE session_id = ? AND kind = 'mutation' AND id > ? LIMIT 1",
                (session_id, int(since_mutation))).fetchone() is not None:
            if verdict != "must-fix":
                raise StaleReview("the session changed a file while the review ran")
            usable = False
        cur = conn.execute(
            "INSERT INTO events (session_id, kind, stage) VALUES (?, ?, ?)",
            (session_id, "critique" if usable else "critique-unusable", stage),
        )
        if usable:
            for content in contents or ():
                conn.execute("INSERT INTO critique_texts (event_id, verdict, digest) VALUES (?, ?, ?)",
                             (cur.lastrowid, str(verdict or ""), text_digest(content)))
        if verdict:
            conn.execute("INSERT INTO critique_rounds (event_id, session_id, stage, verdict, findings, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?)",
                         (cur.lastrowid, session_id, stage, str(verdict), json.dumps(list(findings or [])),
                          time.time()))
        conn.commit()
        return usable
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def critique_rounds(session_id: str, stage: str, window_s: float) -> tuple[int, list[dict]]:
    """``(n, findings)``: n = this session's must-fix rounds for ``stage`` since its newest approve, counting only
    rounds newer than ``window_s`` seconds; findings = the newest must-fix's findings ([] when n is 0)."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT verdict, findings FROM critique_rounds WHERE session_id = ? AND stage = ? AND created_at >= ? "
            "ORDER BY event_id DESC",
            (session_id, stage, time.time() - float(window_s)),
        ).fetchall()
    finally:
        conn.close()
    n, newest = 0, []
    for verdict, findings in rows:
        if verdict != "must-fix":
            break
        if n == 0:
            try:
                parsed = json.loads(findings)
            except ValueError:
                parsed = []
            newest = [f for f in parsed if isinstance(f, dict)] if isinstance(parsed, list) else []
        n += 1
    return n, newest


def claim_critique(session_id: str, stage: str, stale_s: float) -> Optional[str]:
    """Claim the one running critique of this session's stage: its token, or None when another call holds it. A
    claim older than ``stale_s`` seconds is abandoned (its holder died) and taken over; the old holder can then
    neither record (record_critique checks the token) nor release the new claim."""
    conn = _conn()
    try:
        now, token = time.time(), secrets.token_hex(16)
        conn.execute("DELETE FROM critique_in_flight WHERE session_id = ? AND stage = ? AND claimed_at < ?",
                     (session_id, stage, now - float(stale_s)))
        cur = conn.execute("INSERT INTO critique_in_flight (session_id, stage, claimed_at, token) VALUES (?, ?, ?, ?) "
                           "ON CONFLICT (session_id, stage) DO NOTHING", (session_id, stage, now, token))
        conn.commit()
        return token if cur.rowcount == 1 else None
    finally:
        conn.close()


def release_critique(session_id: str, stage: str, claim: str) -> None:
    """Drop this call's own claim (a claim another call took over is left alone)."""
    conn = _conn()
    try:
        conn.execute("DELETE FROM critique_in_flight WHERE session_id = ? AND stage = ? AND token = ?",
                     (session_id, stage, claim))
        conn.commit()
    finally:
        conn.close()


def critique_capped(session_id: str, cap: int, window_s: float) -> bool:
    """True when any stage of this session has reached ``cap`` must-fix rounds (critique_rounds) in the window."""
    conn = _conn()
    try:
        stages = [r[0] for r in conn.execute(
            "SELECT DISTINCT stage FROM critique_rounds WHERE session_id = ? AND created_at >= ?",
            (session_id, time.time() - float(window_s)),
        ).fetchall()]
    finally:
        conn.close()
    return any(critique_rounds(session_id, stage, window_s)[0] >= cap for stage in stages)


def record_mutation(session_id: str) -> None:
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO events (session_id, kind, stage) VALUES (?, 'mutation', NULL)",
            (session_id,),
        )
        conn.commit()
    finally:
        conn.close()


def critique_fresh(session_id: str, required_stages: Iterable[str]) -> bool:
    stages = [s for s in (required_stages or [])]
    if not stages:
        return True
    conn = _conn()
    try:
        mut = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM events WHERE session_id = ? AND kind = 'mutation'",
            (session_id,),
        ).fetchone()[0]
        for stage in stages:
            crit = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM events "
                "WHERE session_id = ? AND kind = 'critique' AND stage = ?",
                (session_id, stage),
            ).fetchone()[0]
            if crit == 0 or crit < mut:
                return False
        return True
    finally:
        conn.close()


# The stages whose newest critique must approve before a delivery (see the module docstring).
VERDICT_STAGES = ("PLAN_REVIEW", "OUTPUT_REVIEW")


class CritiqueState(NamedTuple):
    """What the critique gate needs, read in ONE statement (one snapshot): the required stages with no critique or
    only one older than the last mutation (``stale``), and each required verdict stage whose newest critique did not
    approve, or that has a newer unusable must-fix, as ``(stage, verdict)`` with verdict "" when none was recorded
    (``open``)."""

    stale: tuple
    open: tuple


def _stage_name(stage) -> bool:
    return isinstance(stage, str) and bool(stage.strip())


def critique_state(session_id: str, required_stages: Iterable[str]) -> CritiqueState:
    # A required stage that is not a nonblank name is malformed config: it stays stale (fail closed), as the old
    # freshness query found no critique for it. Only an explicitly empty list requires nothing.
    required = list(required_stages or [])
    malformed = tuple(f"<malformed stage {s!r}>" for s in required if not _stage_name(s))
    stages = list(dict.fromkeys(s for s in required if _stage_name(s)))
    if not stages:
        return CritiqueState(malformed, ())
    req = " UNION ALL ".join("SELECT ? AS stage" for _ in stages)
    conn = _conn()
    try:
        rows = conn.execute(
            f"WITH req AS ({req}), newest AS (SELECT req.stage AS stage, (SELECT MAX(id) FROM events "
            "WHERE session_id = ? AND kind = 'critique' AND stage = req.stage) AS crit, (SELECT MAX(id) FROM events "
            "WHERE session_id = ? AND kind = 'critique-unusable' AND stage = req.stage) AS unusable FROM req) "
            "SELECT n.stage, COALESCE(n.crit, 0), COALESCE(n.unusable, 0), "
            "(SELECT COALESCE(MAX(id), 0) FROM events WHERE session_id = ? AND kind = 'mutation'), "
            "(SELECT COUNT(*) FROM critique_texts c JOIN events ce ON ce.id = c.event_id "
            "WHERE c.event_id = n.crit AND ce.session_id = ?), "
            "(SELECT COUNT(*) FROM critique_texts c JOIN events ce ON ce.id = c.event_id "
            "WHERE c.event_id = n.crit AND ce.session_id = ? AND c.verdict = 'approve'), "
            "(SELECT MIN(COALESCE(c.verdict, '')) FROM critique_texts c JOIN events ce ON ce.id = c.event_id "
            "WHERE c.event_id = n.crit AND ce.session_id = ? AND COALESCE(c.verdict, '') <> 'approve') "
            "FROM newest n",
            (*stages, session_id, session_id, session_id, session_id, session_id, session_id),
        ).fetchall()
    finally:
        conn.close()
    stale, open_ = list(malformed), []
    for stage, crit, unusable, mut, n, approves, other in rows:
        if crit == 0 or crit < mut:
            stale.append(stage)
        elif stage in VERDICT_STAGES and unusable > crit:
            # a must-fix whose fixes stayed directions (critique-unusable) is the newest word on the stage: it is no
            # critique, but it still overrules an older approve (the presence-only stages ignore it)
            open_.append((stage, "must-fix"))
        elif stage in VERDICT_STAGES and (n == 0 or approves != n):
            open_.append((stage, other or ""))
    return CritiqueState(tuple(stale), tuple(open_))


def record_plan(session_id: str) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT OR IGNORE INTO plans (session_id) VALUES (?)", (session_id,))
        conn.commit()
    finally:
        conn.close()


def has_plan(session_id: str) -> bool:
    conn = _conn()
    try:
        row = conn.execute("SELECT 1 FROM plans WHERE session_id = ?", (session_id,)).fetchone()
    finally:
        conn.close()
    return row is not None


def record_invitation(repo: str, pr) -> None:
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO invitations (repo, pr) VALUES (?, ?)", (repo, int(pr))
        )
        conn.commit()
    finally:
        conn.close()


def has_invitation(repo, pr) -> bool:
    if repo is None or pr is None:
        return False
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM invitations WHERE repo = ? AND pr = ?", (repo, int(pr))
        ).fetchone()
    finally:
        conn.close()
    return row is not None
