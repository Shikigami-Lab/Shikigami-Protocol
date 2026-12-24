/* The response schema and live context stay outside the editable instructions. */
(() => {
  const editor = {
    props: {pid: String, name: String, locale: String},
    emits: ['saved'],
    data: () => ({data:null, scope:'personal', lang:'', text:'', initial:'', status:'', seq:0}),
    computed: {
      language() { return this.lang || (this.locale==='en'?'en':'zh'); },
      personal() { return !!this.pid && this.scope==='personal'; },
      row() { return this.data?.languages?.[this.language]; },
      dirty() { return !!this.row && this.initial!==this.text; },
      fallback() { return this.personal && this.row.shared || this.row.default; },
      source() { return this.personal ? this.row.source : this.row.shared ? 'shared' : 'default'; }
    },
    mounted() { this.load(); },
    beforeUnmount() { this.seq++; },
    watch: {
      pid() { this.scope='personal'; this.load(); },
      locale(_,old) {
        if (this.dirty || this.status==='saving') this.lang=this.lang || old;
        else { this.lang=''; this.reset(); }
      }
    },
    methods: {
      t(zh,en) { return this.locale==='en'?en:zh; },
      canLeave() { return this.status!=='saving' && (!this.dirty || window.confirm(this.t('放弃未保存的自省正文？','Discard unsaved reflection edits?'))); },
      reset() {
        if (!this.row) return;
        this.initial=this.text=this.row[this.personal?'personal':'shared'] || '';
        this.status='';
      },
      select(scope,lang) {
        if (!this.canLeave()) return;
        this.scope=scope; this.lang=lang; this.reset();
      },
      suggest(text,lang) {
        if (!this.data || this.data.profile_id!==this.pid || this.dirty || this.status==='saving') return false;
        this.scope='personal'; this.lang=lang; this.reset();
        this.text=text; this.status='draft';
        this.$el.scrollIntoView({block:'nearest'});
        return true;
      },
      async load(save=false) {
        const seq=++this.seq, pid=this.pid || '', personal=this.personal, lang=this.language;
        const path=getBaseUrl()+'/settings/reflection/prompts';
        const current=()=>this.seq===seq && (this.pid||'')===pid;
        this.status=save?'saving':'loading';
        if (!save) this.data=null;
        try {
          const opts={cache:'no-store'};
          if (save) Object.assign(opts,{method:'PATCH',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({profile_id:personal?pid:'',language:lang,text:this.text.trim(),revision:personal?this.data.revision:this.data.global_revision})});
          const res=await fetch(path+(save?'':'?profile_id='+encodeURIComponent(pid)),opts);
          if (!current()) return;
          if (!res.ok) {this.status=res.status===409?'conflict':'failed';return;}
          const data=await res.json();
          if (!current()) return;
          if (data.profile_id!==(save && !personal?'':pid)) throw Error('scope');
          if (save && !personal && pid) {
            this.data=null;
            await this.load();
            if (this.pid===pid) this.$emit('saved',pid);
            if (this.data && this.pid===pid) this.status='saved';
            return;
          }
          this.data=data; this.reset();
          if (save) { this.status='saved'; this.$emit('saved',pid); }
        } catch { if (current()) this.status='failed'; }
      }
    },
    template: `
      <section id="reflection-system-prompts" tabindex="-1" class="s-card memory-rules">
        <div class="s-card-title">{{t('系统自省 Prompt','Reflection system prompt')}}</div>
        <p class="form-hint">{{t('只加载一份正文。人格和表达风格由自省人格段提供，输出格式和发言控制另行加载。','Only one instruction is used. Persona, response format and speaking controls are supplied separately.')}}</p>
        <template v-if="row">
          <div class="memory-rules-head">
            <div class="memory-panel-tabs">
              <button type="button" :class="{active:!personal}" :aria-pressed="!personal" @click="!personal || select('shared',language)">{{t('全局默认','Global')}}</button>
              <button type="button" v-if="pid" :class="{active:personal}" :aria-pressed="personal" @click="personal || select('personal',language)">{{name || pid}}</button>
            </div>
            <div class="memory-panel-tabs">
              <button type="button" v-for="l in ['zh','en']" :key="l" :aria-pressed="language===l" :class="{active:language===l}" @click="language===l || select(scope,l)">{{l==='zh'?'中文':'English'}}</button>
            </div>
          </div>
          <p class="form-hint">{{t('已保存的来源','Saved source')}} · {{source==='personal'?t('人格专属','Character'):source==='shared'?t('全局默认','Global'):t('内置默认','Built-in')}} · {{t('编辑语言不改变应用语言。留空保存可恢复继承。','Editing a language does not switch the app language. Save an empty field to inherit.')}}</p>
          <textarea class="form-input" rows="7" :aria-label="t('自省正文','Reflection instructions')" style="width:100%;box-sizing:border-box;resize:vertical" v-model="text" :disabled="status==='saving'" :placeholder="fallback"></textarea>
          <div class="memory-rules-head">
            <button type="button" class="s-btn s-btn-secondary" :disabled="!!text.trim() || status==='saving'" @click="text=fallback">{{t('复制继承内容编辑','Edit inherited text')}}</button>
            <button type="button" class="s-btn s-btn-secondary" :disabled="status==='saving'" @click="text=''">{{personal?t('恢复继承','Inherit'):t('恢复内置','Reset to built-in')}}</button>
            <button type="button" class="s-btn s-btn-primary" :disabled="!dirty || status==='saving' || status==='conflict'" @click="load(true)">{{t('保存自省正文','Save instructions')}}</button>
          </div>
          <details><summary>{{t('查看当前正文及固定格式与发言控制','Preview instructions, fixed format and speaking controls')}}</summary>
            <p style="white-space:pre-wrap;overflow-wrap:anywhere">{{row.preview.replace(row.effective,()=>text.trim() || fallback)}}</p>
          </details>
          <details v-if="personal && data.previous"><summary>{{t('旧补充规则（已停用，仅供参考）','Previous guidance (inactive, reference only)')}}</summary><p style="white-space:pre-wrap;overflow-wrap:anywhere">{{data.previous}}</p></details>
        </template>
        <p role="status" class="form-hint">{{status==='failed'?t('读写失败，请重试。','Could not load or save. Retry.'):status==='conflict'?t('设置已变化，请重新加载。','Settings changed. Reload to review.'):status==='saving'?t('保存中…','Saving…'):dirty?t('草稿尚未保存','Unsaved draft'):status==='saved'?t('已保存','Saved'):status==='loading'?t('加载中…','Loading…'):''}}</p>
        <button v-if="['conflict','failed'].includes(status)" class="s-btn s-btn-secondary" @click="canLeave() && load()">{{t('重新加载','Reload')}}</button>
      </section>`
  };
  if (typeof window!=='undefined') (window.SK_COMPONENTS ||= {})['reflection-system-editor']=editor;
  if (typeof module!=='undefined') module.exports=editor;
})();
