"""Scripted screen demos: drive a page with Playwright, record frames and an event log.

Run with:  uv run --with playwright python your_script.py OUT_DIR
The browser is headless; the cursor, click ripples and the zooming camera are drawn afterwards by
camera.py from the event log, so the recording itself is a plain full-page capture at 2x.

    from demokit import Rec
    with Rec(out, "http://127.0.0.1:8770/", chrome="/usr/bin/google-chrome") as r:
        r.hold(2)
        r.focus(zoom=1.7)               # camera zooms in and follows the cursor
        r.click(400, 300)
        r.focus(rect=(0, 0, 960, 540))  # or frame an explicit CSS-pixel rect
        r.focus()                       # back to the whole page
"""

import base64
import json
import math
import os
import time

CACHEDIR_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n# Bulk frames; regenerable, not worth backing up.\n"


def make_frame_dir(path):
    """Create the (new) frame directory with a CACHEDIR.TAG so backups skip the bulk JPEGs."""
    os.makedirs(path, exist_ok=False)
    with open(os.path.join(path, "CACHEDIR.TAG"), "w") as f:
        f.write(CACHEDIR_TAG)


class Rec:
    def __init__(self, out, url, w=1920, h=1080, scale=2, chrome=None, quality=90, wait=2.0):
        self.out, self.url, self.w, self.h, self.scale = out, url, w, h, scale
        self.chrome, self.quality, self.wait = chrome, quality, wait
        self.events, self.frames = [], []
        self.mx, self.my = w / 2, h / 2

    def _setup_context(self):
        """Hook: runs on the new browser context before the page exists (routes go here)."""

    def _setup_page(self):
        """Hook: runs on the new page before the first navigation (listeners go here)."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright  # lazy: the pure helpers import without it

        make_frame_dir(self.out)
        self.pw = sync_playwright().start()
        kw = {"args": ["--no-sandbox", "--headless=new", "--hide-scrollbars"]}
        if self.chrome:
            kw["executable_path"] = self.chrome
        self.browser = self.pw.chromium.launch(**kw)
        self.ctx = self.browser.new_context(
            viewport={"width": self.w, "height": self.h}, device_scale_factor=self.scale
        )
        self._setup_context()
        self.page = self.ctx.new_page()
        self._setup_page()
        self.page.goto(self.url)
        self.page.wait_for_timeout(self.wait * 1000)
        self.cdp = self.ctx.new_cdp_session(self.page)
        self.cdp.on("Page.screencastFrame", self._frame)
        self.cdp.send(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": self.quality,
                "everyNthFrame": 1,
                "maxWidth": self.w * self.scale,
                "maxHeight": self.h * self.scale,
            },
        )
        self.page.mouse.move(self.mx, self.my)
        self._log("cursor", x=self.mx, y=self.my)
        self._log("camera", zoom=1, rect=None, cx=None, cy=None)
        return self

    def __exit__(self, *exc):
        self.stop_t = time.time()  # the recording ends here, whether or not the page repainted
        try:
            self.cdp.send("Page.stopScreencast")
            self.page.wait_for_timeout(300)
        finally:
            with open(os.path.join(self.out, "events.json"), "w") as f:
                json.dump(
                    {
                        "w": self.w,
                        "h": self.h,
                        "scale": self.scale,
                        "frames": self.frames,
                        "stop": self.stop_t,
                        "events": self.events,
                    },
                    f,
                )
            self.ctx.close()
            self.browser.close()
            self.pw.stop()
        span = self.frames[-1] - self.frames[0] if len(self.frames) > 1 else 0
        print(
            f"frames {len(self.frames)} span {span:.1f}s fps {len(self.frames) / span if span else 0:.1f}"
        )

    def _frame(self, ev):
        n = len(self.frames)
        with open(os.path.join(self.out, "f%06d.jpg" % n), "wb") as f:  # noqa: UP031
            f.write(base64.b64decode(ev["data"]))
        self.frames.append(ev["metadata"]["timestamp"])
        self.cdp.send("Page.screencastFrameAck", {"sessionId": ev["sessionId"]})

    def _log(self, kind, **kw):
        self.events.append({"t": time.time(), "kind": kind, **kw})

    # ---- time
    def hold(self, sec):
        self.page.wait_for_timeout(sec * 1000)

    def mark(self, name):
        """A named point in time, for cutting the recording afterwards."""
        self._log("mark", name=name)

    # ---- camera
    def focus(self, zoom=1.0, rect=None, at=None):
        """rect=(x, y, w, h) in CSS px frames that area; zoom>1 follows the cursor (or stays on `at`)."""
        if rect:
            x, y, w, h = rect
            zoom = min(self.w / w, self.h / h)
            at = (x + w / 2, y + h / 2)
        self._log("camera", zoom=zoom, cx=at[0] if at else None, cy=at[1] if at else None)

    # ---- mouse
    def move(self, x, y, dur=None):
        x0, y0 = self.mx, self.my
        d = math.hypot(x - x0, y - y0)
        if dur is None:
            dur = min(1.1, 0.25 + d / 1800)
        n = max(2, int(dur * 60))
        # a slight arc, minimum-jerk timing
        nx, ny = -(y - y0), (x - x0)
        bow = 0.06 if d > 200 else 0
        t0 = time.time()
        for i in range(1, n + 1):
            s = i / n
            e = 10 * s**3 - 15 * s**4 + 6 * s**5
            px = x0 + (x - x0) * e + nx * bow * math.sin(math.pi * e)
            py = y0 + (y - y0) * e + ny * bow * math.sin(math.pi * e)
            self.page.mouse.move(px, py)
            self._log("cursor", x=px, y=py)
            rest = t0 + dur * s - time.time()
            if rest > 0:
                self.page.wait_for_timeout(rest * 1000)
        self.mx, self.my = x, y

    def click(self, x=None, y=None, button="left", count=1, pause=0.25):
        if x is not None:
            self.move(x, y)
        self.hold(0.12)
        self._log("click", x=self.mx, y=self.my)
        self.page.mouse.click(self.mx, self.my, button=button, click_count=count)
        self.hold(pause)

    def center(self, locator):
        """Centre of an element (any frame) in page CSS px."""
        b = locator.bounding_box()
        return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

    def click_el(self, locator, **kw):
        self.click(*self.center(locator), **kw)

    def drag(self, x0, y0, x1, y1, dur=1.0):
        self.move(x0, y0)
        self.hold(0.1)
        self.page.mouse.down()
        self._log("down", x=x0, y=y0)
        self.move(x1, y1, dur)
        self.page.mouse.up()
        self._log("up", x=x1, y=y1)

    def wheel(self, dy, steps=20, dur=0.9, dx=0):
        """Scroll or zoom at the current cursor position, spread over `dur` seconds."""
        for _ in range(steps):
            self.page.mouse.wheel(dx / steps, dy / steps)
            self.page.wait_for_timeout(dur * 1000 / steps)

    # ---- keyboard
    def type(self, text, cps=14):
        self._log("typing", on=True)
        self.page.keyboard.type(text, delay=1000 / cps)
        self._log("typing", on=False)

    def press(self, key, pause=0.3):
        self._log("key", key=key)
        self.page.keyboard.press(key)
        self.hold(pause)
