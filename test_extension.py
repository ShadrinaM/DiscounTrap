import asyncio
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor as m


class TelegramControls(unittest.IsolatedAsyncioTestCase):
    async def test_private_menu_and_controls(self):
        db = m.DB(":memory:")
        self.addCleanup(db.c.close)
        with db.c:
            db.set("owner", "42")
            db.set("paused", "HTTP 403")
        db.observe(db.one(1), {"regular": 566, "card": 509}, None, m.now() - m.timedelta(days=1))
        checks = []
        messages = []
        completed = asyncio.Event()

        class Reader:
            source = m.OZON

            async def read(self, url, sku):
                checks.append(sku)
                return m.Reading("Тест", sku, {"regular": 566, "card": 509}, None)

        class Telegram:
            async def send(self, chat, text, keyboard=None):
                messages.append((chat, text, keyboard))
                if "№3 Тест" in text:
                    completed.set()

            async def call(self, method, **kwargs):
                if method == "getMe":
                    return {"username": "example"}
                if kwargs["offset"]:
                    await completed.wait()
                    raise asyncio.CancelledError
                actions = [("7", "Продолжить"), ("42", "/start"), ("42", "Статус"), ("42", "Товары"),
                           ("42", "Товар №1"), ("42", "Минимум с картой №1"), ("42", "Снять цели №1"),
                           ("42", "https://ozon.ru/product/12345"), ("42", "Пауза"),
                           ("42", "Проверить все"), ("42", "Продолжить")]
                return [{"update_id": i, "message": {"chat": {"type": "private", "id": user},
                         "from": {"id": user}, "text": text}} for i, (user, text) in enumerate(actions)]

        with self.assertRaises(asyncio.CancelledError), patch("sys.stdout", new_callable=io.StringIO):
            await asyncio.wait_for(m.run(db, Telegram(), Reader()), 3)
        self.assertTrue(all(chat == "42" for chat, _, _ in messages))
        self.assertEqual(messages[0][2], m.MENU)
        self.assertIn("HTTP 403", messages[1][1])
        self.assertIn(["Товар №1"], messages[2][2])
        self.assertIn("Минимум с картой №1", messages[3][2][1])
        self.assertIn("509 ₽", messages[4][1])
        self.assertIn("отменены", messages[5][1])
        self.assertTrue(any("на паузе" in text for _, text, _ in messages))
        self.assertEqual(checks, [row[2] for row in m.SEED] + ["12345"])
        self.assertFalse(m.pause_reason(db, Reader()))
        self.assertFalse(db.c.execute("SELECT * FROM targets").fetchall())


@unittest.skipUnless(importlib.util.find_spec("websockets"), "Requires websockets")
class ChromeConnection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.reader = m.ChromeReader(Path(home.name))
        self.addAsyncCleanup(self.reader.close)
        self.db = m.DB(":memory:")
        self.addCleanup(self.db.c.close)
        with self.db.c:
            self.db.set("owner", "42")

    async def test_offline_warning_once_and_reconnect(self):
        reader, db = self.reader, self.db
        self.assertIn("Нет связи", m.status_text(db, reader))
        await m.scheduled_check(db, reader)
        reader.disconnected_since -= 50
        await m.scheduled_check(db, reader)
        await m.scheduled_check(db, reader)
        self.assertIsNone(db.get("last_slot"))
        self.assertEqual(db.history(1), [])
        self.assertEqual(db.c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
        with (patch.object(reader.bridge, "connection", object()),
              patch.object(m, "watch", return_value="OK") as watch):
            await m.scheduled_check(db, reader)
            await m.scheduled_check(db, reader)
            watch.assert_awaited_once()
            self.assertIn("подключено", m.status_text(db, reader))
        self.assertEqual(db.c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 2)

    async def test_rejects_unknown_key(self):
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed
        bridge = self.reader.bridge
        await bridge.start(0)
        port = bridge.server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}", origin="chrome-extension://" + "a"*32) as ws:
            self.assertIn("challenge", json.loads(await ws.recv()))
            await ws.send(json.dumps({"nonce": "0"*64, "proof": "wrong"}))
            with self.assertRaises(ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 1)
        self.assertFalse(bridge.connected)

    async def test_other_product_never_used_as_price(self):
        reply = {"url": "https://ozon.ru/product/999", "canonical": [], "name": "Other",
                 "states": ['{"isAvailable":true,"price":"10 ₽","cardPrice":"9 ₽"}']}
        with patch.object(self.reader.bridge, "request", return_value=reply):
            output = await m.watch(self.db, self.reader, {1})
        self.assertIn("Артикул", output)
        self.assertEqual(self.db.mins(1), {"regular": None, "card": None})
