'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = name => fs.readFileSync(path.join(__dirname, '../static/js', name + '.js'), 'utf8');

function fixture() {
  const env = {
    localStorage: { getItem() { return null; }, setItem() {} },
    location: { origin:'https://example.invalid', protocol:'https:', hostname:'example.invalid' },
    console, crypto:require('node:crypto').webcrypto, document:{ addEventListener() {} },
    marked:{setOptions() {}}, setTimeout, clearTimeout, setInterval() { throw Error("unexpected polling"); }, clearInterval,
    Vue:{ createApp() { return { component(){}, mount(){} }; } }, innerWidth:1400,
  };
  env.window=env;
  vm.createContext(env);
  for (const file of ['i18n','api-paths','settings','agent-ui','compose-assist','conversation-layout','preferences','app']) {
    vm.runInContext(read(file),env);
  }
  const {app,layout,prefs}=vm.runInContext('({app:App,layout:ConversationLayoutMixin,prefs:PreferencesMixin})',env);
  const state = {...app.data(),locale:'en', currentSessionId:'a', currentGroupId:null, currentStatus:{}, messages:[],
    $refs:{}, $nextTick(fn) { fn?.(); } };
  for (const m of app.mixins) Object.assign(state, m.data?.(), m.methods);
  Object.assign(state, app.methods);
  for (const m of [...app.mixins,app]) for (const [k,get] of Object.entries(m.computed||{})) {
    if (!Object.hasOwn(state,k)) Object.defineProperty(state,k,{get:get.bind(state),configurable:true});
  }
  return {state,layout,prefs,env};
}

test('drafts and attachments are restored only to the original view', () => {
  const { state,layout }=fixture();
  state.inputText='draft';
  state.pendingScreenshot='image';
  state.pendingImageType='upload';
  state.currentSessionId=null;
  state.currentGroupId='a';
  layout.watch.draftChannel.call(state,'group:a','single:a');
  assert.equal(state.inputText,'');
  assert.equal(state.pendingScreenshot,null);
  state.inputText='another draft';
  state.currentSessionId='a';state.currentGroupId=null;
  layout.watch.draftChannel.call(state,'single:a','group:a');
  assert.equal(state.inputText,'draft');
  assert.equal(state.pendingScreenshot,'image');
  assert.equal(state.pendingImageType,'upload');
  assert.equal(state.channelDrafts.get('group:a').text,'another draft');
});

test('workspace uses one right column and filters without mutating the inventory', () => {
  const { state }=fixture();
  assert.equal(state.detailVisible,true);
  state.agentWorkspaceOpen=true;
  assert.equal(state.detailVisible,false);
  state.agentWorkspaceFiles=[{path:'a.txt'},{path:'b.csv',pinned:true,description:'Ledger'}];
  assert.equal(state.visibleWorkspaceFiles[0].path,'b.csv');
  assert.equal(state.agentWorkspaceFiles[0].path,'a.txt');
  state.fileQuery='ledger';
  assert.equal(state.visibleWorkspaceFiles.length,1);
  state.agentWorkspaceOpen=false;
  assert.equal(state.detailVisible,true);
  state.agentDrawerNarrow=true;
  assert.equal(state.detailModal,true);
  state.closeDetails(false);
  assert.equal(state.detailModal,false);
});

test('a delayed group save cannot replace the newly selected group',async()=>{
  const {state,env}=fixture();
  let finish;
  env.fetch=()=>new Promise(resolve=>{finish=resolve});
  state.currentGroupId='old';
  state.groupSettingsName='Old';
  state.groupSettingsParticipants=[{profile_id:'a',name:'A'}];
  state.showGroupSettingsModal=true;
  const save=state.saveGroupSettings();
  state.currentGroupId='new';state.currentGroup={group_id:'new'};
  finish({ok:true,json:async()=>({group_id:'old'})});
  await save;
  assert.equal(state.currentGroup.group_id,'new');
  assert.equal(state.showGroupSettingsModal,true);
});

test('late activity and reflection responses stay with their source member',async()=>{
  const { state,env }=fixture();
  const pending=[];
  env.fetch=()=>new Promise(resolve=>pending.push(resolve));
  state.currentGroupId='g';state.currentSessionId=null;
  state.detailMember=state.selectedCadenceProfileId='a';
  const a=Promise.all([state.fetchAseStatus(),state.fetchUserActivity()]);
  state.detailMember=state.selectedCadenceProfileId='b';
  const b=Promise.all([state.fetchAseStatus(),state.fetchUserActivity()]);
  for(const resolve of pending.slice(2))resolve({ok:true,json:async()=>({value:'new'})});
  await b;
  for(const resolve of pending.slice(0,2))resolve({ok:true,json:async()=>({value:'old'})});
  await a;
  assert.equal(state.aseStatus.value,'new');
  assert.equal(state.userActivity.value,'new');
});

test('scope picker uses the existing tabs and per-profile dependencies',()=>{
  const {state}=fixture();
  state.profiles=Array.from({length:32},(_,i)=>({profile_id:'p'+i,display_name:'Profile '+i}));
  state.prefQuery='Profile 31';
  assert.equal(state.prefProfiles.length,1);
  state.agentSavedSettings={enabled:false,workspace_enabled:false};
  state.profiles[31].tool_configs={agent:{enabled:true,code_enabled:true,web_enabled:true}};
  state.selectedProfileId='p31';
  state.activeTab='profiles';state.profileSubTab='tools';
  assert.equal(state.prefToolRows.find(row=>row.key==='web_enabled').enabled,true);
  assert.equal(state.prefToolRows.find(row=>row.key==='code_enabled').enabled,false);
  assert.equal(state.prefNeedsFiles,true);
  assert.equal(state.prefPages.some(p=>p.id==='pet'),false);
  state.isElectron=true;
  assert.equal(state.prefPages.some(p=>p.id==='pet'),true);
  state.prefNavigate(state.prefPage,true);
  assert.equal(state.activeTab,'tools');
  state.pickPrefProfile('p31');
  assert.equal(state.profileSubTab,'tools');
  assert.equal(state.activeTab,'profiles');
});

test('segment reordering leaves fixed rows untouched and rejects stale drags', () => {
  const {state}=fixture();
  state.activeTab='profiles';
  state.profileSubTab='prompts';
  state.selectedProfileId=state.segmentFormProfileId='a';
  state.segmentList=[
    {segment_id:'fixed',is_core:true,priority:0},
    {segment_id:'one',priority:10,enabled:true},
    {segment_id:'two',priority:20,enabled:true},
  ];
  state.customSegmentList=[{segment_id:'three',priority:30,enabled:true}];
  state.focusSegment=()=>{};
  state.moveSegmentTo('fixed','two');
  assert.equal(state.segmentList[0].priority,0);
  state.moveSegmentTo('three','one');
  assert.equal(state.customSegmentList[0].priority,5);
  assert.equal(state.segmentList[1].priority,10);
  state.beginSegmentMove({dataTransfer:{setData(){}}},state.prefSegments[1]);
  state.selectedProfileId=state.segmentFormProfileId='b';
  state.finishSegmentMove(state.prefSegments.at(-1));
  assert.equal(state.customSegmentList[0].priority,5);
});

test('daily activity keeps empty dates and scales against the busiest day', () => {
  const {state}=fixture();
  state.userActivity={};
  assert.equal(state.activityWeek.days.length,0);
  state.userActivity.daily=[0,0].map((count,i)=>({date:'2024-03-0'+(i+1),count}));
  assert.equal(state.activityWeek.days[0].height,0);
  assert.equal(state.activityWeek.active,0);
  state.userActivity.daily.push({date:'2024-03-03',count:4},{date:'2024-03-04',count:8});
  assert.equal(state.activityWeek.active,2);
  assert.equal(state.activityWeek.days[2].height,50);
  assert.equal(state.activityWeek.days[3].height,100);
  assert.equal(state.activityWeek.days[3].label,'03/04');
});

test('memory library shares one profile picker, keeps custom categories and starts with creation closed', () => {
  const {state}=fixture();
  assert.equal(state.factCategoryName('preference'),state.t('optFactPreference'));
  assert.equal(state.factCategoryName('custom_topic'),'custom_topic');
  const html=fs.readFileSync(path.join(__dirname,'../static/index.html'),'utf8');
  const library=html.split('class="memory-panel-content"')[1].split('class="memory-panel-settings"')[0];
  assert.doesNotMatch(library,/v-model="memoryProfileId"/);
  assert.match(library,/<details class="fact-create" :key="memoryProfileId">[\s\S]+?class="mem-add-form"/);
  assert.match(library,/v-model="factFilterEmotional" true-value="with_note" false-value="all"/);
});

test('personal details, character settings and global behavior have separate navigation', () => {
  const {state}=fixture();
  const go = (id, global) => state.prefNavigate(state.prefPages.find(p => p.id===id),global);
  go('personal', false);
  assert.equal(state.prefPage.id,'personal');
  assert.equal(state.behaviorSubTab,'protagonist');
  go('behavior',true);
  assert.equal(state.prefPage.id,'behavior');
  assert.equal(state.behaviorSubTab,'reflection');
  go('basic',true);
  assert.equal(state.prefPage.id,'basic');
  assert.equal(state.activeTab,'profiles');
});
