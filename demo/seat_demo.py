"""Demo: Codex (left, web terminal) driven by a local model through the tix seat (right).

usage: seat_demo.py OUT_DIR WRAP_URL [CHROME]
  WRAP_URL   a page with two iframes: #t the web terminal (starts Codex in tmux session `demo` on
             socket `demo`), #s the seat page. The seat must be running in free mode with the
             model upstream and a clean state; the toy project must be reset.
Waits poll the seat's /api/turns and the tmux pane, never fixed sleeps. Marks bracket the model
waits so camera.py can compress them:  --speed wait_a0:wait_a1:6 ...
"""
import json
import re
import subprocess
import sys
import time
import urllib.request

from demokit import Rec

out, wrap = sys.argv[1], sys.argv[2]
chrome = sys.argv[3] if len(sys.argv) > 3 else None
SEAT = "http://127.0.0.1:8791"
TERM = (430, 640)               # a blank spot in the terminal pane, for focusing it
SEAT_TOP = (864, 0, 1056, 594)  # camera rects, CSS px
SEAT_BOT = (864, 596, 1056, 484)
SEAT_STRIP = (864, 0, 1056, 70)


def api(path, data=None):
    req = urllib.request.Request(SEAT + path, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"content-type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=10))


def turns():
    return api("/api/turns")["turns"]


def until(fn, timeout, what):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        r.hold(0.4)  # not time.sleep: keeps Playwright's loop running so screencast frames are acked
    raise TimeoutError(what)


def pane():
    return subprocess.run(["tmux", "-L", "demo", "capture-pane", "-p", "-t", "demo"],
                          capture_output=True, text=True).stdout


def main_turns():
    return [t for t in turns() if t["role"] == "main"]


def held():
    return next((t for t in main_turns() if t["phase"] in ("reply_hold", "request_hold")), None)


with Rec(out, wrap, chrome=chrome, wait=2) as r:
    page = r.page
    seat = page.frame_locator("#s")
    brk = seat.locator("select").nth(1)

    def say(text):
        r.click(*TERM, pause=0.4)
        r.type(text, cps=20)
        r.hold(0.4)
        r.press("Enter", pause=0.2)

    def pick(value):
        r.click_el(brk)
        brk.select_option(value)
        r.hold(0.5)

    until(lambda: "Ask Codex to do anything" in pane(), 60, "codex prompt")
    r.hold(2.5)

    # (a) plain reply, no breaks
    say("Without running any commands: in one sentence, what can you do for me here?")
    r.mark("wait_a0")
    r.focus(rect=SEAT_TOP)
    until(lambda: any(t["phase"] == "done" for t in main_turns()), 90, "reply a")
    r.hold(0.5)
    r.mark("wait_a1")
    r.focus()
    r.hold(3.5)
    r.focus(rect=SEAT_TOP)
    r.hold(1.0)
    r.click_el(seat.get_by_text("System prompt").first)    # what Codex really sent: 28k chars of it
    r.hold(1.5)
    r.move(1390, 420)
    r.wheel(700, steps=30, dur=2.0)
    r.hold(1.5)
    r.wheel(-700, steps=20, dur=1.0)
    r.click_el(seat.get_by_text("System prompt").first)
    tools = seat.get_by_text(re.compile(r"^Tools \(\d+\)"))     # and the tools it offered the model
    r.click_el(tools.first)
    r.hold(3.0)
    r.click_el(tools.first)
    r.focus()
    r.hold(0.8)

    # (b) stop on tool calls, edit the first held call, step the second, then let it run
    pick("tool")
    say("Find out why the tide tests fail, fix it, and run the tests.")
    r.mark("wait_b0")
    h1 = until(held, 90, "first tool hold")
    r.mark("wait_b1")
    r.focus(rect=SEAT_BOT)
    r.hold(3.0)
    r.click_el(seat.get_by_text("Reasoning").first)   # the model's own notes on the call
    r.hold(3.0)
    r.click_el(seat.get_by_text("Reasoning").first)
    ta = seat.locator("textarea").nth(1)
    r.click_el(ta)
    r.press("Control+a", pause=0.2)
    r.type('{"cmd":"cat tides.py tests/test_tides.py"}', cps=26)
    r.hold(1.0)
    r.click_el(seat.get_by_role("button", name="Release edited"))
    r.focus()
    r.hold(3.0)
    r.mark("wait_b2")
    until(lambda: (held() or {}).get("id", h1["id"]) != h1["id"], 90, "second hold")
    r.mark("wait_b3")
    r.focus(rect=SEAT_BOT)
    r.hold(2.5)
    pick("free")      # first, so a third call that arrives meanwhile is not held; then release the held one
    r.click_el(seat.get_by_role("button", name="Release unchanged"))
    r.focus()
    r.mark("wait_b4")
    until(lambda: "Worked for" in pane().split("Find out why")[-1], 180, "codex finished")
    r.hold(0.5)
    r.mark("wait_b5")
    r.focus()
    r.hold(4.0)

    # (c) answer one turn by hand
    r.focus()
    pick("all")
    say("Which function had the bug? One short sentence.")
    r.mark("wait_c0")
    until(lambda: (held() or {}).get("phase") == "request_hold", 60, "request hold")
    r.mark("wait_c1")
    r.focus(rect=SEAT_BOT)
    r.hold(1.5)
    r.click_el(seat.get_by_role("button", name="Answer myself"))
    r.hold(0.6)
    r.click_el(seat.locator("#txt"))
    r.type("next_high in tides.py. I am a person, typing this reply by hand.", cps=22)
    r.hold(0.8)
    r.click_el(seat.get_by_role("button", name="Send", exact=True))
    r.focus()
    r.hold(3.5)

    # (d) the thread and the turn strip
    r.focus(rect=SEAT_STRIP)
    r.move(1300, 35)
    r.hold(2.5)
    r.click_el(seat.get_by_text("side call: thread title").first)
    r.hold(3.0)
    r.click_el(seat.locator("ol button").first)
    r.hold(3.0)
    r.focus()
    r.hold(2.0)
