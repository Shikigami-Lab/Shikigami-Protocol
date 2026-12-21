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
      return [...new Set(['habit','preference','taboo','relationship','milestone','other',
        ...(this.center.result?.categories || []), this.filters.category].filter(Boolean))];
    },
    sorts() {
      const t = this.t;
      return this.vectors
        ? {kind:t('类型','Type'),id:'ID',content:t('内容','Content'),dimension:t('维度','Dimension')}
        : {date:t('事件日期','Event date'),updated_at:t('更新时间','Updated'),weight:t('权重','Weight'),
          category:t('分类','Category'),emotional:t('情感','Emotion'),experience:t('经历','Experience')};
    },
  },
  watch: {
    'center.route': { immediate:true, handler(route) {
      this.advanced = ['date_from','date_to','min_weight','max_weight'].some(k=>route.filters?.[k]!=null);
      this.q = route.q ?? route.filters?.q ?? '';
      this.state = route.state ?? route.filters?.state ?? 'all';
      this.filters = {...(route.kind === 'vectors' ? {kind:'all',sort:'kind',order:'asc'}
        : {category:'',sort:'date',order:'desc'}), ...route.filters};
    }},
  },
  methods: {
    t(zh,en) { return this.locale === 'en' ? en : zh; },
    category(key) {
      return new Map([['project',this.t('项目','Project')],['hobby',this.t('兴趣','Hobby')],['education',this.t('学习','Education')],['family',this.t('家庭','Family')],['health',this.t('健康','Health')],['career',this.t('工作','Career')],['finance',this.t('财务','Finance')],['ai_insight',this.t('观察','Insight')],['habit',this.t('习惯','Habit')],['preference',this.t('偏好','Preference')],
        ['taboo',this.t('禁忌','Taboo')],['relationship',this.t('关系','Relationship')],
        ['milestone',this.t('里程碑','Milestone')],['other',this.t('其他','Other')]]).get(key) || key;
    },
    search() {
      const c = this.center;
      if (this.locked || !c.discard()) return;
      const filters = Object.fromEntries(Object.entries(this.filters)
        .filter(([,v]) => v !== '' && v !== false && v != null));
      const route = {...c.route,filters,q:this.q.trim(),offset:0,snapshot:null};
      if (this.kind === 'facts') route.state = this.state;
      if (this.kind === 'timeline') Object.assign(filters,{q:route.q,state:this.state});
      return c.load(route);
    },
    path(item) { return 'facts/'+encodeURIComponent(item.id)+'/'; },
    begin(item) {
      this.center.edit = item ? {id:item.id,revision:item.revision,content:item.content,original:item.content}
        : {revision:this.center.result.revision,content:'',category:'other',weight:1,kind:'stable'};
      this.$nextTick(() => this.$refs.content?.focus());
    },
    save() {
      const {id,revision,content,original,...fields} = this.edit;
      if (this.locked || !content.trim() || content.trim() === original) return;
      if (id != null) return this.center.write(this.path({id})+'correct',revision,{content:content.trim()});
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
          <select v-model="state" :aria-label="t('状态','State')">
            <option v-for="key in ['all','active','consolidated','archived','pinned']" :value="key">{{center.label(key)}}</option>
          </select>
          <select v-model="filters.category" :aria-label="t('分类','Category')">
            <option value="">{{t('全部分类','All categories')}}</option>
            <option v-for="key in categories" :value="key">{{category(key)}}</option>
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
          <button type="button" class="mv3-link" :aria-expanded="advanced" @click="advanced=!advanced">{{t('日期与权重','Dates & weight')}} {{advanced?'−':'+'}}</button>
          <div class="me-extra" v-if="advanced">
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
        <textarea required maxlength="8000" rows="3" ref="content" v-model="edit.content" :aria-label="t('事实正文','Fact text')"></textarea>
        <template v-if="edit.id==null">
          <select v-model="edit.category" :aria-label="t('新增分类','New category')">
            <option v-for="key in categories" :value="key">{{category(key)}}</option>
          </select>
          <label>{{t('权重','Weight')}} <input type="number" required min="0" max="1" step="any" v-model.number="edit.weight"></label>
          <select v-model="edit.kind" :aria-label="t('事实类型','Fact type')">
            <option value="stable">{{t('稳定事实','Stable')}}</option><option value="experience">{{t('经历','Experience')}}</option>
          </select>
          <label>{{t('事件日期','Event date')}} <input type="date" v-model="edit.event_date"></label>
          <label>{{t('情感备注','Emotion note')}} <input v-model="edit.emotional_note"></label>
        </template>
        <button type="submit" data-v3-action="save" :disabled="!edit.content.trim() || edit.content.trim()===edit.original">{{t('保存','Save')}}</button>
        <button type="button" data-v3-action="cancel" @click="center.edit=null">{{t('取消','Cancel')}}</button>
      </fieldset>
    </form>
    <div v-for="item in center.result.items" :key="vectors?item.kind+':'+item.id:item.id ?? item.index" class="mem-fact-row">
      <div class="me-text">
        <small v-if="vectors">{{ item.kind }} · {{item.id}} · {{t('维度','Dimension')}} {{item.dimension}}</small>
        <div v-else class="me-meta">
          <span v-if="item.category" class="mem-cat-badge">{{category(item.category)}}</span>
          <span v-if="item.weight!=null" class="mem-weight-badge">{{t('权重','Weight')}} {{item.weight}}</span>
          <time>{{item.date || item.occurred_from || (item.updated_at?new Date(item.updated_at*1000).toLocaleDateString():'')}}</time>
          <span>{{kind==='versions'?'#'+item.index:center.label(item.state)}} {{item.subject==='user'?t('用户','User'):item.subject==='assistant'?t('角色','Character'):item.subject}}</span>
          <span v-if="item.pinned">{{center.label('pinned')}}</span>
          <span v-if="item.kind==='experience'">{{t('经历','Experience')}}</span>
          <span v-if="item.emotional_note" class="mem-emotional-badge">{{item.emotional_note}}</span>
        </div>
        <div class="mem-fact-content">{{item.content}}</div>
        <template v-if="!vectors">
          <small v-if="item.legacy_uncited">{{t('旧版记忆 · 未附原话','Legacy memory · No transcript')}}</small>
          <small v-if="item.related_ids?.length">{{t('关联','Related')}} · {{center.relatedText(item.related_ids)}}</small>
          <small v-if="item.reason && !['eligible','pinned',item.state].includes(item.reason)">{{t('当前召回依据','Recall eligibility')}} · {{center.label(item.reason)}}</small>
          <memory-v3-sources :sources="item.sources" :locale="locale"/>
        </template>
      </div>
      <button v-if="kind==='versions'" type="button" data-v3-action="restore-version" :disabled="locked" @click="restore(item)">{{center.label('restoreVersion')}}</button>
      <fieldset v-else-if="!vectors" :disabled="locked || !!edit || !item.revision" class="me-actions">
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
