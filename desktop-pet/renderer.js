'use strict';

const $ = id => document.getElementById(id);
const host = window.petHost;
const api = window.PetRig;
const stage = $('stage');
const ctx = stage.getContext('2d', {willReadFrequently:true});
const input = document.querySelector('textarea');
let current, painter, room, framing, generation = 0, last = 0;
let down, ignoring, pending, bubbleTimer, toolTimer, pendingTimer, pose, spring;
let blinkAt = 0, blinkStart = -1, cursor = {x:0,y:0,until:-1};
const clock = () => performance.now() / 1000;
const tr = (zh,en) => current?.config?.locale === 'en' ? en : zh;
const empty = () => ({activity:'idle',layers:[],energy:80,volume:0,voiceAt:-1,tap:'',tapAt:-5});

function reset() {
  pose=empty();
  spring=Object.fromEntries(['x','y','tilt','earL','earR','brow','arch','lid','mouth','sway','blush']
    .map(k=>[k,api.spring()]));
  blinkAt=clock()+3.5;
  blinkStart=-1;
  cursor.until=-1;
  clearTimeout(bubbleTimer);
  $('bubble').hidden=true;
  $('speech').textContent='';
}
function setIgnore(value) {
  value=!!value && current?.config?.passthrough!==false && !down && $('compose').hidden;
  if(ignoring!==value){ignoring=value;host.ignore(value)}
}
function resize() {
  const ratio=Math.min(devicePixelRatio||1,2);
  stage.width=Math.round(innerWidth*ratio);stage.height=Math.round(innerHeight*ratio);
  last=0;
}
window.addEventListener('resize',resize);
resize();reset();

function bubble(text,notice=false) {
  if(!notice && !current?.settings?.bubble)return;
  clearTimeout(bubbleTimer);
  $('speech').textContent=String(text).slice(0,5000);
  $('speech').scrollTop=0;
  $('bubble').hidden=false;
  setIgnore(false);
  if(!notice)bubbleTimer=setTimeout(()=>{$('bubble').hidden=true},Math.min(25000,4500+text.length*90));
}
function closeInput(){
  $('compose').hidden=true;input.blur();host.interactive(false);
}
function settle(ok,reason) {
  clearTimeout(pendingTimer);
  if(ok) {
    if(input.value===pending)input.value='';
    closeInput();
  }
  const hints={
    session:tr('当前人格不同步，请先在主窗口重新选择人格','Reselect the active profile in chat'),
    recording:tr('正在录音，请先结束录音','Finish recording first'),
    busy:tr('正在回复，请稍后发送','A reply is in progress'),
    duplicate:tr('刚刚已发送相同内容','Message already sent'),
    timeout:tr('未收到发送确认，请先核对聊天记录','No confirmation. Check chat before retrying'),
  };
  $('note').textContent=ok?'':(Object.hasOwn(hints,reason)?hints[reason]:tr('聊天暂不可用，消息未发送','Chat unavailable. Message not sent'));
  $('send').disabled=input.readOnly=false;
  pending=null;
  if(!ok && !$('compose').hidden)input.focus();
}
async function load(event){
  const revision=++generation;
  const switched=current?.profileId!==event.profileId;
  const reuse=!switched && painter && current.model.id===event.model.id;
  current=event;
  if(reuse){
    if(!event.settings.bubble)$('bubble').hidden=true;
    const nextRoom=event.scene ? await api.image(event.scene).catch(()=>null) : null;
    if(generation===revision)room=nextRoom;
    ignoring=undefined;setIgnore(false);
    return;
  }
  if(switched){
    closeInput();
    settle(true);
    input.value='';
    reset();
  }
  if(down)endDrag();
  ignoring=undefined;setIgnore(false);
  painter?.destroy();painter=null;room=null;
  ctx.clearRect(0,0,stage.width,stage.height);
  for(const [id,zh,en] of [['quick','回复','Reply'],['chat','聊天','Chat'],['hide','隐藏','Hide'],['send','发送','Send'],['back','收起','Close']]){
    $(id).textContent=tr(zh,en);
  }
  input.placeholder=tr('输入消息','Message');
  try {
    const next=await api.prepare(event.model);
    if(revision!==generation){next.destroy();return}
    painter=next;
    if(event.scene){
      const bg=await api.image(event.scene).catch(()=>null);
      if(revision===generation)room=bg;
    }
  }catch(e){
    if(revision!==generation)return;
    bubble(event.model.kind==='cubism' ? tr('无法加载模型。请检查 Cubism Core 和素材文件。','Check Cubism Core and the model files.') :
      tr('无法载入形象，请检查素材。','Cannot load this model.'),true);
    showTools(true);
  }
}
host.onEvent(event=>{
  if(event.type==='load'){load(event);return}
  if(!current)return;
  if(event.type==='config'){
    current.settings=event.settings;current.config=event.config;ignoring=undefined;return;
  }
  if(event.profileId!==current.profileId)return;
  switch(event.type){
    case 'state':pose.layers=event.emotionLayers;pose.energy=event.energy;break;
    case 'activity':pose.activity=event.value;break;
    case 'voice':pose.volume=event.level;pose.voiceAt=clock();break;
    case 'bubble':bubble(event.text);break;
    case 'reset':reset();break;
    case 'sent':if(pending!==null && event.text===pending.trim())settle(event.ok,event.reason);break;
  }
});
function animate(time,dt){
  const settings=current.settings, age=time-pose.tapAt;
  const idle=settings.idle!==false,move=api.limit(settings.motion,0,1.5,1);
  if(age>1.65)pose.tap='';
  const {effects:e,expressions,motion}=api.sample(current.model,settings,pose);
  const follow=settings.follow && time<cursor.until;
  const speed=.65+.5*api.limit(pose.energy/100,0,1);
  const drift=idle?Math.sin(time*.88*speed)*move:0;
  const x=spring.x(api.limit((follow?cursor.x:0)+e.lookX,-1,1),dt);
  const y=spring.y(api.limit((follow?cursor.y:0)+e.lookY,-1,1),dt);
  const tilt=spring.tilt(api.limit((x*1.65+drift*.4+e.tilt)*move,-3.8,3.8),dt,8);
  if(idle && time>=blinkAt){blinkStart=time;blinkAt=time+2.9+Math.random()*4.3}
  const elapsed=time-blinkStart;
  const blink=elapsed>.24?1:elapsed<.085?1-elapsed/.085:elapsed<.13?0:(elapsed-.13)/.11;
  const lid=spring.lid(api.limit(e.squint,0,.72),dt,12);
  const eye=api.limit(blink*(1-lid),0,1);
  const wink=pose.tap==='tapHead' && age<.47 ? api.limit((age-.25)*5,0,1) : 1;
  const twitch=phase=>Math.sin(phase*17)*Math.exp(-Math.max(0,phase)*3.5)*Math.max(0,Math.min(1,phase*20));
  const ear=offset=>move*(drift+e.flutter+(follow?.45:0)+10*twitch(age-offset));
  const amplitude=api.limit(1+e.sway,0,2);
  const drive=api.limit((.052*drift*amplitude*speed+Math.sin(age*5.7)*Math.exp(-Math.max(0,age)*.8)*.17*move),-.18,.18);
  const live=time-pose.voiceAt<.22 && pose.volume>0;
  const mouth=spring.mouth(live?pose.volume:0,dt,35);
  return {time,dt,x,y,tilt,drive,eye,otherEye:Math.min(wink,eye),
    breath:idle?move*api.limit(1+e.breath,0,2)*(.5-.5*Math.cos(time*1.54*speed)):0,
    earL:spring.earL(ear(.11),dt,23),earR:spring.earR(ear(0),dt,23),drift,
    brow:spring.brow(e.brow,dt),arch:spring.arch(e.arch,dt),
    nod:e.nod*Math.sin(time*3)*move,blush:spring.blush(e.blush,dt),
    mouth:live?api.limit(mouth,0,1):0,expressions,motion,activity:pose.activity};
}
function draw(ms){
  requestAnimationFrame(draw);
  if(!painter || ms-last<1000/32)return;
  const dt=api.limit((ms-last)/1000,.001,.06);
  last=ms;
  ctx.clearRect(0,0,stage.width,stage.height);
  try{
    if(room){
      const s=Math.max(stage.width/room.width,stage.height/room.height);
      ctx.drawImage(room,(stage.width-s*room.width)/2,(stage.height-s*room.height)/2,s*room.width,s*room.height);
    }
    const reserve=$('bubble').hidden?0:Math.round(($('bubble').offsetHeight+6)*stage.height/innerHeight);
    ctx.save();ctx.translate(0,reserve);
    framing=painter.render(ctx,stage.width,Math.max(1,stage.height-reserve),current.settings,animate(ms/1000,dt));
    framing.headY+=reserve;
    ctx.restore();
  }catch(_){
    painter.destroy();painter=null;resize();
    bubble(tr('形象绘制失败，请检查素材。','Check model files.'),true);showTools(true);
  }
}
function showTools(stay=false){
  if(!$('compose').hidden)return;
  clearTimeout(toolTimer);$('tools').hidden=false;
  if(!stay)toolTimer=setTimeout(()=>{$('tools').hidden=true},2600);
}
function hit(e){
  if(e.target!==stage)return true;
  const x=Math.floor(e.clientX*stage.width/innerWidth),y=Math.floor(e.clientY*stage.height/innerHeight);
  return x>=0 && x<stage.width && y>=0 && y<stage.height && ctx.getImageData(x,y,1,1).data[3]>24;
}
window.addEventListener('pointermove',e=>{
  if(down){
    if(!down.moved && Math.hypot(e.screenX-down.x,e.screenY-down.y)>4)down.moved=true;
    if(down.moved && !current.config.locked)host.drag('move');
    return;
  }
  cursor={x:api.limit((e.clientX/innerWidth-.5)*2,-1,1),y:api.limit((e.clientY/innerHeight-.3)*2,-1,1),until:clock()+2.5};
  const over=hit(e);
  setIgnore(!over);
  if(over)showTools();
});
stage.addEventListener('pointerdown',e=>{
  if(!current || e.button!==0 || (!hit(e)&&current.config.passthrough))return;
  setIgnore(false);stage.setPointerCapture(e.pointerId);
  down={x:e.screenX,y:e.screenY,moved:false};
  if(!current.config.locked)host.drag('start');
});
function endDrag(){
  if(down && !current.config.locked)host.drag('end');
  down=null;
}
stage.addEventListener('pointerup',e=>{
  if(!down)return;
  const tap=!down.moved;
  endDrag();
  if(tap){
    showTools();
    if(current.settings.touches&&framing){
      pose.tap=e.clientY*stage.height/innerHeight<framing.headY?'tapHead':'tapBody';
      pose.tapAt=clock();
    }
  }
});
stage.addEventListener('lostpointercapture',endDrag);
stage.addEventListener('pointercancel',endDrag);
stage.addEventListener('wheel',e=>{
  if(!current || current.config.locked || !e.deltaY)return;
  e.preventDefault();host.zoom(e.deltaY<0 ? 1:-1);
},{passive:false});
stage.addEventListener('dblclick',()=>host.openChat());
stage.addEventListener('contextmenu',e=>{e.preventDefault();openInput()});
function openInput(){
  clearTimeout(toolTimer);$('tools').hidden=true;$('compose').hidden=false;
  setIgnore(false);host.interactive(true);input.focus();
}
$('quick').onclick=openInput;
$('back').onclick=closeInput;
$('dismiss').onclick=()=>{$('bubble').hidden=true};
$('chat').onclick=()=>host.openChat();
$('hide').onclick=()=>host.hide();
$('compose').onsubmit=async e=>{
  e.preventDefault();
  const text=input.value.trim();
  if(!text||pending!==null||!current)return;
  if(text.startsWith('/')){$('note').textContent=tr('请在主窗口使用命令','Use commands in chat');return}
  pending=input.value;
  $('note').textContent='';$('send').disabled=input.readOnly=true;
  const value=pending;
  pendingTimer=setTimeout(()=>{if(pending===value)settle(false,'timeout')},4000);
  if(!await host.send(text,current.profileId)&&pending===value)settle(false);
};
input.onkeydown=e=>{
  if(e.isComposing||e.keyCode===229)return;
  if(e.key==='Escape')closeInput();
  else if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();$('compose').requestSubmit()}
};
window.addEventListener('pagehide',()=>painter?.destroy());
host.ready();requestAnimationFrame(draw);
