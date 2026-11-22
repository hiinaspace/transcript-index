"use strict";
/* Zoom and pan for the scene: one transform per layout layer (translate + scale), so text stays
   vector-crisp. A view is {k, x, y, user, focus}: k px per world unit, (x,y) the layer's offset. */
const KMAX=4.5,ZIN=1.5,ZOUT=0.42;
function makeViews(stage,getCur,onApply){
  const views={};
  const size=()=>[stage.clientWidth||1,stage.clientHeight||1];
  const ease=t=>t<.5?2*t*t:1-Math.pow(-2*t+2,2)/2;
  let anim=0;
  const V=id=>views[id]||(views[id]={k:1,x:0,y:0,user:false,focus:null,fitK:1,bb:null});
  function setBB(L,bb){const v=V(L.id);v.bb=bb;const f=rectView(bb,26,1.6);v.fitK=f.k;return v}
  function rectView(r,pad,maxk){
    const [W,H]=size(),w=r.x1-r.x0+2*pad,h=r.y1-r.y0+2*pad;
    const k=clamp(Math.min(W/w,H/h),.05,maxk||KMAX);
    return {k,x:W/2-k*(r.x0+r.x1)/2,y:H/2-k*(r.y0+r.y1)/2};
  }
  function clampView(L,v){
    const [W,H]=size(),bb=v.bb;
    v.k=clamp(v.k,Math.max(.04,v.fitK*.5),KMAX);
    if(!bb)return;
    const mx=(bb.x1-bb.x0)*.1,my=(bb.y1-bb.y0)*.1;
    const cx=clamp((W/2-v.x)/v.k,bb.x0-mx,bb.x1+mx),cy=clamp((H/2-v.y)/v.k,bb.y0-my,bb.y1+my);
    v.x=W/2-cx*v.k;v.y=H/2-cy*v.k;
  }
  function apply(L){
    const v=V(L.id);clampView(L,v);
    L.ctx.g.setAttribute("transform",`translate(${v.x.toFixed(2)},${v.y.toFixed(2)}) scale(${v.k.toFixed(4)})`);
    onApply(L,v);
  }
  function fitAll(L){const v=V(L.id);if(!v.bb)return;Object.assign(v,rectView(v.bb,26,1.6),{user:false,focus:null});apply(L)}
  function animateTo(L,to,ms){
    const v=V(L.id),from={k:v.k,x:v.x,y:v.y};cancelAnimationFrame(anim);
    if(REDUCED||!ms){Object.assign(v,to);apply(L);return}
    const t0=performance.now();
    const step=ts=>{
      const p=Math.min(1,(ts-t0)/ms),e=ease(p);
      // interpolate the view centre and the log of the zoom so the motion reads as one smooth move
      const k=from.k*Math.pow(to.k/from.k,e);
      const [W,H]=size(),cf=[(W/2-from.x)/from.k,(H/2-from.y)/from.k],ct=[(W/2-to.x)/to.k,(H/2-to.y)/to.k];
      const cx=cf[0]+(ct[0]-cf[0])*e,cy=cf[1]+(ct[1]-cf[1])*e;
      v.k=k;v.x=W/2-cx*k;v.y=H/2-cy*k;apply(L);
      if(p<1)anim=requestAnimationFrame(step);
    };
    anim=requestAnimationFrame(step);
  }
  function zoomAt(L,px,py,f){
    const v=V(L.id),nk=clamp(v.k*f,Math.max(.04,v.fitK*.5),KMAX),r=nk/v.k;
    cancelAnimationFrame(anim);
    v.x=px-(px-v.x)*r;v.y=py-(py-v.y)*r;v.k=nk;v.user=true;v.focus=null;apply(L);
  }
  function zoomTo(L,id){
    const t=L.targets.find(t=>t.id===id);if(!t)return false;
    const v=V(L.id),to=rectView(t,30,3.6);v.user=true;v.focus=id;
    animateTo(L,Object.assign({},to),280);return true;
  }
  function panBy(L,dx,dy){const v=V(L.id);v.x+=dx;v.y+=dy;v.user=true;apply(L)}
  function target(L,wx,wy){
    let best=null,ba=1e18;
    for(const t of L.targets)if(wx>=t.x0&&wx<=t.x1&&wy>=t.y0&&wy<=t.y1){const a=(t.x1-t.x0)*(t.y1-t.y0);if(a<ba){ba=a;best=t}}
    return best;
  }
  const toWorld=(L,px,py)=>{const v=V(L.id);return [(px-v.x)/v.k,(py-v.y)/v.k]};
  return {V,setBB,fitAll,apply,zoomAt,zoomTo,panBy,target,toWorld,animateTo,rectView,size};
}
