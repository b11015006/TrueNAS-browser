"""Headed Chromium for the other NAS apps: one profile, process and virtual screen per app.

  :8001  API for the apps (Docker network "browser" only). The first app that uses a profile owns it:
         its key is needed from then on, so no app can use another app's login.
  :8002  page and screens (noVNC) for the user, behind the portal

Chromium runs unmodified. When a site refuses it, the app is told so ("refused"); nothing here
tries to get around that. A login lives only in its profile folder. Request headers are never
read, logged or returned."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import signal
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession, WSMsgType, web

log = logging.getLogger("browser")
ROOT = Path(os.environ.get("PROFILES_DIR", "/profiles"))
IDLE = float(os.environ.get("IDLE", 900))                    # s without use: Chromium is closed
SCREEN_IDLE = float(os.environ.get("SCREEN_IDLE", 900))      # s without mouse or keyboard input: a screen is closed
W, H = 1280, 800
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
PAGE = Path(__file__).with_name("index.html")
NULL = asyncio.subprocess.DEVNULL


def spawn(*args, **env):
    return asyncio.create_subprocess_exec(*args, stdout=NULL, stderr=NULL, env={**os.environ, **env})


async def wait_port(port, what, proc):
    for _ in range(150):
        try:
            (await asyncio.open_connection("127.0.0.1", port))[1].close()
            return
        except OSError:
            if proc.returncode is not None:
                break
            await asyncio.sleep(.2)
    raise RuntimeError(f"{what} did not start")


async def end(proc, wait=5):
    if proc and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), wait)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


def params(url):
    return parse_qs(urlsplit(url).query)                     # leaves out empty ones


class Profile:
    def __init__(self, name, slot):
        self.slot, self.name, self.dir, self.meta = slot, name, ROOT / name, ROOT / f"{name}.json"
        self.display, self.cdp, self.vncport = f":{10 + slot}", 9222 + slot, 5900 + slot
        self.lock = asyncio.Lock()                           # one page at a time
        self.procs, self.chrome, self.http, self.ws = [], None, None, None
        self.n, self.replies, self.events = 0, {}, {}
        self.used = time.monotonic()
        self.task = self.vnc = None                          # while a screen is open
        self.input = 0                                       # when the user last did something on the screen
        self.gone = False
        try:
            self.info = json.loads(self.meta.read_text())    # {owner: key hash, url: what a screen opens}
        except FileNotFoundError:
            self.info = {}

    def status(self):
        return {"name": self.name, "running": self.running(), "opening": self.task is not None, "screen": self.vnc is not None,
                "url": self.info.get("url")}

    def save(self, **kw):
        self.info.update(kw)
        tmp = self.meta.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.info))
        os.replace(tmp, self.meta)

    def running(self):
        return self.chrome is not None and self.chrome.returncode is None and self.ws is not None and not self.ws.closed

    # --- Chromium

    async def start(self):
        if self.running():
            return
        await self.stop()
        self.dir.mkdir(mode=0o700, exist_ok=True)
        # Left behind when the container was replaced: Chromium would think another computer uses the profile.
        for f in self.dir.glob("Singleton*"):
            f.unlink()
        xvfb = await spawn("Xvfb", self.display, "-screen", "0", f"{W}x{H}x24", "-nolisten", "tcp")
        self.procs.append(xvfb)
        for _ in range(50):
            if os.path.exists(f"/tmp/.X11-unix/X{self.display[1:]}"):
                break
            await asyncio.sleep(.1)
        self.procs.append(await spawn("openbox", DISPLAY=self.display))
        # --no-sandbox: Chromium's sandbox needs privileges this container drops. The container is the sandbox.
        self.chrome = await spawn(
            "chromium", "--no-sandbox", f"--remote-debugging-port={self.cdp}", f"--user-data-dir={self.dir}", "--no-first-run",
            "--no-default-browser-check", "--mute-audio", "--window-position=0,0", f"--window-size={W},{H}",
            f"--disk-cache-dir=/tmp/cache-{self.name}", "--disk-cache-size=50000000", "about:blank", DISPLAY=self.display)
        await wait_port(self.cdp, "Chromium", self.chrome)
        self.http = ClientSession()
        async with self.http.get(f"http://127.0.0.1:{self.cdp}/json/version") as r:
            url = (await r.json())["webSocketDebuggerUrl"]
        self.ws = await self.http.ws_connect(url, max_msg_size=0)
        asyncio.create_task(self.pump(self.ws))
        log.info("%s: Chromium started", self.name)

    async def stop(self):
        if self.running():
            try:
                await self.call("Browser.close")             # writes the login to disk
                await asyncio.wait_for(self.chrome.wait(), 15)
            except (RuntimeError, OSError, asyncio.TimeoutError):
                pass
            log.info("%s: Chromium closed", self.name)
        if self.http:
            await self.http.close()
        for p in [self.chrome, *reversed(self.procs)]:
            await end(p)
        self.procs, self.chrome, self.http, self.ws = [], None, None, None

    async def pump(self, ws):
        async for m in ws:
            if m.type != WSMsgType.TEXT:
                break
            d = json.loads(m.data)
            if "id" in d:
                f = self.replies.pop(d["id"], None)
                if f and not f.done():
                    f.set_result(d)
            elif d.get("sessionId") in self.events:
                self.events[d["sessionId"]].put_nowait(d)

    async def call(self, method, session=None, **args):
        self.n += 1
        i = self.n
        f = self.replies[i] = asyncio.get_running_loop().create_future()
        try:
            await self.ws.send_json({"id": i, "method": method, "params": args, **({"sessionId": session} if session else {})})
            d = await asyncio.wait_for(f, 15)
        finally:
            self.replies.pop(i, None)
        if "error" in d:
            raise RuntimeError(f"{method}: {d['error'].get('message')}")
        return d["result"]

    async def open(self, url, background, watch=True):
        t = (await self.call("Target.createTarget", url="about:blank", background=background))["targetId"]
        s = (await self.call("Target.attachToTarget", targetId=t, flatten=True))["sessionId"]
        if watch:
            self.events[s] = asyncio.Queue()
            await self.call("Network.enable", s)
        await self.call("Page.navigate", s, url=url)
        return t, s

    async def close(self, target, session):
        self.events.pop(session, None)
        try:
            await self.call("Target.closeTarget", targetId=target)
        except (RuntimeError, OSError, asyncio.TimeoutError):
            pass

    # --- what the apps ask

    async def capture(self, q):
        if self.task:
            return {"result": "paused"}
        async with self.lock:
            if self.gone:
                raise RuntimeError("profile removed")
            self.used = time.monotonic()
            await self.start()
            t, s = await self.open(q["url"], True)
            try:
                return await asyncio.wait_for(self.answer(q, s), q["wait"] + 20)
            finally:
                self.used = time.monotonic()
                await self.close(t, s)

    async def answer(self, q, s):
        """The first matching GET reply that isn't a refusal. After a refusal the page gets time to ask again."""
        stop, asked, refused = time.monotonic() + q["wait"], {}, False
        while (left := stop - time.monotonic()) > 0:
            try:
                e = await asyncio.wait_for(self.events[s].get(), left)
            except asyncio.TimeoutError:
                break
            p, m = e["params"], e["method"]
            if m == "Network.requestWillBeSent":
                u, has = p["request"]["url"], params(p["request"]["url"])
                if p["request"]["method"] == "GET" and u.startswith(q["match"]) and all(has.get(k) == [v] for k, v in q["query"].items()):
                    asked[p["requestId"]] = {"params": sorted(has)}
            elif p.get("requestId") in asked:
                a = asked[p["requestId"]]
                if m == "Network.responseReceived":
                    h = {k.lower(): v for k, v in p["response"]["headers"].items()}
                    a["status"] = p["response"]["status"]
                    a["refused"] = a["status"] in q["refused_status"] or any(h.get(k.lower()) == v for k, v in q["refused_header"].items())
                elif m == "Network.loadingFinished" and "status" in a:
                    if a["refused"]:
                        refused = True
                        stop = min(stop, time.monotonic() + 20)
                        continue
                    out = {"result": "ok", "status": a["status"], "params": a["params"], "json": None}
                    if a["status"] == 200:
                        b = await self.call("Network.getResponseBody", s, requestId=p["requestId"])
                        # base64 when the reply is not labelled as text, whatever it holds
                        d = json.loads(base64.b64decode(b["body"]) if b.get("base64Encoded") else b["body"])
                        out["json"] = {k: d.get(k) for k in q["fields"]} if isinstance(d, dict) else None
                    return out
        return {"result": "refused" if refused else "timeout"}

    # --- the screen

    def show(self):
        if not self.task:
            self.task = asyncio.create_task(self.screen())

    async def screen(self):
        vnc = None
        try:
            async with self.lock:                            # wait for a running capture
                if self.gone:
                    return
                await self.start()
                vnc = await spawn("x11vnc", "-display", self.display, "-localhost", "-rfbport", str(self.vncport), "-nopw",
                                  "-forever", "-shared", "-quiet", "-noxdamage")
                await wait_port(self.vncport, "x11vnc", vnc)
                await self.open(self.info.get("url") or "about:blank", False, watch=False)
                self.input = time.monotonic()
                self.vnc = vnc                               # from here on the screen counts as open
                log.info("%s: screen open", self.name)
                while self.running() and vnc.returncode is None and time.monotonic() - self.input < SCREEN_IDLE:
                    await asyncio.sleep(min(1, SCREEN_IDLE / 5))
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("%s: screen failed", self.name)
        finally:
            self.vnc = None
            if vnc and vnc.returncode is None:
                vnc.kill()                                   # nothing to save
                await vnc.wait()
            await self.clear()
            self.used = time.monotonic()
            self.task = None
            log.info("%s: screen closed", self.name)

    async def clear(self):
        """Close whatever pages the user left open."""
        if not self.running():
            return
        try:
            old = [t["targetId"] for t in (await self.call("Target.getTargets"))["targetInfos"] if t["type"] == "page"]
            await self.call("Target.createTarget", url="about:blank")     # without any page Chromium would exit
            for t in old:
                await self.call("Target.closeTarget", targetId=t)
        except (RuntimeError, OSError, asyncio.TimeoutError):
            pass

    async def remove(self):
        self.gone = True
        if self.task:
            self.task.cancel()
        async with self.lock:
            await self.stop()
            await asyncio.to_thread(shutil.rmtree, self.dir, True)
            await asyncio.to_thread(shutil.rmtree, f"/tmp/cache-{self.name}", True)
            self.meta.unlink(missing_ok=True)
            if self.dir.exists():
                raise RuntimeError("could not delete the profile")
        log.info("%s: removed", self.name)


class Profiles(dict):
    def of(self, name, create=False):
        if not NAME.fullmatch(name):
            raise web.HTTPBadRequest(text="bad profile name")
        if name not in self:
            if not create:
                raise web.HTTPNotFound(text="no such profile")
            used = {p.slot for p in self.values()}
            self[name] = Profile(name, next(i for i in range(len(self) + 1) if i not in used))
        return self[name]

    async def tidy(self):
        while True:
            await asyncio.sleep(min(30, IDLE / 3))
            for p in list(self.values()):
                if p.chrome and not p.task and not p.lock.locked() and (time.monotonic() - p.used > IDLE or not p.running()):
                    async with p.lock:
                        await p.stop()


def is_url(u):
    return isinstance(u, str) and u.startswith(("https://", "http://"))


def is_map(d):
    return isinstance(d, dict) and all(isinstance(v, str) for v in d.values())


def is_list(v, t):
    return isinstance(v, list) and all(isinstance(x, t) for x in v)


async def body(q):
    # JSON makes browsers ask first (CORS preflight), so websites, also those open in Chromium itself, can't post.
    if q.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    try:
        d = await q.json()
    except ValueError:
        d = None
    if not isinstance(d, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return d


def api(ps):
    r = web.RouteTableDef()

    def mine(q):
        """The profile, if the caller owns it. An unused one becomes the caller's."""
        key = q.headers.get("X-Profile-Key", "")
        if len(key) < 32:
            raise web.HTTPUnauthorized(text="X-Profile-Key: a random secret of at least 32 characters, kept by the app")
        p, h = ps.of(q.match_info["name"], True), hashlib.sha256(key.encode()).hexdigest()
        if "owner" not in p.info:
            p.save(owner=h)
        elif not hmac.compare_digest(p.info["owner"], h):
            raise web.HTTPForbidden(text="this profile belongs to another app")
        return p

    @r.get("/healthz")
    async def healthz(_):
        return web.json_response({"ok": True})

    @r.get("/profiles/{name}")
    async def status(q):
        return web.json_response(mine(q).status())

    @r.post("/profiles/{name}/capture")
    async def capture(q):
        d = {"query": {}, "fields": [], "refused_header": {}, "refused_status": [], "wait": 40, **await body(q)}
        if not (is_url(d.get("url")) and is_url(d.get("match")) and is_map(d["query"]) and is_map(d["refused_header"])
                and is_list(d["fields"], str) and is_list(d["refused_status"], int) and isinstance(d["wait"], (int, float)) and 0 < d["wait"] <= 120):
            raise web.HTTPBadRequest(text="bad capture request")
        p = mine(q)
        try:
            return web.json_response(await p.capture(d))
        except (RuntimeError, ValueError, OSError, asyncio.TimeoutError) as e:
            log.warning("%s: capture failed: %s", p.name, type(e).__name__)
            return web.json_response({"result": "error"})

    @r.post("/profiles/{name}")
    async def describe(q):
        """Which page the user's screen starts with."""
        d = await body(q)
        if not is_url(d.get("url")):
            raise web.HTTPBadRequest(text="url: an http(s) address")
        p = mine(q)
        p.save(url=d["url"])
        return web.json_response(p.status())

    app = web.Application()
    app.add_routes(r)
    return app


def pages(ps):
    r = web.RouteTableDef()

    @r.get("/")
    async def index(_):
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-store", "Content-Security-Policy":
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"})

    @r.get("/state")
    async def state(_):
        return web.json_response([ps[n].status() for n in sorted(ps)], headers={"Cache-Control": "no-store"})

    @r.post("/state/{name}")
    async def switch(q):
        d, p = await body(q), ps.of(q.match_info["name"])
        if d.get("open") is True:
            p.show()
        elif p.task:
            p.task.cancel()
        return web.json_response({"ok": True})

    @r.delete("/state/{name}")
    async def remove(q):
        p = ps.of(q.match_info["name"])
        await p.remove()
        ps.pop(p.name, None)
        return web.json_response({"ok": True})

    @r.get("/screen/{name}/ws")
    async def ws(q):
        p = ps.of(q.match_info["name"])
        # Browsers send the portal's saved password along with any website's WebSocket, so check who asks.
        if not p.vnc or urlsplit(q.headers.get("Origin", "")).netloc != q.headers.get("Host"):
            raise web.HTTPForbidden()
        reader, writer = await asyncio.open_connection("127.0.0.1", p.vncport)
        w = web.WebSocketResponse(protocols=("binary",), max_msg_size=0)
        await w.prepare(q)

        async def down():
            while data := await reader.read(65536):
                await w.send_bytes(data)
            await w.close()
        task = asyncio.create_task(down())
        try:
            async for m in w:
                if m.type != WSMsgType.BINARY:
                    break
                if m.data[:1] in (b"\x04", b"\x05", b"\xff"):   # key, pointer, extended key; noVNC sends one message at a time
                    p.input = time.monotonic()
                writer.write(m.data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            task.cancel()
            writer.close()
        return w

    novnc = Path(os.path.realpath("/usr/share/novnc"))

    @r.get("/screen/{name}/{file:.+}")
    async def static(q):
        if not ps.of(q.match_info["name"]).vnc:
            return web.Response(status=404, text="This screen is closed. Open it from the browser page or the app that needs it.")
        f = Path(os.path.normpath(novnc / q.match_info["file"]))
        if not f.is_relative_to(novnc) or not f.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(f, headers={"Cache-Control": "no-store", "Content-Security-Policy": "frame-ancestors 'none'"})

    app = web.Application()
    app.add_routes(r)
    return app


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.makedirs(os.environ["HOME"], exist_ok=True)
    os.makedirs("/tmp/.X11-unix", mode=0o1777, exist_ok=True)
    ps = Profiles()
    for d in sorted(ROOT.iterdir()):
        if d.is_dir() and NAME.fullmatch(d.name):
            ps.of(d.name, True)
    for app, port in ((api(ps), 8001), (pages(ps), 8002)):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
    tidy = asyncio.create_task(ps.tidy())
    log.info("ready, %d profile(s)", len(ps))
    done = asyncio.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(s, done.set)
    await done.wait()
    tidy.cancel()
    for p in ps.values():
        if p.task:
            p.task.cancel()
    await asyncio.gather(*(p.stop() for p in ps.values()), return_exceptions=True)
    os._exit(0)


asyncio.run(main())
