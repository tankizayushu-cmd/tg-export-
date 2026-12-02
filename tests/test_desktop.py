import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from telethon import types
from tg_export.desktop import engine
from tg_export.desktop.archive import publish
from tg_export.desktop.gui import dates
from tg_export.desktop.storage import ArchiveError, Store, checked
from tg_export.formatters import format_message_text

UTC = timezone.utc
DAY = datetime(2026, 1, 1, tzinfo=UTC)


def message(mid, text="Русский текст 🚙", attachment=False, protected=False):
    return NS(id=mid, date=DAY + timedelta(minutes=mid), media=types.MessageMediaDocument() if attachment else None,
              document=NS(id=mid+1000) if attachment else None, file=NS(name="../данные.pdf", size=5, ext=".pdf",
              mime_type="application/pdf") if attachment else None, raw_text=text, sender=None, sender_id=None,
              post=True, post_author="Тестовый автор", grouped_id=None, entities=None, action=None,
              reactions=None, reply_to=None, noforwards=protected)


class Client:
    def __init__(self, rows):
        self.rows = rows
        self.downloads = []
        self.failure = None
        self.after = None
        self.starts = []

    async def get_me(self):
        return NS(id=123)

    async def get_messages(self, entity, ids=None, **kw):
        if ids is None:
            return NS(total=len(self.rows))
        return [next((r for r in self.rows if r.id == n), None) for n in ids]

    async def iter_messages(self, entity, min_id, **kw):
        self.starts.append(min_id)
        for msg in self.rows:
            if msg.id > min_id:
                yield msg
                if self.after:
                    self.after(msg)

    async def download_media(self, msg, file, progress_callback, **kw):
        self.downloads.append(msg.id)
        if self.failure == "empty":
            return None
        data = b"123" if self.failure == "short" else b"12345"
        file.write(data)
        await progress_callback(len(data),5)
        return file


def group(protected=False):
    return types.Chat(id=1, title="Синтетическая группа", photo=types.ChatPhotoEmpty(),
                      participants_count=1, date=DAY, version=1, noforwards=protected)


def run(base, client, ctrl=None, protected=False, selected=None, start=None, end=None):
    return asyncio.run(engine.export(client, group(protected), base, start, end,
                                     selected or list(engine.LABELS), ctrl or engine.Control(lambda *a: None)))


def rows(root):
    db = sqlite3.connect(root / "data/state.sqlite")
    try:
        return [json.loads(r[0]) for r in db.execute("SELECT payload FROM message ORDER BY id")]
    finally:
        db.close()


@pytest.mark.parametrize("protected_group", [False, True])
def test_protection(tmp_path, protected_group):
    client = Client([message(1,"private-sentinel",True,not protected_group)])
    root, status = run(tmp_path,client,protected=protected_group)
    assert status == "Завершено" and not client.downloads
    assert rows(root)[0]["reason"] == engine.PROTECTED
    assert all(b"private-sentinel" not in p.read_bytes() for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("failure", ["empty","short"])
def test_failed_download_repair_and_update(tmp_path, failure):
    client = Client([message(17,attachment=True)])
    client.failure = failure
    root, _ = run(tmp_path, client)
    assert "file" not in rows(root)[0] and rows(root)[0]["reason"]
    assert not list(root.rglob("*.part"))
    client.failure = None
    run(tmp_path, client)
    filename = root / rows(root)[0]["file"]
    assert filename.parent == root / "documents" and filename.read_bytes() == b"12345"
    filename.unlink()
    run(tmp_path, client)
    assert filename.is_file()
    client.rows.append(message(25))
    run(tmp_path, client)
    assert client.downloads == [17,17,17]
    assert [r["id"] for r in rows(root)] == [17,25]


def test_stop_resume(tmp_path):
    ctrl = engine.Control(lambda *a: None)
    client = Client([message(i,attachment=True) for i in [3,9,25]])
    client.after = lambda m: ctrl.stopped.set()
    root, status = run(tmp_path,client,ctrl)
    assert status.startswith("Остановлено") and len(rows(root)) == 1
    old_index = (root/"index.html").read_bytes()
    client.after = None
    run(tmp_path, client)
    assert client.starts == [0,3] and client.downloads == [3,9,25]
    assert (root/"index.html").read_bytes() != old_index


def test_range_types_and_reply(tmp_path):
    client = Client([message(1),message(2,attachment=True),message(3)])
    client.rows[1].reply_to = NS(reply_to_msg_id=1, reply_to_top_id=1, forum_topic=True)
    root,_ = run(tmp_path,client,selected=["text"],start=client.rows[1].date,end=client.rows[2].date)
    row, = rows(root)
    assert row["id"] == 2 and row["topic"] == row["reply"] == 1 and row["reason"]
    assert not client.downloads
    assert dates("2026-01-01","2026-01-01") == (DAY,DAY+timedelta(days=1))
    with pytest.raises(ArchiveError):
        dates("2026-01-05","2026-01-01")


def test_atomic_publish_and_lock(tmp_path, monkeypatch):
    s = Store(tmp_path, {"peer":1})
    try:
        with pytest.raises(ArchiveError):
            Store(tmp_path, {"peer":1})
        publish(s,"Тест","Готово")
        original = (s.root/"index.html").read_bytes()
        from tg_export.desktop import archive
        def fail(*a):
            raise OSError("disk full")
        monkeypatch.setattr(archive,"chunk",fail)
        s.save({"id":8,"date":DAY.isoformat(),"kind":"text"})
        with pytest.raises(OSError):
            publish(s,"Изменённый","Готово")
        assert original == (s.root/"index.html").read_bytes()
    finally:
        s.close()


def test_paths_links(tmp_path):
    with pytest.raises(ArchiveError):
        checked(tmp_path,"../outside")
    link = tmp_path / "escape"
    try:
        link.symlink_to(tmp_path.parent, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(ArchiveError):
            checked(tmp_path,"escape/foo")
    for url in ["javascript:alert(1)","file:///etc/passwd","data:text/html,test","//example.org"]:
        assert format_message_text("ссылка",[types.MessageEntityTextUrl(0,6,url)]) == "ссылка"


def test_retries(tmp_path,monkeypatch):
    calls = []
    async def fake_sleep(_):
        pass
    clock = iter(range(0,100,3))
    monkeypatch.setattr(engine, "time", NS(monotonic=lambda: next(clock)))
    monkeypatch.setattr(engine.asyncio, "sleep", fake_sleep)
    async def fetch():
        calls.append(1)
        if len(calls) == 1:
            raise engine.errors.FloodWaitError(None, capture=1)
        if len(calls) == 2:
            raise ConnectionError
        return True
    assert asyncio.run(engine.Control(lambda *a: None).call(fetch))
    assert len(calls) == 3
