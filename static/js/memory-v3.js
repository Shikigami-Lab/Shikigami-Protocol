/* Memory browser. Version keys scope responses, never grant access. */
const MemoryV3 = window.MemoryV3 = (() => {
  'use strict';
  const header = 'X-Memory-Version';
  const enc = encodeURIComponent;
  const base = pid => getBaseUrl() + '/memory/' + enc(pid);
  const eventName = 'memory-v3-invalidated';
  const notify = profileId => {
    if (typeof profileId === 'string' && profileId)
      window.dispatchEvent(new CustomEvent(eventName, {detail:{profileId}}));
  };
  let channel, migrationPreview;
  try {
    channel = new BroadcastChannel(eventName);
    channel.onmessage = event => notify(event.data);
  } catch {
    window.addEventListener('storage', event => {
      if (event.key === eventName && event.newValue) notify(event.newValue);
    });
  }
  function invalidate(profileId) {
    notify(profileId);
    if (channel) channel.postMessage(profileId);
    else try {
      localStorage.setItem(eventName,profileId);
      localStorage.removeItem(eventName);
    } catch { /* The server fence also applies without cross-tab messaging. */ }
  }
  async function resolve(pid,signal) {
    const res = await fetch(base(pid)+'/version',{cache:'no-store',signal});
    if (!res.ok) throw Error('stale');
    const key = res.headers.get(header);
    const {version:v} = await res.json();
    if (!key || v?.profile_id !== pid || !['classic','v2','v3'].includes(v.engine) ||
        typeof v.profile_instance !== 'string' || !v.generation || !Number.isSafeInteger(v.epoch) ||
        v.epoch < 0 || (v.engine === 'v3' && !v.profile_instance)) throw Error('stale');
    return Object.freeze({key,version:Object.freeze(v),signal});
  }

  // Scope the listener to the app, including when only the settings form is open.
  (SettingsMixin.mixins ??= []).push({
    mounted() { window.addEventListener(eventName,this.memoryInvalidated); },
    beforeUnmount() {
      window.removeEventListener(eventName,this.memoryInvalidated);
      this.memoryProbe?.abort();
    },
    watch: {
      settingsOpen(open) {
        if (open || !this.isMemoryBrowser) return;
        if (!this.canLeaveMemory()) { this.settingsOpen=true; return; }
        this.releaseMemoryBrowser();
      },
      isMemoryBrowser(open) { if (!open) this.releaseMemoryBrowser(); },
    },
    methods: {
      releaseMemoryBrowser() {
        if (this.memoryProbe) this.selectMemoryProfile(this.memoryProfileId,true);
      },
      memoryInvalidated({detail}) {
        if (this.memoryProfileId !== detail.profileId) return;
        this.selectMemoryProfile(detail.profileId,true);
        if (this.settingsOpen && this.isMemoryBrowser)
          this.$nextTick(() => {
            if (this.settingsOpen && this.isMemoryBrowser && this.memoryProfileId === detail.profileId)
              this.loadMemoryData(detail.profileId);
          });
      },
    },
  });

  const labels = {
    overview:['总览','Overview'],topics:['主题记忆','Topics'],days:['随记','Diary'],jobs:['整理历史','Runs'],advanced:['高级管理','Advanced'],
    events:['独立事件','Events'],pinned:['珍藏','Pinned'],diaries:['随记篇数','Diary entries'],facts:['全部事件','All events'],
    active:['普通召回','Active'],consolidated:['归纳明细','Consolidated'],archived:['档案','Archived'],all:['全部','All'],
    applied:['已应用','Applied'],completed:['已完成','Completed'],idle:['没有待处理内容','Nothing pending'],
    partial:['部分完成','Partially complete'],paused_budget:['预算暂停','Budget paused'],paused_no_progress:['无进展，已暂停','Paused without progress'],
    pending:['未运行','Not run'],running:['处理中','Running'],interrupted:['已中断','Interrupted'],failed:['失败','Failed'],
    busy:['已有任务运行','Already running'],disabled:['已关闭','Disabled'],cancelled:['已取消','Cancelled'],withdrawn:['已撤回','Withdrawn'],
    unchanged:['无变化','Unchanged'],paused:['已暂停','Paused'],rejected:['已拒绝','Rejected'],skipped:['已跳过','Skipped'],
    source_denied:['未获来源授权','Source access denied'],external_effect:['涉及外部操作','External effect'],
    already_undone:['已撤销','Already undone'],incomplete_receipt:['回执不完整','Incomplete receipt'],job_not_ready:['任务未就绪','Run not ready'],
    stale_revision:['内容已更新','Revision changed'],conflict:['有冲突','Conflict'],unknown:['未知','Unknown'],
    stale:['版本或内容已变化，请刷新后重新操作。','Memory changed. Refresh before trying again.'],
    denied:['未获授权或内容不可用。','Access denied or content unavailable.'],
    unavailable:['暂时无法核验结果，请刷新。','Cannot verify the result. Please refresh.'],
    invalid:['请检查输入。','Check your input.'],unpriced:['未配置计价','Pricing not configured'],
    migrate:['迁移预览','Migration preview'],rollback:['回退影响','Rollback impact'],restore:['恢复预览','Restore preview'],
    scope:['影响范围','Scope'],consequences:['后果','Consequences'],warnings:['警告','Warnings'],
    undo:['撤销变更','Undo change'],undoRun:['撤销整次整理','Undo run'],merge:['合并主题','Merge topics'],
    restoreVersion:['恢复旧版','Restore version'],recover:['恢复记忆','Recover memory'],
    changes:['实际变更','Changes'],conflicts:['冲突','Conflicts'],decisions:['原决定','Decisions'],rejections:['拒绝原因','Rejections'],
    receipts:['工作区回执','Workspace receipts'],usage:['调用与费用','Usage and cost'],
    add:['新增','Add'],update:['更新','Update'],reinforce:['强化','Reinforce'],link:['关联','Link'],
    consolidate:['归纳','Consolidate'],archive:['归档','Archive'],keep:['保留','Keep'],forget:['遗忘','Forget'],
    repair:['本地对账','Reconcile locally'],resume:['继续整理','Resume'],manual:['手动整理','Run now'],
    pin:['珍藏','Pin'],unpin:['取消珍藏','Unpin'],correct:['纠正','Correct'],versions:['旧版','Versions'],
    timeline:['事件时间线','Timeline'],recovery:['恢复区','Recovery'],history:['聊天历史','Chat history'],
    summary:['客观摘要','Summary'],diary:['主观随记','Diary entry'],user:['用户','User'],assistant:['助手','Assistant'],
    ready:['就绪','Ready'],unavailable_index:['索引不可用','Index unavailable'],enabled:['已启用','Enabled'],
    degraded:['索引不完整','Index degraded'],untrusted_remote:['远程索引未获信任','Untrusted remote index'],
    local:['本地','Local'],none:['无','None'],single:['单聊','Direct chat'],blocked:['已阻止','Blocked'],
    topic_merge:['合并主题','Merge topics'],undone:['已撤销','Undone'],
    merges:['合并历史','Merge history'],
    request_limit:['已达请求上限','Request limit reached'],timeout:['请求超时','Request timed out'],
    revoked:['授权已撤销','Authorization revoked'],scope_changed:['权限或范围已变化','Scope changed'],
    unknown_outcome:['结果待核实','Outcome unverified'],no_progress:['无进展','No progress'],
    reserved:['已预留','Reserved'],sending:['发送中','Sending'],settled:['已结算','Settled'],
    ledger_unavailable:['无法读取费用账本','Ledger unavailable'],day:['日摘要','Daily summary'],
    portrait:['用户画像','User portrait'],evolution:['人格演化','Persona evolution'],anchor:['核心锚点','Core anchor'],
    management:['记忆管理','Memory management'],maintenance:['记忆维护','Maintenance'],
    write:['写入','Write'],mandates:['委托','Commitments'],delivering:['正在交付','Delivering'],
    invalid_entry:['记录无效','Invalid entry'],ambiguous_entry:['记录不明确','Ambiguous entry'],
    group_conflict:['分组冲突','Group conflict'],outside_scope:['超出范围','Outside scope'],
    missing_disposition:['缺少处理决定','Missing decision'],stale_entry:['记录已更改','Entry changed'],
    expired:['过期','Expired'],forgotten:['已遗忘','Forgotten'],allowed:['获准','Allowed'],eligible:['可召回','Eligible'],
  };
  const pages = ['overview','topics','days','jobs','advanced'];
  const lists = ['topics','merges','timeline','facts','versions','jobs','days','recovery','history'];
  const components = window.SK_COMPONENTS ??= {};
  const localized = {
    lang(zh,en) { return this.locale === 'en' ? en : zh; },
    label(code) {
      const text = String(code ?? '');
      const pair = labels[text] || labels[text.toLowerCase()];
      return Array.isArray(pair) ? this.lang(...pair) : text || '—';
    },
    when(ts) { return Number.isFinite(ts) ? new Date(ts*1000).toLocaleString(this.locale==='en'?'en-GB':'zh-CN') : '—'; },
    money(n) {
      if (!Number.isSafeInteger(n) || n < 0) return this.label('unknown');
      const s=String(n).padStart(10,'0'), fraction=s.slice(-9).replace(/0+$/,'');
      return '¥'+s.slice(0,-9)+(fraction?'.'+fraction:'');
    },
  };
  components['memory-v3-sources'] = {
    props:['sources','locale'],methods:localized,
    template:`<details v-if="sources?.length" class="mv3-sources">
      <summary>{{ lang('查看来源','Sources') }} · {{ sources.length }}</summary>
      <div v-for="(source,i) in sources" :key="i">
        <template v-if="source.allowed === true">
          <small>{{ label('allowed') }} · {{ source.source }} {{ source.id }} · {{ label(source.speaker_role) }} · {{ when(source.timestamp) }}</small>
          <blockquote v-if="source.quote">{{ source.quote }}</blockquote>
        </template>
        <small v-else>{{ label('source_denied') }} · {{ label(source.reason) }}</small>
      </div>
    </details>`,
  };

  components['memory-v3-center'] = {
    props:['scope','locale','start'],emits:['identity','refresh'],
    data() {
      return {pages,route:{page:'overview'},result:null,notice:null,error:'',busy:false,saving:false,
        controller:null,confirmation:null,migration:null,edit:null,mergeSource:null,mergeUndo:null,
        query:'',state:'all',date:'',dayField:'diary',backstack:[],focusOrigin:null};
    },
    mounted() {
      this.scope.signal.addEventListener('abort',this.expire,{once:true});
      if (this.scope.version.engine !== 'v3') {
        if (['migration','advanced'].includes(this.start)) this.migrate('migrate');
        return;
      }
      if (this.start === 'migration') {
        this.go('advanced').then(() => {
          if (this.route.kind==='advanced' && this.result) this.migrate('rollback');
        });
        return;
      }
      if (this.start === 'history') return this.go('days','history');
      const page = {maintenance:'advanced',vectors:'advanced',summaries:'days'}[this.start] || this.start;
      this.go(pages.includes(page)?page:'overview');
    },
    beforeUnmount() {
      this.scope.signal.removeEventListener('abort',this.expire);
      this.expire();
    },
    methods:{
      ...localized,
      enc,
      rows(value) { return Array.isArray(value)?value:value?[value]:[]; },
      logLine(row) {
        if (!row || typeof row!=='object') return '—';
        const fields=[row.op,row.status,row.reason,row.purpose,row.state].filter(Boolean).map(v=>this.label(v));
        if (row.id) fields.push(row.id);
        if (row.version!=null) fields.push('v'+row.version);
        if (row.input_tokens!=null) fields.push(this.lang('输入','Input')+' '+row.input_tokens);
        if (row.output_tokens!=null) fields.push(this.lang('输出','Output')+' '+row.output_tokens);
        if (row.reasoning_tokens!=null) fields.push(this.lang('推理','Reasoning')+' '+row.reasoning_tokens);
        if (row.elapsed_ms!=null) fields.push(row.elapsed_ms+' ms');
        if (row.calls!=null) fields.push(row.calls+' '+this.lang('次','calls'));
        if ('cost' in row) fields.push(this.money(row.cost));
        return fields.join(' · ') || '—';
      },
      relatedText(items) { return items.map(v=>v.name||v.id||v).join(' · '); },
      amount(budget,key) { return this.money(budget.pricing_configured ? budget[key] : null); },
      showFacts(state) { return this.load({page:'topics',kind:'facts',path:'facts',state}); },
      resume(job) { if (job.can_resume) return this.write('jobs/'+enc(job.id)+'/resume',job.revision); },
      undo(item) { return this.preview('undo','changes/'+enc(item.id)+'/undo',item.revision); },
      expire() {
        this.controller?.abort();
        this.result=this.edit=this.confirmation=this.migration=this.mergeSource=this.mergeUndo=this.notice=null;
        this.backstack=[];
      },
      discard() {
        return !this.edit || window.confirm(this.lang('放弃尚未保存的纠正？','Discard this correction?'));
      },
      focus(ref) {
        this.$nextTick(()=>this.$refs[ref]?.focus?.());
      },
      begin() {
        this.controller?.abort();
        this.controller=new AbortController();
        this.busy=true;
        this.error='';
        this.confirmation=this.migration=null;
        return this.controller.signal;
      },
      current(signal) {
        return !this.scope.signal.aborted && !signal.aborted && signal===this.controller?.signal;
      },
      fail(error,signal) {
        if (!this.current(signal)) return;
        this.error=['stale','denied','invalid'].includes(error.message)?error.message:'unavailable';
        if (this.error !== 'invalid') {
          this.result=this.confirmation=this.migration=this.mergeSource=this.mergeUndo=null;
          this.backstack=[];
        }
        this.focus('alert');
      },
      async request(path,signal,body) {
        const {version,key}=this.scope;
        if (!this.current(signal) || version.engine!=='v3') throw Error('stale');
        const headers={[header]:key};
        const options={signal,headers,cache:'no-store'};
        if (body) {
          headers['Content-Type']='application/json';
          Object.assign(options,{method:'POST',body:JSON.stringify(body)});
        }
        const res=await fetch(base(version.profile_id)+'/v3/'+path,options);
        if (!res.ok) throw Error(({403:'denied',404:'denied',409:'stale',422:'invalid'})[res.status] || 'unavailable');
        if (res.headers.get(header)!==key) throw Error('stale');
        return res.json();
      },
      async history(params,signal) {
        const pid=this.scope.version.profile_id;
        const url=API_PATHS.sessionChatHistory(pid,20,params.offset,params.q);
        const res=await fetch(getBaseUrl()+url,{signal,cache:'no-store'});
        if (!res.ok) throw Error('denied');
        const data=await res.json();
        // The existing read-only history endpoint has no memory version echo.
        if (data.session_id!==pid || (await resolve(pid,signal)).key!==this.scope.key) throw Error('stale');
        return {items:data.messages,total:data.total,offset:params.offset,limit:20};
      },
      go(page,kind=page,path=kind,subject=null) {
        if (this.saving || !this.discard()) return;
        this.backstack=[];
        this.mergeSource=null;
        this.query=this.date='';
        this.state='all';
        return this.load({page,kind,path,subject});
      },
      drill(kind,path,subject) {
        if (this.saving || !this.discard()) return;
        this.backstack.push({...this.route,snapshot:this.result?.snapshot});
        return this.load({page:this.route.page,kind,path,subject});
      },
      back() {
        if (this.backstack.length && !this.saving && this.discard()) return this.load(this.backstack.pop());
      },
      search() {
        if (this.saving || !this.discard()) return;
        return this.load({...this.route,q:this.query.trim(),state:this.state,offset:0,snapshot:null});
      },
      paginate(offset) {
        if (!this.result || this.saving || !this.discard()) return;
        if (this.route.kind!=='history' && !this.result.snapshot) {this.error='stale';return;}
        return this.load({...this.route,offset,snapshot:this.result.snapshot});
      },
      async load(route,keepNotice=false) {
        if (this.scope.signal.aborted) return;
        const signal=this.begin();
        this.route=route;
        this.query=route.q||'';
        this.state=route.state||'all';
        this.edit=this.result=null;
        if (!keepNotice) this.notice=null;
        const {kind,path,offset=0,snapshot,q='',state='all'}=route;
        try {
          const params={offset,limit:20};
          if (snapshot) params.snapshot=snapshot;
          if (['facts','topics','history'].includes(kind)) params.q=q;
          if (kind==='facts') params.state=state;
          const url=lists.includes(kind)?path+'?'+new URLSearchParams(params):path;
          const data=kind==='history'?await this.history(params,signal):await this.request(url,signal);
          if (!this.current(signal)) return;
          if (lists.includes(kind) && (!Array.isArray(data.items) || data.offset!==offset ||
              (snapshot && snapshot!==data.snapshot))) throw Error('stale');
          this.result=data;
          if (kind==='day') this.date=data.date;
          this.focus('content');
        } catch(e) {this.fail(e,signal);}
        finally {if (this.current(signal)) this.busy=false;}
      },
      async preview(action,path,revision,params={}) {
        if (!revision || this.saving || this.scope.signal.aborted || !this.discard()) return;
        this.edit=null;
        this.focusOrigin=typeof document!=='undefined'?document.activeElement:null;
        const signal=this.begin();
        const body={...params,expected_revision:revision};
        try {
          const result=await this.request(path+'/preview',signal,body);
          if (!this.current(signal)) return;
          this.confirmation={action,path,body,result};
          this.focus('confirm');
        } catch(e) {this.fail(e,signal);}
        finally {if (this.current(signal)) this.busy=false;}
      },
      allowed(item) {
        const r=item?.result;
        return item===this.confirmation && r?.can_apply===true && typeof r.signature==='string' &&
          r.signature.length>0 && Array.isArray(r.conflicts) && !r.conflicts.length;
      },
      apply(item) {
        if (!this.allowed(item)) return;
        const {expected_revision,...params}=item.body;
        return this.write(item.path,expected_revision,{...params,signature:item.result.signature});
      },
      cancel() {
        this.controller?.abort();
        this.confirmation=this.migration=null;
        this.busy=false;
        this.$nextTick(()=>this.focusOrigin?.focus?.());
      },
      async write(path,revision,params={}) {
        if (this.saving || this.busy || !revision || this.scope.signal.aborted) return;
        const signal=this.begin();
        this.saving=true;
        this.notice=null;
        try {
          const data=await this.request(path,signal,{...params,expected_revision:revision,request_id:crypto.randomUUID()});
          if (!this.current(signal)) return;
          if (typeof data.status!=='string') throw Error('unavailable');
          const success=['applied','completed'].includes(data.status) && !data.warnings?.length;
          this.notice={status:data.status,reason:data.reason,success};
          if (success && path.endsWith('/merge') && data.change_id && data.revision)
            this.mergeUndo={id:data.change_id,revision:data.revision};
          if (success && path.endsWith('/undo')) this.mergeUndo=null;
          if (!success && this.edit) return;
          this.mergeSource=null;
          const {page,kind}=this.route;
          const keep=['timeline','facts','job','recovery','merges'].includes(kind);
          this.backstack=keep?this.backstack.map(r=>({...r,offset:0,snapshot:null})):[];
          this.saving=false;
          const route=keep?{...this.route,offset:0,snapshot:null}:{page,kind:page,path:page};
          return await this.load(route,true);
        } catch(e) {this.fail(e,signal);}
        finally {if (this.current(signal)) this.busy=this.saving=false;}
      },
      async migrate(mode) {
        if (this.saving || this.scope.signal.aborted || !this.discard()) return;
        this.focusOrigin=typeof document!=='undefined'?document.activeElement:null;
        const signal=this.begin();
        this.migration={mode,loading:true};
        this.focus('migration');
        try {
          const data=await migrationPreview?.({version:this.scope.version,key:this.scope.key,signal,mode});
          if (!this.current(signal)) return;
          const valid=data && ['scope','consequences','warnings'].every(k=>Array.isArray(data[k]) && data[k].every(v=>typeof v==='string'));
          this.migration={mode,data:valid?data:null};
        } catch {if (this.current(signal)) this.migration={mode,data:null};}
        finally {if (this.current(signal)) this.busy=false;}
      },
    },
    template:`
<section class="mv3" @keydown.esc="(confirmation || migration) && cancel()">
  <template v-if="scope.version.engine !== 'v3'">
    <button data-v3-action="migrate" type="button" @click="migrate('migrate')">V3 · {{ label('migrate') }}</button>
  </template>
  <nav v-else :aria-label="lang('记忆中心','Memory center')">
    <button type="button" v-for="page in pages" :key="page" :data-v3-page="page"
      :aria-current="route.page===page?'page':null" :disabled="saving" @click="go(page)">{{ label(page) }}</button>
  </nav>
  <section class="mv3-review" v-if="migration" ref="migration" data-v3-review="migration" tabindex="-1" @keydown.esc.stop="cancel()">
    <h3>{{ label(migration.mode) }}</h3>
    <p v-if="migration.loading" role="status">{{ lang('正在读取…','Loading…') }}</p>
    <template v-else-if="migration.data">
      <div v-for="k in ['scope','consequences','warnings']" :key="k">
        <strong>{{ label(k) }}</strong>
        <p v-for="line in migration.data[k]">{{ line }}</p>
        <p v-if="!migration.data[k].length">—</p>
      </div>
    </template>
    <p v-else>{{ lang('暂时无法读取预览，未执行任何更改。','Preview unavailable. No changes made.') }}</p>
    <button data-v3-action="cancel" type="button" @click="cancel">{{ lang('取消','Cancel') }}</button>
  </section>
  <template v-if="scope.version.engine==='v3'">
    <p v-if="error" role="alert" ref="alert" tabindex="-1" class="mv3-warn">{{ label(error) }}
      <button type="button" @click="$emit('refresh')">{{ lang('刷新','Refresh') }}</button>
    </p>
    <p v-if="busy && !migration" role="status">{{ saving ? lang('正在提交…','Submitting…') : lang('正在读取…','Loading…') }}</p>
    <p v-if="notice" role="status" :class="notice.success?'mv3-ok':'mv3-warn'">{{ label(notice.status) }}
      <span v-if="notice.reason"> · {{ label(notice.reason) }}</span>
    </p>
    <section class="mv3-review" v-if="confirmation" ref="confirm" data-v3-review="confirmation" tabindex="-1" @keydown.esc.stop="cancel()">
      <h3>{{ label(confirmation.action) }} · {{ lang('确认前预览','Review before applying') }}</h3>
      <div v-for="key in ['changes','conflicts']" :key="key">
        <strong>{{ label(key) }} · {{ confirmation.result[key]?.length || 0 }}</strong>
        <p v-for="item in confirmation.result[key]">{{ label(item.op) }}
          <span v-if="item.op==='topic_merge' && item.source_name && item.target_name">{{ item.source_name }} → {{ item.target_name }}</span>
          <template v-else>{{ item.id }}<span v-if="item.target_id"> → {{ item.target_id }}</span></template>
          {{ item.reason ? label(item.reason) : '' }}
        </p>
      </div>
      <p v-if="!allowed(confirmation)" class="mv3-warn">{{ lang('无法安全应用，请取消后检查记录。','Cannot apply safely. Cancel and review the records.') }}</p>
      <div class="mv3-row">
        <button data-v3-action="cancel" type="button" @click="cancel">{{ lang('取消','Cancel') }}</button>
        <button data-v3-action="apply" v-if="allowed(confirmation)" class="mv3-primary" type="button" @click="apply(confirmation)">{{ lang('确认','Confirm') }} · {{ label(confirmation.action) }}</button>
      </div>
    </section>
    <div ref="content" :data-v3-view="route.page" :data-v3-kind="route.kind" tabindex="-1" class="mv3-content" :inert="busy || !!confirmation || !!migration">
      <div v-if="backstack.length" class="mv3-row">
        <button type="button" @click="back">← {{ lang('返回','Back') }}</button>
        <h3>{{ route.subject?.name || label(route.kind) }}</h3>
      </div>
      <template v-if="result">
        <template v-if="route.kind==='overview'">
          <div class="mv3-stats">
            <button v-for="k in ['topics','events','pinned','diaries']" :key="k" type="button"
              @click="k==='topics'?go('topics'):k==='diaries'?go('days'):showFacts(k==='pinned'?'pinned':'all')">
              <strong>{{ result.counts?.[k] ?? '—' }}</strong>{{ label(k) }}
            </button>
          </div>
          <article>
            <h3>{{ lang('最近整理','Latest run') }} <small>{{ result.engine }} · {{ label(result.enabled?'enabled':'disabled') }}</small></h3>
            <p v-if="result.latest_job">{{ when(result.latest_job.started_at) }} · {{ label(result.latest_job.status) }}
              <span v-if="result.latest_job.reason"> · {{ label(result.latest_job.reason) }}</span>
            </p>
            <p v-else>{{ label('pending') }}</p>
            <p>{{ lang('待处理批次','Pending batches') }} · {{ result.pending?.windows ?? '—' }}　{{ lang('最早','Oldest') }} · {{ when(result.pending?.oldest_at) }}</p>
            <p v-for="r in result.pending?.ranges">{{ label(r.source) }} · {{ lang('已处理至','Processed through') }} {{ r.committed }} · {{ lang('待处理至','Pending through') }} {{ r.sealed }}</p>
            <p class="mv3-warn" v-if="result.pause_reason">{{ label(result.pause_reason) }}</p>
            <div class="mv3-row">
              <button data-v3-action="resume" type="button" v-if="result.latest_job?.can_resume" class="mv3-primary" @click="resume(result.latest_job)">{{ label('resume') }}</button>
              <button data-v3-action="manual" type="button" :disabled="!result.can_manual" @click="write('manual',result.revision)">{{ label('manual') }}</button>
              <button type="button" @click="go('jobs')">{{ label('jobs') }}</button>
            </div>
          </article>
          <article v-if="result.budget">
            <h3>{{ lang('今日预算','Daily budget') }}</h3>
            <p v-if="!result.budget.pricing_configured" class="mv3-warn">{{ label(result.budget.reason || 'unpriced') }}</p>
            <dl>
              <dt>{{ lang('金额上限','Spending limit') }}</dt><dd>{{ result.budget.daily_cost==null?lang('按次数限制','Call limit only'):money(result.budget.daily_cost) }}</dd>
              <dt>{{ lang('已结算','Settled') }}</dt><dd>{{ amount(result.budget,'spent_cost') }}</dd>
              <dt>{{ lang('剩余','Remaining') }}</dt><dd>{{ amount(result.budget,'remaining_cost') }}</dd>
              <dt>{{ lang('待核实','Unverified') }}</dt><dd>{{ amount(result.budget,'pending_cost') }} · {{ result.budget.pending_calls ?? '—' }} {{ lang('次','calls') }}</dd>
            </dl>
          </article>
          <div class="mv3-row">
            <button data-v3-action="portrait" type="button" @click="$emit('identity','portrait')">{{ lang('用户画像','User portrait') }}</button>
            <button data-v3-action="evolution" type="button" @click="$emit('identity','evolution')">{{ lang('人格演化','Persona evolution') }}</button>
            <button type="button" @click="go('days','history')">{{ label('history') }}</button>
          </div>
        </template>

        <div class="mv3-row" v-if="['topics','facts','merges'].includes(route.kind)">
          <button v-for="kind in ['topics','facts']" :data-v3-action="kind" type="button" :aria-pressed="kind===route.kind" @click="go('topics',kind)">{{ label(kind) }}</button>
          <button data-v3-action="merge-history" type="button" :aria-pressed="route.kind==='merges'" @click="go('topics','merges','topics/merges')">{{ label('merges') }}</button>
        </div>
        <template v-if="route.kind==='merges'">
          <article v-for="entry in result.items" :key="entry.id">
            <h3>{{ entry.source_name }} → {{ entry.target_name }}</h3>
            <small>{{ label(entry.status) }}<span v-if="entry.reason && entry.status!=='undone'"> · {{ label(entry.reason) }}</span></small>
            <button v-if="entry.can_undo" data-v3-action="merge-history-undo" type="button" @click="undo(entry)">{{ label('undo') }}</button>
          </article>
        </template>
        <form class="mv3-row" v-if="['topics','facts','history'].includes(route.kind)" @submit.prevent="search">
          <input type="search" class="form-input" maxlength="256" :aria-label="lang('搜索','Search')" v-model="query" :placeholder="lang('搜索','Search')">
          <select v-if="route.kind==='facts'" class="form-select" v-model="state" :aria-label="lang('召回状态','Recall status')" @change="search">
            <option v-for="v in ['all','active','consolidated','archived','pinned']" :value="v">{{ label(v) }}</option>
          </select>
          <button data-v3-action="search" type="submit">{{ lang('搜索','Search') }}</button>
        </form>
        <template v-if="route.kind==='topics'">
          <div class="mv3-row" v-if="mergeSource">
            <strong>{{ lang('将此主题并入所选目标','Merge into a destination') }} · {{ mergeSource.name }}</strong>
            <button type="button" @click="mergeSource=null">{{ lang('取消','Cancel') }}</button>
          </div>
          <button data-v3-action="merge-undo" v-if="mergeUndo" type="button" @click="undo(mergeUndo)">{{ lang('撤销上次合并','Undo last merge') }}</button>
          <article v-for="topic in result.items" :key="topic.id">
            <h3>{{ topic.name }}</h3>
            <small v-if="topic.aliases?.length">{{ lang('别名','Aliases') }} · {{ topic.aliases.join(' · ') }}</small>
            <p>{{ topic.summary }}</p>
            <p v-if="topic.related?.length">{{ lang('关联','Related') }} · {{ relatedText(topic.related) }}</p>
            <div class="mv3-row">
              <button data-v3-action="timeline" type="button" @click="drill('timeline','topics/'+enc(topic.id)+'/timeline',topic)">{{ label('timeline') }}</button>
              <button data-v3-action="merge" v-if="!mergeSource" type="button" @click="mergeSource=topic">{{ label('merge') }}</button>
              <button data-v3-action="merge-preview" v-else-if="mergeSource.id!==topic.id" type="button" @click="preview('merge','topics/'+enc(mergeSource.id)+'/merge',mergeSource.revision,{target_id:topic.id,target_revision:topic.revision})">{{ lang('预览并入此主题','Preview merge here') }}</button>
            </div>
          </article>
        </template>
        <template v-if="['facts','timeline','versions'].includes(route.kind)">
          <article v-for="item in result.items" :key="item.id ?? item.index">
            <small>{{ item.date }} · {{ route.kind==='versions'?'#'+item.index:label(item.state) }} {{ item.subject }}
              <span v-if="item.pinned"> · {{ label('pinned') }}</span></small>
            <p>{{ item.content }}</p>
            <p v-if="item.related_ids?.length">{{ lang('关联','Related') }} · {{ relatedText(item.related_ids) }}</p>
            <p v-if="item.reason"><small>{{ lang('当前召回依据','Current recall eligibility') }} · {{ label(item.reason) }}</small></p>
            <memory-v3-sources :sources="item.sources" :locale="locale"></memory-v3-sources>
            <button data-v3-action="restore-version" v-if="route.kind==='versions'" type="button" @click="preview('restoreVersion','facts/'+enc(route.subject.id)+'/restore',route.subject.revision,{index:item.index})">{{ label('restoreVersion') }}</button>
            <form v-else-if="edit?.id===item.id" @submit.prevent="write('facts/'+enc(edit.id)+'/correct',edit.revision,{content:edit.content.trim()})">
              <textarea class="form-input" maxlength="8000" :aria-label="label('correct')" v-model="edit.content" rows="4"></textarea>
              <div class="mv3-row">
                <button data-v3-action="save" type="submit" :disabled="!edit.content.trim() || edit.content.trim()===item.content">{{ lang('保存纠正','Save correction') }}</button>
                <button type="button" @click="edit=null">{{ lang('取消','Cancel') }}</button>
              </div>
            </form>
            <div v-else class="mv3-row">
              <button data-v3-action="correct" type="button" :disabled="!!edit" @click="edit={id:item.id,revision:item.revision,content:item.content}">{{ label('correct') }}</button>
              <button data-v3-action="pin" type="button" :disabled="!!edit" @click="write('facts/'+enc(item.id)+'/pin',item.revision,{pinned:!item.pinned})">{{ label(item.pinned?'unpin':'pin') }}</button>
              <button data-v3-action="versions" type="button" @click="drill('versions','facts/'+enc(item.id)+'/versions',item)">{{ label('versions') }}</button>
            </div>
          </article>
        </template>

        <template v-if="route.page==='days'">
          <div class="mv3-row">
            <button v-for="field in ['diary','summary']" :data-v3-action="field" type="button" :aria-pressed="route.kind!=='history' && dayField===field" @click="dayField=field; if(route.kind==='history') go('days')">{{ label(field) }}</button>
            <button data-v3-action="history" type="button" :aria-pressed="route.kind==='history'" @click="go('days','history')">{{ label('history') }}</button>
          </div>
          <template v-if="route.kind==='history'">
            <article v-for="row in result.items" :key="row.id">
              <small>{{ when(row.timestamp) }} · {{ label(row.role) }}</small><p>{{ row.content }}</p>
            </article>
          </template>
          <template v-else>
            <form class="mv3-row" @submit.prevent="go('days','day','days/'+enc(date))">
              <input required class="form-input" type="date" v-model="date" :aria-label="lang('日期','Date')">
              <button data-v3-action="date" type="submit">{{ lang('查看当天','Open date') }}</button>
              <button v-if="route.kind==='day'" type="button" @click="go('days')">{{ lang('所有日期','All dates') }}</button>
            </form>
            <article v-for="day in route.kind==='day'?[result]:result.items" :key="day.date">
              <h3>{{ day.date }} <small>{{ label(day.status) }}</small></h3>
              <template v-if="day.status==='completed'">
                <p>{{ day[dayField] || lang('没有写入','No entry') }}</p>
                <memory-v3-sources :sources="day.sources" :locale="locale"></memory-v3-sources>
              </template>
            </article>
          </template>
        </template>

        <template v-if="route.page==='jobs'">
          <article v-for="job in route.kind==='job'?[result]:result.items" :key="job.id">
            <h3>{{ label(job.status) }} <small>{{ when(job.started_at) }} – {{ when(job.finished_at) }}</small></h3>
            <p v-if="job.reason">{{ label(job.reason) }}</p>
            <p>{{ lang('调用','Calls') }} · {{ job.calls ?? '—' }}　{{ lang('费用','Cost') }} · {{ money(job.cost) }}</p>
            <div class="mv3-row">
              <button data-v3-action="resume" type="button" v-if="job.can_resume" @click="resume(job)">{{ label('resume') }}</button>
              <button data-v3-action="job" type="button" v-if="route.kind==='jobs'" @click="drill('job','jobs/'+enc(job.id),job)">{{ lang('详情','Details') }}</button>
              <button data-v3-action="undo-run" type="button" v-else :disabled="!job.revision || !job.changes?.length" @click="preview('undoRun','jobs/'+enc(job.id)+'/undo',job.revision)">{{ label('undoRun') }}</button>
            </div>
            <template v-if="route.kind==='job'">
              <section v-for="k in ['decisions','rejections','changes','receipts','usage']" class="mv3-log">
                <h4>{{ label(k) }}</h4>
                <p v-if="!rows(job[k]).length">—</p>
                <div v-for="entry in rows(job[k])" class="mv3-row">
                  <span>{{ logLine(entry) }}</span>
                  <button data-v3-action="undo-change" v-if="k==='changes' && entry.can_undo" type="button" @click="undo(entry)">{{ label('undo') }}</button>
                </div>
              </section>
            </template>
          </article>
        </template>

        <template v-if="route.kind==='advanced'">
          <article>
            <h3>{{ lang('事实与向量对账','Facts and vector index') }}</h3>
            <dl>
              <template v-for="k in ['active','expired','forgotten']">
                <dt>{{ label(k) }}</dt><dd>{{ result[k] ?? '—' }}</dd>
              </template>
              <dt>{{ lang('索引','Index') }}</dt><dd>{{ label(result.vector_provider) }} · {{ result.vector_status==='pending'?lang('待对账','Pending reconciliation'):label(result.vector_status) }}</dd>
              <dt>{{ lang('向量数','Vectors') }}</dt><dd>{{ result.vector_count ?? '—' }}</dd>
              <dt>{{ lang('待处理','Pending') }}</dt><dd>{{ result.vector_pending ?? '—' }}</dd>
            </dl>
            <div class="mv3-row">
              <button data-v3-action="repair" type="button" :disabled="!result.can_repair" @click="write('advanced/repair',result.revision)">{{ label('repair') }}</button>
              <button data-v3-action="recovery" type="button" @click="drill('recovery','recovery')">{{ label('recovery') }}</button>
            </div>
          </article>
          <article>
            <h3>{{ lang('引擎与恢复','Engine and recovery') }} · {{ scope.version.engine }}</h3>
            <p>{{ lang('普通备份不包含完整恢复所需的全部数据。','An ordinary backup does not cover a full restore.') }}</p>
            <p>{{ lang('普通备份','Ordinary backup') }} · {{ label(result.backup?.warnings?.length?'warnings':result.backup?.status || 'unknown') }}</p>
            <p>{{ lang('完整恢复点','Full restore point') }} · {{ result.restore_point?.verified===true && result.restore_point?.verified_at ? lang('验证通过','Verified')+' · '+when(result.restore_point.verified_at) : lang('尚未核验','Not verified') }}</p>
            <div class="mv3-row">
              <button :data-v3-action="mode" v-for="mode in ['migrate','rollback','restore']" type="button" @click="migrate(mode)">{{ label(mode) }}</button>
            </div>
          </article>
        </template>
        <template v-if="route.kind==='recovery'">
          <article v-for="row in result.items" :key="row.id">
            <small>{{ row.date }}</small><p>{{ row.content }}</p>
            <button data-v3-action="recover" type="button" :disabled="!row.can_restore" @click="preview('recover','recovery/'+enc(row.id)+'/restore',row.revision)">{{ label('recover') }}</button>
          </article>
        </template>
        <template v-if="result.items">
          <p v-if="!result.items.length">{{ lang('没有记录','No records') }}</p>
          <div class="mv3-row mv3-pages" v-if="result.total>result.limit">
            <button data-v3-action="previous" type="button" :disabled="!result.offset" @click="paginate(Math.max(0,result.offset-result.limit))">{{ lang('上一页','Previous') }}</button>
            <span>{{ result.offset+1 }}–{{ result.offset+result.items.length }} / {{ result.total }}</span>
            <button data-v3-action="next" type="button" :disabled="result.offset+result.limit>=result.total" @click="paginate(result.offset+result.limit)">{{ lang('下一页','Next') }}</button>
          </div>
        </template>
      </template>
    </div>
  </template>
</section>`,
  };
  return {resolve,invalidate,setMigrationPreview(provider) { migrationPreview=provider; }};
})();
