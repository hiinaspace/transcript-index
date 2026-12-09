import random

from tix import gantt

H = 3600.0


def thr(sid, ivs, root=None, parent=None, kind="interactive", project="p", title="t"):
    return {
        "sid": sid,
        "parent": parent,
        "root": root or sid,
        "kind": kind,
        "service": "claude",
        "project": project,
        "title": title,
        "t0": min(i[0] for i in ivs),
        "t1": max(i[1] for i in ivs),
        "intervals": [[a, b, st, ""] for a, b, st in ivs],
    }


def test_hours_union_vs_sum():
    a = thr("a", [(0, 100, "inference"), (100, 160, "wait_s")])
    b = thr("b", [(50, 150, "tool"), (150, 200, "wait_background")])
    wall, agent = gantt.hours([a, b])
    assert wall == 200  # union of [0,100] [50,150] [150,200]
    assert agent == 100 + 100 + 50


def test_inactive_states_never_count():
    t = thr(
        "a",
        [(0, 10, "wait_s"), (10, 20, "subagent"), (20, 30, "wait_other"), (30, 40, "harness")],
    )
    assert gantt.hours([t]) == (0, 0)


def test_stack_bins_match_agent_hours():
    a = thr("a", [(0, 450, "inference"), (450, 1000, "wait_s")])
    b = thr("b", [(100, 700, "tool"), (700, 3000, "wait_s")])
    bins = gantt.stack_bins([a, b], 0, 3600, 1800, bin_s=300)
    active = sum(sum(bins[k]) for k in ("inference", "tool", "wait_background")) * 300
    assert abs(active - gantt.hours([a, b])[1]) < 1
    assert abs(sum(bins["park"]) * 300 - 2300) < 1  # b's long wait only
    assert abs(sum(bins["wait_s"]) * 300 - 550) < 1  # a's short wait
    assert bins["inference"][0] == 1.0


def test_axis_breaks_only_where_idle():
    ths = [
        thr("a", [(0, 1 * H, "inference"), (1.5 * H, 2 * H, "tool")]),
        thr("b", [(10 * H, 11 * H, "inference")]),
        thr("c", [(30 * H, 31 * H, "wait_background"), (31 * H, 40 * H, "wait_s")]),
    ]
    segs = gantt.compress_segments(ths, 0, 50 * H)
    assert len(segs) == 3  # the 1.5h gap stays, the long ones break
    for (_, b0), (a1, _) in zip(segs, segs[1:], strict=False):
        assert a1 - b0 >= gantt.BREAK_S - 2 * gantt.BREAK_PAD_S
        for t in ths:
            for a, b in gantt.active_intervals(t):
                assert b <= b0 or a >= a1  # nothing active inside a break


def test_axis_break_threshold_is_exact():
    a = thr("a", [(0, 100, "inference"), (100 + gantt.BREAK_S - 1, 5e4, "inference")])
    assert len(gantt.compress_segments([a], 0, 6e4)) == 1
    b = thr("b", [(0, 100, "inference"), (100 + gantt.BREAK_S, 5e4, "inference")])
    assert len(gantt.compress_segments([b], 0, 6e4)) == 2


def test_axis_map_monotone_and_continuous():
    segs = [[10.0, 100.0], [5000.0, 5200.0], [90000.0, 90100.0]]
    rng = random.Random(1)
    ts = sorted(rng.uniform(-100, 91000) for _ in range(500)) + [100.0, 5000.0, 5200.0, 90000.0]
    ts.sort()
    xs = [gantt.axis_map(segs, t, 20.0) for t in ts]
    assert all(x0 <= x1 for x0, x1 in zip(xs, xs[1:], strict=False))
    # a break takes exactly brk units, however long it is
    assert gantt.axis_map(segs, 5000.0, 20.0) - gantt.axis_map(segs, 100.0, 20.0) == 20.0
    assert abs(gantt.axis_map(segs, 2550.0, 20.0) - gantt.axis_map(segs, 100.0, 20.0) - 10) < 1e-9


def test_axis_without_activity_is_one_segment():
    t = thr("a", [(0, 10, "wait_s")])
    assert gantt.compress_segments([t], 0, 100) == [[0, 100]]


def test_brief_rule():
    assert gantt.is_brief(119, 0)
    assert not gantt.is_brief(120, 0)
    assert not gantt.is_brief(5, 1)


def doc(threads):
    return {
        "window": {"since_epoch": 0.0, "until_epoch": 10 * H, "long_wait_s": 1800.0},
        "threads": threads,
    }


def test_build_merges_brief_roots_and_sorts_projects():
    threads = [
        thr("big", [(0, 600, "inference")], project="small"),
        thr("sub1", [(10, 300, "tool")], root="big", parent="big", kind="subagent", project=None),
        thr("one", [(0, 30, "inference")], project="small"),
        thr("two", [(40, 60, "inference")], project="small"),
        thr("w", [(0, 3 * H, "inference")], project="large"),
        thr("x", [(0, 5, "inference")], project=None),
    ]
    d = gantt.build(doc(threads))
    names = [p["name"] for p in d["projects"]]
    assert names == ["large", "small", "(no project)"]
    small = d["projects"][1]
    assert small["n_sub"] == 1 and len(small["rows"]) == 2
    assert small["rows"][-1]["brief"] == 2
    assert small["rows"][0]["subs"][0]["t0"] == 10
    assert small["wall"] == 600  # the brief roots sit inside the big one: union, not sum
    assert small["agent"] == 600 + 290 + 30 + 20


def test_no_project_last_even_when_largest():
    threads = [thr("a", [(0, 5 * H, "inference")], project=None), thr("b", [(0, 60, "tool")])]
    names = [p["name"] for p in gantt.build(doc(threads))["projects"]]
    assert names == ["p", "(no project)"]


def test_render_is_self_contained():
    html = gantt.render(doc([thr("a", [(0, 600, "inference")], title="</script>x")]))
    assert "http://" not in html.replace("http://www.w3.org", "")
    assert "</script>x" not in html


# ---------------------------------------------------------------- day sort keys

# 2026-03-10 00:00 America/Denver (MDT, UTC-6) is 06:00 UTC
D0 = 1773122400.0  # midnight starting 2026-03-10 local
DAY = 86400.0


def test_local_days_clip_and_zone():
    days = gantt.local_days(D0 + 6 * H, D0 + 2 * DAY + 3 * H)
    assert [d[0] for d in days] == ["2026-03-10", "2026-03-11", "2026-03-12"]
    assert days[0][1] == D0 + 6 * H and days[0][2] == D0 + DAY  # clipped at the window start
    assert days[2][2] == D0 + 2 * DAY + 3 * H  # and end
    assert days[1][1:] == (D0 + DAY, D0 + 2 * DAY)


def test_local_days_dst_day_is_23_hours():
    # clocks go forward 2026-03-08 in Denver
    days = gantt.local_days(D0 - 3 * DAY, D0)
    sizes = {k: e - s for k, s, e in days}
    assert sizes["2026-03-08"] == 23 * H


def test_day_latest_per_day_and_ties_and_none():
    days = gantt.local_days(D0, D0 + 3 * DAY)
    a = thr(
        "a", [(D0 + 1 * H, D0 + 2 * H, "inference"), (D0 + DAY + 5 * H, D0 + DAY + 6 * H, "tool")]
    )
    b = thr("b", [(D0 + 3 * H, D0 + 4 * H, "wait_background")])
    c = thr("c", [(D0 + 9 * H, D0 + 10 * H, "wait_s"), (D0 + 10 * H, D0 + 11 * H, "subagent")])
    assert gantt.day_latest([a], days) == {0: D0 + 2 * H, 1: D0 + DAY + 6 * H}
    assert gantt.day_latest([a, b], days)[0] == D0 + 4 * H  # latest across threads
    assert gantt.day_latest([c], days) == {}  # waiting on S / subagent never count
    assert 2 not in gantt.day_latest([a, b], days)  # no activity that day: absent


def test_day_latest_interval_crossing_midnight_counts_both_days_clipped():
    days = gantt.local_days(D0, D0 + 3 * DAY)
    t = thr("x", [(D0 + DAY - 1 * H, D0 + DAY + 2 * H, "inference")])
    got = gantt.day_latest([t], days)
    assert got == {0: D0 + DAY, 1: D0 + DAY + 2 * H}


def test_build_emits_day_keys_for_projects_rows_and_subs():
    d1 = D0 + DAY
    threads = [
        thr("old", [(D0 + H, D0 + 2 * H, "inference")], project="early"),
        thr("new", [(d1 + H, d1 + 3 * H, "inference")], project="late"),
        thr(
            "s",
            [(d1 + 4 * H, d1 + 5 * H, "tool")],
            root="new",
            parent="new",
            kind="subagent",
            project=None,
        ),
        thr("blip", [(D0 + 8 * H, D0 + 8 * H + 30, "inference")], project="early"),
    ]
    dc = {
        "window": {"since_epoch": D0, "until_epoch": D0 + 2 * DAY, "long_wait_s": 1800.0},
        "threads": threads,
    }
    d = gantt.build(dc)
    assert [k for k, _a, _b in d["days"]] == ["2026-03-10", "2026-03-11"]
    by = {p["name"]: p for p in d["projects"]}
    assert by["early"]["ld"] == {"0": 8 * H + 30}
    assert by["late"]["ld"] == {"1": DAY + 5 * H}  # includes its subagent
    row = by["late"]["rows"][0]
    assert row["ld"] == {"1": DAY + 5 * H}
    assert row["subs"][0]["ld"] == {"1": DAY + 5 * H}
    brief = by["early"]["rows"][-1]
    assert brief["brief"] == 1
    assert "1" not in by["early"]["ld"]  # nothing that day: key absent
