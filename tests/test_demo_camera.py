"""Pure parts of the demo recorder and renderer; no Playwright, PIL or ffmpeg needed."""

import importlib.util
import math
import sys
from pathlib import Path

import pytest

DEMO = Path(__file__).resolve().parent.parent / "demo"
sys.path.insert(0, str(DEMO))


def load(name):
    spec = importlib.util.spec_from_file_location(name, DEMO / f"{name}.py")
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


camera, demokit = load("camera"), load("demokit")


@pytest.mark.parametrize(
    "spec", ["a:b:0", "a:b:-2", "a:b:nan", "a:b:inf", "a:b:x", "a:b", "a:b:0.001"]
)
def test_speed_rejects_rates_that_cannot_advance(spec):
    with pytest.raises(SystemExit):
        camera.parse_speed(spec)


def test_speed_accepts_a_positive_rate():
    assert camera.parse_speed("a:b:6") == ("a", "b", 6.0)
    assert camera.parse_speed("a:b:0.5")[2] == 0.5


def test_recording_span_includes_the_stop_time():
    assert camera.rec_span({"frames": [10.0, 12.0], "stop": 15.0}) == (10.0, 15.0)
    assert camera.rec_span({"frames": [10.0, 12.0]}) == (10.0, 12.0)  # old recordings
    assert camera.rec_span({"frames": [10.0], "stop": 13.0}) == (
        10.0,
        13.0,
    )  # one frame, still has a length
    assert camera.rec_span({"frames": [10.0, 12.0], "stop": 11.0}) == (10.0, 12.0)
    with pytest.raises(SystemExit):
        camera.rec_span({"frames": []})


def test_timeline_covers_a_one_frame_recording():
    t0, t1 = camera.rec_span({"frames": [10.0], "stop": 13.0})
    segs = camera.timeline({}, t0, t1, [], [])
    assert segs and segs[0][:3] == (10.0, 13.0, 1.0)


def test_y_is_scaled_by_its_own_axis():
    # a 4:3 page (1600x1200) viewed whole: its centre must land at the centre of the 16:9 output
    x, y = camera.to_out(800, 600, 0, 0, 1600, 1200)
    assert (x, y) == (camera.OUT_W / 2, camera.OUT_H / 2)
    x, y = camera.to_out(1600, 1200, 0, 0, 1600, 1200)
    assert math.isclose(y, camera.OUT_H) and math.isclose(x, camera.OUT_W)


def test_frame_dir_gets_a_cachedir_tag(tmp_path):
    d = tmp_path / "rec"
    demokit.make_frame_dir(str(d))
    assert (
        (d / "CACHEDIR.TAG").read_text().startswith("Signature: 8a477f597d28d172789f06886806bc55")
    )
    with pytest.raises(FileExistsError):
        demokit.make_frame_dir(str(d))
