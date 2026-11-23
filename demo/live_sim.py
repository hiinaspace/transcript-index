"""Demo of the live isometric scene in sim mode.  usage: live_sim.py OUT_DIR BASE_URL [CHROME]"""
import sys

from demokit import Rec

out, base = sys.argv[1], sys.argv[2].rstrip("/")
chrome = sys.argv[3] if len(sys.argv) > 3 else None

with Rec(out, base + "/iso#rooms", chrome=chrome, wait=3) as r:
    r.hold(5)
    r.move(560, 400)
    r.wheel(-520, steps=30, dur=1.4)          # page zoom into the control room
    r.hold(4)
    r.drag(1300, 800, 900, 520, dur=1.4)      # pan down the cables
    r.hold(3)
    r.press("0")                              # fit
    r.hold(2.5)
    r.move(912, 800)
    r.focus(zoom=1.9)                         # camera look at the machine room
    r.hold(6)
    r.focus()
    r.hold(1.2)
    r.click_el(r.page.get_by_text("machines", exact=True).first)
    r.hold(5)
    r.move(700, 650)
    r.wheel(-460, steps=28, dur=1.3)
    r.hold(4.5)
    r.press("0")
    r.hold(2)
    r.click_el(r.page.get_by_text("rooms", exact=True).first)
    r.hold(4)
