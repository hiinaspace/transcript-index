"use strict";
/* The scene: one SVG, one live connection, two layouts of the same state ("rooms" and "machines")
   that cross-fade in place; zoom/pan state is kept per layout. */
const stage=$("#stage"),TIP=tip();
const svg=S("svg",{},stage);defs(svg);
const lod={zin:false,zout:false};
const store={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
function mkCtx(id){const g=S("g",{id:"w-"+id,class:"layer"},svg);g.style.display="none";g.style.opacity=0;return {svg,TIP,stage,g,lod,zoomTo:t=>zoomTo(t),size:()=>[stage.clientWidth||1,stage.clientHeight||1]}}
const layouts={};
for(const [id,F] of [["rooms",LayoutRooms],["machines",LayoutMachines]]){const c=mkCtx(id),L=F(c);L.ctx=c;layouts[id]=L}
const sigs={};
let cur=null;

const views=makeViews(stage,()=>cur,(L,v)=>{
  if(L!==cur)return;
  const zin=v.k>ZIN,zout=v.k<ZOUT;
  svg.classList.toggle("zin",zin);svg.classList.toggle("zout",zout);
  const ch=zin!==lod.zin;lod.zin=zin;lod.zout=zout;
  $("#zlev").textContent=(v.k/(v.fitK||1)).toFixed(1)+"x";
  scheduleQuality(v.k);
  if(ch)L.refresh();
});
let qT=0;
function scheduleQuality(k){clearTimeout(qT);qT=setTimeout(()=>mascotQuality(k>2.5?3:k>1.3?2:1),180)}

function ensureBuilt(L,force){
  const D=derive(),bx=boxes(),s=L.sigOf(D,bx);
  if(force||s!==sigs[L.id]){
    sigs[L.id]=s;L.build(D,bx);
    const v=views.setBB(L,L.bb);
    if(!v.user){views.fitAll(L)}else views.apply(L);
  }
}
function refresh(){if(cur){ensureBuilt(cur);cur.refresh()}}

function show(id,instant){
  const L=layouts[id];if(!L||L===cur)return;
  const prev=cur;cur=L;
  setActive(L.prefix);
  ensureBuilt(L,true);
  for(const b of document.querySelectorAll(".seg button"))b.setAttribute("aria-pressed",b.dataset.l===id?"true":"false");
  $("#legend").textContent=L.legend;
  for(const l of Object.values(layouts))if(l.legendEl)l.legendEl.style.display=l===L?"":"none";
  const g=L.ctx.g;g.style.display="";
  const fade=!instant&&!REDUCED&&prev;
  if(fade)void g.getBoundingClientRect();
  g.style.opacity=1;
  if(prev){
    const pg=prev.ctx.g;pg.style.opacity=0;
    if(fade)setTimeout(()=>{if(cur!==prev)pg.style.display="none"},340);else pg.style.display="none";
  }
  views.apply(L);L.refresh();
  store.set("tixlive.layout",id);
  try{history.replaceState(null,"","#"+id)}catch(e){}
}
function initial(){
  const h=(location.hash||"").replace("#","");
  if(layouts[h])return h;
  if(/\/iso\/b\/?$/.test(location.pathname))return "machines";
  if(/\/iso\/a\/?$/.test(location.pathname))return "rooms";
  const s=store.get("tixlive.layout");
  return layouts[s]?s:"rooms";
}
function zoomTo(t){if(cur)views.zoomTo(cur,t)}

/* ---------- pointer and keyboard ---------- */
const rect=()=>stage.getBoundingClientRect();
stage.addEventListener("wheel",e=>{
  if(!cur)return;e.preventDefault();
  const r=rect(),f=Math.exp(-e.deltaY*(e.ctrlKey?.01:e.deltaMode===1?.05:.0018));
  views.zoomAt(cur,e.clientX-r.left,e.clientY-r.top,f);
},{passive:false});
let drag=null;
stage.addEventListener("pointerdown",e=>{
  if(e.button!==0||!cur)return;
  const v=views.V(cur.id);drag={x:e.clientX,y:e.clientY,vx:v.x,vy:v.y,moved:false,id:e.pointerId};
});
stage.addEventListener("pointermove",e=>{
  if(!drag||!cur)return;
  const dx=e.clientX-drag.x,dy=e.clientY-drag.y;
  if(!drag.moved&&Math.hypot(dx,dy)>4){drag.moved=true;try{stage.setPointerCapture(drag.id)}catch(x){}stage.classList.add("drag");TIP.hide()}
  if(drag.moved){const v=views.V(cur.id);v.x=drag.vx+dx;v.y=drag.vy+dy;v.user=true;v.focus=null;views.apply(cur)}
});
const endDrag=e=>{if(drag&&drag.moved){try{stage.releasePointerCapture(drag.id)}catch(x){}}stage.classList.remove("drag");drag=null};
stage.addEventListener("pointerup",endDrag);stage.addEventListener("pointercancel",endDrag);
stage.addEventListener("dblclick",e=>{
  if(!cur)return;
  const r=rect(),px=e.clientX-r.left,py=e.clientY-r.top,[wx,wy]=views.toWorld(cur,px,py),t=views.target(cur,wx,wy),v=views.V(cur.id);
  if(t){if(v.focus===t.id)views.fitAll(cur);else views.zoomTo(cur,t.id)}
  else views.zoomAt(cur,px,py,1.8);
});
$("#z-fit").addEventListener("click",()=>cur&&views.fitAll(cur));
for(const b of document.querySelectorAll(".seg button"))b.addEventListener("click",()=>show(b.dataset.l));
addEventListener("keydown",e=>{
  if(e.ctrlKey||e.metaKey||e.altKey||!cur)return;
  const k=e.key,[W,H]=views.size();
  if(k==="0"||k==="Escape")views.fitAll(cur);
  else if(k==="+"||k==="=")views.zoomAt(cur,W/2,H/2,1.25);
  else if(k==="-"||k==="_")views.zoomAt(cur,W/2,H/2,.8);
  else if(k==="1")show("rooms");
  else if(k==="2")show("machines");
  else if(k==="m"||k==="M")show(cur.id==="rooms"?"machines":"rooms");
  else if(k==="ArrowLeft")views.panBy(cur,80,0);
  else if(k==="ArrowRight")views.panBy(cur,-80,0);
  else if(k==="ArrowUp")views.panBy(cur,0,80);
  else if(k==="ArrowDown")views.panBy(cur,0,-80);
  else return;
  e.preventDefault();
});
addEventListener("resize",()=>{if(cur)ensureBuilt(cur);for(const L of Object.values(layouts)){const v=views.V(L.id);if(!v.bb)continue;views.setBB(L,L.bb);if(!v.user)views.fitAll(L);else if(L===cur)views.apply(L)}});
addEventListener("hashchange",()=>{const h=location.hash.replace("#","");if(layouts[h])show(h)});

window.__scene={views,layouts,show,get cur(){return cur},lod};
onChange=metrics=>{if(!metrics)refresh();else if(cur)cur.refresh()};
connectLive();
setInterval(refresh,1000);
show(initial(),true);
frameLoop();
