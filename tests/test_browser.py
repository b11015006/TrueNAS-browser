"""Runs inside the image: the real app and Chromium against a small fake site."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

from aiohttp import ClientSession, WSServerHandshakeError, web

API, WEB, SITE = "http://127.0.0.1:8001/profiles", "http://127.0.0.1:8002", "http://127.0.0.1:9000"
ROOT = tempfile.mkdtemp()
ENV = {**os.environ, "PROFILES_DIR": ROOT, "IDLE": "6", "SCREEN_IDLE": "4"}


def ok(what, cond):
    if not cond: sys.exit(f"FAIL {what}")
    print(f"ok   {what}", flush=True)


async def site():
    """/page/<kind> asks /api?id=<kind>, once more with a pass if refused; the API sets and reports a cookie."""
    async def page(q):
        k = q.match_info["kind"]; user = "&user=1" if k == "user" else ""
        js = f"const f=h=>fetch('/api?id={k}{user}&empty=',{{headers:h}});f({{}}).then(r=>{{if(r.headers.get('x-check')&&'{k}'=='retry')f({{'x-pass':'1'}})}})"
        r = web.Response(text=f"<!DOCTYPE html><script>{js}</script>", content_type="text/html")
        if k == "login": r.set_cookie("session", "secret", max_age=9999)
        return r
    async def api(q):
        k, refused = q.query["id"], q.query["id"] in ("retry", "refused") and "x-pass" not in q.headers
        return web.Response(status=500 if k == "broken" else 200, body=json.dumps({"state": "off" if refused else "on", "cookie": "session" in q.cookies, "private": "x"}).encode(),
                            headers={"x-check": "required"} if refused else {})
    a = web.Application(); a.router.add_get("/page/{kind}", page); a.router.add_get("/api", api)
    r = web.AppRunner(a); await r.setup(); await web.TCPSite(r, "127.0.0.1", 9000).start()


async def main():
    await site()
    os.mkdir(ROOT + "/one"); os.symlink("other-host-1", ROOT + "/one/SingletonLock")      # as left by a replaced container
    app = subprocess.Popen([sys.executable, "/app/browser.py"], env=ENV)
    async with ClientSession() as h:
        def key(u): return {"X-Profile-Key": u.split("/profiles/")[1].split("/")[0] * 40} if "/profiles/" in u else {}
        async def get(u, **k):
            async with h.get(u, headers=key(u) | k) as r: return r.status, await r.text()
        async def post(u, d, **kw):
            kw["headers"] = key(u) | kw.get("headers", {})
            async with h.post(u, **({"json": d} | kw)) as r: return r.status, await r.text()
        async def cap(name, kind, **kw):
            d = {"url": f"{SITE}/page/{kind}", "match": SITE + "/api?", "query": {"id": kind}, "fields": ["state", "cookie", "none"], "refused_header": {"X-Check": "required"}, "wait": 5, **kw}
            return json.loads((await post(f"{API}/{name}/capture", d))[1])
        async def st(name): return json.loads((await get(f"{API}/{name}"))[1])
        async def until(what, f, t=20):
            stop = time.time() + t
            while time.time() < stop:
                try:
                    if await f(): return ok(what, True)
                except OSError: pass
                await asyncio.sleep(.2)
            ok(what, False)
        try:
            async def up(): return (await get("http://127.0.0.1:8001/healthz"))[0] == 200
            await until("up", up)
            ok("no Chromium before it is needed", not (await st("one"))["running"])
            a, b = await asyncio.gather(cap("one", "login"), cap("two", "user"))
            ok("starts despite a stale profile lock", a["result"] == "ok" and a["status"] == 200)
            ok("only the asked fields", set(a["json"]) == {"state", "cookie", "none"} and a["json"]["state"] == "on")
            ok("tells which parameters were sent, without values", a["params"] == ["id"] and b["params"] == ["id", "user"])
            ok("login kept in its own profile", (await cap("one", "x"))["json"]["cookie"] and not (await cap("two", "x"))["json"]["cookie"])
            ok("refused first, then passed", (await cap("one", "retry"))["json"]["state"] == "on")
            r, t, e = await asyncio.gather(cap("one", "refused"), cap("two", "x", match=SITE + "/never"), cap("three", "broken"))
            ok("refused is said so", r == {"result": "refused"}); ok("no answer is a timeout", t == {"result": "timeout"})
            ok("HTTP errors passed on", e["result"] == "ok" and e["status"] == 500 and e["json"] is None)
            ok("bad requests refused", (await post(API + "/one/capture", {"url": "file:///etc/passwd", "match": SITE}))[0] == 400 and (await get(API + "/..%2Fx"))[0] in (400, 404))
            ok("another app can't use the profile", (await get(API + "/one", **{"X-Profile-Key": "z" * 40}))[0] == 403 and (await get(API + "/one", **{"X-Profile-Key": ""}))[0] == 401)
            ok("website-style post refused", (await post(API + "/one", None, json=None, data='{"open":true}', headers={"Content-Type": "text/plain"}))[0] == 415)

            V = WEB + "/screen/one/"
            ok("screen closed by default", (await get(V + "vnc.html"))[0] == 404)
            await post(API + "/one", {"url": SITE + "/page/login"})
            await post(WEB + "/state/one", {"open": True})
            async def is_open(): return (await st("one"))["screen"] and (await get(V + "vnc.html"))[0] == 200
            await until("screen opens", is_open)
            ok("captures pause, others go on", (await cap("one", "x")) == {"result": "paused"} and (await cap("two", "x"))["result"] == "ok")
            ok("only this app's screen", (await get(WEB + "/screen/two/vnc.html"))[0] == 404 and (await get(V + "..%2f..%2f..%2fetc/passwd"))[0] == 404)
            try: await h.ws_connect(V + "ws", headers={"Origin": "https://evil.example"}); ok("other site's websocket refused", False)
            except WSServerHandshakeError as x: ok("other site's websocket refused", x.status == 403)
            async with h.ws_connect(V + "ws", headers={"Origin": WEB}, protocols=("binary",)) as w:
                ok("screen works", (await w.receive(timeout=5)).data.startswith(b"RFB "))
            await post(WEB + "/state/one", {"open": False})
            async def closed(): return not (await st("one"))["opening"]
            await until("closed from the page", closed)
            await post(WEB + "/state/one", {"open": True}); await until("opens again", is_open)
            async with h.ws_connect(V + "ws", headers={"Origin": WEB}, protocols=("binary",)) as w:
                for d in (b"RFB 003.008\n", b"\x01", b"\x01"): await w.receive(timeout=5); await w.send_bytes(d)
                for i in range(6): await w.send_bytes(b"\x05\x00\x00\x10\x00" + bytes([i])); await asyncio.sleep(1)
                ok("input keeps it open", await is_open())
                async def quiet():
                    if await closed(): return True
                    await w.send_bytes(b"\x03\x01" + bytes(8))                          # what noVNC sends all the time by itself
                await until("closes without input, though connected", quiet, 9)
            async with h.get("http://127.0.0.1:9222/json/list") as r:
                ok("no pages left open", [t["url"] for t in await r.json() if t["type"] == "page"] == ["about:blank"])

            async def idle(): return not any([(await st(n))["running"] for n in ("one", "two", "three")])
            await until("Chromium closed when idle", idle, 25)
            ok("starts again with the login", (await cap("one", "x"))["json"]["cookie"])
            ok("page lists the profiles", [p["name"] for p in json.loads((await get(WEB + "/state"))[1])] == ["one", "three", "two"] and "Browser" in (await get(WEB + "/"))[1])
            async with h.delete(WEB + "/state/one") as r: ok("removed", r.status == 200)
            ok("profile deleted, others kept", sorted(os.listdir(ROOT)) == ["three", "three.json", "two", "two.json"])
            ok("the app starts over without the login", (await cap("one", "x"))["json"]["cookie"] is False and (await cap("two", "x"))["result"] == "ok")
            app.send_signal(signal.SIGTERM)
            ok("clean shutdown", await asyncio.to_thread(app.wait, 25) == 0)
            print("ALL PASSED")
        finally:
            app.kill()


asyncio.run(main())
