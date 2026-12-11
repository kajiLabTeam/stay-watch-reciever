from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from stay_watch.config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT,
    msd TEXT,
    rssi INTEGER,
    count INTEGER
)
"""

# 1スキャンごとの結果。受信機が正常に受信できていたかをサーバへ伝える。
SCANS_SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    healthy INTEGER,
    adv_count INTEGER
)
"""

# ウォッチドッグの状態（1行のみ）。POST では消さない。
WATCHDOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS watchdog (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    recovery_attempts INTEGER NOT NULL DEFAULT 0,
    last_reboot_at REAL NOT NULL DEFAULT 0
)
"""


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.execute(SCHEMA)
        conn.execute(SCANS_SCHEMA)
        conn.execute(WATCHDOG_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO watchdog (id) VALUES (1)")


def clear() -> None:
    with connect() as conn:
        conn.execute("DELETE FROM users")
        conn.execute("DELETE FROM scans")


def record_scan(conn: sqlite3.Connection, healthy: bool, adv_count: int) -> None:
    conn.execute(
        "INSERT INTO scans (healthy, adv_count) VALUES (?, ?)",
        (int(healthy), adv_count),
    )


def upsert_beacon(conn: sqlite3.Connection, uuid: str, msd: str, rssi: int) -> None:
    """観測を1行追加する（集計は snapshot で行う）。

    既存行を UPDATE すると、POST の集計〜削除の間に書かれた観測が削除範囲に入って
    失われるため、常に追加のみとする。
    """
    conn.execute(
        "INSERT INTO users (uuid, msd, rssi, count) VALUES (?, ?, ?, 1)",
        (uuid, msd, rssi),
    )


def snapshot() -> dict:
    """POST する内容と、POST 後に削除する範囲（id の上限）をまとめて取得する。"""
    with connect() as conn:
        max_user_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM users").fetchone()[0]
        max_scan_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM scans").fetchone()[0]
        rows = conn.execute(
            "SELECT uuid, msd, SUM(rssi), SUM(count) FROM users WHERE id <= ? "
            "GROUP BY uuid, msd ORDER BY MIN(id)",
            (max_user_id,),
        ).fetchall()
        scan_count, adv_count = conn.execute(
            "SELECT COALESCE(SUM(healthy), 0), COALESCE(SUM(adv_count), 0) "
            "FROM scans WHERE id <= ?",
            (max_scan_id,),
        ).fetchone()
    return {
        "beacons": [
            {"uuid": r[0], "msd": r[1], "rssi": math.floor(r[2] / r[3])} for r in rows
        ],
        "scan_count": int(scan_count),
        "adv_count": int(adv_count),
        "max_user_id": max_user_id,
        "max_scan_id": max_scan_id,
    }


def delete_upto(max_user_id: int, max_scan_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM users WHERE id <= ?", (max_user_id,))
        conn.execute("DELETE FROM scans WHERE id <= ?", (max_scan_id,))


def aggregated_beacons() -> list[dict]:
    return snapshot()["beacons"]
