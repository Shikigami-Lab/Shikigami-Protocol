// Standalone settings view. Aggregates only, never prompts or keys.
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
