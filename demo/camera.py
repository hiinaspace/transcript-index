"""Turn a demokit recording into a finished clip: smooth zooming camera, drawn cursor, click ripples.

    uv run --with pillow python camera.py REC_DIR OUT.mp4 [--fps 30] [--cut A:B ...] [--speed A:B:X ...]

--cut A:B     keep only the span between marks A and B (repeatable; spans are joined with a
              short crossfade). Mark names come from Rec.mark(); "start" and "end" always exist.
--speed A:B:X play the span between marks A and B at X times speed (for waits on a slow model).
Output is 1920x1080 H.264 without audio; ffmpeg must be on PATH.
"""

import argparse
import bisect
import json
import math
import os
import subprocess

OUT_W, OUT_H = 1920, 1080
TAU_CAM, TAU_ZOOM = 0.38, 0.45  # seconds; camera position and zoom ease towards their targets
ARROW = [(0, 0), (0, 17), (4.2, 13.2), (7.2, 20), (10, 18.8), (7, 12.2), (12.5, 12.2)]


def interp(track, t):
    """Linear interpolation over [(t, x, y)]; clamps at the ends."""
    i = bisect.bisect_right(track, (t, math.inf, math.inf))
    if i == 0:
        return track[0][1:]
    if i >= len(track):
        return track[-1][1:]
    (t0, x0, y0), (t1, x1, y1) = track[i - 1], track[i]
    s = (t - t0) / (t1 - t0) if t1 > t0 else 1
    return x0 + (x1 - x0) * s, y0 + (y1 - y0) * s


MIN_RATE = 0.01


def parse_speed(spec):
    """'A:B:X' -> (A, B, X) with X a finite rate in [MIN_RATE, inf); anything else is an error."""
    parts = spec.split(":")
    if len(parts) != 3:
        raise SystemExit(f"--speed wants A:B:X, got {spec!r}")
    try:
        x = float(parts[2])
    except ValueError:
        raise SystemExit(f"--speed rate is not a number: {spec!r}") from None
    if not math.isfinite(x) or x < MIN_RATE:
        raise SystemExit(f"--speed rate must be a finite number >= {MIN_RATE}: {spec!r}")
    return parts[0], parts[1], x


def rec_span(meta):
    """(first, last) source times of a recording: the last is the stop time when it is later than the
    last frame (a static page sends no frames), and a one-frame recording still has a span."""
    ft = meta["frames"]
    if not ft:
        raise SystemExit("recording has no frames")
    return ft[0], max(ft[-1], meta.get("stop", ft[-1]))


def to_out(x, y, x0, y0, vw, vh):
    """CSS px in the page -> output px for the view window (x0, y0, vw, vh); each axis scaled on its own."""
    return (x - x0) * OUT_W / vw, (y - y0) * OUT_H / vh


def timeline(marks, t_first, t_last, cuts, speeds):
    """List of (src_t0, src_t1, rate) segments in output order."""
    marks = {"start": t_first, "end": t_last, **marks}
    spans = [(marks[a], marks[b]) for a, b in cuts] or [(t_first, t_last)]
    fast = sorted((marks[a], marks[b], float(x)) for a, b, x in speeds)
    out = []
    for s0, s1 in spans:
        pts = sorted({s0, s1, *[p for a, b, _ in fast for p in (a, b) if s0 < p < s1]})
        for a, b in zip(pts, pts[1:]):  # noqa: B905
            rate = next((x for f0, f1, x in fast if f0 <= a and b <= f1), 1.0)
            out.append((a, b, rate, a == s0 and (s0, s1) != spans[0]))
    return out


def main():
    from PIL import Image, ImageDraw

    ap = argparse.ArgumentParser()
    ap.add_argument("rec")
    ap.add_argument("out")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--cut", action="append", default=[])
    ap.add_argument("--speed", action="append", default=[])
    ap.add_argument("--crf", type=int, default=14)
    a = ap.parse_args()
    if a.fps < 1:
        raise SystemExit("--fps must be a positive integer")
    speeds = [parse_speed(x) for x in a.speed]
    meta = json.load(open(os.path.join(a.rec, "events.json")))  # noqa: SIM115
    W, H, S, ft = meta["w"], meta["h"], meta["scale"], meta["frames"]  # noqa: F841
    ev = meta["events"]
    cursor = [(e["t"], e["x"], e["y"]) for e in ev if e["kind"] == "cursor"]
    clicks = [(e["t"], e["x"], e["y"]) for e in ev if e["kind"] == "click"]
    cams = [(e["t"], e) for e in ev if e["kind"] == "camera"]
    marks = {e["name"]: e["t"] for e in ev if e["kind"] == "mark"}
    t_first, t_last = rec_span(meta)
    segs = timeline(marks, t_first, t_last, [c.split(":") for c in a.cut], speeds)

    ff = subprocess.Popen(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{OUT_W}x{OUT_H}",
            "-r",
            str(a.fps),
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            str(a.crf),
            "-preset",
            "medium",
            "-pix_fmt",
            "yuv420p",
            a.out,
        ],
        stdin=subprocess.PIPE,
    )
    cx, cy, z = W / 2, H / 2, 1.0
    dt = 1 / a.fps
    cache = (None, None)
    prev_out = None
    n_out = 0
    for s0, s1, rate, joined in segs:
        t = s0
        fade = int(0.3 * a.fps) if joined and prev_out is not None else 0
        fade_from, k = prev_out, 0
        while t < s1:
            cam = cams[max(0, bisect.bisect_right(cams, t, key=lambda c: c[0]) - 1)][1]
            mx, my = interp(cursor, t)
            tz = cam["zoom"]
            tx, ty = (cam["cx"], cam["cy"]) if cam.get("cx") is not None else (mx, my)
            if tz <= 1.001:
                tx, ty = W / 2, H / 2
            step = dt * rate
            z += (tz - z) * (1 - math.exp(-step / TAU_ZOOM))
            cx += (tx - cx) * (1 - math.exp(-step / TAU_CAM))
            cy += (ty - cy) * (1 - math.exp(-step / TAU_CAM))
            vw, vh = W / z, H / z
            x0 = min(max(cx - vw / 2, 0), W - vw)
            y0 = min(max(cy - vh / 2, 0), H - vh)
            i = max(0, bisect.bisect_right(ft, t) - 1)
            if cache[0] != i:
                cache = (i, Image.open(os.path.join(a.rec, "f%06d.jpg" % i)).convert("RGB"))  # noqa: UP031
            src = cache[1]
            sx, sy = src.width / W, src.height / H
            img = src.resize(
                (OUT_W, OUT_H),
                Image.LANCZOS,
                box=(x0 * sx, y0 * sy, (x0 + vw) * sx, (y0 + vh) * sy),
            )
            d = ImageDraw.Draw(img, "RGBA")
            k_px = OUT_W / vw  # output px per CSS px
            for ct, qx, qy in clicks:
                age = t - ct
                if 0 <= age < 0.45:
                    r = (8 + 26 * age / 0.45) * max(1.0, k_px * 0.8)
                    al = int(200 * (1 - age / 0.45))
                    px, py = to_out(qx, qy, x0, y0, vw, vh)
                    d.ellipse(
                        (px - r, py - r, px + r, py + r), outline=(255, 214, 102, al), width=4
                    )
            cs = 1.5 * max(1.0, min(k_px, 1.6))
            px, py = to_out(mx, my, x0, y0, vw, vh)
            pts = [(px + ax * cs, py + ay * cs) for ax, ay in ARROW]
            d.polygon([(p[0] + 1.5, p[1] + 2.5) for p in pts], fill=(0, 0, 0, 90))
            d.polygon(pts, fill=(255, 255, 255, 255), outline=(20, 20, 24, 255))
            d.line(pts + [pts[0]], fill=(20, 20, 24, 255), width=2)
            if fade and k < fade:
                img = Image.blend(fade_from, img, (k + 1) / (fade + 1))
            try:
                ff.stdin.write(img.tobytes())
            except BrokenPipeError:
                raise SystemExit(
                    f"ffmpeg stopped reading frames (exit {ff.wait()}); see its message above"
                ) from None
            prev_out = img
            n_out += 1
            k += 1
            t += step
    try:  # noqa: SIM105
        ff.stdin.close()
    except BrokenPipeError:
        pass
    if ff.wait() != 0:
        raise SystemExit(f"ffmpeg failed (exit {ff.returncode}); {a.out} is not a usable clip")
    print(f"wrote {a.out}: {n_out} frames, {n_out / a.fps:.1f}s")


if __name__ == "__main__":
    main()
