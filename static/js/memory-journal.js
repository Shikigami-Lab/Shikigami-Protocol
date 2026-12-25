// Memory content pages use the center's version-bound transport and cancellation signal.
(() => {
  const components = window.SK_COMPONENTS ??= {};
  const pane = {
    props:['center','locale'],
    computed:{ info(){ return this.center.result; } },
    methods:{
      t(zh,en){ return this.locale==='en' ? en : zh; },
      ask(message) {
        const c = this.center;
        return window.AppDialog.ask(this, message, () => [this.center, c.scope, c.controller, c.result,
          c.saving, c.busy, this.plan, this.overwrite, this.draft, JSON.stringify(this.selected)]);
      },
      async submit(work){
        const c=this.center;
        if(c.saving || c.busy || c.scope.signal.aborted) return;
        const signal=c.begin();
        c.saving=true;
        try{
          const reload=await work((path,body)=>c.request(path,signal,body));
          if(!c.current(signal)) return;
          if(reload){
            c.stats=null;
            c.saving=false;
            await c.load({...c.route,snapshot:null,offset:0},true);
          }
        }catch(e){ c.fail(e,signal); }
        finally{ if(c.current(signal)) c.busy=c.saving=false; }
      }
    }
  };
  const iso = d => [d.getFullYear(),d.getMonth()+1,d.getDate()].map(n=>String(n).padStart(2,'0')).join('-');
  components['memory-diary']={
    mixins:[pane],
    data(){
      const end=new Date(),start=new Date();
      end.setDate(end.getDate()-1);
      start.setDate(start.getDate()-7);
      return {start:iso(start),end:iso(end),plan:null,overwrite:false,progress:''};
    },
    methods:{
      budgetReason(row){
        switch(row.reason){
          case 'request_limit':return this.t('该日任务请求已用尽，需提高单任务上限','Entry request limit reached. Raise the task limit')+' ('+row.calls+'/'+row.limit+')';
          case 'daily_calls':return this.t('每日请求额度已用尽，请在额度恢复后重试','Daily request limit reached. Retry when available');
          case 'daily_cost':return this.t('每日金额不足或存在未结算费用','Daily budget exhausted or charges pending');
          case 'ledger_unavailable':return this.t('无法核对用量，请检查额度记录','Cannot verify usage. Check the ledger');
          default:return this.t('请检查剩余额度、计价和输出上限','Check remaining budget, pricing and output limits');
        }
      },
      async previewDays(){
        this.plan=null;this.progress='';this.overwrite=false;
        await this.submit(async post=>{
          this.plan=(await post('diary/preview',{start:this.start,end:this.end})).items;
        });
      },
      async generate(){
        const rows=this.plan.filter(row=>row.can_generate && (this.overwrite || row.status!=='completed'));
        if(!rows.length || !await this.ask(this.t('将调用记忆模型，可能产生费用。生成天数为 ','Model calls may incur costs. Days to generate · ')+rows.length+
          (rows.some(row=>row.status==='completed')?this.t('，将覆盖已有随记。',' including replacements.') : ''))) return;
        await this.submit(async post=>{
          let n=0;
          for(const row of rows){
            this.progress=row.date+' · '+(n+1)+' / '+rows.length;
            const outcome=await post('diary/generate',{date:row.date,revision:row.revision,overwrite:row.status==='completed'});
            if(outcome.status!=='completed'){
              let reason=row.date;
              if(outcome.status==='paused_budget'){
                this.plan=null;
                const {items}=await post('diary/preview',{start:row.date,end:rows[rows.length-1].date});
                const next=items.find(item=>item.can_generate && rows.some(r=>r.date===item.date));
                reason+=' · '+this.budgetReason(items[0]);
                if(items[0].reason==='request_limit' && next)
                  reason+=this.t(' · 可从以下日期继续 ',' · Continue from ')+next.date;
                else reason+=this.t(' · 恢复后从此日重新预览 ',' · Preview again after resolving the limit from ')+row.date;
              }
              this.center.notice={status:outcome.status,diaryMessage:reason,success:false};
              return true;
            }
            ++n;
          }
          this.center.notice={status:'completed',success:true};
          return true;
        });
      },
      async remove(day){
        if(!await this.ask(this.t('删除这篇随记并停止召回？聊天记录会保留。','Delete this diary entry and stop recalling it? Chat history stays intact.')+' '+day.date))return;
        await this.submit(async post=>{
          if(!day.revision)throw Error('stale');
          const result=await post('diary/delete',{date:day.date,revision:day.revision});
          if(result.status!=='deleted') throw Error('stale');
          this.center.notice={status:'completed',success:true};
          if(this.center.route.kind==='day')this.center.route={page:'days',kind:'days',path:'days'};
          return true;
        });
      },
    },
    template:`
    <section class="mv3-diary">
      <div>
        <form class="mv3-row" @submit.prevent="center.go('days','day','days/'+center.enc(center.date))">
          <input required class="form-input" type="date" v-model="center.date" :aria-label="t('日期','Date')">
          <button data-v3-action="date" type="submit">{{ t('查看当天','Open date') }}</button>
          <button v-if="center.route.kind==='day'" type="button" @click="center.go('days')">{{ t('所有日期','All dates') }}</button>
        </form>
      </div>
      <details class="mv3-tools">
        <summary>{{ t('写随记与每日统计','Write entries & daily activity') }}</summary>
        <form class="mv3-row" @submit.prevent="previewDays">
          <label>{{t('从','From')}} <input type="date" required v-model="start" :max="end" @input="plan=null"></label>
          <label>{{t('到','To')}} <input type="date" required v-model="end" :min="start" @input="plan=null"></label>
          <button data-v3-action="preview-days">{{t('预览','Preview')}}</button>
          <small>{{ t('最多 31 天。预览不调用模型。','Up to 31 days. Preview makes no model calls.') }}</small>
        </form>
        <template v-if="plan">
          <div class="mv3-line" v-for="row in plan" :key="row.date">
            <small v-if="row.reason">{{budgetReason(row)}}</small>
            <time>{{row.date}}</time><span>{{row.message_count}} {{t('条消息','messages')}}</span>
            <small>{{row.status==='missing'?t('暂无随记','No entry'):center.label(row.status)}}</small>
          </div>
          <div class="mv3-row">
            <label><input type="checkbox" v-model="overwrite"> {{ t('覆盖已有随记','Replace existing entries') }}</label>
            <button type="button" :disabled="!plan.some(r=>r.can_generate && (overwrite || r.status!=='completed'))" @click="generate">{{t('生成','Generate')}}</button>
            <span role="status">{{progress}}</span>
          </div>
        </template>
      </details>
      <article v-for="day in center.route.kind==='day'?[info]:info.items" :key="day.date">
        <h3>{{day.date}} <small>{{day.legacy?t('旧版随记','Imported diary'):center.label(day.status)}}</small>
          <button type="button" v-if="day.status==='completed' && day.revision" class="mv3-link" @click="remove(day)">{{t('删除','Delete')}}</button>
        </h3>
        <template v-if="day.status==='completed'">
          <p v-if="day.diary || !day.summary">{{day.diary || t('没有写入','No entry')}}</p>
          <details v-if="day.summary" :open="!day.diary"><summary>{{center.label('summary')}}</summary><p>{{day.summary}}</p></details>
          <memory-v3-sources :sources="day.sources" :locale="locale"></memory-v3-sources>
        </template>
      </article>
    </section>`
  };
  components['memory-review']={
    mixins:[pane],
    data:()=>({selected:[],draft:null}),
    computed:{
      review(){return this.center.route.kind==='audit'?this.info:this.draft;},
      choices(){return this.review?.items?.filter(row=>row.action==='archive') || [];}
    },
    methods:{
      async preview(){
        if(!await this.ask(this.t('将调用记忆模型生成预览，可能产生费用。此步骤不归档。','Generate a review with the memory model? Charges may apply. No changes yet.')))return;
        await this.submit(async post=>{
          const data=await post('maintenance/review',{request_id:crypto.randomUUID(),
            expected_revision:this.info.revision,...(this.selected.length?{fact_ids:this.selected}:{})});
          if(data.status!=='preview'){
            this.center.notice={status:data.status,success:data.status==='empty'};
            return;
          }
          this.draft=data;
          this.selected=this.choices.map(r=>r.id);
        });
      },
      async commit(){
        if(!this.selected.length || !await this.ask(this.t('归档已选记忆？','Archive the selected memories?'))) return;
        await this.submit(async post=>{
          const data=await post('maintenance/apply',{request_id:crypto.randomUUID(),
            expected_revision:this.draft.revision,review_id:this.draft.review_id,fact_ids:this.selected});
          this.center.notice={status:data.status,success:data.status==='applied'};
          return true;
        });
      }
    },
    template:`
    <section class="mv3-review-list">
      <template v-if="review">
        <div class="mv3-row">
          <strong>{{t('审阅结果','Review results')}} · {{center.label(review.status)}}</strong>
          <template v-if="draft">
            <button @click="draft=null;selected=[]">{{t('取消','Cancel')}}</button>
            <button :disabled="!selected.length" @click="commit">{{t('归档所选','Archive selected')}} · {{selected.length}}</button>
          </template>
        </div>
        <article v-for="entry in review.summaries" :key="entry.id">
          <strong>{{ t('本次归纳','Summary') }} · {{entry.topic}}</strong>
          <p>{{entry.content}}</p>
        </article>
        <article v-for="row in review.items" :key="row.id">
          <label><input v-if="draft && row.action==='archive'" type="checkbox" v-model="selected" :value="row.id">
            {{row.content}}</label>
          <p><small v-if="row.applied_action">
            {{row.applied_action==='archive'?t('已归档','Archived'):
              row.applied_action==='consolidate'?t('已归纳，明细退出日常召回','Summarized and removed from routine recall'):
              row.applied_action==='merge'?t('已合并记录','Records merged'):
              row.applied_action==='keep'?t('已保留','Kept'):center.label(row.applied_action)}}
            <span v-if="row.outcome==='not_selected'"> · {{t('未选中归档','Not selected for archiving')}}</span>
            <span v-else-if="row.outcome==='blocked'"> · {{t('未满足变更条件','Change requirements not met')}}</span>
          </small><small v-else>{{row.action==='archive'?t('归档','Archive'):t('保留','Keep')}}<span v-if="row.reason"> · {{center.reviewReason(row.reason)}}</span></small></p>
        </article>
      </template>
      <template v-else-if="center.route.kind==='old'">
        <div class="mv3-row">
          <strong>{{t('活跃记忆','Active')}} · {{info.active}} / {{info.active_limit}}</strong>
          <small>{{info.enabled?t('自动审阅间隔（天）','Review interval (days)')+' · '+info.interval_days:t('自动审阅已关闭','Automatic review off')}}</small>
          <small>{{t('每轮最多','Batch size')}} {{info.batch_size}}</small>
          <button data-v3-action="batch-review" :disabled="!info.total" @click="preview">
            {{selected.length?t('预览所选','Review selected')+' · '+selected.length:t('批量预览','Preview batch')}}</button>
        </div>
        <p>{{t('从最早的记忆开始。可勾选本页条目，留空则由系统选择下一批。','Oldest first. Select records on this page or leave blank for the next batch.')}}</p>
        <article v-for="row in info.items" :key="row.id">
          <label><input type="checkbox" v-model="selected" :value="row.id" :disabled="selected.length>=info.batch_size && !selected.includes(row.id)"> {{row.content}}</label>
          <small v-if="row.reviewed"> · {{t('已审阅','Reviewed')}}</small>
        </article>
      </template>
      <template v-else>
        <div class="mv3-line" v-for="row in info.items" :key="row.review_id">
          <time>{{row.day}}</time><span>{{row.automatic?t('自动','Auto'):t('手动','Manual')}} · {{center.label(row.status)}}</span>
          <span>{{t('已归档','Archived')}} {{row.changed_ids?.length || 0}} / {{row.count}}</span>
          <button @click="center.drill('audit','maintenance/history/'+center.enc(row.review_id),row)">{{t('查看','View')}}</button>
          <button v-if="row.changed_ids?.length" @click="center.go('jobs','job','jobs/'+center.enc(row.job_id))">{{t('查看与撤销','Details & undo')}}</button>
        </div>
      </template>
    </section>`
  };
})();
