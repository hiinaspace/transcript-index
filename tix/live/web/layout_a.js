"use strict";
/* Layout "rooms": rooms are places. Project rooms on the left, each with a desk per session and the
   mascot seated at it; a machine room (rack hall) on the right. An agent's use of a box is an
   overhead cable from its desk to a docking socket on that box. */
function LayoutRooms(ctx){
const {svg,TIP}=ctx;
const LAY={};for(const k of ["floor","boxes","cables","agents","over"])LAY[k]=S("g",{id:"a-"+k},ctx.g);
const WALL=38,ROWH=146,PK=1.3;
let R=null;
const targets=[];

const slotW=d=>196+150*Math.min(2,d.subs.length);
function roomPlan(room,desks){
  const n=desks.length;
  if(!n)return {cols:0,rows:[],s:4.6};
  let best=null;  // the per-row desk count that needs the smallest square room
  for(let C=1;C<=Math.min(n,4);C++){
    const rows=[];for(let i=0;i<n;i+=C)rows.push(desks.slice(i,i+C));
    const rw=Math.max(...rows.map(r=>r.reduce((a,d)=>a+slotW(d),0)));
    const s=Math.max(6.2,rw/0.78/64,(rows.length*ROWH+WALL+70)/32);
    if(!best||s<best.s-.01)best={cols:C,rows,s};
  }
  return best;
}
const GAP=3.6,BAYROW=5.6,ESM=3.4;
function bayWidth(b){return b.kind==="cluster"?2.8:b.kind==="gpu"?2.8:b.kind==="server"?2.6:b.kind==="laptop"?2.4:b.kind==="legacy"?2.0:1.8}
/* The machine room as a deck of R rows of bays: size in grid units */
function deckShape(bx,R){
  const nb=Math.ceil(bx.length/R)||1,rows=[];
  for(let q=0;q<R;q++)rows.push(bx.slice(q*nb,(q+1)*nb));
  const rw=rows.map(r=>r.reduce((a,b)=>a+bayWidth(b)+3.3,0));
  return {rows,w:Math.max(8,Math.max(...rw)+1.6+1.0),d:6.9+BAYROW*(R-1)};
}
/* brick lattice of cells: row r holds cells with d=i-j of the same parity as r; D bounds |d|.
   A cell at (d,r) sits at grid (i,j)=((r+d)/2,(r-d)/2), so its screen x is d*32P and y r*16P. */
function brick(n,D){
  const out=[];
  for(let r=0;out.length<n&&r<60;r++){
    let ds=[];for(let d=-D;d<=D;d++)if(((d-r)%2+2)%2===0)ds.push(d);
    if(!ds.length){continue}
    if(out.length+ds.length>n){const need=n-out.length;ds.sort((x,y)=>Math.abs(x)-Math.abs(y)||x-y);ds=ds.slice(0,need).sort((x,y)=>x-y)}
    for(const d of ds)out.push({d,r});
  }
  return out;
}
function layout(D,bx){
  const [W,H]=ctx.size();
  const rooms=M.rooms.filter(r=>r.slug!=="lobby"||D.agents.some(a=>a.room==="lobby")||M.rooms.length<=1);
  if(!rooms.length)rooms.push({slug:"lobby",title:"lobby",projects:[]});
  const plans=rooms.map(r=>{
    const bySid=new Map();
    for(const a of D.agents)if(a.room===r.slug){if(!bySid.has(a.sid))bySid.set(a.sid,{sid:a.sid,main:null,subs:[],project:a.project,created:a.created});
      const d=bySid.get(a.sid);if(a.main)d.main=a;else d.subs.push(a)}
    const desks=[...bySid.values()].filter(d=>d.main).sort((p,q)=>p.created-q.created);
    return Object.assign({room:r,desks},roomPlan(r,desks));
  });
  const occ=plans.filter(p=>p.desks.length||p.room.control).sort((a,b)=>b.desks.length-a.desks.length);
  const emp=plans.filter(p=>!(p.desks.length||p.room.control));
  const U=Math.max(6.2,...occ.map(p=>p.s)),Pc=U+GAP;
  const quad=(U-.6)/2>=ESM,es=quad?(U-.6)/2:Math.min(U,4.6);
  const nCells=occ.length+Math.ceil(emp.length/(quad?4:1));
  // candidate shapes: lattice width D, deck rows R, deck side; the winner has the largest fit scale
  const cellBox=(d,r)=>{ // screen bbox of one cell's room at pitch Pc (relative to the lattice origin)
    const cx=d*32*Pc,cy=r*16*Pc;return [cx-32*U-6,cy-WALL-6,cx+32*U+6,cy+32*U+8];
  };
  const ZP=20;
  let best=null;
  for(let Dw=0;Dw<=10;Dw++){
    const cells=brick(nCells,Dw);if(cells.length<nCells)continue;
    let X0=1e9,Y0=1e9,X1=-1e9,Y1=-1e9;
    for(const c of cells){const bb=cellBox(c.d,c.r);X0=Math.min(X0,bb[0]);Y0=Math.min(Y0,bb[1]);X1=Math.max(X1,bb[2]);Y1=Math.max(Y1,bb[3])}
    for(let R=1;R<=3;R++){
      const sh=deckShape(bx,R),dw=(sh.w+sh.d)*32,dh=(sh.w+sh.d)*16+WALL+110;
      for(const side of ["right","rightlow","below"]){
        let ax,ay; // screen position of the deck's top vertex
        if(side==="below"){ax=(X0+X1)/2-(sh.w-sh.d)*16;ay=Y1+WALL+50}
        else{ax=X1+36+sh.d*32;ay=side==="right"?(Y0+Y1)/2-dh/2+WALL:Y1-dh+WALL+40}
        const dx0=ax-sh.d*32-30,dx1=ax+sh.w*32+30,dy0=ay-WALL-10,dy1=ay+(sh.w+sh.d)*16+110;
        const bx0=Math.min(X0,dx0),bx1=Math.max(X1,dx1),by0=Math.min(Y0,dy0),by1=Math.max(Y1,dy1);
        const k=Math.min((W-2*ZP)/(bx1-bx0),(H-2*ZP)/(by1-by0));
        if(!best||k>best.k+1e-6)best={k,Dw,R,side,cells,sh,ax,ay,X0,X1,Y0,Y1};
      }
    }
  }
  // assign rooms to cells: the middle of the cluster is for occupied rooms, the rim for empty ones
  const cells=best.cells.map(c=>({...c,x:c.d*32*Pc,y:c.r*16*Pc}));
  const cxm=cells.reduce((a,c)=>a+c.x,0)/cells.length,cym=cells.reduce((a,c)=>a+c.y,0)/cells.length;
  const ds=c=>Math.hypot((c.x-cxm)/2,c.y-cym);
  const deckC=[best.ax+(best.sh.w-best.sh.d)*16,best.ay+(best.sh.w+best.sh.d)*8];
  const byCentre=cells.slice().sort((a,b)=>ds(a)-ds(b)),occCells=byCentre.slice(0,occ.length),rimCells=byCentre.slice(occ.length);
  const near=c=>Math.hypot(c.x-deckC[0],(c.y-deckC[1])*2);
  const ci=occ.findIndex(p=>p.room.control);
  if(ci>=0){
    const ctlCell=occCells.slice().sort((a,b)=>near(a)-near(b))[0];
    occCells.splice(occCells.indexOf(ctlCell),1);occCells.unshift(ctlCell);
    const [cp]=occ.splice(ci,1);occ.unshift(cp);
  }
  const cellG=c=>{const rr=(c.r-c.d)/2,ii=(c.r+c.d)/2;return [ii*Pc,rr*Pc]};
  occ.forEach((p,i)=>{const [gx,gy]=cellG(occCells[i]);p.rx=gx+(U-p.s)/2;p.ry=gy+(U-p.s)/2});
  const rimOrder=rimCells.slice().sort((a,b)=>near(b)-near(a));
  emp.forEach((p,i)=>{
    const per=quad?4:1,c=rimOrder[Math.floor(i/per)],[gx,gy]=cellG(c),q=i%per;
    p.s=es;
    if(quad){p.rx=gx+.3+(q%2)*(es+.0);p.ry=gy+.3+Math.floor(q/2)*es}
    else{p.rx=gx+(U-es)/2;p.ry=gy+(U-es)/2}
  });
  // machine deck, placed from the winning anchor (converted from screen back to grid units)
  const sh=best.sh,ax=best.ax,ay=best.ay;
  const mrx=(ax/32+ay/16)/2,mry=(ay/16-ax/32)/2;
  const bays=[];
  sh.rows.forEach((row,q)=>{let gx=mrx+1.2;for(const b of row){const w=bayWidth(b);bays.push({b,w,gx,gy:mry+1.8+BAYROW*q});gx+=w+3.3}});
  const mach={rx:mrx,ry:mry,w:sh.w,d:sh.d,bays};
  // each room's patch panel sits on the rim vertex that faces the machine room
  for(const p of plans){
    const cx=P(p.rx+p.s/2,p.ry+p.s/2,0),vs=[P(p.rx+p.s,p.ry,0),P(p.rx+p.s,p.ry+p.s,0),P(p.rx,p.ry+p.s,0)];
    const dir=[deckC[0]-cx[0],deckC[1]-cx[1]],dl=Math.hypot(dir[0],dir[1])||1,u=[dir[0]/dl,dir[1]/dl];
    let bv=vs[0],bs=-1e9;for(const v of vs){const sc=(v[0]-cx[0])*u[0]+(v[1]-cx[1])*u[1];if(sc>bs){bs=sc;bv=v}}
    p.port={x:bv[0]+u[0]*10,y:bv[1]-WALL*.55,u,n:0};
  }
  return {plans,mach,U,fit:best};
}

function clear(){for(const k in LAY)while(LAY[k].firstChild)LAY[k].removeChild(LAY[k].firstChild)}

function drawRoom(p,bb){
  const {room,rx,ry,s}=p,col=roomColor(room.slug),ctl=!!room.control,empty=!p.desks.length;
  const g=S("g",{opacity:empty?.55:1,class:empty?"emptyroom":""},LAY.floor),z=ctl?6:0;
  if(ctl)prism(g,rx,ry,s,s,6,0,{t:mix("#1f232d",col.ac,.16),l:mix("#2b303c",col.ac,.3),r:mix("#222732",col.ac,.22),s:mix("#2a2e38",col.ac,.6)});
  else diamond(g,rx,ry,s,s,0,mix("#1a1d25",col.ac,.10),mix("#2a2e38",col.ac,.55),{"stroke-width":1.5});
  if(ctl)diamond(g,rx,ry,s,s,z,mix("#1f232d",col.ac,.16),mix("#2a2e38",col.ac,.6),{"stroke-width":1.5});
  for(let k=1;k<s;k++){ // faint tile lines
    S("line",{x1:P(rx+k,ry,z)[0],y1:P(rx+k,ry,z)[1],x2:P(rx+k,ry+s,z)[0],y2:P(rx+k,ry+s,z)[1],stroke:"#ffffff",opacity:.035},g);
    S("line",{x1:P(rx,ry+k,z)[0],y1:P(rx,ry+k,z)[1],x2:P(rx+s,ry+k,z)[0],y2:P(rx+s,ry+k,z)[1],stroke:"#ffffff",opacity:.035},g);
  }
  S("polygon",{points:pts([P(rx,ry,z),P(rx,ry+s,z),P(rx,ry+s,WALL),P(rx,ry,WALL)]),fill:mix("#20242e",col.ac,.22),stroke:mix("#2a2e38",col.ac,.6)},g);
  S("polygon",{points:pts([P(rx,ry,z),P(rx+s,ry,z),P(rx+s,ry,WALL),P(rx,ry,WALL)]),fill:mix("#262b36",col.ac,.30),stroke:mix("#2a2e38",col.ac,.6)},g);
  S("polygon",{points:pts([P(rx,ry,WALL),P(rx+s,ry,WALL),P(rx+s,ry,WALL+3),P(rx,ry,WALL+3)]),fill:col.ac,opacity:.8},g);
  S("polygon",{points:pts([P(rx,ry,WALL),P(rx,ry+s,WALL),P(rx,ry+s,WALL+3),P(rx,ry,WALL+3)]),fill:col.ac,opacity:.6},g);
  const wallPx=(s-1)*35.8;  // text length along a wall, in screen px
  const tsz=s<6?15:18,o=P(rx+.5,ry,WALL-13),tm=`matrix(1,.5,0,1,${f1(o[0])},${f1(o[1])})`;
  const tcap=Math.floor(wallPx/(tsz*.56));
  const title=S("text",{transform:tm,"font-size":tsz,"font-weight":700,fill:mix(col.ac,"#ffffff",.35),class:"lo roomtitle"},g,clip(room.title,tcap));
  const title2=S("text",{transform:tm,"font-size":Math.min(tsz,Math.max(11,wallPx/(room.title.length*.58))),"font-weight":700,fill:mix(col.ac,"#ffffff",.35),class:"hi roomtitle"},g,room.title);
  for(const e of [title,title2]){e.style.cursor="zoom-in";e.addEventListener("click",ev=>{ev.stopPropagation();ctx.zoomTo("room:"+room.slug)})}
  const all=room.projects||[],psz=12,cap=Math.floor(wallPx/(psz*.56));
  const o2=P(rx,ry+s-.5,WALL-24),o3=P(rx,ry+s-.5,WALL-10);
  if(all.length&&!ctl){
    let shown=[],used=0;
    for(const pj of all){const add=pj.length+3;if(used+add+(all.length>shown.length+1?5:0)>cap&&shown.length)break;shown.push(pj);used+=add}
    const pr=shown.join(" · ")+(all.length>shown.length?"  +"+(all.length-shown.length):"");
    const o1=P(rx,ry+s-.5,WALL-14);
    S("text",{transform:`matrix(1,-.5,0,1,${f1(o1[0])},${f1(o1[1])})`,"font-size":psz,fill:mix("#a4abb9",col.ac,.25),class:"lo sm"},g,clip(pr,cap));
    // zoomed in: the whole list, wrapped onto two lines
    const cap2=Math.floor(wallPx/(11*.56)),ls=[[],[]];let li=0,u=0;
    for(const pj of all){const add=pj.length+3;if(u+add>cap2&&li<1){li=1;u=0}if(u+add>cap2&&li===1){break}ls[li].push(pj);u+=add}
    const left=all.length-ls[0].length-ls[1].length;
    [[ls[0].join(" · "),o2],[ls[1].join(" · ")+(left>0?"  +"+left:""),o3]].forEach(([txt,oo])=>{if(txt)S("text",{transform:`matrix(1,-.5,0,1,${f1(oo[0])},${f1(oo[1])})`,"font-size":11,fill:mix("#a4abb9",col.ac,.25),class:"hi"},g,txt)});
  }
  if(ctl){ // mission control: a wall of small monitors beside the title, a big board on the other wall
    const mo=P(rx,ry,WALL-3),mg=S("g",{transform:`matrix(1,.5,0,1,${f1(mo[0])},${f1(mo[1])})`},g);
    const x0=Math.max(tsz*7.5,wallPx*.42),cols=Math.max(3,Math.floor((wallPx-x0-8)/17));
    for(let r=0;r<2;r++)for(let c=0;c<cols;c++){
      const on=((r*7+c*3)%5)!==0,hue=["#7dd3fc","#7dff9a","#ffd24a","#ff9f43"][(r+c*2)%4];
      S("rect",{x:f1(x0+c*17),y:f1(2+r*15),width:14,height:11,rx:1.5,fill:on?mix("#10131a",hue,.5):"#10131a",stroke:"#3a4150","stroke-width":.8},mg);
    }
    const bo=P(rx,ry+s-.5,WALL-4),bg=S("g",{transform:`matrix(1,-.5,0,1,${f1(bo[0])},${f1(bo[1])})`},g);
    S("rect",{x:18,y:2,width:Math.max(40,wallPx-36),height:27,rx:2,fill:"#10131a",stroke:col.ac,"stroke-opacity":.7},bg);
    for(let i=0;i<7;i++){const w=(wallPx-52)*(.25+((i*37)%60)/100);S("rect",{x:26,y:5+i*3.5,width:f1(Math.min(w,wallPx-52)),height:2,fill:col.ac,opacity:.35+((i*13)%5)/10},bg)}
  }
  for(const c of [P(rx,ry+s,0),P(rx+s,ry,0),P(rx,ry,WALL+3),P(rx+s,ry+s,0),P(rx,ry+s,WALL)])bb.addP(c);
  targets.push({id:"room:"+room.slug,x0:P(rx,ry+s,0)[0]-14,x1:P(rx+s,ry,0)[0]+14,y0:P(rx,ry,WALL+3)[1]-24,y1:P(rx+s,ry+s,0)[1]+16});
  if(empty){const c=P(rx+s/2,ry+s/2,z);S("text",{x:c[0],y:c[1]+4,"text-anchor":"middle","font-size":11,fill:"#6f7788"},g,"nobody here")}
}

function drawMachine(m,bb){
  const g=LAY.floor,{rx,ry,w,d}=m,ac="#7a8aa8";
  diamond(g,rx,ry,w,d,0,"#171a21","#3a4150",{"stroke-width":1.5});
  for(let k=1;k<w;k+=1)S("line",{x1:P(rx+k,ry)[0],y1:P(rx+k,ry)[1],x2:P(rx+k,ry+d)[0],y2:P(rx+k,ry+d)[1],stroke:"#fff",opacity:.03},g);
  for(let k=1;k<d;k+=1)S("line",{x1:P(rx,ry+k)[0],y1:P(rx,ry+k)[1],x2:P(rx+w,ry+k)[0],y2:P(rx+w,ry+k)[1],stroke:"#fff",opacity:.03},g);
  S("polygon",{points:pts([P(rx,ry,0),P(rx,ry+d,0),P(rx,ry+d,WALL),P(rx,ry,WALL)]),fill:"#21252f",stroke:"#3a4150"},g);
  S("polygon",{points:pts([P(rx,ry,0),P(rx+w,ry,0),P(rx+w,ry,WALL),P(rx,ry,WALL)]),fill:"#272c38",stroke:"#3a4150"},g);
  S("polygon",{points:pts([P(rx,ry,WALL),P(rx+w,ry,WALL),P(rx+w,ry,WALL+3),P(rx,ry,WALL+3)]),fill:ac,opacity:.7},g);
  const o=P(rx+w-6.8,ry,WALL-13);
  S("text",{transform:`matrix(1,.5,0,1,${f1(o[0])},${f1(o[1])})`,"font-size":22,"font-weight":700,fill:"#c9d3e6"},g,"machine room");
  for(const c of [P(rx,ry+d,0),P(rx+w,ry,0),P(rx,ry,WALL+3),P(rx+w,ry+d,0)])bb.addP(c);
  // a lane painted on the floor in front of the bays
  S("polygon",{points:pts([P(rx+.5,ry+d-1.4,0),P(rx+w-.5,ry+d-1.4,0),P(rx+w-.5,ry+d-.8,0),P(rx+.5,ry+d-.8,0)]),fill:"#e0c04a",opacity:.13},g);
}

function build(D,bx){
  clear();
  const lay=layout(D,bx),bb=new Box();
  R={bb,links:[],plates:[],boxes:new Map(),seats:new Map()};targets.length=0;
  for(const p of lay.plans.slice().sort((a,b)=>a.rx+a.ry-b.rx-b.ry))drawRoom(p,bb);
  drawMachine(lay.mach,bb);

  // boxes (one bay each), back to front along gx
  for(const bay of lay.mach.bays){
    const b=bay.b,spr=mkSprite(spriteKind(b),LAY.boxes,bay.gx,bay.gy,b.id,b.nodes.length);
    spr.bay=bay;spr.b=b;R.boxes.set(b.id,spr);
    if(spr.top)bb.addP([spr.top[0],spr.top[1]-26]);
    const sx=spr.front;bb.addP([sx[0]-70,sx[1]+90]);bb.addP([sx[0]+70,sx[1]+90]);
    const hs=P(bay.gx-1.1,bay.gy+spr.d+.5,0),he=P(bay.gx+.3,bay.gy+spr.d-.05,5);
    const hz=hose(LAY.boxes,`M${f1(hs[0])},${f1(hs[1])} C${f1(hs[0]+26)},${f1(hs[1]+4)} ${f1(he[0]-16)},${f1(he[1]+10)} ${f1(he[0])},${f1(he[1])}`);
    spr.hose=hz;
    spr.g.addEventListener("mousemove",ev=>TIP.show(boxTitle(b,loadOf(b.id)),ev));spr.g.addEventListener("mouseleave",TIP.hide);
    R.plates.push({spr,b,p:null,n:-1});
    targets.push({id:"box:"+b.id,x0:sx[0]-92,x1:sx[0]+92,y0:(spr.top?spr.top[1]-70:sx[1]-150),y1:sx[1]+110});
  }

  // seats: rows of desks centred in each room's floor
  for(const p of lay.plans){
    const T=P(p.rx,p.ry,0),fh=p.s*32;
    p.rows.forEach((row,ri)=>{
      const baseY=T[1]+fh*.58+(ri-(p.rows.length-1)/2)*ROWH-(p.room.control?6:0);
      const rw=row.reduce((a,d)=>a+slotW(d),0);
      let x=T[0]-rw/2;
      for(const d of row){
        const sw=slotW(d),cx=x+(d.subs.length?98:sw/2);
        R.seats.set(d.main.key,{x:cx,y:baseY,sc:1,ag:d.main,room:p.room.slug,desk:d});
        d.subs.forEach((sa,i)=>{const r=i>>1,c=i&1; // third and later subagents wrap into smaller rows under the first two
          R.seats.set(sa.key,{x:cx+168+c*136,y:baseY+12+r*44,sc:r?.7:.8,ag:sa,room:p.room.slug,desk:d,sub:true})});
        x+=sw;
      }
    });
  }
  const cnt=new Map();
  for(const sd of R.seats.values())if(!sd.sub){const k=sd.room+"\u0000"+sd.desk.project;cnt.set(k,(cnt.get(k)||0)+1)}
  for(const sd of R.seats.values())sd.dup=!sd.sub&&cnt.get(sd.room+"\u0000"+sd.desk.project)>1;
  const seats=[...R.seats.values()].sort((a,b)=>a.y-b.y);
  for(const sd of seats){
    const col=roomColor(sd.room),gR=S("g",null,LAY.floor);
    const w=sd.sub?44:58,h=w*.45;
    S("polygon",{points:pts([[sd.x-w,sd.y+4],[sd.x,sd.y+4-h],[sd.x+w,sd.y+4],[sd.x,sd.y+4+h]]),fill:mix("#1c2029",col.ac,.28),stroke:col.ac,"stroke-opacity":.55},gR);
    bb.add(sd.x-60,sd.y-70);bb.add(sd.x+60,sd.y+70);
  }
  // cables
  const links=[];
  for(const sd of seats)for(const u of sd.ag.uses){
    const spr=R.boxes.get(u.box);if(!spr)continue;
    const users=D.by[u.box]||[],k=users.length,i=users.findIndex(x=>x[0]===sd.ag);
    const t=(i+1)/(k+1),q=P(spr.bay.gx+t*spr.w,spr.bay.gy+spr.d+.1,0);
    const plan=lay.plans.find(p=>p.room.slug===sd.room);
    links.push({sd,u,spr,q,i,k,idx:links.length,plan});
  }
  // patch panel jacks: cables from one room leave through its panel, ordered by destination box
  const byRoom=new Map();
  for(const lk of links){if(!lk.plan)continue;(byRoom.get(lk.plan)||byRoom.set(lk.plan,[]).get(lk.plan)).push(lk)}
  for(const [plan,ls] of byRoom){
    ls.sort((a,b)=>a.q[0]-b.q[0]||a.idx-b.idx);
    ls.forEach((lk,j)=>{lk.jack=j;lk.njack=ls.length});
    drawPanel(plan,ls.length,bb);
  }
  for(const lk of links)drawLink(lk,bb);
  // mascots + plates
  const live=new Set();
  for(const sd of seats){
    const a=sd.ag,col=roomColor(sd.room),m=mascotFor("A:"+a.key,col,sd.sub?.82:1);live.add("A:"+a.key);
    const gg=S("g",{class:"lk","data-k":a.key},LAY.agents);
    putMascot(gg,m,sd.x,sd.y);
    sd.m=m;
    const pl=plate(LAY.over,sd.x,sd.y+12,[{t:"",bold:true,size:sd.sub?10.5:12,fill:"#e6e8ee"},{t:"",size:10,mono:true},{t:"",size:10}],sd.sub?104:134,PK);
    S("rect",{x:f1(sd.x-60),y:f1(sd.y-72),width:120,height:80,fill:"transparent"},gg);
    gg.addEventListener("mouseenter",()=>focus(a.key));gg.addEventListener("mouseleave",()=>focus(null));
    sd.pl=pl;if(sd.sub)pl.g.classList.add("sm");
  }
  pruneMascots("A:",live);
  R.links=links;R.lay=lay;
  if(!(bb.x1>bb.x0)){bb.add(-300,-100);bb.add(300,300)}
}

function drawPanel(plan,n,bb){
  const {x,y,u}=plan.port,col=roomColor(plan.room.slug).ac,g=S("g",null,LAY.cables);
  const w=Math.max(18,n*8+8),ang=Math.atan2(u[1],u[0])*180/Math.PI;
  S("rect",{x:f1(x-w/2),y:f1(y-6),width:w,height:12,rx:3,fill:"#0f1115",stroke:col,"stroke-opacity":.8,"stroke-width":1.2},g);
  for(let j=0;j<n;j++)S("circle",{cx:f1(x-w/2+8+j*8-(n>1?0:4)),cy:f1(y),r:2.4,fill:"#0b0d11",stroke:col,"stroke-width":1},g);
  bb.add(x-w/2,y-8);bb.add(x+w/2,y+8);
}
function drawLink(lk,bb){
  const {sd,u,spr,q,idx}=lk,a=sd.ag,col=roomColor(sd.room).ac;
  const s0=[sd.x+4*sd.sc,sd.y-18*sd.sc],e0=[q[0],q[1]-2];
  // seat -> its room's patch-panel jack -> overhead run -> socket on the box
  const pt=lk.plan&&lk.plan.port,ju=pt?pt.u:[1,0],nj=lk.njack||1;
  const jx=pt?pt.x+(lk.jack-(nj-1)/2)*8*(Math.abs(ju[1])>Math.abs(ju[0])?1:.6):s0[0],jy=pt?pt.y:s0[1]-120;
  const jk=[jx,jy],span=Math.hypot(e0[0]-jk[0],e0[1]-jk[1]);
  const c1=[s0[0]+(jx-s0[0])*.15,s0[1]-70-(lk.jack||0)*5],c2=[jx-ju[0]*38,jy-ju[1]*38-12];
  const c3=[jx+ju[0]*Math.min(110,span*.3),jy+ju[1]*Math.min(110,span*.3)-30-Math.min(60,span*.08)-(lk.jack||0)*3];
  const c4=[e0[0]-(e0[0]-jx)*.06,e0[1]-34-Math.min(70,span*.1)];
  const F=p=>f1(p[0])+","+f1(p[1]);
  const d=`M${F(s0)} C${F(c1)} ${F(c2)} ${F(jk)} C${F(c3)} ${F(c4)} ${F(e0)}`;
  const g=S("g",{class:"lk","data-k":a.key},LAY.cables);
  lk.g=g;lk.col=col;
  S("path",{d,fill:"none",stroke:"#0b0d11","stroke-width":5,opacity:.55,"stroke-linecap":"round"},g);
  lk.base=S("path",{d,fill:"none",stroke:col,"stroke-width":2.2,"stroke-linecap":"round"},g);
  lk.flow=S("path",{d,fill:"none",stroke:"#ffffff","stroke-width":1.4,"stroke-linecap":"round","stroke-dasharray":"3 9",opacity:.7,class:"flow"},g);
  lk.flow.style.setProperty("--d","1s");
  // socket on the box's pad
  S("ellipse",{cx:q[0],cy:q[1]+1,rx:9,ry:4.5,fill:"#0b0d11",stroke:col,"stroke-width":1.6},g);
  S("text",{x:q[0],y:q[1]+3.6,"text-anchor":"middle","font-size":6.5,"font-weight":700,fill:col},g,clip(sd.desk.project||"",3).toUpperCase());
  const mid=bez(jk,c3,c4,e0,.5+((lk.jack||0)%3-1)*.07);lk.mid=mid;
  // crates: travelling while the call is short, parked at the socket once it is a long wait
  lk.travel=S("g",null,g);lk.parked=S("g",{transform:`translate(${f1(q[0]+14)},${f1(q[1]-6)})`},g);
  const pc=crate(lk.parked,col);pc.setAttribute("class","bob");
  for(let i=0;i<2;i++){
    const c=S("g",null,lk.travel);crate(c,col);
    if(!REDUCED){const am=S("animateMotion",{dur:"2.6s",begin:(i*1.3)+"s",repeatCount:"indefinite",path:d,keyPoints:"0;1",keyTimes:"0;1",calcMode:"linear"},c)}
    else{const p=bez(jk,c3,c4,e0,.25+.35*i);c.setAttribute("transform",`translate(${f1(p[0])},${f1(p[1])})`)}
  }
  // pill at the apex
  const pg=S("g",{transform:`translate(${f1(mid[0])},${f1(mid[1])})`},g);
  lk.pill=pg;lk.rect=S("rect",{x:-34,y:-8.5,width:68,height:17,rx:8.5,fill:"#0f1115",stroke:col,"stroke-width":1.2},pg);
  lk.hg=hourglass(pg,-24,0,"#ffb454");
  lk.txt=S("text",{x:6,y:3.8,"text-anchor":"middle","font-size":10,fill:"#e6e8ee",class:"mono"},pg,"");
  bb.add(mid[0]-40,mid[1]-14);
  g.addEventListener("mouseenter",()=>focus(a.key));g.addEventListener("mouseleave",()=>focus(null));
}
function focus(key){
  ctx.g.classList.toggle("focus",!!key);
  ctx.g.querySelectorAll(".lk").forEach(e=>e.classList.toggle("on",e.dataset.k===key));
}

/* dynamic part: runs every second and on every metrics message */
function refresh(){
  if(!R)return;
  const now=nowS(),D=derive();
  for(const sd of R.seats.values()){
    const a=D.agents.find(x=>x.key===sd.ag.key);if(!a)continue;sd.ag=a;
    updateMascot(sd.m,a,now);
    const pl=sd.pl,hb=(boxes().find(b=>b.id===a.home)||{label:a.home.replace(/^host:/,"")});
    const nm=a.main?(sd.dup?clip(a.project,ctx.lod.zin?24:11)+" #"+a.sid.slice(-4):clip(a.project,ctx.lod.zin?30:17)):"↳ "+clip(a.type||"subagent",12);
    const st=a.state==="ended"?"DONE":LABEL[a.state]+" "+fmt(now-a.since);
    pl.setLine(0,nm,"#e6e8ee");pl.setLine(1,st,CHIP[a.state]);
    pl.setLine(2,a.main?"on "+clip(hb.label,16):a.type?"":"",hb.color||"#a4abb9");
  }
  for(const lk of R.links){
    const a=D.agents.find(x=>x.key===lk.sd.ag.key);if(!a)continue;
    const u=a.uses.find(x=>x.box===lk.u.box);if(!u)continue;
    const waiting=u.waiting,queued=u.queued,stalled=u.stalled;
    const base=lk.base,fl=lk.flow;
    base.setAttribute("stroke-dasharray",stalled?"1 6":queued?"6 5":waiting?"9 5":"none");
    base.setAttribute("stroke",stalled?"#ff5a3d":queued?"#8a93a9":waiting?"#ffb454":lk.col);
    fl.setAttribute("opacity",(waiting||queued||stalled)?0:.7);
    lk.travel.style.display=(waiting||queued||stalled)?"none":"";
    lk.parked.style.display=(waiting||queued||stalled)?"":"none";
    lk.hg.style.display=(waiting||queued)?"":"none";
    const lab=clip((M.site.find(b=>b.id===u.box)||{label:u.box}).label,10);
    const rank=queued?" #"+((D.by[u.box]||[]).findIndex(x=>x[0]===a&&x[1].box===u.box)+1):"";
    lk.txt.textContent=(stalled?"no answer ":queued?"queued":lab)+" "+fmt(now-u.since)+(queued?rank:"");
    const wd=Math.max(68,lk.txt.textContent.length*6.1+30);
    lk.rect.setAttribute("x",f1(-wd/2));lk.rect.setAttribute("width",f1(wd));
    lk.hg.setAttribute("transform",`translate(${f1(-wd/2+11)},0)`);
    lk.txt.setAttribute("x",f1(((waiting||queued)?7:0)));
    lk.rect.setAttribute("stroke",stalled?"#ff5a3d":queued?"#8a93a9":waiting?"#ffb454":lk.col);
  }
  for(const pr of R.plates){
    const L=loadOf(pr.b.id),nl=nodeLoads(pr.b);
    pr.spr.update(L,nl);pr.spr.hose&&pr.spr.hose.set(L.rx);
    const lines=boxLines(pr.b,L,nl);
    if(!pr.p||pr.n!==lines.length){
      if(pr.p)pr.p.g.remove();
      pr.p=plate(LAY.over,pr.spr.front[0],pr.spr.front[1]+22,lines,128,PK);pr.n=lines.length;
      pr.p.g.style.cursor="zoom-in";pr.p.g.addEventListener("click",ev=>{ev.stopPropagation();ctx.zoomTo("box:"+pr.b.id)});
    }
    lines.forEach((l,i)=>pr.p.setLine(i,l.t,l.fill||(i?"#a4abb9":"#e6e8ee")));
    const users=(D.by[pr.b.id]||[]);
    const msg=users.length?users.length+" job"+(users.length>1?"s":""):"";
    pr.spr.g.setAttribute("aria-label",pr.b.label+" "+msg);
  }
}


return {id:"rooms",title:"rooms",legend:"rooms above, machine room below: a patch cable from a room's panel to a box = work sent there, dashed amber = waiting on it, grey = queued behind another job",
  prefix:"A:",build(D,bx){build(D,bx)},refresh(){refresh()},get bb(){return R&&R.bb},get targets(){return targets},
  sigOf(D,bx){const sz=ctx.size();return JSON.stringify([Math.round(sz[0]/sz[1]*10),D.agents.map(a=>[a.key,a.room,a.home,a.main,a.uses.map(u=>[u.box,u.queued,u.stalled])]),bx.map(b=>[b.id,b.kind,b.nodes.length]),M.rooms.map(r=>[r.slug,r.title,r.control,(r.projects||[]).length])])}};
}
