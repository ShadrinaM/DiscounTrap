import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import monitor as m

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
            async def read(self,*args): raise m.Blocked("HTTP 403")
        response=asyncio.run(m.watch(self.db,FakeReader()))
        self.assertIn("HTTP 403",response)
        self.assertEqual(self.db.get("paused"),"HTTP 403")
        self.assertEqual(len(self.db.history(1)),1)
        self.assertEqual(self.db.history(2),[])
        self.assertEqual(self.db.mins(1),{"regular":None,"card":None})

if __name__=="__main__": unittest.main()
