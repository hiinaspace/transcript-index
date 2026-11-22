"use strict";
/* Layout "machines": machines are places. Every box is a station (a platform with the machine on it).
   Agents sit at the station they run on; work sent to another box shows up there as a small ghost
   of the agent with a crate. The room is the mascot's colour, its banner and the tile under it. */
function LayoutMachines(ctx){
const {svg,TIP,stage}=ctx;
const LAY={};for(const k of ["floor","routes","boxes","agents","over"])LAY[k]=S("g",{id:"b-"+k},ctx.g);
const key=document.createElement("div");
key.style.cssText="position:absolute;left:16px;top:12px;font-size:12px;color:#a4abb9;line-height:1.7;pointer-events:none;display:none";
stage.appendChild(key);
const targets=[];

let sig="",R=null;
const inside=(dx,dy,s)=>Math.abs(dx)/(32*s)+Math.abs(dy)/(16*s)<=1;
const TOP_KINDS=new Set(["gpu","cluster"]);

function stationPlan(b,seatAgents,docks){
  const out={seats:[],docks:[]};
  const n=seatAgents.length;
  if(n){
    const rows=Math.ceil(n/3),per=Math.ceil(n/rows);let i=0;
    for(let r=0;r<rows;r++){
      const m=Math.min(per,n-i);
      for(let k=0;k<m;k++,i++){const ag=seatAgents[i];out.seats.push({ag,dx:(k-(m-1)/2)*134,dy:34+r*124,sc:ag.main?1:.84})}
    }
  }
  const dn=docks.length,dock0=n?34+(Math.ceil(n/3)-1)*124+84:50;
  if(dn){
    const per=4;
    docks.forEach((d,i)=>{const r=Math.floor(i/per),m=Math.min(per,dn-r*per),k=i%per;
      out.docks.push({d,dx:(k-(m-1)/2)*98,dy:dock0+r*84})});
  }
  let s=6;
  const pts_=[...out.seats.map(q=>[q.dx,q.dy,62,56]),...out.docks.map(q=>[q.dx,q.dy,40,50])];
  while(s<20&&!pts_.every(([x,y,hw,up])=>inside(x-hw,y+14,s)&&inside(x+hw,y+14,s)&&inside(x,y-up*0.3,s)))s+=.25;
  out.s=s;return out;
}

function build(D,bx){
  clear();
  const bb=new Box();
  R={bb,st:new Map(),seats:new Map(),links:[],ghosts:[]};targets.length=0;
  // which agents sit where, which are sent where
  const here=new Map(bx.map(b=>[b.id,[]])),docks=new Map(bx.map(b=>[b.id,[]]));
  for(const a of D.agents)(here.get(a.home)||[]).push(a);
  for(const id in D.by)for(const [ag,u] of D.by[id])(docks.get(id)||[]).push({ag,u,key:ag.key});
  const plans=bx.map(b=>Object.assign({b},stationPlan(b,here.get(b.id)||[],docks.get(b.id)||[])));
  const tiers=[plans.filter(p=>TOP_KINDS.has(p.b.kind)),plans.filter(p=>!TOP_KINDS.has(p.b.kind))];
  const sT=Math.max(0,...tiers[0].map(p=>p.s)),sB=Math.max(0,...tiers[1].map(p=>p.s));
  const cyT=0,cyB=tiers[0].length?cyT+16*(sT+sB)+150:0;
  tiers.forEach((tr,ti)=>{
    const wTot=tr.reduce((a,p)=>a+64*p.s,0)+(tr.length-1)*56;
    let x=-wTot/2;
    for(const p of tr){p.cx=x+32*p.s;p.cy=ti?cyB:cyT;x+=64*p.s+56}
  });
  for(const p of plans.slice().sort((a,b)=>a.cy-b.cy||a.cx-b.cx))drawStation(p,bb);
  // routes + ghosts
  const seats=[...R.seats.values()];
  for(const p of plans)for(const dk of p.docks){
    const from=R.seats.get(dk.d.key);if(!from)continue;
    const g=R.stationDock(p,dk);
    R.ghosts.push(g);
    drawRoute(from,g,dk.d.u,dk.d.ag);
  }
  seats.sort((a,b)=>a.y-b.y);
  const live=new Set();
  for(const sd of seats){
    const a=sd.ag,col=roomColor(a.room),m=mascotFor("B:"+a.key,col,sd.sc);live.add("B:"+a.key);
    const gg=S("g",{class:"lk","data-k":a.key},LAY.agents);putMascot(gg,m,sd.x,sd.y);sd.m=m;
    S("rect",{x:f1(sd.x-60*sd.sc),y:f1(sd.y-70*sd.sc),width:f1(120*sd.sc),height:f1(78*sd.sc),fill:"transparent"},gg);
    gg.addEventListener("mouseenter",()=>focus(a.key));gg.addEventListener("mouseleave",()=>focus(null));
    // banner: a pole with the room's pennant
    const bg=S("g",{class:"lk","data-k":a.key},LAY.over),bx0=sd.x+50*sd.sc,by0=sd.y-2;
    S("line",{x1:bx0,y1:by0,x2:bx0,y2:by0-58*sd.sc,stroke:"#8a93a9","stroke-width":1.5},bg);
    S("polygon",{points:`${f1(bx0)},${f1(by0-58*sd.sc)} ${f1(bx0+32)},${f1(by0-51*sd.sc)} ${f1(bx0)},${f1(by0-43*sd.sc)}`,fill:col.ac},bg);
    S("text",{x:bx0+2,y:by0-47*sd.sc,"font-size":7,"font-weight":800,fill:"#101217"},bg,clip(roomTitle(a.room),5).toUpperCase());
    sd.pl=plate(LAY.over,sd.x,sd.y+13,[{t:"",bold:true,size:sd.sc<1?10.5:12,fill:"#e6e8ee"},{t:"",size:10,mono:true}],sd.sc<1?100:122);
    bb.add(sd.x-70,sd.y-80);bb.add(sd.x+70,sd.y+62);
  }
  for(const g of R.ghosts)live.add(g.mkey);
  pruneMascots("B:",live);
  if(!(bb.x1>bb.x0)){bb.add(-300,-100);bb.add(300,300)}
  // legend of rooms
  key.innerHTML="";
  for(const r of M.rooms){
    if(r.slug==="lobby"&&!D.agents.some(a=>a.room==="lobby"))continue;
    const c=roomColor(r.slug);
    key.insertAdjacentHTML("beforeend",`<div><i style="display:inline-block;width:11px;height:11px;border-radius:50%;background:${c.body};border:2px solid ${c.ac};vertical-align:-1px;margin-right:7px"></i><b style="color:#e6e8ee;font-weight:600">${esc(r.title)}</b> <span style="color:#6f7788">${esc((r.projects||[]).slice(0,3).join(", "))}</span></div>`);
  }
  R.D=D;
}

function drawStation(p,bb){
  const {b,s,cx,cy}=p,g=LAY.floor;
  const gxc=(cx/32+cy/16)/2,gyc=(cy/16-cx/32)/2,gx0=gxc-s/2,gy0=gyc-s/2;
  const tint=b.color;
  const slab=prism(g,gx0,gy0,s,s,8,0,{t:mix("#1b1e26",tint,.14),l:mix("#2b303c",tint,.2),r:mix("#1e222b",tint,.15),s:mix("#2a2e38",tint,.5)});
  const k=-0.25*16*s/32; // sprite centre sits toward the back of the platform
  const spr2=mkSprite(spriteKind(b),LAY.boxes,gxc+k-1.3,gyc+k-1.1,b.id,b.nodes.length);
  const sg=spr2.g;sg.setAttribute("transform","translate(0,-8)");
  spr2.b=b;
  p.spr=spr2;
  const hs=P(gxc+k-1.3-1.1,gyc+k-1.1+spr2.d+.5,8),he=P(gxc+k-1.3+.3,gyc+k-1.1+spr2.d-.05,13);
  spr2.hose=hose(LAY.boxes,`M${f1(hs[0])},${f1(hs[1])} C${f1(hs[0]+26)},${f1(hs[1]+4)} ${f1(he[0]-16)},${f1(he[1]+10)} ${f1(he[0])},${f1(he[1])}`);
  spr2.g.addEventListener("mousemove",ev=>TIP.show(boxTitle(b,loadOf(b.id)),ev));spr2.g.addEventListener("mouseleave",TIP.hide);
  const bot=[cx,cy+16*s+8];
  p.plateAt=bot;R.st.set(b.id,p);
  targets.push({id:"box:"+b.id,x0:cx-32*s-16,x1:cx+32*s+16,y0:cy-16*s-100,y1:cy+16*s+110});
  bb.add(cx-32*s,cy-16*s-70);bb.add(cx+32*s,cy+16*s+80);
  // seats on the platform
  for(const q of p.seats){
    const x=cx+q.dx,y=cy+q.dy,col=roomColor(q.ag.room);
    R.seats.set(q.ag.key,{x,y,sc:q.sc,ag:q.ag});
    const w=58*q.sc;
    S("polygon",{points:pts([[x-w,y+4],[x,y+4-w*.45],[x+w,y+4],[x,y+4+w*.45]]),fill:mix("#1c2029",col.ac,.45),stroke:col.ac,"stroke-opacity":.7},LAY.floor);
  }
  const docks=p.docks;
  R.stationDock=(pp,dk)=>{
    const x=pp.cx+dk.dx,y=pp.cy+dk.dy;
    const col=roomColor(dk.d.ag.room),m=mascotFor("B:ghost:"+dk.d.key+":"+pp.b.id,col,.52);
    m.fo.style.opacity=".8";
    const gg=S("g",{class:"lk","data-k":dk.d.key},LAY.agents);putMascot(gg,m,x,y);
    S("polygon",{points:pts([[x-30,y+2],[x,y-12],[x+30,y+2],[x,y+16]]),fill:"none",stroke:col.ac,"stroke-dasharray":"3 3","stroke-opacity":.8},LAY.floor);
    const c=S("g",{transform:`translate(${f1(x+26)},${f1(y-4)})`},LAY.over);const cr=crate(c,col.ac);cr.setAttribute("class","bob");
    const pl=plate(LAY.over,x,y+14,[{t:"",size:10,bold:true,fill:"#e6e8ee"},{t:"",size:9.5,mono:true}],72);
    const hg=hourglass(LAY.over,x-26,y-40,"#ffb454");
    gg.addEventListener("mouseenter",()=>focus(dk.d.key));gg.addEventListener("mouseleave",()=>focus(null));
    return {x,y,m,pl,hg,dk,crate:c,mkey:"B:ghost:"+dk.d.key+":"+pp.b.id};
  };
}

function drawRoute(from,to,u,ag){
  const col=roomColor(ag.room).ac,a=[from.x,from.y-20*from.sc],b=[to.x,to.y-22];
  // leave the seat sideways, away from the home box (which sits behind the seats), and come in from below
  const home=R.st.get(ag.home),dx=b[0]-a[0];
  const side=Math.abs(dx)>90?Math.sign(dx):(home&&a[0]<home.cx?-1:1);
  R.bb.add(a[0]+side*130,a[1]+60);R.bb.add(b[0],b[1]+90);
  const d=`M${f1(a[0])},${f1(a[1])} C${f1(a[0]+side*170)},${f1(a[1]+40)} ${f1(b[0]-(Math.abs(dx)>90?Math.sign(dx):-side)*40)},${f1(b[1]+110)} ${f1(b[0])},${f1(b[1])}`;
  const g=S("g",{class:"lk","data-k":ag.key},LAY.routes);
  S("path",{d,stroke:"#0b0d11","stroke-width":4,opacity:.5,fill:"none"},g);
  const base=S("path",{d,stroke:col,"stroke-width":1.6,fill:"none","stroke-dasharray":"5 5",opacity:.75},g);
  const mv=S("g",null,g);
  const c=S("g",null,mv);crate(c,col);
  if(!REDUCED)S("animateMotion",{dur:"2.8s",repeatCount:"indefinite",path:d},c);else{const m=bez(a,[a[0]+side*170,a[1]+40],[b[0],b[1]+110],b,.5);c.setAttribute("transform",`translate(${f1(m[0])},${f1(m[1])})`)}
  R.links.push({ag,u,base,mv,to,col});
}
function clear(){for(const k in LAY)while(LAY[k].firstChild)LAY[k].removeChild(LAY[k].firstChild)}
function focus(k){ctx.g.classList.toggle("focus",!!k);ctx.g.querySelectorAll(".lk").forEach(e=>e.classList.toggle("on",e.dataset.k===k))}

function refresh(){
  if(!R)return;
  const now=nowS(),D=derive();
  for(const sd of R.seats.values()){
    const a=D.agents.find(x=>x.key===sd.ag.key);if(!a)continue;sd.ag=a;
    updateMascot(sd.m,a,now);
    const st=a.state==="ended"?"DONE":LABEL[a.state]+" "+fmt(now-a.since);
    sd.pl.setLine(0,a.main?clip(a.project,ctx.lod.zin?30:17):"↳ "+clip(a.type||"subagent",12),"#e6e8ee");sd.pl.setLine(1,st,CHIP[a.state]);
  }
  for(const gh of R.ghosts){
    const a=D.agents.find(x=>x.key===gh.dk.d.key);if(!a)continue;
    const u=a.uses.find(x=>x.box===gh.dk.d.u.box);if(!u)continue;
    const wait=u.waiting||u.queued||u.stalled;
    const ga=Object.assign({},a,{lvl:0,reset:0,state:u.stalled?"idle":u.queued?"idle":u.waiting?"long_tool":"tool"});
    updateMascot(gh.m,ga,now);gh.m.lvl=0;gh.m.sweep=null;
    gh.hg.style.display=wait?"":"none";
    gh.pl.setLine(0,a.main?clip(a.project,11):"↳ "+clip(a.type||"subagent",9),"#e6e8ee");
    const rank=(D.by[u.box]||[]).findIndex(x=>x[0]===a&&x[1].box===u.box)+1;
    gh.pl.setLine(1,(u.stalled?"no answer ":u.queued?"queued #"+rank+" ":"")+fmt(now-u.since),u.stalled?"#ff5a3d":u.queued?"#8a93a9":wait?"#ffb454":"#a4abb9");
    gh.m.fo.style.opacity=u.queued||u.stalled?".45":".85";
  }
  for(const l of R.links){
    const a=D.agents.find(x=>x.key===l.ag.key);if(!a)continue;
    const u=a.uses.find(x=>x.box===l.u.box);if(!u)continue;
    const wait=u.waiting||u.queued||u.stalled;
    l.base.setAttribute("stroke",u.stalled?"#ff5a3d":u.queued?"#8a93a9":u.waiting?"#ffb454":l.col);
    l.base.setAttribute("stroke-dasharray",wait?"2 7":"5 5");
    l.mv.style.display=wait?"none":"";
  }
  for(const p of R.st.values()){
    const L=loadOf(p.b.id),nl=nodeLoads(p.b);
    p.spr.update(L,nl);p.spr.hose.set(L.rx);
    const lines=boxLines(p.b,L,nl);
    if(!p.pl||p.n!==lines.length){if(p.pl)p.pl.g.remove();p.pl=plate(LAY.over,p.plateAt[0],p.plateAt[1],lines,130);p.n=lines.length;p.pl.g.style.cursor="zoom-in";p.pl.g.addEventListener("click",ev=>{ev.stopPropagation();ctx.zoomTo("box:"+p.b.id)})}
    lines.forEach((l,i)=>p.pl.setLine(i,l.t,l.fill||(i?"#a4abb9":"#e6e8ee")));
  }
}


return {id:"machines",title:"machines",legend:"machines are places: colour and banner = room, ghost at a box = work sent there, hourglass = waiting on it",
  prefix:"B:",legendEl:key,build(D,bx){build(D,bx)},refresh(){refresh()},get bb(){return R&&R.bb},get targets(){return targets},
  sigOf(D,bx){return JSON.stringify([D.agents.map(a=>[a.key,a.room,a.home,a.main,a.uses.map(u=>[u.box,u.queued,u.stalled])]),bx.map(b=>[b.id,b.kind,b.nodes.length]),M.rooms.map(r=>[r.slug,r.title])])}};
}
