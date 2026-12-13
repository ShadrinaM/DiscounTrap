import asyncio
import html
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
import monitor as m

def price_widget(sku, **changes):
    state = {
        "isAvailable": True, "price": "566 ₽", "cardPrice": "509 ₽",
        "originalPrice": "1 550 ₽", "link": f"/modal/pdpListOfBanks?product_id={sku}",
        "lexemes": {"withOzonCard": "С банками", "withoutOzonCard": "С другими банками"},
    }
    state.update(changes)
    data = html.escape(json.dumps(state, ensure_ascii=False))
    return f'<div id="state-webPrice-3121879-default-1" data-state="{data}"></div>'


class DirectHTML(unittest.TestCase):
    sku = m.SEED[0][2]
    url = f"https://www.ozon.ru/product/tashe-{sku}/?from=test"

    def test_widget_is_distinct_from_recommendations_and_original_price(self):
        document = (
            '<script>var captcha = true</script><h1>Спрей <span>Tashe</span></h1>'
            '<div id="state-webPricePerStars-1" data-state="{}">100 ₽</div>'
            + price_widget(self.sku)
        )
        reading = m.parse_product_html(document, self.url, self.sku)
        self.assertEqual(reading, m.Reading("Спрей Tashe", self.sku, {"regular": 566, "card": 509}, None))

    def test_missing_prices_are_never_inferred(self):
        for invalid in [None, "0 ₽", "1 00 ₽", "300 ₽ 500 ₽", "от 10 ₽"]:
            doc = price_widget(self.sku, cardPrice=invalid, price="1 520,25 ₽")
            reading = m.parse_product_html(doc, self.url, self.sku)
            self.assertEqual(reading.prices, {"regular": 1520.25, "card": None})
            self.assertIn("Картой", reading.error)
        doc = price_widget(self.sku, price=None)
        self.assertIsNone(m.parse_product_html(doc, self.url, self.sku).prices["regular"])

    def test_rejects_wrong_sku_unavailable_and_ambiguous_prices(self):
        valid = price_widget(self.sku)
        for document in [
            "", '<div id="state-webPrice-1" data-state="bad"></div>',
            price_widget("123"), price_widget(self.sku, isAvailable=False),
            '<link rel="canonical" href="https://ozon.ru/product/123/">' + valid,
            valid + price_widget(self.sku, price="123 ₽"),
        ]:
            with self.assertRaises(ValueError):
                m.parse_product_html(document, self.url, self.sku)
        with self.assertRaises(ValueError):
            m.parse_product_html(valid, self.url, "123")

    def test_access_page_and_redirects(self):
        for message in ["Похоже, нет соединения", "Инцидент fab_chlg_123", "fab_nmk_123"]:
            with self.assertRaises(m.Blocked):
                m.parse_product_html(f"<title>{message}</title>", self.url, self.sku)
        for url in ["https://ozon.ru.example.org/product/123/", "http://ozon.ru/product/123/"]:
            with self.assertRaises(ValueError):
                m.OzonRedirects().redirect_request(None, None, 302, "", {}, url)

    def test_network_errors(self):
        reader = m.HTMLReader()
        for status in (403, 429):
            err = m.HTTPError(self.url, status, "", {}, None)
            with patch.object(reader.opener, "open", side_effect=err), self.assertRaises(m.Blocked):
                reader.fetch(self.url, self.sku)
        for reason in (TimeoutError(), m.ssl.SSLEOFError()):
            with (patch.object(reader.opener, "open", side_effect=m.URLError(reason)),
                  self.assertRaisesRegex(ValueError, "HTML")):
                reader.fetch(self.url, self.sku)


class Core(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.db = m.DB(Path(self.home.name) / "test.sqlite3")
    def tearDown(self):
        self.db.c.close()
        self.home.cleanup()
    def test_schedule(self):
        day = sorted(m.SLOTS)
        self.assertEqual(len(day), 20)
        self.assertEqual(m.latest_slot(datetime.fromisoformat("2026-12-13T04:00:00+03:00")).hour,4)
        self.assertEqual(m.stamp(m.latest_slot(datetime.fromisoformat("2026-12-13T20:59:00+00:00"))),"2026-12-13T23:40:00+03:00")
        self.assertEqual(m.stamp(m.latest_slot(datetime.fromisoformat("2026-12-13T00:01:00+03:00"))),"2026-12-13T00:00:00+03:00")
    def test_html_schedule_for_three_products(self):
        reader = m.HTMLReader()
        start = datetime(2026, 12, 13, 23, tzinfo=m.MSK)
        urls = [f"https://www.ozon.ru/product/{sku}" for _, _, sku in m.SEED]

        def page(url, timeout):
            sku = m.sku_from(url)
            response = io.BytesIO(price_widget(sku, cardPrice=f"{500 + urls.index(url)} ₽").encode())
            response.geturl = lambda: url + "/"
            return response

        def tick(minute):
            with patch.object(m, "now", return_value=start + timedelta(minutes=minute)):
                asyncio.run(m.scheduled_check(self.db, reader))

        with patch.object(reader.opener, "open", side_effect=page) as fetch:
            tick(0)
            fetch.assert_not_called()
            with self.db.c:
                self.db.set("owner", "test")
            tick(0)
            self.assertEqual(self.db.arm(1, ["card"]), {"card": 500})
            tick(19)
            self.assertEqual(fetch.call_count, 3)
            tick(20)
            with self.db.c:
                self.db.set("paused", "HTTP 403")
            tick(40)
            self.assertEqual([call.args[0] for call in fetch.call_args_list], urls * 2)
        for n in (1, 2, 3):
            self.assertEqual(len(self.db.history(n)), 2)
            self.assertEqual(self.db.mins(n), {"regular": 566, "card": 499 + n})
        messages = self.db.c.execute("SELECT body FROM outbox").fetchall()
        self.assertEqual(len(messages), 1)
        self.assertIn("500 ₽", messages[0][0])
        self.assertIn(m.SEED[0][0], messages[0][0])

    def test_urls(self):
        self.assertEqual(m.sku_from(m.normalize_url("https://www.ozon.ru/product/befree-5554494004/?foo=1")),"5554494004")
        for u in ["http://ozon.ru/t/example","https://ozon.ru.evil.com/t/example","https://ozon.ru@evil.com/t/example","https://ozon.ru/category/123"]:
            with self.assertRaises(ValueError): m.normalize_url(u)
    def test_parse_distinct_prices(self):
        self.assertEqual(m.parse_blocks(["2\u202f378 ₽\nС другими банками","2\u00a0198 ₽\nс Ozon Картой"]),{"regular":2378,"card":2198})
    def test_parse_ambiguous_never_guesses(self):
        self.assertEqual(m.parse_blocks(["557 ₽\nС банками","619 ₽ 1550 ₽\nС другими банками"]),{"regular":None,"card":None})
        self.assertIsNone(m.parse_blocks(["619 ₽\nС другими банками","817 ₽\nС другими банками"])["regular"])
        self.assertIsNone(m.parse_blocks(["123.99 ₽\nС Ozon Картой"])["card"])
    def test_targets_and_fresh_only(self):
        db=self.db; p=db.one(1)
        def record(sec,r,c,error=None):
            db.observe(p,{"regular":r,"card":c},error,datetime(2026,1,1,8,0,sec,tzinfo=m.MSK))
        record(1,610,530)
        record(2,605,529)
        self.assertEqual(db.arm(1,list(m.KINDS)),{"regular":605,"card":529})
        record(3,700,None,"Нет цены с картой")
        record(4,600,529)
        record(5,590,500)
        rows=[x[0] for x in db.c.execute("SELECT body FROM outbox")]
        self.assertEqual(sum("🔔" in x for x in rows),2)
        self.assertIn("Цель: 605 ₽",rows[-2])
        self.assertIn("Цель: 529 ₽",rows[-1])
        self.assertEqual(db.mins(1),{"regular":590,"card":500})
    def test_import_idempotent_and_graph(self):
        p=Path(self.home.name)/"archive.csv"
        p.write_text("timestamp,regular,card\n2026-01-01T04:00:00+03:00,550,500\n",encoding="utf-8")
        self.assertEqual(m.import_csv(self.db,1,p,"Пример"),1)
        self.assertEqual(m.import_csv(self.db,1,p,"Пример"),0)
        rows=self.db.history(1)
        self.assertIn(b"550",m.csv_data(rows))
        self.assertEqual(m.graph(self.db.one(1),rows).count(b"<circle"),2)
    def test_remove_preserves_id(self):
        self.db.remove(2)
        self.assertEqual([x["id"] for x in self.db.items()],[1,3])
        self.assertEqual(self.db.add(m.SEED[1][0]),2)
    def test_access_block_stops_remaining(self):
        class FakeReader:
            source = m.OZON
            async def read(self,*args): raise m.Blocked("HTTP 403")
        response=asyncio.run(m.watch(self.db,FakeReader()))
        self.assertIn("HTTP 403",response)
        self.assertEqual(self.db.get("paused"),"HTTP 403")
        self.assertEqual(len(self.db.history(1)),1)
        self.assertEqual(self.db.history(2),[])
        self.assertEqual(self.db.mins(1),{"regular":None,"card":None})

    def test_parserhub_uses_timestamped_prices_for_the_requested_sku(self):
        sku = self.db.one(1)["sku"]
        current = m.now().replace(microsecond=0)
        payload = [
            {"sku": "999", "today_history": []},
            {
                "sku": sku,
                "name": "Товар",
                "today_history": [
                    {"recorded_at": current.isoformat(), "price_without_card": "601.05", "price_with_card": "542.90", "original_price": 1234},
                    {"recorded_at": (current - timedelta(minutes=15)).isoformat(), "price_without_card": "585", "price_with_card": "520"},
                    {"recorded_at": "2026-01-01T04:00:00", "price_without_card": "501", "price_with_card": "490"},
                ],
            },
        ]
        with patch.object(m.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())) as open_url:
            reading = asyncio.run(m.ParserHub("example-token").read(m.SEED[0][0], sku))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, f"https://parserhub.ru/api/ozon/products/history/?days=0&sku={sku}")
        self.assertEqual(request.get_header("Authorization"), "Token example-token")
        self.assertEqual(reading.measured_at, current)
        self.assertEqual(reading.prices, {"regular": 601.05, "card": 542.90})
        self.assertEqual(m.money(reading.prices["card"]), "542,90 ₽")

    def test_parserhub_ignores_browser_pause_and_does_not_replay_prices(self):
        class FakeParserHub:
            source = m.PARSERHUB

            async def read(self, url, sku):
                return m.Reading("Товар", sku, {"regular": 600, "card": 500}, None, measured_at)

        reader = FakeParserHub()
        armed_at = m.now().replace(microsecond=0)
        measured_at = armed_at - timedelta(minutes=15)
        with self.db.c:
            self.db.set("paused", "Ozon HTTP 403")
        self.assertIn("600 ₽ / 500 ₽", asyncio.run(m.watch(self.db, reader, {1})))
        with patch.object(m, "now", return_value=armed_at):
            self.db.arm(1, ["card"])
        self.assertIn("нового замера", asyncio.run(m.watch(self.db, reader, {1})))
        measured_at = armed_at - timedelta(minutes=1)
        asyncio.run(m.watch(self.db, reader, {1}))
        self.assertEqual(self.db.c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        measured_at = armed_at + timedelta(minutes=15)
        asyncio.run(m.watch(self.db, reader, {1}))
        asyncio.run(m.watch(self.db, reader, {1}))
        self.assertEqual(len(self.db.history(1)), 3)
        messages = self.db.c.execute("SELECT body FROM outbox").fetchall()
        self.assertEqual(len(messages), 1)
        self.assertIn("Цена (с Ozon Картой): 500 ₽", messages[0][0])
        self.assertIn(m.SEED[0][0], messages[0][0])
        self.assertEqual(self.db.last_check(1, m.PARSERHUB)["ts"], m.stamp(measured_at))

    def test_parserhub_setup_preserves_telegram_config(self):
        root = Path(self.home.name)
        conf = root / "config.json"
        conf.write_text('{"token": "123:telegram-token"}', encoding="utf-8")
        with (patch.object(m, "ROOT", root),
              patch("sys.argv", ["monitor.py", "--setup-parserhub"]),
              patch.object(m.getpass, "getpass", return_value="example-token"),
              patch.object(m.urllib.request, "urlopen", return_value=io.BytesIO(b"[]")) as open_url,
              patch("sys.stdout", new_callable=io.StringIO)):
            m.main()
        self.assertEqual(open_url.call_args.args[0].full_url, "https://parserhub.ru/api/ozon/products/all/")
        self.assertEqual(json.loads(conf.read_text(encoding="utf-8")), {
            "token": "123:telegram-token",
            "parserhub_token": "example-token",
        })

    def test_existing_targets_are_migrated(self):
        path = Path(self.home.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE targets(product INTEGER, kind TEXT, price INTEGER, PRIMARY KEY(product,kind))")
            connection.execute("INSERT INTO targets VALUES(1,'regular',600)")
        legacy = m.DB(path)
        with closing(legacy.c):
            target = legacy.c.execute("SELECT price,armed_at FROM targets").fetchone()
            self.assertEqual(target["price"], 600)
            self.assertIsNotNone(target["armed_at"])

if __name__=="__main__": unittest.main()
