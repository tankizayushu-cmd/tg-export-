"""Resumable, permission-aware history reader for the desktop application."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import threading
import time
from datetime import timedelta
from pathlib import Path

from telethon import errors, functions, types, utils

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


class AttachmentUnavailable(ArchiveError):
    pass


class DiscussionUnavailable(ArchiveError):
    pass


class Stopped(Exception):
    pass


# Generated Telethon exceptions keep the request and code but often replace the
# original symbolic name with a family such as BAD_REQUEST.
RPC_NAMES = {cls: name for name, cls in errors.rpc_errors_dict.items()}


def protection_flags(entity, msg):
    return [name + ".noforwards" for name, obj in (
        ("chat", entity), ("message", msg), ("message.chat", getattr(msg, "chat", None)))
        if getattr(obj, "noforwards", False)]


def protection_reason(flags):
    return f"{PROTECTED} ({', '.join(flags)}). Содержимое исключено клиентом до загрузки."


def describe(exc):
    if isinstance(exc, ArchiveError):
        return str(exc)
    if isinstance(exc, errors.RPCError):
        symbol = RPC_NAMES.get(type(exc))
        if isinstance(exc, errors.FloodWaitError):
            symbol = f"FLOOD_WAIT_{exc.seconds}"
        if not symbol and re.fullmatch(r"[A-Z]+(?:_[A-Z]+){1,8}", str(exc.message or "")):
            symbol = exc.message
        # Never serialize the request or arbitrary server text: both may contain user input.
        parts = [f"RPC {exc.code}", type(exc).__name__]
        if symbol:
            parts.append(symbol)
        if getattr(exc, "request", None) is not None:
            parts.append(type(exc.request).__name__)
        detail = " · ".join(parts)
        if isinstance(exc, errors.ApiIdInvalidError):
            return f"Telegram отклонил реквизиты приложения ({detail})."
        if isinstance(exc, errors.FloodWaitError):
            return f"Telegram просит подождать {exc.seconds} с. ({detail})"
        return f"Ошибка Telegram API ({detail})."
    if isinstance(exc, ValueError):
        return "Проверьте ссылку и доступ аккаунта к чату."
    if isinstance(exc, NETWORK):
        return f"Прервано соединение с Telegram ({type(exc).__name__})."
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
                detail = f"{describe(exc)} Повтор через {delay} с."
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
        target = utils.get_peer_id(types.PeerChannel(int(internal[1])))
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


async def attachment(client, msg, kind, store, control, progress, peer=None):
    info = msg.file
    obj = msg.photo if kind == "photo" else msg.document
    if not obj or not info:
        raise AttachmentUnavailable("Telegram не предоставил файл")
    size = info.size
    kwargs = {}
    if kind == "photo":
        sizes = [item for item in obj.sizes if isinstance(item, (
            types.PhotoSize, types.PhotoSizeProgressive, types.PhotoCachedSize))]
        if not sizes:
            raise AttachmentUnavailable("Telegram предоставил только миниатюру")
        thumb = client._get_thumb(sizes, None)
        kwargs["thumb"] = thumb.type
        size = utils._photo_size_byte_count(thumb)
    ext = "jpg" if kind == "photo" else (info.ext or "").lstrip(".").lower()
    if ext not in EXTENSIONS:
        ext = "bin"
    folder = FOLDERS.get(kind, "documents")
    prefix = f"{int(peer)}-" if peer is not None else ""
    relative = f"{folder}/{prefix}{int(msg.id)}-{int(obj.id)}.{ext}"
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
            result = await client.download_media(msg, file=stream, progress_callback=tick, **kwargs)
            stream.flush()
            os.fsync(stream.fileno())
        actual = tmp.stat().st_size
        if result is None or actual == 0:
            raise AttachmentUnavailable("Загрузка не вернула файл или получено 0 байт")
        if size and size != actual:
            raise AttachmentUnavailable(f"Неполная загрузка. Ожидалось {size} байт, получено {actual}")
        os.replace(tmp, dest)
    return relative, actual


async def capture(client, entity, msg, selected, store, control, progress, peer=None):
    row = {"id": msg.id, "date": ensure_utc(msg.date).isoformat(), "kind": "text"}
    flags = protection_flags(entity, msg)
    if getattr(msg.media, "ttl_seconds", None) or getattr(msg, "ttl_period", None):
        row.update(kind="protected", reason="Самоуничтожающийся материал (ttl_seconds / ttl_period)")
        return row, False

    kind = classify(msg)
    row["kind"] = kind
    sender = msg.sender
    if sender is None and msg.sender_id is not None and not flags:
        try:
            sender = await control.call(msg.get_sender, store.event)
        except (errors.RPCError, *NETWORK) as exc:
            detail = f"Имя автора #{msg.id}. {describe(exc)}"
            store.event(detail)
            control.emit("log", detail)
    row["author"] = (entity_name(sender) if sender else msg.post_author or
                     (entity.title if getattr(msg, "post", False) else "Неизвестный автор"))
    row["sender"] = msg.sender_id
    reply = msg.reply_to
    if reply:
        row["reply"] = getattr(reply, "reply_to_msg_id", None)
        reply_peer = getattr(reply, "reply_to_peer_id", None)
        if reply_peer and utils.get_peer_id(reply_peer) != utils.get_peer_id(entity):
            row["external_reply"] = utils.get_peer_id(reply_peer)
        if getattr(reply, "forum_topic", False):
            row["topic"] = getattr(reply, "reply_to_top_id", None) or row["reply"]
        elif getattr(reply, "reply_to_top_id", None):
            row["thread"] = reply.reply_to_top_id
    if isinstance(msg.action, types.MessageActionTopicCreate):
        row["topic"] = msg.id
        if not flags and "text" in selected:
            row["topic_title"] = msg.action.title
    replies = getattr(msg, "replies", None)
    if not flags and peer is None and getattr(replies, "comments", False):
        row["comments_channel"] = getattr(replies, "channel_id", None) or 0
    if msg.grouped_id:
        row["album"] = str(msg.grouped_id)
    row["reactions"] = [[getattr(r.reaction, "emoticon", None) or
                         str(getattr(r.reaction, "document_id", "★")), r.count]
                        for r in getattr(msg.reactions, "results", [])]
    if flags:
        row.update(kind="protected", original_kind=kind, reason=protection_reason(flags))
        return row, False
    if msg.post_author and msg.post_author != row["author"]:
        row["signature"] = msg.post_author
    if "text" in selected:
        row["text"] = msg.raw_text or _get_service_text(msg) or ""
        row["html"] = format_message_text(row["text"], msg.entities)
    if kind == "text":
        if "text" not in selected:
            row["reason"] = "Текст исключён настройками"
        return row, False
    if kind not in selected:
        row["reason"] = (f"Тип вложения исключён настройками ({LABELS[kind]})" if kind in LABELS else
                         f"Нет обработчика вложения {type(msg.media).__name__}")
        return row, False
    row["name"] = getattr(msg.file, "name", None) or LABELS[kind]
    try:
        row["file"], row["size"] = await control.call(
            lambda: attachment(client, msg, kind, store, control, progress, peer), store.event)
    except (errors.RPCError, *NETWORK, AttachmentUnavailable) as exc:
        row["reason"] = describe(exc)
        store.event(f"Вложение #{msg.id}. {row['reason']}")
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
        shown_reasons = set()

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

        async def record(msg, chat, post=None, root_id=None):
            peer = utils.get_peer_id(chat) if post is not None else None
            row, retry = await capture(client, chat, msg, selected, store, control, progress, peer)
            if peer is not None:
                row.update(peer=peer, post=post)
                if row.get("reply") == root_id:
                    row["reply_post"] = post
            store.save(row, retry)
            if row.get("reason"):
                stats[2] += 1
                reason = row["reason"]
                if reason not in shown_reasons:
                    control.emit("log", f"#{msg.id} · {reason} Подробности по каждой записи в отчёте.")
                    shown_reasons.add(reason)
            if row.get("file"):
                stats[1] += 1
                stats[3] += row["size"]

        async def repair(chat, post=None, root_id=None):
            retry_after = 0
            table = "message" if post is None else "comment"
            where = "retry=1" if post is None else "post=? AND retry=1"
            args = () if post is None else (post,)
            while True:
                batch = store.db.execute(f"SELECT id FROM {table} WHERE {where} AND id>? ORDER BY id LIMIT 100",
                                         (*args, retry_after)).fetchall()
                if not batch:
                    break
                ids = [r[0] for r in batch]
                retry_after = ids[-1]
                try:
                    found = await control.call(lambda: client.get_messages(chat, ids=ids), store.event)
                except errors.RPCError as exc:
                    detail = f"Повторное чтение #{ids[0]}…#{ids[-1]}. {describe(exc)}"
                    store.event(detail)
                    control.emit("log", detail)
                    continue
                for mid, msg in zip(ids, found):
                    await control.checkpoint()
                    if msg and not isinstance(msg, types.MessageEmpty):
                        await record(msg, chat, post, root_id)
                    else:
                        store.unavailable(mid, post)
                        control.emit("log", f"#{mid} · Telegram не вернул сообщение при повторном чтении.")
                stats[:] = store.stats()
                progress()

        async def history(chat, post=None, root_id=None):
            cursor = store.cursor if post is None else store.db.execute(
                "SELECT cursor FROM discussion WHERE post=?", (post,)).fetchone()[0]
            options = {"reply_to": root_id} if post is not None else {}
            async for msg in client.iter_messages(chat, reverse=True, min_id=cursor,
                                  offset_date=start-timedelta(seconds=1) if start and not cursor else None, wait_time=1, **options):
                await control.checkpoint()
                date = ensure_utc(msg.date)
                if start and date < start:
                    continue
                if end and date >= end:
                    break
                if msg.id <= cursor or msg.id == root_id:
                    continue
                await record(msg, chat, post, root_id)
                cursor = msg.id
                stats[0] += 1
                progress()

        async def read_thread(post, channel):
            # Telegram supplies the discussion copy and its chat, including the current protection flag.
            result = await control.call(lambda: client(functions.messages.GetDiscussionMessageRequest(
                peer=entity, msg_id=post)), store.event)
            if not channel and result.messages:
                channel = getattr(result.messages[-1].peer_id, "channel_id", None)
                if channel and channel != entity.id:
                    with store.db:
                        store.db.execute("UPDATE discussion SET channel=? WHERE post=?", (channel, post))
                else:
                    raise DiscussionUnavailable("Telegram не указал связанную группу")
            chat = next((c for c in result.chats if isinstance(c, types.Channel) and c.id == channel), None)
            root = next((m for m in reversed(result.messages) if getattr(m.peer_id, "channel_id", None)==channel), None)
            if chat is None or root is None:
                raise DiscussionUnavailable("Telegram не предоставил доступ к связанной ветке")
            flags = protection_flags(chat, root)
            if flags:
                raise DiscussionUnavailable(protection_reason(flags))
            if getattr(root, "ttl_period", None):
                raise DiscussionUnavailable("Самоуничтожающееся корневое сообщение (ttl_period)")
            await repair(chat, post, root.id)
            await control.call(lambda: history(chat, post, root.id), store.event)

        stage = "Получение счётчика истории"
        try:
            if not start and not end:
                head = await control.call(lambda: client.get_messages(entity, limit=0), store.event)
                total = head.total
            if store.db.execute("SELECT 1 FROM discussion LIMIT 1").fetchone():
                total = None
            progress(True)
            stage = "Повторное чтение записей"
            await repair(entity)
            stage = "Чтение истории"
            await control.call(lambda: history(entity), store.event)
            for post, channel in store.db.execute("SELECT post,channel FROM discussion ORDER BY post"):
                total = None
                await control.checkpoint()
                stage = f"Обсуждение публикации #{post}"
                control.emit("status", stage)
                reason = ""
                try:
                    await read_thread(post, channel)
                except (errors.RPCError, DiscussionUnavailable) as exc:
                    reason = describe(exc)
                    store.event(f"Ветка #{post}. {reason}")
                    control.emit("log", f"Ветка #{post}: {reason}")
                with store.db:
                    store.db.execute("UPDATE discussion SET reason=? WHERE post=?", (reason, post))
        except Stopped:
            status = "Остановлено пользователем"
        except Exception as exc:
            status = f"{stage}. {describe(exc)}"
            store.event(status)
            control.emit("log", status)
        stats[:] = store.stats()
        protected = store.protected_count()
        if protected:
            detail = f"Записей с защитой noforwards: {protected}. В архиве сохранены метаданные."
            control.emit("log", detail)
            if status == "Завершено":
                status = f"Завершено. {detail}"
        progress(True)
        control.emit("status", "Сохранение HTML-архива…")
        publish(store, entity.title, status)
        return store.root, status
    finally:
        store.close()
