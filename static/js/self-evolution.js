/* The author keeps the original; changes are made to a complete working copy. */
window.SK_COMPONENTS = window.SK_COMPONENTS || {};
window.SK_COMPONENTS['self-evolution'] = {
  props: {locale:String, scope:Object, own:Object, blocked:Boolean},
  emits: ['changed','conflict','dirty'],
  data() { return {form:{}, proposal:false, busy:'',reviewError:false}; },
  computed: {
    fields() { return ['anchor','self']; },
    dirty() { return this.fields.some(k => (this.form[k] || '') !== (this.own.current[k] || '')); },
    ready() { return !!(this.form.anchor?.trim() && (this.form.self?.trim())); }
  },
  watch: {
    own:{immediate:true, handler(value) {
      this.form={...value.current};
      this.proposal=false;
      this.busy='';
    }},
    dirty(value) { this.$emit('dirty',value); }
  },
  methods: {
    sizeChange({self_before: before, self_after: after}) {
      if (!before || !after || before === after) return '';
      return Array.from(before).length + ' → ' + Array.from(after).length + this.tr(' characters',' 字');
    },
    tr(en,zh) { return this.locale === 'en' ? en : zh; },
    dateText(value) {
      return value ? new Date(value*1000).toLocaleString(this.locale==='en'?'en-GB':'zh-CN',
        {year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}) : '';
    },
    label(field) {
      return field==='anchor' ? this.tr('Anchor · fixed rules','锚点 · 固定要求') : this.tr('Current persona and voice','当前生效人格 · 含表达风格');
    },
    hint(field) {
      return field==='anchor'
        ? this.tr('Only you can edit this. Include essential traits and standing limits such as reply length, repetition and exceptions.',
                  '只有你能改。写下不可改变的特质与要求，例如闲聊字数、避免重复，以及哪些场合可以例外。')
        : this.tr('Review and edit the whole persona here. The original stays available for comparison.',
                  '这是完整的当前人设。你和角色都可以修改，作者原稿单独保留。');
    },
    async reviewNow() {
      if(this.busy || this.dirty || this.own.running || this.blocked) return;
      const own=this.own;
      this.busy='review';this.reviewError=false;
      try {
        await this.send('/review',{expected_revision:own.revision});
        if(this.own===own)this.$emit('changed');
      } catch {
        if(this.own===own)this.reviewError=true;
      } finally { if(this.own===own)this.busy=''; }
    },
    outcome(run) {
      if (run.status==='changed') return this.tr('Changed','变了');
      if (run.status==='unchanged') return this.tr('Looked back, changed nothing','看过，没有改');
      if (run.status==='running') return this.tr('Looking back…','正在回看…');
      return this.tr('Not completed','未完成');
    },
    runDetail(run) {
      if (run.status==='failed') return run.reason ? this.problem(run.reason) : '';
      if (run.status!=='changed' || !run.version) return '';
      const entry=this.own.entries.find(h=>h.version===run.version && h.status==='applied' && h.triggered_by==='self');
      return entry?.reason || '';
    },
    problem(reason) {
      const text = ({
        interrupted:['The app closed before it finished.','应用中途关闭。'],
        unexplained_shortening:['The draft was over 25% shorter without identifying what to give up. The current persona was kept and the shorter draft was discarded. You can edit the text above.','新稿缩短超过 25%，且没有说明主动放弃了哪些内容。已保留现稿，未保存缩短稿。可在上方手动编辑正文。'],
        invalid_reply:['The model returned an unusable draft. Nothing was changed.','模型返回的内容不可用，没有改动。'],
        source_changed:['Settings or sources changed meanwhile. Nothing was changed.','期间设置或来源有变化，没有改动。'],
        budget:['A request or cost limit was reached.','已达到请求或费用上限。'],
        no_history:['There is no chat to look back on yet.','还没有可回看的聊天。'],
        disabled:['Turned off.','已关闭。']
      })[reason];
      if (text) return this.tr(...text);
      const other = reason && window.MemoryV3?.reviewReason(reason,this.locale);
      return other && other!==String(reason).trim() ? other : this.tr('The request failed. Please try again.','请求失败，请稍后再试。');
    },
    changedLines(before,after) {
      const other=new Set((before || '').split('\n'));
      return (after || '').split('\n').filter(line=>line && !other.has(line));
    },
    async send(path,body) {
      const {url,key}=this.scope;
      const res=await fetch(url+'/self'+path,{method:'POST',
        headers:{'Content-Type':'application/json','X-Memory-Version':key}, body:JSON.stringify(body)});
      if (!res.ok || res.headers.get('X-Memory-Version')!==key) throw new Error();
      return res.json();
    },
    prepare() {
      const {anchor,self}=this.own.suggested;
      this.form={anchor:this.own.current.anchor || anchor, self};
      this.proposal=true;
    },
    async commit(body,question) {
      if (this.busy || (question && !await window.AppDialog.ask(this, question,
          () => [this.scope, this.own, this.own?.revision, this.busy, this.blocked, JSON.stringify(this.form)]))) return;
      const own=this.own;
      this.busy='save';
      try {
        await this.send('',{expected_revision:own.revision, ...body});
        if (own===this.own) this.$emit('changed');
      } catch { if (own===this.own) this.$emit('conflict'); }
      finally { if (own===this.own) this.busy=''; }
    },
    save() {
      const changes=Object.fromEntries(this.fields.filter(k=>!this.own.active || this.proposal ||
        (this.form[k] || '')!==(this.own.current[k] || '')).map(k=>[k,this.form[k] || '']));
      return this.commit({changes});
    },
    restore(version) {
      return this.commit({version},this.tr('Return to the text before this change? Unsaved edits will be lost.',
        '恢复为这次改变之前的内容？未保存的修改会丢失。'));
    },
    reset() {
      return this.commit({reset:true},this.tr('Use the original persona again? The history stays and can be restored.',
        '改回使用基础人设？历史会保留，之后可以恢复。'));
    }
  },
  template:`
    <section class="self-evolution" data-self-evolution>
      <div class="cog-row">
        <div class="cog-meta">
          <strong>{{own.active ? tr('The character decides its own changes','由角色自己决定演化') : tr('One step left','还差一步')}}</strong>
          <span v-if="own.active">{{tr('Automatic reviews today','今日自动回看')}} {{own.used}} / {{own.limit}}</span>
          <span v-if="own.running" role="status">{{tr('Looking back…','正在回看…')}}</span>
        </div>
      </div>
      <details v-if="own.base" class="cog-fold">
        <summary>{{tr('View original persona','查看基础人设原稿')}}</summary>
        <div class="cog-text">{{own.base}}</div>
      </details>
      <div v-if="!own.active && !proposal" class="cog-actions">
        <button type="button" class="s-btn s-btn-secondary" :disabled="!!busy || blocked" @click="prepare">{{tr('Edit manually','手动编辑')}}</button>
      </div>
      <template v-if="own.active">
        <div class="cog-row">
          <span>{{tr('Last change','上次变更')}} · {{dateText(own.entries.find(h=>h.status==='applied')?.updated_at)}}</span>
          <button type="button" class="s-btn s-btn-primary" :disabled="!!busy || dirty || blocked || own.running"
            @click="reviewNow">{{tr('Review now','立即演化')}}</button>
        </div>
        <p v-if="own.entries.find(h=>h.status==='applied')?.reason" class="form-hint">{{own.entries.find(h=>h.status==='applied').reason}}</p>
        <p class="form-hint">{{tr('Each review uses three model calls, plus any extra reading. Manual reviews do not count toward the automatic limit.', '回顾、创作、定稿各调用一次模型，补读会额外调用。手动演化不占自动回看次数。')}}</p>
        <p v-if="reviewError" role="alert">{{tr('Unable to start. Refresh and check model availability.','未能启动，请刷新并检查模型是否可用。')}}</p>
      </template>
      <fieldset v-if="own.active || proposal || dirty" :disabled="!!busy || blocked || own.running">
        <label v-for="field in fields" :key="field" class="cog-field">
          <span class="cog-row"><span>{{label(field)}}</span>
            <small v-if="form[field]">{{form[field].length}} {{tr('characters','字')}}</small></span>
          <span class="form-hint">{{hint(field)}}</span>
          <textarea class="form-input" :rows="field==='anchor' ? 4 : 16" v-model="form[field]"></textarea>
        </label>
        <div v-if="dirty || proposal" class="cog-actions">
          <button type="button" class="s-btn s-btn-primary" :disabled="!ready" @click="save">
            {{own.active ? tr('Save changes','保存修改') : tr('Confirm and use','确认并启用')}}</button>
          <button type="button" class="s-btn s-btn-secondary" @click="form={...own.current};proposal=false">{{tr('Cancel','取消')}}</button>
        </div>
      </fieldset>
      <p v-if="own.runs[0]?.reason==='unexplained_shortening'" role="status" class="form-hint">{{problem(own.runs[0].reason)}}</p>
      <details v-if="own.runs.length" class="cog-fold">
        <summary>{{tr('Times it looked back','回看记录')}} · {{own.runs.length}}</summary>
        <div v-for="(run,i) in own.runs" :key="i" class="self-run">
          <div class="cog-row cog-progress">
            <span>{{dateText(run.started)}}<template v-if="run.origin"> · {{run.origin==='manual' ? tr('Manual','手动') : run.origin==='periodic' ? tr('Scheduled','定期') : run.origin==='reflection' ? tr('During reflection','自省时') : tr('While chatting','聊天时')}}</template></span>
            <span>{{outcome(run)}}</span>
          </div>
          <p v-if="runDetail(run)" class="form-hint">{{runDetail(run)}}</p>
        </div>
      </details>
      <details v-if="own.entries.length" class="cog-fold">
        <summary>{{tr('Changes','历次变化')}} · {{own.entries.length}}</summary>
        <details v-for="h in own.entries" :key="h.version" class="cog-fold">
          <summary>#{{h.version}} · {{dateText(h.updated_at)}} · {{h.triggered_by==='self' ? tr('By the character','角色自己') : tr('By you','你')}}</summary>
          <p v-if="h.status==='withdrawn'">{{tr('Source withdrawn. This version is no longer used.','来源已撤回，不再使用这一版。')}}</p>
          <template v-else-if="h.status==='partial'">
            <p class="form-hint">{{tr('Some sources were withdrawn. Only the remaining text is shown.','部分来源已撤回，仅显示仍有效的内容。')}}</p>
            <div class="cog-text">{{h.self_after}}</div>
          </template>
          <template v-else>
            <p v-if="h.self_before && h.self_after && h.self_before !== h.self_after" class="form-hint">{{sizeChange(h)}}</p>
            <p v-if="h.reason">{{h.reason}}</p>
            <div v-if="h.let_go?.length" class="cog-text">
              <strong>{{tr('Deliberately left behind','主动放弃的内容')}}</strong>
              <ul><li v-for="(item,i) in h.let_go" :key="i">{{item}}</li></ul>
            </div>
            <details v-if="h.account" class="cog-fold">
              <summary>{{tr('Personal reflection','回顾自己')}}</summary>
              <div class="cog-text">{{h.account}}</div>
            </details>
            <details v-if="h.independent" class="cog-fold">
              <summary>{{tr('Creative draft · for comparison only','人格创作稿 · 仅供对照')}}</summary>
              <div class="cog-text">{{h.independent}}</div>
            </details>
            <details v-if="h.self_after" class="cog-fold">
              <summary>{{tr('Final persona','定稿全文')}}</summary>
              <div class="cog-text">{{h.self_after}}</div>
            </details>
            <div v-for="field in fields" :key="field" class="cog-text">
              <template v-if="h[field+'_before']!==h[field+'_after']">
                <strong>{{label(field)}}</strong>
                <del v-for="(line,i) in changedLines(h[field+'_after'],h[field+'_before'])" :key="'old'+i" style="display:block">{{line}}</del>
                <ins v-for="(line,i) in changedLines(h[field+'_before'],h[field+'_after'])" :key="'new'+i" style="display:block;color:var(--accent)">{{line}}</ins>
              </template>
            </div>
            <button v-if="h.can_rollback" type="button" class="s-btn s-btn-secondary" :disabled="!!busy || blocked"
              @click="restore(h.version)">{{tr('Return to before this change','恢复到这次改变之前')}}</button>
          </template>
        </details>
      </details>
      <div v-if="own.active" class="cog-actions">
        <button type="button" class="s-btn s-btn-secondary" :disabled="!!busy || blocked" @click="reset">{{tr('Use the original persona again','改回基础人设')}}</button>
      </div>
    </section>`
};
