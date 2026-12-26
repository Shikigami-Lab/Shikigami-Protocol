window.MemoryHistory = {
  props: {center: {type:Object, required:true}, locale:String, mode:String},
  data() {
    const {q='',from='',until=''}=this.center.route;
    return {resetting:false,query:q,from,until,inventory:null,invalid:false,loading:false,failed:false};
  },
  computed: { resetSteps(){return this.center.notice?.resetSteps ?? null;} },
  mounted() {
    if (this.mode==='cleanup') this.refresh();
  },
  methods: {
    tr(zh,en) { return this.locale==='en'?en:zh; },
    async refresh() {
      const c=this.center, signal=c.controller.signal;
      this.failed=false;
      this.loading=true;
      try {
        const data=await c.request('history/cleanup',signal);
        if (c.current(signal)) this.inventory=data;
      } catch(e) {
        if (c.current(signal)) this.failed=true;
      } finally { this.loading=false; }
    },
    search() {
      const c=this.center, {from,until}=this;
      this.invalid=!!(from && until && Date.parse(from)>=Date.parse(until));
      if (this.invalid || c.saving || c.busy) return;
      return c.load({...c.route,q:this.query.trim(),from,until,offset:0,snapshot:null});
    },
    title(action) {
      return {
        clear:this.tr('清空全部单聊记录','Clear all direct messages'),
        facts:this.tr('将可恢复的自动事实移入恢复区','Move eligible automatic facts to Recovery'),
        days:this.tr('清空已完成的 V3 日摘要和日记','Clear completed V3 summaries and diaries'),
        vectors:this.tr('清空当前 V3 向量索引','Clear the current V3 vector index'),
        delete:this.tr('删除这条消息','Delete this message'),
        reset:this.center.result?.compact?this.tr('压缩并重置上下文','Compress and reset context'):
          this.tr('重置上下文（压缩已关闭）','Reset context (compression off)')
      }[action];
    },
    warning(action) {
      if (action==='facts') return this.tr('保留手动、置顶、受保护及缺少证据的事实。来源仍有效时可逐条恢复。',
        'Manual, pinned, protected and uncited facts stay. Restore individually while sources remain valid.');
      if (action==='days') return this.tr('无法撤销。跳过有草稿的日期，保留用量记录。回退后同日旧摘要也会隐藏。',
        'Permanent. Dates with drafts are skipped. Usage records stay. Rollback hides legacy summaries for cleared dates.');
      if (action==='vectors') return this.tr('保留事实和主题。后续可能重新生成，远程重建可能收费。',
        'Facts and topics stay. Indexing can resume later. Remote rebuilding may cost money.');
      if (action==='reset') return this.tr('将重置当前角色的全部对话上下文，聊天原文会保留。搜索筛选不会改变重置范围。',
        'Reset the entire current context for this character. Messages are kept. Search filters do not limit the reset.')
        + (this.center.result?.compact ? this.tr('\n\n压缩可能产生模型调用费用。','\n\nCompression may incur model charges.') : '');
      return this.tr('永久删除单聊原文。已形成的记忆和随记仍可被引用。如需一并遗忘，请另行删除相应记忆。群聊不受影响。',
        'Direct messages will be deleted permanently. Saved memories and diaries remain available until removed separately. Group chats stay.');
    },
    async change(action,id) {
      const c=this.center, cleanup=this.mode==='cleanup';
      const page=cleanup?this.inventory:c.result;
      if (c.busy || c.saving || c.scope.signal.aborted || !page) return;
      const count=cleanup?' · '+page[action]:'';
      const signalBefore = c.controller?.signal;
      const revision = action==='clear' ? page.chat_revision : page.revision;
      if (action!=='reset' && !await window.AppDialog.ask(this, this.warning(action),
        () => [this.center, this.mode, c.controller, c.scope, c.result, this.inventory, c.busy, c.saving,
          page.chat_revision, page.revision, page.compact], {
            title:this.title(action)+count, danger:action!=='reset',
            action:action==='reset' ? (page.compact ? this.tr('压缩并重置','Compress and reset') : this.tr('重置','Reset'))
              : action==='delete' ? this.tr('删除','Delete') : action==='facts' ? this.tr('移入恢复区','Move to Recovery') : this.tr('清空','Clear')
          })) return;
      if (c.scope.signal.aborted || signalBefore?.aborted || c.saving || c.busy ||
          page !== (cleanup ? this.inventory : c.result)) return;
      const body={action,expected_revision:revision};
      if (action==='delete') body.message_id=id;
      const signal=c.begin();
      this.resetting=action==='reset';
      c.saving=true;
      c.notice=null;
      try {
        const result=await c.request('history',signal,body);
        if (!c.current(signal)) return;
        const resetSteps=action==='reset' && result?.compacted ? result.steps : null;
        if (action==='clear' || action==='delete') {
          const root=this.$root, pid=c.scope.version?.profile_id;
          if (root && pid && root.currentSessionId===pid && !root.currentGroupId) {
            if (action==='delete') root._applyMessageDeleted?.(id,pid);
            else {
              root.clearAgentTaskSearch?.();
              void root.loadHistory?.(pid);
            }
          }
        }
        c.stats=null;
        c.notice={status:'completed',success:true,resetSteps};
        c.saving=false;
        return c.load({...c.route,offset:0,snapshot:null},true);
      } catch(e) {
        if (c.current(signal)) c.fail(e,signal);
      } finally {
        this.resetting=false;
        if (c.current(signal)) c.busy=c.saving=false;
      }
    }
  },
  template:`
  <section v-if="mode==='history'">
    <form class="mv3-row" @submit.prevent="search">
      <input class="form-input" type="search" maxlength="500" v-model="query"
        :aria-label="tr('搜索原文','Search messages')" :placeholder="tr('搜索原文','Search messages')">
      <label>{{ tr('从','From') }} <input class="form-input" type="datetime-local" v-model="from"></label>
      <label>{{ tr('到（不含）','Until (exclusive)') }} <input class="form-input" type="datetime-local" v-model="until"></label>
      <button type="submit" :disabled="center.busy">{{ tr('搜索','Search') }}</button>
      <button type="button" :disabled="center.busy" @click="query=from=until='';search()">{{ tr('全部','Show all') }}</button>
    </form>
    <p role="alert" v-if="invalid">{{ tr('结束时间须晚于开始时间。','End must follow start.') }}</p>
    <div class="mv3-row">
      <button type="button" :disabled="center.busy || !center.result.has_history" @click="change('reset')">{{ resetting ? tr('正在重置…','Resetting…') : title('reset') }}</button>
      <small v-if="center.result.context_since_ts">{{ tr('上次重置','Last reset') }} · {{ center.when(center.result.context_since_ts) }}</small>
    </div>
    <small class="form-hint">{{warning('reset')}}</small>
    <article v-if="center.result.rolling_summary || resetSteps!==null" aria-live="polite">
      <strong v-if="resetSteps!==null">{{ tr('上下文已重置','Context reset') }} · {{resetSteps
        ? tr('已完成压缩，处理批次','Compression complete, batches')+' '+resetSteps
        : center.result.rolling_summary ? tr('已由现有摘要覆盖','Existing summary reused') : tr('没有待压缩的消息','No messages to compress')}}</strong>
      <details v-if="center.result.rolling_summary" :open="resetSteps!==null">
        <summary>{{tr('当前滚动摘要','Current rolling summary')}} · {{center.result.rolling_summary.length}} {{tr('字','characters')}}</summary>
        <p style="white-space:pre-wrap;overflow-wrap:anywhere">{{center.result.rolling_summary}}</p>
      </details>
    </article>
    <article v-for="row in center.result.items" :key="row.id">
      <div class="mv3-row">
        <small>{{ center.when(row.timestamp) }} · {{ center.label(row.role) }}</small>
        <button type="button" :disabled="center.busy" @click="change('delete',row.id)">{{ title('delete') }}</button>
      </div>
      <p style="white-space:pre-wrap;overflow-wrap:anywhere">{{ row.content }}</p>
    </article>
  </section>
  <section v-else-if="mode==='cleanup'">
    <h3>{{ tr('清理数据','Clean up data') }}</h3>
    <p v-if="failed" role="alert">{{ tr('读取失败，请刷新后重试。','Could not load. Refresh and retry.') }}</p>
    <button v-if="!inventory" type="button" :disabled="loading || center.busy" @click="refresh">{{ tr('读取数量','Load counts') }}</button>
    <template v-else>
      <article v-for="action in ['clear','facts','vectors','days']" :key="action">
        <button type="button" :disabled="center.busy || !inventory[action]" @click="change(action)">
          {{ title(action) }} · {{ inventory[action] }}
        </button>
        <p>{{ warning(action) }}</p>
      </article>
    </template>
  </section>`
};
