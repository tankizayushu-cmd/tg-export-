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
    assert "Записей с защитой noforwards: 1" in status and not client.downloads
    row, = rows(root)
    flag = "chat.noforwards" if protected_group else "message.noforwards"
    assert row["reason"] == engine.protection_reason([flag]) and row["original_kind"] == "pdf"
    assert row["author"] == "Тестовый автор" and not {"file","text","name","html"} & row.keys()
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


@pytest.mark.parametrize("linked_id", [22, None])
def test_discussion_ids_resume_and_protection(tmp_path, linked_id):
    post = message(5)
    post.replies = NS(comments=True, channel_id=linked_id)
    comment = message(5,"Комментарий",True)
    comment.reply_to = NS(reply_to_msg_id=2)
    chat = types.Channel(id=22,title="Ветка",photo=types.ChatPhotoEmpty(),date=DAY,megagroup=True)

    class DiscussionClient(Client):
        async def __call__(self, request):
            assert request.msg_id == post.id
            return NS(chats=[chat], messages=[NS(peer_id=types.PeerChannel(22),id=2,noforwards=False)])

        async def iter_messages(self, entity, min_id, **kw):
            if entity is chat:
                assert kw["reply_to"] == 2
                if comment.id > min_id:
                    yield comment
            else:
                async for msg in super().iter_messages(entity,min_id,**kw):
                    yield msg

    client = DiscussionClient([post])
    root,_ = run(tmp_path,client)
    run(tmp_path,client)
    assert client.downloads == [5]
    db = sqlite3.connect(root / "data/state.sqlite")
    try:
        row = json.loads(db.execute("SELECT payload FROM comment").fetchone()[0])
        assert row["peer"] == -1000000000022 and row["id"] == row["reply_post"] == post.id
        assert Path(row["file"]).name.startswith("-1000000000022-")
        assert (root / row["file"]).stat().st_size == 5
        assert "#g-1000000000022m5" in "".join(p.read_text(encoding="utf-8") for p in (root/"messages").glob("*.js"))
        assert db.execute("SELECT count(*) FROM message").fetchone()[0] == 1
        chat.noforwards = True
        run(tmp_path,client)
        assert db.execute("SELECT reason FROM discussion").fetchone()[0] == engine.protection_reason(["chat.noforwards"])
        assert engine.PROTECTED in (root/"export_report.html").read_text(encoding="utf-8")
    finally:
        db.close()


def test_authentication_code_2fa_restart_logout(tmp_path,monkeypatch):
    from tg_export.desktop import account
    from telethon.errors import SessionPasswordNeededError
    import base64
    import os

    vault = tmp_path / "account.dpapi"
    monkeypatch.setattr(account, "vault_path", lambda: vault)
    # The Windows build's EXE smoke test exercises the actual DPAPI implementation.
    if os.name != "nt":
        monkeypatch.setattr(account, "dpapi", lambda value,decrypt=False:
                            base64.b64decode(value) if decrypt else base64.b64encode(value))
    monkeypatch.setattr(account,"StringSession",lambda saved:saved)
    requests = []
    class Fake:
        def __init__(self, saved, key, secret, **kw):
            self.authorized = bool(saved)
            self.session = NS(save=lambda:"test-only-session")
        async def connect(self): pass
        def is_connected(self): return True
        async def is_user_authorized(self): return self.authorized
        async def send_code_request(self, phone): return NS(phone_code_hash="transient")
        async def sign_in(self,*args,**kw):
            if "password" not in kw:
                assert args[1] == "transient-code"
                raise SessionPasswordNeededError(None)
            assert kw["password"] == "transient-password"
            self.authorized = True
        async def log_out(self): return True
    monkeypatch.setattr(account,"TelegramClient",Fake)
    async def simulate():
        answers = iter([" 1234\n"," "+("ab"*16)+"\n","+10000000","transient-code","transient-password"])
        async def prompt(title,label,secret):
            requests.append(title)
            return next(answers)
        await account.Account().connect(prompt)
        assert b"test-only-session" not in vault.read_bytes()
        value = account.dpapi(vault.read_bytes(), decrypt=True)
        assert b"transient" not in value and b"+10000000" not in value
        restarted = account.Account()
        assert (await restarted.connect(prompt)).authorized
        await restarted.logout(prompt)
    asyncio.run(simulate())
    assert len(requests) == 5 and not vault.exists()


def test_interrupted_attachment_never_commits_partial(tmp_path):
    ctrl = engine.Control(lambda *a: None)
    class Interrupted(Client):
        async def download_media(self, msg, file, progress_callback, **kw):
            file.write(b"incomplete")
            ctrl.stopped.set()
            await progress_callback(2,5)
    root,status = run(tmp_path,Interrupted([message(1,attachment=True)]),ctrl)
    assert status.startswith("Остановлено") and not rows(root)
    assert not list((root/"documents").iterdir())
    run(tmp_path, Client([message(1,attachment=True)]))
    assert rows(root)[0]["size"] == 5


def test_pause_continue_stop():
    async def simulate():
        ctrl = engine.Control(lambda *a: None)
        ctrl.paused.set()
        task = asyncio.create_task(ctrl.checkpoint())
        await asyncio.sleep(.01)
        assert not task.done()
        ctrl.paused.clear()
        await asyncio.wait_for(task,timeout=2)
        ctrl.stopped.set()
        with pytest.raises(engine.Stopped):
            await ctrl.checkpoint()
    asyncio.run(simulate())


def test_disk_full_preserves_checkpoint(tmp_path,monkeypatch):
    from tg_export.desktop import storage
    client = Client([message(3)])
    root,_ = run(tmp_path,client)
    original = (root/"index.html").read_bytes()
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda path: NS(free=0))
    with pytest.raises(ArchiveError):
        run(tmp_path,client)
    assert rows(root)[0]["id"] == 3 and original == (root/"index.html").read_bytes()


def test_private_message_link_uses_marked_peer_id():
    chat = group()
    class Resolver:
        async def get_entity(self, target):
            assert target == -1000000000022
            return chat
    assert asyncio.run(engine.resolve(Resolver(), "https://t.me/c/22/81")) is chat


def test_mixed_content_and_actual_rpc_diagnostic(tmp_path):
    from telethon import functions
    class Denied(Client):
        async def download_media(self, msg, **kw):
            if msg.id == 3:
                raise engine.errors.FileReferenceExpiredError(functions.upload.GetFileRequest(None,0,4096))
            return await super().download_media(msg, **kw)

    protected = message(2, "hidden-text", True)
    protected.chat = NS(noforwards=True)
    protected.file.name = "hidden-filename"
    protected.reply_to = NS(reply_to_msg_id=1)
    protected.reactions = NS(results=[NS(reaction=NS(emoticon="👍"),count=7)])
    client = Denied([message(1,attachment=True), protected, message(3,"Открытая подпись",True),message(4)])
    root, _ = run(tmp_path,client)
    kept, meta, failed, text = rows(root)
    assert kept["file"] and client.downloads == [1] and "reason" not in text
    assert meta["reply"] == 1 and meta["reactions"] == [["👍",7]]
    assert "message.chat.noforwards" in meta["reason"]
    assert failed["text"] == "Открытая подпись" and "file" not in failed
    report = (root/"export_report.html").read_text("utf-8")
    for value in ("FileReferenceExpiredError","FILE_REFERENCE_EXPIRED","GetFileRequest","RPC 400"):
        assert value in report and value in failed["reason"]
    assert all(b"hidden-" not in p.read_bytes() for p in root.rglob("*") if p.is_file())


def test_legacy_protection_metadata_repair(tmp_path):
    client = Client([message(2,attachment=True),message(3)])
    root,_ = run(tmp_path, client, protected=True)
    with sqlite3.connect(root/"data/state.sqlite") as db:
        for m in client.rows:
            raw = json.dumps(dict(id=m.id,date=m.date.isoformat(),kind="protected",reason=engine.PROTECTED))
            db.execute("UPDATE message SET payload=?,reason=?,retry=0 WHERE id=?", (raw,engine.PROTECTED,m.id))
        db.execute("PRAGMA user_version=0")
    client.rows.pop()
    run(tmp_path, client, protected=True)
    row, gone = rows(root)
    assert row["author"] and row["original_kind"]=="pdf" and not client.downloads
    assert "пустой ответ" in gone["reason"]
    with sqlite3.connect(root/"data/state.sqlite") as db:
        assert db.execute("SELECT sum(retry) FROM message").fetchone()[0] == 0
        assert db.execute("SELECT cursor FROM state").fetchone()[0] == 3


def test_rpc_diagnostic_does_not_dump_requests_or_freeform_text():
    from telethon import functions
    request = functions.auth.SendCodeRequest("+secret-phone",12,"secret-hash",None)
    detail = engine.describe(engine.errors.BadRequestError(request,"sensitive input secret-hash",400))
    assert "BadRequestError" in detail and "SendCodeRequest" in detail and "secret" not in detail
    assert "API ID" not in engine.describe(engine.errors.ChannelPrivateError(request))
