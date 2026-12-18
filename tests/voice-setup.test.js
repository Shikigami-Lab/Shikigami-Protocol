const test = require('node:test');
const assert = require('node:assert/strict');
const {planVoice,component} = require('../static/js/voice-setup');

const setup = {stt_enabled:true, sherpa_onnx_installed:true, sherpa_sense_voice_ready:true,
  silero_installed:true, tts:{active:'edge_tts'}, bundles:[{id:'silero_vad',direct_url:'fixture'}]};
const device = {input:true, autoStop:true, live:true, mic:true, worklet:true, playback:true};
const needs = rows => rows.filter(r=>!r.ready).map(r=>r.note);

test('the chosen goal isolates the required speech components',()=>{
  const empty = {tts:{active:'edge_tts'}};
  assert.deepEqual(planVoice(empty,'text'),[]);
  assert.deepEqual(planVoice(empty,'custom'),[]);
  assert.deepEqual(needs(planVoice(empty,'output',device)),[]);
  assert.deepEqual(needs(planVoice(setup,'input',{...device,live:false,autoStop:false})),[]);
  assert.deepEqual(needs(planVoice(setup,'live',device)),[]);
  assert.deepEqual(needs(planVoice({...setup,stt_enabled:false,stt_ready:true},'live',device)),['voiceEnableInput']);
  assert.deepEqual(needs(planVoice(setup,'live',{...device,live:false})),['voiceEnableLive']);
  assert.deepEqual(needs(planVoice(setup,'live',{...device,mic:false})),['voiceNeedSecure']);
  assert.deepEqual(needs(planVoice(setup,'live',{...device,liveButton:false})),['voiceToolbarHint']);
});

test('use the active profile voice and do not require a running on-demand bundle',()=>{
  const local = {...device,engine:'gpt_sovits',local:true};
  const info = {...setup,tts:{active:'edge_tts',gpt_sovits_bundle:true,gpt_sovits_port_open:false}};
  const [row] = planVoice(info,'output',local);
  assert.equal(row.note,'voiceOnDemand');
  assert.equal(row.ready,true);
  assert.equal(planVoice(info,'output')[0].engine,'Edge TTS');
  assert.deepEqual(needs(planVoice(info,'output',{...local,local:false})),['voiceCheckReader']);
  assert.deepEqual(needs(planVoice(info,'output',{...local,playback:false})),['voicePlaybackOff']);
  assert.equal(info.tts.active,'edge_tts');
});

test('only the installer offers missing downloads, with no actions for installed components',()=>{
  const status = {...setup,sherpa_onnx_installed:false,sherpa_sense_voice_ready:false,silero_installed:false};
  const choices = (d={})=>planVoice(status,'live').flatMap(r=>component.methods.actions.call({setup:status,...d},r)).map(([op])=>op);
  assert.deepEqual(choices(),['runtime','vad']);
  assert.deepEqual(choices({device}),[]);
  status.sherpa_onnx_installed=true;
  status.bundles=[...status.bundles,{id:'sherpa_sense_voice',repo_id:'sample'}];
  assert.deepEqual(choices(),['model','pick','vad']);
  status.sherpa_sense_voice_ready=true;
  status.silero_installed=true;
  assert.deepEqual(choices(),[]);
});
