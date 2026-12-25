/* The user sets the anchor. The character writes everything else about itself. */
window.SK_COMPONENTS = window.SK_COMPONENTS || {};
window.SK_COMPONENTS['self-evolution'] = {
  props: {locale:String, scope:Object, own:Object, blocked:Boolean},
  emits: ['changed','conflict','dirty'],
  data() { return {form:{}, proposal:false, busy:''}; },
  computed: {
    fields() { return ['anchor','self']; },
    dirty() { return this.fields.some(k => (this.form[k] || '') !== (this.own.current[k] || '')); },
    ready() { return !!(this.form.anchor?.trim() && this.form.self?.trim()); }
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
    tr(en,zh) { return this.locale === 'en' ? en : zh; },
    dateText(value) {
      return value ? new Date(value*1000).toLocaleString(this.locale==='en'?'en-GB':'zh-CN',
        {year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}) : '';
    },
    label(field) {
      return field==='anchor' ? this.tr('Anchor','锚点') : this.tr('Everything else','锚点以外的人设');
    },
    hint(field) {
      return field==='anchor'
        ? this.tr('What never changes, whatever happens. Include who the character is and any limits you want kept. Only you can edit this.',
                  '无论经历什么都不变的部分。请写上角色是谁，以及你要一直保留的界限。只有你能改。')
        : this.tr('Temperament, tastes, ways of speaking and relating. The character may rewrite all of it.',
                  '性情、喜好、说话方式、怎么待人。角色可以整篇重写。');
    },
    outcome(run) {
      if (run.status==='changed') return this.tr('Changed','变了');
      if (run.status==='unchanged') return this.tr('Looked back, changed nothing','看过，没有改');
      if (run.status==='running') return this.tr('Looking back…','正在回看…');
      return this.tr('Not completed','未完成');
    },
    problem(reason) {
      const text = ({
        interrupted:['The app closed before it finished.','应用中途关闭。'],
        invalid_reply:['The model returned an unusable draft. Nothing was changed.','模型返回的内容不可用，没有改动。'],
        source_changed:['Settings or sources changed meanwhile. Nothing was changed.','期间设置或来源有变化，没有改动。'],
        budget:['A request or cost limit was reached.','已达到请求或费用上限。'],
        no_history:['There is no chat to look back on yet.','还没有可回看的聊天。'],
        disabled:['Turned off.','已关闭。']
      })[reason];
      if (text) return this.tr(...text);
      const other = reason && window.MemoryV3?.reviewReason(reason,this.locale);
      return other || this.tr('The request failed. Please try again.','请求失败，请稍后再试。');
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
      if (this.busy || (question && !window.confirm(question))) return;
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
      return this.commit({changes}, this.own.active && this.proposal ? this.tr(
        'Replace what the character wrote with the original persona? The history stays.',
        '用基础人设替换角色自己写的内容？历史会保留。') : '');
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
          <span v-if="own.active">{{tr('Looked back today','今天已回看')}} {{own.used}} / {{own.limit}}</span>
          <span v-if="own.running" role="status">{{tr('Looking back…','正在回看…')}}</span>
        </div>
      </div>
      <p class="form-hint">{{own.active
        ? tr('While you chat or during reflection, the character can look through your past conversations and rewrite itself. You cannot see it ask. The result appears here.',
             '聊天或自省时，角色可以翻看你们过去的对话，决定要不要改变自己。除了锚点，都可以重写。它发起时不会显示在聊天里，结果会记在这里。')
        : tr('Check the anchor, then confirm. Everything else starts as the current persona, and the character may change it from there.',
             '请先核对锚点，再确认。其余内容从现在的人设开始，之后由角色自己改。')}}</p>
      <div v-if="own.active && own.authored_changed" class="cog-actions" role="alert">
        <span class="form-hint">{{tr('The original persona was edited after the character took over.','角色接手之后，基础人设又有改动。')}}</span>
        <button type="button" class="s-btn s-btn-secondary" :disabled="!!busy || blocked" @click="commit({keep:true})">{{tr('Keep what the character wrote','保留角色现在的样子')}}</button>
      </div>
      <div v-if="!proposal && (!own.active || own.authored_changed)" class="cog-actions">
        <button type="button" class="s-btn" :class="own.active ? 's-btn-secondary' : 's-btn-primary'"
          :disabled="!!busy || blocked" @click="prepare">{{own.active ? tr('Start over from the new original','从新的基础人设重新开始') : tr('Check the anchor','核对锚点')}}</button>
      </div>
      <p v-if="proposal && !form.anchor" class="form-hint" role="status">{{tr('Write a few lines, or cancel and use Extract core traits below.','请写几句，或先取消，用下面的「提取核心锚点」。')}}</p>
      <fieldset v-if="own.active || proposal || dirty" :disabled="!!busy || blocked">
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
      <details v-if="own.runs.length" class="cog-fold" open>
        <summary>{{tr('Times it looked back','回看记录')}} · {{own.runs.length}}</summary>
        <div v-for="(run,i) in own.runs" :key="i" class="self-run">
          <div class="cog-row cog-progress">
            <span>{{dateText(run.started)}} · {{run.origin==='reflection' ? tr('During reflection','自省时') : tr('While chatting','聊天时')}}</span>
            <span>{{outcome(run)}}</span>
          </div>
          <div class="cog-text">{{run.about}}</div>
          <p v-if="run.reason" class="form-hint">{{run.status==='failed' ? problem(run.reason) : run.reason}}</p>
        </div>
      </details>
      <details v-if="own.entries.length" class="cog-fold">
        <summary>{{tr('Changes','历次变化')}} · {{own.entries.length}}</summary>
        <details v-for="h in own.entries" :key="h.version" class="cog-fold">
          <summary>#{{h.version}} · {{dateText(h.updated_at)}} · {{h.triggered_by==='self' ? tr('By the character','角色自己') : tr('By you','你')}}</summary>
          <p v-if="h.status==='withdrawn'">{{tr('Source withdrawn. This version is no longer used.','来源已撤回，不再使用这一版。')}}</p>
          <template v-else>
            <p v-if="h.reason">{{h.reason}}</p>
            <details v-if="h.account" class="cog-fold">
              <summary>{{tr('In its own words','角色的独白')}}</summary>
              <div class="cog-text">{{h.account}}</div>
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
