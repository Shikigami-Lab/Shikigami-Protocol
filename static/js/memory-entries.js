/* List queries and mutation lifetimes belong to memory-v3-center. */
window.MemoryEntries = {
  props: ['center', 'locale'],
  data: () => ({ advanced:false, q:'', state:'all', filters:{} }),
  computed: {
    kind() { return this.center.route.kind; },
    vectors() { return this.kind === 'vectors'; },
    edit() { return this.center.edit; },
    locked() { return this.center.busy || this.center.saving || !!this.center.confirmation; },
    categories() {
      return this.center.result?.categories || [];
    },
    sorts() {
      const t = this.t;
      return this.vectors
        ? {kind:t('类型','Type'),id:'ID',content:t('内容','Content'),dimension:t('维度','Dimension')}
        : {date:t('事件日期','Event date'),updated_at:t('更新时间','Updated'),weight:t('权重','Weight'),
          category:t('旧分类','Legacy category'),emotional:t('情感','Emotion'),experience:t('经历','Experience')};
    },
  },
  watch: {
    'center.route': { immediate:true, handler(route) {
      this.advanced = ['pinned','consolidated'].includes(route.state) || ['category','date_from','date_to','min_weight','max_weight'].some(k=>route.filters?.[k]!=null);
      this.q = route.q ?? route.filters?.q ?? '';
      this.state = route.state ?? route.filters?.state ?? 'all';
      this.filters = {...(route.kind === 'vectors' ? {kind:'all',sort:'kind',order:'asc'}
        : {topic:'',category:'',sort:'date',order:'desc'}), ...route.filters};
    }},
  },
  methods: {
    t(zh,en) { return this.locale === 'en' ? en : zh; },
    topicLabel(key) {
      if (!this.center.result.topics?.some(t=>t.from_category && t.name===key)) return key;
      const name=this.category(key);
      return name===key ? key.replaceAll('_',' ') : name;
    },
    category(key) {
      return new Map([['achievement',this.t('成就','Achievements')],['address',this.t('称呼','Forms of address')],
        ['fitness',this.t('健身','Fitness')],['daily_life',this.t('日常生活','Daily life')],
        ['communication_preference',this.t('沟通偏好','Communication preferences')],['future_plan',this.t('未来计划','Future plans')],
        ['creative_project',this.t('创作项目','Creative projects')],['game_project',this.t('游戏项目','Game projects')],
        ['life_goal',this.t('人生目标','Life goals')],['gift_intent',this.t('礼物计划','Gift ideas')],
        ['attraction',this.t('吸引力','Attraction')],['intimacy_preference',this.t('亲密偏好','Intimacy preferences')],
        ['project',this.t('项目','Project')],['hobby',this.t('兴趣','Hobby')],['education',this.t('学习','Education')],['family',this.t('家庭','Family')],['health',this.t('健康','Health')],['career',this.t('工作','Career')],['finance',this.t('财务','Finance')],['ai_insight',this.t('观察','Insight')],['habit',this.t('习惯','Habit')],['preference',this.t('偏好','Preference')],
        ['taboo',this.t('禁忌','Taboo')],['relationship',this.t('关系','Relationship')],
        ['milestone',this.t('里程碑','Milestone')],['other',this.t('其他','Other')]]).get(key) || key;
    },
    async search() {
      const c = this.center;
      if (this.locked || (c.edit && !await c.discard())) return;
      const filters = Object.fromEntries(Object.entries(this.filters)
        .filter(([,v]) => v !== '' && v !== false && v != null));
      const route = {...c.route,filters,q:this.q.trim(),offset:0,snapshot:null};
      if (this.kind === 'facts') route.state = this.state;
      if (this.kind === 'timeline') Object.assign(filters,{q:route.q,state:this.state});
      return c.load(route);
    },
    path(item) { return 'facts/'+encodeURIComponent(item.id)+'/'; },
    begin(item) {
      this.center.edit = item ? {id:item.id,revision:item.revision,content:item.content,original:item.content,
          topicRevision:item.topic_revision,primary:item.topics?.[0]||'',related:item.topics?.slice(1)||[],
          editingTopics:false,active:item.state==='active'}
        : {revision:this.center.result.revision,content:'',topic:'',weight:1,kind:'stable'};
      this.$nextTick(() => this.$refs.content?.focus());
    },
    save() {
      const {id,revision,content,original,...fields} = this.edit;
      if (id != null && fields.editingTopics) {
        if (this.locked || !fields.primary.trim() || !fields.active) return;
        return this.center.write(this.path({id})+'membership',revision,{
          topic_revision:fields.topicRevision,primary:fields.primary.trim(),related:fields.related.filter(Boolean)});
      }
      if (this.locked || !content.trim() || content.trim() === original) return;
      if (id != null) return this.center.write(this.path({id})+'correct',revision,{content:content.trim()});
      if (!fields.topic?.trim()) delete fields.topic;
      if (!fields.event_date) delete fields.event_date;
      if (!fields.emotional_note?.trim()) delete fields.emotional_note;
      return this.center.write('facts',revision,{...fields,content:content.trim()});
    },
    preview(item,action) {
      return this.center.preview(action,this.path(item)+action,item.revision);
    },
    restore(item) {
      const subject = this.center.route.subject;
      return this.center.preview('restoreVersion',this.path(subject)+'restore',subject.revision,{index:item.index});
    },
  },
  template:`
  <section v-if="center.result" class="mv3-entries">
    <form v-if="kind!=='versions'" @submit.prevent="search">
      <fieldset :disabled="locked" class="me-tools">
        <input type="search" maxlength="256" v-model="q" class="form-input" :placeholder="t('搜索','Search')" :aria-label="t('搜索','Search')">
        <select v-if="vectors" v-model="filters.kind" :aria-label="t('类型','Type')">
          <option value="all">{{t('全部类型','All types')}}</option>
          <option value="fact">{{t('事实','Fact')}}</option><option value="topic">{{t('主题','Topic')}}</option>
          <option value="summary">{{t('摘要','Summary')}}</option>
        </select>
        <template v-else>
          <select v-if="kind!=='facts' || !center.result.inventory" v-model="state" :aria-label="t('状态','State')">
            <option v-for="key in ['all','active','archived','expired','consolidated','pinned']" :value="key">{{center.label(key)}}</option>
          </select>
          <select v-if="kind==='facts'" v-model="filters.topic" @change="search" :aria-label="t('主题','Topic')" class="me-topic">
            <option value="">{{t('全部主题','All topics')}}</option>
            <option value="unassigned">{{t('未归入主题','Unassigned')}}</option>
            <option v-for="tag in center.result.topics" :key="tag.id" :value="tag.id" :title="tag.name">{{topicLabel(tag.name)}}</option>
          </select>
        </template>
        <select v-model="filters.sort" :aria-label="t('排序依据','Sort by')">
          <option v-for="(name,key) in sorts" :value="key">{{name}}</option>
        </select>
        <select v-model="filters.order" :aria-label="t('顺序','Order')">
          <option value="desc">{{t('降序','Descending')}}</option><option value="asc">{{t('升序','Ascending')}}</option>
        </select>
        <template v-if="!vectors">
          <label><input type="checkbox" v-model="filters.emotional"> {{t('含情感','With emotion')}}</label>
          <label><input type="checkbox" v-model="filters.experience"> {{t('经历','Experiences')}}</label>
          <button type="button" class="mv3-link" :aria-expanded="advanced" @click="advanced=!advanced">{{t('更多筛选','More filters')}} {{advanced?'−':'+'}}</button>
          <div class="me-extra" v-if="advanced">
          <select v-if="kind==='facts' && center.result.inventory" v-model="state" :aria-label="t('状态','State')">
            <option v-for="key in ['all','active','archived','expired','consolidated','pinned']" :value="key">{{center.label(key)}}</option>
          </select>
          <label>{{t('旧分类','Legacy category')}}
            <select v-model="filters.category">
              <option value="">{{t('不限','Any')}}</option>
              <option v-for="key in categories" :value="key">{{category(key)}}</option>
            </select>
          </label>
          <label>{{t('从','From')}} <input type="date" v-model="filters.date_from" :max="filters.date_to"></label>
          <label>{{t('至','To')}} <input type="date" v-model="filters.date_to" :min="filters.date_from"></label>
          <label>{{t('最低权重','Min weight')}} <input type="number" step="any" v-model="filters.min_weight" :max="filters.max_weight"></label>
          <label>{{t('最高权重','Max weight')}} <input type="number" step="any" v-model="filters.max_weight" :min="filters.min_weight"></label>
          </div>
        </template>
        <button type="submit" data-v3-action="search"><app-icon name="search" :size="14"/> {{t('搜索','Search')}}</button>
        <button type="button" v-if="kind==='facts'" data-v3-action="add" :disabled="!!edit || !center.result.revision" @click="begin()">
          <app-icon name="plus" :size="14"/> {{t('添加事实','Add fact')}}</button>
        <template v-if="vectors">
          <button type="button" data-v3-action="rebuild" @click="center.go('advanced')">{{t('前往重建索引','Index rebuild settings')}}</button>
          <button type="button" data-v3-action="prune" :disabled="!center.result.obsolete || !center.result.revision"
            @click="center.preview('prune','vectors/prune',center.result.revision)">{{t('清理失效索引','Prune obsolete vectors')}} ({{center.result.obsolete ?? '—'}})</button>
        </template>
      </fieldset>
    </form>
    <form v-if="edit" @submit.prevent="save">
      <fieldset class="me-tools" :disabled="locked">
        <label v-if="edit.active && edit.topicRevision">
          <input type="checkbox" v-model="edit.editingTopics" :disabled="edit.content!==edit.original">
          {{ t('单独调整主题','Edit topics separately') }}
        </label>
        <template v-if="edit.editingTopics">
          <div class="me-text"><strong>{{ edit.original }}</strong></div>
          <p>{{ t('手动归类会保留，可在维护页撤销最近一次调整。','Manual choices are preserved. Undo the latest change in Maintenance.') }}</p>
          <label>{{t('主主题','Primary topic')}} <input list="me-topics" required maxlength="256" v-model.trim="edit.primary"></label>
          <label v-for="(_,i) in edit.related" :key="i">{{t('关联主题','Related topic')}}
            <input list="me-topics" maxlength="256" v-model.trim="edit.related[i]">
            <button type="button" @click="edit.related.splice(i,1)">{{t('移除','Remove')}}</button>
          </label>
          <button type="button" @click="edit.related.push('')">{{t('添加关联','Add related topic')}}</button>
        </template>
        <textarea v-else required maxlength="8000" rows="3" ref="content" v-model="edit.content" :aria-label="t('事实正文','Fact text')"></textarea>
        <datalist v-if="edit.editingTopics" id="me-topics"><option v-for="tag in center.result.topics" :key="tag.id" :value="tag.name"></option></datalist>
        <template v-if="edit.id==null">
          <label>{{t('主题','Topic')}} <input list="me-topics" maxlength="256" v-model.trim="edit.topic" :placeholder="t('选择或输入主题','Select or enter a topic')"></label>
          <datalist id="me-topics"><option v-for="tag in center.result.topics" :key="tag.id" :value="tag.name">{{topicLabel(tag.name)}}</option></datalist>
          <label>{{t('权重','Weight')}} <input type="number" required min="0" max="1" step="any" v-model.number="edit.weight"></label>
          <select v-model="edit.kind" :aria-label="t('事实类型','Fact type')">
            <option value="stable">{{t('稳定事实','Stable')}}</option><option value="experience">{{t('经历','Experience')}}</option>
          </select>
          <label>{{t('事件日期','Event date')}} <input type="date" v-model="edit.event_date"></label>
          <label>{{t('情感备注','Emotion note')}} <input v-model="edit.emotional_note"></label>
        </template>
        <button type="submit" data-v3-action="save" :disabled="edit.editingTopics ? !edit.primary.trim() : !edit.content.trim() || edit.content.trim()===edit.original">{{t('保存','Save')}}</button>
        <button type="button" data-v3-action="cancel" @click="center.edit=null">{{t('取消','Cancel')}}</button>
      </fieldset>
    </form>
    <p class="form-hint" v-if="kind==='facts'">
      {{t('匹配','Matches')}} {{center.result.total}}
      <span v-if="center.result.restricted"> · {{t('其中','Includes')}} {{center.result.restricted}} {{t('条来源失效，仅显示状态','restricted records with hidden content')}}</span>
    </p>
    <div v-for="(item,i) in center.result.items" :key="vectors?item.kind+':'+item.id:item.id ?? item.index ?? ('restricted-'+i)" class="mem-fact-row">
      <div class="me-text">
        <small v-if="vectors">{{ center.label(item.kind) }} · {{item.id}} · {{t('维度','Dimension')}} {{item.dimension}}</small>
        <div v-else class="me-meta">
          <span v-for="topic in item.topics" class="mem-cat-badge" :key="topic" :title="topic">{{topicLabel(topic)}}</span>
          <span v-if="!item.restricted && item.topics && !item.topics.length">{{t('未归入主题','Unassigned')}}</span>
          <span v-if="item.weight!=null" class="mem-weight-badge">{{t('权重','Weight')}} {{item.weight}}</span>
          <time>{{item.date || item.occurred_from || (item.updated_at?new Date(item.updated_at*1000).toLocaleDateString():'')}}</time>
          <span>{{kind==='versions'?'#'+item.index:center.label(item.state)}} {{item.subject==='user'?t('用户','User'):item.subject==='assistant'?t('角色','Character'):center.label(item.subject)}}</span>
          <span v-if="item.pinned">{{center.label('pinned')}}</span>
          <span v-if="item.kind==='experience'">{{t('经历','Experience')}}</span>
          <span v-if="item.emotional_note" class="mem-emotional-badge">{{item.emotional_note}}</span>
        </div>
        <div v-if="item.restricted" class="form-hint">{{t('来源已失效，正文不可用','Source unavailable. Content hidden.')}}</div>
        <div v-else class="mem-fact-content">{{item.content}}</div>
        <template v-if="!vectors">
          <small v-if="item.read_only && !item.restricted">{{t('历史记录 · 只读，不参与召回','Read-only history · excluded from recall')}}<span v-if="item.reason && item.reason!==item.state"> · {{center.label(item.reason)}}</span></small>
          <small v-if="!item.read_only && item.legacy_uncited">{{t('旧版记忆 · 未附原话','Legacy memory · No transcript')}}</small>
          <small v-if="item.related_ids?.length">{{t('关联','Related')}} · {{center.relatedText(item.related_ids)}}</small>
          <small v-if="!item.read_only && item.reason && !['eligible','pinned',item.state].includes(item.reason)">{{t('当前召回依据','Recall eligibility')}} · {{center.label(item.reason)}}</small>
          <memory-v3-sources :sources="item.sources" :locale="locale"/>
        </template>
      </div>
      <button v-if="kind==='versions'" type="button" data-v3-action="restore-version" :disabled="locked" @click="restore(item)">{{center.label('restoreVersion')}}</button>
      <fieldset v-else-if="!vectors && !item.read_only" :disabled="locked || !!edit || !item.revision" class="me-actions">
        <button v-if="!item.legacy_uncited || item.state==='active'" type="button" data-v3-action="pin" :aria-pressed="!!item.pinned" :title="center.label(item.pinned?'unpin':'pin')" :aria-label="center.label(item.pinned?'unpin':'pin')"
          @click="center.write(path(item)+'pin',item.revision,{pinned:!item.pinned})"><app-icon name="pin" :size="15"/></button>
        <button v-if="!item.legacy_uncited || item.state==='active'" type="button" data-v3-action="correct" :title="center.label('correct')" :aria-label="center.label('correct')" @click="begin(item)"><app-icon name="pencil" :size="15"/></button>
        <button type="button" data-v3-action="versions" :title="center.label('versions')" :aria-label="center.label('versions')"
          @click="center.drill('versions',path(item)+'versions',item)"><app-icon name="rotate-ccw" :size="15"/></button>
        <button v-if="item.state==='archived'" type="button" data-v3-action="unarchive" @click="preview(item,'unarchive')">{{t('恢复','Unarchive')}}</button>
        <button v-else type="button" data-v3-action="archive" :title="center.label('archive')" :aria-label="center.label('archive')" @click="preview(item,'archive')"><app-icon name="archive" :size="15"/></button>
        <button type="button" data-v3-action="delete" :title="t('删除','Delete')" :aria-label="t('删除','Delete')" @click="preview(item,'delete')"><app-icon name="x" :size="15"/></button>
      </fieldset>
    </div>
  </section>`,
};
