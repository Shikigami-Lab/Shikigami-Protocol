/* The response schema and live context stay outside the editable instructions. */
(() => {
  const editor = {
    props: {pid: String, locale: String},
    emits: ['saved'],
    data: () => ({data:null, open:false, lang:'', text:'', initial:'', status:'', seq:0}),
    computed: {
      language() { return this.lang || (this.locale==='en'?'en':'zh'); },
      personal() { return !!this.pid; },
      row() { return this.data?.languages?.[this.language]; },
      dirty() { return !!this.row && this.initial!==this.text; },
      fallback() { return this.personal && this.row.shared || this.row.default; },
      source() { return this.personal ? this.row.source : this.row.shared ? 'shared' : 'default'; }
    },
    mounted() { this.load(); },
    beforeUnmount() { this.seq++; },
    watch: {
      pid() { this.load(); },
      locale(_,old) {
        if (this.dirty || this.status==='saving') this.lang=this.lang || old;
        else { this.lang=''; this.reset(); }
      }
    },
    methods: {
      t(zh,en) { return this.locale==='en'?en:zh; },
      async canLeave() {
        return this.status !== 'saving' && (!this.dirty || await window.AppDialog.ask(this,
          this.t('放弃未保存的自省正文？','Discard unsaved reflection edits?'),
          () => [this.pid, this.seq, this.status, this.language, this.text]));
      },
      async reload() { if (await this.canLeave()) return this.load(); },
      reset() {
        if (!this.row) return;
        this.initial=this.text=this.row[this.personal?'personal':'shared'] || '';
        this.status='';
      },
      async select(lang) {
        if (!await this.canLeave()) return;
        this.lang=lang; this.reset();
      },
      suggest(text,lang) {
        if (!this.data || this.data.profile_id!==this.pid || this.dirty || this.status==='saving') return false;
        this.lang=lang; this.reset();
        this.open=true; this.text=text; this.status='draft';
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
            body:JSON.stringify({profile_id:pid,language:lang,text:this.text.trim(),revision:personal?this.data.revision:this.data.global_revision})});
          const res=await fetch(path+(save?'':'?profile_id='+encodeURIComponent(pid)),opts);
          if (!current()) return;
          if (!res.ok) {this.status=res.status===409?'conflict':'failed';return;}
          const data=await res.json();
          if (!current()) return;
          if (data.profile_id!==pid) throw Error('scope');
          this.data=data; this.reset();
          if (save) { this.status='saved'; this.$emit('saved',pid); }
        } catch { if (current()) this.status='failed'; }
      }
    },
    template: `
      <collapsible-section id="reflection-system-prompts" tabindex="-1" v-model:open="open"
          :title="t('系统自省 Prompt','Reflection system prompt')" body-class="memory-rules reflection-editor">
        <template v-if="row">
          <div class="memory-rules-head">
            <label>{{t('编辑语言','Language')}}
              <select class="form-select" :value="language" :disabled="status==='saving'"
                      @change="select($event.target.value); $event.target.value=language">
                <option value="zh">中文</option><option value="en">English</option>
              </select>
            </label>
            <span class="form-hint">{{personal
              ? t('仅对当前角色生效','Only this character')
              : t('适用于未自定义的角色','Default for characters without an override')}}</span>
          </div>
          <p class="form-hint">{{t('当前来源','Saved source')}} · {{source==='personal'?t('角色自定义','Character override'):source==='shared'?t('全局默认','Global default'):t('内置规则','Built-in')}}</p>
          <textarea class="form-input" rows="7" :aria-label="t('自省正文','Reflection instructions')" style="width:100%;box-sizing:border-box;resize:vertical" v-model="text" :disabled="status==='saving'" :placeholder="fallback"></textarea>
          <div class="cog-actions">
            <button type="button" class="s-btn s-btn-secondary" v-if="!text.trim()" :disabled="status==='saving'" @click="text=fallback">{{t('复制继承内容编辑','Edit inherited text')}}</button>
            <button type="button" class="s-btn s-btn-secondary" v-else :disabled="status==='saving'" @click="text=''">{{personal?t('清空并继承','Clear to inherit'):t('恢复内置','Reset to built-in')}}</button>
            <button type="button" class="s-btn s-btn-primary" :disabled="!dirty || status==='saving' || status==='conflict'" @click="load(true)">{{t('保存自省正文','Save instructions')}}</button>
          </div>
          <details class="cog-fold"><summary>{{t('预览完整规则与输出格式','Preview rules and response format')}}</summary>
            <p style="white-space:pre-wrap;overflow-wrap:anywhere">{{row.preview.replace(row.effective,()=>text.trim() || fallback)}}</p>
          </details>
          <details class="cog-fold" v-if="personal && data.previous"><summary>{{t('旧补充规则（已停用，仅供参考）','Previous guidance (inactive, reference only)')}}</summary><p style="white-space:pre-wrap;overflow-wrap:anywhere">{{data.previous}}</p></details>
        </template>
        <p role="status" class="form-hint">{{status==='failed'?t('读写失败，请重试。','Could not load or save. Retry.'):status==='conflict'?t('设置已变化，请重新加载。','Settings changed. Reload to review.'):status==='saving'?t('保存中…','Saving…'):dirty?t('草稿尚未保存','Unsaved draft'):status==='saved'?t('已保存','Saved'):status==='loading'?t('加载中…','Loading…'):''}}</p>
        <button v-if="['conflict','failed'].includes(status)" class="s-btn s-btn-secondary" @click="reload">{{t('重新加载','Reload')}}</button>
      </collapsible-section>`
  };
  if (typeof window!=='undefined') (window.SK_COMPONENTS ||= {})['reflection-system-editor']=editor;
  if (typeof module!=='undefined') module.exports=editor;
})();
