from __future__ import annotations

import argparse
import asyncio
import csv
import getpass
import hmac
import html
import io
import json
import re
import secrets
import sqlite3
import ssl
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent
MSK = timezone(timedelta(hours=3), "МСК")
HOSTS = {"ozon.ru", "www.ozon.ru"}
SLOTS = [(h, 0) for h in (4, 8, 12, 16, 20)] + [
    (h, m) for h in (23, 0, 1, 2, 3) for m in (0, 20, 40)
]
KINDS = {"regular": "обычная", "card": "с Ozon Картой"}
OZON = "Ozon"
PARSERHUB = "ParserHub"
PARSERHUB_CHECK = "Проверка ParserHub"
MARKS = {
    "regular": r"с другими банками|без ozon карты|без озон карты|без карты ozon",
    "card": r"с ozon картой|с озон картой|с картой ozon",
}
AMOUNT = r"(?<![\d.,])([1-9]\d{0,2}(?:[ \u00a0\u202f]\d{3})+|[1-9]\d*)(?![\d.,])\s*₽"
ACCESS_PAGE = re.compile(
    r"captcha|подтвердите, что вы не робот|провер[ья]ем.{0,30}браузер|"
    r"it seems there is no connection|похоже, (?:что )?нет соединения|"
    r"доступ ограничен|access denied|fab_(?:chlg|nmk)_", re.I
)
SEED = [
    ("https://ozon.ru/t/HMK0iC1", "Спрей Tashe, 200 мл", "2128588940"),
    ("https://ozon.ru/t/WAZKme9", "Сыворотка Elementary, азелаиновая кислота 10%", "1819973234"),
    ("https://ozon.ru/t/U4RSxYA", "Джемпер Befree, чёрный, 46/M", "5554494004"),
]

class Blocked(Exception):
    pass

class ExtensionOffline(Exception):
    pass

class Reading(NamedTuple):
    name: str
    sku: str
    prices: dict[str, int | float | None]
    error: str | None
    measured_at: datetime | None = None

def now() -> datetime:
    return datetime.now(MSK)

def stamp(t=None):
    return (t or now()).astimezone(MSK).isoformat(timespec="seconds")

def latest_slot(t):
    t = t.astimezone(MSK)
    candidates = [
        (t - timedelta(days=d)).replace(hour=h, minute=m, second=0, microsecond=0)
        for d in (0, 1) for h, m in SLOTS
    ]
    return max(s for s in candidates if s <= t)

def normalize_url(value):
    p = urlsplit(value.strip())
    if p.scheme != "https" or p.netloc.lower() not in HOSTS:
        raise ValueError("Нужна HTTPS-ссылка на товар ozon.ru.")
    if not re.fullmatch(r"/(?:t/[A-Za-z0-9_-]+|product/(?:[A-Za-z0-9_-]+-)?[0-9]+)/?", p.path):
        raise ValueError("Нужна ссылка вида ozon.ru/t/… или ozon.ru/product/…")
    return "https://" + p.netloc.lower() + p.path.rstrip("/")

def sku_from(url):
    m = re.search(r"/product/(?:[^/]+-)?(\d+)/?$", urlsplit(url).path)
    return m.group(1) if m else None

def parse_blocks(blocks):
    prices = {}
    for kind, labels in MARKS.items():
        found = set()
        for block in blocks:
            lines = [re.sub(r"\s+", " ", x.strip()) for x in block.splitlines() if x.strip()]
            for i, line in enumerate(lines):
                if not re.fullmatch(labels, line, re.I):
                    continue
                choices = re.findall(AMOUNT, lines[i-1]) if i else []
                if not choices and i + 1 < len(lines):
                    choices = re.findall(AMOUNT, lines[i+1])
                if len(choices) == 1:
                    found.add(int(re.sub(r"\s", "", choices[0])))
        prices[kind] = found.pop() if len(found) == 1 else None
    return prices

def parse_price(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or not 0 < amount < 1_000_000_000:
        return None
    if amount != amount.quantize(Decimal("0.01")):
        return None
    return int(amount) if amount == int(amount) else float(amount)

def money(n):
    if n is None:
        return "—"
    precision = 0 if n == int(n) else 2
    return f"{n:,.{precision}f}".replace(",", " ").replace(".", ",") + " ₽"

class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS products(
          id INTEGER PRIMARY KEY, url TEXT UNIQUE, name TEXT, sku TEXT, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS samples(
          id INTEGER PRIMARY KEY, product INTEGER, ts TEXT, regular INTEGER, card INTEGER,
          error TEXT, source TEXT, UNIQUE(product,ts,source));
        CREATE TABLE IF NOT EXISTS targets(
          product INTEGER, kind TEXT, price INTEGER, armed_at TEXT, PRIMARY KEY(product,kind));
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, body TEXT);
        """)
        with self.c:
            self.c.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.c.execute("PRAGMA table_info(targets)")}
            if "armed_at" not in columns:
                self.c.execute("ALTER TABLE targets ADD COLUMN armed_at TEXT")
                self.c.execute("UPDATE targets SET armed_at=?", (stamp(),))
        if not self.get("seeded"):
            with self.c:
                self.c.executemany("INSERT OR IGNORE INTO products(url,name,sku) VALUES(?,?,?)", SEED)
                self.set("seeded", "1")
    def get(self, k):
        row = self.c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None
    def set(self, k, v):
        self.c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))
    def enqueue(self, text):
        self.c.execute("INSERT INTO outbox(body) VALUES(?)", (text,))
    def items(self):
        return list(self.c.execute("SELECT * FROM products WHERE active=1 ORDER BY id"))
    def one(self, n):
        row = self.c.execute("SELECT * FROM products WHERE id=?", (n,)).fetchone()
        if row is None:
            raise ValueError("Нет товара с таким номером.")
        return row
    def add(self, u, *, require_sku=False):
        u = normalize_url(u)
        sku = sku_from(u)
        with self.c:
            old = self.c.execute("SELECT id,sku FROM products WHERE url=? OR sku=? ORDER BY id LIMIT 1", (u, sku)).fetchone()
            if require_sku and not sku and not (old and old["sku"]):
                raise ValueError("Для ParserHub нужна ссылка на карточку с артикулом в адресе. Откройте короткую ссылку и скопируйте полный адрес.")
            if old:
                self.c.execute("UPDATE products SET active=1 WHERE id=?", (old[0],))
                return old[0]
            cur = self.c.execute("INSERT INTO products(url,name,sku) VALUES(?,?,?)", (u, u, sku))
            return cur.lastrowid
    def remove(self, n):
        self.one(n)
        with self.c:
            self.c.execute("UPDATE products SET active=0 WHERE id=?", (n,))
            self.c.execute("DELETE FROM targets WHERE product=?", (n,))
    def history(self, n, limit=None):
        self.one(n)
        sql = "SELECT * FROM samples WHERE product=? ORDER BY ts DESC,id DESC"
        return list(self.c.execute(sql if limit is None else sql+" LIMIT ?", (n,) if limit is None else (n,limit)))
    def last_check(self, n, source):
        return self.c.execute(
            "SELECT * FROM samples WHERE product=? AND source IN (?,?) ORDER BY id DESC LIMIT 1",
            (n, source, PARSERHUB_CHECK if source == PARSERHUB else source),
        ).fetchone()
    def mins(self,n):
        return dict(self.c.execute("SELECT MIN(regular) AS regular,MIN(card) AS card FROM samples WHERE product=?", (n,)).fetchone())
    def arm(self,n,kinds):
        p = self.one(n)
        if not p["active"]:
            raise ValueError("Товар снят с мониторинга.")
        values = {k:v for k,v in self.mins(n).items() if k in kinds and v is not None}
        armed_at = stamp()
        with self.c:
            for k,v in values.items():
                self.c.execute("INSERT OR REPLACE INTO targets(product,kind,price,armed_at) VALUES(?,?,?,?)", (n,k,v,armed_at))
        return values
    def observe(self,p,prices,error,when=None,*,source=OZON):
        at = stamp(when)
        provider_sample = source == PARSERHUB and when is not None
        record_source = PARSERHUB_CHECK if source == PARSERHUB and not provider_sample else source
        with self.c:
            if provider_sample:
                self.c.execute("BEGIN IMMEDIATE")
                already_seen = self.c.execute(
                    "SELECT 1 FROM samples WHERE product=? AND source=? AND ts>=? LIMIT 1",
                    (p["id"], source, at),
                ).fetchone()
                if already_seen:
                    return False
            prev = self.last_check(p["id"], source)
            inserted = self.c.execute(
                "INSERT OR IGNORE INTO samples(product,ts,regular,card,error,source) VALUES(?,?,?,?,?,?)",
                (p["id"], at, prices["regular"], prices["card"], error, record_source),
            )
            if not inserted.rowcount:
                return False
            if error and (not prev or prev["error"]!=error):
                self.enqueue(f"⚠️ №{p['id']} {p['name']}\n{at[:16]} МСК: {error}\n{p['url']}")
            elif not error and prev and prev["error"]:
                self.enqueue(f"✅ Цены снова доступны: №{p['id']} {p['name']}")
            for k in KINDS:
                v = prices[k]
                row = self.c.execute("SELECT price,armed_at FROM targets WHERE product=? AND kind=?",(p["id"],k)).fetchone()
                if not row or v is None or v > row[0]:
                    continue
                if provider_sample and (not row["armed_at"] or at <= row["armed_at"]):
                    continue
                gap = round(row[0]-v, 2)
                msg = f"🔔 №{p['id']} {p['name']}\nЦена ({KINDS[k]}): {money(v)}. Цель: {money(row[0])}.\nНиже цели на {money(gap) if gap else '0 ₽'} ({100*gap/row[0]:.1f}%)."
                r, c = prices["regular"], prices["card"]
                if r and c is not None and r >= c:
                    msg += f"\nРазница с обычной ценой: {money(round(r-c, 2))} ({100*(r-c)/r:.1f}%)."
                self.enqueue(msg + f"\n{at[:16]} МСК\n{p['url']}")
                self.c.execute("DELETE FROM targets WHERE product=? AND kind=?",(p["id"],k))
        return True

class ProductHTML(HTMLParser):
    """Read the product price widget without executing page scripts."""

    def __init__(self):
        super().__init__()
        self.states = []
        self.canonical_skus = set()
        self.heading = []
        self.in_heading = False
        self.hidden = False
        self.blocked = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        elif tag == "h1":
            self.in_heading = True
        elif tag == "link":
            link = dict(attrs)
            if link.get("rel") == "canonical":
                sku = sku_from(link.get("href") or "")
                if sku:
                    self.canonical_skus.add(sku)
        elif tag == "div":
            props = dict(attrs)
            if (props.get("id") or "").startswith("state-webPrice-"):
                self.states.append(props.get("data-state") or "")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False
        elif tag == "h1":
            self.in_heading = False

    def handle_data(self, data):
        if self.hidden:
            return
        if self.in_heading:
            self.heading.append(data)
        if ACCESS_PAGE.search(data):
            self.blocked = True


def rubles(value):
    if not isinstance(value, str):
        return None
    amount = " ".join(value.split())
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]{1,2})? ?₽", amount):
        return None
    return parse_price(amount[:-1].replace(" ", "").replace(",", "."))


def parse_product_html(document, final_url, expected):
    page = ProductHTML()
    page.feed(document)
    page.close()
    if page.blocked:
        raise Blocked("Ozon показал проверку доступа. Проверки приостановлены.")
    return parse_widget(final_url, expected, page.canonical_skus, page.states, "".join(page.heading))


def parse_widget(final_url, expected, canonical_skus, states, heading):
    sku = sku_from(normalize_url(final_url))
    if not sku or (expected and sku != expected) or canonical_skus - {sku}:
        raise ValueError("Артикул карточки отличается от ожидаемого.")
    if not states:
        raise ValueError("В HTML карточки нет блока state-webPrice.")
    if len(set(states)) > 1:
        raise ValueError("В карточке несколько разных блоков цены.")
    try:
        state = json.loads(states[0])
    except json.JSONDecodeError:
        raise ValueError("В карточке повреждены данные о цене.") from None
    if not isinstance(state, dict) or state.get("isAvailable") is not True:
        raise ValueError("Наличие товара не подтверждено.")
    link = state.get("link")
    if isinstance(link, str):
        product_ids = parse_qs(urlsplit(link).query, keep_blank_values=True).get("product_id")
        if product_ids is not None and product_ids != [sku]:
            raise ValueError("Блок цены относится к другому артикулу.")
    prices = {"regular": rubles(state.get("price")), "card": rubles(state.get("cardPrice"))}
    missing = [label for kind, label in KINDS.items() if prices[kind] is None]
    error = "Не подтверждена цена: " + ", ".join(missing) + "." if missing else None
    name = " ".join(heading.split())[:250]
    return Reading(name, sku, prices, error)


class ChromeReader:
    source = OZON
    label = "Ozon через расширение Chrome"

    def __init__(self, directory):
        from chrome_bridge import Bridge
        self.bridge = Bridge(directory)
        self.disconnected_since = None

    async def read(self, url, expected):
        from chrome_bridge import Offline
        url = normalize_url(url)
        if expected and not sku_from(url):
            url = normalize_url(f"https://www.ozon.ru/product/{expected}")
        try:
            data = await self.bridge.request(url)
        except Offline:
            raise ExtensionOffline from None
        if data.get("error") == "blocked":
            raise Blocked("Ozon ограничил доступ в Chrome. Проверки приостановлены.")
        if data.get("error") == "missing":
            raise ValueError("В Chrome не появился блок цены товара.")
        if data.get("error"):
            raise ValueError("Не удалось прочитать карточку в Chrome. Проверьте ссылку и доступ к Ozon.")
        canonical = {sku_from(link) for link in data["canonical"]} - {None}
        return parse_widget(data["url"], expected or sku_from(url), canonical, data["states"], data["name"])

    async def close(self):
        await self.bridge.close()


class OzonRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc.lower() not in HOSTS:
            raise ValueError("Перенаправление за пределы Ozon остановлено.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HTMLReader:
    source = OZON

    def __init__(self):
        self.opener = urllib.request.build_opener(OzonRedirects())

    def fetch(self, url, expected):
        url = normalize_url(url)
        sku = expected or sku_from(url)
        if sku and not sku_from(url):
            url = normalize_url(f"https://www.ozon.ru/product/{sku}/")
        try:
            with self.opener.open(url, timeout=20) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                if len(body) > 8 * 1024 * 1024:
                    raise ValueError("Размер HTML карточки превышает 8 МБ.")
                document = body.decode("utf-8", errors="replace")
                return parse_product_html(document, response.geturl(), sku)
        except HTTPError as exc:
            exc.close()
            if exc.code in (403, 429):
                raise Blocked(f"Ozon вернул HTTP {exc.code}. Проверки приостановлены.") from None
            raise ValueError(f"Ozon вернул HTTP {exc.code}.") from None
        except (OSError, HTTPException) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, ssl.SSLEOFError):
                raise ValueError("Защищённое соединение с Ozon оборвалось до получения HTML.") from None
            if isinstance(reason, TimeoutError):
                raise ValueError("Истекло время ожидания HTML от Ozon.") from None
            raise ValueError(f"Ошибка соединения с Ozon: {reason}") from None

    async def read(self, url, expected):
        return await asyncio.to_thread(self.fetch, url, expected)

    async def close(self):
        pass


VISIBLE_BLOCKS = r"""() => {
 const label = /^(с другими банками|без ozon карты|без озон карты|без карты ozon|с ozon картой|с озон картой|с картой ozon)$/i;
 const nodes = [...document.querySelectorAll('span,div,p,button')];
 const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
 const out = [];
 for (const el of nodes) {
   if (!visible(el) || !label.test((el.textContent || '').trim().replace(/\s+/g,' '))) continue;
   if ([...el.children].some(child => label.test((child.textContent||'').trim()))) continue;
   let node=el;
   for (let i=0; node && i<6; i++,node=node.parentElement) {
     const s=node.innerText || '';
     if (!s.includes('₽')) continue;
     if (s.length>350) break;
     const copy=node.cloneNode(true);
     const a=[node,...node.querySelectorAll('*')], b=[copy,...copy.querySelectorAll('*')];
     for(let j=1;j<a.length;j++) {
        const tag=a[j].tagName;
        if(!visible(a[j])||['DEL','S','STRIKE'].includes(tag)||getComputedStyle(a[j]).textDecorationLine.includes('line-through'))
            b[j].remove();
     }
     // Keep layout with the original visible text when no strikes/hidden nodes
     // contaminate it; otherwise rebuild the text offscreen in the same page.
     copy.style.cssText += ';position:fixed;left:-10000px;top:0;pointer-events:none;';
     document.body.appendChild(copy);
     try {out.push(copy.innerText || s);} finally {copy.remove();}
     break;
   }
 }
 return out;
}"""

class Reader:
    source = OZON

    def __init__(self, home):
        self.home = home
        self.pw = self.ctx = self.page = None
    async def open(self):
        if self.ctx:
            return
        from playwright.async_api import async_playwright
        self.pw = await async_playwright().start()
        try:
            self.ctx = await self.pw.chromium.launch_persistent_context(
                str(self.home), headless=False, locale="ru-RU")
        except Exception:
            await self.pw.stop()
            self.pw = None
            raise
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        async def route_request(route):
            rq = route.request
            if rq.is_navigation_request():
                try:
                    if rq.frame == self.page.main_frame and urlsplit(rq.url).hostname not in HOSTS:
                        await route.abort()
                        return
                except Exception:
                    await route.abort()
                    return
            await route.continue_()
        await self.page.route("**/*", route_request)
    async def close(self):
        if self.ctx:
            await self.ctx.close()
        if self.pw:
            await self.pw.stop()
        self.ctx = self.pw = self.page = None
    async def read(self, url, expected):
        await self.open()
        if self.page.is_closed():
            await self.close()
            await self.open()
        response = await self.page.goto(normalize_url(url), wait_until="domcontentloaded", timeout=25000)
        if response and response.status in (403,429):
            raise Blocked(f"Ozon вернул HTTP {response.status}. Проверки приостановлены.")
        if response and response.status >= 400:
            raise ValueError(f"Ozon вернул HTTP {response.status}.")
        page = self.page
        try:
            await page.locator("h1").first.wait_for(state="visible",timeout=6000)
        except Exception:
            pass
        body = (await page.locator("body").inner_text(timeout=5000))[:7000]
        if ACCESS_PAGE.search(body):
            raise Blocked("Ozon показал проверку доступа или защитную страницу. Проверки приостановлены.")
        actual = sku_from(page.url)
        if urlsplit(page.url).hostname not in HOSTS or not actual or (expected and actual != expected):
            raise ValueError("Не удалось подтвердить тот же артикул (включая вариант товара).")
        if await page.locator('div[id^="state-webPrice-"]').count():
            return parse_product_html(await page.content(), page.url, actual)
        name = (await page.locator("h1").first.inner_text(timeout=4000)).strip()[:250]
        samples = await page.evaluate(VISIBLE_BLOCKS)
        prices = parse_blocks(samples)
        # One brief wait for dynamic prices, without another network navigation.
        if None in prices.values():
            try:
                await page.get_by_text(re.compile(r"с другими банками|с ozon картой|с озон картой",re.I)).first.wait_for(state="visible",timeout=3500)
            except Exception:
                pass
            prices = parse_blocks(await page.evaluate(VISIBLE_BLOCKS))
        missing = [KINDS[k] for k,v in prices.items() if v is None]
        error = "Не подтверждена цена: " + ", ".join(missing) + "." if missing else None
        return Reading(name, actual, prices, error)

class ParserHub:
    source = PARSERHUB
    base = "https://parserhub.ru/api/ozon/products/"

    def __init__(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError("Нужен API-токен из личного кабинета ParserHub.")
        self.token = token

    def _get(self, path, **params):
        query = "?" + urlencode(params) if params else ""
        request = urllib.request.Request(self.base + path + query, headers={"Accept": "application/json"})
        request.add_unredirected_header("Authorization", "Token " + self.token)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.load(response, parse_float=Decimal)
        except HTTPError as exc:
            messages = {
                401: "проверьте API-токен",
                403: "проверьте доступ к API и подписку",
                429: "временно превышен лимит запросов",
            }
            detail = messages.get(exc.code, "не удалось получить данные")
            raise ValueError(f"ParserHub вернул HTTP {exc.code}: {detail}.") from None
        except OSError:
            raise ValueError("Не удалось связаться с ParserHub. Проверьте подключение к интернету.") from None
        except ValueError:
            raise ValueError("ParserHub вернул данные в неожиданном формате.") from None
        if not isinstance(data, list):
            raise ValueError("ParserHub вернул данные в неожиданном формате.")
        return data

    async def close(self):
        pass

    async def read(self, url, expected):
        sku = expected or sku_from(url)
        if not sku:
            raise ValueError("Для ParserHub нужен артикул. Добавьте товар по полной ссылке на карточку.")
        data = await asyncio.to_thread(self._get, "history/", days=0, sku=sku)
        item = next((entry for entry in data if isinstance(entry, dict) and str(entry.get("sku")) == sku), None)
        if item is None:
            raise ValueError(f"ParserHub пока не вернул данные об артикуле {sku}. Проверьте, добавлен ли он в кабинете.")
        history = item.get("today_history")
        if not isinstance(history, list):
            raise ValueError("ParserHub не вернул список замеров за сегодня.")
        latest_time = None
        latest = None
        checked_at = now()
        for sample in history:
            if not isinstance(sample, dict):
                continue
            try:
                measured_at = datetime.fromisoformat(sample.get("recorded_at", ""))
            except (TypeError, ValueError):
                continue
            if measured_at.tzinfo is None or measured_at > checked_at:
                continue
            if latest_time is None or measured_at > latest_time:
                latest_time, latest = measured_at, sample
        if latest is None:
            raise ValueError(f"У ParserHub пока нет замера с подтверждённым временем для артикула {sku}.")
        prices = {
            "regular": parse_price(latest.get("price_without_card")),
            "card": parse_price(latest.get("price_with_card")),
        }
        missing = [KINDS[k] for k, value in prices.items() if value is None]
        if len(missing) == len(KINDS):
            raise ValueError(f"В последнем замере ParserHub нет подтверждённой цены для артикула {sku}.")
        error = "ParserHub: не подтверждена цена " + ", ".join(missing) + "." if missing else None
        name = item.get("name")
        return Reading(name.strip()[:250] if isinstance(name, str) else "", sku, prices, error, latest_time)

class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+",token):
            raise ValueError("Неверный формат токена Telegram.")
        self.base = f"https://api.telegram.org/bot{token}/"
    def _request(self, method, data, body=None, typ="application/json"):
        req = urllib.request.Request(self.base+method, body or json.dumps(data).encode(), {"Content-Type":typ})
        with urllib.request.urlopen(req,timeout=35) as res:
            payload = json.load(res)
        if not payload.get("ok"):
            raise RuntimeError("Telegram API не принял запрос.")
        return payload["result"]
    async def call(self, method, **data):
        return await asyncio.to_thread(self._request,method,data)
    async def send(self,chat,text,keyboard=None):
        extra = {}
        if keyboard:
            extra["reply_markup"] = {"keyboard": keyboard, "resize_keyboard": True, "is_persistent": True}
        for i in range(0,len(text),3500):
            await self.call("sendMessage",chat_id=chat,text=text[i:i+3500],link_preview_options={"is_disabled":True},**extra)
    async def file(self, chat, name, data, mime):
        boundary = secrets.token_hex(20)
        pre = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n'
               f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
               f'Content-Type: {mime}\r\n\r\n')
        body = pre.encode() + data + f"\r\n--{boundary}--\r\n".encode()
        return await asyncio.to_thread(self._request,"sendDocument",{},body,f"multipart/form-data; boundary={boundary}")

def csv_data(rows):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["timestamp","regular","card","source","error"])
    for row in reversed(rows):
        writer.writerow([row["ts"],row["regular"],row["card"],row["source"],row["error"]])
    return out.getvalue().encode("utf-8-sig")

def import_csv(db,n,path,source):
    db.one(n)
    if not source.strip() or len(source)>200:
        raise ValueError("Укажите достоверный источник, не более 200 символов.")
    pending=[]
    with open(path,encoding="utf-8-sig",newline="") as f:
        reader=csv.DictReader(f)
        if not {"timestamp","regular","card"}.issubset(reader.fieldnames or []):
            raise ValueError("CSV должен включать timestamp,regular,card.")
        for line,row in enumerate(reader,2):
            try:
                at=datetime.fromisoformat(row["timestamp"])
                if at.tzinfo is None or at>now():
                    raise ValueError("timestamp без смещения или из будущего")
                vals = [parse_price(row[k]) for k in KINDS]
                if not any(vals) or any(row[k] and v is None for k, v in zip(KINDS, vals)):
                    raise ValueError("цена должна быть положительным числом с точностью до копеек")
                pending.append((n,stamp(at),*vals,"Архив: "+source))
            except (TypeError,ValueError) as e:
                raise ValueError(f"CSV, строка {line}: {e}") from None
    with db.c:
        before=db.c.total_changes
        db.c.executemany("INSERT OR IGNORE INTO samples(product,ts,regular,card,source) VALUES(?,?,?,?,?)",pending)
        return db.c.total_changes-before

def graph(p,rows):
    series = []
    for k,color in (("regular","#175acc"),("card","#05734b")):
        series.append((k,color,[(datetime.fromisoformat(x["ts"]).timestamp(),x[k]) for x in reversed(rows) if x[k] is not None]))
    pts=[xy for _,_,s in series for xy in s]
    if not pts:
        raise ValueError("Нет подтверждённых цен для графика.")
    lo,hi=min(y for _,y in pts),max(y for _,y in pts)
    t0,t1=min(x for x,_ in pts),max(x for x,_ in pts)
    def xy(x,y):
        return 95+710*(x-t0)/max(1,t1-t0), 355-265*(y-lo)/(hi-lo or 1)
    def label(x): return datetime.fromtimestamp(x,MSK).strftime("%d.%m.%Y %H:%M")
    parts=[f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="460" viewBox="0 0 900 460" role="img"><title>{html.escape(p["name"])}</title>',
           '<rect width="900" height="460" fill="#ffffff"/><g font-family="Segoe UI, sans-serif" fill="#162137">',
           f'<text x="32" y="35" font-size="18">{html.escape(p["name"][:82])}</text>',
           '<text x="32" y="62" font-size="13">Цена, ₽ · время по Москве · точки означают отдельные замеры</text>']
    precision = 0 if all(value == int(value) for _, value in pts) else 2
    for y in sorted(set(round(lo+(hi-lo)*i/4, precision) for i in range(5))):
        _,py=xy(t0,y)
        axis_price = f"{y:.{precision}f}".replace(".", ",")
        parts.append(f'<path d="M95 {py:.1f}H805" stroke="#dedfe5"/><text x="85" y="{py+4:.1f}" text-anchor="end" font-size="12">{axis_price}</text>')
    parts.append(f'<text x="95" y="385" font-size="13">{label(t0)}</text>')
    if t1!=t0:
        parts.append(f'<text x="805" y="385" text-anchor="end" font-size="13">{label(t1)}</text>')
    for i,(k,color,ss) in enumerate(series):
        for x,y in ss:
            px,py=xy(x,y)
            parts.append(f'<circle cx="{px+(i*3):.1f}" cy="{py:.1f}" r="3.3" fill="{color}"><title>{label(x)}: {money(y)}</title></circle>')
        parts.append(f'<text x="{95+i*220}" y="425" font-size="14" fill="{color}">{KINDS[k]}</text>')
    return ("".join(parts)+"</g></svg>").encode()

MENU = [["Товары", "Проверить все"], ["Статус", "Добавить товар"], ["Пауза", "Продолжить"], ["Помощь"]]
BUTTONS = {"Товары": "/list", "Проверить все": "/check", "Статус": "/status",
           "Добавить товар": "/add", "Пауза": "/pause", "Продолжить": "/resume", "Помощь": "/help"}
ITEM_BUTTONS = {"Товар": "/item {}", "Проверить": "/check {}", "История": "/history {}", "График": "/chart {}",
                "Минимум с картой": "/catch {} card", "Обычный минимум": "/catch {} regular",
                "Оба минимума": "/catch {}", "Снять цели": "/uncatch {}"}

def command(text):
    if text.startswith("https://"):
        return "/add " + text
    match = re.fullmatch(r"(.+) №([0-9]{1,9})", text)
    if match and match[1] in ITEM_BUTTONS:
        return ITEM_BUTTONS[match[1]].format(match[2])
    return BUTTONS.get(text, text)


HELP = """Управляйте монитором кнопками или отправьте ссылку на товар Ozon.
/status — подключение, расписание и пауза
/list — товары и последние замеры
/item НОМЕР — цены и кнопки для товара
/add ССЫЛКА — добавить
/remove НОМЕР — остановить для товара; история сохранится
/check [НОМЕР] — проверить сейчас
/catch НОМЕР [regular|card|both] — зафиксировать минимум
/uncatch НОМЕР — отменить цели
История: /history НОМЕР (кратко и CSV), /chart НОМЕР (SVG)
/archive НОМЕР — где проверить историю до первого замера
/pause — приостановить мониторинг
/resume — продолжить и проверить товары сразу
/help — эта справка"""

def price_summary(s):
    return f"{money(s['regular'])} / {money(s['card'])}"

def pause_reason(db, reader):
    return db.get("manual_pause") or (db.get("paused") if reader.source == OZON else None)

def slot_key(reader):
    return "last_slot" if reader.source == OZON else "last_slot:ParserHub"


def status_text(db, reader):
    lines = [getattr(reader, "label", reader.source), f"Активных товаров — {len(db.items())}"]
    if isinstance(reader, ChromeReader):
        lines.append("Расширение подключено." if reader.bridge.connected else
                     "Нет связи с расширением. Откройте Chrome на ноутбуке и проверьте DiscounTrap.")
    pause = pause_reason(db, reader)
    lines.append(f"Пауза. {pause}" if pause else "Расписание включено.")
    lines.append("МСК · 04:00, 08:00, 12:00, 16:00, 20:00 и каждые 20 минут с 23:00 до 03:40.")
    return "\n".join(lines)


async def watch(db,reader,ids=None):
    source = reader.source
    if pause := pause_reason(db, reader):
        return "Проверки на паузе. " + pause + " Для продолжения отправьте /resume."
    outcomes=[]
    items=[x for x in db.items() if ids is None or x["id"] in ids]
    for p in items:
        if pause_reason(db, reader):
            break
        values = dict.fromkeys(KINDS)
        measured_at = None
        try:
            reading = await reader.read(p["url"], p["sku"])
            with db.c:
                db.c.execute("UPDATE products SET name=?, sku=? WHERE id=?", (reading.name or p["name"],reading.sku,p["id"]))
            p=db.one(p["id"])
            values, error, measured_at = reading.prices, reading.error, reading.measured_at
        except ExtensionOffline:
            raise
        except Blocked as e:
            error = str(e)
            with db.c: db.set("paused",error)
        except ValueError as e:
            error = str(e)[:250]
        except Exception as e:
            error = f"Не удалось получить данные из {source}: {type(e).__name__}."
        added = db.observe(p, values, error, measured_at, source=source)
        if measured_at is not None and not added:
            outcomes.append(f"№{p['id']} {p['name']}: нового замера ParserHub пока нет.")
        else:
            timing = f" · замер {stamp(measured_at)[:16]} МСК" if measured_at is not None else ""
            outcomes.append(f"№{p['id']} {p['name']}: {price_summary(values)}"+timing+(f" · {error}" if error else ""))
        if source == OZON and db.get("paused"):
            break
    return "\n".join(outcomes) or "Нет активных товаров."

async def scheduled_check(db, reader):
    if not db.get("owner") or pause_reason(db, reader):
        return
    if isinstance(reader, ChromeReader):
        if not reader.bridge.connected:
            if reader.disconnected_since is None:
                reader.disconnected_since = time.monotonic()
            elif time.monotonic() - reader.disconnected_since >= 45 and not db.get("chrome_offline"):
                with db.c:
                    db.set("chrome_offline", "1")
                    db.enqueue("⚠️ Нет связи с расширением DiscounTrap. Проверьте Chrome на ноутбуке.")
            return
        reader.disconnected_since = None
        if db.get("chrome_offline"):
            with db.c:
                db.set("chrome_offline", "")
                db.enqueue("✅ Расширение Chrome снова подключено.")
    key = slot_key(reader)
    slot = stamp(latest_slot(now()))
    if db.get(key) == slot:
        return
    with db.c:
        db.set(key, slot)
    try:
        await watch(db, reader)
    except ExtensionOffline:
        with db.c:
            db.set(key, "")


async def run(db,tg,reader):
    while True:
        try:
            bot = await tg.call("getMe")
            break
        except HTTPError:
            raise
        except (OSError, HTTPException):
            print("Нет связи с Telegram. Повтор подключения через 10 секунд.", flush=True)
            await asyncio.sleep(10)
    print("Telegram: @"+bot["username"],flush=True)
    source = reader.source
    print(getattr(reader, "label", source), flush=True)
    if pause := pause_reason(db, reader):
        print(f"Проверки на паузе. {pause} После восстановления доступа отправьте /resume.", flush=True)
    pair=None
    if not db.get("owner"):
        pair=secrets.token_urlsafe(15)
        print(f"В личном чате с ботом отправьте: /pair {pair}",flush=True)
    lock=asyncio.Lock()
    async def immediate(chat, ids=None):
        async with lock:
            try:
                result = await watch(db, reader, ids)
            except ExtensionOffline:
                result = "Нет связи с расширением. Откройте Chrome и проверьте /status."
            except Exception as exc:
                print("Ошибка проверки:", type(exc).__name__, flush=True)
                result = "Не удалось выполнить проверку. Проверьте /status."
        try:
            await tg.send(chat, result)
        except Exception:
            with db.c:
                db.enqueue(result)
    async def scheduler():
        while True:
            async with lock:
                try:
                    await scheduled_check(db, reader)
                except Exception as e:
                    print("Ошибка проверки:",type(e).__name__,flush=True)
            await asyncio.sleep(4)
    async def outbox():
        while True:
            owner=db.get("owner")
            if owner:
                row=db.c.execute("SELECT id,body FROM outbox ORDER BY id LIMIT 1").fetchone()
                if row:
                    try:
                        await tg.send(owner,row["body"])
                        with db.c: db.c.execute("DELETE FROM outbox WHERE id=?",(row["id"],))
                        continue
                    except Exception as e:
                        print("Уведомление сохранено в очереди:",type(e).__name__,flush=True)
            await asyncio.sleep(3)
    async def handle(msg):
        nonlocal pair
        if msg.get("chat",{}).get("type")!="private":
            return
        chat=str(msg["chat"]["id"])
        if str(msg.get("from",{}).get("id"))!=chat:
            return
        s=msg.get("text","").strip()
        if not s:
            return
        owner=db.get("owner")
        if not owner:
            if pair and s.isascii() and len(s)<100 and hmac.compare_digest(s, "/pair "+pair):
                with db.c: db.set("owner",chat)
                pair=None
                await tg.send(chat,"Бот привязан.\n"+HELP,MENU)
            return
        if owner!=chat:
            return
        match=re.fullmatch(r"поймать минимальную для товара\s+(\d+)",s,re.I)
        if match:
            s="/catch "+match[1]
        args=command(s).split()
        cmd=args[0].lower()
        if cmd in ("/start","/help"): return await tg.send(chat,HELP,MENU)
        if cmd=="/status":
            return await tg.send(chat, status_text(db, reader), MENU)
        if cmd=="/pause":
            with db.c:
                db.set("manual_pause","Остановлено в Telegram.")
            return await tg.send(chat, "Пауза включена. Текущая карточка может завершить проверку.", MENU)
        if cmd=="/list":
            lines=[]
            for p in db.items():
                live = db.last_check(p["id"], source)
                tail=f"\nПоследний замер: {live['ts'][:16]} МСК, {price_summary(live)}" if live else "\nНет замера"
                if live and live["source"] == PARSERHUB_CHECK:
                    tail = f"\nПоследняя проверка: {live['ts'][:16]} МСК"
                if live and live["error"]: tail+="; "+live["error"]
                lines.append(f"№{p['id']} {p['name']}"+tail)
            keyboard = [[f"Товар №{p['id']}"] for p in db.items()[:25]] + MENU
            title = getattr(reader, "label", source) + "\nОбычная / с Ozon Картой\n"
            return await tg.send(chat, title + "\n\n".join(lines) if lines else "Нет активных товаров.", keyboard)
        if cmd=="/add" and len(args)==1:
            return await tg.send(chat, "Пришлите ссылку на товар Ozon отдельным сообщением.")
        if cmd=="/add" and len(args)==2:
            n = db.add(args[1], require_sku=source == PARSERHUB)
            if source == PARSERHUB:
                return await tg.send(chat, f"Товар №{n} в списке. Добавьте артикул {db.one(n)['sku']} в кабинете ParserHub, затем отправьте /check {n}.")
            return await tg.send(chat,f"Товар №{n} в списке.", [[f"Товар №{n}", f"Проверить №{n}"]] + MENU)
        if (cmd in ("/resume", "/check") and len(args)==1) or (
                cmd=="/check" and len(args)==2 and re.fullmatch(r"[0-9]{1,9}",args[1])):
            if lock.locked() or manual:
                return await tg.send(chat, "Проверка уже идёт. Дождитесь окончания и посмотрите /list.")
            ids = None
            if len(args)==2:
                n = int(args[1])
                if not db.one(n)["active"]:
                    raise ValueError("Товар снят с мониторинга.")
                ids = {n}
            if cmd == "/resume":
                if isinstance(reader, ChromeReader) and not reader.bridge.connected:
                    return await tg.send(chat, "Сначала откройте Chrome с расширением. Проверьте /status.")
                with db.c:
                    db.set("manual_pause", "")
                    if source == OZON:
                        db.set("paused", "")
                    db.set(slot_key(reader), stamp(latest_slot(now())))
            if pause_reason(db, reader):
                return await tg.send(chat, await watch(db, reader, ids))
            task = asyncio.create_task(immediate(chat, ids))
            manual.add(task)
            task.add_done_callback(manual.discard)
            return
        if cmd in ("/item","/uncatch","/remove","/catch","/history","/chart","/archive") and len(args) in ((2,3) if cmd=="/catch" else (2,)) and re.fullmatch(r"[0-9]{1,9}",args[1]):
            n=int(args[1]); p=db.one(n)
            if cmd == "/item":
                targets = dict.fromkeys(KINDS)
                targets.update(db.c.execute("SELECT kind,price FROM targets WHERE product=?", (n,)))
                keyboard = [[f"Проверить №{n}", f"История №{n}", f"График №{n}"],
                            [f"Минимум с картой №{n}", f"Обычный минимум №{n}"],
                            [f"Оба минимума №{n}", f"Снять цели №{n}"], ["Товары", "Статус"]]
                return await tg.send(chat, f"№{n} {p['name']}\n{p['url']}\nОбычная / с Ozon Картой\n"
                                     f"Минимумы — {price_summary(db.mins(n))}\n"
                                     f"Цели — {price_summary(targets)}\n"
                                     f"Снять с мониторинга — /remove {n}", keyboard)
            if cmd == "/uncatch":
                with db.c:
                    db.c.execute("DELETE FROM targets WHERE product=?", (n,))
                return await tg.send(chat, f"Цели для товара №{n} отменены.")
            if cmd=="/remove":
                async with lock: db.remove(n)
                return await tg.send(chat,f"№{n} снят с мониторинга. История сохранена, цели удалены.")
            if cmd=="/catch":
                flag=args[2].lower() if len(args)==3 else "both"
                if flag not in (*KINDS,"both"):
                    raise ValueError("Укажите regular, card или both.")
                kinds=list(KINDS) if flag=="both" else [flag]
                values=db.arm(n,kinds)
                lines=[f"{KINDS[k]}: {money(values[k])}" if k in values else f"{KINDS[k]}: нет подтверждённого минимума" for k in kinds]
                return await tg.send(chat,f"№{n} Цели по имеющимся данным:\n"+"\n".join(lines)+"\nУведомление придёт при следующем подходящем свежем замере.")
            if cmd=="/archive":
                return await tg.send(chat,f"До начала наблюдения: проверьте карточку {p['url']} (артикул {p['sku'] or 'пока неизвестен'}) на https://palert.ru/check/. Архив доступен не для всех товаров; программа не регистрирует вас и не отправляет ссылки сторонним сервисам автоматически. CSV можно импортировать с ПК.")
            rows=db.history(n)
            if cmd=="/history":
                mins=db.mins(n)
                lines=[f"{x['ts'][:16]} {price_summary(x)} [{x['source']}]"+(f": {x['error']}" if x['error'] else "") for x in rows[:8]]
                await tg.send(chat, f"№{n} {p['name']}\nМСК · обычная / с Ozon Картой\nМинимумы по журналу: {price_summary(mins)}.\n" + ("\n".join(lines) or "Нет замеров."))
                if rows: await tg.file(chat,f"ozon-{n}.csv",csv_data(rows),"text/csv")
                return
            return await tg.file(chat,f"ozon-{n}.svg",graph(p,rows),"image/svg+xml")
        await tg.send(chat,HELP,MENU)
    manual = set()
    tasks=[asyncio.create_task(scheduler()),asyncio.create_task(outbox())]
    offset=int(db.get("offset") or 0)
    try:
        while True:
            try:
                updates=await tg.call("getUpdates",offset=offset,timeout=8,allowed_updates=["message"])
                for u in updates:
                    try:
                        await handle(u.get("message",{}))
                    except ValueError as e:
                        if str(u.get("message",{}).get("chat",{}).get("id"))==db.get("owner"):
                            await tg.send(db.get("owner"),str(e))
                    offset=u["update_id"]+1
                    with db.c: db.set("offset",offset)
            except Exception as e:
                print("Ошибка Telegram, повтор через 10 секунд:",type(e).__name__,flush=True)
                await asyncio.sleep(10)
    finally:
        tasks.extend(manual)
        for t in tasks: t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)

def main():
    parser=argparse.ArgumentParser(description="Локальный Ozon-монитор")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--extension", action="store_true", help="получать цены через расширение Chrome")
    mode.add_argument("--html", action="store_true", help="получать HTML напрямую с Ozon")
    mode.add_argument("--browser", action="store_true", help="открывать карточки Ozon в Chromium")
    mode.add_argument("--setup",action="store_true",help="сохранить токен Telegram")
    mode.add_argument("--setup-parserhub",action="store_true",help="проверить токен ParserHub и включить этот источник цен")
    mode.add_argument("--import-csv",nargs=3,metavar=("N","CSV","SOURCE"),help="импортировать датированную историю")
    a=parser.parse_args()
    if a.import_csv:
        db=DB(ROOT/"prices.sqlite3")
        n,file,source=a.import_csv
        try: count=import_csv(db,int(n),file,source)
        except (ValueError,OSError) as e: parser.exit(1,f"{e}\n")
        print(f"Импортировано строк: {count}. Уведомления не отправлялись.")
        return
    conf=ROOT/"config.json"
    try:
        config = json.loads(conf.read_text(encoding="utf-8")) if conf.exists() else {}
        if not isinstance(config, dict):
            raise ValueError
    except (ValueError, OSError):
        parser.exit(1, "Не удалось прочитать config.json. Проверьте файл конфигурации.\n")
    if a.setup or a.setup_parserhub:
        if a.setup:
            token=getpass.getpass("Токен нового бота, ввод скрыт: ").strip()
            try:
                info=asyncio.run(Telegram(token).call("getMe"))
            except Exception as e:
                parser.exit(1,f"Не удалось подтвердить токен Telegram: {type(e).__name__}.\n")
            config["token"] = token
            message = "Настроен @" + info["username"]
        else:
            token = getpass.getpass("API-токен ParserHub, ввод скрыт: ").strip()
            try:
                ParserHub(token)._get("all/")
            except ValueError as exc:
                parser.exit(1, f"{exc}\n")
            config["parserhub_token"] = token
            message = "Источник цен ParserHub подключён"
        try:
            tmp = conf.with_suffix(".tmp")
            tmp.write_text(json.dumps(config) + "\n", encoding="utf-8")
            tmp.replace(conf)
        except OSError:
            parser.exit(1, "Не удалось сохранить config.json.\n")
        print(message + ".")
        return
    if "token" not in config:
        parser.exit(2,"Сначала запустите monitor.py --setup.\n")
    try:
        tg = Telegram(config["token"])
        if a.extension:
            reader = ChromeReader(ROOT / "extension")
        elif a.browser:
            reader = Reader(ROOT / "browser-profile")
        elif "parserhub_token" in config and not a.html:
            reader = ParserHub(config["parserhub_token"])
        else:
            reader = HTMLReader()
            print("Прямое получение HTML с Ozon.", flush=True)
        db = DB(ROOT/"prices.sqlite3")
        async def launch():
            if isinstance(reader, ChromeReader):
                try:
                    await reader.bridge.start()
                except OSError:
                    parser.exit(1, "Не удалось открыть локальный порт 47631. Проверьте, нет ли второго экземпляра DiscounTrap.\n")
                print("Откройте Chrome с расширением DiscounTrap. В Telegram отправьте /start.", flush=True)
            try:
                await run(db, tg, reader)
            finally:
                await reader.close()
                db.c.close()
        asyncio.run(launch())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        parser.exit(1,f"Не удалось запустить монитор: {type(e).__name__}. Проверьте конфигурацию и сеть.\n")

if __name__=="__main__":
    main()
