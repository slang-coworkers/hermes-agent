"""nv-fleet-gates stores: a critique event can carry its verdict and the digests of the reviewed artifacts."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

STORES = Path(__file__).resolve().parents[2] / "plugins" / "nv-fleet-gates" / "stores.py"


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    spec = importlib.util.spec_from_file_location("_nvfg_stores_under_test", STORES)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp_path / "home" / "plugin-data" / "nv-fleet-gates" / "data.db"


def _rows(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT e.session_id, e.stage, c.verdict, c.digest FROM events e "
            "JOIN critique_texts c ON c.event_id = e.id ORDER BY e.id, c.rowid").fetchall()
    finally:
        conn.close()


def test_digest_is_exact_text_minus_final_line_breaks(stores):
    mod, _ = stores
    assert mod.text_digest("a b\n") == mod.text_digest("a b") == mod.text_digest("a b\r\n")
    assert mod.text_digest("a b ") != mod.text_digest("a b")
    assert mod.text_digest(" a b") != mod.text_digest("a b")


def test_record_critique_old_signature_writes_no_texts(stores):
    mod, db = stores
    mod.record_critique("s1", "OUTPUT_REVIEW")
    assert mod.critique_fresh("s1", ["OUTPUT_REVIEW"])
    assert _rows(db) == []


def test_record_critique_keeps_verdict_and_each_artifact_digest(stores):
    mod, db = stores
    mod.record_critique("s1", "OUTPUT_REVIEW", "must-fix", ["draft one"])
    mod.record_critique("s1", "OUTPUT_REVIEW", "approve", ["draft two", "extra"])
    assert _rows(db) == [
        ("s1", "OUTPUT_REVIEW", "must-fix", mod.text_digest("draft one")),
        ("s1", "OUTPUT_REVIEW", "approve", mod.text_digest("draft two")),
        ("s1", "OUTPUT_REVIEW", "approve", mod.text_digest("extra")),
    ]
