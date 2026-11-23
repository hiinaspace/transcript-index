"use strict";
/* Shared by both iso sketches: 2:1 projection, SVG helpers, the live model (SSE), what each agent
   is doing/using, and the box sprites with load drawn as something physical.
   No libraries. Needs mascot.js first. */
const $=s=>document.querySelector(s);
const SVGNS="http://www.w3.org/2000/svg";
const REDUCED=matchMedia("(prefers-reduced-motion: reduce)").matches;
const FIXT=null;
const COL={inference:"#4f9dff",tool:"#ff9f43",wait:"#ff5c8a",idle:"#4a5160"};
const DIZZY=.35;
window.onerror=(m,u,l)=>{const e=$("#err");if(e){e.style.display="block";e.textContent+=m+" @"+l+"\n"}};

/* ---------- projection: grid (gx right-down, gy left-down, gz up) -> screen ---------- */
const TW=64, TH=32;
const P=(gx,gy,gz)=>[(gx-gy)*TW/2,(gx+gy)*TH/2-(gz||0)];
const f1=n=>(Math.round(n*10)/10).toString();
const pts=a=>a.map(p=>f1(p[0])+","+f1(p[1])).join(" ");
function S(tag,attrs,parent,text){
  const e=document.createElementNS(SVGNS,tag);
  if(attrs)for(const k in attrs)e.setAttribute(k,attrs[k]);
  if(text!=null)e.textContent=text;
  if(parent)parent.appendChild(e);return e;
}
function shade(hex,k){ // k<1 darker, k>1 lighter
  const n=parseInt(hex.slice(1),16),c=[n>>16&255,n>>8&255,n&255].map(v=>Math.max(0,Math.min(255,Math.round(k>1?v+(255-v)*(k-1):v*k))));
  return "#"+c.map(v=>v.toString(16).padStart(2,"0")).join("");
}
function mix(a,b,t){
  const A=parseInt(a.slice(1),16),B=parseInt(b.slice(1),16);
  const c=[16,8,0].map(s=>Math.round((A>>s&255)*(1-t)+(B>>s&255)*t));
  return "#"+c.map(v=>v.toString(16).padStart(2,"0")).join("");
}
const clamp=(x,a,b)=>Math.max(a,Math.min(b,x));
const HEAT=["#34c9a6","#a7d94a","#ffd24a","#ff9f43","#ff5a3d"];
function heat(f){f=clamp(f,0,1)*(HEAT.length-1);const i=Math.min(HEAT.length-2,Math.floor(f));return mix(HEAT[i],HEAT[i+1],f-i)}

function diamond(parent,gx,gy,w,d,z,fill,stroke,extra){
  return S("polygon",Object.assign({points:pts([P(gx,gy,z),P(gx+w,gy,z),P(gx+w,gy+d,z),P(gx,gy+d,z)]),fill,stroke:stroke||"none","stroke-linejoin":"round"},extra||{}),parent);
}
/* box with a top and two visible faces. c={t,l,r,s}: left face (medium), right face (dark) */
function prism(parent,gx,gy,w,d,h,z0,c){
  z0=z0||0;
  const g=S("g",null,parent);
  const L=S("polygon",{points:pts([P(gx,gy+d,z0),P(gx+w,gy+d,z0),P(gx+w,gy+d,z0+h),P(gx,gy+d,z0+h)]),fill:c.l,stroke:c.s||"none"},g);
  const R=S("polygon",{points:pts([P(gx+w,gy,z0),P(gx+w,gy+d,z0),P(gx+w,gy+d,z0+h),P(gx+w,gy,z0+h)]),fill:c.r,stroke:c.s||"none"},g);
  const T=S("polygon",{points:pts([P(gx,gy,z0+h),P(gx+w,gy,z0+h),P(gx+w,gy+d,z0+h),P(gx,gy+d,z0+h)]),fill:c.t,stroke:c.s||"none"},g);
  for(const e of [L,R,T])e.setAttribute("stroke-linejoin","round");
  return {g,L,R,T};
}
/* group in the plane of the left-facing face: local x = px along gx, local y = px down from its top edge */
function onL(parent,gx,gy,w,d,h,z0){const o=P(gx,gy+d,(z0||0)+h);return S("g",{transform:`matrix(1,.5,0,1,${f1(o[0])},${f1(o[1])})`},parent)}
/* same for the right-facing face: local x runs from its front edge to its back edge (up-right) */
function onR(parent,gx,gy,w,d,h,z0){const o=P(gx+w,gy+d,(z0||0)+h);return S("g",{transform:`matrix(1,-.5,0,1,${f1(o[0])},${f1(o[1])})`},parent)}

/* ---------- number formatting ---------- */
const pct=v=>v==null?"--":Math.round(v*100)+"%";
function rate(b){if(b==null)return "--";if(b>=1e8)return Math.round(b/1e6)+" MB/s";if(b>=1e6)return (b/1e6).toFixed(1)+" MB/s";if(b>=1e3)return Math.round(b/1e3)+" kB/s";return "0 B/s"}
function fmt(sec){sec=Math.max(0,sec);if(sec<60)return Math.floor(sec)+"s";const m=Math.floor(sec/60),s=Math.floor(sec%60);if(m<60)return m+"m"+String(s).padStart(2,"0")+"s";return Math.floor(m/60)+"h"+String(m%60).padStart(2,"0")+"m"}
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const clip=(s,n)=>s.length>n?s.slice(0,n-1)+"…":s;

/* ---------- the live model ---------- */
const M={cfg:{long_tool:60,very_long_tool:600,idle_after:90,window:1800},site:[],rooms:[],metrics:{ts:0,boxes:{}},sessions:new Map(),off:0,live:false};
const nowS=()=>Date.now()/1000+M.off;
const LABEL={inference:"THINKING",tool:"TOOL",long_tool:"LONG TOOL",very_long_tool:"VERY LONG",waiting_on_s:"WAITING ON S",idle:"ASLEEP",ended:"DONE"};
const CHIP={inference:"#4f9dff",tool:"#ff9f43",long_tool:"#ff9f43",very_long_tool:"#ff6a3d",waiting_on_s:"#ff5c8a",idle:"#6b7488",ended:"#34c9a6"};
function shown(a,now){
  const c=M.cfg;
  if(a.state==="tool"&&a.tool){const el=now-a.tool.started;return el>=c.very_long_tool?"very_long_tool":el>=c.long_tool?"long_tool":"tool"}
  if(a.state==="wait"&&a.wait==="stop"&&now-a.since>=c.idle_after)return "idle";
  if(a.state==="wait")return "waiting_on_s";
  return a.state;
}
let onChange=()=>{};
function connectLive(done){
  const es=new EventSource("/events"),cn=$("#conn");
  const ok=v=>{M.live=v;cn&&cn.classList.toggle("ok",v);cn&&(cn.lastChild.textContent=v?"live":"reconnecting")};
  es.onopen=()=>ok(true);es.onerror=()=>ok(false);
  const off=d=>{M.off=d.now-Date.now()/1000};
  es.addEventListener("snap",e=>{const d=JSON.parse(e.data);off(d);M.cfg=d.cfg;M.site=d.site||[];M.rooms=d.rooms||[];M.metrics=d.metrics||M.metrics;
    M.sessions=new Map(d.sessions.map(s=>[s.sid,s]));onChange()});
  es.addEventListener("session",e=>{const d=JSON.parse(e.data);off(d);M.sessions.set(d.session.sid,d.session);onChange()});
  es.addEventListener("gone",e=>{const d=JSON.parse(e.data);off(d);M.sessions.delete(d.sid);onChange()});
  es.addEventListener("metrics",e=>{M.metrics=JSON.parse(e.data);onChange(true)});
  es.addEventListener("config",e=>{const d=JSON.parse(e.data);if(d.cfg)Object.assign(M.cfg,d.cfg);M.site=d.site||[];M.rooms=d.rooms||[];onChange()});
}

/* ---------- rooms: a colour per room (the mascot is tinted with it) ---------- */
const ROOMCOL=[
  {body:"#8fd9b6",belly:"#b4ecd2",ac:"#34c9a6"},{body:"#8fb8ff",belly:"#bcd5ff",ac:"#4f9dff"},
  {body:"#ffb38f",belly:"#ffd2ba",ac:"#ff8a4d"},{body:"#d4a8ff",belly:"#e6cdff",ac:"#b48cff"},
  {body:"#ffd36b",belly:"#ffe7a8",ac:"#f2b705"},{body:"#ff9fc0",belly:"#ffc7da",ac:"#ff5c8a"},
  {body:"#8fe3ee",belly:"#c0f2f8",ac:"#2cc5d8"},{body:"#c6e07a",belly:"#e0efae",ac:"#9ccc3a"},
];
const CONTROLCOL={body:"#ffe08a",belly:"#fff0c2",ac:"#ffc83d"};
const LOBBYCOL={body:"#b9c0cc",belly:"#d9dde4",ac:"#8a93a9"};
function roomColor(slug){
  if(slug==="lobby")return LOBBYCOL;
  if(slug==="control")return CONTROLCOL;
  const i=M.rooms.filter(r=>r.slug!=="lobby"&&r.slug!=="control").findIndex(r=>r.slug===slug);
  return i<0?LOBBYCOL:ROOMCOL[i%ROOMCOL.length];
}
function roomTitle(slug){const r=M.rooms.find(r=>r.slug===slug);return r?r.title:slug}

/* ---------- boxes ---------- */
const BOXCOL=["#7ec8ff","#c39bff","#76e08f","#ffb454","#d9c8a0","#ff8fa8","#6fdad0","#e0e07a"];
function boxes(){
  const top=M.site.filter(b=>!b.parent).map(b=>({id:b.id,label:b.label,kind:b.kind,generic:false,
    nodes:M.site.filter(n=>n.parent===b.id)}));
  const have=new Set(M.site.map(b=>b.id));
  const add=id=>{if(id&&!have.has(id)){have.add(id);top.push({id,label:id.replace(/^host:/,""),kind:"generic",generic:true,nodes:[]})}};
  for(const s of M.sessions.values()){add(station(s.home||"host:"+(s.host||"unknown")));for(const a of s.agents)for(const u of a.boxes||[])add(station(u.box))}
  top.forEach((b,i)=>b.color=BOXCOL[i%BOXCOL.length]);
  return top;
}
function loadOf(id){
  const m=M.metrics.boxes&&M.metrics.boxes[id];
  if(!m||!M.metrics.ts||nowS()-M.metrics.ts>45)return {nodata:true};
  if(m.up===false)return {down:true};
  if(m.nodata)return {nodata:true};
  return m;
}
/* every agent with what it is doing and which boxes it uses; per box, who runs and who queues */
const station=id=>{const b=M.site.find(x=>x.id===id);return b&&b.parent?b.parent:id}; // a node is drawn inside its cluster's station
function derive(){
  const now=nowS(),out=[];
  for(const s of M.sessions.values()){
    const home=station(s.home||"host:"+(s.host||"unknown"));
    for(const a of s.agents){
      const st=shown(a,now),cx=a.ctx,lvl=cx?lvlOf(Math.min(1,cx.n/cx.limit)):0;
      out.push({key:s.sid+"/"+a.aid,sid:s.sid,aid:a.aid,main:a.main,type:a.type,project:s.label,room:s.room||"lobby",
        host:s.host,home,state:st,since:(a.state==="tool"&&a.tool)?a.tool.started:a.since,lvl,reset:cx?cx.reset:0,created:s.created,
        waitS:a.wait,uses:(a.boxes||[]).map(u=>({box:station(u.box),since:u.since,waiting:now-u.since>=M.cfg.long_tool,queued:false,stalled:false}))});
    }
  }
  const by={};
  for(const ag of out)for(const u of ag.uses)(by[u.box]=by[u.box]||[]).push([ag,u]);
  const kinds=Object.fromEntries(M.site.map(b=>[b.id,b.kind]));
  for(const id in by){
    by[id].sort((x,y)=>x[1].since-y[1].since);
    const down=loadOf(id).down;
    by[id].forEach(([ag,u],i)=>{if(kinds[id]==="gpu"&&i>0)u.queued=true;if(down)u.stalled=true});
  }
  out.sort((p,q)=>p.created-q.created||(p.main?-1:1)-(q.main?-1:1)||p.aid.localeCompare(q.aid));
  return {agents:out,by};
}

/* ---------- mascots placed in the scene ---------- */
const MASC_ANCHOR=[58,68]; // the floor point under the chair, inside the 120x76 mascot canvas
const HOLD=600,GRACE=450;
function poseOf(l,raw,ms){ // keeps a tool pose briefly so quick tool/thinking flips do not strobe
  const h=l.hold||(l.hold={pose:raw,since:ms,leave:0});
  if(raw==="tool"){h.leave=0;if(h.pose!=="tool"){h.pose="tool";h.since=ms}return "tool"}
  if(h.pose==="tool"&&raw==="inference"){if(!h.leave)h.leave=ms;if(ms<h.since+HOLD||ms<h.leave+GRACE)return "tool"}
  h.pose=raw;h.since=ms;h.leave=0;return raw;
}
let ACTIVE="";const setActive=p=>{ACTIVE=p};
function pruneMascots(prefix,live){for(const k of [...MASCOTS.keys()])if(k.startsWith(prefix)&&!live.has(k))MASCOTS.delete(k)}
let MQ=1;
function mascotQuality(q){MQ=q;for(const m of MASCOTS.values())if(m.q!==q){m.q=q;mkMascot(m.cv,1.5*q)}}
const MASCOTS=new Map(); // key -> {fo, cv, state, lvl, tint, scale}
function mascotFor(key,tint,scale){
  let m=MASCOTS.get(key);
  if(!m){
    const fo=document.createElementNS(SVGNS,"foreignObject");fo.setAttribute("width",W);fo.setAttribute("height",Hh);
    fo.style.overflow="visible";
    const cv=document.createElementNS("http://www.w3.org/1999/xhtml","canvas");cv.style.cssText="width:100%;height:100%;display:block";
    fo.appendChild(cv);mkMascot(cv,1.5*MQ);
    m={q:MQ,key,fo,cv,state:"idle",lvl:0,f:0,tint,scale:scale||1,sweep:null,reset:undefined};MASCOTS.set(key,m);
  }
  m.tint=tint;m.scale=scale||1;return m;
}
function putMascot(parent,m,x,y){ // x,y: the floor point under the chair
  const sc=m.scale;
  m.fo.setAttribute("x",f1(x-MASC_ANCHOR[0]*sc));m.fo.setAttribute("y",f1(y-MASC_ANCHOR[1]*sc));
  m.fo.setAttribute("width",f1(W*sc));m.fo.setAttribute("height",f1(Hh*sc));
  parent.appendChild(m.fo);
}
function updateMascot(m,ag,now){
  m.state=ag.state;
  m.f=ag.state==="long_tool"?clamp((now-ag.since-M.cfg.long_tool)/Math.max(1,M.cfg.very_long_tool-M.cfg.long_tool),0,1):0;
  if(m.lvl!==undefined&&m.reset!==undefined&&ag.reset>0&&m.reset!==ag.reset&&now-ag.reset<10&&m.lvl>0)m.sweep={t0:performance.now(),from:m.lvl};
  m.lvl=ag.lvl;m.reset=ag.reset;
}
let lastDraw=0;
function drawMascots(ts){
  if(document.hidden||ts-lastDraw<(REDUCED?500:40))return;
  lastDraw=ts;
  for(const m of MASCOTS.values()){
    if(!m.fo.isConnected||!m.key.startsWith(ACTIVE))continue;
    let sweep=null;
    if(m.sweep){const p=(ts-m.sweep.t0)/1500;if(p>=1||REDUCED)m.sweep=null;else sweep={from:m.sweep.from,p}}
    TINT=m.tint;
    drawMascot(m.cv,poseOf(m,m.state,ts),ts,{f:m.f,lvl:m.lvl,sweep});
  }
  TINT=null;
}
function frameLoop(extra){
  const f=ts=>{drawMascots(ts);if(extra)extra(ts);requestAnimationFrame(f)};
  requestAnimationFrame(f);
}

/* ---------- small drawing parts ---------- */
function defs(svg){
  const d=S("defs",null,svg);
  for(const [id,c] of [["glowG","#7dff9a"],["glowH","#ff7a45"],["glowB","#6ab4ff"]]){
    const g=S("radialGradient",{id},d);S("stop",{offset:"0","stop-color":c,"stop-opacity":".95"},g);S("stop",{offset:"1","stop-color":c,"stop-opacity":"0"},g);
  }
  const mk=S("marker",{id:"arr",viewBox:"0 0 6 6",refX:"5",refY:"3",markerWidth:"5",markerHeight:"5",orient:"auto"},d);S("path",{d:"M0,0 L6,3 L0,6 z",fill:"context-stroke"},mk);
  return d;
}
function fan(parent,cx,cy,r,color){
  const g=S("g",null,parent);
  S("circle",{cx,cy,r:r+1.2,fill:"#10131a",stroke:"#3a4150","stroke-width":1},g);
  const b=S("g",{class:"fan off"},g);
  for(let i=0;i<4;i++){S("ellipse",{cx:cx+Math.cos(i*Math.PI/2)*r*.5,cy:cy+Math.sin(i*Math.PI/2)*r*.5,rx:r*.5,ry:r*.2,fill:color||"#8a93a9",
    transform:`rotate(${i*90} ${cx+Math.cos(i*Math.PI/2)*r*.5} ${cy+Math.sin(i*Math.PI/2)*r*.5})`},b)}
  S("circle",{cx,cy,r:r*.2,fill:"#10131a"},b);
  return {g,blades:b,set(cpu,off){
    if(off||cpu==null||cpu<.02){b.setAttribute("class","fan off");return}
    b.setAttribute("class","fan");b.style.setProperty("--d",(2.6-2.35*clamp(cpu,0,1)).toFixed(2)+"s");
    b.querySelectorAll("ellipse").forEach(e=>e.setAttribute("fill",mix("#8a93a9",heat(cpu),.55)));
  }};
}
function shimmer(parent,cx,cy,w){ // heat haze above a hot box
  const g=S("g",{class:"shim"},parent);
  for(let i=0;i<3;i++){const x=cx+(i-1)*w/3;S("path",{d:`M${f1(x)},${f1(cy)} q-3,-5 0,-9 t0,-9`,fill:"none",stroke:"#ffb27a","stroke-width":1.6,"stroke-linecap":"round"},g)}
  return {g,set(f){const o=clamp((f-.55)/.35,0,1)*.55;g.style.setProperty("--o",o.toFixed(2));g.style.display=o>0.02?"":"none"}};
}
function tank(parent,cx,by,w,h,color,label){ // glass cylinder that fills
  const g=S("g",null,parent),x=cx-w/2;
  S("ellipse",{cx,cy:by,rx:w/2,ry:3,fill:"#0c0f14",stroke:"#4a5265"},g);
  const fillClip=S("g",null,g);
  const body=S("rect",{x,y:by-h,width:w,height:h,fill:"#0f1219"},fillClip);
  const fill=S("rect",{x,y:by-h,width:w,height:h,fill:color,class:"tankfill",opacity:".85"},fillClip);
  fill.style.transform="scaleY(0)";
  S("rect",{x,y:by-h,width:w,height:h,fill:"none",stroke:"#6a7388","stroke-width":1.2},g);
  S("ellipse",{cx,cy:by-h,rx:w/2,ry:3,fill:"#222833",stroke:"#6a7388","stroke-width":1.2},g);
  S("rect",{x:x+2,y:by-h+2,width:2,height:h-5,fill:"#fff",opacity:".18"},g);
  return {g,set(f,txt){fill.style.transform="scaleY("+clamp(f==null?0:f,0,1).toFixed(3)+")";fill.setAttribute("fill",f==null?"#4a5160":color);}};
}
/* a hose that carries incoming network traffic: dashes flow faster and thicker the more is received */
function hose(parent,d,color){
  const g=S("g",null,parent);
  S("path",{d,fill:"none",stroke:"#262b36","stroke-width":8,"stroke-linecap":"round","stroke-linejoin":"round"},g);
  S("path",{d,fill:"none",stroke:"#3a4150","stroke-width":5,"stroke-linecap":"round","stroke-linejoin":"round"},g);
  const fl=S("path",{d,fill:"none",stroke:color||"#6ab4ff","stroke-width":3,"stroke-linecap":"round","stroke-dasharray":"2 10",class:"flow",opacity:0},g);
  return {g,set(rx){
    const f=rx==null||rx<5e4?0:clamp(Math.log10(rx/5e4)/3,0,1);
    fl.setAttribute("opacity",f===0?0:(.35+.65*f).toFixed(2));
    fl.setAttribute("stroke-width",(2+3.5*f).toFixed(1));
    fl.setAttribute("stroke-dasharray",f>.5?"4 7":"2 12");
    fl.style.setProperty("--d",(2.2-1.9*f).toFixed(2)+"s");
    fl.setAttribute("class",f===0?"":"flow");
  }};
}
function plate(parent,cx,y,lines,minw,K){ // text plate; lines=[{t,fill,size,bold,mono}]
  const g=S("g",null,parent);
  if(K&&K!==1)g.setAttribute("transform",`translate(${f1(cx)},${f1(y)}) scale(${K}) translate(${f1(-cx)},${f1(-y)})`);
  const cw=s=>s*0.58;
  let w=Math.max(minw||0,...lines.map(l=>l.t.length*cw(l.size||11)))+16;
  const h=lines.reduce((a,l)=>a+(l.size||11)+3.5,0)+6;
  const r=S("rect",{x:f1(cx-w/2),y:f1(y),width:f1(w),height:f1(h),rx:5,fill:"#0f1115",opacity:.86,stroke:"#2f3542"},g);
  let yy=y+3;const ts=[];
  for(const l of lines){yy+=(l.size||11)+1;ts.push(S("text",{x:cx,y:f1(yy),"text-anchor":"middle","font-size":l.size||11,fill:l.fill||"#a4abb9","font-weight":l.bold?700:400,class:l.mono?"mono":""},g,l.t));yy+=2.5}
  return {g,rect:r,lines:ts,setLine(i,t,fill){ts[i].textContent=t;if(fill)ts[i].setAttribute("fill",fill)}};
}
function zzz(parent,x,y){
  const g=S("g",{class:"zz"},parent);
  [["z",0,0,10],["z",7,-7,13],["Z",14,-15,16]].forEach(([t,dx,dy,s])=>S("text",{x:x+dx,y:y+dy,"font-size":s,"font-weight":700,fill:"#a4abb9"},g,t));
  return g;
}

/* ---------- box sprites ----------
   draw(kind)(parent, gx, gy) -> {w,d,h, top:[x,y] (top-centre), front:[x,y] (floor, front-centre),
   update(load, nodeLoads)}. (gx,gy) is the back corner of the footprint. */
const METAL={t:"#5b6478",l:"#454c5e",r:"#343a49",s:"#262b36"};
const BEIGE={t:"#d9cfb4",l:"#bdb298",r:"#9b917a",s:"#6f6754"};
const DESK={t:"#586075",l:"#434a5b",r:"#333949",s:"#262b36"};
function mkSprite(kind,parent,gx,gy,id,nodes){
  const g=S("g",{"data-box":id},parent),body=S("g",{class:"body"},g);
  const spr={g,body,kind,id,nodeCount:nodes,update(){}};
  const B=SPRITES[kind]||SPRITES.generic;
  B(spr,body,gx,gy);
  const orig=spr.update;
  spr.update=(L,nodes)=>{
    g.classList.toggle("down",!!L.down);g.classList.toggle("nodata",!!L.nodata);
    if(spr.zz)spr.zz.style.display=L.down?"":"none";
    orig(L,nodes||[]);
  };
  return spr;
}
const SPRITES={
laptop(spr,g,gx,gy){
  const w=2.4,d=1.8;Object.assign(spr,{w,d,h:46});
  diamond(g,gx-.15,gy-.15,w+.3,d+.3,0,"#262b36","#3a4150");
  const desk=prism(g,gx,gy,w,d,12,0,DESK);
  const fn=onR(g,gx,gy,w,d,12,0),fr=fan(fn,d*16,6,4.5);
  prism(g,gx+.45,gy+.55,1.5,1.0,3.5,12,{t:"#9aa3b5",l:"#7b8497",r:"#626b7d",s:"#3a4150"});
  // screen standing at the back of the base, facing us: 1.5 tiles wide, 30px tall
  const sc=onL(g,gx+.45,gy+.55,1.5,0,34,15.5);
  S("rect",{x:0,y:0,width:48,height:34,rx:2,fill:"#1a1f29",stroke:"#8a93a9","stroke-width":1.4},sc);
  S("rect",{x:3,y:3,width:42,height:28,fill:"#0c1017"},sc);
  const bars=[0,1,2,3].map(i=>S("rect",{x:6,y:6+i*6,width:10,height:3,fill:"#4f9dff"},sc));
  spr.top=P(gx+w/2,gy+d/2,52);spr.front=P(gx+w/2,gy+d,0);
  const sh=shimmer(g,P(gx+w/2,gy+d/2,52)[0],P(gx+w/2,gy+d/2,52)[1],30);
  const tk=tank(g,P(gx+w+.45,gy+.5,0)[0],P(gx+w+.45,gy+.5,0)[1]+8,12,26,"#7ec8ff","mem");
  spr.tank=tk;
  spr.update=L=>{
    const c=L.cpu;fr.set(c,L.down);sh.set(c||0);
    bars.forEach((b,i)=>{b.setAttribute("width",f1(L.down||c==null?3:6+34*clamp((c||0)*(1.1-i*.18)+.05,0,1)));b.setAttribute("fill",heat(c||0))});
    tk.set(L.mem,"mem "+pct(L.mem));
  };
},
server(spr,g,gx,gy){
  const w=2.6,d=2.2;Object.assign(spr,{w,d,h:64});
  diamond(g,gx-.15,gy-.15,w+.3,d+.3,0,"#262b36","#3a4150");
  const t={x:gx+.45,y:gy+.4,w:1.6,d:1.4,h:62};
  prism(g,t.x,t.y,t.w,t.d,t.h,0,METAL);
  const f=onL(g,t.x,t.y,t.w,t.d,t.h,0);
  S("rect",{x:4,y:4,width:43,height:6,rx:2,fill:"#20252f"},f);
  const leds=[];
  for(let i=0;i<3;i++){S("rect",{x:5,y:14+i*13,width:41,height:10,rx:2,fill:"#181c24",stroke:"#2d3340"},f);
    leds.push(S("circle",{cx:41,cy:19+i*13,r:2.2,fill:"#2a303c"},f));S("rect",{x:9,y:17+i*13,width:20,height:4,fill:"#232833"},f)}
  for(let i=0;i<4;i++)S("rect",{x:6,y:53+i*2.6,width:39,height:1.2,fill:"#1c2029"},f);
  const fr=fan(onR(g,t.x,t.y,t.w,t.d,t.h,0),22,36,13);
  spr.top=P(t.x+t.w/2,t.y+t.d/2,t.h);spr.front=P(gx+w/2,gy+d,0);
  const sh=shimmer(g,spr.top[0],spr.top[1]-4,36);
  const tk=tank(g,P(gx+w+.5,gy+.7,0)[0],P(gx+w+.5,gy+.7,0)[1]+8,12,28,"#c39bff","mem");
  spr.tank=tk;
  spr.update=L=>{
    const c=L.cpu;fr.set(c,L.down);sh.set(c||0);
    const n=L.down||c==null?0:Math.ceil(clamp(c,0,1)*3-.05);
    leds.forEach((l,i)=>l.setAttribute("fill",i<n?heat(c):"#2a303c"));
    tk.set(L.mem,"mem "+pct(L.mem));
  };
  spr.zz=zzz(g,spr.top[0]+6,spr.top[1]-6);
},
gpu(spr,g,gx,gy){
  const w=2.8,d=2.4;Object.assign(spr,{w,d,h:66});
  diamond(g,gx-.15,gy-.15,w+.3,d+.3,0,"#262b36","#3a4150");
  const t={x:gx+.35,y:gy+.35,w:2.0,d:1.5,h:64};
  prism(g,t.x,t.y,t.w,t.d,t.h,0,{t:"#4d5468",l:"#363c4c",r:"#292e3b",s:"#1d212b"});
  const f=onL(g,t.x,t.y,t.w,t.d,t.h,0);
  S("rect",{x:5,y:6,width:54,height:42,rx:3,fill:"#0a0d12",stroke:"#566077","stroke-width":1.4},f);
  const glow=S("ellipse",{cx:32,cy:27,rx:30,ry:19,fill:"url(#glowG)",class:"glowc",opacity:0},f);
  S("rect",{x:9,y:17,width:46,height:20,rx:2,fill:"#1e3a2e",stroke:"#3d6b55"},f);
  const f1_=fan(f,23,27,8,"#9aa3b5"),f2=fan(f,42,27,8,"#9aa3b5");
  const rgb=S("rect",{x:9,y:38,width:46,height:2.6,fill:"#34c9a6"},f);
  for(let i=0;i<5;i++)S("rect",{x:8+i*10,y:53,width:8,height:2,fill:"#232833"},f);
  const fr=fan(onR(g,t.x,t.y,t.w,t.d,t.h,0),22,40,10);
  spr.top=P(t.x+t.w/2,t.y+t.d/2,t.h);spr.front=P(gx+w/2,gy+d,0);
  const sh=shimmer(g,spr.top[0],spr.top[1]-4,40);
  const q=P(gx+w+.55,gy+.5,0);
  const tk=tank(g,q[0],q[1]+10,14,40,"#ff9f43","vram");
  spr.tank=tk;
  const q2=P(gx-.7,gy+d-.2,0);
  spr.update=L=>{
    const u=L.gpu;
    glow.setAttribute("opacity",u==null||L.down?0:clamp(u,0,1).toFixed(2));
    glow.setAttribute("fill",u>.8?"url(#glowH)":"url(#glowG)");
    f1_.set(u,L.down);f2.set(u,L.down);fr.set(L.cpu,L.down);sh.set(Math.max(u||0,L.cpu||0));
    rgb.setAttribute("fill",u==null?"#3a4150":heat(u));
    tk.set(L.vram,"vram "+pct(L.vram));
  };
  spr.zz=zzz(g,spr.top[0]+6,spr.top[1]-6);
},
cluster(spr,g,gx,gy,n){
  const nodes=Math.max(2,Math.min(6,(spr.nodeCount||3)));
  const w=2.8,d=1.8,bh=21,h=14+nodes*bh+8;Object.assign(spr,{w,d,h});
  diamond(g,gx-.15,gy-.15,w+.3,d+.3,0,"#262b36","#3a4150");
  const t={x:gx+.1,y:gy+.1,w:2.6,d:1.6};
  prism(g,t.x,t.y,t.w,t.d,h,0,{t:"#566077",l:"#3b4252",r:"#2b303d",s:"#1d212b"});
  const f=onL(g,t.x,t.y,t.w,t.d,h,0);
  S("rect",{x:4,y:4,width:75,height:7,rx:2,fill:"#20252f"},f);
  const podTxt=S("text",{x:76,y:10,"text-anchor":"end","font-size":6.5,fill:"#a4abb9",class:"mono"},f,"");
  const blades=[];
  for(let i=0;i<nodes;i++){
    const y=14+i*bh,b=S("g",null,f);
    S("rect",{x:4,y,width:75,height:bh-3,rx:2,fill:"#12151c",stroke:"#2d3340"},b);
    const fr=fan(b,14,y+(bh-3)/2,6);
    const segs=[];for(let k=0;k<8;k++)segs.push(S("rect",{x:26+k*4.4,y:y+4,width:3.4,height:bh-11,fill:"#2a303c"},b));
    const pods=[];for(let k=0;k<3;k++)pods.push(S("rect",{x:63+k*5.4,y:y+bh/2-4,width:4,height:4.5,fill:"#2a303c"},b));
    const more=S("text",{x:78,y:y+bh-5,"text-anchor":"end","font-size":5.6,fill:"#a4abb9",class:"mono"},b,"");
    blades.push({fr,segs,pods,more});
  }
  spr.top=P(t.x+t.w/2,t.y+t.d/2,h);spr.front=P(gx+w/2,gy+d,0);
  const sh=shimmer(g,spr.top[0],spr.top[1]-4,50);
  spr.update=(L,nl)=>{
    podTxt.textContent=L.pods==null?"":L.pods+" pods";
    sh.set(L.cpu||0);
    blades.forEach((b,i)=>{
      const nd=nl[i]||{nodata:true},c=nd.down?null:nd.cpu;
      b.fr.set(c,nd.down);
      const n=c==null?0:Math.round(clamp(c,0,1)*8);
      b.segs.forEach((s,k)=>s.setAttribute("fill",k<n?heat(k/7):"#2a303c"));
      const p=nd.pods||0;
      b.pods.forEach((s,k)=>s.setAttribute("fill",k<p?"#ffb454":"#2a303c"));
      b.more.textContent=p>3?"+"+(p-3):"";
    });
  };
},
legacy(spr,g,gx,gy){
  const w=2.0,d=2.2;Object.assign(spr,{w,d,h:46});
  diamond(g,gx-.15,gy-.15,w+.3,d+.3,0,"#262b36","#3a4150");
  const t={x:gx+.35,y:gy+.3,w:1.4,d:1.7,h:44};
  prism(g,t.x,t.y,t.w,t.d,t.h,0,BEIGE);
  const f=onL(g,t.x,t.y,t.w,t.d,t.h,0);
  S("rect",{x:6,y:7,width:32,height:5,rx:1,fill:"#8f866f"},f);S("rect",{x:9,y:9,width:20,height:1.6,fill:"#2b2820"},f);
  S("rect",{x:6,y:17,width:32,height:5,rx:1,fill:"#8f866f"},f);
  const led=S("circle",{cx:12,cy:30,r:2.2,fill:"#2a303c"},f);
  S("circle",{cx:30,cy:31,r:5,fill:"#a99f86",stroke:"#6f6754"},f);
  for(let i=0;i<5;i++)S("rect",{x:6,y:36+i*1.8,width:32,height:.9,fill:"#7e755f"},f);
  const fr=fan(onR(g,t.x,t.y,t.w,t.d,t.h,0),26,24,9,"#b7ad92");
  spr.top=P(t.x+t.w/2,t.y+t.d/2,t.h);spr.front=P(gx+w/2,gy+d,0);
  const sh=shimmer(g,spr.top[0],spr.top[1]-4,26);
  const tk=tank(g,P(gx+w+.5,gy+.7,0)[0],P(gx+w+.5,gy+.7,0)[1]+8,11,22,"#d9c8a0","mem");
  spr.tank=tk;
  spr.update=L=>{
    fr.set(L.cpu,L.down);sh.set(L.cpu||0);
    led.setAttribute("fill",L.down?"#2a303c":L.cpu==null?"#6b7488":"#7dff9a");
    tk.set(L.mem,"mem "+pct(L.mem));
  };
  spr.zz=zzz(g,spr.top[0]+4,spr.top[1]-4);
},
generic(spr,g,gx,gy){
  const w=1.8,d=1.8;Object.assign(spr,{w,d,h:40});
  diamond(g,gx-.15,gy-.15,w+.3,d+.3,0,"#262b36","#3a4150");
  const t={x:gx+.25,y:gy+.25,w:1.3,d:1.3,h:38};
  prism(g,t.x,t.y,t.w,t.d,t.h,0,METAL);
  const f=onL(g,t.x,t.y,t.w,t.d,t.h,0);
  S("rect",{x:5,y:6,width:32,height:8,rx:2,fill:"#181c24"},f);S("rect",{x:5,y:18,width:32,height:8,rx:2,fill:"#181c24"},f);
  const led=S("circle",{cx:33,cy:10,r:2,fill:"#2a303c"},f);
  const fr=fan(onR(g,t.x,t.y,t.w,t.d,t.h,0),18,22,9);
  spr.top=P(t.x+t.w/2,t.y+t.d/2,t.h);spr.front=P(gx+w/2,gy+d,0);
  const sh=shimmer(g,spr.top[0],spr.top[1]-4,24);
  const tk=tank(g,P(gx+w+.45,gy+.6,0)[0],P(gx+w+.45,gy+.6,0)[1]+8,11,22,"#8a93a9","mem");
  spr.tank=tk;
  spr.update=L=>{fr.set(L.cpu,L.down);sh.set(L.cpu||0);led.setAttribute("fill",L.cpu==null?"#6b7488":heat(L.cpu));tk.set(L.mem,"mem "+pct(L.mem))};
  spr.zz=zzz(g,spr.top[0]+4,spr.top[1]-4);
},
};
SPRITES.node=SPRITES.generic;
/* the text under a box: name, then the numbers that matter for its kind */
function boxLines(b,L,nl){
  const base=[{t:b.label,bold:true,size:12,fill:"#e6e8ee"}];
  if(L.down)return base.concat([{t:"asleep / unreachable",fill:"#a4abb9",size:10.5}]);
  if(L.nodata)return base.concat([{t:"no data",fill:"#6f7788",size:10.5}]);
  const m=[];
  if(b.kind==="gpu")m.push({t:"gpu "+pct(L.gpu)+"  vram "+pct(L.vram),mono:true,fill:L.gpu>.8?"#ff9f43":"#a4abb9"});
  if(b.kind==="cluster"){
    m.push({t:"pods "+(L.pods==null?"--":L.pods)+"  cpu "+pct(L.cpu),mono:true});
    (b.nodes||[]).forEach((n,i)=>{const x=nl[i]||{};m.push({t:n.label+" "+(x.down?"asleep":x.nodata?"--":pct(x.cpu)+" "+(x.pods||0)+"p"),mono:true,size:10,fill:x.cpu>.7?"#ff9f43":"#8a93a9"})});
  }else m.push({t:"cpu "+pct(L.cpu)+"  mem "+pct(L.mem),mono:true});
  if(L.rx!=null&&L.rx>=2e5)m.push({t:"in "+rate(L.rx),mono:true,fill:"#6ab4ff",size:10.5});
  return base.concat(m);
}
function boxTitle(b,L){
  if(L.down)return b.label+": asleep / unreachable";
  if(L.nodata)return b.label+": no data";
  return [b.label,"cpu "+pct(L.cpu),"mem "+pct(L.mem),L.gpu!=null?"gpu "+pct(L.gpu)+"  vram "+pct(L.vram):"",L.rx!=null?"in "+rate(L.rx):"",L.pods!=null?"pods "+L.pods:""].filter(Boolean).join("\n");
}
function nodeLoads(b){return (b.nodes||[]).map(n=>loadOf(n.id))}
function spriteKind(b){return b.kind==="node"?"generic":b.kind}

/* hover tooltip */
function tip(){
  let t=$("#tip");if(!t){t=document.createElement("div");t.id="tip";document.body.appendChild(t)}
  return {show(txt,ev){t.textContent=txt;t.style.display="block";t.style.left=Math.min(innerWidth-330,ev.clientX+14)+"px";t.style.top=(ev.clientY+14)+"px"},hide(){t.style.display="none"}};
}

/* fit an svg's viewBox around the scene's bounding box with a margin */
function fit(svg,box,pad){
  pad=pad||24;
  svg.setAttribute("viewBox",`${f1(box.x0-pad)} ${f1(box.y0-pad)} ${f1(box.x1-box.x0+2*pad)} ${f1(box.y1-box.y0+2*pad)}`);
  svg.setAttribute("preserveAspectRatio","xMidYMid meet");
}
class Box{constructor(){this.x0=1e9;this.y0=1e9;this.x1=-1e9;this.y1=-1e9}
  add(x,y){this.x0=Math.min(this.x0,x);this.x1=Math.max(this.x1,x);this.y0=Math.min(this.y0,y);this.y1=Math.max(this.y1,y)}
  addP(p){this.add(p[0],p[1])}}

/* crate and hourglass glyphs, bezier point */
function bez(a,b,c,d,t){const u=1-t;return [u*u*u*a[0]+3*u*u*t*b[0]+3*u*t*t*c[0]+t*t*t*d[0],u*u*u*a[1]+3*u*u*t*b[1]+3*u*t*t*c[1]+t*t*t*d[1]]}
function crate(parent,color){
  const g=S("g",null,parent);
  S("polygon",{points:"-5,-2 0,-4.5 5,-2 0,0.5",fill:mix(color,"#ffffff",.35),stroke:"#14161b","stroke-width":.6},g);
  S("polygon",{points:"-5,-2 0,0.5 0,6 -5,3.5",fill:color,stroke:"#14161b","stroke-width":.6},g);
  S("polygon",{points:"5,-2 0,0.5 0,6 5,3.5",fill:shade(color,.7),stroke:"#14161b","stroke-width":.6},g);
  return g;
}
function hourglass(parent,x,y,color){
  const g=S("g",{transform:`translate(${f1(x)},${f1(y)})`},parent);
  S("path",{d:"M-3.5,-5 H3.5 L0,0 L3.5,5 H-3.5 L0,0 Z",fill:"none",stroke:color,"stroke-width":1.2,"stroke-linejoin":"round"},g);
  S("path",{d:"M-2,-4 H2 L0,-1 Z",fill:color,class:"sand"},g);
  return g;
}
