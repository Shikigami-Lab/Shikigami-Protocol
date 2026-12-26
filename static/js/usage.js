// Aggregate usage and local diagnostics use separate endpoints.
window.SK_COMPONENTS['usage-panel'] = {
  props: ['locale','profiles'],
  data: () => ({days:7, expanded:false, rows:[], profile:'', feature:'', model:'', prices:{}, editing:null, dropped:0, busy:false, error:false, seq:0}),
  computed: {
    filtered() { return this.rows.filter(row => ['profile','feature','model'].every(k => !this[k] || row[k] === this[k])); },
    totals() {
      const t = {requests:0, unknown:0, total:0, background:0, cost:null, partial:false};
      for (const r of this.filtered) {
        t.requests += r.requests; t.unknown += r.unknown; t.total += r.total || 0;
        const cost = this.cost(r);
        if (cost == null || r.unknown) t.partial = true;
        if (cost != null) t.cost = (t.cost || 0) + cost;
        if (['daily_report','reflection','proactive','tools_reflection','tools_proactive','emotion','affinity','extraction','evolution','portrait','daily_summary','rolling_summary','memory_v3','review','diary','organize','anchor','vector_index','vector_query'].includes(r.feature)) t.background += r.requests;
      }
      return t;
    },
  },
  methods: {
    l(zh,en) { return this.locale === 'en' ? en : zh; },
    // Prices are USD per million tokens. Thinking is billed as output, and only the total always includes it.
    cost(r) {
      const p=this.prices[r.model];
      if (!p || r.input==null) return null;
      const cached=Math.min(r.cached || 0,r.input), output=Math.max(r.output || 0,(r.total || 0)-r.input);
      return ((r.input-cached)*p.input + cached*(p.cached ?? p.input) + output*p.output)/1e6;
    },
    money(n,partial=false) { return n==null ? '—' : n>0 && n<0.001 && !partial ? '<$0.001' : (partial?'≥ ':'')+'$'+n.toFixed(n>0 && n<1 ? 3 : 2); },
    editPrice(model) {
      const p=this.prices[model] || {};
      this.editing={model,input:p.input ?? '',output:p.output ?? '',cached:p.cached ?? '',failed:false};
    },
    async savePrice(clear=false) {
      const e=this.editing, value=v=>v==='' || v==null ? null : Number(v);
      const body=clear ? {model:e.model} : {model:e.model,input:value(e.input),output:value(e.output),cached:value(e.cached)};
      try {
        if (!clear && (body.input==null || body.output==null)) throw new Error();
        const res=await fetch(getBaseUrl()+'/api/settings/usage/prices',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
        if (!res.ok) throw new Error();
        this.editing=null;
        await this.load();
      } catch { e.failed=true; }
    },
    number(n) { return n == null ? '—' : n.toLocaleString(); },
    options(k) { return [...new Set(this.rows.map(r=>r[k]))].sort(); },
    name(id) { return this.profiles?.find(p=>p.profile_id === id)?.display_name || (id==='unknown'?this.l('未归属','Unassigned'):id); },
    label(id) {
      const names = {group:'群聊',compose:'写作辅助',daily_report:'日报',chat:'聊天',trigger:'系统触发',other:'未分类',reflection:'自省',proactive:'主动发言',tools_user:'用户工具',tools_reflection:'自主工具',tools_proactive:'主动检索',embedding:'向量',vision:'识图',emotion:'情绪',affinity:'好感度',extraction:'提取记忆',evolution:'人格演化',portrait:'用户画像',daily_summary:'每日摘要',rolling_summary:'滚动摘要',memory_v3:'整理记忆',review:'遗忘审阅',diary:'每日随记',organize:'整理旧主题',anchor:'核心锚点',vector_index:'向量索引',vector_query:'向量检索'};
      const english = {memory_v3:'memory processing',review:'memory review',organize:'topic organization'};
      return this.l(names[id] || id,english[id] || id.replaceAll('_',' '));
    },
    async load() {
      const seq=++this.seq;
      this.busy=true; this.error=false;
      try {
        const res=await fetch(getBaseUrl()+API_PATHS.usage(this.days),{cache:'no-store'});
        if (!res.ok) throw new Error();
        const body=await res.json();
        if (this.seq!==seq) return;
        this.rows=body.rows; this.dropped=body.dropped; this.prices=body.prices || {};
        for (const key of ['profile','feature','model']) if (!this.options(key).includes(this[key])) this[key]='';
      } catch { if (seq===this.seq) this.error=true; }
      finally { if (seq===this.seq) this.busy=false; }
    },
  },
  mounted() { this.load(); },
  template: `
  <div class="settings-tab-content usage-view">
    <model-inspector :locale="locale" :profiles="profiles" :label="label"></model-inspector>
    <div class="usage-controls">
      <select class="form-select" :aria-label="l('日期','Period')" v-model.number="days" @change="load">
        <option :value="1">{{l('今天','Today')}}</option><option v-for="n in [7,30,90]" :key="n" :value="n">{{l('近 '+n+' 天','Last '+n+' days')}}</option>
      </select>
      <select class="form-select" :aria-label="l('人格','Profile')" v-model="profile"><option value="">{{l('全部人格','All profiles')}}</option><option v-for="x in options('profile')" :value="x">{{name(x)}}</option></select>
      <select class="form-select" :aria-label="l('功能','Feature')" v-model="feature"><option value="">{{l('全部功能','All features')}}</option><option v-for="x in options('feature')" :value="x">{{label(x)}}</option></select>
      <select class="form-select" :aria-label="l('模型','Model')" v-model="model"><option value="">{{l('全部模型','All models')}}</option><option v-for="x in options('model')" :value="x">{{x}}</option></select>
      <button class="s-btn s-btn-secondary" :disabled="busy" @click="load">{{l('刷新','Refresh')}}</button>
    </div>
    <p role="status" v-if="busy || error">{{busy?l('加载中…','Loading…'):l('用量暂不可用','Usage unavailable')}}</p>
    <template v-else>
      <p v-if="dropped">{{l('本次运行未能记录的请求','Requests not recorded this session')}} · {{dropped}}</p>
      <p v-if="!filtered.length" class="form-hint">{{l('此范围内暂无记录。仅统计启用后的调用。','No records in this range. Earlier calls are not imported.')}}</p>
      <template v-else>
        <div class="usage-summary">
          <span>{{l('估算费用','Estimated cost')}}<strong>{{money(totals.cost,totals.partial)}}</strong></span>
          <span>{{l('已知 Token','Known tokens')}}<strong>{{number(totals.requests === totals.unknown ? null : totals.total)}}</strong></span>
          <span>{{l('请求次数','Requests')}}<strong>{{number(totals.requests)}}</strong></span>
          <span>{{l('其中后台请求','Background calls')}}<strong>{{number(totals.background)}}</strong></span>
          <span>{{l('总量未知','Missing total')}}<strong>{{number(totals.unknown)}}</strong></span>
        </div>
        <div class="usage-prices">
          <span class="form-hint">{{l('费用按下面的单价估算，以服务商账单为准。单位：美元 / 百万 Token。内置单价取高峰价，非高峰时段实际更低。','Cost is an estimate from these prices, not a bill. USD per million tokens. Built-in prices use the peak rate, so off-peak use costs less.')}}</span>
          <div v-for="m in options('model')" :key="m" class="usage-price">
            <span>{{m}}</span>
            <small v-if="prices[m]">{{l('输入','Input')}} {{prices[m].input}} · {{l('输出','Output')}} {{prices[m].output}}<template v-if="prices[m].cached!=null"> · {{l('缓存','Cache')}} {{prices[m].cached}}</template><template v-if="prices[m].source==='default'"> · {{l('内置','Built in')}}</template></small>
            <small v-else>{{l('未填单价，不计入费用','No price, not counted')}}</small>
            <button type="button" class="s-btn s-btn-small s-btn-secondary" @click="editing?.model===m ? editing=null : editPrice(m)">{{editing?.model===m ? l('取消','Cancel') : l('单价','Price')}}</button>
            <form v-if="editing?.model===m" @submit.prevent="savePrice()">
              <label v-for="(title,k) in {input:l('输入','Input'),output:l('输出','Output'),cached:l('缓存输入（可空）','Cached input (optional)')}" :key="k">{{title}}
                <input class="seg-num-input" type="number" min="0" step="any" v-model="editing[k]"></label>
              <button type="submit" class="s-btn s-btn-small s-btn-primary">{{l('保存','Save')}}</button>
              <button v-if="prices[m]?.source==='own'" type="button" class="s-btn s-btn-small s-btn-secondary" @click="savePrice(true)">{{l('清除','Clear')}}</button>
              <small v-if="editing.failed" role="alert">{{l('没有保存，请填写输入和输出单价。','Not saved. Enter both input and output prices.')}}</small>
            </form>
          </div>
        </div>
        <div class="usage-details"><span class="form-hint">{{l('按服务器本地日期统计。横线表示缺少数据。','Server local dates. Dashes indicate missing data.')}}</span>
          <button type="button" class="s-btn s-btn-small s-btn-secondary" :aria-expanded="expanded" @click="expanded=!expanded">{{expanded?l('收起明细','Less detail'):l('缓存、推理与异常','More detail')}}</button></div>
        <p class="form-hint" v-if="expanded">{{l('缓存和推理可能已计入总量，勿重复相加。','Cache and reasoning may already be included in totals.')}}</p>
        <div class="usage-scroll"><table><thead><tr><th>{{l('日期与人格','Date / profile')}}</th><th>{{l('功能与模型','Feature / model')}}</th>
          <th v-for="title in [l('请求','Calls'),l('输入','Input'),l('输出','Output'),l('总量','Total'),l('费用','Cost'),l('均耗时','Avg time')]">{{title}}</th></tr></thead>
          <tbody><template v-for="r in filtered"><tr><td>{{name(r.profile)}}<small>{{r.day}}</small></td><td>{{label(r.feature)}}<small>{{r.model}}</small></td>
          <td v-for="(title,k) in {requests:l('请求','Calls'),input:l('输入','Input'),output:l('输出','Output'),total:l('总量','Total')}" :data-label="title">{{number(r[k])}}</td><td :data-label="l('费用','Cost')">{{money(cost(r),r.unknown>0)}}</td><td :data-label="l('均耗时','Avg time')">{{(r.ms/r.requests/1000).toFixed(1)}}s</td></tr>
          <tr v-if="expanded"><td colspan="8" class="usage-extra"><span v-for="(title,k) in {cached:l('缓存','Cache'),reasoning:l('推理','Reasoning'),incomplete:l('异常','Errors'),retries:l('重试','Retries'),unknown:l('总量未知','Missing total')}">{{title}} {{number(r[k])}}</span></td></tr></template></tbody>
        </table></div>
      </template>
    </template>
  </div>`
};

// A separate, explicit local grant. Selecting a usage filter never enables capture.
window.SK_COMPONENTS['model-inspector'] = {
  props:['locale','profiles','label'],
  data:()=>({pid:'',ttl:1800,grant:null,selected:'',detail:null,busy:false,error:'',filter:'',seq:0,
    local:['localhost','127.0.0.1','[::1]'].includes(location.hostname)}),
  computed:{
    visibleCalls(){return (this.grant?.calls || []).filter(c=>!this.filter || c.feature===this.filter);},
    features(){return [...new Set((this.grant?.calls || []).map(c=>c.feature))];}
  },
  watch:{
    pid(){this.clear();this.filter='';if(this.pid)this.update();},
    profiles(){if(!this.profiles?.some(p=>p.profile_id===this.pid))this.pid='';},
    filter(){this.selected='';this.detail=null;},
  },
  mounted(){
    if(this.local){
      const saved=sessionStorage.getItem('lastInspectionProfile');
      if(this.profiles?.some(p=>p.profile_id===saved))this.pid=saved;
    }
  },
  beforeUnmount(){this.clear();},
  methods:{
    t(zh,en){return this.locale==='en'?en:zh;},
    clear(){
      clearInterval(this.timer);clearTimeout(this.expiry);
      this.grant=this.detail=null;this.selected=this.error='';this.busy=false;this.seq++;
    },
    when(t){return new Date(t*1000).toLocaleTimeString(this.locale==='en'?'en-GB':'zh-CN',{hour12:false});},
    async update(action='status',id=this.selected,poll=false){
      if(!this.local || !this.pid || this.busy)return;
      const seq=++this.seq,pid=this.pid;
      const reuse=!!(poll && id && this.detail?.response);
      this.busy=true;this.error='';
      if(action!=='status' || id!==this.selected)this.detail=null;
      try{
        const res=await fetch(getBaseUrl()+'/api/settings/usage/diagnostics',{method:'POST',cache:'no-store',
          headers:{'Content-Type':'application/json','X-Shikigami-Local':'diagnostics'},
          body:JSON.stringify({profile:pid,ttl:this.ttl,action,call_id:reuse?null:(id||null)})});
        if(seq!==this.seq)return;
        if(!res.ok)throw new Error();
        const state=await res.json();
        if(seq!==this.seq)return;
        clearInterval(this.timer);clearTimeout(this.expiry);
        this.grant=state;
        if(state.active)sessionStorage.setItem('lastInspectionProfile',pid);
        else if(sessionStorage.getItem('lastInspectionProfile')===pid)sessionStorage.removeItem('lastInspectionProfile');
        if(!reuse || !state.calls.some(c=>c.id===id)){
          this.selected=state.detail?id:'';
          this.detail=state.detail || null;
        }
        if(!this.features.includes(this.filter))this.filter='';
        if(state.active){
          this.expiry=setTimeout(()=>this.clear(),Math.max(0,state.expires*1000-Date.now()));
          this.timer=setInterval(()=>{if(!this.busy)this.update('status',this.selected,true);},5000);
        }
      }catch{
        if(seq===this.seq){
          clearInterval(this.timer);this.detail=null;
          this.error=this.t('未能核对记录状态。请刷新确认是否已停止。','Could not verify recording status. Refresh to check whether it stopped.');
        }
      }finally{if(seq===this.seq)this.busy=false;}
    },
    async copy(){
      try{await navigator.clipboard.writeText(JSON.stringify(this.detail,null,2));}
      catch{this.error=this.t('复制失败，请手动选择文字。','Copy failed. Select the text manually.');}
    }
  },
  template:`
  <details class="call-inspector" :open="!!grant?.active">
    <summary>{{t('模型调用记录','Model calls')}}<span v-if="grant?.active"> · {{t('正在记录至','Recording until')}} {{when(grant.expires)}}</span></summary>
    <p v-if="!local" class="form-hint">{{t('请在运行后端的电脑上用本机地址查看。','Open the app on the server computer using its loopback address.')}}</p>
    <template v-else>
      <label v-if="grant" class="form-hint">
        <input type="checkbox" :checked="grant.detailed_logs" :disabled="busy" @change="update($event.target.checked?'disk_on':'disk_off')">
        {{t('本机详细日志（所有角色，重启后保持）','Detailed logs on this device (all characters, persists across restarts)')}}
      </label>
      <p v-if="grant" class="form-hint">{{t('data/logs 可包含私人对话、提示词、回复和工具内容。每个文件 10 MB，保留 3 份备份。关闭后旧文件仍保留。','Files in data/logs may contain private chats, prompts, replies and tool data. Each file rotates at 10 MB with 3 backups. Turning this off leaves existing files intact.')}}</p>
      <p class="form-hint">{{t('临时查看只记录所选角色接下来的调用，可能含私人对话与记忆。仅本机可查看，关闭设置后继续记录。临时记录按容量轮换，到期、停止或重启后清空。','Future calls for the selected character may include private chats and memories. Visible locally only. Recording continues after closing settings. Temporary records rotate by size and clear on stop, expiry or restart.')}}</p>
      <div class="usage-controls">
        <select class="form-select" :aria-label="t('记录角色','Record character')" v-model="pid" :disabled="busy || !!grant?.active">
          <option value="">{{t('选择角色','Choose character')}}</option>
          <option v-for="p in profiles" :key="p.profile_id" :value="p.profile_id">{{p.display_name || p.profile_id}}</option>
        </select>
        <select class="form-select" v-if="!grant?.active" :aria-label="t('记录时长','Duration')" v-model.number="ttl">
          <option v-for="s in [900,1800,3600]" :value="s">{{s/60}} {{t('分钟','min')}}</option>
        </select>
        <select class="form-select" v-else v-model="filter" :aria-label="t('筛选功能','Filter feature')">
          <option value="">{{t('全部功能','All features')}}</option>
          <option v-for="k in features" :value="k">{{label(k)}}</option>
        </select>
        <button type="button" class="s-btn s-btn-secondary" :disabled="!pid || busy" @click="update()">{{t('刷新','Refresh')}}</button>
        <button v-if="grant?.active" type="button" class="s-btn s-btn-danger" :disabled="busy" @click="update('stop','')">{{t('停止并清空','Stop and clear')}}</button>
        <button v-else type="button" class="s-btn s-btn-primary" :disabled="busy || !grant || !!error" @click="update('start','')">{{t('开始记录正文','Start recording text')}}</button>
      </div>
      <p v-if="error" role="alert">{{error}}</p>
      <p v-if="grant?.active" class="form-hint">{{t('跳过带群聊或自动屏幕来源标记的调用及向量请求，隐藏图片与内部推理。旧摘要、记忆仍可能含私人内容，复制前请检查。','Calls marked as using group messages or automatic screen observations, plus embeddings, are skipped. Images and internal reasoning are hidden. Older summaries and memories may contain private details. Check before copying.')}}</p>
      <p v-if="grant?.active && !visibleCalls.length">{{t('等待新的调用…','Waiting for calls…')}}</p>
      <div v-for="c in visibleCalls" :key="c.id" class="call-entry">
        <button type="button" class="call-summary" :disabled="busy" :aria-expanded="selected===c.id" @click="update('status',selected===c.id?'':c.id)">
          <span>{{when(c.started)}} · {{label(c.feature)}}</span><span>{{c.model}}</span>
          <small>{{c.error || c.finish_reason || c.state}} · {{c.duration_ms ?? '…'}} ms</small>
        </button>
        <div v-if="selected===c.id && detail">
          <div class="cog-row"><span>{{t('输入','Input')}} {{c.input ?? '—'}} · {{t('输出','Output')}} {{c.output ?? '—'}} tokens</span>
            <button type="button" class="s-btn s-btn-small s-btn-secondary" @click="copy">{{t('复制脱敏 JSON','Copy redacted JSON')}}</button></div>
          <p class="form-hint">{{t('同轮标识','Operation')}} · {{c.operation?.slice(0,12)}} · {{t('重试次数','Retries')}} {{c.retry}}</p>
          <p v-if="c.incomplete" role="alert">{{t('记录不完整，部分内容超限或无法解析。请勿据此判断模型没有回复。','Capture incomplete. Some data was oversized or unreadable. This does not imply an empty reply.')}}</p>
          <p v-if="c.excluded_count" class="form-hint">{{t('已省略参数','Omitted parameters')}} · {{c.excluded_count}} {{c.excluded_fields.join(', ')}}</p>
          <h4>{{t('请求（脱敏）','Redacted request')}}</h4>
          <template v-if="detail.request.messages">
            <div v-for="(m,i) in detail.request.messages" :key="i">
              <strong>{{m.role}}</strong>
              <pre>{{typeof m.content==='string'&&!m.tool_calls ? m.content : JSON.stringify(m,null,2)}}</pre>
            </div>
          </template>
          <details :open="!detail.request.messages"><summary>{{t('请求 JSON 与工具定义','Request JSON and tools')}}</summary><pre>{{JSON.stringify(detail.request,null,2)}}</pre></details>
          <h4>{{t('回复','Response')}}</h4>
          <pre>{{detail.response ? (detail.response.content || (detail.response.omitted ? t('本次正文未完整记录','Incomplete capture') : t('没有正文','No text'))) : t('等待回复…','Waiting for reply…')}}</pre>
          <pre v-if="detail.response?.tool_calls?.length">{{JSON.stringify(detail.response.tool_calls,null,2)}}</pre>
        </div>
      </div>
    </template>
  </details>`
};
