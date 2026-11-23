"use strict";
/* The mascot, its poses and the desk clutter. Shared by the flat page and the iso sketches.
   Expects globals from the host page: REDUCED, FIXT, COL, DIZZY. */
/* ---------- mascot (own shapes, drawn each frame) ---------- */
let TINT=null; // {body,belly}: the iso sketches tint the whole figure per room; null = the usual green
const TAU=Math.PI*2, W=120, Hh=76, DX=18; // poses are drawn in an 84-wide frame shifted by DX; the margins hold the desk clutter
function ell(g,x,y,rx,ry,fill,rot){g.beginPath();g.ellipse(x,y,Math.max(.01,rx),Math.max(.01,ry),rot||0,0,TAU);if(fill){g.fillStyle=fill;g.fill()}}
function ln(g,x1,y1,x2,y2,c,w){g.beginPath();g.moveTo(x1,y1);g.lineTo(x2,y2);g.strokeStyle=c;g.lineWidth=w;g.lineCap="round";g.stroke()}
function chair(g,th,y0){
  const hx=40,hy=60+y0,legs=[];
  for(let k=0;k<5;k++){const a=th+k*TAU/5;legs.push({x:hx+Math.cos(a)*17,y:hy+Math.sin(a)*4.6+1.5,z:Math.sin(a)})}
  legs.sort((a,b)=>a.z-b.z);
  for(const l of legs){ln(g,hx,hy,l.x,l.y,l.z<0?"#454c5a":"#6b7488",2);ell(g,l.x,l.y+1.6,2,1.7,l.z<0?"#2b2f39":"#8c93a3")}
  ln(g,hx,hy,hx,50+y0,"#6b7488",3.2);
  ell(g,hx,48.5+y0,16,4.6,"#4a5265");ell(g,hx,47.6+y0,16,4.2,"#5d667b");
  const ma=th+1.0;ell(g,hx+Math.cos(ma)*11.5,47.6+y0+Math.sin(ma)*3,1.5,1,Math.sin(ma)>0?"#d5dbe8":"#7d8598");
}
function spiral(g,x,y,r,rot,c){g.beginPath();for(let i=0;i<=24;i++){const a=rot+i*.55,rr=r*i/24;g.lineTo(x+Math.cos(a)*rr,y+Math.sin(a)*rr)}g.strokeStyle=c;g.lineWidth=1.1;g.lineCap="round";g.stroke()}
function figure(g,o){
  const cx=40,cy=33+(o.y||0),R=11,body=o.color||(TINT&&TINT.body)||"#8fd9b6",belly=o.belly||(TINT&&TINT.belly)||"#b4ecd2",phi=o.phi||0;
  g.save();g.translate(cx,cy+13);g.rotate(o.tilt||0);g.scale(o.sx||1,o.sy||1);g.translate(-cx,-(cy+13));
  const arm=(s,front)=>{ // arm azimuth around the body, so spinning moves them
    if(o.hands){ // both hands placed (typing): drawn in front of the body
      if(!front)return;const h=o.hands[s===1?1:0],sx=cx+s*4+Math.sin(phi)*4,sy=cy+5;
      ln(g,sx,sy,h[0],h[1],body,3.2);ell(g,h[0],h[1],2.7,2.5,body);return}
    const a=phi+s*Math.PI/2,z=Math.cos(a);if((z>=0)!==front)return;
    let ax=cx+R*Math.sin(a)*1.0,ay=cy+4;if(o.hand&&s===1){ax=o.hand[0];ay=o.hand[1]+(o.y||0)}
    const hr=(o.hand&&s===1)?3.6:2.6;ln(g,cx+Math.sin(a)*R*.7,cy+1,ax,ay,body,3.4);ell(g,ax,ay,hr,hr,body)};
  arm(-1,false);arm(1,false);
  // sprout
  const sw=Math.sin((o.t||0)*3)*.15;
  g.save();g.translate(cx,cy-12.5);g.rotate(sw);ell(g,-2.4,-3.5,2.4,4,"#6fd08f",-.6);ell(g,2.6,-4.2,2.4,4.2,"#58b977",.6);g.restore();
  ell(g,cx,cy,R,13,body);ell(g,cx,cy+5,R-2.5,7.5,belly);
  if(o.cap)o.cap(g,cx,cy);
  // face
  for(const s of [-1,1]){
    const a=phi+s*.44,z=Math.cos(a);if(z<=.04)continue;
    const x=cx+R*Math.sin(a),y=cy-3,k=.4+.6*z,e=o.eyes||"open";
    if(e==="closed"){g.beginPath();g.arc(x,y+1,2.2*k,.15*Math.PI,.85*Math.PI);g.strokeStyle="#1d2a2a";g.lineWidth=1.3;g.lineCap="round";g.stroke()}
    else if(e==="spiral"){ell(g,x,y,3.1*k,3.1,"#fff");spiral(g,x,y,2.8*k,(o.t||0)*9*s,"#1d2a2a")}
    else if(e==="up"){ell(g,x,y,2.6*k,3.3,"#fff");ell(g,x+.9*k,y-1.5,1.4*k,1.6,"#1d2a2a")}
    else if(e==="wide"){ell(g,x,y,3.0*k,3.7,"#fff");ell(g,x,y+(o.look||0),1.7*k,1.9,"#1d2a2a");ell(g,x-.5,y-.6+(o.look||0),.5,.5,"#fff")}
    else{ell(g,x,y,2.2*k,2.9,"#1d2a2a");ell(g,x-.5*k,y-1,.7*k,.8,"#fff")}
  }
  const mz=Math.cos(phi);
  if(mz>.15){const mx=cx+R*Math.sin(phi)*.97,my=cy+4.5,m=o.mouth||"smile";
    g.strokeStyle="#1d2a2a";g.lineWidth=1.3;g.lineCap="round";
    if(m==="o")ell(g,mx,my+.5,1.6*mz,2.1,"#1d2a2a");
    else if(m==="flat"){ln(g,mx-2*mz,my,mx+2*mz,my,"#1d2a2a",1.3)}
    else if(m==="wobble"){g.beginPath();for(let i=0;i<=8;i++)g.lineTo(mx+(i-4)*.9*mz,my+Math.sin(i*1.6+(o.t||0)*18)*.9);g.stroke()}
    else{g.beginPath();g.arc(mx,my-1.2,2.4*mz,.2*Math.PI,.8*Math.PI);g.stroke()}
  }
  arm(-1,true);arm(1,true);
  if(o.front)o.front(g,cx,cy);
  g.restore();
}
function rr(g,x,y,w,h,r,fill,stroke){g.beginPath();g.roundRect(x,y,w,h,r);if(fill){g.fillStyle=fill;g.fill()}if(stroke){g.strokeStyle=stroke;g.lineWidth=.8;g.stroke()}}
function bubble(g,x,y,w,h){g.fillStyle="#232834";g.strokeStyle="#3a4150";g.lineWidth=1;g.beginPath();g.roundRect(x,y,w,h,h/2);g.fill();g.stroke()}
function star(g,x,y,r,c){g.fillStyle=c;g.beginPath();for(let i=0;i<8;i++){const a=i*Math.PI/4,rr=i%2?r*.42:r;g.lineTo(x+Math.cos(a)*rr,y+Math.sin(a)*rr)}g.closePath();g.fill()}
function arcMarks(g,th,c,n){g.strokeStyle=c;g.lineWidth=1.6;g.lineCap="round";
  for(let i=0;i<n;i++){const a=th*1.3+i*TAU/n;g.globalAlpha=.8;g.beginPath();g.ellipse(40,47,22,7.5,0,a,a+.7);g.stroke()}g.globalAlpha=1}

const POSES={
inference(g,t){ // seated, head swaying, chin-hand, thought bubble with filling dots
  chair(g,.5,0);
  figure(g,{t,phi:.42*Math.sin(t*1.4),eyes:"up",mouth:"flat",y:Math.sin(t*2.2)*.5,hand:[44,41]});
  bubble(g,50,2,29,15);ell(g,47,22,1.6,1.6,"#303747");ell(g,44,26,1,1,"#303747");
  const n=Math.floor((t*1.6)%4);
  for(let i=0;i<3;i++)ell(g,58+i*8,9.5,2.1,2.1,i<n?COL.inference:"#3a4152");
},
tool(g,t){ // typing at a small laptop on a desk; hands alternate, screen scrolls, a key lights now and then
  g.save();g.translate(-8,0);
  chair(g,.5,0);
  // desk + laptop (drawn after the chair so the desk edge overlaps it)
  g.save();g.translate(-7,0);
  rr(g,53,57,40,3.6,1.6,"#3a4152");rr(g,88,60,3,12,1,"#303747");
  g.fillStyle="#59627a";g.beginPath();g.moveTo(58,54);g.lineTo(88,54);g.lineTo(92,57.4);g.lineTo(54,57.4);g.closePath();g.fill();
  const beat=Math.floor(t*11),lit=(beat*7+3)%12;
  for(let r=0;r<2;r++)for(let k=0;k<12;k++){const x=57+r*1.6+k*2.55,y=54.7+r*1.3,on=(k===lit&&r===beat%2);
    g.fillStyle=on?COL.tool:"#8a93a9";g.fillRect(x,y,1.8,.8)}
  g.fillStyle="#2b303c";g.beginPath();g.moveTo(63,54);g.lineTo(88,54);g.lineTo(90.5,29);g.lineTo(65.5,29);g.closePath();g.fill();
  g.save();g.beginPath();g.moveTo(64.6,52.4);g.lineTo(86.7,52.4);g.lineTo(88.8,30.6);g.lineTo(66.8,30.6);g.closePath();g.clip();
  g.fillStyle="#0e131c";g.fillRect(60,28,34,28);
  const sc=(t*9)%5,fl=.85+.15*Math.sin(t*37);
  for(let k=-1;k<6;k++){const y=32+k*4.4+sc*.9,w=6+((k*7+Math.floor(t*1.8)*3)%5+5)%5*3.2;
    g.fillStyle="rgba(255,159,67,"+(.75*fl)+")";g.fillRect(68+(k%2)*1.5,y,w,1.5);
    g.fillStyle="rgba(120,170,255,"+(.55*fl)+")";g.fillRect(68+(k%2)*1.5+w+1.5,y,3.5,1.5)}
  if(Math.floor(t*3.2)%2)g.fillStyle="#e6e8ee",g.fillRect(70,49.6,1.6,2.2);
  g.restore();g.restore();
  const w=34,sw=.5*Math.sin(t*2.7),pl=Math.max(0,Math.sin(t*w+sw)),pr=Math.max(0,Math.sin(t*w+sw+Math.PI));
  figure(g,{t,phi:.72,tilt:.05,eyes:"open",mouth:"flat",y:Math.sin(t*5.5)*.35,
    hands:[[52+Math.sin(t*1.9),53.8-pl*1.7],[58+Math.sin(t*2.3),54.2-pr*1.7]]});
  g.restore();
},
long_tool(g,t,o){ // past the long-tool threshold: spins on the chair; later (o.f > DIZZY) the fast dizzy spin
  const f=o&&o.f!=null?o.f:0;
  if(f<DIZZY){
    const th=t*TAU*(.95+.9*f/DIZZY);
    g.globalAlpha=.9;chair(g,th,0);g.globalAlpha=1;
    figure(g,{t,phi:th,eyes:"open",mouth:"o",y:Math.sin(t*9)*.4});
    arcMarks(g,th,COL.tool,3);
    return;
  }
  const th=t*TAU*2.3;
  chair(g,th,0);
  for(const [d,al] of [[.07,.14],[.035,.22]]){g.globalAlpha=al;figure(g,{t,phi:th-d*TAU*2.3,eyes:"open",color:"#ff9f43",belly:"#ffc27d",y:0});g.globalAlpha=1}
  figure(g,{t,phi:th,eyes:"spiral",mouth:"wobble",y:Math.sin(t*14)*.6});
  arcMarks(g,th,"#ff7a45",4);
  for(let i=0;i<3;i++){const p=(t*1.2+i/3)%1;ell(g,60+i*4+p*6,12+p*18,1.1,1.8,"rgba(120,200,255,"+(1-p)+")")}
  for(let i=0;i<3;i++){const a=t*4+i*TAU/3;star(g,40+Math.cos(a)*14,10+Math.sin(a)*3.5,2.6,"#ffd24a")}
},
very_long_tool(g,t){ // hovering, propeller beanie, long beard, cobweb
  const hv=Math.sin(t*2.6)*2.2-5;
  ell(g,40,70,15-hv*.4,2.4,"rgba(0,0,0,.28)");
  g.save();g.translate(0,hv);
  const th=t*TAU*1.5;chair(g,th,0);
  figure(g,{t,phi:th*.3+Math.sin(t)*.3,eyes:"closed",mouth:"flat",
   cap:(g,cx,cy)=>{ // beanie + propeller
     ell(g,cx,cy-10.5,9.4,6.2,"#ff5c8a");ell(g,cx,cy-13.5,3,1.6,"#ff8fb0");
     ln(g,cx,cy-17,cx,cy-19.6,"#ddd",1.4);
     const w=Math.cos(t*38);ell(g,cx,cy-20,9*Math.abs(w)+1,1.2,"#ffd24a");ell(g,cx,cy-20,2,1.5,"#fff")},
   front:(g,cx,cy)=>{ // beard, swaying
     g.fillStyle="#e7e9ef";g.beginPath();g.moveTo(cx-9,cy+3);
     const L=17,sw=Math.sin(t*2)*2.2;
     g.bezierCurveTo(cx-9,cy+9,cx-5+sw*.4,cy+L,cx+sw,cy+L+3);
     g.bezierCurveTo(cx+5+sw*.4,cy+L,cx+9,cy+9,cx+9,cy+3);
     g.quadraticCurveTo(cx,cy+8,cx-9,cy+3);g.fill()}});
  g.restore();
  g.save();g.translate(W-DX,0);g.scale(-1,1); // cobweb in the top-right corner
  g.strokeStyle="#6f7788";g.lineWidth=.7;for(let i=1;i<4;i++){g.beginPath();g.arc(0,0,i*5,0,Math.PI/2);g.stroke()}ln(g,0,0,17,17,"#6f7788",.7);ln(g,0,0,0,20,"#6f7788",.7);ln(g,0,0,20,0,"#6f7788",.7);
  ell(g,15,14,1.4,1.4,"#a4abb9");g.restore();
},
waiting_on_s(g,t){ // faces you, leans in, taps the glass, "!" badge
  chair(g,.5,0);
  const tap=Math.abs(Math.sin(t*6.5)),blink=(t%3.2)>3.05;
  figure(g,{t,phi:0,eyes:blink?"closed":"wide",look:.3,mouth:"o",sx:1.06,sy:1.04,y:-1.2,tilt:-.05,hand:[56-tap*5,31+Math.sin(t*6.5)*1.2]});
  const p=(t*2)%1;g.strokeStyle="rgba(255,92,138,"+(.8-p*.8)+")";g.lineWidth=1.3;g.beginPath();g.ellipse(64,31,2+p*8,2+p*8,0,0,TAU);g.stroke();
  const by=7+Math.abs(Math.sin(t*4))*-2.2;ell(g,18,by+3,7,7,"#ff5c8a");g.fillStyle="#fff";g.font="800 11px system-ui";g.textAlign="center";g.fillText("!",18,by+7);
},
idle(g,t){ // asleep: eyes closed, head drooped, z's drifting up, night-cap
  chair(g,.5,0);
  const br=Math.sin(t*1.6)*.025;
  figure(g,{t,phi:0,eyes:"closed",mouth:"flat",sy:1+br,sx:1-br*.6,tilt:.12,y:2.2,color:"#6fb597",belly:"#8dcdb1",
   cap:(g,cx,cy)=>{g.fillStyle="#5a64a8";g.beginPath();g.moveTo(cx-9,cy-9);g.quadraticCurveTo(cx+4,cy-24,cx+14,cy-10);g.quadraticCurveTo(cx+3,cy-13,cx-9,cy-9);g.fill();ell(g,cx+14,cy-9,2.2,2.2,"#e6e8ee")}});
  g.font="700 10px system-ui";g.textAlign="left";
  for(let i=0;i<3;i++){const p=((t*.55)+i/3)%1;g.fillStyle="rgba(164,171,185,"+(1-p)*.9+")";g.font="700 "+(7+i*2.5)+"px system-ui";g.fillText("z",54+p*10+i*2,26-p*20)}
},
ended(g,t,o){ // finished: sleeps content, check badge
  POSES.idle(g,t,o);
  ell(g,66,60,7.5,7.5,"#34c9a6");
  g.strokeStyle="#0e2a22";g.lineWidth=2;g.lineCap="round";g.beginPath();g.moveTo(62.5,60);g.lineTo(65.2,63);g.lineTo(70,57);g.stroke();
},
};
/* ---------- desk clutter: how full the context window is ---------- */
const LV=[.02,.2,.4,.6,.8]; // fill share where levels 1..5 begin
const lvlOf=f=>{let n=0;for(const x of LV)if(f>=x)n++;return n};
const NOTE=["#ffd95a","#ff9cbc","#8fd0ff","#a6e6a0","#ffb36b","#d2b4ff"];
const rnd=(a,b)=>{const r=Math.sin(a*12.9898+b*78.233)*43758.5453;return r-Math.floor(r)};
function note(g,x,y,sz,rot,ci){g.save();g.translate(x+sz/2,y+sz/2);g.rotate(rot);
  g.fillStyle="rgba(0,0,0,.25)";g.fillRect(-sz/2+.8,-sz/2+1,sz,sz);
  g.fillStyle=NOTE[ci%6];g.fillRect(-sz/2,-sz/2,sz,sz);
  g.strokeStyle="rgba(50,35,20,.5)";g.lineWidth=.8;g.lineCap="round";g.beginPath();
  g.moveTo(-sz/2+1.6,-sz/2+sz*.36);g.lineTo(sz/2-1.6,-sz/2+sz*.36);g.moveTo(-sz/2+1.6,-sz/2+sz*.66);g.lineTo(sz/2-3.4,-sz/2+sz*.66);g.stroke();g.restore()}
function stack(g,x,base,w,n,t,lean,seed,wob){ // pile of paper, leaning more the higher it goes
  ell(g,x+w/2,base+.6,w*.62,2,"rgba(0,0,0,.28)");
  for(let i=0;i<n;i++){
    const dx=(rnd(seed,i)-.5)*2.6+lean*i*i*.05+(wob?Math.sin(t*1.2+seed)*i*.07*Math.abs(lean):0),y=base-(i+1)*2.1;
    g.fillStyle=i%5===4?"#d6c27e":i%2?"#dfe4ec":"#eef1f6";g.fillRect(x+dx,y,w-(rnd(i,seed)*2),2.1);
    g.fillStyle="rgba(60,70,90,.35)";g.fillRect(x+dx,y+1.7,w,.4)}
}
function board(g,x,y,w,h,n){ // whiteboard with marker scribbles
  rr(g,x,y,w,h,2,"#eef1f6","#aeb6c6");rr(g,x+3,y+h,w-6,2.2,1,"#8a93a9");ell(g,x+w-8,y+h+.2,2,.8,"#d4504a");
  g.save();g.beginPath();g.rect(x+1,y+1,w-2,h-2);g.clip();g.lineCap="round";g.lineJoin="round";g.lineWidth=1;
  const cols=["#3b6fd4","#d4504a","#2f9d6b","#3b6fd4"];
  for(let k=0;k<n;k++){g.strokeStyle=cols[k%4];g.beginPath();const yy=y+4+k*(h-8)/Math.max(n,5)*1.15,len=(w-9)*(.5+.5*rnd(k,3));
    g.moveTo(x+4,yy);for(let m=1;m<=10;m++)g.lineTo(x+4+len*m/10,yy+(rnd(k,m)-.5)*2.6);g.stroke()}
  if(n>=3){g.strokeStyle="#d4504a";g.strokeRect(x+w-14,y+h-12,9,7);ln(g,x+w-14,y+h-8.5,x+w-20,y+h-8.5,"#d4504a",1)}
  g.restore();
}
// level -> what is on the desk. side "L"/"R" are the margins, "C" is on the chair and laptop (front layer).
function clutterSide(g,lvl,t,side,o){
  if(side==="L"){
    if(lvl>=1&&lvl<3){note(g,6,9,9,-.08,0);note(g,17,15,9,.1,1)}
    if(lvl===2){note(g,5,26,8,.06,2);note(g,20,4,8,-.12,3)}
    if(lvl>=2&&lvl<3)stack(g,6,71,18,3,t,0,1,0);
    if(lvl>=3){board(g,3,4,29,26,lvl>=4?(lvl>=5?9:6):3);
      note(g,23,22,8,.12,0);note(g,0,0,7,-.15,1);if(lvl>=4)note(g,13,-1,7,.08,2);if(lvl>=5){note(g,8,16,8,-.1,4);note(g,23,6,8,.15,5)}}
    if(lvl===3)stack(g,6,71,18,6,t,.3,2,0);
    if(lvl===4){stack(g,6,71,18,10,t,.5,3,0);stack(g,25,71,10,4,t,0,4,0)}
    if(lvl>=5){stack(g,6,71,18,15,t,1.3,5,!REDUCED);stack(g,25,71,10,8,t,-.6,6,!REDUCED)}
  }else if(side==="R"){
    if(lvl===4)stack(g,106,71,12,6,t,-.4,7,0);
    if(lvl>=5)stack(g,106,71,12,12,t,-1.1,8,!REDUCED);
  }
}
function clutterFront(g,lvl,t,pose){
  const ox=pose==="tool"?-8:0;
  if(lvl>=4){note(g,64+ox,43,6,.3,1);if(pose==="tool")note(g,82,31,8,.1,0)}
  if(lvl>=5){note(g,45+ox,43,6,-.25,2);if(pose==="tool")note(g,73,33,7,-.1,3)}
  if(lvl>=5&&!REDUCED){ // a sheet slips off a pile
    const p=(t*.33)%1,x=108+Math.sin(t*2.1)*5,y=-6+p*76,k=Math.cos(t*4);
    g.save();g.translate(x,y);g.rotate(Math.sin(t*2.1)*.7);g.scale(Math.abs(k)*.8+.2,1);g.fillStyle="#eef1f6";g.fillRect(-3.5,-4.5,7,9);g.restore()}
}
function broom(g,x){ // compaction sweep
  ln(g,x+7,46,x-1,64,"#9a7447",2);
  g.fillStyle="#d6b36a";g.beginPath();g.moveTo(x-7,63);g.lineTo(x+3,62);g.lineTo(x+6,71);g.lineTo(x-9,71);g.closePath();g.fill();
  g.strokeStyle="#a98445";g.lineWidth=.7;for(let k=-7;k<5;k+=2.5)ln(g,x+k*.9,65,x+k,71,"#a98445",.7);
}
const sm=(a,b,x)=>{x=Math.min(1,Math.max(0,(x-a)/(b-a)));return x*x*(3-2*x)};
function paintClutter(g,state,t,o,front){
  const lvl=o.lvl||0,sw=o.sweep;
  if(sw&&sw.from){ // old desk is swept out, broom crosses right to left, new desk fades in
    const p=Math.min(1,Math.max(0,sw.p)),pr=sm(0,.5,p),pl=sm(.4,.9,p);
    if(!front){
      g.save();g.globalAlpha=1-pr;g.translate(pr*26,pr*3);clutterSide(g,sw.from,t,"R",o);g.restore();
      g.save();g.globalAlpha=1-pl;g.translate(-pl*26,pl*3);clutterSide(g,sw.from,t,"L",o);g.restore();
      g.save();g.globalAlpha=sm(.7,1,p);clutterSide(g,lvl,t,"L",o);clutterSide(g,lvl,t,"R",o);g.restore();
    }else{
      const bx=W+10-p*(W+24);
      g.save();g.globalAlpha=1-pr;clutterFront(g,sw.from,t,state);g.restore();
      g.save();g.globalAlpha=sm(.7,1,p);clutterFront(g,lvl,t,state);g.restore();
      for(let k=0;k<5;k++){const d=(k+1)*7,a=Math.max(0,1-d/38)*.6;ell(g,bx+d,68-((k*5)%4)*1.3,2.4+k*.4,1.6+k*.3,"rgba(190,195,208,"+a+")")}
      if(p>.02&&p<.98)broom(g,bx);
    }
    return;
  }
  if(!lvl)return;
  if(!front){clutterSide(g,lvl,t,"L",o);clutterSide(g,lvl,t,"R",o)}else clutterFront(g,lvl,t,state);
}

const STATIC_T={inference:2.1,tool:.29,long_tool:.2,very_long_tool:1.1,waiting_on_s:.06,idle:.9,ended:.9};
function drawMascot(cv,state,tms,o){
  o=o||{};
  const g=cv.getContext("2d"),dpr=cv.width/W;
  const t=FIXT!=null?FIXT:(REDUCED?STATIC_T[state]:tms/1000);
  g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,Hh);
  paintClutter(g,state,t,o,false);
  g.save();g.translate(DX,0);(POSES[state]||POSES.idle)(g,t,o);g.restore();
  paintClutter(g,state,t,o,true);
}
function mkMascot(el,scale){const dpr=Math.max(2,Math.ceil((devicePixelRatio||1)))*(scale||1);el.width=W*dpr;el.height=Hh*dpr}

