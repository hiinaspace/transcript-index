"""Scripted demo of the `tix serve` Gantt viewer, on the invented index made by scrub_index.py.

usage: gantt_demo.py OUT_DIR BASE_URL [CHROME]

Records OUT_DIR (frames and events for camera.py) and OUT_DIR-dumps/ (every API response body and
the page's DOM at several points: the text the viewer could have drawn, for the leak check).
The script knows the dates of the invented data's busy week; adapt WEEK_* when the data changes.
"""
import datetime
import json
import math
import os
import sys
import zoneinfo

from demokit import Rec as _Rec
from playwright.sync_api import sync_playwright


class Rec(_Rec):
    """Rec that rewrites the viewer's owner wording on the fly (the page served is unchanged)."""

    def __enter__(self):
        # same as _Rec.__enter__, with a route installed before the first navigation
        os.makedirs(self.out, exist_ok=False)
        self.pw = sync_playwright().start()
        kw = {"args": ["--no-sandbox", "--headless=new", "--hide-scrollbars"]}
        if self.chrome:
            kw["executable_path"] = self.chrome
        self.browser = self.pw.chromium.launch(**kw)
        self.ctx = self.browser.new_context(viewport={"width": self.w, "height": self.h},
                                            device_scale_factor=self.scale)

        def reword(route):
            resp = route.fetch()
            body = resp.text().replace(" on S", " on user").replace("S message", "user message")
            route.fulfill(response=resp, body=body)

        self.ctx.route("**/app.js", reword)
        self.ctx.route(lambda u: u.rstrip("/").endswith(self.url.split("#")[0].rstrip("/")) or u.endswith("/index.html"), reword)
        self.page = self.ctx.new_page()
        self.page.goto(self.url)
        self.page.wait_for_timeout(self.wait * 1000)
        self.cdp = self.ctx.new_cdp_session(self.page)
        self.cdp.on("Page.screencastFrame", self._frame)
        self.cdp.send("Page.startScreencast", {"format": "jpeg", "quality": self.quality, "everyNthFrame": 1,
                                               "maxWidth": self.w * self.scale, "maxHeight": self.h * self.scale})
        self.page.mouse.move(self.mx, self.my)
        self._log("cursor", x=self.mx, y=self.my)
        self._log("camera", zoom=1, rect=None, cx=None, cy=None)
        return self

out, base = sys.argv[1], sys.argv[2].rstrip("/")
chrome = sys.argv[3] if len(sys.argv) > 3 else None

TZ = zoneinfo.ZoneInfo("America/Denver")


def ep(m, d, h=0, y=2026):
    return datetime.datetime(y, m, d, h, tzinfo=TZ).timestamp()


WEEK_C, WEEK_S = ep(10, 22, 12), 7 * 86400     # the busy week, Mon 19 Oct to Mon 26 Oct
DAY_C, DAY_S = ep(10, 20, 18), 86400
MONTH_C, MONTH_S = ep(10, 29), 35 * 86400
K = 0.0009                                     # zoom per wheel unit as measured here (the viewer's own constant is 0.0018; headless delivers half)

with Rec(out, base + "/#range=all", chrome=chrome, wait=3.5) as r:
    page = r.page
    dumps = out.rstrip("/") + "-dumps"
    os.makedirs(dumps)
    bodies = []

    def on_resp(resp):
        if "/api/" in resp.url:
            try:
                bodies.append(resp.text())
            except Exception:
                pass

    page.on("response", on_resp)
    ndump = [0]

    def dump(tag):
        ndump[0] += 1
        txt = page.inner_text("body") + "\n" + page.content()
        with open(f"{dumps}/{ndump[0]:02d}-{tag}.txt", "w") as f:
            f.write(txt)

    def flush_api():
        with open(f"{dumps}/api.txt", "w") as f:
            f.write("\n".join(bodies))

    def tix():
        return page.evaluate("window.__tix()")

    ov_a, ov_b = page.evaluate("""async () => { const m = await (await fetch('/api/meta')).json();
        const mn = m.min, mx = Math.max(m.max, Date.now() / 1000), pad = Math.max(3600, (mx - mn) * 0.01);
        return [mn - pad, mx + pad]; }""")

    class Box:
        """Bounding box of an element, measured when used (the header can change height)."""
        def __init__(self, sel):
            self.loc = page.locator(sel)

        def __getitem__(self, k):
            return self.loc.bounding_box()[k]

    ovb, headb, bodyb = Box("#ov"), Box("#head"), Box("#c")

    def ovx(t):
        s = tix()
        return ovb["x"] + s["LW"] + (t - ov_a) / (ov_b - ov_a) * s["PW"]

    def mainx(t):
        s = tix()
        return headb["x"] + s["LW"] + (t - s["t0"]) / (s["t1"] - s["t0"]) * s["PW"]

    def zoom_to(c, span, where, dur=1.8):
        """Wheel-zoom so the visible window ends up `span` long and centred on `c`. `where` is 'ov'
        (the overview strip) or 'axis' (the header chart); the cursor sits at the fixed point."""
        s = tix()
        a, b = s["t0"], s["t1"]
        rr = span / (b - a)
        tc = (c - (a + b) * rr / 2) / (1 - rr)
        tc = min(max(tc, a), b)
        if where == "ov":
            x, y = ovx(tc), ovb["y"] + ovb["height"] * 0.42
        else:
            x, y = mainx(tc), headb["y"] + 44
        x = min(max(x, headb["x"] + s["LW"] + 4), headb["x"] + s["LW"] + s["PW"] - 4)
        r.move(x, y)
        r.hold(0.25)
        r.wheel(math.log(rr) / K, steps=max(12, int(dur * 24)), dur=dur)
        r.hold(0.4)
        for _ in range(2):             # trim the overshoot or undershoot, same fixed point
            t = tix()
            err = (t['t1'] - t['t0']) / span
            if 0.93 < err < 1.07:
                break
            r.wheel(math.log(1 / err) / K, steps=8, dur=0.5)
            r.hold(0.3)
        t = tix()
        off = c - (t['t0'] + t['t1']) / 2
        if span < 0.5 * (ov_b - ov_a) and abs(off) > 0.02 * span:   # nudge the window onto the target
            y = headb["y"] + 50
            r.drag(1000, y, 1000 - off / span * t["PW"], y, dur=0.8)
            r.hold(0.5)
        t = tix()

    def room_y(i):
        return bodyb["y"] + 13 + 36 * i

    r.mark("s0")
    # ---- 1. the whole history, rooms and their projects
    r.hold(2.2)
    r.move(ovx(ep(10, 24)), ovb["y"] + 20)
    r.hold(0.9)
    r.focus(rect=(0, 0, 1100, 619))
    r.move(1500, 330, dur=1.1)          # hover a project's bar for its tooltip
    r.hold(1.5)
    r.focus()
    r.move(900, 620, dur=0.7)
    r.wheel(700, steps=28, dur=1.6)     # scroll down through the rooms
    r.hold(0.8)
    r.wheel(-700, steps=28, dur=0.9)
    r.hold(0.5)
    dump("all")
    r.mark("s1")
    # ---- 2. zoom into the busy weeks with the overview strip, then fold the rooms
    r.focus(rect=(200, 30, 1500, 844))
    zoom_to(MONTH_C, MONTH_S, "ov", dur=2.2)
    r.hold(1.6)
    r.focus()
    r.move(60, room_y(0), dur=0.8)
    r.focus(rect=(0, 230, 1100, 619))
    for i in range(8):                   # fold rooms one after the other
        r.click(60, room_y(i), pause=0.3)
    r.hold(1.3)
    dump("rooms-folded")
    for i in reversed(range(8)):         # and open them again, last first so the rest stay put
        r.click(60, room_y(i), pause=0.3)
    r.hold(0.3)
    r.focus()
    r.mark("s2")
    # ---- 3. down to one week: sessions, and one session opened up to its subagents
    r.focus(rect=(200, 30, 1500, 844))
    zoom_to(WEEK_C, WEEK_S, "ov", dur=2.2)
    r.hold(0.9)
    r.focus()
    r.hold(1.2)
    dump("week")
    row_y = bodyb["y"] + 195             # "Add backup rotation schedule" in the second project
    r.click(130, row_y, pause=0.9)
    r.focus(rect=(0, 330, 1100, 619))
    r.hold(1.3)
    dump("expanded")
    r.move(720, row_y + 50, dur=0.9)    # hover a subagent bar
    r.hold(1.4)
    r.move(1400, 140, dur=0.8)
    r.focus()
    r.click(130, row_y, pause=0.6)       # fold it again
    r.hold(0.4)
    r.mark("s3")
    # ---- 4. one day: raw states, then scrub along the time axis
    zoom_to(DAY_C, DAY_S, "axis", dur=1.9)
    r.hold(1.4)
    dump("day")
    r.focus(rect=(300, 240, 1500, 844))
    r.hold(1.4)
    r.focus()
    r.drag(1550, headb["y"] + 50, 760, headb["y"] + 50, dur=1.5)
    r.hold(1.2)
    dump("scrubbed")
    r.mark("s4")
    # ---- 5. back to the week; select a range and sort by activity inside it
    zoom_to(WEEK_C, WEEK_S, "axis", dur=1.7)
    r.hold(1.3)
    sy = bodyb["y"] + 620
    r.drag(mainx(ep(10, 20, 3)), sy, mainx(ep(10, 21, 14)), sy, dur=1.4)
    r.hold(1.2)
    r.move(1650, 800, dur=0.6)
    r.hold(0.4)
    dump("selected")
    r.click_el(page.locator("#selsort"), pause=1.6)
    r.focus(rect=(0, 0, 1100, 619))
    r.hold(2.0)
    r.focus()
    r.click_el(page.locator("#metric button[data-m=agent]"), pause=1.8)
    r.hold(0.8)
    dump("sorted")
    r.click_el(page.locator("#selclear"), pause=0.8)
    r.mark("s5")
    # ---- 6. the overview strip: drag the window along, then zoom all the way out
    s = tix()
    wx0, wx1 = s["win"]
    cx = (wx0 + wx1) / 2 + ovb["x"]
    r.drag(cx, ovb["y"] + 20, cx - 120, ovb["y"] + 20, dur=1.1)
    r.hold(1.2)
    r.drag(cx - 120, ovb["y"] + 20, cx + 95, ovb["y"] + 20, dur=1.3)
    r.hold(1.4)
    zoom_to(MONTH_C, MONTH_S, "ov", dur=1.8)    # out to a few weeks with the wheel
    r.hold(0.8)
    r.click_el(page.locator("#presets button[data-r=all]"), pause=1.8)   # and the whole history
    r.move(1100, 700, dur=0.9)
    r.hold(2.6)
    dump("end")
    r.mark("end")
    flush_api()
