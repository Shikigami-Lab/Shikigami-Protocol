/* A draft belongs to the selected profile, engine and exact cognitive revision. */
window.SK_COMPONENTS = window.SK_COMPONENTS || {};
window.SK_COMPONENTS['memory-cognition'] = {
  props: ['pid', 'locale', 'kind'],
  data() {
    return {seq:0, legacy:false, scope:null, revision:'', form:{}, original:{}, history:[],
      saving:false, note:'', conflict:false};
  },
  computed: {
    portrait() { return this.kind === 'portrait'; },
    fields() { return this.portrait ? ['content'] : ['core_anchor','base_prompt','style_constraint']; },
    dirty() { return this.fields.some(k => this.form[k] !== this.original[k]); }
  },
  watch: {pid:{immediate:true, handler() { this.reload(); }}},
  mounted() { window.addEventListener('memory-v3-invalidated',this.invalidate); },
  beforeUnmount() { ++this.seq; window.removeEventListener('memory-v3-invalidated',this.invalidate); },
  methods: {
    tr(en,zh) { return this.locale === 'en' ? en : zh; },
    changedLines(before,after) {
      const other=new Set((before || '').split('\n'));
      return (after || '').split('\n').filter(line=>line && !other.has(line));
    },
    historyReason(reason) { return window.MemoryV3.reviewReason(reason,this.locale); },
    label(field) {
      return ({content:this.tr('About you','用户画像'), core_anchor:this.tr('Core traits','核心锚点'),
        base_prompt:this.tr('Evolved personality','演化后的人格'), style_constraint:this.tr('Style','表达风格')})[field];
    },
    invalidate(e) { if (e.detail?.profileId === this.pid) this.reload(); },
    async reload() {
      const seq=++this.seq, pid=this.pid;
      Object.assign(this,{legacy:false, scope:null, history:[],form:{},original:{},revision:'',
        saving:false,note:'',conflict:false});
      if (!pid) return;
      const root = getBaseUrl() + '/memory/' + encodeURIComponent(pid);
      try {
        const r=await fetch(root+'/version',{cache:'no-store'});
        if (!r.ok) throw new Error();
        const body=await r.json(), key=r.headers.get('X-Memory-Version');
        if (seq!==this.seq || pid!==this.pid) return;
        if (!key || body.version?.profile_id!==pid) throw new Error();
        if (body.version.engine!=='v3') {this.legacy=true; return;}
        const url=root+'/v3/cognition/'+this.kind;
        const res=await fetch(url,{headers:{'X-Memory-Version':key},cache:'no-store'});
        if (!res.ok || res.headers.get('X-Memory-Version')!==key) throw new Error();
        const info=await res.json();
        if (seq!==this.seq || pid!==this.pid) return;
        this.scope={url,key,pid,editable:info.editable===true,progress:info.progress,base:info.original};
        this.revision=info.revision;
        this.history=info.entries;
        this.original=Object.fromEntries(this.fields.map(k=>[k,info.current[k] || '']));
        this.form={...this.original};
      } catch {
        if (seq===this.seq) this.conflict=true;
      }
    },
    async review(anchor=false) {
      if (this.dirty || !this.scope?.editable || this.saving || this.conflict) return;
      if (!window.confirm(anchor ? this.tr('Use the memory model to extract core traits from the original persona?', '调用记忆模型，从基础人设提取核心锚点？') : this.tr(
          'Use the memory model to review a sample of available private chat from the last 90 days? This uses your API budget. Accepted changes are saved to revision history.',
          '调用记忆模型，从近 90 天仍可用的单聊中抽样整理？会消耗 API 额度，修改会保存至历史版本。'))) return;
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
          data.status!=='completed'?this.tr('Review incomplete','整理未完成'):
          data.results?.[anchor?'anchor':this.kind]==='applied'?this.tr('Updated','已更新'):this.tr('No change','未变化');
      } catch {
        if (seq===this.seq) this.conflict=true;
      } finally {
        if (seq===this.seq) this.saving=false;
      }
    },
    async commit(version=null) {
      if (!this.scope || this.saving || this.conflict || this.pid!==this.scope.pid) return;
      const {url,key,pid}=this.scope, seq=this.seq;
      if (version!==null && !window.confirm(this.tr(
          'Restore the draft just before this revision? Unsaved changes will be lost.',
          '恢复为这次修改之前的内容？当前未保存的修改将丢失。'))) return;
      const body={expected_revision:this.revision};
      if (version!==null) body.version=version;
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
      } catch {
        if (seq===this.seq) this.conflict=true;
      } finally {
        if (seq===this.seq) this.saving=false;
      }
    }
  },
  template:`
    <slot v-if="legacy"></slot>
    <div v-else-if="pid" :data-cognition="kind" :class="portrait?'s-card':'cognition-editor'">
      <div v-if="portrait" class="s-card-title">{{tr('AI portrait of you','AI 对你的画像')}}</div>
      <p class="form-hint">{{tr('Managed by Memory V3. Automatic updates are configured under Memory.',
         '由记忆 V3 管理。自动更新开关在「记忆」设置中。')}}</p>
      <p v-if="conflict" role="alert">{{tr('Unable to verify this draft. Reload before editing.','当前版本无法核验，请重新加载后再编辑。')}}
        <button type="button" class="btn btn-secondary" @click="reload">{{tr('Reload','重新加载')}}</button>
      </p>
      <template v-if="scope">
        <p v-if="!scope.editable" class="form-hint">{{tr('Read only. Check Memory and the corresponding update setting.', '只读。请检查记忆总开关和对应的更新开关。')}}</p>
        <template v-if="!portrait && scope.progress">
          <p class="form-hint">
            {{tr('Evolution','人格演化')}} · {{scope.editable && original.base_prompt ? tr('Evolved draft','已演化') : tr('Using the original persona','沿用基础人设')}}
            · {{tr('Last review','上次审视')}} {{scope.progress.reviewed ? new Date(scope.progress.reviewed*1000).toLocaleString() : tr('Not yet','尚未审视')}}
          </p>
          <p class="form-hint" v-if="scope.progress.interval>0">
            {{tr('Next check at memory processing','记忆整理时检查进度')}} · {{scope.progress.turns}} / {{scope.progress.interval}} {{tr('turns','轮')}}
          </p>
          <details>
            <summary>{{tr('Original and active persona','基础与生效人设')}}</summary>
            <strong>{{tr('Original','基础')}}</strong>
            <p style="white-space:pre-wrap">{{scope.base}}</p>
            <strong>{{tr('Active','生效')}}</strong>
            <p style="white-space:pre-wrap">{{(scope.editable && original.base_prompt) || scope.base}}</p>
          </details>
        </template>
        <fieldset :disabled="!scope.editable" style="border:0;padding:0;min-width:0">
        <label v-for="field in fields" :key="field" style="display:block;margin:12px 0">
          <span class="form-hint">{{label(field)}}</span>
          <textarea class="form-input" style="width:100%;resize:vertical" :rows="field==='core_anchor'?3:6"
            :disabled="saving || conflict" v-model="form[field]"></textarea>
        </label>
        <button type="button" class="btn btn-secondary" :disabled="!dirty || saving || conflict" @click="commit()">
          {{tr('Save changes','保存修改')}}
        </button>
        <button type="button" class="btn btn-secondary" :disabled="dirty || saving || conflict" @click="review()">
          {{portrait?tr('Review from history','从历史重新整理'):tr('Review evolution','审视人格演化')}}
        </button>
        <button v-if="!portrait && !original.core_anchor" type="button" class="btn btn-secondary"
          :disabled="dirty || saving || conflict" @click="review(true)">
          {{tr('Extract core traits','提取核心锚点')}}
        </button>
        <p class="form-hint" v-if="history.length">#{{history[0].version}} · {{new Date(history[0].updated_at*1000).toLocaleString()}}</p>
        <span role="status" class="form-hint">{{note}}</span>
        <details v-if="history.length" style="margin-top:16px">
          <summary>{{tr('Revision history','变更历史')}} · {{history.length}}</summary>
          <details v-for="h in history" :key="h.version" style="margin:12px 0">
            <summary>#{{h.version}} · {{new Date(h.updated_at*1000).toLocaleString()}}</summary>
            <p v-if="h.status==='withdrawn'">{{tr('Source withdrawn','来源已撤回')}}</p>
            <template v-else>
              <p v-if="!portrait && h.triggered_by==='anchor'">{{tr('Core traits extracted','已提取核心锚点')}}</p>
              <p v-if="h.reason">{{historyReason(h.reason)}}</p>
              <div v-for="field in fields" :key="field" style="white-space:pre-wrap;overflow-wrap:anywhere">
                <strong>{{label(field)}}</strong>
                <div v-if="h[field+'_before'] && h[field+'_after'] && h[field+'_before']!==h[field+'_after']">
                  <del v-for="(line,i) in changedLines(h[field+'_after'],h[field+'_before'])" :key="'old'+i" style="display:block">{{line}}</del>
                  <ins v-for="(line,i) in changedLines(h[field+'_before'],h[field+'_after'])" :key="'new'+i" style="display:block;color:var(--accent)">{{line}}</ins>
                </div>
                <p>{{tr('Before','修改前')}} · {{h[field+'_before'] || '—'}}</p>
                <p>{{tr('After','修改后')}} · {{h[field+'_after'] || '—'}}</p>
              </div>
              <button type="button" class="btn btn-secondary" :disabled="saving || !h.can_rollback || conflict"
                @click="commit(h.version)">{{tr('Restore previous draft','恢复到修改前')}}</button>
            </template>
          </details>
        </details>
        </fieldset>
      </template>
    </div>`
};
