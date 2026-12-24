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
import sqlite3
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
    # rounds of one draft and show the reviewer its previous findings. ``draft``: which draft of the stage the
    # critique was about (the tool's draft key); NULL on rows written before the column existed.
    conn.execute("CREATE TABLE IF NOT EXISTS critique_rounds (event_id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, "
                 "stage TEXT NOT NULL, verdict TEXT NOT NULL, findings TEXT NOT NULL, created_at REAL NOT NULL, "
                 "draft TEXT)")
    _ensure_draft_column(conn)
    # CRITIQUE RUN LIMIT: the artifacts a must-fix round reviewed ({name, content} list as JSON), so a run that
    # reached its limit can hand its last draft to the owner with the open findings. Must-fix rounds only.
    conn.execute("CREATE TABLE IF NOT EXISTS critique_drafts (event_id INTEGER PRIMARY KEY, artifacts TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS critique_in_flight (session_id TEXT NOT NULL, stage TEXT NOT NULL, "
                 "claimed_at REAL NOT NULL, token TEXT NOT NULL, PRIMARY KEY (session_id, stage))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS invitations ("
        "repo TEXT NOT NULL, pr INTEGER NOT NULL, PRIMARY KEY (repo, pr))"
    )
    conn.commit()
    return conn


def _ensure_draft_column(conn) -> None:
    """A store made before CRITIQUE DRAFTS has ``critique_rounds`` without ``draft``: add the column. Its old rows
    keep NULL there, so they count for their stage only, as before. Two connections may race to add it: the one
    that loses sees the column and goes on."""
    if "draft" in {row[1] for row in conn.execute("PRAGMA table_info(critique_rounds)")}:
        return
    try:
        conn.execute("ALTER TABLE critique_rounds ADD COLUMN draft TEXT")
    except sqlite3.OperationalError:
        if "draft" not in {row[1] for row in conn.execute("PRAGMA table_info(critique_rounds)")}:
            raise


def text_digest(text: str) -> str:
    """sha256 of the exact text (only final line breaks dropped): the key a reviewed artifact and the text later
    sent are compared by (nv-slang-chain ci_taint keeps the same rule). No other normalization: a trailing space can
    change what a copied command does."""
    import hashlib
    return hashlib.sha256(str(text).rstrip("\r\n").encode("utf-8")).hexdigest()


class ClaimLost(RuntimeError):
    """The critique's claim expired and another call holds it now: this call may not record."""


def record_critique(session_id: str, stage: str, verdict: str = "", contents: Iterable[str] = (),
                    findings=None, claim: Optional[str] = None, usable: bool = True,
                    draft: Optional[str] = None, artifacts=None,
                    run_window_s: Optional[float] = None) -> Optional[int]:
    """One critique event; with ``verdict`` and ``contents`` also the reviewed artifacts' digests (same transaction),
    so a delivery can be held to the exact text an approving critique saw; with ``verdict`` also its round row
    (verdict + findings, and ``draft``: which draft of the stage it was about) for the round cap. ``claim``: the token
    claim_critique gave; the write happens only while that claim is still this call's (checked in the same
    transaction), else ClaimLost. ``usable=False``: a must-fix whose fixes stayed directions counts as a round but is
    NOT a critique (kind ``critique-unusable``: no digest, and critique_fresh does not count it).

    CRITIQUE RUN LIMIT: ``artifacts`` (the reviewed ``{name, content}`` list) is kept for a must-fix round, the run's
    hand-off draft. With ``run_window_s`` and a verdict the same transaction also counts the session's must-fix rounds
    in that window over every stage and draft (this one included) and returns the count, so exactly one call sees
    each count; and it drops this call's own claim, so a recorded verdict no longer holds a place under the run limit
    (claim_critique_in_run). Otherwise returns None."""
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if claim is not None and conn.execute(
                "SELECT 1 FROM critique_in_flight WHERE session_id = ? AND stage = ? AND token = ?",
                (session_id, stage, claim)).fetchone() is None:
            raise ClaimLost("the critique claim expired and another call holds it")
        cur = conn.execute(
            "INSERT INTO events (session_id, kind, stage) VALUES (?, ?, ?)",
            (session_id, "critique" if usable else "critique-unusable", stage),
        )
        if usable:
            for content in contents or ():
                conn.execute("INSERT INTO critique_texts (event_id, verdict, digest) VALUES (?, ?, ?)",
                             (cur.lastrowid, str(verdict or ""), text_digest(content)))
        run_n, now = None, time.time()
        if verdict:
            conn.execute("INSERT INTO critique_rounds (event_id, session_id, stage, verdict, findings, created_at, "
                         "draft) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (cur.lastrowid, session_id, stage, str(verdict), json.dumps(list(findings or [])),
                          now, draft))
            if verdict == "must-fix" and artifacts is not None:
                conn.execute("INSERT INTO critique_drafts (event_id, artifacts) VALUES (?, ?)",
                             (cur.lastrowid, json.dumps(list(artifacts))))
            if run_window_s is not None:
                run_n = conn.execute(_RUN_COUNT, (session_id, now - float(run_window_s))).fetchone()[0]
                if claim is not None:
                    conn.execute("DELETE FROM critique_in_flight WHERE session_id = ? AND stage = ? AND token = ?",
                                 (session_id, stage, claim))
        conn.commit()
        return run_n
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _newest_findings(findings) -> list[dict]:
    try:
        parsed = json.loads(findings)
    except (TypeError, ValueError):
        parsed = []
    return [f for f in parsed if isinstance(f, dict)] if isinstance(parsed, list) else []


def _must_fix_run(rows) -> tuple[int, list[dict]]:
    """``(n, findings)`` over ``(verdict, findings)`` rows, newest first: the must-fix rows before the first other
    verdict, and the newest one's findings."""
    n, newest = 0, []
    for verdict, findings in rows:
        if verdict != "must-fix":
            break
        if n == 0:
            newest = _newest_findings(findings)
        n += 1
    return n, newest


def critique_rounds(session_id: str, stage: str, window_s: float,
                    draft: Optional[str] = None) -> tuple[int, list[dict]]:
    """``(n, findings)``: n = this session's must-fix rounds for ``stage`` since its newest approve, counting only
    rounds newer than ``window_s`` seconds; findings = the newest must-fix's findings ([] when n is 0). With ``draft``
    only that draft's rows count: its must-fix rounds since ITS newest approve (an approve of another draft of the
    stage does not end them)."""
    stage_n, stage_findings, own_n, own_findings, _legacy_n = critique_round_counts(session_id, stage, window_s, draft)
    return (stage_n, stage_findings) if draft is None else (own_n, own_findings)


def critique_round_counts(session_id: str, stage: str, window_s: float,
                          draft: Optional[str] = None) -> tuple[int, list[dict], int, list[dict], int]:
    """``(stage_n, stage_findings, own_n, own_findings, legacy_n)`` from ONE read with one window cutoff: the stage's
    must-fix rounds since its newest approve (critique_rounds without a draft), ``draft``'s own since ITS newest
    approve (0 and [] when ``draft`` is None), and ``legacy_n``: the must-fix rounds since the newest approve among
    the rows that carry no draft (rows from before drafts were recorded; they age out with the window). The round
    cap reads ``own_n`` and ``legacy_n``; ``stage_n`` and its findings are context only."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT verdict, findings, draft FROM critique_rounds WHERE session_id = ? AND stage = ? "
            "AND created_at >= ? ORDER BY event_id DESC",
            (session_id, stage, time.time() - float(window_s)),
        ).fetchall()
    finally:
        conn.close()
    stage_n, stage_findings = _must_fix_run((v, f) for v, f, _d in rows)
    own_n, own_findings = (0, []) if draft is None else _must_fix_run((v, f) for v, f, d in rows if d == draft)
    legacy_n, _legacy_findings = _must_fix_run((v, f) for v, f, d in rows if d is None)
    return stage_n, stage_findings, own_n, own_findings, legacy_n


_RUN_COUNT = ("SELECT COUNT(*) FROM critique_rounds WHERE session_id = ? AND verdict = 'must-fix' "
              "AND created_at >= ?")


def critique_run_rounds(session_id: str, window_s: float) -> int:
    """CRITIQUE RUN LIMIT: this session's must-fix rounds newer than ``window_s`` seconds over EVERY stage and draft
    (an approve ends none of them)."""
    conn = _conn()
    try:
        return conn.execute(_RUN_COUNT, (session_id, time.time() - float(window_s))).fetchone()[0]
    finally:
        conn.close()


def critique_run_handoff(session_id: str, window_s: float) -> tuple[int, list[dict], Optional[list[dict]]]:
    """CRITIQUE RUN LIMIT: ``(n, findings, artifacts)`` from one snapshot: n as critique_run_rounds; findings and
    artifacts = the newest must-fix round's (its open findings and the draft it reviewed: the run's last draft).
    artifacts is None when that round kept no draft (recorded before the run limit existed)."""
    conn = _conn()
    try:
        conn.execute("BEGIN")
        cutoff = time.time() - float(window_s)
        n = conn.execute(_RUN_COUNT, (session_id, cutoff)).fetchone()[0]
        row = conn.execute(
            "SELECT r.findings, d.artifacts FROM critique_rounds r LEFT JOIN critique_drafts d "
            "ON d.event_id = r.event_id WHERE r.session_id = ? AND r.verdict = 'must-fix' AND r.created_at >= ? "
            "ORDER BY r.event_id DESC LIMIT 1", (session_id, cutoff)).fetchone()
        conn.commit()
    finally:
        conn.close()
    if row is None:
        return n, [], None
    try:
        parsed = json.loads(row[1]) if row[1] is not None else None
    except (TypeError, ValueError):
        parsed = None
    artifacts = None
    if isinstance(parsed, list):
        artifacts = [{"name": str(a.get("name") or ""), "content": a["content"]} for a in parsed
                     if isinstance(a, dict) and isinstance(a.get("content"), str)]
    return n, _newest_findings(row[0]), artifacts


def claim_critique_in_run(session_id: str, stage: str, stale_s: float, run_cap: int,
                          window_s: float) -> Optional[str]:
    """CRITIQUE RUN LIMIT: claim_critique, and also None when the session's must-fix rounds in the last ``window_s``
    seconds (critique_run_rounds) plus its critiques of OTHER stages still running reach ``run_cap``: each running
    critique may still come back must-fix, so overlapping critiques of different stages cannot pass the run limit
    together. As claim_critique, an abandoned claim (older than ``stale_s``) of this stage is taken over; one of
    another stage is dropped only when it alone keeps this claim out (its holder can then no longer record), so
    under the limit nothing changes (codex r3). One write transaction: two calls never both see the same room."""
    conn = _conn()
    try:
        token = secrets.token_hex(16)
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()   # after the write lock: a claim never starts out stale (codex r2)
        stale_before = now - float(stale_s)
        conn.execute("DELETE FROM critique_in_flight WHERE session_id = ? AND stage = ? AND claimed_at < ?",
                     (session_id, stage, stale_before))
        done = conn.execute(_RUN_COUNT, (session_id, now - float(window_s))).fetchone()[0]
        running_sql = "SELECT COUNT(*) FROM critique_in_flight WHERE session_id = ? AND stage <> ?"
        running = conn.execute(running_sql, (session_id, stage)).fetchone()[0]
        if done < int(run_cap) <= done + running:
            conn.execute("DELETE FROM critique_in_flight WHERE session_id = ? AND stage <> ? AND claimed_at < ?",
                         (session_id, stage, stale_before))
            running = conn.execute(running_sql, (session_id, stage)).fetchone()[0]
        cur = None
        if done + running < int(run_cap):
            cur = conn.execute("INSERT INTO critique_in_flight (session_id, stage, claimed_at, token) "
                               "VALUES (?, ?, ?, ?) ON CONFLICT (session_id, stage) DO NOTHING",
                               (session_id, stage, now, token))
        conn.commit()
        return token if cur is not None and cur.rowcount == 1 else None
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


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
    """True when any one draft of any stage of this session has reached ``cap`` must-fix rounds in the window (its
    rounds since ITS newest approve), or the rows that carry no draft (from before drafts were recorded) have, per
    stage. One read with one cutoff, so every count comes from the same rows."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT stage, draft, verdict FROM critique_rounds WHERE session_id = ? AND created_at >= ? "
            "ORDER BY event_id DESC",
            (session_id, time.time() - float(window_s)),
        ).fetchall()
    finally:
        conn.close()
    counts: dict = {}
    ended: set = set()
    for stage, draft, verdict in rows:
        key = (stage, draft)          # draft None: the legacy rows of the stage
        if key in ended:
            continue
        if verdict != "must-fix":
            ended.add(key)
            continue
        counts[key] = counts.get(key, 0) + 1
        if counts[key] >= cap:
            return True
    # the same sum the tool uses to refuse a round: a draft's own rounds plus its stage's legacy rows
    return any(own + counts.get((stage, None), 0) >= cap
               for (stage, draft), own in counts.items() if draft is not None)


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
    approve, as ``(stage, verdict)`` with verdict "" when none was recorded (``open``)."""

    stale: tuple
    open: tuple


def critique_state(session_id: str, required_stages: Iterable[str]) -> CritiqueState:
    stages = list(dict.fromkeys(s for s in (required_stages or []) if isinstance(s, str)))
    if not stages:
        return CritiqueState((), ())
    req = " UNION ALL ".join("SELECT ? AS stage" for _ in stages)
    conn = _conn()
    try:
        rows = conn.execute(
            f"WITH req AS ({req}), newest AS (SELECT req.stage AS stage, (SELECT MAX(id) FROM events "
            "WHERE session_id = ? AND kind = 'critique' AND stage = req.stage) AS crit FROM req) "
            "SELECT n.stage, COALESCE(n.crit, 0), "
            "(SELECT COALESCE(MAX(id), 0) FROM events WHERE session_id = ? AND kind = 'mutation'), "
            "(SELECT COUNT(*) FROM critique_texts c JOIN events ce ON ce.id = c.event_id "
            "WHERE c.event_id = n.crit AND ce.session_id = ?), "
            "(SELECT COUNT(*) FROM critique_texts c JOIN events ce ON ce.id = c.event_id "
            "WHERE c.event_id = n.crit AND ce.session_id = ? AND c.verdict = 'approve'), "
            "(SELECT MIN(COALESCE(c.verdict, '')) FROM critique_texts c JOIN events ce ON ce.id = c.event_id "
            "WHERE c.event_id = n.crit AND ce.session_id = ? AND COALESCE(c.verdict, '') <> 'approve') "
            "FROM newest n",
            (*stages, session_id, session_id, session_id, session_id, session_id),
        ).fetchall()
    finally:
        conn.close()
    stale, open_ = [], []
    for stage, crit, mut, n, approves, other in rows:
        if crit == 0 or crit < mut:
            stale.append(stage)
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
