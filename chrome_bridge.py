"""Local, authenticated connection to the Chrome extension."""

import asyncio
import hmac
import json
import re
import secrets

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed


class Offline(Exception):
    pass


def local_key(directory):
    path = directory / "local.js"
    if not path.exists():
        with path.open("x", encoding="ascii") as f:
            f.write(f'const LOCAL_KEY = "{secrets.token_hex(32)}";\n')
    match = re.fullmatch(r'const LOCAL_KEY = "([0-9a-f]{64})";', path.read_text("ascii").strip())
    if not match:
        raise ValueError("Повреждён файл extension/local.js.")
    return match[1]


class Bridge:
    def __init__(self, directory):
        self.key = local_key(directory).encode()
        self.connection = None
        self.pending = {}
        self.server = None

    @property
    def connected(self):
        return self.connection is not None

    async def start(self, port=47631):
        self.server = await serve(
            self.handle, "127.0.0.1", port, max_size=32768, compression=None,
            origins=[re.compile(r"chrome-extension://[a-p]{32}")],
            ping_interval=20, ping_timeout=15, close_timeout=2,
        )

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    def sign(self, value):
        return hmac.digest(self.key, value.encode(), "sha256").hex()

    async def handle(self, ws):
        try:
            challenge = secrets.token_hex(32)
            await ws.send(json.dumps({"challenge": challenge}))
            auth = json.loads(await asyncio.wait_for(ws.recv(), 6))
            nonce = auth.get("nonce", "")
            if not re.fullmatch("[0-9a-f]{64}", nonce):
                return
            payload = challenge + nonce
            if not hmac.compare_digest(self.sign("extension:" + payload), auth.get("proof", "")):
                return
            if self.connected:
                await ws.close(1008, "Already connected")
                return
            self.connection = ws
            await ws.send(json.dumps({"proof": self.sign("monitor:" + payload)}))
            print("Расширение Chrome подключено.", flush=True)
            async for message in ws:
                if message == "keepalive":
                    continue
                result = json.loads(message)
                reply = self.pending.get(result.get("id"))
                if reply and not reply.done():
                    reply.set_result(result)
        except (ConnectionClosed, TimeoutError, ValueError, TypeError, AttributeError):
            pass
        finally:
            if self.connection is ws:
                self.connection = None
                for reply in self.pending.values():
                    if not reply.done():
                        reply.set_exception(Offline())
                print("Расширение Chrome отключилось.", flush=True)

    async def request(self, url):
        ws = self.connection
        if not ws:
            raise Offline()
        job_id = secrets.token_hex(16)
        reply = self.pending[job_id] = asyncio.get_running_loop().create_future()
        try:
            await ws.send(json.dumps({"id": job_id, "url": url}))
            return await asyncio.wait_for(reply, 45)
        except ConnectionClosed:
            raise Offline() from None
        except TimeoutError:
            await ws.close()
            raise Offline() from None
        finally:
            self.pending.pop(job_id, None)
