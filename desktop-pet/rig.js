'use strict';
(function(api) {
  const limit=(v,lo,hi,def=0)=>typeof v==='number' && Number.isFinite(v)? Math.min(hi,Math.max(lo,v)):def;
  const entry=(map,k)=>map && typeof k==='string' && Object.hasOwn(map,k) ? map[k] : undefined;
  const rad=Math.PI/180;
  const pair=(v,def)=>Array.isArray(v) && v.length===2 && v.every(n=>Number.isFinite(n)&&Math.abs(n)<=32768)?v:def;

  async function image(url){
    if(typeof url!=='string' || !/^data:image\/(?:png|jpeg);base64,/.test(url))throw Error('Invalid texture');
    const img=new Image();
    img.src=url;
    await img.decode();
    return img;
  }

  // Ordered rules must include the strongest active emotion. A user binding
  // takes precedence over any rule that would consume the same emotion.
  function combination(model,settings,layers){
    const rules=model.kind==='rig' && model.manifest?.expressionRules;
    if(!rules?.length)return;
    const active=new Map();
    let lead,peak=0;
    for(const {emotion,intensity} of layers.slice(0,3)){
      const w=limit(intensity,0,1);
      if(w>peak){peak=w;lead=emotion}
      if(w>(active.get(emotion)||0))active.set(emotion,w);
    }
    for(const {when,expression} of rules){
      if(!when.some(c=>c.emotion===lead))continue;
      if(when.every(({emotion,min=0,max=1})=>{
        const w=active.get(emotion);
        return w>=min && w<=max && !model.expressions.includes(entry(settings.expressions,emotion));
      }))return [{name:expression,weight:1}];
    }
  }

  // Smooth competing expressions by their relative intensities. Unmapped
  // layers do not dilute explicit mappings, and zero intensity has no effect.
  function mapped(model,settings,layers){
    const rule=combination(model,settings,layers);
    if(rule)return rule;
    const weights=new Map();
    for(const item of layers.slice(0,3)){
      const name=entry(settings.expressions,item.emotion)||entry(model.manifest?.emotionMap,item.emotion)||item.emotion;
      const w=limit(item.intensity,0,1);
      if(w && model.expressions.includes(name))weights.set(name,(weights.get(name)||0)+w);
    }
    const sum=Math.max(1,[...weights.values()].reduce((a,b)=>a+b,0));
    return Array.from(weights,([name,w])=>({name,weight:w/sum}));
  }

  function sample(model,settings,state){
    const expressions=state.preview?.expression ? [{name:state.preview.expression,weight:1}] : mapped(model,settings,state.layers);
    const m=model.manifest;
    const event=state.tap || state.activity;
    const motion=state.preview?.motion||entry(settings.actions,event)||entry(m?.actionMap,event)||event;
    const effects={};
    const add=(obj,k)=>{
      for(const key of ['tilt','lookX','lookY','brow','arch','squint','flutter','earL','earR','sway','nod','blush','breath','smile','pupil']){
        const cap=key==='earL'||key==='earR'?18:10;
        effects[key]=(effects[key]||0)+limit(obj?.[key],-cap,cap)*k;
      }
    };
    for(const e of expressions)add(entry(m?.expressions,e.name),e.weight);
    add(entry(m?.motions,motion),1);
    // One coherent illustrated face, even while motion parameters blend.
    const primary=expressions.reduce((best,e)=>!best||e.weight>best.weight?e:best,null);
    const face=entry(m?.expressions,primary?.name);
    return {expressions,motion:typeof motion==='string'?motion:'',effects,frame:face?.frame??0};
  }

  function spring(){
    let p=0,v=0;
    return (target,dt,frequency=17)=>{
      const n=Math.ceil(120*dt);
      for(let i=0;i<n;i++){
        v+=((target-p)*frequency*frequency-1.7*frequency*v)*dt/n;
        p+=v*dt/n;
      }
      return p;
    };
  }

  function camera(m,view){
    const spec=entry(m.cameras,view);
    const fraction=view==='face'?.31:view==='bust'?.59:1;
    const w=m.width,h=m.height*fraction;
    return {
      x:limit(spec?.x,-w,2*w,w/2),y:limit(spec?.y,-m.height,m.height*2,h/2),
      width:limit(spec?.width,1,65536,Math.max(w*fraction,h*.7)),
      height:limit(spec?.height,1,65536,h)
    };
  }

  function transform(c,pivot,degrees,dx=0,dy=0,sx=1,sy=1){
    c.translate(pivot[0]+dx,pivot[1]+dy);
    c.rotate(degrees*rad);c.scale(sx,sy);c.translate(-pivot[0],-pivot[1]);
  }
  function tile(p,frame){
    const {columns,rows}=p.atlas;
    const w=p.img.width/columns,h=p.img.height/rows;
    return [(frame%columns)*w,Math.floor(frame/columns)*h,w,h];
  }
  function paint(c,p,color,frame=0){
    if(p.atlas){
      c.drawImage(p.img,...tile(p,frame),p.x,p.y,p.w,p.h);
      return;
    }
    if(typeof color==='string' && /^#[a-f0-9]{8}$/i.test(color)){
      if(p.tintColor!==color){
        const canvas=document.createElement('canvas');
        const factor=Math.min(1,1536/Math.max(p.img.width,p.img.height));
        canvas.width=Math.ceil(p.img.width*factor);
        canvas.height=Math.ceil(p.img.height*factor);
        const g=canvas.getContext('2d');
        g.drawImage(p.img,0,0,canvas.width,canvas.height);
        g.globalCompositeOperation='source-atop';g.fillStyle=color;
        g.fillRect(0,0,canvas.width,canvas.height);
        p.tinted=canvas;p.tintColor=color;
      }
      c.drawImage(p.tinted,p.x,p.y,p.w,p.h);
    }else c.drawImage(p.img,p.x,p.y,p.w,p.h);
  }

  function eyeLayer(list,parts,eye) {
    if(!Array.isArray(eye.mask) || !Array.isArray(eye.moving))return;
    const layers=eye.mask.slice(0,12).map(k=>parts.get(k)).filter(Boolean);
    const moving=eye.moving.slice(0,12).map(k=>parts.get(k)).filter(Boolean);
    if(!layers.length||!moving.length)return;
    const x=Math.min(...layers.map(p=>p.x)),y=Math.min(...layers.map(p=>p.y));
    const w=Math.max(...layers.map(p=>p.x+p.w))-x,h=Math.max(...layers.map(p=>p.y+p.h))-y;
    const s=Math.min(4,512/Math.max(w,h));
    const make=()=>{const a=document.createElement('canvas');a.width=Math.ceil(w*s);a.height=Math.ceil(h*s);return a.getContext('2d')};
    const mask=make(),g=make();
    mask.setTransform(s,0,0,s,-s*x,-s*y);
    let maskFrame=-1;
    const illustrated=layers.some(p=>p.atlas);
    g.setTransform(s,0,0,s,-s*x,-s*y);
    const travel=pair(eye.travel,[w*.06,h*.06]);
    const slot=list.findIndex(o=>layers.includes(o));
    if(slot<0)return;
    for(const p of [...layers,...moving])p.skip=true;
    list[slot].eye=(c,input)=>{
      const frame=illustrated?(input.frame??0):0;
      if(frame!==maskFrame){
        mask.globalCompositeOperation='source-over';
        mask.clearRect(x,y,w+1,h+1);
        layers.forEach(p=>paint(mask,p,null,frame));
        if(!illustrated){
          mask.globalCompositeOperation='source-in';
          const shade=mask.createLinearGradient(x,y,x,y+h);
          shade.addColorStop(0,'#997f7f');shade.addColorStop(1,'#fffaf6');
          mask.fillStyle=shade;mask.fillRect(x,y,w,h);
        }
        maskFrame=frame;
      }
      g.clearRect(x,y,w+1,h+1);
      g.globalCompositeOperation='source-over';g.drawImage(mask.canvas,x,y,w,h);
      g.globalCompositeOperation='source-atop';g.save();
      g.translate(travel[0]*input.x,travel[1]*input.y);
      const iris=moving[0],cx=iris.x+iris.w/2,cy=iris.y+iris.h/2;
      const size=limit(input.pupil,.85,1.15,1);
      transform(g,[cx,cy],0,0,0,size,size);
      moving.forEach(p=>paint(g,p,null,input.frame));g.restore();c.drawImage(g.canvas,x,y,w,h);
    };
  }

  function blush(c,eyes,amount){
    if(!amount)return;
    for(const eye of eyes){
      const r=eye.w*.72;
      c.save();
      c.translate(eye.x+eye.w*.5,eye.y+eye.h*1.64);
      c.scale(1,.48);
      const shade=c.createRadialGradient(0,0,0,0,0,r);
      shade.addColorStop(0,'#f15569aa');shade.addColorStop(1,'#ea5a7000');
      c.fillStyle=shade;c.globalAlpha=limit(amount,0,1);
      c.fillRect(-r,-r,r*2,r*2);c.restore();
    }
  }

  // Test the actual painted pixels front to back, including deformed meshes.
  function hitLayers(layers,x,y,fallback,probe){
    for(let i=layers.length-1;i>=0;i--){
      const {matrix,part:p,zone,frame}=layers[i];
      const pt=matrix.inverse().transformPoint({x,y});
      const margin=p.mesh?Math.max(p.w,p.h)*.32:0;
      const image=p.mesh?.canvas||p.img;
      const u=(pt.x-p.x+margin)/(p.w+2*margin),v=(pt.y-p.y+margin)/(p.h+2*margin);
      if(!(u>=0&&u<1&&v>=0&&v<1))continue;
      probe.clearRect(0,0,1,1);
      const [ox,oy,w,h]=p.atlas?tile(p,frame):[0,0,image.width,image.height];
      probe.drawImage(image,ox+Math.floor(u*w),oy+Math.floor(v*h),1,1,0,0,1,1);
      if(probe.getImageData(0,0,1,1).data[3]>32)return zone||fallback;
    }
    return fallback;
  }

  async function prepare(model){
    let m=model.manifest;
    if(model.kind==='png'){
      const img=await image(model.files['image.png']);
      m={width:img.width,height:img.height,parts:[{img,x:0,y:0,w:img.width,h:img.height,bone:'static'}]};
    }
    let native=null;
    if(model.kind==='cubism'){
      native=await window.PetCubism.create(model);
      m={width:native.canvas.width,height:native.canvas.height,parts:[]};
    }
    const meshes=[],items=[],index=new Map();
    let ears=0,spines=0;
    try {
      for(const p of m.parts){
        if(p.w<=0||p.h<=0||[p.x,p.y,p.w,p.h].some(v=>Math.abs(v)>65536))throw Error('Invalid part geometry');
        const q={...p,img:p.img instanceof Image?p.img:await image(entry(model.files,p.file)),skip:false,mesh:null,eye:null};
        if(q.bone==='ear' && ears<2){
          ears++;
          const root=pair(q.pivot,[q.x+q.w/2,q.y+q.h*.8]);
          const tip=pair(q.tip,[q.x+(q.side==='right'?0:q.w),q.y]);
          q.mesh=window.PetChain.makeEar(q.img,q,root,tip);
        }else if(q.spine && spines<2){
          spines++;
          q.mesh=window.PetChain.makeMesh(q.img,q,q.spine,q.radius);
        }
        q.zone=q.bone==='ear' ? (q.side==='right'?'tapEarRight':'tapEarLeft') :
          q.spine?'tapTail':['eye','head','brow','lips','blink','open','cheek'].includes(q.bone)?'tapHead':
          ['torso','fixed','ribbon'].includes(q.bone)?'tapBody':null;
        q.flex=q.flex || (q.bone==='head' && /^(hair|fringe|lock)/i.test(q.id) ? 'hair' :
          q.bone==='torso' && /^(sleeve|cuff)/i.test(q.id) ? 'cloth' : '');
        if(q.mesh)meshes.push(q.mesh);
        items.push(q);index.set(q.id,q);
      }
      if(Array.isArray(m.eyes))for(const eye of m.eyes.slice(0,2))eyeLayer(items,index,eye);
    }catch(e){meshes.forEach(mesh=>mesh.destroy());native?.destroy();throw e}
    const frames=new Map();
    if(items.some(p=>p.atlas)){
      for(const e of Object.values(m.expressions))frames.set(e.frame,e.closed||[]);
    }
    const root=pair(m.anchor,[m.width/2,m.height*.6]),neck=pair(m.neck,[m.width/2,m.height*.25]);
    const cheeks=items.some(p=>p.bone==='cheek')||!Array.isArray(m.eyes)?[]:m.eyes.slice(0,2)
      .map(e=>index.get(e?.mask?.[0])).filter(Boolean);
    const layers=[],sampleCanvas=document.createElement('canvas');
    sampleCanvas.width=sampleCanvas.height=1;
    const probe=sampleCanvas.getContext('2d',{willReadFrequently:true});
    function render(c,width,height,settings,input){
      layers.length=0;
      let shaded=false;
      const view=camera(m,settings.view);
      const s=Math.min(width/view.width,height/view.height);
      const dx=width/2-view.x*s,dy=height/2-view.y*s;
      c.save();c.translate(dx,dy);c.scale(s,s);
      const costume=entry(m.outfits,settings.outfit);
      if(native){
        native.draw(input);c.drawImage(native.canvas,0,0,m.width,m.height);
      }
      const closed=frames.get(input.frame);
      for(const p of items){
        if(p.skip&&!p.eye)continue;
        const eye=closed?.includes(p.side)?0:p.side==='right'?input.otherEye:input.eye;
        if(p.bone==='blink' && eye>.14 || p.bone==='eye' && eye<=.14)continue;
        if(p.bone==='lips' && input.mouth>.06 || p.bone==='open' && input.mouth<=.06)continue;
        if(p.outfit && p.outfit!==settings.outfit)continue;
        if(p.hidden&&!p.outfit&&!['open','blink'].includes(p.bone))continue;
        if(costume?.hide?.includes?.(p.id))continue;
        c.save();
        if(p.bone!=='fixed' && p.bone!=='static' && !p.spine){
          const lean=limit(input.lean,-.014,.014);
          c.transform(1,0,lean,1,-lean*root[1],0);
          transform(c,root,0,0,0,1,1+input.breath*.0045);
        }
        if(['head','ear','eye','brow','blink','lips','open','cheek'].includes(p.bone)){
          transform(c,neck,input.tilt,0,input.y*m.height*.00045+input.nod*m.height*.0015);
        }
        if(!shaded && ['eye','blink'].includes(p.bone)){
          blush(c,cheeks,input.blush);
          shaded=true;
        }
        if(p.flex){
          const swing=limit(p.flex==='hair'?input.hair:input.cloth,-.06,.06);
          c.transform(1,0,swing,1,-swing*p.y,0);
        }
        const a=pair(p.pivot,[p.x+p.w/2,p.y+p.h/2]);
        const side=p.side==='right'?-1:1;
        switch(p.bone){
          case 'eye': {
            const roll=limit(p.angle,-90,90);
            transform(c,a,roll);transform(c,a,-roll,0,0,1,eye);break;
          }
          case 'lips':transform(c,a,0,0,0,1+.12*(input.smile||0),1+.3*(input.smile||0));break;
          case 'open':transform(c,a,0,0,0,.76+.24*Math.sqrt(input.mouth)+.1*(input.smile||0),.18+.82*input.mouth);break;
          case 'brow':transform(c,a,input.arch*side,0,-input.brow*m.height*.001);break;
          case 'ribbon':transform(c,[a[0],p.y],input.drift*.65+(input.cloth||0)*100);break;
          case 'cheek':c.globalAlpha=limit(p.atlas?settings.blush??1:input.blush,0,1);break;
          case 'static':transform(c,root,input.tilt*.34,0,-input.breath*m.height*.003);break;
        }
        layers.push({matrix:c.getTransform(),part:p,zone:p.zone,frame:input.frame});
        if(p.mesh){
          const drive=p.bone==='ear' ? side*(side===1?input.earL:input.earR)*rad : input.drive;
          p.mesh.draw(c,input.dt,drive);
        }
        else if(p.eye)p.eye(c,input);
        else {
          paint(c,p,entry(costume?.tints,p.id),input.frame);
          if(p.atlas && p.bone==='cheek' && settings.blush>1){
            c.globalAlpha=limit(settings.blush-1,0,1);
            paint(c,p,null,input.frame);
          }
        }
        c.restore();
      }
      c.restore();
      return {x:dx,y:dy,s,headY:dy+s*neck[1]};
    }
    return {render,hit:(x,y,fallback)=>hitLayers(layers,x,y,fallback,probe),destroy(){for(const mesh of meshes)mesh.destroy();native?.destroy()}};
  }
  Object.assign(api,{prepare,sample,mapped,camera,spring,image,limit});
})(typeof module==='object'?module.exports:(window.PetRig={}));
