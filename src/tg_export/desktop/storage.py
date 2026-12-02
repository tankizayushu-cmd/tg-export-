"""Transactional desktop archive state. The cursor is committed with its message."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


class ArchiveError(Exception):
    """A fixed, user-facing message safe to display in the operation log."""


def checked(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.is_relative_to(root) or ".." in Path(relative).parts or Path(relative).is_absolute():
        raise ArchiveError("Недопустимый путь в архиве.")
    for item in [path, *path.parents]:
        if item == root.parent:
            break
        if item.is_symlink() or (item.exists() and
                getattr(item.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ArchiveError("Папка архива содержит ссылку или точку повторной обработки.")
    return path


def reserve(path: Path, size: int = 0):
    if shutil.disk_usage(path).free < size + 32 * 1024**2:
        raise ArchiveError("Недостаточно места. Освободите место и продолжите выгрузку.")


@contextmanager
def temporary(path: Path):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tg-", suffix=".part", delete=False) as f:
        name = Path(f.name)
    try:
        yield name
    finally:
        name.unlink(missing_ok=True)


def atomic(path: Path, data: bytes):
    with temporary(path) as tmp:
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, base: Path, scope: dict):
        self.scope = scope
        signature = encode(scope)
        key = hashlib.sha256(signature.encode()).hexdigest()[:20]
        base = base.resolve(strict=True)
        self.root = checked(base, f"Telegram-{scope['peer']}-{key}")
        self.root.mkdir(exist_ok=True)
        marker = checked(self.root, ".telegram-export")
        if not marker.exists():
            if any(self.root.iterdir()):
                raise ArchiveError("Папка уже занята другим архивом.")
            with marker.open("x", encoding="utf-8") as f:
                f.write(signature)
        if marker.read_text(encoding="utf-8") != signature:
            raise ArchiveError("Параметры архива не совпадают.")
        folders = ("assets", "data", "messages", "photos", "videos", "voice", "documents", "stickers")
        for folder in folders:
            checked(self.root, folder).mkdir(exist_ok=True)
        reserve(self.root)
        for name in ("lock", "state"):
            for suffix in ("", "-journal", "-wal", "-shm"):
                checked(self.root, f"data/{name}.sqlite{suffix}")
        self.lock = sqlite3.connect(self.root / "data/lock.sqlite", timeout=0)
        try:
            self.lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            self.lock.close()
            raise ArchiveError("Этот архив уже открыт для записи.") from exc
        try:
            # The exclusive lock also covers recovery of an interrupted download/publication.
            for folder in ("", *folders):
                for part in (self.root / folder).glob(".tg-*.part"):
                    checked(self.root, part.relative_to(self.root).as_posix()).unlink()
            self.db = sqlite3.connect(self.root / "data/state.sqlite")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS message(
                    id INTEGER PRIMARY KEY, payload TEXT NOT NULL, file TEXT, size INTEGER NOT NULL,
                    reason TEXT NOT NULL, retry INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS discussion(post INTEGER PRIMARY KEY, channel INTEGER NOT NULL,
                    cursor INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS comment(peer INTEGER NOT NULL, id INTEGER NOT NULL,
                    post INTEGER NOT NULL, payload TEXT NOT NULL, file TEXT, size INTEGER NOT NULL,
                    reason TEXT NOT NULL, retry INTEGER NOT NULL, PRIMARY KEY(peer,id));
                CREATE INDEX IF NOT EXISTS comment_post ON comment(post,id);
                CREATE TABLE IF NOT EXISTS state(cursor INTEGER NOT NULL);
                INSERT INTO state SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM state);
                CREATE TABLE IF NOT EXISTS event(id INTEGER PRIMARY KEY, detail TEXT NOT NULL);
            """)
            # Older builds committed protected rows with only ID/date and advanced the cursor.
            # Queue those IDs exactly once so an existing archive gains the available metadata.
            if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                with self.db:
                    for table in ("message", "comment"):
                        self.db.execute(f"UPDATE {table} SET retry=1 WHERE reason=?",
                                        ("Защита содержимого Telegram",))
                    self.db.execute("PRAGMA user_version=1")
        except BaseException:
            self.lock.close()
            raise

    def close(self):
        self.db.close()
        self.lock.close()

    @property
    def cursor(self):
        return self.db.execute("SELECT cursor FROM state").fetchone()[0]

    def save(self, row, retry=False):
        values = (row["id"], encode(row), row.get("file"), row.get("size", 0), row.get("reason", ""), retry)
        with self.db:
            if "peer" in row:
                self.db.execute("INSERT OR REPLACE INTO comment(peer,post,id,payload,file,size,reason,retry) "
                                "VALUES(?,?,?,?,?,?,?,?)", (row["peer"], row["post"], *values))
                self.db.execute("UPDATE discussion SET cursor=max(cursor,?) WHERE post=?", (row["id"], row["post"]))
            else:
                self.db.execute("INSERT OR REPLACE INTO message VALUES(?,?,?,?,?,?)", values)
                self.db.execute("UPDATE state SET cursor=max(cursor,?)", (row["id"],))
                if "comments_channel" in row:
                    self.db.execute("INSERT OR IGNORE INTO discussion(post,channel) VALUES(?,?)",
                                    (row["id"], row["comments_channel"]))

    def unavailable(self, mid, post):
        table = "message" if post is None else "comment"
        where, args = ("id=?", (mid,)) if post is None else ("id=? AND post=?", (mid, post))
        raw, = self.db.execute(f"SELECT payload FROM {table} WHERE {where}", args).fetchone()
        row = json.loads(raw)
        row["reason"] = "Telegram не вернул сообщение при повторном чтении (пустой ответ)."
        self.save(row)
        self.event(f"#{mid} · {row['reason']}")

    def protected_count(self):
        return sum(self.db.execute(f"SELECT count(*) FROM {table} WHERE reason LIKE ?",
                   ("Защита содержимого Telegram%",)).fetchone()[0] for table in ("message", "comment"))

    def event(self, detail):
        with self.db:
            self.db.execute("INSERT INTO event(detail) VALUES(?)", (detail,))

    def stats(self):
        values = self.db.execute("""SELECT count(*), count(file), coalesce(sum(reason!=''),0),
                       coalesce(sum(size),0) FROM (SELECT file,size,reason FROM message
                       UNION ALL SELECT file,size,reason FROM comment)""").fetchone()
        threads = self.db.execute("SELECT count(*) FROM discussion WHERE reason!=''").fetchone()[0]
        return values[0], values[1], values[2]+threads, values[3]

    def verify_files(self):
        for raw, filename, size in self.db.execute("""
                SELECT payload,file,size FROM message WHERE file IS NOT NULL
                UNION ALL SELECT payload,file,size FROM comment WHERE file IS NOT NULL"""):
            path = checked(self.root, filename)
            if path.is_file() and size > 0 and path.stat().st_size == size:
                continue
            row = json.loads(raw)
            row.pop("file", None)
            row.pop("size", None)
            row["reason"] = "Локальный файл отсутствует или изменился"
            self.save(row, retry=True)
