"""`tix util --gantt OUT.html`: a planning-level Gantt of one window, per vault project.

Reads the same document `intervals_doc` produces and writes one self-contained HTML file
(no external requests). Everything numeric is computed here so it can be tested; the page
only draws.

Definitions, used everywhere on the page:
- active states: inference, tool, wait_background. Waiting on S (short or parked), waiting on
  a synchronous subagent, other waits and harness time never count.
- wall hours of a set of threads: length of the union of their active intervals.
- agent-hours: sum over threads of their active seconds (parallel threads add up).
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

ACTIVE = frozenset({"inference", "tool", "wait_background"})
STATES = [
    "inference",
    "tool",
    "subagent",
    "wait_background",
    "wait_s",
    "wait_other",
    "harness",
    "gap",
]
STATE_INDEX = {s: i for i, s in enumerate(STATES)}
NO_PROJECT = "(no project)"
TZ = "America/Denver"  # the axis labels use the same zone
BREAK_S = 3 * 3600  # a gap with no active thread at least this long is collapsed
BREAK_PAD_S = 60
BRIEF_MIN_ACTIVE_S = 120  # a root needs this much own active time, or a subagent, for its own row
BIN_S = 300
SUB_BIN_S = 120
# stacked chart layers, bottom to top: (key, label). Parked is a separate band.
LAYERS = ["inference", "tool", "wait_background", "wait_s"]


# ---------------------------------------------------------------- hours definitions


def active_intervals(t: dict) -> list[tuple[float, float]]:
    return [(a, b) for a, b, st, _n in t["intervals"] if st in ACTIVE and b > a]


def union_seconds(ivs) -> float:
    total, end = 0.0, 0.0
    cur = None
    for a, b in sorted(ivs):
        if cur is None or a > end:
            if cur is not None:
                total += end - cur
            cur, end = a, b
        else:
            end = max(end, b)
    if cur is not None:
        total += end - cur
    return total


def hours(threads: list[dict]) -> tuple[float, float]:
    """(wall_s, agent_s): union and sum of the active states over `threads`."""
    ivs = [iv for t in threads for iv in active_intervals(t)]
    return union_seconds(ivs), sum(b - a for a, b in ivs)


# ---------------------------------------------------------------- local days and sort keys


def local_days(lo: float, hi: float, tz: str = TZ) -> list[tuple[str, float, float]]:
    """Calendar days (key YYYY-MM-DD, start, end as epoch) of zone `tz` that overlap
    [lo, hi), each clipped to the window."""
    z = ZoneInfo(tz)
    d = datetime.fromtimestamp(lo, z).date()
    out = []
    while True:
        s = datetime.combine(d, time(), z).timestamp()
        e = datetime.combine(d + timedelta(days=1), time(), z).timestamp()
        if s >= hi:
            break
        if e > lo:
            out.append((d.isoformat(), max(s, lo), min(e, hi)))
        d += timedelta(days=1)
    return out


def day_latest(threads: list[dict], days: list[tuple[str, float, float]]) -> dict[int, float]:
    """Per day index, the latest epoch at which any of `threads` was active that day. An
    active interval counts for every day it touches, clipped to that day's end."""
    out: dict[int, float] = {}
    ivs = [iv for t in threads for iv in active_intervals(t)]
    for i, (_k, s, e) in enumerate(days):
        best = None
        for a, b in ivs:
            if a < e and b > s:
                v = min(b, e)
                if best is None or v > best:
                    best = v
        if best is not None:
            out[i] = best
    return out


def _ld(threads: list[dict], days, lo: float) -> dict[str, float]:
    return {str(i): round(v - lo, 1) for i, v in day_latest(threads, days).items()}


# ---------------------------------------------------------------- compressed time axis


def compress_segments(
    threads: list[dict], lo: float, hi: float, brk_s: float = BREAK_S, pad: float = BREAK_PAD_S
) -> list[list[float]]:
    """Segments [a, b] that stay on the axis. Between two segments lies a break: a stretch
    of at least `brk_s` in which no thread is in an active state."""
    ivs = sorted(iv for t in threads for iv in active_intervals(t))
    segs: list[list[float]] = []
    for a, b in ivs:
        if segs and a - segs[-1][1] < brk_s:
            segs[-1][1] = max(segs[-1][1], b)
        else:
            segs.append([a, b])
    if not segs:
        return [[lo, hi]]
    segs = [[max(lo, a - pad), min(hi, b + pad)] for a, b in segs]
    for i in range(1, len(segs)):
        segs[i][0] = max(segs[i][0], segs[i - 1][1])
    return segs


def axis_map(segs: list[list[float]], t: float, brk_units: float) -> float:
    """Position of epoch `t` on the compressed axis, in seconds-of-segment plus `brk_units`
    per break. Monotone and continuous; inside a break it interpolates across the break."""
    x = 0.0
    for i, (a, b) in enumerate(segs):
        if t <= a:
            if i == 0:
                return 0.0
            pb = segs[i - 1][1]
            return x - brk_units + (t - pb) / (a - pb) * brk_units if a > pb else x
        if t <= b:
            return x + (t - a)
        x += b - a
        if i < len(segs) - 1:
            x += brk_units
    return x


# ---------------------------------------------------------------- rows


def is_brief(own_active_s: float, n_sub: int) -> bool:
    return own_active_s < BRIEF_MIN_ACTIVE_S and n_sub < 1


def stack_bins(threads: list[dict], lo: float, hi: float, long_wait: float, bin_s: float = BIN_S):
    """Mean number of threads per state per bin, plus parked (wait_s >= long_wait).
    Layers use the same active states as the hours; bins * bin_s sums to agent seconds."""
    n = int((hi - lo) // bin_s) + 1
    out = {k: [0.0] * n for k in [*LAYERS, "park"]}
    for t in threads:
        for a, b, st, _n in t["intervals"]:
            if st == "wait_s":
                k = "park" if b - a >= long_wait else "wait_s"
            elif st in ACTIVE:
                k = st
            else:
                continue
            a, b = max(a, lo), min(b, hi)
            i = max(0, int((a - lo) // bin_s))
            while i < n and lo + i * bin_s < b:
                s0, s1 = max(a, lo + i * bin_s), min(b, lo + (i + 1) * bin_s)
                if s1 > s0:
                    out[k][i] += s1 - s0
                i += 1
    return {k: [round(v / bin_s, 3) for v in arr] for k, arr in out.items()}


def sub_strip(subs: list[dict], lo: float) -> list[list]:
    """Collapsed-row strip: per SUB_BIN_S bin, how many subagents are active and in which
    state most. Runs of equal bins merge. Times relative to lo."""
    bins: dict[int, dict[str, Counter[Any]]] = {}
    for t in subs:
        for a, b, st, _n in t["intervals"]:
            if st not in ACTIVE:
                continue
            for k in range(int((a - lo) // SUB_BIN_S), int((b - lo) // SUB_BIN_S) + 1):
                s0, s1 = max(a, lo + k * SUB_BIN_S), min(b, lo + (k + 1) * SUB_BIN_S)
                if s1 > s0:
                    bins.setdefault(k, {}).setdefault(t["sid"], Counter())[st] += s1 - s0  # ty: ignore[invalid-assignment]  # Counter of float seconds
    runs: list[list] = []
    for k in sorted(bins):
        dom: Counter = Counter()
        for c in bins[k].values():
            dom.update(c)
        cnt, ds = len(bins[k]), STATE_INDEX[dom.most_common(1)[0][0]]
        if runs and runs[-1][1] == k * SUB_BIN_S and runs[-1][2] == cnt and runs[-1][3] == ds:
            runs[-1][1] = (k + 1) * SUB_BIN_S
        else:
            runs.append([k * SUB_BIN_S, (k + 1) * SUB_BIN_S, cnt, ds])
    return runs


def project_of(t: dict, by: dict) -> str:
    p = t["project"]
    if not p and t["kind"] == "subagent":
        p = (by.get(t["root"]) or {}).get("project")
    return p or NO_PROJECT


def _ivs(t: dict, lo: float) -> list[list]:
    return [
        [round(a - lo, 1), round(b - lo, 1), STATE_INDEX[st], n or ""]
        for a, b, st, n in t["intervals"]
        if st != "gap"
    ]


def build(doc: dict) -> dict:
    """The page's data model from an intervals document."""
    w = doc["window"]
    lo, hi, long_wait = w["since_epoch"], w["until_epoch"], w["long_wait_s"]
    threads = doc["threads"]
    by = {t["sid"]: t for t in threads}
    days = local_days(lo, hi)

    groups: dict[str, list[dict]] = defaultdict(list)
    for t in threads:
        groups[t["root"] if t["root"] in by else t["sid"]].append(t)

    per_project: dict[str, dict] = {}
    for gid, ths in groups.items():
        main = by.get(gid) or ths[0]
        subs = sorted((t for t in ths if t is not main), key=lambda t: t["t0"])
        name = project_of(main, by)
        pr = per_project.setdefault(name, {"threads": [], "roots": [], "n_sub": 0})
        pr["threads"] += ths
        pr["n_sub"] += len(subs)
        pr["roots"].append((main, subs, ths))

    projects: list[dict[str, Any]] = []
    for name, pr in per_project.items():
        wall, agent = hours(pr["threads"])
        by_state = Counter()
        for t in pr["threads"]:
            for a, b, st, _n in t["intervals"]:
                if st in ACTIVE:
                    by_state[st] += b - a
                elif st == "wait_s":
                    by_state["park" if b - a >= long_wait else "wait_s"] += b - a
        big, brief = [], []
        for main, subs, ths in pr["roots"]:
            own = sum(b - a for a, b in active_intervals(main))
            (brief if is_brief(own, len(subs)) else big).append((main, subs, ths))
        rows = []
        for main, subs, ths in sorted(big, key=lambda r: r[0]["t0"]):
            rw, ra = hours(ths)
            rows.append(
                {
                    "title": main["title"] or "(untitled)",
                    "svc": main["service"],
                    "kind": main["kind"],
                    "wall": round(rw),
                    "agent": round(ra),
                    "iv": _ivs(main, lo),
                    "ld": _ld(ths, days, lo),
                    "sub": sub_strip(subs, lo) if subs else [],
                    "subs": [
                        {
                            "title": s["title"] or "(untitled)",
                            "t0": round(s["t0"] - lo, 1),
                            "iv": _ivs(s, lo),
                            "ld": _ld([s], days, lo),
                        }
                        for s in subs
                    ],
                }
            )
        if brief:
            ths = [m for m, _s, _t in brief]
            bw, ba = hours(ths)
            rows.append(
                {
                    "brief": len(brief),
                    "wall": round(bw),
                    "agent": round(ba),
                    "ths": [
                        {
                            "title": t["title"] or "(untitled)",
                            "svc": t["service"],
                            "kind": t["kind"],
                        }
                        for t in ths
                    ],
                    "iv": [[*iv, i] for i, t in enumerate(ths) for iv in _ivs(t, lo)],
                    "ld": _ld(ths, days, lo),
                    "sub": [],
                    "subs": [],
                }
            )
        projects.append(
            {
                "name": name,
                "wall": round(wall),
                "agent": round(agent),
                "roots": len(pr["roots"]),
                "n_sub": pr["n_sub"],
                "st": {k: round(v) for k, v in by_state.items()},
                "ld": _ld(pr["threads"], days, lo),
                "rows": rows,
            }
        )
    projects.sort(key=lambda p: (p["name"] == NO_PROJECT, -p["wall"], p["name"]))

    segs = compress_segments(threads, lo, hi)
    rel = lambda x: round(x - lo, 1)  # noqa: E731
    return {
        "since": lo,
        "span": rel(hi),
        "long": long_wait,
        "segs": [[rel(a), rel(b)] for a, b in segs],
        "days": [[k, rel(a), rel(b)] for k, a, b in days],
        "states": STATES,
        "bin": BIN_S,
        "stack": stack_bins(threads, lo, hi, long_wait),
        "projects": projects,
        "n_threads": len(threads),
    }


def render(doc: dict) -> str:
    data = json.dumps(build(doc), separators=(",", ":")).replace("</", "<\\/")
    return TEMPLATE.replace("__DATA__", data)


def write(path: str, doc: dict) -> None:
    with open(path, "w") as f:
        f.write(render(doc))


TEMPLATE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Agent activity by project</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#14161b;--ink:#e6e8ee;--ink2:#a4abb9;--mute:#6f7788;--grid:#2a2e38;
--inference:#4f9dff;--tool:#ff9f43;--subagent:#b48cff;--wait_background:#34c9a6;--wait_s:#ff5c8a;--wait_other:#8b93a5;--harness:#4a5160;--park:#7a2f49}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:13px/1.4 system-ui,sans-serif}
header.top{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--grid);padding:8px 16px 0}
.t{display:flex;gap:24px;align-items:baseline;flex-wrap:wrap}
h1{font-size:15px;margin:0;font-weight:600;white-space:nowrap}
.legend{display:flex;gap:14px;color:var(--ink2);font-size:12px;flex-wrap:wrap}
.legend i{display:inline-block;width:11px;height:9px;border-radius:2px;margin-right:5px;vertical-align:-1px}
canvas{display:block}#wrap{padding:0 16px 40px}
#tip{position:fixed;pointer-events:none;background:#0c0d11;border:1px solid #3a3f4c;border-radius:6px;padding:8px 10px;font-size:12px;max-width:400px;display:none;z-index:9;box-shadow:0 4px 16px #0008}
#tip b{font-weight:600}#tip .m{color:var(--ink2)}
</style></head><body>
<header class="top"><div class="t"><h1 id="title"></h1><div class="legend" id="legend"></div></div><canvas id="head"></canvas></header>
<div id="wrap"><canvas id="c"></canvas></div><div id="tip"></div>
<script>
const D=__DATA__;
const TZ='America/Denver';
const css=getComputedStyle(document.documentElement);
const COL=D.states.map(s=>css.getPropertyValue('--'+s).trim());
const PARK=css.getPropertyValue('--park').trim();
const LAYER=[['inference','model working'],['tool','tools'],['wait_background','background job'],['wait_s','waiting on S (<30 min)']];
const LBL={inference:'model working',tool:'tool / compute',subagent:'waiting on subagent',wait_background:'background job',wait_s:'waiting on S',wait_other:'other wait',harness:'harness',gap:'idle'};
const SI=Object.fromEntries(D.states.map((s,i)=>[s,i]));
const PAD=16,LW=300,BRK=22,RH=24,SRH=18,PH=28,GAP=10;
const CH=86,PKH=16,AH=38,HH=CH+PKH+AH+8;
const fmtD=s=>{s=Math.round(s);if(s<60)return s+'s';if(s<3600)return Math.floor(s/60)+'m '+(s%60)+'s';const h=Math.floor(s/3600);return h+'h '+Math.round((s%3600)/60)+'m'};
const fmtH=s=>(s/3600).toFixed(1)+'h';
const fmtW=s=>s<360?Math.max(1,Math.round(s/60))+'m':fmtH(s);
const p2=n=>String(n).padStart(2,'0');
const dtf=new Intl.DateTimeFormat('en-GB',{timeZone:TZ,weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
function parts(ep){const o={};for(const p of dtf.formatToParts(new Date(ep*1000)))o[p.type]=p.value;return o}
const fmtT=t=>{const o=parts(D.since+t);return `${o.weekday} ${o.day} ${o.month} ${o.hour}:${o.minute}:${o.second}`};
document.getElementById('title').textContent=`Agent activity by project, ${parts(D.since).day} ${parts(D.since).month} to ${parts(D.since+D.span).day} ${parts(D.since+D.span).month} (${TZ})`;
const lg=(c,t,o)=>`<span><i style="background:${c};${o?'opacity:'+o:''}"></i>${t}</span>`;
document.getElementById('legend').innerHTML=lg(COL[0],'model working')+lg(COL[1],'tools')+lg(COL[3],'background job')+lg(COL[4],'waiting on S')+lg(PARK,'parked on S (30 min+)')+lg(COL[2],'waiting on subagent')+lg(COL[5],'other');
const cv=document.getElementById('c'),hd=document.getElementById('head');
const expanded=new Set();
let W,X,segpx,SC,ticks=[],sel=-1,hov=null,DIM=1;
const AMBER='#ffd24a',DIMA=.32;
// default order, kept so a day can be selected and cleared without losing anything
D.projects.forEach((p,i)=>{p.i=i;p.rows.forEach((r,j)=>{r.id=j;r.subs.forEach((s,k)=>{s.i=k})});p.base=p.rows.slice();p.rows.forEach(r=>{r.baseSubs=r.subs.slice()})});
D.base=D.projects.slice();
const dayAt=t=>D.days.findIndex(d=>t>=d[1]&&t<d[2]);
function byDay(base){
  if(sel<0)return base.slice();
  const act=base.filter(x=>x.ld[sel]!=null).sort((a,b)=>b.ld[sel]-a.ld[sel]);
  return [...act,...base.filter(x=>x.ld[sel]==null)]}
function applySort(){
  D.projects=byDay(D.base);
  for(const p of D.projects){p.dim=sel>=0&&p.ld[sel]==null;
    const big=byDay(p.base.filter(r=>!r.brief)),brief=p.base.filter(r=>r.brief);
    p.rows=[...big,...brief];
    for(const r of p.rows){r.dim=sel>=0&&r.ld[sel]==null;r.subs=byDay(r.baseSubs);for(const s of r.subs)s.dim=sel>=0&&s.ld[sel]==null}}}
function setDay(i){sel=(i===sel||i<0)?-1:i;applySort();draw()}
// x ranges of day i on the compressed axis (a day can span several segments)
function dayRanges(i){const d=D.days[i],out=[];for(const s of segpx){const a=Math.max(s.a,d[1]),b=Math.min(s.b,d[2]);
  if(b>a)out.push([LW+s.x0+(a-s.a)*SC,LW+s.x0+(b-s.a)*SC])}return out}
const tint=(g,y0,h)=>{if(sel<0)return;g.fillStyle='rgba(255,210,74,.07)';for(const [x0,x1] of dayRanges(sel))g.fillRect(x0,y0,x1-x0,h)};
const labelAt=(mx,my)=>{const ay=CH+PKH+6;if(my<ay+8||my>ay+30)return null;return ticks.find(t=>t.day&&mx>=t.x-2&&mx<=t.x+t.w+2)||null};
function layout(){
  W=Math.max(900,document.documentElement.clientWidth)-2*PAD;
  const cw=W-LW,n=D.segs.length,work=D.segs.reduce((a,s)=>a+s[1]-s[0],0);
  SC=(cw-(n-1)*BRK)/work;let x=0;
  segpx=D.segs.map(s=>{const o={a:s[0],b:s[1],x0:x,x1:x+(s[1]-s[0])*SC};x=o.x1+BRK;return o});
  X=t=>{for(let i=0;i<n;i++){const s=segpx[i];if(t<=s.b){if(t>=s.a)return LW+s.x0+(t-s.a)*SC;
    if(i==0)return LW;const p=segpx[i-1];return LW+p.x1+(t-p.b)/(s.a-p.b)*BRK}}return LW+segpx[n-1].x1};
  let y=0;D.projects.forEach(p=>{p.y=y;y+=PH;p.rows.forEach((r,ri)=>{r.y=y;y+=RH;r.open=expanded.has(p.name+'|'+r.id);
    if(r.open)r.subs.forEach(s=>{s.y=y;y+=SRH})});y+=GAP});D.H=y+4;
  // ticks: label text, x; accepted so that nothing overlaps or leaves its segment
  ticks=[];const occ=[];
  const fits=(L,R,x,w)=>x>=L+1&&x+w<=R-1&&!occ.some(o=>x<o[1]+4&&x+w>o[0]-4);
  const ctx=hd.getContext('2d');ctx.font='600 11px system-ui,sans-serif';
  const put=(L,R,x,txt,strong,tick,t)=>{const w=ctx.measureText(txt).width;if(!fits(L,R,x,w))return false;occ.push([x,x+w]);const di=t==null?-1:dayAt(t);ticks.push({x:x-0,txt,strong,tick,w,t,di,day:di>=0});return true};
  const pxh=3600*SC,step=[1,2,3,6,12].find(k=>pxh*k>=40)||12;
  segpx.forEach(s=>{
    const L=LW+s.x0,R=LW+s.x1,p=parts(D.since+s.a);
    const full=`${p.weekday} ${p.hour}:${p.minute}`;
    if(!put(L,R,L+2,full,true,false,s.a))put(L,R,L+2,p.weekday,true,false,s.a);
    let h0=Math.ceil((D.since+s.a)/3600)*3600;
    for(let e=h0;e<D.since+s.b;e+=3600){
      const q=parts(e),hr=+q.hour;if(hr%step&&hr!==0)continue;
      const x=X(e-D.since);if(x<L||x>R)continue;
      ticks.push({x,line:true,mid:hr===0});
      if(hr===0)put(L,R,x+2,q.weekday,true,true,e-D.since);else put(L,R,x+2,p2(hr),false,true)}});
}
function drawBreaks(g,h,withLabels){
  for(let i=0;i<segpx.length-1;i++){const x=LW+segpx[i].x1,w=BRK;
    g.fillStyle='#0f1115';g.fillRect(x+2,0,w-4,h);
    g.save();g.beginPath();g.rect(x+2,0,w-4,h);g.clip();g.strokeStyle='#2a2e38';g.lineWidth=1;g.beginPath();
    for(let yy=-w;yy<h;yy+=10){g.moveTo(x+2,yy);g.lineTo(x+w-2,yy+w-4)}g.stroke();g.restore();
    if(withLabels){const gap=D.segs[i+1][0]-D.segs[i][1];g.save();g.translate(x+w/2+3,h-3);g.rotate(-Math.PI/2);
      g.fillStyle='#ff9f43';g.textAlign='left';g.textBaseline='alphabetic';g.font='10px system-ui,sans-serif';
      g.fillText(gap>=86400?(gap/86400).toFixed(1)+'d':Math.round(gap/3600)+'h',0,0);g.restore()}}
}
let cap=1;
function setup(c,w,h){const dpr=window.devicePixelRatio||1;c.width=w*dpr;c.height=h*dpr;c.style.width=w+'px';c.style.height=h+'px';const g=c.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);return g}
function drawHead(){
  const g=setup(hd,W,HH);g.textBaseline='middle';
  const n=D.stack.inference.length,tot=[...Array(n)].map((_,i)=>LAYER.reduce((a,l)=>a+D.stack[l[0]][i],0));
  const sorted=[...tot].sort((a,b)=>a-b),peak=sorted[n-1];
  cap=Math.max(2,Math.ceil(sorted[Math.floor(n*.995)]/2)*2);
  const yv=v=>CH-4-Math.min(v,cap)/cap*(CH-10);
  g.font='11px system-ui,sans-serif';g.textAlign='right';g.fillStyle='#6f7788';
  for(const k of [0,cap/2,cap]){g.fillStyle='#2a2e38';g.fillRect(LW,yv(k),W-LW,1);g.fillStyle='#6f7788';g.fillText(String(k),LW-6,yv(k))}
  g.textAlign='left';g.fillStyle='#a4abb9';g.fillText('threads in each state',8,12);
  g.fillStyle='#6f7788';g.fillText('peak '+peak.toFixed(0)+(peak>cap?', axis capped':''),8,27);
  const base=new Array(n).fill(0);
  LAYER.forEach(([k],li)=>{g.fillStyle=COL[SI[k]];
    for(let i=0;i<n;i++){const v=D.stack[k][i];if(v>0){const x0=X(i*D.bin),x1=X((i+1)*D.bin);
      const ya=yv(base[i]+v),yb=yv(base[i]);g.fillRect(x0,ya,Math.max(1,x1-x0),Math.max(.5,yb-ya))}base[i]+=v}});
  g.fillStyle='#fff';for(let i=0;i<n;i++)if(tot[i]>cap)g.fillRect(X(i*D.bin),0,Math.max(1.5,X((i+1)*D.bin)-X(i*D.bin)),2);
  // parked band
  const py=CH+2;const pmax=Math.max(1e-9,...D.stack.park);
  g.fillStyle='#a4abb9';g.fillText('parked on S',8,py+8);
  g.fillStyle='#1b1e25';g.fillRect(LW,py,W-LW,PKH);
  g.fillStyle=PARK;for(let i=0;i<n;i++){const v=D.stack.park[i];if(v>0){const h=Math.max(1,v/pmax*PKH);g.fillRect(X(i*D.bin),py+PKH-h,Math.max(1,X((i+1)*D.bin)-X(i*D.bin)),h)}}
  tint(g,0,HH-6);
  // axis
  const ay=CH+PKH+6;g.fillStyle='#2a2e38';g.fillRect(LW,ay,W-LW,1);
  for(const t of ticks){if(t.line){g.fillStyle=t.mid?'#3a3f4c':'#2a2e38';g.fillRect(t.x,ay,1,t.mid?7:4)}}
  g.textBaseline='alphabetic';
  for(const t of ticks){if(!t.txt)continue;g.font=t.strong?'600 11px system-ui,sans-serif':'10.5px system-ui,sans-serif';
    g.fillStyle=t.day&&t.di===sel?AMBER:t.strong?'#e6e8ee':'#8c93a3';g.fillText(t.txt,t.x,ay+22);
    if(t.day&&(t.di===sel||(hov!=null&&t.t===hov))){g.fillRect(t.x,ay+25,t.w,1)}}
  g.textBaseline='middle';
  drawBreaks(g,HH-6,true);
  // axis text again over the break mask is not needed: labels never enter breaks
}
function draw(){
  layout();drawHead();
  const g=setup(cv,W,D.H);g.textBaseline='middle';
  D.projects.forEach((p,pi)=>{g.fillStyle='#1b1e25';g.fillRect(0,p.y,W,PH);
    const rh=p.rows.reduce((a,r)=>a+RH+(r.open?r.subs.length*SRH:0),0);
    g.fillStyle=pi%2?'#171a20':'#191c22';g.fillRect(0,p.y+PH,W,rh)});
  tint(g,0,D.H);
  for(const t of ticks)if(t.line){g.fillStyle=t.mid?'#ffffff14':'#ffffff08';g.fillRect(t.x,0,1,D.H)}
  const trunc=(t,mw)=>{let s=t;while(s.length>3&&g.measureText(s).width>mw)s=s.slice(0,-2);return s!==t?s.trimEnd()+'…':s};
  const bars=(iv,y,bh,k)=>{for(const v of iv){const s=D.states[v[2]];const x0=X(v[0]),x1=X(v[1]);
    const w=Math.max(x1-x0,s==='wait_s'||s==='harness'?0.5:1.2),parked=s==='wait_s'&&(v[1]-v[0])>=D.long;
    g.globalAlpha=(parked?0.55:s==='harness'?0.8:1)*DIM;g.fillStyle=parked?PARK:COL[v[2]];
    if(s==='wait_s'||s==='wait_other'||s==='harness')g.fillRect(x0,y+bh*0.3,w,bh*0.4);else g.fillRect(x0,y,w,bh)}g.globalAlpha=DIM};
  D.projects.forEach(p=>{
    DIM=p.dim?DIMA:1;g.globalAlpha=DIM;
    g.font='600 13px system-ui,sans-serif';g.textAlign='left';g.fillStyle='#e6e8ee';
    const nm=trunc(p.name,LW-80);g.fillText(nm,8,p.y+PH/2);const nw=g.measureText(nm).width;
    g.font='12px system-ui,sans-serif';g.fillStyle='#a4abb9';g.fillText(fmtH(p.wall),8+nw+10,p.y+PH/2);
    p.rows.forEach(r=>{
      DIM=p.dim||r.dim?DIMA:1;g.globalAlpha=DIM;
      g.font='11.5px system-ui,sans-serif';g.textAlign='left';
      const can=r.subs.length>0;
      let lab=r.brief?r.brief+' brief sessions':r.title;
      const suf=can?'  ['+r.subs.length+' sub]':'';
      g.fillStyle=r.brief?'#6f7788':'#a4abb9';
      const hrs=fmtW(r.wall);const hw=g.measureText(hrs).width;
      g.fillText((can?(r.open?'▾ ':'▸ '):'')+trunc(lab,LW-hw-44-g.measureText(suf).width)+suf,can?8:16,r.y+RH/2);
      g.textAlign='right';g.fillStyle='#6f7788';g.fillText(hrs,LW-8,r.y+RH/2);g.textAlign='left';
      const bh=r.subs.length&&!r.open?10:14;bars(r.iv,r.y+3,bh);
      if(!r.open)for(const v of r.sub){const x0=X(v[0]),x1=X(v[1]),h=Math.max(1.5,Math.min(v[2],8));
        g.fillStyle=COL[v[3]];g.fillRect(x0,r.y+RH-2-h,Math.max(x1-x0,1),h)}
      if(r.open)r.subs.forEach(s=>{DIM=p.dim||s.dim?DIMA:1;g.globalAlpha=DIM;g.font='11px system-ui,sans-serif';g.fillStyle='#8c93a3';const q=parts(D.since+s.t0),pre=q.weekday+' '+q.hour+':'+q.minute+'  ';g.fillStyle='#6f7788';g.fillText(pre,30,s.y+SRH/2);const pw=g.measureText(pre).width;g.fillStyle='#8c93a3';g.fillText(trunc(s.title,LW-44-pw),30+pw,s.y+SRH/2);bars(s.iv,s.y+3,10)})})});
  DIM=1;g.globalAlpha=1;
  drawBreaks(g,D.H,false);
}
draw();addEventListener('resize',draw);
// ---- hover / click
const tip=document.getElementById('tip');
const invX=px=>{for(const s of segpx){const x0=LW+s.x0,x1=LW+s.x1;if(px>=x0&&px<=x1)return s.a+(px-x0)/SC}return null};
function pick(iv,t){const tol=6/SC;let best=null,bi=false;
  for(const v of iv){if(t>=v[0]-tol&&t<=v[1]+tol){const ins=t>=v[0]&&t<=v[1];if(!best||(ins&&!bi)||(ins&&bi&&v[2]<best[2])){best=v;bi=ins}}}return best}
const barHtml=(title,v)=>`<b>${title}</b><div><span style="color:${COL[v[2]]}">■</span> ${LBL[D.states[v[2]]]}${v[3]?' · '+v[3]:''}${D.states[v[2]]==='wait_s'&&v[1]-v[0]>=D.long?' (parked)':''}</div><div class="m">${fmtT(v[0])}<br>${fmtD(v[1]-v[0])}</div>`;
const place=e=>{const w=tip.offsetWidth,h=tip.offsetHeight;tip.style.left=Math.min(e.clientX+14,innerWidth-w-8)+'px';tip.style.top=Math.min(e.clientY+14,innerHeight-h-8)+'px'};
function rowAt(my){for(const p of D.projects){if(my>=p.y&&my<p.y+PH)return {p};
  for(const r of p.rows){if(my>=r.y&&my<r.y+RH)return {p,r};if(r.open)for(const s of r.subs)if(my>=s.y&&my<s.y+SRH)return {p,r,s}}}return {}}
cv.addEventListener('mousemove',e=>{
  const rc=cv.getBoundingClientRect(),mx=e.clientX-rc.left,my=e.clientY-rc.top,{p,r,s}=rowAt(my);let html=null;
  cv.style.cursor=r&&r.subs.length&&!s?'pointer':'default';
  if(p&&!r){const st=p.st,h=k=>fmtH(st[k]||0);
    html=`<b>${p.name}</b><div class="m">wall ${fmtH(p.wall)} (time any thread was active)<br>agent-hours ${fmtH(p.agent)} (threads added up)<br>${p.roots} sessions, ${p.n_sub} subagent threads</div>`+
      `<div class="m">agent-hours by state: model ${h('inference')}, tools ${h('tool')}, background ${h('wait_background')}<br>not counted: waiting on S ${h('wait_s')}, parked ${h('park')}</div>`}
  else if(r){
    if(mx<LW){html=r.brief?`<b>${r.brief} brief sessions</b><div class="m">each under 2 min active and no subagents; wall ${fmtH(r.wall)}, agent-hours ${fmtH(r.agent)}</div>`
      :s?`<b>${s.title}</b><div class="m">subagent</div>`:`<b>${r.title}</b><div class="m">${r.svc}${r.kind==='interactive'?'':' · '+r.kind}<br>wall ${fmtD(r.wall)}, agent-hours ${fmtD(r.agent)}${r.subs.length?'<br>'+r.subs.length+' subagents: click to '+(r.open?'collapse':'expand'):''}</div>`}
    else{const t=invX(mx);if(t!=null){
      if(s){const v=pick(s.iv,t);if(v)html=barHtml(s.title,v)}
      else{if(!r.open&&r.sub.length&&my>r.y+RH-12){const v=r.sub.find(v=>t>=v[0]&&t<v[1]);if(v)html=`<b>${v[2]} subagent${v[2]>1?'s':''} active</b><div class="m">mostly ${LBL[D.states[v[3]]]}<br>${fmtT(v[0])}</div>`}
        if(!html){const v=pick(r.iv,t);if(v)html=barHtml(r.brief?r.ths[v[4]].title:r.title,v)}}}}}
  if(html){tip.innerHTML=html;tip.style.display='block';place(e)}else tip.style.display='none'});
cv.addEventListener('mouseleave',()=>tip.style.display='none');
cv.addEventListener('click',e=>{const my=e.clientY-cv.getBoundingClientRect().top,{p,r,s}=rowAt(my);
  if(r&&!s&&r.subs.length){const k=p.name+'|'+r.id;expanded.has(k)?expanded.delete(k):expanded.add(k);draw()}});
hd.addEventListener('mousemove',e=>{
  const rc=hd.getBoundingClientRect(),mx=e.clientX-rc.left,my=e.clientY-rc.top;let html=null;
  const lt=labelAt(mx,my),nh=lt?lt.t:null;hd.style.cursor=lt?'pointer':'default';hd.title=lt?'sort by latest activity this day':'';
  if(nh!==hov){hov=nh;drawHead()}
  if(lt){tip.style.display='none';return}
  if(mx>=LW){
    for(let i=0;i<segpx.length-1;i++){const x=LW+segpx[i].x1;if(mx>=x&&mx<x+BRK){const gap=D.segs[i+1][0]-D.segs[i][1];
      html=`<b>Idle gap collapsed</b><div class="m">${fmtD(gap)} with no thread active<br>${fmtT(D.segs[i][1])} to ${fmtT(D.segs[i+1][0])}</div>`}}
    const t=invX(mx);if(!html&&t!=null&&my<CH+PKH){const k=Math.min(D.stack.inference.length-1,Math.floor(t/D.bin));
      const row=(l,c,v)=>`<div><span style="color:${c}">■</span> ${l} ${v.toFixed(1)}</div>`;
      html=`<div class="m">${fmtT(k*D.bin)}, mean threads over ${D.bin/60} min</div>`+LAYER.map(([key,l])=>row(l,COL[SI[key]],D.stack[key][k])).join('')+row('parked on S',PARK,D.stack.park[k])}}
  if(html){tip.innerHTML=html;tip.style.display='block';place(e)}else tip.style.display='none'});
hd.addEventListener('mouseleave',()=>{tip.style.display='none';if(hov!=null){hov=null;drawHead()}});
hd.addEventListener('click',e=>{const rc=hd.getBoundingClientRect(),lt=labelAt(e.clientX-rc.left,e.clientY-rc.top);if(lt)setDay(lt.di)});
addEventListener('keydown',e=>{if(e.key==='Escape'&&sel>=0)setDay(-1)});
{const H=new URLSearchParams(location.hash.slice(1));let go=false;
  if(H.get('expand')==='first'){for(const p of D.projects)p.rows.forEach(r=>{if(r.subs.length&&expanded.size===0){expanded.add(p.name+'|'+r.id)}});go=true}
  const di=D.days.findIndex(d=>d[0]===H.get('day'));if(di>=0){sel=di;applySort();go=true}
  if(go)draw()}
</script></body></html>"""
