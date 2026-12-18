const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
function fixture() {
  const sandbox = {Vue:{markRaw:x=>x}, WebSocket:{OPEN:1}, performance};
  const mixin = vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/js/voice.js'), 'utf8') + '\nVoiceMixin', sandbox);
  const packets = [];
  const state = {
    ...mixin.methods, ttsEnabled:true, currentSessionId:'a', _voiceSequence:0,
    connectTTS(){}, stopTTSPlayback(){ this._speechTurn=null; },
    _ttsWs:{readyState:1, send:s=>packets.push(JSON.parse(s))},
  };
  return {state, packets};
}

test('chat starts on first sentence, sends each character once and finishes exactly once', () => {
  const {state,packets} = fixture();
  const ctx = {sessionId:'a'};
  state.speakChat(ctx,'第一句',false);
  assert.equal(packets.length,0);
  state.speakChat(ctx,'第一句。第二',false);
  assert.equal(packets[1].text,'第一句。');
  state.speakChat(ctx,'第一句。第二句。',true);
  assert.deepEqual(packets.map(p=>p.op),['start','text','text','finish']);
  assert.equal(packets[2].text,'第二句。');
  assert.equal(packets[0].profile_id,'a');
  assert.notEqual(state.voiceCacheKey('hi','a'),state.voiceCacheKey('hi','b'));
});

test('closing quotes stay with a sentence even when the model streams them separately', () => {
  for (const parts of [['“这是什么？', '”', '\n', '是枫叶。'], ['“这是什么？”\n', '是枫叶。']]) {
    const {state, packets} = fixture();
    const ctx = {sessionId:'a'};
    let text = '';
    for (const part of parts) {
      text += part;
      state.speakChat(ctx, text, false);
    }
    state.speakChat(ctx, text, true);
    assert.deepEqual(packets.map(p=>p.op), ['start','text','text','finish']);
    assert.deepEqual(packets.filter(p=>p.op==='text').map(p=>p.text.trim()), ['“这是什么？”','是枫叶。']);
    assert.equal(ctx.spoken, text.length);
    assert.equal(ctx.voice.cacheKey, state.voiceCacheKey(text,'a'));
  }
});

test('skip late punctuation and still finish the turn without delaying plain speech', () => {
  const {state, packets} = fixture();
  const ctx = {sessionId:'a'};
  state.speakChat(ctx,'Hello!',false);
  assert.equal(packets[1].text,'Hello!');
  state.speakChat(ctx,'Hello!”\n',false);
  state.speakChat(ctx,'Hello!”\n7？',false);
  state.speakChat(ctx,'Hello!”\n7？…」',true);
  assert.deepEqual(packets.map(p=>p.op),['start','text','text','finish']);
  assert.equal(packets[2].text,'7？');
  state.speakChat({sessionId:'b'},'……？！\n”',true);
  assert.equal(packets.length,4);
});

test('tool turns wait for final, interrupted turns cannot restart on late tokens', () => {
  const {state, packets} = fixture();
  const ctx = {sessionId:'a',runKey:'task'};
  state.speakChat(ctx,'Checking!',false);
  assert.equal(packets.length,0);
  state.speakChat(ctx,'Completed!',true);
  assert.equal(packets[1].text,'Completed!');
  const next={sessionId:'a'};
  state.speakChat(next,'Hello!',false);
  state.stopTTSPlayback();
  state.speakChat(next,'Hello! More.',true);
  assert.equal(packets.length,5);
});

test('stale audio and end frames cannot bleed into the new utterance', () => {
  const {state} = fixture();
  const a=state.startVoiceTurn('a');
  const b=state.startVoiceTurn('b');
  const played=[];
  state.queueVoice=(turn, frame)=>played.push([turn.id, frame.rate]);
  const metadata=(turn,type)=>state.receiveVoice({data:JSON.stringify({type,turn:turn.id,rate:32000})});
  metadata(a,'audio');
  state.receiveVoice({data:new ArrayBuffer(8)});
  metadata(a,'done');
  metadata(b,'audio');
  state.receiveVoice({data:new ArrayBuffer(8)});
  assert.deepEqual(played,[[b.id,32000]]);
});

test('voice input never overwrites a draft or sends test speech',async()=>{
  const {state}=fixture();
  const mic = state._liveMic={};
  state.inputText='draft';
  state.voiceConversationMode=true;
  state.sendMessage=()=>assert.fail('unexpected message');
  await state.submitVoice(mic,'new speech');
  assert.equal(state.inputText,'draft');
  state.inputText='';
  state._liveMic=null;
  await state.submitVoice(mic,'late result');
  assert.equal(state.inputText,'');
});

test('stage directions stay together until a whole spoken sentence is available', () => {
  const {state, packets} = fixture();
  const ctx = {sessionId:'a'};
  state.speakChat(ctx,'（轻轻点头。',false);
  assert.equal(packets.length,0);
  state.speakChat(ctx,'（轻轻点头。）走吧。后面',false);
  assert.equal(packets[1].text,'（轻轻点头。）走吧。');
  state.speakChat(ctx,'（轻轻点头。）走吧。后面还有。',true);
  assert.equal(packets[2].text,'后面还有。');
});

test('a voice server startup notice keeps the turn and distinguishes connection failures',()=>{
  const {state}=fixture();
  const notices=[];
  Object.assign(state,{t:k=>k,showToastKey:key=>notices.push(key),showToast:msg=>notices.push(msg),resumeLegacyVoice(){}});
  const turn=state.startVoiceTurn('sample');
  const send=(type,code,id=turn.id)=>state.receiveVoice({data:JSON.stringify({turn:id,type,code})});
  send('starting');
  send('error','voice_unreachable','previous');
  assert.equal(state._speechTurn,turn);
  send('error','voice_unreachable');
  assert.equal(state._speechTurn,null);
  assert.deepEqual(notices,['voiceStarting','voiceUnreachable']);
  assert.equal(state.voiceErrorKey('unknown'),'ttsTestFail');
});
