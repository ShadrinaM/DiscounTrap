"""Optional end-to-end smoke test in an isolated Chromium with local responses."""
import asyncio
import shutil
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright

import monitor as m
from test_monitor import price_widget


async def check():
    with tempfile.TemporaryDirectory() as home:
        root = Path(home)
        extension = root / "extension"
        extension.mkdir()
        for file in ("manifest.json", "worker.js"):
            shutil.copyfile(m.ROOT / "extension" / file, extension / file)
        reader = m.ChromeReader(extension)
        await reader.bridge.start(0)
        port = reader.bridge.server.sockets[0].getsockname()[1]
        script = extension / "worker.js"
        # Give Playwright time to attach routing before the first navigation.
        source = script.read_text("utf8").replace(":47631", f":{port}")
        source = source.replace("await chrome.tabs.create({url, active: false});",
                                'await chrome.tabs.create({url: "about:blank", active: false});'
                                'await delay(350); await chrome.tabs.update(tab.id, {url});')
        script.write_text(source, encoding="utf8")
        db = m.DB(":memory:")
        requests = []

        async def route_request(route):
            url = route.request.url
            sku = m.sku_from(url)
            if sku not in [row[2] for row in m.SEED]:
                return await route.abort()
            requests.append(sku)
            if len(requests) > 3:
                return await route.fulfill(status=403, content_type="text/html", body="<h1>Forbidden</h1>")
            doc = '<meta charset="utf-8"><h1>Тест</h1>' + price_widget(sku, cardPrice=f"{500+len(requests)} ₽")
            await route.fulfill(content_type="text/html", body=doc)

        try:
            async with async_playwright() as pw:
                context = await pw.chromium.launch_persistent_context(
                    root / "profile", headless=True, channel="chromium",
                    args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}",
                          "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
                )
                try:
                    await context.route("**/*", route_request)
                    for _ in range(120):
                        if reader.bridge.connected:
                            break
                        await asyncio.sleep(.1)
                    assert reader.bridge.connected, "Extension did not connect"
                    original = list(context.pages)
                    with db.c:
                        db.set("owner", "test")
                    await m.scheduled_check(db, reader)
                    assert requests == [row[2] for row in m.SEED], requests
                    for n in (1, 2, 3):
                        assert db.mins(n) == {"regular": 566, "card": 500+n}, dict(db.history(n)[0])
                    print(await m.watch(db, reader))
                    assert db.get("paused") and len(requests) == 4
                    assert context.pages == original
                    print("OK: 3 products, separate prices, HTTP 403 pause, temporary tabs closed")
                finally:
                    await context.close()
        finally:
            db.c.close()
            await reader.close()


if __name__ == "__main__":
    asyncio.run(check())
