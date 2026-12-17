"""Local saved-programme and viewing state."""

import math
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SavedProgramme:
    pid: str
    title: str
    image_url: str | None


@dataclass(frozen=True)
class Progress:
    pid: str
    title: str
    position: float
    duration: float
    image_url: str | None
    updated: str


class State:
    def __init__(self, path=None):
        if path is None:
            base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            directory = base / "limegrove"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = directory / "state.sqlite3"
        self.path = Path(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS saved (
                    pid TEXT PRIMARY KEY, title TEXT NOT NULL, image_url TEXT,
                    updated TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY, value INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS progress (
                    pid TEXT PRIMARY KEY, title TEXT NOT NULL, position REAL NOT NULL,
                    duration REAL NOT NULL, image_url TEXT, updated TEXT NOT NULL
                );
            """)

    def _write(self, sql, values):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(sql, values).rowcount

    def _read(self, sql, values=()):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql, values).fetchall()

    def save_programme(self, pid, title, image_url=None):
        self._write(
            """INSERT INTO saved VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            ON CONFLICT(pid) DO UPDATE SET title=excluded.title, image_url=excluded.image_url,
            updated=excluded.updated""",
            (pid, title, image_url),
        )

    def remove_programme(self, pid):
        self._write("DELETE FROM saved WHERE pid=?", (pid,))

    def saved(self):
        return [
            SavedProgramme(*row)
            for row in self._read("SELECT pid,title,image_url FROM saved ORDER BY updated DESC,pid")
        ]

    def is_saved(self, pid):
        return bool(self._read("SELECT 1 FROM saved WHERE pid=?", (pid,)))

    def record_progress(self, pid, title, position, duration, image_url=None):
        if not (math.isfinite(position) and math.isfinite(duration) and 0 < position < duration):
            return
        self._write(
            """INSERT INTO progress VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            ON CONFLICT(pid) DO UPDATE SET title=excluded.title, position=excluded.position,
            duration=excluded.duration, image_url=excluded.image_url, updated=excluded.updated""",
            (pid, title, position, duration, image_url),
        )

    def clear_progress(self, pid):
        self._write("DELETE FROM progress WHERE pid=?", (pid,))

    def forget_progress(self, entry: Progress) -> bool:
        """Only forget the checkpoint the viewer saw, never a newer one."""
        return bool(
            self._write(
                "DELETE FROM progress WHERE pid=? AND updated=? AND position=? AND duration=?",
                (entry.pid, entry.updated, entry.position, entry.duration),
            )
        )

    def restore_progress(self, entry: Progress) -> bool:
        """Undo a removal at its original place without overwriting subsequent playback."""
        return bool(
            self._write(
                "INSERT INTO progress VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(pid) DO NOTHING",
                (
                    entry.pid,
                    entry.title,
                    entry.position,
                    entry.duration,
                    entry.image_url,
                    entry.updated,
                ),
            )
        )

    def progress(self, pid):
        rows = self._read(
            "SELECT pid,title,position,duration,image_url,updated FROM progress WHERE pid=?", (pid,)
        )
        return Progress(*rows[0]) if rows else None

    def continue_watching(self, *, limit=-1):
        return [
            Progress(*row)
            for row in self._read(
                "SELECT pid,title,position,duration,image_url,updated FROM progress "
                "ORDER BY updated DESC,pid LIMIT ?",
                (limit,),
            )
        ]

    def autoplay_next(self):
        rows = self._read("SELECT value FROM settings WHERE key='autoplay_next'")
        return not rows or bool(rows[0][0])

    def set_autoplay_next(self, value):
        self._write(
            "INSERT INTO settings VALUES ('autoplay_next', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (int(bool(value)),),
        )

    def tv_licence_confirmed(self) -> bool:
        rows = self._read("SELECT value FROM settings WHERE key='tv_licence_confirmed'")
        return bool(rows and rows[0][0])

    def set_tv_licence_confirmed(self, confirmed):
        if confirmed:
            self._write("INSERT OR REPLACE INTO settings VALUES ('tv_licence_confirmed', 1)", ())
        else:
            self._write("DELETE FROM settings WHERE key='tv_licence_confirmed'", ())

    def vulkan_sdr(self) -> bool:
        rows = self._read("SELECT value FROM settings WHERE key='vulkan_sdr'")
        return not rows or bool(rows[0][0])

    def set_vulkan_sdr(self, value):
        self._write(
            "INSERT INTO settings VALUES ('vulkan_sdr', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (int(bool(value)),),
        )
