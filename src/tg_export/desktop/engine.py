"""Resumable, permission-aware history reader for the desktop application."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import threading
import time
from pathlib import Path

from telethon import errors, types, utils

from tg_export.config import ensure_utc
from tg_export.fetcher import entity_name, _get_service_text, _parse_channel_ref
from tg_export.formatters import format_message_text
from .storage import ArchiveError, Store, checked, reserve, temporary

LABELS = {"text": "Текст", "photo": "Фото", "video": "Видео", "round": "Видеосообщения",
          "voice": "Голосовые", "audio": "Аудио", "document": "Документы", "pdf": "PDF",
          "sticker": "Стикеры", "gif": "GIF"}
FOLDERS = {"photo": "photos", "video": "videos", "round": "videos", "gif": "videos",
           "voice": "voice", "audio": "voice", "sticker": "stickers"}
# Use inert extensions for formats that could execute code when opened locally.
EXTENSIONS = set("jpg jpeg png webp mp4 mov mkv webm ogg oga opus mp3 m4a wav gif pdf tgs txt csv zip 7z docx xlsx pptx".split())
PROTECTED = "Защита содержимого Telegram"
NETWORK = (ConnectionError, asyncio.TimeoutError, errors.ServerError)


class Stopped(Exception):
    pass


def describe(exc):
    if isinstance(exc, ArchiveError):
        return str(exc)
    if isinstance(exc, errors.FloodWaitError):
        return f"Telegram просит подождать {exc.seconds} с."
    if isinstance(exc, errors.RPCError):
        return f"Запрос отклонён Telegram ({type(exc).__name__})."
    if isinstance(exc, ValueError):
        return "Проверьте ссылку и доступ аккаунта к чату."
    if isinstance(exc, NETWORK):
        return "Прервано соединение с Telegram."
    if isinstance(exc, OSError):
        return f"Ошибка ввода-вывода ({exc.errno or 0})."
    return f"Ошибка операции ({type(exc).__name__})."


class Control:
    def __init__(self, emit):
        self.emit = emit
        self.paused = threading.Event()
        self.stopped = threading.Event()
        self.received = 0

    async def checkpoint(self):
        while self.paused.is_set() and not self.stopped.is_set():
            await asyncio.sleep(.2)
        if self.stopped.is_set():
            raise Stopped

    async def call(self, operation, on_error=None):
        attempts = 0
        while True:
            await self.checkpoint()
            try:
                return await operation()
            except errors.FloodWaitError as exc:
                delay = exc.seconds + 1
                detail = describe(exc)
            except NETWORK as exc:
                attempts += 1
                if attempts > 4:
                    raise
                delay = 2 ** attempts
                detail = f"Соединение прервано. Повтор через {delay} с."
            self.emit("log", detail)
            if on_error:
                on_error(detail)
            deadline = time.monotonic() + delay
            while time.monotonic() < deadline:
                await self.checkpoint()
                await asyncio.sleep(min(.5, max(0, deadline - time.monotonic())))


async def resolve(client, ref):
    target = _parse_channel_ref(ref.strip())
    internal = re.fullmatch(r"https?://t[.]me/c/(\d+)(?:/\d+)*/*", ref.strip())
    if internal:
        target = int("-100" + internal[1])
    try:
        entity = await client.get_entity(target)
    except ValueError:
        if not isinstance(target, int):
            raise
        # A StringSession keeps the auth key, but has no persistent peer/access-hash cache.
        async for dialog in client.iter_dialogs():
            if dialog.id == target:
                entity = dialog.entity
                break
        else:
            raise ArchiveError("Группа с этим ID отсутствует в списке чатов аккаунта.")
    if not isinstance(entity, (types.Chat, types.Channel)):
        raise ArchiveError("Выберите группу или канал, доступные вашему аккаунту.")
    return entity


def classify(msg):
    if not msg.media or isinstance(msg.media, types.MessageMediaWebPage):
        return "text"
    if isinstance(msg.media, types.MessageMediaPhoto):
        return "photo"
    if isinstance(msg.media, types.MessageMediaDocument):
        for attr, kind in (("sticker", "sticker"), ("video_note", "round"), ("gif", "gif"),
                           ("voice", "voice"), ("video", "video"), ("audio", "audio")):
            if getattr(msg, attr, None):
                return kind
        if getattr(msg.file, "mime_type", None) == "application/pdf":
            return "pdf"
        return "document"
    return "other"


async def attachment(client, msg, kind, store, control, progress):
    info = msg.file
    obj = msg.photo if kind == "photo" else msg.document
    if not obj or not info:
        raise ArchiveError("Telegram не предоставил файл")
    size = info.size
    ext = "jpg" if kind == "photo" else (info.ext or "").lstrip(".").lower()
    if ext not in EXTENSIONS:
        ext = "bin"
    folder = FOLDERS.get(kind, "documents")
    relative = f"{folder}/{int(msg.id)}-{int(obj.id)}.{ext}"
    dest = checked(store.root, relative)
    if size and dest.is_file() and dest.stat().st_size == size:
        return relative, size
    reserve(dest.parent, size or 0)
    previous = 0

    async def tick(done, total):
        nonlocal previous
        await control.checkpoint()
        control.received += max(0, done - previous)
        previous = done
        reserve(dest.parent)
        progress()

    with temporary(dest) as tmp:
        with tmp.open("wb") as stream:
            # An open stream prevents Telethon from deriving a destination from a remote filename.
            kwargs = {}
            if kind == "photo" and obj.sizes:
                thumb = client._get_thumb(obj.sizes, None)
                if thumb:
                    kwargs["thumb"] = thumb
            result = await client.download_media(msg, file=stream, progress_callback=tick, **kwargs)
            stream.flush()
            os.fsync(stream.fileno())
        actual = tmp.stat().st_size
        if result is None or actual <= 0 or (size and size != actual):
            raise ArchiveError("Telegram вернул пустой или неполный файл")
        os.replace(tmp, dest)
    return relative, actual


async def capture(client, entity, msg, selected, store, control, progress):
    row = {"id": msg.id, "date": ensure_utc(msg.date).isoformat(), "kind": "text"}
    if getattr(entity, "noforwards", False) or getattr(msg, "noforwards", False):
        row.update(kind="protected", reason=PROTECTED)
        return row, False
    if getattr(msg.media, "ttl_seconds", None) or getattr(msg, "ttl_period", None):
        row.update(kind="protected", reason="Самоуничтожающийся материал")
        return row, False

    kind = row["kind"] = classify(msg)
    sender = msg.sender
    if sender is None and msg.sender_id is not None:
        sender = await msg.get_sender()
    row["author"] = (entity_name(sender) if sender else msg.post_author or
                     (entity.title if getattr(msg, "post", False) else "Неизвестный автор"))
    row["sender"] = msg.sender_id
    if "text" in selected:
        row["text"] = msg.raw_text or _get_service_text(msg) or ""
        row["html"] = format_message_text(row["text"], msg.entities)
    reply = msg.reply_to
    if reply:
        row["reply"] = getattr(reply, "reply_to_msg_id", None)
        peer = getattr(reply, "reply_to_peer_id", None)
        if peer and utils.get_peer_id(peer) != utils.get_peer_id(entity):
            row["external_reply"] = utils.get_peer_id(peer)
        if getattr(reply, "forum_topic", False):
            row["topic"] = getattr(reply, "reply_to_top_id", None) or row["reply"]
        elif getattr(reply, "reply_to_top_id", None):
            row["thread"] = reply.reply_to_top_id
    if isinstance(msg.action, types.MessageActionTopicCreate):
        row["topic"] = msg.id
        if "text" in selected:
            row["topic_title"] = msg.action.title
    if msg.grouped_id:
        row["album"] = str(msg.grouped_id)
    row["reactions"] = [[getattr(r.reaction, "emoticon", None) or
                         str(getattr(r.reaction, "document_id", "★")), r.count]
                        for r in getattr(msg.reactions, "results", [])]
    if kind == "text":
        if "text" not in selected:
            row["reason"] = "Текст исключён настройками"
        return row, False
    if kind not in selected:
        row["reason"] = "Тип вложения исключён" if kind in LABELS else "Тип вложения не поддерживается"
        return row, False
    row["name"] = getattr(msg.file, "name", None) or LABELS[kind]
    try:
        row["file"], row["size"] = await control.call(
            lambda: attachment(client, msg, kind, store, control, progress), store.event)
    except (errors.RPCError, *NETWORK, ArchiveError) as exc:
        if isinstance(exc, ArchiveError) and str(exc).startswith(("Недостаточно", "Папка", "Недопустимый")):
            raise
        row["reason"] = describe(exc)
        control.emit("log", f"Вложение #{msg.id}: {row['reason']}")
        return row, True
    return row, False


async def export(client, entity, base, start, end, selected, control):
    from .archive import publish
    me = await control.call(client.get_me)
    scope = dict(peer=utils.get_peer_id(entity), account=hashlib.sha256(str(me.id).encode()).hexdigest()[:16],
                 start=start.isoformat() if start else "", end=end.isoformat() if end else "",
                 types=sorted(selected), protected=bool(entity.noforwards))
    store = Store(Path(base), scope)
    status = "Завершено"
    try:
        store.verify_files()
        stats = list(store.stats())
        initial = stats[0]
        began = time.monotonic()
        last = 0.0
        total = None

        def progress(force=False):
            nonlocal last
            now = time.monotonic()
            if now - last < .25 and not force:
                return
            last = now
            elapsed = max(.01, now - began)
            rate = (stats[0] - initial) / elapsed
            eta = max(0, (total - stats[0]) / rate) if total and rate > 0 else None
            control.emit("progress", (*stats, control.received / elapsed, total, eta))

        async def record(msg):
            row, retry = await capture(client, entity, msg, selected, store, control, progress)
            store.save(row, retry)
            if row.get("reason"):
                stats[2] += 1
            if row.get("file"):
                stats[1] += 1
                stats[3] += row["size"]
            progress()

        try:
            if not start and not end:
                head = await control.call(lambda: client.get_messages(entity, limit=0), store.event)
                total = head.total
            progress(True)
            # Retry missing attachments once per run, including failed repairs.
            retry_after = 0
            while True:
                batch = store.db.execute("SELECT id FROM message WHERE retry=1 AND id>? ORDER BY id LIMIT 100",
                                         (retry_after,)).fetchall()
                if not batch:
                    break
                ids = [r[0] for r in batch]
                retry_after = ids[-1]
                found = await control.call(lambda: client.get_messages(entity, ids=ids), store.event)
                for mid, msg in zip(ids, found):
                    await control.checkpoint()
                    if msg:
                        await record(msg)
                    else:
                        with store.db:
                            store.db.execute("UPDATE message SET retry=0 WHERE id=?", (mid,))
                stats[:] = store.stats()

            async def history():
                cursor = store.cursor
                async for msg in client.iter_messages(entity, reverse=True, min_id=cursor,
                                                      offset_date=start if not cursor else None, wait_time=1):
                    await control.checkpoint()
                    date = ensure_utc(msg.date)
                    if start and date < start:
                        continue
                    if end and date >= end:
                        break
                    if msg.id <= cursor:
                        continue
                    await record(msg)
                    cursor = msg.id
                    stats[0] += 1

            await control.call(history, store.event)
        except Stopped:
            status = "Остановлено пользователем"
        except Exception as exc:
            status = describe(exc)
            store.event(status)
            control.emit("log", status)
        progress(True)
        control.emit("status", "Сохранение HTML-архива…")
        publish(store, entity.title, status)
        return store.root, status
    finally:
        store.close()
