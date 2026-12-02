"""Publish immutable page/index chunks, then replace the small archive entry point."""
import hashlib
import html
import json
import os
from pathlib import Path

from .storage import atomic, checked, encode, reserve, temporary

ASSETS = Path(__file__).with_name("assets")
PAGE_SIZE = 250
CSP = ("default-src 'none'; script-src 'self' file:; style-src 'self' file:; "
       "img-src 'self' file:; media-src 'self' file:; connect-src 'none'; "
       "object-src 'none'; base-uri 'none'; form-action 'none'")


def immutable(root, folder, prefix, extension, data):
    digest = hashlib.sha256(data).hexdigest()[:24]
    name = f"{folder}/{prefix}-{digest}.{extension}"
    path = checked(root, name)
    if not path.exists():
        reserve(root, len(data))
        atomic(path, data)
    return name


def chunk(root, folder, rows):
    data = ("window.receiveChunk(document.currentScript.src," + encode(rows) + ");\n").encode()
    return immutable(root, folder, "part", "js", data)


def report(store, title, status, css):
    path = checked(store.root, "export_report.html")
    with temporary(path) as tmp:
        with tmp.open("w", encoding="utf-8") as out:
            c, files, skips, size = store.stats()
            out.write(f'''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{CSP}"><title>Отчёт об экспорте</title>
<link rel="stylesheet" href="{css}"><main class="report"><a href="index.html">К переписке</a>
<h1>Отчёт об экспорте</h1><h2>{html.escape(title)}</h2><p>{html.escape(status)}</p>
<p>Сообщений: {c} · Вложений: {files} · Пропусков: {skips} · Сохранено байт: {size}</p>
<h2>Журнал операций</h2><ul>''')
            for (event,) in store.db.execute("SELECT detail FROM event ORDER BY id"):
                out.write(f"<li>{html.escape(event)}</li>")
            out.write("</ul><h2>Причины пропуска</h2><ul>")
            for reason, count in store.db.execute("""
                    SELECT reason,count(*) FROM (SELECT reason FROM message WHERE reason!=''
                    UNION ALL SELECT reason FROM comment WHERE reason!=''
                    UNION ALL SELECT reason FROM discussion WHERE reason!='')
                    GROUP BY reason ORDER BY count(*) DESC,reason"""):
                out.write(f"<li>{count} · {html.escape(reason)}</li>")
            out.write("</ul><h2>Пропущенные материалы</h2><ul>")
            for anchor, mid, reason in store.db.execute("""
                    SELECT 'm'||id,id,reason FROM message WHERE reason!=''
                    UNION ALL SELECT 'g'||peer||'m'||id,id,reason FROM comment WHERE reason!=''
                    UNION ALL SELECT 'm'||post,post,'Обсуждение: '||reason FROM discussion WHERE reason!=''"""):
                out.write(f'<li><a href="index.html#{anchor}">#{mid}</a> · {html.escape(reason)}</li>')
            out.write("</ul></main></html>")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)


def publish(store, title, status):
    root = store.root
    css = immutable(root, "assets", "reader", "css", (ASSETS / "reader.css").read_bytes())
    js = immutable(root, "assets", "reader", "js", (ASSETS / "reader.js").read_bytes())
    pages = []
    ranges = {}
    discussions = {post: (channel, first, reason) for post, channel, first, reason in store.db.execute("""
        SELECT d.post,d.channel,(SELECT min(id) FROM comment WHERE post=d.post),d.reason FROM discussion d
    """)}
    if discussions:
        cursor = store.db.execute("""SELECT payload FROM (SELECT id,payload FROM message UNION ALL
                        SELECT id,payload FROM comment) ORDER BY json_extract(payload,'$.date'),id""")
    else:
        cursor = store.db.execute("SELECT payload FROM message ORDER BY id")
    while batch := cursor.fetchmany(PAGE_SIZE):
        rows = [json.loads(raw) for (raw,) in batch]
        peers = {}
        for r in rows:
            peers.setdefault(str(r.get("peer", "")), []).append(r["id"])
            if "peer" not in r and r["id"] in discussions:
                channel, first, reason = discussions[r["id"]]
                if first:
                    r["comments_link"] = f"#g{-(10**12 + channel)}m{first}"
                if reason:
                    r["comments_reason"] = reason
        for peer, ids in peers.items():
            ranges.setdefault(peer, []).append([min(ids), max(ids), len(pages)])
        index = [[r["id"], r["date"][:10], " ".join(filter(None, (r.get("author"), r.get("signature")))), r["kind"],
                  " ".join(filter(None, (r.get("text"), r.get("name"), r.get("topic_title")))),
                  r.get("peer"), r.get("original_kind")] for r in rows]
        pages.append([rows[0]["id"], rows[-1]["id"], chunk(root, "messages", rows),
                      chunk(root, "data", index)])
    meta = encode(dict(title=title, pages=pages, ranges=ranges, count=store.stats()[0])).replace("<", "\\u003c")
    template = (ASSETS / "index.html").read_text(encoding="utf-8")
    page = template.replace("@CSP@", CSP).replace("@CSS@", css).replace("@JS@", js).replace("@META@", meta)
    report(store, title, status, css)
    atomic(checked(root, "index.html"), page.encode())
