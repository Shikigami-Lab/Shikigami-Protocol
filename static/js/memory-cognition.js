/* A draft belongs to the selected profile, engine and exact cognitive revision. */
window.SK_COMPONENTS = window.SK_COMPONENTS || {};
window.SK_COMPONENTS['memory-cognition'] = {
  props: {pid:String, locale:String, kind:String, preview:Boolean, base:String, styleText:String, legacyPersona:Object},
  emits:['manage'],
  data() {
    return {editingBase:false, editingPortrait:false, addresses:[], seq:0, legacy:false, scope:null, revision:'', form:{}, original:{}, history:[],
      saving:false, loading:false, saveState:'', note:'', conflict:false, offline:false, own:null, ownDirty:false, showHistory:false,
      historyStatus:''};
  },
  computed: {
    portrait() { return this.kind === 'portrait'; },
    portraitBlocks() {
      // Keep generated content as text, including any HTML or embedded links.
      if (!this.portrait || !this.original.content) return [];
      return marked.lexer(this.original.content).filter(token=>token.type!=='space').map(token=>({
        heading:token.type==='heading',
        text:token.type==='heading' ? token.text : token.raw.trim()
      }));
    },
    progress() { return this.scope?.progress; },
    last() { return this.scope?.latest; },
    reviewLog() { return this.progress?.history || []; },
    effective() {
      const active = this.legacyPersona?.profileId===this.pid && this.legacyPersona?.enabled;
      const {base_prompt_evolved:draft, style_constraint_evolved:style, core_anchor:anchor}=this.legacyPersona || {};
      return {evolved:!!(active && draft), anchor:active && anchor,
        text:[(active && draft) || (this.base ?? this.scope?.base), (active && style) || (this.styleText ?? this.scope?.style)]
          .filter(Boolean).join('\n\n')};
    },
    fields() { return this.portrait ? ['content'] : ['core_anchor','base_prompt','style_constraint']; },
    textDirty() { return Object.keys(this.form).some(k => this.form[k].trim() !== (this.original[k] || '').trim()); },
    dirty() { return this.ownDirty || this.textDirty; },
    pending() { return this.saveState==='pending' || this.saveState==='saving'; },
    saveKey() { return 'cognition-'+this.kind; }
  },
  watch: {
    saveState(value) {
      const status = {saving:'saving',saved:'saved',failed:'error'}[value] || '';
      this.$root.setAutoSaveState?.(this.saveKey,status,this.pid);
    },
    conflict(invalid) {
      if (!invalid) return;
      this.history=[];
      if (this.own) this.own.entries=[];
    },
    pid:{immediate:true, handler() { this.reload(); }},
    async editingBase(value) {
      if (!this.preview || value || this.legacy) return;
      const pid=this.pid;
      await this.$root.flushSettingsWrite('profile:'+pid);
      if (this.pid===pid && !this.editingBase && !this.$.isUnmounted) this.reload();
    },
  },
  mounted() { window.addEventListener('memory-v3-invalidated',this.invalidate); },
  beforeUnmount() {
    if (this.pending) this.flushEdits();
    clearTimeout(this.reviewTimer);
    ++this.seq;
    window.removeEventListener('memory-v3-invalidated',this.invalidate);
  },
  methods: {
    tr(en,zh) { return this.locale === 'en' ? en : zh; },
    updateSource(h) {
      const labels={rebuild:['History review','从历史整理'],portrait:['Memory processing','记忆整理'],
        manual:['Manual edit','手动编辑'],address:['Address change','称呼变更'],rollback:['Text restored','正文回滚'],
        clear:['Text cleared','清空正文']};
      return this.tr(...(labels[h?.triggered_by] || ['Earlier version','旧版记录']));
    },
    changedLines(before,after) {
      const other=new Set((before || '').split('\n'));
      return (after || '').split('\n').filter(line=>line && !other.has(line));
    },
    dateText(value) {
      if (!value) return this.tr('Not yet','暂无');
      return new Date(value*1000).toLocaleString(this.locale==='en'?'en-GB':'zh-CN',
        {year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
    },
    failed(error) {
      this.conflict=true;
      // fetch() rejects with a TypeError only when nothing answered at all.
      this.offline=error instanceof TypeError;
    },
    historyReason(reason) { return window.MemoryV3.reviewReason(reason,this.locale); },
    label(field) {
      return ({content:this.tr('About you','用户画像'), core_anchor:this.tr('Anchor · fixed rules','锚点 · 固定要求'),
        base_prompt:this.tr('Evolved personality','演化后的人格'), style_constraint:this.tr('Style','表达风格')})[field];
    },
    invalidate(e) {
      if (e.detail?.profileId !== this.pid) return;
      if (this.scope) this.scope.invalid=true;
      if (this.dirty || this.pending) {
        this.conflict=true;
        this.saveState='';
      }
      else this.reload(true);
    },
    async reload(reset=false) {
      const seq=++this.seq, pid=this.pid;
      this.$root?.setAutoSaveState?.(this.saveKey,'',pid);
      if (this.reviewTimer) clearTimeout(this.reviewTimer);
      if (reset || this.scope?.pid!==pid) {
        Object.assign(this,{legacy:false, own:null, ownDirty:false, scope:null, editingBase:false, editingPortrait:false,
          history:[],showHistory:false,addresses:[],form:{},original:{},revision:'',saveState:'',saving:false,note:'',conflict:false,offline:false});
      }
      if (!pid) return;
      this.loading=true;
      const root = getBaseUrl() + '/memory/' + encodeURIComponent(pid);
      try {
        const r=await fetch(root+'/version',{cache:'no-store'});
        if (!r.ok) throw new Error();
        const body=await r.json(), key=r.headers.get('X-Memory-Version');
        if (seq!==this.seq || pid!==this.pid) return;
        if (!key || body.version?.profile_id!==pid) throw new Error();
        if (body.version.engine!=='v3') {this.scope=null; this.legacy=true; return;}
        const url=root+'/v3/cognition/'+this.kind;
        const read=async path=>{
          const res=await fetch(url+path,{headers:{'X-Memory-Version':key},cache:'no-store'});
          if (!res.ok || res.headers.get('X-Memory-Version')!==key) throw new Error();
          return res.json();
        };
        if (this.preview) {
          const info=await read('?preview=true');
          if (seq===this.seq && pid===this.pid) {
            this.scope={url,key,pid,prompt:info.prompt};
            this.own={active:info.self_active};
            this.conflict=false;
          }
          return;
        }
        const [info,own]=await Promise.all([read('?current_only=true'),this.portrait ? null : read('/self?current_only=true')]);
        if (seq!==this.seq || pid!==this.pid) return;
        this.conflict=this.offline=false;
        this.saveState='';
        this.own=own;
        if (own?.running && !this.preview) this.reviewTimer=setTimeout(()=>{
          if (this.seq===seq && !this.dirty && !this.saving && !this.pending) this.reload();
        },2000);
        this.scope={url,key,pid,editable:info.editable===true,progress:info.progress,
          editableFields:this.fields.filter(k=>this.portrait || k==='core_anchor' || info.current[k])};
        this.revision=info.revision;
        this.scope.latest=info.latest;
        this.showHistory=false;
        this.historyStatus='';
        this.history=[];
        this.scope.refreshCount=info.current.refresh_count || 0;
        this.addresses=this.portrait ? info.current.address_forms?.forms || [] : [];
        this.original=own?.active ? this.own.current : Object.fromEntries(this.fields.map(k=>[k,info.current[k] || '']));
        this.form={...this.original};
        this.scope.writeKey='cognition:'+url;
        this.scope.revision=own?.active ? own.revision : info.revision;
      } catch (e) {
        if (seq===this.seq) this.failed(e);
      } finally {
        if (seq===this.seq) this.loading=this.saving=false;
      }
    },
    edited() {
      if (!this.scope?.editable || this.conflict || this.saving || this.loading) return;
      const scope=this.scope, original=this.original, form=this.form, own=this.own?.active ? this.own : null;
      this.note='';
      this.saveState='pending';
      this.$root.queueSettingsWrite(scope.writeKey, async () => {
        if (scope.invalid || this.saveState==='failed') return false;
        const current=()=>this.scope===scope && !scope.invalid && !this.$?.isUnmounted;
        const next=Object.fromEntries(Object.entries(form).map(([k,v])=>[k,v.trim()]));
        const changes=Object.fromEntries(Object.entries(next).filter(([k,v])=>v!==(original[k] || '').trim()));
        if (!Object.keys(changes).length) {
          if (current()) this.saveState='';
          return true;
        }
        if ((own && !(next.anchor && next.self)) || next.content==='') {
          if (current()) this.saveState=own ? 'incomplete' : 'empty';
          return false;
        }
        if (current()) this.saveState='saving';
        try {
          const res=await fetch(scope.url+(own?'/self':''),{method:'POST',
            headers:{'Content-Type':'application/json','X-Memory-Version':scope.key},
            body:JSON.stringify({expected_revision:scope.revision,changes})});
          if (res.status===409 || (res.ok && res.headers.get('X-Memory-Version')!==scope.key)) {
            scope.invalid=true;
            if (this.scope===scope) {this.conflict=true;this.saveState='';}
            return false;
          }
          if (!res.ok) throw new Error();
          const result=await res.json();
          if (result.status!=='applied' || !result.revision) throw new Error();
          if (scope.invalid) return false;
          scope.revision=result.revision;
          Object.assign(original,changes);
          if (own) own.revision=result.revision;
          if (current()) {
            if (!own) this.revision=result.revision;
            if (own) {
              own.latest=result.latest;
              own.entries=[];
              own.historyStatus='';
            } else {
              scope.latest=result.latest;
              this.history=[];
              this.historyStatus='';
            }
            this.saveState=this.textDirty?'pending':'saved';
          }
          return true;
        } catch {
          if(current()) this.saveState='failed';
          return false;
        }
      }, true);
    },
    async loadHistory(own=null) {
      const scope=this.scope, revision=own ? own.revision : this.revision;
      const target=own || this;
      if (scope.invalid || this.conflict || target.historyStatus==='loading' || (own ? own.entries : this.history).length) return;
      const current=()=>scope===this.scope && !scope.invalid && !this.conflict &&
        revision===(own ? own.revision : this.revision);
      target.historyStatus='loading';
      try {
        const res=await fetch(scope.url+(own?'/self':''),{headers:{'X-Memory-Version':scope.key},cache:'no-store'});
        if (!res.ok || res.headers.get('X-Memory-Version')!==scope.key) throw new Error();
        const data=await res.json();
        if (!current()) return;
        if (data.revision!==revision) {this.conflict=true;return;}
        if (own) own.entries=data.entries;
        else this.history=data.entries;
        target.historyStatus='';
      } catch {
        if (current()) target.historyStatus='failed';
      }
    },
    flushEdits() {
      return this.scope?.writeKey && this.$root.flushSettingsWrite(this.scope.writeKey);
    },
    waitForEdits(resume) {
      if (this.pending) {
        const scope=this.scope;
        const ticket=++this.$root.memoryLeaveTicket;
        Promise.resolve(this.flushEdits()).then(ok=>{
          if (ok && ticket===this.$root.memoryLeaveTicket && this.scope===scope && !this.$.isUnmounted) resume();
        });
        return true;
      }
      if (!this.dirty) return false;
      this.ask(this.tr('Discard unsaved edits and leave?', '放弃尚未保存的修改并离开？')).then(ok=>{
        if (!ok || this.$.isUnmounted) return;
        // A later edit may still be queued behind a failed request.
        this.scope.invalid=true;
        this.form={...this.original};
        this.ownDirty=false;
        resume();
      });
      return true;
    },
    reviewSettingsSaved({effective}) {
      if (this.own?.enabled !== !!(effective.v3_evolution_enabled && effective.v3_self_evolution_enabled)
          || this.scope.editable !== !!(effective.enabled && effective.v3_evolution_enabled)) {
        if (this.dirty || this.pending) this.invalidate({detail:{profileId:this.pid}});
        else this.reload();
        return;
      }
      if (this.scope.progress) this.scope.progress.interval=effective.v3_evolution_interval;
      if (this.own) this.own.limit=effective.v3_self_evolution_daily;
    },
    async doneEditing() {
      if (this.pending && !await this.flushEdits()) return;
      if (!this.dirty) this.editingPortrait=false;
    },
    async clearText() {
      if (this.pending) await this.flushEdits();
      if (this.conflict || !await this.ask(this.tr('Clear the portrait text? Names and history will stay.',
        '清空画像正文？称呼和历史版本会保留。'))) return;
      this.form.content='';
      await this.commit();
      if (!this.conflict) this.editingPortrait=false;
    },
    ask(message) {
      return window.AppDialog.ask(this, message, () => [this.pid, this.seq, this.scope, this.revision,
        this.saving, this.conflict, JSON.stringify(this.form)]);
    },
    async refresh() {
      if (this.saving || this.loading || this.pending || (this.dirty && !await this.ask(this.tr(
        'Discard unsaved edits and reload?', '放弃未保存的编辑并刷新？')))) return;
      if (this.scope) this.scope.invalid=true;
      this.reload();
    },
    async review(anchor=false) {
      if (this.dirty || !this.scope?.editable || this.saving || this.conflict) return;
      if (!await this.ask(anchor ? this.tr('Use the memory model to extract core traits from the original persona?', '调用记忆模型，从基础人设提取核心锚点？') : this.tr(
          'Use the memory model to review a sample from across your available private chat history? This uses your API budget. Accepted changes are saved to revision history.',
          '调用记忆模型，从全部可用单聊历史中抽样整理？会消耗 API 额度，修改会保存至历史版本。'))) return;
      const {url,key,pid}=this.scope, seq=this.seq;
      this.saving=true;
      this.note=this.tr('Reviewing…','正在整理…');
      try {
        const res=await fetch(url+'/review'+(anchor?'?anchor_only=true':''),{method:'POST',headers:{'Content-Type':'application/json','X-Memory-Version':key},
          body:JSON.stringify({expected_revision:this.revision})});
        if (!res.ok || res.headers.get('X-Memory-Version')!==key) throw new Error();
        const data=await res.json();
        if (seq!==this.seq || pid!==this.pid) return;
        await this.reload();
        if (pid!==this.pid || this.seq!==seq+1 || this.conflict) return;
        this.note=data.status==='empty'?this.tr('No available messages','没有可用记录'):
          data.status==='paused_budget'?this.tr('Paused at budget limit','已达到额度限制'):
          data.status==='conflict'?this.tr('Sources changed during review. The draft was not saved.', '整理期间来源或版本发生变化，本次草稿未保存。'):
          data.reason==='invalid_cognition'?this.tr('The model returned an invalid draft. Existing text was kept.', '模型返回的内容未通过校验，已保留原文。'):
          data.status!=='completed'?(data.reason && window.MemoryV3
            ? this.historyReason(data.reason) : this.tr('Review incomplete','整理未完成')):
          data.results?.[anchor?'anchor':this.kind]==='applied'?this.tr('Updated','已更新'):this.tr('No change','未变化');
      } catch (e) {
        if (seq===this.seq) this.failed(e);
      } finally {
        if (seq===this.seq) this.saving=false;
      }
    },
    direction(item) {
      return item.direction==='character_to_user' ? this.tr('Character → you','角色 → 你') : this.tr('You → character','你 → 角色');
    },
    async commit(version=null, address=null) {
      if (!this.scope || this.saving || this.loading || this.pending || this.conflict || this.pid!==this.scope.pid) return;
      const {url,key,pid}=this.scope, seq=this.seq;
      if (!this.scope.editable) return;
      if (address && (!this.portrait || this.dirty || !this.addresses.includes(address) ||
          !await this.ask(this.direction(address)+' · '+address.form+'\n'+this.tr(
            'Stop using this entry? The opposite direction and past messages will stay unchanged.',
            '停用这条称呼记录？反方向的称呼和历史消息会保留。')))) return;
      if (version!==null && !await this.ask(this.portrait ? this.tr(
          'Restore the previous text only? The current names will stay.', '只恢复该版本修改前的正文，保留当前称呼。') : this.tr(
          'Restore the draft just before this revision? Unsaved changes will be lost.',
          '恢复为这次修改之前的内容？当前未保存的修改将丢失。'))) return;
      const body={expected_revision:this.revision};
      if (address) body.changes={remove_address:{form:address.form,direction:address.direction || 'user_to_character'}};
      else if (version!==null) body.version=version;
      else body.changes=Object.fromEntries(this.fields.filter(k=>this.form[k]!==this.original[k]).map(k=>[k,this.form[k]]));
      this.saving=true;
      this.note='';
      try {
        const res=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Memory-Version':key},
          body:JSON.stringify(body)});
        if (!res.ok || res.headers.get('X-Memory-Version')!==key || (await res.json()).status!=='applied') throw new Error();
        if (seq!==this.seq || pid!==this.pid) return;
        await this.reload();
        if (pid===this.pid && this.seq===seq+1 && !this.conflict) this.note=this.tr('Saved','已保存');
      } catch (e) {
        if (seq===this.seq) this.failed(e);
      } finally {
        if (seq===this.seq) this.saving=false;
      }
    }
  },
  template:`
    <div v-if="preview" class="cognition-editor cog-preview">
      <div class="cog-row">
        <div class="memory-panel-tabs">
          <button type="button" :class="{active:!editingBase}" :aria-pressed="!editingBase" @click="editingBase=false">{{tr('Active persona','当前生效')}}</button>
          <button type="button" :class="{active:editingBase}" :aria-pressed="editingBase" @click="editingBase=true">{{tr('Edit original','编辑基础人设')}}</button>
        </div>
        <button type="button" class="s-btn s-btn-secondary" @click="$emit('manage')">{{tr('Persona evolution','人格演化')}} →</button>
      </div>
      <div v-show="editingBase">
        <p v-if="own?.active" class="form-hint">{{tr('The original guides future reviews. The current version stays active.','修改原稿供以后演化参考，当前生效稿保留。')}}</p>
        <slot></slot>
      </div>
      <div v-if="!editingBase">
        <p v-if="conflict" class="form-hint" role="alert"><span v-if="offline">{{tr('Shikigami is not responding. Reopen the app, then reload.','连不上 Shikigami 后台程序。请重新打开应用，再刷新。')}} </span><button type="button" class="s-btn s-btn-secondary" @click="refresh">{{tr('Reload','重新加载')}}</button></p>
        <p v-else-if="!scope && !legacy" role="status" class="form-hint">{{tr('Loading persona…','正在读取人设…')}}</p>
        <template v-else-if="scope">
          <p class="form-hint">{{tr('Persona sent to chat and reflection, including any active fixed rules.','聊天和自省使用的人格 Prompt，包含当前生效的固定要求。')}}</p>
          <div class="cog-text cog-reading" data-active-prompt>{{scope.prompt}}</div>
          <details v-if="own?.active && styleText" class="cog-fold cog-original-style">
            <summary>{{tr('Original style constraint · inactive','基础风格约束 · 当前未启用')}}</summary>
            <p class="cog-text">{{styleText}}</p>
            <button type="button" class="s-btn s-btn-secondary" @click="editingBase=true">{{tr('Edit original','编辑基础人设')}}</button>
          </details>
        </template>
        <template v-else>
          <p class="form-hint">{{effective.evolved ? tr('Using the evolved persona','使用演化人设') : tr('Using the original persona','使用基础人设')}}</p>
          <template v-if="effective.anchor">
            <h4>{{tr('Anchor · fixed rules','锚点 · 固定要求')}}</h4>
            <div class="cog-text cog-reading">{{effective.anchor}}</div>
          </template>
          <h4>{{tr('Persona and voice','人设正文 · 含表达风格')}}</h4>
          <div class="cog-text cog-reading">{{effective.text || tr('No original persona yet','尚未填写基础人设')}}</div>
        </template>
      </div>
    </div>
    <slot v-else-if="legacy"></slot>
    <div v-else-if="pid" :data-cognition="kind" class="cognition-editor">
      <memory-v3-settings v-if="!portrait && scope" ref="reviewSettings" :inert="dirty || saving || pending || loading" :pid="pid" :locale="locale" :expected-key="scope.key"
        evolution-only :anchored="!!own?.current?.anchor" @saved="reviewSettingsSaved"></memory-v3-settings>
      <section class="s-card">
      <div class="s-card-title"><pref-fold></pref-fold>
        {{portrait ? tr('AI portrait of you','AI 对你的画像') : tr('Active persona','当前生效人格')}}
        <settings-save-status :state="$root.settingsSaveState?.(saveKey,pid)"></settings-save-status>
      </div>
      <p v-if="conflict" role="alert" class="form-hint">
        {{offline ? tr('Shikigami is not responding and may not be running. Reopen the app, then reload.', '连不上 Shikigami 后台程序，可能没有运行。请重新打开应用，再刷新。')
          : tr('This draft may be out of date. Reload before saving.', '当前版本可能已变化，请刷新后再保存。')}}
        <button type="button" class="s-btn s-btn-secondary" @click="refresh">{{tr('Reload','重新加载')}}</button>
      </p>
      <div v-else-if="!scope" class="form-hint" role="status">
        {{portrait ? tr('Loading portrait…','正在读取画像…') : tr('Loading persona…','正在读取人设…')}}
      </div>
      <template v-if="scope">
        <div class="cog-row">
          <div class="cog-meta">
            <span v-if="!portrait && !own?.active">{{scope.editable && original.base_prompt ? tr('Evolved persona active','使用演化人设') : tr('Original persona active','使用基础人设')}}</span>
            <span v-if="own?.active">{{tr('Automatic reviews today','今日自动回看')}} {{own.used}} / {{own.limit}}</span>
            <span v-if="portrait && original.content">{{original.content.length}} {{tr('characters','字')}}</span>
            <span v-if="last && !own?.active">{{tr('Revision','版本')}} {{last.version}} · {{dateText(last.updated_at)}}</span>
          </div>
          <div class="cog-meta">
            <button v-if="saveState==='failed'" class="s-btn s-btn-secondary" type="button" @click="edited();flushEdits()">{{tr('Retry','重试')}}</button>
            <button type="button" class="s-btn s-btn-small s-btn-secondary" :disabled="saving || pending || loading" @click="refresh">{{loading ? tr('Refreshing…','正在刷新…') : tr('Refresh','刷新')}}</button>
          </div>
        </div>
        <p v-if="!scope.editable" class="form-hint">{{tr('Read only. Check Memory and the update switch for this character.', '当前只读。请检查「记忆」及该角色的更新开关。')}}</p>
        <p v-if="saveState==='incomplete'" class="form-hint" role="status">{{tr('Keep both the anchor and persona filled in.','锚点和人设正文都需要保留。')}}</p>
        <p v-if="saveState==='empty'" class="form-hint" role="status">{{tr('Use Clear text to remove the whole portrait.','清空整篇画像请使用「清空正文」。')}}</p>
        <self-evolution v-if="own?.enabled" :locale="locale" :scope="scope" :own="own" :blocked="conflict || saving || loading"
          @history="loadHistory(own)"
          :pending="pending" :draft="form" @edited="edited"
          @dirty="ownDirty=$event" @changed="ownDirty=false; reload()" @conflict="conflict=true"></self-evolution>
        <template v-if="!portrait && progress">
          <div class="cog-row cog-progress">
            <span>{{tr('Last review','上次审视')}} · {{dateText(progress.reviewed)}}</span>
            <span v-if="progress.interval>0">{{progress.turns}} / {{progress.interval}} {{tr('turns','轮')}}</span>
          </div>
          <progress v-if="progress.interval>0" :value="progress.turns" :max="progress.interval"
            :aria-label="tr('Review progress','审视进度')"></progress>
          <p v-if="scope.editable" class="form-hint">{{progress.interval>0
            ? tr('Checked during automatic memory processing. The persona changes only when repeated behavior warrants it.', '自动整理记忆时检查轮次。达到间隔后会审视，只有持续变化才会改写人设。')
            : tr('Periodic review is off.', '按轮次审视已关闭。')}}</p>
          <details v-if="reviewLog.length" class="cog-fold">
            <summary>{{tr('Review history','审视历史')}} · {{reviewLog.length}}</summary>
            <div v-for="(review,i) in reviewLog" :key="i" class="cog-row cog-progress">
              <time>{{dateText(review.reviewed)}}</time>
              <span>{{review.outcome==='applied' ? tr('Persona updated','人格已更新') : review.outcome==='unchanged' ? tr('No change','无变化') : tr('Review completed','已审视')}}</span>
            </div>
          </details>
        </template>
        <section v-if="portrait && !conflict">
          <p class="form-hint">{{tr('Model updates','模型累计更新')}} · {{scope.refreshCount}}<span v-if="last">　{{tr('Last change','最近变更')}} · {{updateSource(last)}}</span></p>
          <details class="cog-fold">
          <summary>{{tr('Forms of address','双方称呼')}} · {{addresses.length}}</summary>
          <p class="form-hint">{{tr('Past usage depends on context. Stopping an entry keeps the other direction intact.','过往用法随语境变化，停用只影响所选方向。')}}</p>
          <p v-if="!addresses.length" class="form-hint">{{tr('No forms of address recorded yet.','尚未记录双方称呼。')}}</p>
          <div v-for="f in addresses" :key="direction(f)+f.form" class="cog-row">
            <div class="cog-text">{{direction(f)}} · <strong>{{f.form}}</strong><span v-if="f.context"> · {{f.context}}</span>
              <small v-if="f.count" class="form-hint"> · {{tr('Recorded','已记录')}} {{f.count}}</small>
              <details v-if="f.evidence" class="form-hint"><summary>{{tr('Example','用法示例')}}</summary>{{f.evidence}}</details>
            </div>
            <button type="button" class="s-btn s-btn-secondary" :disabled="!scope.editable || saving || pending || loading || dirty || conflict"
              :aria-label="tr('Stop using','停用')+' '+direction(f)+' '+f.form" @click="commit(null,f)">{{tr('Stop using','停用')}}</button>
          </div>
          </details>
        </section>
        <fieldset v-if="!own?.active" :disabled="!scope.editable || saving || loading">
          <div class="cog-actions">
          <button v-if="portrait && !editingPortrait && scope.editable" type="button" class="s-btn s-btn-primary"
              :disabled="conflict" @click="editingPortrait=true">{{tr('Edit portrait','编辑画像')}}</button>
            <button v-if="portrait && original.content && (!editingPortrait || !form.content.trim())" type="button" class="s-btn s-btn-secondary"
              :disabled="conflict || pending" @click="clearText">{{tr('Clear text','清空正文')}}</button>
            <button v-if="!editingPortrait" type="button" class="s-btn" :class="portrait?'s-btn-secondary':'s-btn-primary'" :disabled="dirty || conflict" @click="review()">
              {{portrait?tr('Review from history','从历史重新整理'):tr('Review evolution','审视人格演化')}}
            </button>
            <button v-if="!portrait && !original.core_anchor" type="button" class="s-btn s-btn-secondary"
              :disabled="dirty || conflict" @click="review(true)">{{tr('Extract anchor','提取锚点')}}</button>
            <span role="status" class="form-hint">{{note}}</span>
          </div>
          <div v-if="!portrait && !original.base_prompt" class="form-hint">{{tr('No revision yet. View the active text under Prompts.', '尚未演化。当前使用的全文可在「Prompt 编排」查看。')}}</div>
          <article v-if="portrait && !editingPortrait" class="cog-portrait">
            <p v-if="!portraitBlocks.length" class="form-hint">{{tr('No portrait yet','尚未生成画像')}}</p>
            <template v-for="(block,i) in portraitBlocks" :key="i">
              <h4 v-if="block.heading">{{block.text}}</h4>
              <p v-else>{{block.text}}</p>
            </template>
          </article>
          <template v-else>
          <label v-for="field in scope.editableFields" :key="field" class="form-field cog-field">
            <span class="form-label cog-row"><span>{{label(field)}}</span>
              <small v-if="form[field]">{{form[field].length}} {{tr('characters','字')}}</small>
            </span>
            <textarea class="form-input" :rows="field==='core_anchor'?3:field==='style_constraint'?4:form[field]?12:4"
              :placeholder="field==='core_anchor'?tr('Extract from the original persona','可从基础人设单独提取'):
                field==='content'?tr('No portrait yet','尚未生成画像'):tr('Using original text until revised','未改写时沿用基础人设')"
              v-model="form[field]" @input="!$event.isComposing && edited()"></textarea>
          </label>
          </template>
          <div v-if="editingPortrait" class="cog-actions">
            <button type="button" class="s-btn s-btn-secondary" :disabled="conflict || (!pending && dirty)" @click="doneEditing">{{tr('Done','完成')}}</button>
          </div>
        </fieldset>
        <details v-if="last && !conflict" :key="revision" class="cog-fold" @toggle="showHistory=$event.target.open; if(showHistory) loadHistory()">
          <summary>{{own?.active ? tr('Earlier evolution','以前的演化') : tr('Revision history','变更历史')}}</summary>
          <p v-if="historyStatus==='loading'" class="form-hint">{{tr('Loading…','正在读取…')}}</p>
          <button v-if="historyStatus==='failed'" type="button" class="s-btn s-btn-secondary" @click="loadHistory()">{{tr('Retry','重试')}}</button>
          <details v-for="h in showHistory ? history : []" :key="h.version" class="cog-fold">
            <summary>{{h.triggered_by==='anchor' ? tr('Core traits','核心锚点') : '#'+h.version}} · {{dateText(h.updated_at)}}<span v-if="portrait"> · {{updateSource(h)}}</span></summary>
            <p v-if="h.status==='withdrawn'">{{tr('Source withdrawn','来源已撤回')}}</p>
            <template v-else-if="h.status==='partial'">
              <p class="form-hint">{{tr('Some sources were withdrawn. Only the remaining text is shown.','部分来源已撤回，仅显示仍有效的内容。')}}</p>
              <p class="cog-text">{{h.content_after}}</p>
            </template>
            <template v-else>
              <p v-if="!portrait && h.triggered_by==='anchor'">{{tr('Core traits extracted','已提取核心锚点')}}</p>
              <p v-if="h.reason">{{historyReason(h.reason)}}</p>
              <p v-if="portrait && h.triggered_by==='address'" class="form-hint">{{tr('The address list changed. Restoring text keeps the current list.','本次调整了称呼。正文回滚不会改变当前称呼。')}}</p>
              <div v-for="field in fields" :key="field" class="cog-text">
                <strong>{{label(field)}}</strong>
                <div v-if="h[field+'_before'] && h[field+'_after'] && h[field+'_before']!==h[field+'_after']">
                  <del v-for="(line,i) in changedLines(h[field+'_after'],h[field+'_before'])" :key="'old'+i" style="display:block">{{line}}</del>
                  <ins v-for="(line,i) in changedLines(h[field+'_before'],h[field+'_after'])" :key="'new'+i" style="display:block;color:var(--accent)">{{line}}</ins>
                </div>
                <p>{{tr('Before','修改前')}} · {{h[field+'_before'] || '—'}}</p>
                <p>{{tr('After','修改后')}} · {{h[field+'_after'] || '—'}}</p>
              </div>
                <button type="button" class="s-btn s-btn-secondary" :disabled="!scope.editable || saving || loading || pending || dirty || !h.can_rollback || conflict"
                @click="commit(h.version)">{{tr('Restore previous draft','恢复到修改前')}}</button>
            </template>
          </details>
        </details>
      </template>
      </section>
    </div>`
};
