/* Autosaved settings and explicit prompt editing. No migration or model requests. */
(function () {
  'use strict';
  const labels = {
    legacySettings: ['旧版记忆', 'Legacy memory'],
    currentVersion: ['新版记忆 · V3', 'Memory V3'],
    previousVersion: ['旧版记忆 · V2', 'Legacy memory · V2'],
    auto: ['更改自动保存', 'Changes save automatically'],
    pending: ['等待保存…', 'Waiting to save…'],
    retry: ['重试保存', 'Retry save'],
    upgradePreview: ['预览升级到 V3', 'Preview upgrade to V3'],
    dailyTitle: ['每日摘要', 'Daily summary'],
    legacyHint: ['当前使用旧版记忆。升级后可使用主题、关联召回和定期审阅。预览不会改变现有记忆。', 'This character uses legacy memory. Upgrade for topics, linked recall and scheduled review. Previewing leaves existing memories intact.'],
    forgetInherit: ['沿用旧设置或全局设置', 'Use legacy or global settings'],
    forgetDefault: ['沿用全局旧设置', 'Use legacy global settings'],
    forgetHint: ['每一层先看这里的明确选择，再看旧版自主遗忘、定期审阅设置。人格未设置时再看全局，均未设置时关闭。选择“关闭”可阻止同层旧设置或上级设置重新开启。', 'At each level, your explicit choice takes priority over legacy autonomous forgetting, then scheduled review. Profiles fall back to global settings. The default is off. Choosing Off overrides legacy and inherited settings.'],
    scheduleReview: ['定期审阅', 'Scheduled review'],
    scheduleReviewHint: ['超过活跃上限时重新审阅符合条件的记忆，不按数量自动删除。审阅时间留空沿用上级或每日时间。', 'Exceeding the limit triggers another review of eligible memories without deleting by count. Blank times follow global or daily settings.'],
    curation_active_limit: ['触发审阅的记忆条数', 'Active memory limit (review threshold)'],
    curation_interval_days: ['审阅间隔（1–30 天）', 'Days between reviews (1–30)'],
    curation_batch_size: ['每轮审阅条数（1–100）', 'Items per review (1–100)'],
    curation_run_at_hour: ['审阅小时（0–23）', 'Review hour (0–23)'],
    curation_run_at_minute: ['审阅分钟（0–59）', 'Review minute (0–59)'],
    recall: ['记忆召回', 'Memory recall'],
    recallHint: ['近期随记从昨天往前按天完整引用，缺少的日期不往前补。检索命中事实后，按来源日期引用较早的随记，不按关键词搜索随记。填 0 关闭对应引用，留空恢复继承或默认值。', 'Recent diary entries are included in full, counting back from yesterday. Missing days do not extend the date range. Earlier diaries follow the source dates of retrieved facts. Diary entries are never searched by keyword. Enter 0 to omit a category or clear to inherit.'],
    diary_recent_days: ['完整引用最近几天的随记（0–365）', 'Recent days with full diary entries (0–365)'],
    diary_older_limit: ['按来源日期补充的更早随记天数（0–50）', 'Earlier diary days from recalled sources (0–50)'],

    context_turns: ['辅助排序的最近用户发言数（0–200）', 'Prior user messages for ranking (0–200)'],
    link_seed_limit: ['从排名前几条事实查找关联（0–50）', 'Top matches to follow for links (0–50)'],
    linked_fact_limit: ['最多补充的关联事实数（0–50）', 'Additional linked facts (0–50)'],
    topic_member_limit: ['主题扩展总条数（0–50）', 'Extra facts across all topics (0–50)'],
    rankHint: ['置顶另计。三项分别取数，不互相补位。近期按记忆更新时间排序。', 'Pins are extra. Unused places stay empty. Recent facts are ordered by last update.'],
    topicHint: ['目录只列主题名称。归纳提供相关主题的摘要内容，两者另计。', 'The directory lists names only. Summaries provide details from matching topics. Both are counted separately.'],
    topic_summary_limit: ['主题摘要数（0–50）', 'Topic summaries (0–50)'],
    topic_directory_limit: ['主题目录条数（0–500）', 'Topic directory entries (0–500)'],
    vectors: ['向量索引', 'Vector index'],
    v3_auto_rebuild: ['自动补齐历史向量', 'Automatically rebuild missing historical vectors'],
    rebuildHint: ['默认不自动向远程服务发送。开启后，系统可将有效记忆、主题及摘要发送给当前嵌入服务，自动补齐历史向量，可能产生费用。全局设置适用于所有继承该项的人格。', 'Automatic remote sending is off by default. Enabling it allows active memories, topics and summaries to be sent to the current embedding service to fill historical gaps. Charges may apply. Global changes affect all profiles that inherit this setting.'],
    rebuild: ['重建索引…', 'Rebuild index…'],
    singleProfile: ['手动重建请进入单个人格的记忆设置确认。', 'To rebuild manually, review one profile at a time in its memory settings.'],
    recallTotal: ['每次最多召回', 'Maximum per request'],
    recallUnit: ['条非置顶记忆', 'unpinned memories'],
    recent_days: ['近期天数（1–30）', 'Recent days (1–30)'],
    recent_fact_quota: ['近期事实条数（0–20）', 'Recent facts (0–20)'],
    semantic_fact_quota: ['全库混合检索条数（向量 + BM25，0–20）', 'Hybrid matches (vectors + BM25, 0–20)'],
    semantic_distance: ['语义距离上限（0–1）', 'Maximum semantic distance (0–1)'],
    history: ['历史与滚动摘要', 'History and rolling summary'],
    max_history_turns: ['历史对话轮数（1–200）', 'History turns (1–200)'],
    reflection_history_enabled: ['记忆提取参考自省', 'Include reflections in memory extraction'],
    reflectionHint: ['开启后在本地保存自省原文，提取时可发送给记忆模型。关闭后保留已有记录。', 'Stores reflections locally and allows the memory model to receive them during extraction. Switching off keeps existing records.'],
    groupHint: ['开启或留空时，近期群聊会并入单聊历史。群聊不会因此读取单聊记忆。', 'On or default adds recent group messages to individual chat history. Group chats do not gain access to private memories.'],
    rolling_summary_enabled: ['滚动摘要', 'Rolling summary'],
    rolling_summary_interval_turns: ['滚动摘要间隔（5–200 轮）', 'Rolling interval (5–200 turns)'],
    rolling_summary_keep_turns: ['保留原文（10–200 轮）', 'Keep original turns (10–200)'],
    rolling_summary_max_chars: ['滚动摘要字符数（200–4000）', 'Rolling summary characters (200–4000)'],
    day_summary_max_messages: ['日摘要每批消息（10–500）', 'Daily messages per batch (10–500)'],
    day_summary_max_conv_chars: ['日摘要对话字符数（2000–100000）', 'Daily input characters (2000–100000)'],
    group_chat_merge_into_history: ['将群聊历史并入单聊', 'Include group history in individual chats'],
    group_chat_self_recap_max_groups: ['群聊回顾群数（1–20）', 'Groups to recap (1–20)'],
    technical: ['高级参数', 'Advanced parameters'],
    vectorOff: ['需开启按含义查找记忆', 'Requires search by meaning'],
    summaryOff: ['需开启每日摘要', 'Requires daily summary'],
    rollingOff: ['需开启滚动摘要', 'Requires rolling summary'],
    forgetOff: ['定期审阅需允许自主遗忘', 'Scheduled review requires autonomous forgetting'],
    groupOff: ['需合并群聊历史', 'Requires group chat history'],
    title: ['新版设置', 'New settings'], basics: ['基础设置', 'Basic settings'],
    preview: ['回退预览', 'Preview rollback'], advanced: ['维护', 'Maintenance'],
    hint: ['关闭聊天工具会暂停长期委托，普通记忆照常整理。自主工具单独控制。', 'Turning off chat tools pauses managed logs. Ordinary memory continues. Autonomous tools have their own setting.'],
    shared: ['同名设置与旧版共用。切换此处的标签不会改变正在使用的版本。', 'Recall, review, history and summary fields are shared with legacy settings. Changing tabs does not switch engines.'],
    schedule: ['全局每日时间', 'Global daily time'],
    automation: ['整理与遗忘', 'Organization and forgetting'], budget: ['请求与费用', 'Requests and cost'],
    personaReview: ['人格如何变化', 'How the persona changes'],
    evoSelf: ['角色自主改写', 'Character-led'], evoTurns: ['定期微调', 'Periodic adjustments'], evoOff: ['固定基础人设', 'Original only'],
    evoSelfHint: ['角色可以主动回顾，也按轮次审视。演化更新完整现稿，锚点和作者原稿不变。','Character-led and scheduled reviews edit the current persona. The anchor and authored original stay fixed.'],
    evoTurnsHint: ['按聊天轮次审视，在原稿上小幅调整人设和风格。整理记忆时发现明显变化也可触发。', 'Review after a set number of turns or when memory processing finds a clear change. Adjust the existing persona and style gradually.'],
    evoOffHint: ['只使用基础人设及其表达风格。保留演化历史，暂停更新。', 'Use the original persona and voice. Keep revision history and pause updates.'],
    evoNeeds: ['启用条件', 'Requirements'], evoMissing: ['尚未满足的条件', 'Requirements to meet'],
    needMemory: ['记忆总开关已开启（关闭后会用回基础人设）', 'Memory is on (when off, the original persona is used)'],
    needModel: ['已选择记忆模型', 'A memory model is selected'], needAnchor: ['已有锚点（首次启用时自动提取）', 'Anchor available (extracted automatically on first use)'],
    needAuto: ['记忆的自动整理已开启', 'Automatic memory maintenance is on'], needInterval: ['审视间隔大于 0', 'Interval above 0'],
    evoReflection: ['关闭自省后，角色仍能在聊天里发起。', 'With reflection off, the character can still start it while chatting.'],
    cognition: ['画像与每日摘要', 'Profile and daily summary'], prompts: ['记忆系统', 'Memory'],
    enabled: ['记忆总开关', 'Memory'], vector_enabled: ['按含义查找记忆', 'Search by meaning'],
    vectorHint: ['开启后，事实和主题同时按词项（BM25）和语义检索。关闭向量或向量不可用时，仍会使用 BM25。本地索引可在整理后自动重建。远程索引可在维护中手动重建。远程嵌入服务会收到查询文本，可能产生费用。', 'Facts and topics use BM25 and semantic search together. BM25 stays available when vectors are off or unavailable. Local indexes can rebuild automatically after organization. Review remote rebuilds in Maintenance. Remote embedding services receive query text and may incur charges.'],
    extraction_llm_preset: ['记忆模型', 'Memory model'], active: ['当前模型', 'Active model'],
    v3_auto_enabled: ['自动整理', 'Automatic maintenance'], v3_min_turns: ['最低轮数', 'Minimum turns'],
    v3_idle_minutes: ['空闲分钟', 'Idle minutes'], v3_force_turns: ['强制整理轮数', 'Force after turns'],
    v3_max_requests: ['每任务最多请求数', 'Requests per task'], v3_page_chars: ['每页字符上限', 'Characters per page'],
    v3_mandate_page_size: ['每页委托上限', 'Mandates per page'], v3_daily_calls: ['人格每日请求上限', 'Daily requests per profile'],
    v3_total_calls: ['全局每日请求上限', 'Daily requests across profiles'],
    v3_daily_cost: ['人格每日费用上限（元）', 'Daily cost per profile (CNY)'],
    v3_total_cost: ['全局每日费用上限（元）', 'Daily cost across profiles (CNY)'],
    v3_allow_forget: ['允许自主遗忘', 'Allow autonomous forgetting'],
    v3_evolution_interval: ['定期审视间隔（轮，0 关闭）', 'Turns between reviews (0 disables periodic reviews)'],
    v3_self_evolution_enabled: ['由角色自己发起和决定', 'Let the character start and decide'],
    v3_self_evolution_daily: ['每日自动回看上限', 'Automatic reviews per day'],
    v3_portrait_enabled: ['用户画像', 'User portrait'], v3_evolution_enabled: ['人格演化', 'Persona evolution'],
    day_summary_enabled: ['每日摘要（第一人称，每天一篇）', 'Daily summary (one first-person entry per day)'],
    daily_run_at_hour: ['每日执行小时（0–23）', 'Daily hour (0–23)'],
    daily_run_at_minute: ['每日执行分钟（0–59）', 'Daily minute (0–59)'],
    daily_summary:['每日随记','Daily diary'], review:['记忆遗忘','Memory review'],
    evolution:['人格演化','Persona evolution'],
    evolutionHint:['用于定期微调模式下的人格审视。角色自主改写使用独立的回看流程。','Used for periodic reviews. Character-led rewriting uses a separate review process.'],
    managementHint:['决定日常对话中的记忆提取、更正和主题关联。','Guides capture, corrections and topic links in everyday conversations.'],
    reviewHint:['用于定期遗忘审阅和手动批量预览，决定保留或归档。','Guides scheduled reviews and manual batch previews.'],
    daily_summaryHint:['按当前角色的口吻写下当天的经历和感受。','Write about the day in the character’s own voice.'],
    organizeHint:['仅在手动整理旧记忆主题时使用。','Used only when organizing imported memories.'],
    copyRule:['填入当前规则','Copy current rule'],
    savedRules:['提示词已保存','Prompts saved'], saveRules:['保存提示词','Save prompts'],
    previous:['原全局提示词','Previous global prompt'], usePrevious:['恢复原全局提示词','Restore previous global prompt'],
    classicNote:['该人格仍在使用旧引擎。此处编辑的规则将在切换到 V3 后生效。','This character is using the legacy engine. These rules take effect after switching to V3.'],
    languageHint:['编辑语言不改变应用当前使用的语言。','Selecting a language here only changes the editor.'],
    management: ['记忆管理', 'Memory management'], mandates: ['长期委托', 'Long-term mandates'],
    language: ['提示词语言', 'Prompt language'],
    merged: ['旧分项合并预览', 'Preview merged legacy rules'],
    useMerged: ['将合并结果填入编辑框', 'Copy merged rules into editor'],
    restoreLegacy: ['恢复旧版规则', 'Restore legacy rules'],
    mergeHint: ['保存本语言覆盖后将忽略旧分项，原文保留。', 'Saving an override for this language replaces the separate rules and keeps their originals.'],
    mandateHint: ['仅在聊天工具已开启且有正式委托时使用。', 'Used only when chat tools are enabled and an active mandate exists.'],
    legacy: ['高级 · 旧记忆迁移', 'Advanced · Legacy migration'],
    organize: ['整理旧记忆主题', 'Organize old memories'],
    profile: ['人格覆盖', 'Profile override'], global: ['全局', 'Global'], original: ['原卡', 'Original card'],
    default: ['默认', 'Default'], inherit: ['继承', 'Inherit'], on: ['开启', 'On'], off: ['关闭', 'Off'],
    reset: ['恢复继承', 'Inherit again'], resetDefault: ['恢复默认', 'Restore default'],
    effective: ['已生效', 'Effective'], edit: ['覆盖内容，留空继承', 'Override, leave blank to inherit'],
    unlimited: ['未设上限', 'No limit'], unknown: ['未知', 'Unknown'],
    cost: ['未设金额上限时只计请求次数。金额最多九位小数，留空恢复上级设置。', 'Without a cost limit, only requests count. Use up to nine decimal places. Clear to inherit.'],
    count: ['仅计数', 'Count only'], strict: ['严格预算', 'Strict budget'],
    pricing: ['费率', 'Pricing'], ready: ['已配置', 'Configured'],
    output_unbounded: ['已设置金额上限，但记忆模型未填写 Max Tokens，无法预留费用。请在模型预设中填写，或清空金额上限以继续。', 'A spending limit requires a known maximum cost. Set Max Tokens in the memory model preset or clear the spending limit to resume.'],
    pricing_unknown: ['费率未知，严格预算已暂停生成', 'Generation paused until pricing is known'],
    disabled: ['记忆已关闭', 'Memory is off'], generation_disabled: ['已停用生成', 'Generation is off'],
    model_missing: ['找不到指定模型，已暂停生成', 'Selected model unavailable. Generation paused.'],
    conflict: ['版本已变化，请刷新后重新确认。', 'Version changed. Reload and review your edits.'],
    invalid: ['请检查数字范围及继承值。最低轮数不能超过强制轮数。', 'Check numbers and inherited limits. Minimum turns cannot exceed forced turns.'],
    generationPaused: ['生成已暂停，请检查记忆模型和额度设置。', 'Generation paused. Check the memory model and budget settings.'],
    failed: ['请求失败，请刷新后核对。', 'Request failed. Reload to verify.'],
    discard: ['放弃尚未保存的记忆设置？', 'Discard unsaved memory settings?'],
    saved: ['设置已保存', 'Settings saved'],
    loading: ['加载中…', 'Loading…'], saving: ['保存中…', 'Saving…'], reload: ['刷新', 'Reload']
  };
  const strings = {};
  ['zh','en'].forEach((lang,i) => {
    strings[lang] = Object.fromEntries(Object.entries(labels).map(([k,v]) => [k,v[i]]));
  });

  function fromYuan(value) {
    const s = String(value).trim();
    if (!s) return null;
    if (!/^\d+(?:\.\d{1,9})?$/.test(s)) throw Error('invalid');
    const [whole, part = ''] = s.split('.');
    const n = Number(whole + part.padEnd(9,'0'));
    if (!Number.isSafeInteger(n) || n < 1) throw Error('invalid');
    return n;
  }
  function toYuan(n) {
    if (n == null) return '';
    if (!Number.isSafeInteger(n) || n < 1) throw Error('invalid');
    const digits = String(n).padStart(10,'0');
    return (digits.slice(0,-9) + '.' + digits.slice(-9)).replace(/0+$/, '').replace(/\.$/, '');
  }
  const preset = 'extraction_llm_preset';
  const cost = k => k.endsWith('_cost');
  const header = 'X-Memory-Version';
  function fields(values) {
    const draft = {};
    for (const [key, value] of Object.entries(values)) {
      if (key === 'v3_prompts') continue;
      draft[key] = cost(key) ? toYuan(value) : typeof value === 'number' ? String(value) : value;
    }
    return draft;
  }
  const tasks = ['management','review','daily_summary','mandates','organize','evolution'];
  function original(values, key, lang) {
    const value = values?.[key];
    return typeof value === 'string' ? value : value?.[lang] ||
      (key === 'management' && values?.legacy_management?.[lang]) || '';
  }
  function diff(snapshot, draft, prompts) {
    const updates = {}, before = fields(snapshot.values);
    for (const [k,v] of Object.entries(draft)) {
      if (v === before[k] || (v == null && before[k] == null)) continue;
      if (v == null || (v === '' && k !== preset)) updates[k] = null;
      else if (cost(k)) updates[k] = fromYuan(v);
      else if (k === preset || typeof v === 'boolean') updates[k] = v;
      else if (k === 'semantic_distance') {
        if (!/^(?:\d+\.?\d*|\.\d+)$/.test(v) || Number(v) > 1) throw Error('invalid');
        updates[k] = Number(v);
      }
      else {
        if (!/^\d+$/.test(v) || !Number.isSafeInteger(Number(v))) throw Error('invalid');
        const range = snapshot.recall_bounds?.[k];
        if (range && (Number(v)<range[0] || Number(v)>range[1])) throw Error('invalid');
        updates[k] = Number(v);
      }
    }
    for (const [key,value] of Object.entries(prompts)) {
      if (tasks.includes(key) && typeof value === "object" && value) {
        for (const [lang,entry] of Object.entries(value)) {
          const text = entry.trim();
          if (text !== original(snapshot.values.v3_prompts,key,lang))
            ((updates.v3_prompts ||= {})[key] ||= {})[lang] = text || null;
        }
        continue;
      }
      const text = value.trim();
      if (text !== (snapshot.values.v3_prompts?.[key] || '')) (updates.v3_prompts ||= {})[key] = text || null;
    }
    return updates;
  }

  const component = {
    props: {evolutionOnly:Boolean, anchored:Boolean, pid: String, legacyChoice: Function, locale: String, generation: Number, expectedKey: String, refreshLegacy: Function},
    emits: ['advanced','preview','rebuild','saved','invalidated'],
    data: () => ({saveTimer:null, writing:null, queued:false, leaving:false, snapshot:null, draft:{}, prompts:{}, promptLang:null, status:'', serial:0, key:'', controller:null, legacyMode:false, switching:false}),
    computed: {
      l() { return strings[this.locale === 'en' ? 'en' : 'zh']; },
      url() {
        const base = typeof getBaseUrl === 'function' ? getBaseUrl() : '';
        return base + (this.pid ? '/profiles/' + encodeURIComponent(this.pid) + '/memory_config/v3' : '/settings/memory/v3')
          + '?locale=' + (this.locale === 'en' ? 'en' : 'zh');
      },
      language() { return this.promptLang || (this.locale === 'en' ? 'en' : 'zh'); },
      restoreManagement() {
        const raw = this.snapshot.values.v3_prompts;
        return raw?.legacy_management?.[this.language] && raw?.management?.[this.language];
      },
      // The two switches describe one choice. Show it as one.
      evolutionMode() {
        if (!this.snapshot) return '';
        const on = k => this.draft[k] ?? this.snapshot.effective[k];
        return !on('v3_evolution_enabled') ? 'off' : on('v3_self_evolution_enabled') ? 'self' : 'turns';
      },
      evolutionNeeds() {
        const cfg = this.snapshot.effective, self = this.evolutionMode === 'self';
        return [
          [cfg.enabled, this.l.needMemory],
          [cfg.extraction_llm_preset !== '__none__', this.l.needModel],
          ...(self ? [[this.anchored, this.l.needAnchor]]
            : [[cfg.v3_auto_enabled, this.l.needAuto], [cfg.v3_evolution_interval > 0, this.l.needInterval]])
        ].map(([ok,text]) => ({ok:!!ok,text}));
      },
      recallCounts() {
        return ['semantic_fact_quota','recent_fact_quota','topic_member_limit'].map(k => {
          const raw=this.draft[k];
          const inherited=this.snapshot.inherited_quotas?.[k] ?? this.snapshot.effective[k];
          return raw == null || raw === '' ? inherited : Number(raw);
        });
      },
      groups() {
        if (this.evolutionOnly) return {personaReview:{self:['v3_self_evolution_daily','v3_evolution_interval'],turns:['v3_evolution_interval']}[this.evolutionMode] || []};
        return {
          basics:['enabled',preset],
          recall:['semantic_fact_quota','recent_fact_quota','topic_member_limit','recent_days',
            'topic_summary_limit','topic_directory_limit','diary_recent_days','diary_older_limit',
            'context_turns','link_seed_limit','linked_fact_limit'],
          vectors:['vector_enabled','v3_auto_rebuild'],
          automation:['v3_auto_enabled','v3_min_turns','v3_idle_minutes','v3_force_turns','v3_allow_forget'],
          scheduleReview:['curation_active_limit','curation_interval_days','curation_batch_size','curation_run_at_hour','curation_run_at_minute'],
          history:['max_history_turns','reflection_history_enabled','rolling_summary_enabled',
            ...this.pid ? ['group_chat_merge_into_history','group_chat_self_recap_max_groups'] : []],
          budget:['v3_max_requests','v3_daily_calls','v3_daily_cost',
            ...this.pid ? [] : ['v3_total_calls','v3_total_cost']],
          cognition:['v3_portrait_enabled','v3_evolution_enabled','v3_evolution_interval','day_summary_enabled',
            ...this.pid ? [] : ['daily_run_at_hour','daily_run_at_minute']],
          technical:['semantic_distance','rolling_summary_interval_turns',
            'rolling_summary_keep_turns','rolling_summary_max_chars','day_summary_max_messages',
            'day_summary_max_conv_chars','v3_page_chars','v3_mandate_page_size']
        };
      },
      dirty() {
        if (!this.snapshot || this.legacyMode) return false;
        try { return !!Object.keys(diff(this.snapshot,this.draft,this.prompts)).length; }
        catch { return true; }
      }
    },
    mounted() {
      window.addEventListener('memory-v3-invalidated',this.invalidate);
      this.load();
    },
    beforeUnmount() {
      clearTimeout(this.saveTimer);
      window.removeEventListener('memory-v3-invalidated',this.invalidate);
      this.serial++;
      if (!this.writing) this.controller?.abort();
    },
    watch: {
      status(value) {
        if (!this.evolutionOnly) return;
        const status = {saving:'saving',saved:'saved',failed:'error'}[value] || '';
        this.$root.setAutoSaveState?.('evolutionMode', status, this.pid);
      },
      locale() { this.promptLang = null; },
      pid() { this.load(); }, generation() { this.load(); }, expectedKey() { this.load(); }
    },
    methods: {
      invalidate(e) {
        if (!this.pid || this.pid !== e.detail?.profileId) return;
        this.cancelAuto();
        this.serial++;
        this.controller?.abort();
        this.snapshot = null;
        this.draft = this.prompts = {};
        this.status = 'conflict';
        this.$emit('invalidated');
      },
      cancelAuto() {
        clearTimeout(this.saveTimer);
        this.saveTimer = null;
        this.queued = false;
        this.writing = null;
      },
      scheduleSave(delay = 0) {
        if (!this.snapshot || this.promptEditor || this.legacyMode || this.status==='conflict') return;
        clearTimeout(this.saveTimer);
        this.saveTimer = null;
        this.queued = true;
        if (!delay) return this.flushAuto();
        if (!this.writing) this.status = 'pending';
        this.saveTimer = setTimeout(() => this.flushAuto(), delay);
      },
      flushAuto() {
        clearTimeout(this.saveTimer);
        this.saveTimer = null;
        if (this.writing) return this.writing;
        if (!this.queued || this.status==='conflict') return;
        this.queued = false;
        if (!this.dirty) { this.status = ''; return; }
        const write = this.save();
        if (!write) return;
        const task = write.then(() => {
          if (this.writing !== task) return;
          this.writing = null;
          if ((this.status==='saved' || this.status==='invalid') && this.queued && !this.saveTimer) return this.flushAuto();
          if (this.status==='conflict' || this.status==='failed') {
            clearTimeout(this.saveTimer);
            this.saveTimer = null;
            this.queued = false;
          }
        });
        this.writing = task;
        return task;
      },
      async leaveWith(action) {
        const pid = this.pid, generation = this.generation, key = this.key;
        if (this.writing || this.queued) {
          await this.flushAuto();
          if (this.dirty || this.status!=='saved' && this.status!=='') return;
        }
        const current = () => !this.$?.isUnmounted && this.pid===pid && this.generation===generation && this.key===key;
        if (!current() || !await this.canLeave() || !current()) return;
        // A synchronous parent navigation can re-enter waitMemorySave via an emitted event.
        this.leaving = true;
        try { return action(); }
        finally { this.leaving = false; }
      },
      async canLeave() {
        return this.status !== 'saving' && (!this.dirty || await window.AppDialog.ask(this, this.l.discard,
          () => [this.pid, this.generation, this.serial, this.key, this.status,
            JSON.stringify(this.draft), JSON.stringify(this.prompts)]));
      },
      async switchEditor() {
        if (this.switching) return;
        this.switching = true;
        try {
          if (!await this.refreshLegacy()) { this.status = 'failed'; return; }
          this.legacyMode = !this.legacyMode;
          if (this.legacyMode) this.status = '';
          else await this.load();
        } catch {
          this.status = 'failed';
        } finally { this.switching = false; }
      },
      setEvolution(mode) {
        this.draft.v3_evolution_enabled = mode !== 'off';
        if (mode !== 'off') this.draft.v3_self_evolution_enabled = mode === 'self';
        this.scheduleSave();
      },
      // Nothing sits above these, so there is no value to fall back to.
      topLevel(k) { return !this.pid || k.startsWith('group_chat_'); },
      dependency(k) {
        const cfg = this.snapshot.effective;
        if ((k.startsWith('semantic_') || k==='v3_auto_rebuild') && !cfg.vector_enabled) return this.l.vectorOff;
        if (k.startsWith('rolling_summary_') && k !== 'rolling_summary_enabled' && !cfg.rolling_summary_enabled) return this.l.rollingOff;
        if (k.startsWith('day_summary_max_') && !cfg.day_summary_enabled) return this.l.summaryOff;
        if (k.startsWith('curation_') && !cfg.v3_allow_forget) return this.l.forgetOff;
        if (k === 'group_chat_self_recap_max_groups' && !cfg.group_chat_merge_into_history) return this.l.groupOff;
        return '';
      },
      load() { this.cancelAuto(); return this.request(); },
      save() {
        if (!this.snapshot || ['saving','conflict'].includes(this.status)) return;
        let changes;
        try { changes = diff(this.snapshot,this.draft,this.prompts); }
        catch { this.status = 'invalid'; return; }
        if (Object.keys(changes).length) return this.request(changes);
      },
      async request(changes) {
        const sent = changes && !this.promptEditor ? {...this.draft} : null;
        const serial = ++this.serial, pid = this.pid, generation = this.generation;
        const current = () => serial === this.serial && pid === this.pid && generation === this.generation;
        this.controller?.abort();
        this.controller = new AbortController();
        const options = {cache:'no-store', signal:this.controller.signal, headers:{}};
        this.status = changes ? 'saving' : 'loading';
        if (!changes) this.snapshot = null;
        try {
          const expected = changes ? this.key : this.expectedKey;
          if (pid && expected) options.headers[header] = expected;
          if (changes) {
            options.method = 'PATCH';
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify({revision:this.snapshot.revision, request_id:crypto.randomUUID(), changes});
          }
          const res = await fetch(this.url,options);
          if (!current()) return;
          if (!res.ok) {
            this.status = res.status === 409 ? 'conflict' : res.status === 422 ? 'invalid' : 'failed';
            return;
          }
          const key = res.headers.get(header), data = await res.json();
          if (!current()) return;
          if ((pid && (!key || data.version?.profile_id !== pid || (expected && key !== expected))) ||
              !data.revision || (changes && (data.status !== 'applied' || data.request_id !== JSON.parse(options.body).request_id))) {
            this.status = 'conflict';
            return;
          }
          if (this.promptEditor && !tasks.every(k=>['zh','en'].every(lang=>data.prompts_by_locale?.[lang]?.[k]?.effective))) {
            this.status='failed';
            return;
          }
          const next = { ...Object.fromEntries(Object.keys(data.effective).map(k => [k,null])), ...fields(data.values) };
          // Preserve edits made while this revision was in flight, including a return to inherit.
          if (sent) for (const k of Object.keys(this.draft)) {
            if (this.draft[k] !== sent[k]) next[k] = this.draft[k];
          }
          this.draft = next;
          const raw = data.values.v3_prompts;
          this.prompts = {};
          if (this.promptEditor) {
            for (const k of tasks) this.prompts[k] = {zh:original(raw,k,'zh'),en:original(raw,k,'en')};
            this.draft = {};
          }
          this.key = key;
          this.snapshot = data;
          this.status = changes ? 'saved' : '';
          if (changes) this.$emit('saved',data);
        } catch {
          if (current()) this.status = 'failed';
        }
      },
      cost,
      format(k) {
        const value = this.snapshot.effective[k];
        if (value == null) return this.l.unlimited;
        if (typeof value === 'boolean') return value ? this.l.on : this.l.off;
        if (k === preset) return value === '__none__' ? this.l.off : value || this.l.active;
        return cost(k) ? '¥' + toYuan(value) : value;
      }
    },
    template: `
      <section class="memory-settings-editor" tabindex="-1" :id="pid ? 'memory-v3-persona' : 'memory-v3-global'">
        <div v-if="!pid && refreshLegacy" class="memory-panel-tabs">
          <button type="button" :class="{active:!legacyMode}" :aria-pressed="!legacyMode" :disabled="switching" @click="legacyMode && leaveWith(switchEditor)">{{ l.title }}</button>
          <button type="button" :class="{active:legacyMode}" :aria-pressed="legacyMode" :disabled="switching || status==='saving'" @click="!legacyMode && leaveWith(switchEditor)">{{ l.legacySettings }}</button>
        </div>
        <fieldset v-if="legacyMode" @change="legacyChoice?.($event)" :disabled="switching || status==='failed'" class="memory-settings-legacy">
          <p role="status" v-if="status==='failed'">{{ l.failed }}</p>
          <slot name="legacy"></slot>
        </fieldset>
        <div v-else :class="{'s-card':!pid}">
        <div v-if="!groups.personaReview && (!pid || snapshot)" class="memory-settings-tools">
          <span class="form-hint"><strong v-if="pid && !groups.personaReview">{{ snapshot.version.engine==='v3' ? l.currentVersion : snapshot.version.engine==='v2' ? l.previousVersion : l.legacySettings }}</strong> {{ l.auto }}</span>
          <button v-if="!pid" type="button" class="s-btn s-btn-secondary" :disabled="switching || status==='saving' || status==='loading'" @click="leaveWith(load)">{{ l.reload }}</button>
          <button type="button" class="s-btn s-btn-secondary" v-if="groups.basics && pid && snapshot" @click="leaveWith(() => $emit('advanced'))">{{ l.advanced }}</button>
          <button type="button" class="s-btn s-btn-secondary" v-if="groups.basics && pid && snapshot && (snapshot.version.engine!=='v3' || snapshot.version.epoch!==0)" @click="leaveWith(() => $emit('preview'))">{{ snapshot.version.engine==='v3' ? l.preview : l.upgradePreview }}</button>
        </div>
        <p role="status" v-if="status && (!snapshot || (pid && snapshot.version.engine !== 'v3'))">{{ l[status] }}</p>
        <p v-if="pid && snapshot && snapshot.version.engine!=='v3'" class="form-hint">{{ l.legacyHint }}</p>
        <slot v-if="snapshot && pid && snapshot.version.engine!=='v3' && $slots['profile-legacy']" name="profile-legacy" :labels="l"></slot>
        <fieldset v-if="snapshot && (!pid || snapshot.version.engine === 'v3')" :disabled="switching"
                  @input="$event.target.tagName==='INPUT' && !$event.isComposing && scheduleSave(500)"
                  @change="$event.target.tagName==='SELECT' && scheduleSave()" style="min-width:0;border:0;padding:0;margin:0">
          <p class="form-hint" v-if="!pid">{{ l.shared }}</p>
          <p class="form-hint" role="status" v-if="snapshot.paused_reason">{{ ['disabled','generation_disabled','model_missing','pricing_unknown','output_unbounded'].includes(snapshot.paused_reason) ? l[snapshot.paused_reason] : l.generationPaused }}</p>
          <component v-for="(keys,group) in groups" :key="group" :is="group==='technical' ? 'details' : 'div'"
                     :class="group==='personaReview' ? 's-card' : 'settings-param-block'">
            <summary v-if="group==='technical'" class="block-header">{{ l[group] }}</summary>
            <div v-else-if="group==='personaReview'" class="s-card-title">
              <pref-fold></pref-fold>{{ l[group] }}
              <settings-save-status :state="$root.settingsSaveState?.('evolutionMode',pid)"></settings-save-status>
            </div>
            <div v-else class="block-header">{{ l[group] }}</div>
            <template v-if="group==='personaReview'">
              <label class="form-field">
                <select class="form-select" :name="'evolution-'+pid" :aria-label="l.personaReview"
                        :value="evolutionMode" @change.stop="setEvolution($event.target.value)">
                  <option value="self">{{ l.evoSelf }}</option>
                  <option value="turns">{{ l.evoTurns }}</option>
                  <option value="off">{{ l.evoOff }}</option>
                </select>
                <span class="form-hint">{{ l[{self:'evoSelfHint',turns:'evoTurnsHint',off:'evoOffHint'}[evolutionMode]] }}</span>
              </label>
              <details v-if="evolutionMode!=='off'" class="evo-check" :open="evolutionNeeds.some(n=>!n.ok)">
                <summary>{{ evolutionNeeds.some(n=>!n.ok) ? l.evoMissing : l.evoNeeds }}</summary>
                <div class="evo-needs">
                  <span v-for="n in evolutionNeeds" :key="n.text" :class="{missing:!n.ok}">{{ n.ok ? '✓' : '✗' }} {{ n.text }}</span>
                  <small v-if="evolutionMode==='self'" class="form-hint">{{ l.evoReflection }}</small>
                </div>
              </details>
            </template>
            <template v-if="group==='scheduleReview'">
              <p class="form-hint">{{ l.scheduleReviewHint }}</p>
              <p v-if="!snapshot.effective.v3_allow_forget" class="form-hint">{{ l.forgetOff }}</p>
            </template>
            <p v-if="group==='budget'" class="form-hint">{{ l.cost }}</p>
            <template v-if="group==='recall'">
              <p class="cog-row" role="status" v-if="recallCounts.every(Number.isSafeInteger)">
                <strong>{{ l.recallTotal }} {{ recallCounts.reduce((a,b)=>a+b,0) }} {{ l.recallUnit }}</strong>
                <span class="form-hint">{{ recallCounts.join(' + ') }}</span>
              </p>
              <p class="form-hint">{{ l.rankHint }}</p>
            </template>
            <p v-if="group==='cognition' && pid" class="form-hint">{{ l.schedule }} · {{ String(snapshot.effective.daily_run_at_hour).padStart(2,'0') }}:{{ String(snapshot.effective.daily_run_at_minute).padStart(2,'0') }}</p>
            <label v-for="k in keys" :key="k" class="param-row mem-cfg-item">
              <span class="param-label">{{ l[k] }}
                <small v-if="k==='extraction_llm_preset'" class="form-hint">{{ snapshot.model.model || l.unknown }} · {{ snapshot.model.strict ? l.strict : l.count }} · {{ l.pricing }} {{ snapshot.model.pricing_configured ? l.ready : l.unknown }}</small>
                <small v-if="k==='v3_allow_forget'" class="form-hint">{{ l.forgetHint }}</small>
                <small v-if="k==='enabled'" class="form-hint">{{ l.hint }}</small>
                <small class="form-hint">{{ l.effective }} · {{ format(k) }}{{ typeof snapshot.effective[k]==='boolean' && topLevel(k) ? '' : ' · ' + l[snapshot.sources[k]] }}</small>
                <small v-if="group!=='scheduleReview' && dependency(k)" class="form-hint">{{ dependency(k) }}</small>
                <small v-if="k==='reflection_history_enabled'" class="form-hint">{{ l.reflectionHint }}</small>
                <small v-if="k==='group_chat_merge_into_history'" class="form-hint">{{ l.groupHint }}</small>
                <small v-if="k==='topic_directory_limit'" class="form-hint" style="display:block">{{ l.topicHint }}</small>
                <small v-if="k==='diary_recent_days'" class="form-hint" style="display:block">{{ l.recallHint }}</small>
                <small v-if="k==='vector_enabled'" class="form-hint" style="display:block">{{ l.vectorHint }}</small>
                <small v-if="k==='v3_auto_rebuild'" class="form-hint" style="display:block">{{ l.rebuildHint }}</small>
              </span>
              <select v-if="k==='extraction_llm_preset'" class="form-select" :name="k" v-model="draft[k]">
                <option :value="null">{{ pid ? l.inherit : l.default }}</option>
                <option value="">{{ l.active }}</option><option value="__none__">{{ l.off }}</option>
                <option v-if="draft[k] && draft[k]!=='__none__' && !snapshot.presets.includes(draft[k])" :value="draft[k]" disabled>{{ draft[k] }}</option>
                <option v-for="p in snapshot.presets" :key="p" :value="p">{{ p }}</option>
              </select>
              <select v-else-if="typeof snapshot.effective[k]==='boolean' && topLevel(k)" class="form-select" :name="k"
                :value="String(draft[k] ?? snapshot.effective[k])" @change="draft[k]=$event.target.value==='true'">
                <option value="true">{{ l.on }}</option><option value="false">{{ l.off }}</option>
              </select>
              <select v-else-if="typeof snapshot.effective[k]==='boolean'" class="form-select" :name="k" v-model="draft[k]">
                <option :value="null">{{ k==='v3_allow_forget' ? l.forgetInherit : l.inherit }}</option>
                <option :value="true">{{ l.on }}</option><option :value="false">{{ l.off }}</option>
              </select>
              <input v-else class="seg-num-input" :name="k" :inputmode="cost(k) || k==='semantic_distance' ? 'decimal':'numeric'" v-model="draft[k]" :placeholder="pid && !k.startsWith('group_chat_') ? l.inherit : l.default">
            </label>
            <template v-if="group==='vectors'">
              <button v-if="pid" type="button" class="s-btn s-btn-secondary" @click="leaveWith(() => $emit('rebuild'))">{{ l.rebuild }}</button>
              <p v-else class="form-hint">{{ l.singleProfile }}</p>
            </template>
          </component>
          <div v-show="groups.personaReview ? ['invalid','conflict','failed'].includes(status) : dirty || status" class="memory-settings-actions">
            <button v-if="dirty && status==='failed'" type="button" class="s-btn s-btn-secondary" @click="scheduleSave()">{{ l.retry }}</button>
            <span role="status" v-if="status && !(dirty && status==='saved')">{{ l[status] }}</span>
          </div>
        </fieldset>
        </div>
      </section>`
  };
  // Both editors use the same versioned API. The prompt editor submits only
  // language-specific changes and never serializes unrelated memory settings.
  const editor = {
    ...component,
    data:()=>({...component.data(),promptEditor:true,prompts:Object.fromEntries(tasks.map(k=>[k,{}]))}),
    computed:{
      ...component.computed,
      rules(){return this.snapshot?.prompts_by_locale?.[this.language] || this.snapshot?.prompts || {};}
    },
    methods:{
      ...component.methods,
      resetLabel(k,p){
        if(k==='management' && this.restoreManagement) return this.l.restoreLegacy;
        if(this.pid) return this.l.reset;
        return p.previous ? this.l.usePrevious : this.l.resetDefault;
      },
    },
    template:`
      <section class="memory-rules" :aria-label="l.prompts">
        <div class="memory-rules-head">
          <label>{{ l.language }}
            <select class="form-select" :value="language" @change="promptLang=$event.target.value">
              <option value="zh">中文</option><option value="en">English</option>
            </select>
          </label>
          <span class="form-hint">{{ l.languageHint }}</span>
        </div>
        <p v-if="snapshot && pid && snapshot.version.engine!=='v3'" class="form-hint">{{ l.classicNote }}</p>
        <fieldset v-if="snapshot" :disabled="status==='saving'">
          <details v-for="(p,k) in rules" :key="k" class="memory-rule" :data-rule="k">
            <summary>{{ k==='organize'?l.legacy:l[k] }} <small>{{ l[p.source] }}</small></summary>
            <strong v-if="k==='organize'">{{l.organize}}</strong>
            <p class="form-hint">{{ k==='mandates'?l.mandateHint:l[k+'Hint'] }}</p>
            <details v-if="p.merged">
              <summary>{{ l.merged }}</summary>
              <p style="white-space:pre-wrap">{{ p.merged }}</p>
              <button type="button" class="s-btn s-btn-secondary" @click="prompts[k][language]=p.merged">{{ l.useMerged }}</button>
            </details>
            <p v-if="p.merged" class="form-hint">{{ l.mergeHint }}</p>
            <label>{{l.edit}}
              <textarea class="form-input" rows="7" :key="language" :name="'v3_prompts.'+k+'.'+language"
                v-model="prompts[k][language]" :placeholder="p.inherited"></textarea>
            </label>
            <div class="memory-rules-head">
              <details>
                <summary>{{ l.effective }}</summary>
                <p style="white-space:pre-wrap">{{ p.effective }}</p>
              </details>
              <button type="button" class="s-btn s-btn-secondary" v-if="!prompts[k][language]" @click="prompts[k][language]=p.effective">{{ l.copyRule }}</button>
              <button type="button" class="s-btn s-btn-secondary" v-else @click="prompts[k][language]=''">{{ resetLabel(k,p) }}</button>
            </div>
          </details>
        </fieldset>
        <div class="memory-rules-head" v-if="dirty || status">
          <button v-if="dirty" type="button" class="s-btn s-btn-primary" :disabled="status==='saving'||status==='conflict'" @click="save">{{l.saveRules}}</button>
          <span v-if="status && !(dirty && status==='saved')" role="status">{{status==='saved'?l.savedRules:l[status]}}</span>
          <button v-if="['failed','conflict'].includes(status)" type="button" class="s-btn s-btn-secondary" @click="leaveWith(load)">{{l.reload}}</button>
        </div>
      </section>`
  };
  if (typeof window !== 'undefined') {
    const components=window.SK_COMPONENTS ||= {};
    components['memory-v3-settings']=component;
    components['memory-task-prompts']=editor;
  }
  if (typeof module !== 'undefined') module.exports = {fromYuan,toYuan,component,editor,strings,diff};
})();
