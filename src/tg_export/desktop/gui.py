import asyncio
import concurrent.futures
import io
import json
import logging
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image, ImageOps

from .account import Account, dpapi, vault_path
from .engine import Control, LABELS, Stopped, describe, export, resolve
from .storage import ArchiveError, atomic


def dates(first, last):
    try:
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        if start > end:
            raise ValueError
        return (datetime.combine(start, time.min, timezone.utc),
                datetime.combine(end + timedelta(days=1), time.min, timezone.utc))
    except (ValueError, OverflowError) as exc:
        raise ArchiveError("Введите диапазон дат в формате ГГГГ-ММ-ДД.") from exc


class Window(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Telegram Exporter")
        self.geometry("900x820")
        self.minsize(630, 550)
        self.events = queue.Queue()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.account = Account()
        self.active = self.control = self.archive = None
        self.closing = False
        self.settings = {}
        if os.name == "nt":
            self.prefs = vault_path().with_name("preferences.dpapi")
            if self.prefs.exists():
                try:
                    self.settings = json.loads(dpapi(self.prefs.read_bytes(), decrypt=True))
                except (ValueError, ArchiveError, OSError):
                    pass
        self.build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(80, self.drain)

    def build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        top = ctk.CTkFrame(self, corner_radius=0)
        top.grid(row=0, column=0, sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(top, text="Telegram Exporter", font=("Segoe UI", 24, "bold")).grid(
            row=0, column=0, sticky="w", padx=22, pady=14)
        self.theme = ctk.CTkOptionMenu(top, values=["Системная", "Светлая", "Тёмная"],
                                       command=self.set_theme, width=128)
        self.theme.grid(row=0, column=1, padx=20)
        theme = self.settings.get("theme", "Системная")
        self.theme.set(theme)
        self.set_theme(theme)
        pane = ctk.CTkScrollableFrame(self, fg_color="transparent")
        pane.grid(row=1, column=0, sticky="nsew", padx=12, pady=8)
        pane.grid_columnconfigure(0, weight=1)

        def card(row, title):
            frame = ctk.CTkFrame(pane)
            frame.grid(row=row, column=0, sticky="ew", padx=4, pady=4)
            frame.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(frame, text=title, font=("Segoe UI", 17, "bold")).grid(
                row=0, column=0, sticky="w", padx=14, pady=(8, 3))
            return frame

        def line(parent, row):
            frame = ctk.CTkFrame(parent, fg_color="transparent")
            frame.grid(row=row, column=0, sticky="ew", padx=14, pady=(3,8))
            return frame

        def entry(parent, default, width=150):
            field = ctk.CTkEntry(parent, width=width)
            field.insert(0, default)
            return field

        self.inputs = []
        def button(parent, label, cmd, width=90):
            btn = ctk.CTkButton(parent, text=label, command=cmd, width=width)
            btn.pack(side="left", padx=(0,6))
            self.inputs.append(btn)
            return btn

        account = card(0, "Аккаунт Telegram")
        row = line(account, 1)
        saved = os.name == "nt" and vault_path().exists()
        self.account_note = ctk.CTkLabel(row, text="Сессия сохранена" if saved else "Требуется вход")
        self.account_note.pack(side="left", expand=True, anchor="w")
        button(row, "Войти", lambda: self.start("login"))
        button(row, "Выйти", lambda: self.start("logout"))

        group = card(1, "Группа или канал")
        row = line(group, 1)
        self.ref = entry(row, self.settings.get("ref", "https://t.me/VW_ID4"))
        self.ref.pack(side="left", fill="x", expand=True, padx=(0,8))
        button(row, "Проверить", lambda: self.start("probe"))
        self.group_note = ctk.CTkLabel(group, text="", anchor="w", compound="left")
        self.group_note.grid(row=2, column=0, sticky="w", padx=14)

        options = card(2, "Параметры архива")
        row = line(options, 1)
        self.period = ctk.CTkOptionMenu(row, values=["Вся история","Диапазон UTC"], command=self.period_changed)
        self.period.pack(side="left", padx=(0,8))
        self.first = entry(row, self.settings.get("first", "2020-01-01"), 122)
        self.first.pack(side="left")
        ctk.CTkLabel(row, text=" — ").pack(side="left")
        self.last = entry(row, self.settings.get("last", date.today().isoformat()), 122)
        self.last.pack(side="left")
        self.period.set(self.settings.get("period","Вся история"))
        self.period_changed(self.period.get())
        checks = line(options, 2)
        self.types = {}
        selected = self.settings.get("types", list(LABELS))
        for i, (key, label) in enumerate(LABELS.items()):
            flag = tk.BooleanVar(value=key in selected)
            self.types[key] = flag
            box = ctk.CTkCheckBox(checks, text=label, variable=flag, width=108)
            box.grid(row=i//4, column=i%4, sticky="w", padx=(0,10), pady=4)
        row = line(options, 3)
        self.folder = entry(row, self.settings.get("folder", str(Path.home() / "Documents")))
        self.folder.pack(side="left", fill="x", expand=True, padx=(0,8))
        button(row, "Папка…", self.browse)

        progress = card(3, "Ход экспорта")
        row = line(progress, 1)
        self.run = button(row, "Начать экспорт", lambda: self.start("export"), 140)
        self.pause_btn = button(row, "Пауза", self.pause)
        self.stop_btn = button(row, "Остановить", self.stop)
        self.open_btn = button(row, "Открыть архив", self.open_archive)
        self.archive = Path(self.settings["archive"]) if self.settings.get("archive") else None
        self.bar = ctk.CTkProgressBar(progress)
        self.bar.grid(row=2, column=0, sticky="ew", padx=14, pady=5)
        self.bar.set(0)
        self.status = ctk.CTkLabel(progress, text="Готов к работе", anchor="w", wraplength=560)
        self.status.grid(row=3,column=0,sticky="ew",padx=14)
        self.counts = ctk.CTkLabel(progress, text="", anchor="w", justify="left")
        self.counts.grid(row=4,column=0,sticky="ew",padx=14)
        self.log = ctk.CTkTextbox(progress, height=65, state="disabled", wrap="word")
        self.log.grid(row=5,column=0,sticky="ew",padx=14,pady=(4,12))
        self.buttons()

    def set_theme(self, theme):
        ctk.set_appearance_mode({"Системная":"system","Светлая":"light","Тёмная":"dark"}.get(theme,"system"))
        self.settings["theme"] = theme

    def period_changed(self, val):
        for field in (self.first, self.last):
            field.configure(state="normal" if val == "Диапазон UTC" else "disabled")

    def browse(self):
        folder = filedialog.askdirectory(parent=self, title="Папка для архивов")
        if folder:
            self.folder.delete(0, "end")
            self.folder.insert(0, folder)

    def open_archive(self):
        if self.archive and (self.archive / "index.html").is_file():
            webbrowser.open((self.archive / "index.html").resolve().as_uri())

    def buttons(self):
        for btn in self.inputs:
            btn.configure(state="disabled" if self.active else "normal")
        running = bool(self.control and self.active == "export")
        for btn in (self.pause_btn, self.stop_btn):
            btn.configure(state="normal" if running else "disabled")
        self.open_btn.configure(state="normal" if self.archive and (self.archive / "index.html").is_file() else "disabled")

    def emit(self, key, value):
        self.events.put((key, value))

    async def prompt(self, title, label, secret):
        future = concurrent.futures.Future()
        self.emit("prompt", (future, title, label, secret))
        answer = await asyncio.wrap_future(future)
        if not answer:
            raise Stopped
        return answer

    def ask(self, future, title, label, secret):
        if self.closing:
            future.set_result(None)
            return
        dlg = ctk.CTkToplevel(self)
        dlg.title(title)
        dlg.geometry("400x165")
        dlg.transient(self)
        ctk.CTkLabel(dlg, text=label).pack(padx=16,pady=(18,4))
        field = ctk.CTkEntry(dlg, show="•" if secret else "", width=320)
        field.pack(pady=5)
        def finish(ok=False):
            value = field.get() if ok else None
            field.delete(0, "end")
            dlg.destroy()
            future.set_result(value)
        ctk.CTkButton(dlg, text="Продолжить", command=lambda: finish(True)).pack(pady=10)
        dlg.bind("<Return>", lambda e: finish(True))
        dlg.bind("<Escape>", lambda e: finish())
        dlg.protocol("WM_DELETE_WINDOW", finish)
        dlg.grab_set()
        dlg.after(100, field.focus_force)

    def save_settings(self):
        if os.name == "nt":
            self.prefs.parent.mkdir(parents=True, exist_ok=True)
            atomic(self.prefs, dpapi(json.dumps(self.settings).encode()))

    def start(self, action):
        if self.active:
            return
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        ref = self.ref.get().strip()
        selected = [key for key, flag in self.types.items() if flag.get()]
        base = Path(self.folder.get()).expanduser()
        start = end = None
        try:
            if action == "export":
                if self.period.get() == "Диапазон UTC":
                    start, end = dates(self.first.get(), self.last.get())
                if not selected or not self.folder.get().strip() or not base.is_dir():
                    raise ArchiveError("Выберите существующую папку и типы материалов.")
                if os.name == "nt" and base.resolve().is_relative_to(vault_path().parent.resolve()):
                    raise ArchiveError("Выберите папку вне хранилища учётной записи.")
            self.settings.update(ref=ref, folder=str(base), first=self.first.get(), last=self.last.get(),
                                 period=self.period.get(), types=selected)
            self.save_settings()
        except Exception as exc:
            self.status.configure(text=describe(exc))
            return
        self.active = action
        ctrl = self.control = Control(self.emit)
        self.pause_btn.configure(text="Пауза")
        self.buttons()
        self.status.configure(text="Подключение к Telegram…")

        async def work():
            try:
                if action == "logout":
                    await self.account.logout(self.prompt)
                    self.emit("account", "Вход не выполнен")
                    self.emit("status", "Вы вышли из аккаунта")
                    return
                client = await self.account.connect(self.prompt)
                self.emit("account", "Сессия активна")
                if action == "login":
                    self.emit("status", "Вход выполнен")
                    return
                entity = await ctrl.call(lambda: resolve(client, ref))
                photo = None
                if action == "probe":
                    await ctrl.call(lambda: client.get_messages(entity, limit=0))
                    try:
                        photo = await ctrl.call(lambda: client.download_profile_photo(entity, bytes, download_big=False))
                    except Exception as exc:
                        self.emit("log", describe(exc))
                self.emit("group", (entity.title, bool(entity.noforwards), photo))
                if action == "export":
                    self.emit("status", "Выгрузка сообщений")
                    result = await export(client, entity, base, start, end, selected, ctrl)
                    self.emit("archive", result)
                else:
                    self.emit("status", "Проверка завершена")
            except Stopped:
                self.emit("status", "Операция отменена")
            except Exception as exc:
                detail = describe(exc)
                self.emit("status", detail)
                self.emit("log", detail)
            finally:
                self.emit("done", None)

        asyncio.run_coroutine_threadsafe(work(), self.loop)

    def pause(self):
        if self.control.paused.is_set():
            self.control.paused.clear()
            self.pause_btn.configure(text="Пауза")
            self.status.configure(text="Выгрузка сообщений")
        else:
            self.control.paused.set()
            self.pause_btn.configure(text="Продолжить")
            self.status.configure(text="Пауза при ближайшей контрольной точке")

    def stop(self):
        if self.control:
            self.control.stopped.set()
            self.status.configure(text="Остановка и сохранение…")

    def close(self):
        if self.active:
            self.closing = True
            self.stop()
            return
        try:
            self.save_settings()
        except (ArchiveError, OSError):
            pass
        async def disconnect():
            if self.account.client:
                await self.account.client.disconnect()
        try:
            asyncio.run_coroutine_threadsafe(disconnect(), self.loop).result(timeout=3)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.destroy()

    def drain(self):
        while not self.events.empty():
            key, val = self.events.get_nowait()
            if key == "done":
                self.active = self.control = None
                self.buttons()
                if self.closing:
                    self.close()
                    return
            elif key == "prompt":
                self.ask(*val)
            elif key == "archive":
                self.archive, status = val
                self.settings["archive"] = str(self.archive)
                self.status.configure(text=status)
                try:
                    self.save_settings()
                except (ArchiveError, OSError):
                    self.emit("log","Не удалось сохранить параметры окна.")
            elif key == "account":
                self.account_note.configure(text=val)
            elif key == "status":
                self.status.configure(text=val)
            elif key == "group":
                title, protected, data = val
                avatar = None
                if data:
                    try:
                        picture = ImageOps.fit(Image.open(io.BytesIO(data)), (80,80))
                        avatar = ctk.CTkImage(picture, size=(36,36))
                    except (OSError,ValueError):
                        pass
                self.group_note.configure(image=avatar, text="  " + title +
                                          (" · сохранение ограничено" if protected else ""))
            elif key == "log":
                self.log.configure(state="normal")
                self.log.insert("end", val+"\n")
                if int(self.log.index("end-1c").split(".")[0]) > 200:
                    self.log.delete("1.0","2.0")
                self.log.see("end")
                self.log.configure(state="disabled")
            elif key == "progress":
                count, files, skips, size, speed, total, eta = val
                fraction = min(1, count/total) if total else 0
                self.bar.set(fraction)
                percent = f" · {fraction:.0%}" if total else ""
                remaining = f" · Осталось ≈ {timedelta(seconds=int(eta))}" if eta is not None else ""
                self.counts.configure(text=f"Сообщений {count} · Вложений {files} · Пропусков {skips}{percent}\n"
                                           f"Сохранено {size/1048576:.1f} МиБ · {speed/1048576:.2f} МиБ/с{remaining}")
        self.after(80, self.drain)


def main():
    logging.disable(logging.CRITICAL)
    ctk.set_default_color_theme("blue")
    app = Window()
    if "--smoke-test" in sys.argv:
        app.update()
        assert app.ref.winfo_exists() and app.run.winfo_ismapped()
        if os.name == "nt":
            assert dpapi(dpapi(b"synthetic-check"), decrypt=True) == b"synthetic-check"
        app.close()
    else:
        app.mainloop()
