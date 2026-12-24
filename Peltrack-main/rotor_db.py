"""Small database (SQLite, one file: rotor_state.db) that remembers the rotor.

It survives a power cut and a PC restart. Tables:
  last_position  one row: the newest AZ / EL, how far the cable is turned, which satellite
  events         history: START, power lost, power back, parked ... with AZ / EL
  settings       small settings, e.g. what we last told the rotor about its self-test

Look inside with any SQLite viewer (e.g. "DB Browser for SQLite").
PELTRACK_DB can point to another file (used by the tests).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any, Dict, Optional

DB_FILE = os.getenv("PELTRACK_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                "rotor_state.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS last_position(
  id INTEGER PRIMARY KEY CHECK(id = 1), saved_at TEXT, rotor_az REAL, true_az REAL, el REAL,
  raw_pan REAL, cable_deg REAL, cable_sure INTEGER, satellite TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, event TEXT, rotor_az REAL, el REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""

# Saving takes 20-400 ms on a slow disk. Peltrack steers the motors in the same program, and a
# late STOP means the antenna overshoots, so writes are done by a separate (real) thread.
try:
    from eventlet import patcher as _patcher
    _threading, _queue = _patcher.original("threading"), _patcher.original("queue")
except ImportError:
    import queue as _queue
    import threading as _threading
_jobs = _queue.Queue()
_error = ""            # set by the writer, logged once by the caller
_logged = False


def _run(sql: str, args: tuple = ()) -> Optional[Dict[str, Any]]:
    """One statement in its own connection; returns the first row, if any."""
    global _error
    try:
        con = sqlite3.connect(DB_FILE, timeout=2)
        try:
            con.row_factory = sqlite3.Row
            con.executescript(_SCHEMA)
            row = con.execute(sql, args).fetchone()
            con.commit()
            return dict(row) if row else None
        finally:
            con.close()
    except sqlite3.Error as err:
        _error = str(err)
        return None


def _writer() -> None:
    while True:
        job = _jobs.get()
        _run(*job)
        _jobs.task_done()


_threading.Thread(target=_writer, daemon=True, name="rotor-db").start()


def _write(sql: str, args: tuple) -> None:
    global _logged
    _jobs.put((sql, args))
    if _error and not _logged:         # a database problem never stops the rotor code
        _logged = True
        logging.warning("Rotor database problem (%s): %s", DB_FILE, _error)


def _read(sql: str, args: tuple = ()) -> Optional[Dict[str, Any]]:
    _jobs.join()                       # everything saved before this must be in the file
    return _run(sql, args)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# Newest values are also kept in memory, so the control panel's status needs no disk access.
_cache: Dict[str, Any] = {}


def _cached(key: str, sql: str, args: tuple = ()) -> Optional[Dict[str, Any]]:
    if key not in _cache:
        _cache[key] = _read(sql, args)
    return _cache[key]


def save_position(rotor_az: float, true_az: float, el: float, raw_pan: float,
                  cable_deg: float, cable_sure: bool, satellite: str = "") -> None:
    row = {"id": 1, "saved_at": _now(), "rotor_az": round(rotor_az, 2), "true_az": round(true_az, 2),
           "el": round(el, 2), "raw_pan": round(raw_pan, 2), "cable_deg": round(cable_deg, 2),
           "cable_sure": int(cable_sure), "satellite": satellite}
    _cache["last_position"] = row
    _write("INSERT OR REPLACE INTO last_position VALUES(?,?,?,?,?,?,?,?,?)", tuple(row.values()))


def last_position() -> Optional[Dict[str, Any]]:
    return _cached("last_position", "SELECT * FROM last_position WHERE id = 1")


def event(name: str, rotor_az: Optional[float] = None, el: Optional[float] = None,
          detail: str = "") -> None:
    row = {"at": _now(), "event": name, "rotor_az": None if rotor_az is None else round(rotor_az, 2),
           "el": None if el is None else round(el, 2), "detail": detail}
    _cache["event " + name] = row
    _write("INSERT INTO events(at, event, rotor_az, el, detail) VALUES(?,?,?,?,?)", tuple(row.values()))


def last_event(name: str) -> Optional[Dict[str, Any]]:
    return _cached("event " + name,
                   "SELECT * FROM events WHERE event = ? ORDER BY id DESC LIMIT 1", (name,))


def get_setting(key: str, default: str = "") -> str:
    row = _cached("setting " + key, "SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    _cache["setting " + key] = {"value": value}
    _write("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))


def flush() -> None:
    """Wait until everything is in the file (can take a second: never call it while moving)."""
    _jobs.join()
