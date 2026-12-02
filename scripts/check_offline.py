"""Real file:// reader checks. Run with PYTHONPATH=src and Playwright installed."""
import argparse
import asyncio
import json
import os
import subprocess
import tempfile
import time
import wave
from pathlib import Path

from playwright.async_api import async_playwright
from tg_export.desktop.archive import publish
from tg_export.desktop.storage import Store, encode


def fixture(base, count):
    store = Store(base, {"peer": 1})
    root = store.root
    try:
        with wave.open(str(root / "voice/test.wav"), "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", ""))
            stream.writeframes(bytes(32000))
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=c=blue:s=64x64",
                        "-t","1","-c:v","libvpx","-y",str(root/"videos/test.webm")],check=True)
        from PIL import Image
        Image.new("RGB",(32,32),"blue").save(root/"photos/test.jpg")
        def records():
            for i in range(1, count+1):
                if i == count - 1:
                    continue
                row = dict(id=i, date="2026-03-04T06:00:00+00:00", kind="text", author="Ольга",
                           text=f"Сообщение 🚙 {i}", html=f"Сообщение 🚙 {i}")
                if i == count:
                    row.update(text="искомая фраза", html="искомая фраза", reply=1)
                if i in (1,2,3):
                    row.update(kind=["photo","video","voice"][i-1],
                               file=["photos/test.jpg","videos/test.webm","voice/test.wav"][i-1])
                yield (i,encode(row),row.get("file"),0,"",0)
        with store.db:
            store.db.executemany("INSERT INTO message VALUES(?,?,?,?,?,?)",records())
        with store.db:
            store.db.execute("INSERT INTO discussion(post,channel) VALUES(1,22)")
        store.save(dict(id=2,date="2026-03-04T06:00:01+00:00",kind="text",author="Ольга",
                        peer=-1000000000022,post=1,text="Обсуждение публикации",html="Обсуждение публикации"))
        publish(store,"Синтетический архив </script>","Проверка")
        return root
    finally:
        store.close()


async def check(base,count):
    t = time.monotonic()
    root = fixture(base,count)
    build = time.monotonic() - t
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("TEST_CHROMIUM"), args=["--no-sandbox"])
        page = await browser.new_page()
        network, errors = [], []
        page.on("request", lambda r: network.append(r.url) if r.url.startswith(("http:","https:")) else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.goto((root/"index.html").as_uri())
        await page.locator("#msg1").wait_for()
        assert await page.locator(".bubble").count() == 250
        await page.locator("#msg1 img").click()
        assert await page.locator("dialog").is_visible()
        await page.locator("#close").click()
        for selector in ("audio","video"):
            await page.locator(selector).evaluate("""async player => {
                player.muted=true; await player.play();
                await new Promise(resolve => player.addEventListener('timeupdate',resolve,{once:true}));
                player.pause();
            }""")
        await page.locator("#query").fill("ИСКОМАЯ")
        await page.locator("#author").fill("ольг")
        await page.locator("#from").fill("2026-03-04")
        await page.locator("#to").fill("2026-03-04")
        await page.select_option("#kind","text")
        started = time.monotonic()
        await page.get_by_role("button",name="Найти").click()
        result = page.locator("#results a")
        await result.wait_for(timeout=90000)
        search = time.monotonic() - started
        await result.click()
        await page.locator(f"#msg{count}.selected").wait_for()
        await page.locator(f"#msg{count} .reply").click()
        await page.locator("#msg1.selected").wait_for()
        await page.locator("#msg1").get_by_text("Открыть обсуждение").click()
        await page.locator("#g-1000000000022m2.selected").wait_for()
        await page.get_by_text("К публикации #1",exact=True).click()
        await page.locator("#msg1.selected").wait_for()
        await page.locator("#theme").click()
        assert await page.locator("html").get_attribute("data-theme") in ("dark","light")
        await page.locator('a[href="export_report.html"]').click()
        assert "Отчёт" in await page.title()
        assert not network and not errors, (network, errors)
        await browser.close()
        print(json.dumps(dict(messages=count,pages=(count+249)//250,build_seconds=round(build,2),
                              search_seconds=round(search,2),external_requests=len(network)),ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count",type=int,default=200_000)
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder),parser.parse_args().count))
