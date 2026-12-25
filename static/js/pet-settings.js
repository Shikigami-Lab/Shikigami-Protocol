// Loaded after components.js, before the root app registers global components.
(() => {
  if (typeof window === 'undefined') return;

  const defaults = {
    enabled: true, modelId: '', view: 'full', scale: 1, follow: true, idle: true,
    gaze: 1, lips: 1, blush: 1, physics: 1, ears: 1, tail: 1,
    motion: 1, touches: true, bubble: true, sceneId: '', outfit: '',
    expressions: {}, actions: {},
  };
  const events = {
    idle: ['Idle', '待机'], listening: ['Listening', '聆听'], thinking: ['Thinking', '思考'],
    working: ['Working', '执行任务'], speaking: ['Speaking', '说话'],
    tapHead: ['Head tap', '轻触头部'], tapBody: ['Body tap', '轻触身体'],
    tapEarLeft: ['Left ear', '轻触左耳'], tapEarRight: ['Right ear', '轻触右耳'], tapTail: ['Tail', '轻触尾巴'],
  };
  const emotionLabels = {
    calm: '平静', joyful: '喜悦', excited: '兴奋', confident: '自信', gentle: '温柔',
    grateful: '感激', nostalgic: '怀旧', thoughtful: '沉思', dreamy: '遐想',
    concerned: '担忧', playful_teasing: '俏皮', sad: '悲伤', disappointed: '失望',
    angry: '生气', sarcastic: '讽刺', vulnerable: '脆弱', tired: '疲惫',
  };

  function profileFor(cfg, id) {
    const saved = cfg && Object.hasOwn(cfg.profiles, id) ? cfg.profiles[id] : {};
    return { ...defaults, ...saved };
  }

  // The host saves a full snapshot. Serialize edits across keyed mounts and
  // merge just the edited field into fresh host data (including wheel zoom).
  let pending = Promise.resolve();
  function save(api, id, key, value, mappingKey) {
    const job = pending.then(async () => {
      const cfg = { ...await api.getSettings() };
      if (!id) {
        cfg[key] = value;
      } else {
        const profile = profileFor(cfg, id);
        if (mappingKey) {
          profile[key] = { ...profile[key], [mappingKey]: value };
          if (!value) delete profile[key][mappingKey];
        } else {
          if (key === 'modelId' && value !== profile.modelId) {
            const model = cfg.models.find(item => item.id === value);
            for (const [field, options] of [['actions', model?.motions], ['expressions', model?.expressions]]) {
              profile[field] = Object.fromEntries(Object.entries(profile[field]).filter(([, v]) => options?.includes(v)));
            }
            if (!model?.outfits.includes(profile.outfit)) profile.outfit = '';
          }
          profile[key] = value;
        }
        cfg.profiles = { ...cfg.profiles, [id]: profile };
      }
      return api.saveSettings(cfg);
    });
    pending = job.catch(() => {});
    return job;
  }

  const components = window.SK_COMPONENTS || (window.SK_COMPONENTS = {});
  components['pet-settings'] = {
    props: {
      profileId: { type: String, required: true },
      locale: String,
      emotionKeys: { type: Array, default: () => [] },
    },
    data() {
      return {
        cfg: null, status: 'loading', custom: '', previews: {},
        labels: {}, frame: '', previewHint: '', frameTimer: null, tuning: false,
        unsubscribe: null, disposed: false, revision: 0,
      };
    },
    computed: {
      profile() { return profileFor(this.cfg, this.profileId); },
      model() { return this.cfg.models.find(item => item.id === this.profile.modelId); },
      globalOptions() {
        return {
          showOnStartup: this.tr('Show at startup', '启动时显示'),
          ...(window.electronAPI.pet.windows ? {
            hideFullscreen: this.tr('Hide during fullscreen apps', '全屏游戏或应用时自动隐藏'),
          } : {}),
          alwaysOnTop: this.tr('Always on top', '窗口置顶'),
          passthrough: this.tr('Click through empty areas', '空白区域穿透'),
          locked: this.tr('Lock drag and zoom', '锁定拖动和缩放'),
        };
      },
      profileOptions() {
        return {
          follow: this.tr('Follow pointer', '视线跟随鼠标'),
          idle: this.tr('Idle animation', '待机动画'),
          touches: this.tr('Touch reactions', '触摸反馈'),
          bubble: this.tr('Reply bubbles', '回复气泡'),
        };
      },
      showTuning() { return this.tuning && this.model?.kind !== 'png'; },
      controls() {
        const keys = { gaze: this.tr('Gaze', '视线幅度'), lips: this.tr('Lip movement', '口型幅度') };
        return this.model?.kind === 'rig' ? { ...keys,
          blush: this.tr('Blush', '脸红强度'), physics: this.tr('Secondary motion', '发丝、衣物与身体跟随'),
          ears: this.tr('Ear motion', '耳朵摆幅'), tail: this.tr('Tail motion', '尾巴摆幅') } : keys;
      },
      customKey() {
        const key = this.custom.trim();
        return ['__proto__', 'constructor', 'prototype'].includes(key) ? '' : key;
      },
      groups() {
        const emotions = [...new Set([...this.emotionKeys, ...Object.keys(this.profile.expressions)])];
        return [
          {
            key: 'actions', title: this.tr('Actions', '动作'), options: this.model.motions,
            rows: Object.entries(events).filter(([k]) => this.model.kind === 'rig' || !/^tap(Ear|Tail)/.test(k)).map(([key, labels]) => [key, this.tr(...labels)]),
          },
          {
            key: 'expressions', title: this.tr('Expressions', '表情'), options: this.model.expressions,
            rows: emotions.map(key => [key, Object.hasOwn(emotionLabels, key)
              ? this.tr(key.replace(/_/g, ' '), emotionLabels[key]) : key]),
          },
        ];
      },
      statusText() {
        return {
          loading: this.tr('Loading…', '加载中…'), importing: this.tr('Importing…', '导入中…'),
          saving: this.tr('Saving…', '保存中…'), saved: this.tr('Saved', '已保存'),
          loadError: this.tr('Could not load desktop settings.', '无法加载桌宠设置。'),
          saveError: this.tr('Changes could not be saved. Reload to check the saved settings.', '保存失败，请重新加载以查看已保存的设置。'),
          importError: this.tr('Import failed. Check the file format.', '导入失败，请检查文件格式。'),
        }[this.status] || '';
      },
    },
    watch: {
      async 'profile.modelId'(id) {
        this.frame = this.previewHint = '';
        this.labels = {};
        if (!id || !window.electronAPI.pet.modelLabels) return;
        const labels = await window.electronAPI.pet.modelLabels(id).catch(() => ({}));
        if (!this.disposed && this.profile.modelId === id) this.labels = labels;
      },
    },
    mounted() {
      const api = window.electronAPI?.pet;
      if (!api?.getSettings || !this.profileId) {
        this.status = 'loadError';
        return;
      }
      this.unsubscribe = api.onCommand?.(command => {
        if (command?.type === 'frame' && command.profileId === this.profileId &&
            command.modelId === this.model?.id && !this.disposed) {
          this.frame = command.data;
          this.previewHint = '';
          clearTimeout(this.frameTimer);
          this.frameTimer = setTimeout(() => { this.frame = ''; }, 1500);
        }
        if (command?.type === 'settings' && command.settings && !this.disposed) {
          this.cfg = command.settings;
        }
      });
      this.reload();
    },
    beforeUnmount() {
      clearTimeout(this.frameTimer);
      this.disposed = true;
      this.unsubscribe?.();
    },
    methods: {
      tr(en, zh) { return this.locale === 'en' ? en : zh; },
      modelLabel(kind, value) {
        const names = this.labels[this.locale] || {};
        if (Object.hasOwn(names,value)) return names[value];
        if (this.locale !== 'en' || !/\p{Script=Han}/u.test(value)) return value;
        const map = this.labels[kind] || {};
        const key = Object.keys(map).find(k => map[k] === value && /^[a-z][a-z_]*$/i.test(k));
        if (key && kind === 'motions' && Object.hasOwn(events,key)) return events[key][0];
        if (key) return key.replace(/_/g,' ').replace(/^./,c => c.toUpperCase());
        const category = { outfits:'Outfit', expressions:'Expression', motions:'Motion' }[kind];
        return category + ' ' + (this.model[kind].indexOf(value) + 1);
      },
      async reload() {
        this.status = 'loading';
        try {
          await pending;
          this.cfg = await window.electronAPI.pet.getSettings();
          this.status = '';
        } catch {
          this.status = 'loadError';
        }
      },
      async change(key, value, global = false, mappingKey = '') {
        if (!this.profileId || this.disposed) return;
        const revision = ++this.revision;
        this.status = 'saving';
        try {
          const cfg = await save(window.electronAPI.pet, global ? null : this.profileId, key, value, mappingKey);
          if (revision !== this.revision || this.disposed) return;
          this.cfg = cfg;
          const rejected = mappingKey && value && this.profile[key][mappingKey] !== value;
          this.status = rejected ? 'saveError' : 'saved';
        } catch {
          if (revision === this.revision) this.status = 'saveError';
        }
      },
      async preview(expression = '', motion = '') {
        this.previewHint = this.tr('Preparing…', '正在准备…');
        const ok = await window.electronAPI.pet.preview({ profileId: this.profileId, modelId: this.model.id, expression, motion }).catch(() => false);
        if (!ok) this.previewHint = this.tr('Show the pet in this profile’s chat first.', '请切换到此人格单聊并显示桌宠后试播。');
      },
      usage(id) { return Object.values(this.cfg.profiles).filter(p => p.modelId === id).length; },
      async manage(item, remove) {
        const uses = this.usage(item.id);
        if (remove && uses) return;
        const hint = remove
          ? this.tr('Delete imported copy? Original files are kept.', '删除导入副本？原始文件会保留。')
          : this.tr('Choose an update of the same type. Profiles affected: ', '请选择同类型的更新文件，使用这个模型的人格会一起更新。涉及人格数 ') + uses;
        if (!await window.AppDialog.ask(this, item.name + '\n' + hint,
          () => [this.cfg, this.status, this.usage(item.id), item.id, item.name])) return;
        this.status = 'importing';
        try {
          await pending;
          const api = window.electronAPI.pet;
          if (remove) await api.removeModel(item.id);
          else await api.updateModel(item.id);
          await this.reload();
        } catch { this.status = remove ? 'saveError' : 'importError'; }
      },
      async importAsset(kind) {
        this.status = 'importing';
        try {
          const api = window.electronAPI.pet;
          const model = kind === 'model';
          const result = model ? await api.importModel() : await api.importScene();
          if (this.disposed) return;
          if (!result) {
            this.status = '';
            return;
          }
          await this.change(model ? 'modelId' : 'sceneId', model ? result.id : result);
        } catch {
          this.status = 'importError';
        }
      },
      mapCustom(value) {
        const key = this.customKey;
        if (!key || !value) return;
        this.custom = '';
        return this.change('expressions', value, false, key);
      },
    },
    template: `
      <section class="pet-settings profile-subtab-panel" :key="status === 'saveError'">
        <div v-if="status.endsWith('Error')" role="alert" class="pet-line">
          {{ statusText }}
          <button type="button" class="s-btn s-btn-secondary" @click="reload">{{ tr('Reload', '重新加载') }}</button>
        </div>
        <div v-else-if="!cfg" role="status">{{ statusText }}</div>
        <template v-if="cfg">
          <section class="s-card">
            <div class="pet-line">
              <label class="pet-check pet-title">
                <input type="checkbox" :checked="cfg.enabled" @change="change('enabled', $event.target.checked, true)">
                {{ tr('Enable desktop pet', '启用桌宠') }}
              </label>
              <span role="status" class="form-hint">{{ status.endsWith('Error') ? '' : statusText }}</span>
            </div>
            <p class="form-hint">{{ tr('Window settings apply to all profiles. The pet follows the active one-on-one chat.', '窗口设置对所有人格生效。桌宠跟随当前单聊人格。') }}</p>
            <div class="pet-options">
              <label v-for="(label, key) in globalOptions" :key="key" class="pet-check">
                <input type="checkbox" :checked="cfg[key]" @change="change(key, $event.target.checked, true)">
                {{ label }}
              </label>
            </div>
          </section>
          <section class="s-card">
            <label class="pet-check pet-title">
              <input type="checkbox" :checked="profile.enabled" @change="change('enabled', $event.target.checked)">
              {{ tr('Show for this profile', '为此人格显示桌宠') }}
            </label>
            <div class="pet-assets" v-for="kind in ['model', 'scene']" :key="kind">
              <label class="pet-field">
                {{ kind === 'model' ? tr('Model', '模型') : tr('Scene', '场景') }}
                <select class="form-select" :value="profile[kind + 'Id']" @change="change(kind + 'Id', $event.target.value)">
                  <option value="">{{ kind === 'model' ? tr('No model', '未绑定') : tr('Transparent', '透明背景') }}</option>
                  <option v-for="item in cfg[kind + 's']" :key="item.id" :value="item.id">
                    {{ item.name }}{{ item.kind ? ' · ' + item.kind.toUpperCase() : '' }}
                  </option>
                </select>
              </label>
              <button type="button" class="s-btn s-btn-secondary" :disabled="status === 'importing' || status === 'saving'"
                      @click="importAsset(kind)">
                {{ kind === 'model' ? tr('Import model', '导入模型') : tr('Import scene', '导入场景') }}
              </button>
            </div>
            <p class="form-hint">{{ tr('Model files', '模型文件') }} · .pet.json / .model3.json / PNG / ZIP<br>
              {{ tr('One model per ZIP. Switch the selection to replace only this profile’s model.', '每个 ZIP 放一个模型。单独替换此人格的模型，请切换上方选择或导入新模型。') }}<br>
              {{ tr('Scene images', '场景图片') }} · PNG / JPEG</p>
            <p class="form-hint">{{ model
              ? tr('Switching models clears unsupported outfits, actions and expressions.', '切换模型会清除新模型不支持的服装、动作和表情。')
              : tr('Choose or import a local model to bind it to this profile.', '选择或导入本地模型，绑定到此人格。') }}</p>
          </section>
          <section class="s-card">
            <h3 class="s-card-title">{{ tr('Appearance and interaction', '外观与互动') }}</h3>
            <div class="pet-grid">
              <label class="pet-field">
                {{ tr('Framing', '显示范围') }}
                <select class="form-select" :value="profile.view" @change="change('view', $event.target.value)">
                  <option value="full">{{ tr('Full body', '全身') }}</option>
                  <option value="bust">{{ tr('Upper body', '半身') }}</option>
                  <option value="face">{{ tr('Face', '面部') }}</option>
                </select>
              </label>
              <label class="pet-field" v-if="model?.outfits.length">
                {{ tr('Outfit', '服装') }}
                <select class="form-select" :value="profile.outfit" @change="change('outfit', $event.target.value)">
                  <option value="">{{ tr('Model default', '模型默认') }}</option>
                  <option v-for="item in model.outfits" :key="item" :value="item" :title="item">{{ modelLabel('outfits',item) }}</option>
                </select>
              </label>
            </div>
            <div class="pet-grid">
              <label class="pet-field" v-for="key in ['scale', 'motion']" :key="key">
                <span class="pet-line">
                  {{ key === 'scale' ? tr('Size', '缩放') : tr('Motion intensity', '动作幅度') }}
                  <output>{{ Math.round((previews[key] ?? profile[key]) * 100) }}%</output>
                </span>
                <input type="range" :min="key === 'scale' ? 0.5 : 0" :max="key === 'scale' ? 2 : 1.5"
                       step="0.05" :value="previews[key] ?? profile[key]"
                       @input="previews[key] = $event.target.valueAsNumber"
                       @change="change(key, $event.target.valueAsNumber); delete previews[key]">
              </label>
            </div>
            <div class="pet-options">
              <label v-for="(label, key) in profileOptions" :key="key" class="pet-check">
                <input type="checkbox" :checked="profile[key]" @change="change(key, $event.target.checked)">
                {{ label }}
              </label>
            </div>
          </section>
          <template v-if="model">
            <section class="s-card">
              <div class="pet-line">
                <button type="button" class="s-btn s-btn-secondary" @click="preview()">{{ tr('Live preview · 5s', '实时预览 · 5 秒') }}</button>
                <button v-if="model.kind !== 'png'" type="button" class="s-btn s-btn-secondary" :aria-expanded="tuning" @click="tuning=!tuning">{{ tr('Adjust parameters', '参数调节') }}</button>
              </div>
              <p v-if="previewHint" class="form-hint">{{ previewHint }}</p>
              <div class="pet-audition">
                <img v-if="frame" :src="frame" alt="">
                <div v-if="model.kind !== 'png'">
                  <template v-for="kind in ['expressions','motions']" :key="kind">
                    <div v-if="model[kind].length" class="pet-choices">
                      <small>{{ kind==='motions' ? tr('Try action', '试播动作') : tr('Try expression', '试播表情') }}</small>
                      <button type="button" v-for="v in model[kind]" :key="v" class="s-btn s-btn-secondary"
                              :title="v" @click="kind==='motions'?preview('',v):preview(v)">{{ modelLabel(kind,v) }}</button>
                    </div>
                  </template>
                </div>
              </div>
              <div class="pet-grid" v-if="showTuning">
                <label v-for="(label,key) in controls" :key="key" class="pet-field">
                  <span class="pet-line">{{ label }}<output>{{ Math.round((previews[key] ?? profile[key])*100) }}%</output></span>
                  <input type="range" min="0" :max="key==='blush'||key==='lips'?2:1.5" step="0.05"
                         :value="previews[key] ?? profile[key]" @input="previews[key]=$event.target.valueAsNumber"
                         @change="change(key,$event.target.valueAsNumber);delete previews[key]">
                </label>
              </div>
            </section>
            <details class="s-card" v-for="group in groups" :key="group.key">
              <summary>{{ group.title }} <span>· {{ group.options.length }}</span></summary>
              <p v-if="!group.options.length" class="form-hint">{{ tr('This model has no options for this setting.', '该模型没有可用选项。') }}</p>
              <template v-else>
                <div class="pet-grid">
                  <label v-for="[key, label] in group.rows" :key="key" class="pet-field">
                    {{ label }}
                    <select class="form-select" :value="profile[group.key][key] || ''"
                            @change="change(group.key, $event.target.value, false, key)">
                      <option value="">{{ tr('Automatic', '自动') }}</option>
                      <option v-for="item in group.options" :key="item" :value="item" :title="item">{{ modelLabel(group.key==='actions'?'motions':'expressions',item) }}</option>
                    </select>
                  </label>
                </div>
                <div class="pet-grid pet-custom" v-if="group.key === 'expressions'">
                  <label class="pet-field">{{ tr('Custom emotion key', '自定义情绪键') }}
                    <input class="form-input" maxlength="256" :value="custom" @input="custom = $event.target.value" @keydown.enter.prevent>
                  </label>
                  <label class="pet-field">{{ tr('Expression', '对应表情') }}
                    <select class="form-select" :disabled="!customKey"
                            @change="mapCustom($event.target.value); $event.target.value = ''">
                      <option value="">{{ tr('Choose to assign', '选择后绑定') }}</option>
                      <option v-for="item in group.options" :key="item" :value="item" :title="item">{{ modelLabel(group.key==='actions'?'motions':'expressions',item) }}</option>
                    </select>
                  </label>
                </div>
              </template>
            </details>
          </template>
          <details v-if="cfg.models.length" class="s-card">
            <summary>{{ tr('Manage models', '管理模型') }} <span>· {{ cfg.models.length }}</span></summary>
            <p class="form-hint">{{ tr('Unbind before removal. Updates apply to all linked profiles.', '更新会同步所有绑定人格。移除前请先解除绑定。') }}</p>
            <div v-for="item in cfg.models" :key="item.id" class="pet-assets">
              <div class="pet-field">{{ item.name }} · {{ item.kind.toUpperCase() }}
                <small>{{ tr('Linked profiles', '已绑定人格') }} · {{ usage(item.id) }}</small>
              </div>
              <button class="s-btn s-btn-secondary" :disabled="status==='importing'" @click="manage(item,false)">{{ tr('Update', '更新') }}</button>
              <button class="s-btn s-btn-secondary" :disabled="status==='importing'||!!usage(item.id)" @click="manage(item,true)">{{ tr('Delete', '删除') }}</button>
            </div>
          </details>
        </template>
      </section>
    `,
  };
})();
