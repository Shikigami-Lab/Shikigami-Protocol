// Only mounted inside the current single-chat workspace. No model calls.
window.SK_COMPONENTS['growth-panel'] = {
  props: ['profile','locale'],
  emits: ['artifact','changed'],
  data: () => ({result:null, error:false, busy:false, edit:null, confirmId:''}),
  methods: {
    l(zh,en) { return this.locale==='en'?en:zh; },
    status(key) {
      const names = {candidate:['候选','Candidate'], verified:['应用有记录','Applied'],
        disabled:['已停用','Disabled'],stale:['来源失效','Source unavailable'],
        active:['进行中','Active'], paused:['已暂停','Paused'], finished:['已完成','Finished'],
        abandoned:['已结束','Ended'], new:['已立项','Started'], completed:['执行完成','Run completed'],
        interrupted:['执行中断','Interrupted'], cancelled:['执行取消','Cancelled'],failed:['执行失败','Failed']};
      return names[key]?this.l(...names[key]):key;
    },
    async load() {
      this.error=false;
      try {
        const res=await fetch(getBaseUrl()+API_PATHS.growth(this.profile),{cache:'no-store'});
        if (!res.ok) throw new Error();
        this.result=await res.json();
      } catch {this.error=true;}
    },
    async save(kind,item,op,values={}) {
      if(this.busy)return;
      this.busy=true; this.error=false;
      try {
        const res=await fetch(getBaseUrl()+API_PATHS.growth(),{method:'POST',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({profile_id:this.profile,kind,item:item.id,version:item.version,op,values})});
        if(!res.ok) throw new Error();
        this.edit=null;this.confirmId='';
        await this.load();
        if(kind==='project')this.$emit('changed');
      } catch {this.error=true;}
      finally {this.busy=false;}
    },
    openEdit(item) {
      this.edit={id:item.id, version:item.version,
        values:Object.fromEntries(['title','when','avoid','steps','lesson'].map(k=>[k,item[k]]))};
    },
    when(epoch) {return new Date(epoch*1000).toLocaleString(this.locale==='en'?'en-GB':'zh-CN',{year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});}
  },
  mounted(){this.load();},
  template:`
  <section class="growth-panel" v-if="error || result?.skills_enabled || result?.projects_enabled || result?.skills.length || result?.projects.length">
    <div v-if="error" role="alert">{{l('记录已变化或暂不可用','Record changed or unavailable')}}
      <button class="tp-close" @click="edit=null;load()">{{l('刷新','Refresh')}}</button></div>
    <template v-if="result">
      <button type="button" class="tp-close growth-refresh" :disabled="busy || !!edit" @click="load">{{l('刷新','Refresh')}}</button>
      <details v-if="result.projects_enabled || result.projects.length">
        <summary>{{l('自主项目','Personal projects')}} · {{result.projects.length}}</summary>
        <p class="form-hint" v-if="!result.projects_enabled">{{l('已停止自主推进','Autonomous work is off')}}</p>
        <p v-if="!result.projects.length" class="form-hint">{{l('角色有持续兴趣时，可以在自省中立项。','A lasting interest can become a project during reflection.')}}</p>
        <article v-for="p in result.projects" :key="p.id">
          <strong>{{p.title}}</strong> · {{status(p.stale?'stale':p.state)}}
          <p>{{p.intent}}</p>
          <p v-if="p.step">{{l('计划','Plan')}} · {{p.step}}</p>
          <small>{{p.inflight?l('执行中','Working'):status(p.last_state)}} <span v-if="p.state==='active' && p.next_at">{{l('下次考虑','Revisit')}} · {{when(p.next_at)}}</span></small>
          <div v-for="file in p.files"><button type="button" class="agent-artifact-link" :title="file" @click="$emit('artifact',file)">{{file.split('/').pop()}}</button></div>
          <div class="growth-actions" v-if="!p.stale && ['active','paused'].includes(p.state)">
            <button class="tp-close" :disabled="busy" @click="save('project',p,p.state==='paused'?'resume':'pause')">{{p.state==='paused'?l('恢复','Resume'):l('暂停','Pause')}}</button>
            <button class="tp-close" :disabled="busy" @click="save('project',p,p.share?'mute':'unmute')">{{p.share?l('不主动分享','Mute updates'):l('允许分享','Allow updates')}}</button>
            <button class="tp-close" :disabled="busy" @click="confirmId===p.id?save('project',p,'abandon'):confirmId=p.id">{{confirmId===p.id?l('确认结束，保留文件','End and keep files'):l('结束','End')}}</button>
            <button v-if="confirmId===p.id" class="tp-close" @click="confirmId=''">{{l('取消','Cancel')}}</button>
          </div>
        </article>
      </details>
      <details v-if="result.skills_enabled || result.skills.length">
        <summary>{{l('学习的方法','Skills')}} · {{result.skills.length}}</summary>
        <p class="form-hint">{{l('只保留做事方法。应用记录只说明查阅后产生了文件变更。','Text methods only. Applied means a file changed after the method was consulted.')}}</p>
        <article v-for="s in result.skills" :key="s.id">
          <strong>{{s.title}}</strong> · {{status(s.state)}} · v{{s.version}}
          <p>{{s.when}}</p><p>{{l('例外','Avoid')}} · {{s.avoid}}</p>
          <p class="growth-steps">{{s.steps}}</p><p v-if="s.lesson">{{s.lesson}}</p>
          <small :title="s.source_run">{{l('来源任务','Source task')}} · {{s.source_run.slice(0,8)}}</small>
          <p v-for="use in s.uses.slice().reverse()" class="form-hint">{{use.at ? when(use.at) : ''}} · {{status(use.status)}} · {{use.target || l('仅查阅','Consulted')}} · {{use.run.slice(0,8)}}</p>
          <template v-if="edit?.id===s.id">
            <label v-for="(label,k) in {title:l('名称','Title'),when:l('适用','When'),avoid:l('例外','Avoid'),steps:l('步骤','Steps'),lesson:l('经验','Notes')}">
              {{label}}<textarea class="form-input" v-model="edit.values[k]" :rows="k==='steps'?5:2"></textarea>
            </label>
            <button class="tp-close" :disabled="busy || edit.version!==s.version" @click="save('skill',s,'edit',edit.values)">{{l('保存','Save')}}</button>
            <button class="tp-close" @click="edit=null">{{l('取消','Cancel')}}</button>
          </template>
          <div class="growth-actions" v-else-if="s.state!=='stale'">
            <button class="tp-close" :disabled="busy" @click="openEdit(s)">{{l('编辑','Edit')}}</button>
            <button class="tp-close" :disabled="busy" @click="save('skill',s,s.state==='disabled'?'enable':'disable')">{{s.state==='disabled'?l('启用','Enable'):l('停用','Disable')}}</button>
            <select v-if="s.version>1" class="form-select" :disabled="busy" :aria-label="l('恢复版本','Restore version')" @change="save('skill',s,'restore',{version:Number($event.target.value)})">
              <option value="" disabled selected>{{l('恢复版本','Restore version')}}</option>
              <option v-for="v in s.version-1" :value="v">v{{v}}</option>
            </select>
          </div>
        </article>
      </details>
    </template>
  </section>`
};
