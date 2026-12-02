"""Only a Windows user-scoped DPAPI blob survives application exit."""
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

from .storage import ArchiveError, atomic


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data: bytes, decrypt=False) -> bytes:
    if os.name != "nt":
        raise ArchiveError("Защищённое хранилище учётной записи доступно в Windows.")
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, result = Blob(len(data), buffer), Blob()
    api = ctypes.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ArchiveError("Windows не удалось открыть защищённое хранилище учётной записи.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def vault_path():
    return Path(os.environ["LOCALAPPDATA"]) / "TelegramExporter" / "account.dpapi"


class Account:
    def __init__(self):
        self.client = None

    async def connect(self, prompt):
        if self.client and self.client.is_connected() and await self.client.is_user_authorized():
            return self.client
        if self.client:
            await self.client.disconnect()
        vault = vault_path()
        if vault.exists():
            key, secret, session = json.loads(dpapi(vault.read_bytes(), decrypt=True))
        else:
            key = await prompt("API ID", "Введите API ID приложения с my.telegram.org", False)
            key = key.strip()
            if not key.isascii() or not key.isdecimal() or len(key) > 10 or not (0 < int(key) < 2**31):
                raise ArchiveError("Формат поля API ID: требуется положительное целое число.")
            secret = (await prompt("API Hash", "Введите API Hash приложения", True)).strip()
            if len(secret) != 32 or any(ch not in "0123456789abcdefABCDEF" for ch in secret):
                raise ArchiveError("Формат поля API Hash: требуется 32 шестнадцатеричных символа.")
            session = ""
        client = TelegramClient(StringSession(session), int(key), secret, flood_sleep_threshold=0,
                                device_model="Telegram Exporter", receive_updates=False)
        self.client = client
        await client.connect()
        if not await client.is_user_authorized():
            phone = await prompt("Вход в Telegram", "Номер телефона с кодом страны", False)
            sent = await client.send_code_request(phone)
            code = await prompt("Код подтверждения", "Введите код, полученный от Telegram", True)
            try:
                await client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash)
            except SessionPasswordNeededError:
                password = await prompt("Двухфакторная защита", "Введите облачный пароль", True)
                await client.sign_in(password=password)
        vault.parent.mkdir(parents=True, exist_ok=True)
        atomic(vault, dpapi(json.dumps([int(key), secret, client.session.save()]).encode()))
        return client

    async def logout(self, prompt):
        if vault_path().exists() or self.client:
            client = await self.connect(prompt)
            if not await client.log_out():
                raise ArchiveError("Telegram не подтвердил выход. Повторите при доступной сети.")
            vault_path().unlink(missing_ok=True)
        self.client = None
