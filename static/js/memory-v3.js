/* Memory browser. Version keys scope responses, never grant access. */
const MemoryV3 = window.MemoryV3 = (() => {
  'use strict';
  const header = 'X-Memory-Version';
  const enc = encodeURIComponent;
  const base = pid => getBaseUrl() + '/memory/' + enc(pid);
  const eventName = 'memory-v3-invalidated';
  const notify = (profileId,receipt) => {
    if (typeof profileId === 'string' && profileId)
      window.dispatchEvent(new CustomEvent(eventName, {detail:{profileId,receipt}}));
  };
  let channel, migrationPreview;
  try {
    channel = new BroadcastChannel(eventName);
    channel.onmessage = event => notify(event.data);
  } catch {
    window.addEventListener('storage', event => {
      if (event.key === eventName && event.newValue) notify(event.newValue);
    });
  }
  function invalidate(profileId,receipt) {
    notify(profileId,receipt);
    if (channel) channel.postMessage(profileId);
    else try {
      localStorage.setItem(eventName,profileId);
      localStorage.removeItem(eventName);
    } catch { /* The server fence also applies without cross-tab messaging. */ }
  }
  // fetch() rejects with a TypeError only when nothing answered at all.
  function connect(url,options) {
    return fetch(url,options).catch(e => { throw e instanceof TypeError ? Error('offline') : e; });
  }
  async function resolve(pid,signal) {
    const res = await connect(base(pid)+'/version',{cache:'no-store',signal});
    if (!res.ok) throw Error('stale');
    const key = res.headers.get(header);
    const {version:v} = await res.json();
    if (!key || v?.profile_id !== pid || !['classic','v2','v3'].includes(v.engine) ||
        typeof v.profile_instance !== 'string' || !v.generation || !Number.isSafeInteger(v.epoch) ||
        v.epoch < 0 || (v.engine === 'v3' && !v.profile_instance)) throw Error('stale');
    return Object.freeze({key,version:Object.freeze(v),signal});
  }

  // Scope the listener to the app, including when only the settings form is open.
  (SettingsMixin.mixins ??= []).push({
    mounted() { window.addEventListener(eventName,this.memoryInvalidated); },
    beforeUnmount() {
      window.removeEventListener(eventName,this.memoryInvalidated);
      this.memoryProbe?.abort();
    },
    watch: {
      settingsOpen(open) {
        if (open || !this.isMemoryBrowser) return;
        this.releaseMemoryBrowser();
      },
      isMemoryBrowser(open) { if (!open) this.releaseMemoryBrowser(); },
    },
    methods: {
      releaseMemoryBrowser() {
        if (this.memoryProbe) this.selectMemoryProfile(this.memoryProfileId,true);
      },
      memoryInvalidated({detail}) {
        if (this.memoryProfileId !== detail.profileId) return;
        const reviewing = !!this.$refs?.memoryCenter?.migration;
        this.selectMemoryProfile(detail.profileId,true);
        if (reviewing && detail.receipt?.upgrade) this.memoryStart='advanced';
        if (reviewing && detail.receipt?.binding)
          this.memoryStart = detail.receipt.vectorStart || 'migration';
        if (detail.receipt?.message) this.showToast(detail.receipt.message,detail.receipt.type);
        if (this.settingsOpen && this.isMemoryBrowser)
          this.$nextTick(() => {
            if (this.settingsOpen && this.isMemoryBrowser && this.memoryProfileId === detail.profileId)
              this.loadMemoryData(detail.profileId);
          });
      },
    },
  });

  const labels = {
    overview:['整理状态','Activity'],vectors:['语义向量','Vectors'],old:['遗忘审阅','Review'],audits:['审阅历史','Reviews'],topics:['主题记忆','Topics'],days:['随记','Diary'],jobs:['整理历史','Runs'],advanced:['维护','Maintenance'],
    delete:['删除','Delete'],prune:['清理失效索引','Clean obsolete entries'],unarchive:['恢复','Unarchive'],audit:['审阅详情','Review details'],empty:['没有符合条件的记忆','No eligible entries'],
    events:['事实','Facts'],pinned:['珍藏','Pinned'],diaries:['随记篇数','Diary entries'],facts:['事实库','Facts'],
    low_value:['旧版审阅归档','Archived by prior review'],legacy_forgotten:['旧版遗忘','Legacy exclusion'],
    merged:['已合并','Merged'],
    active:['活跃','Active'],consolidated:['归纳明细','Consolidated'],archived:['已归档','Archived'],all:['全部','All'],
    applied:['已应用','Applied'],completed:['已完成','Completed'],idle:['没有待处理内容','Nothing pending'],
    partial:['部分完成','Partially complete'],paused_budget:['预算暂停','Budget paused'],paused_no_progress:['无进展，已暂停','Paused without progress'],
    pending:['未运行','Not run'],running:['处理中','Running'],interrupted:['已中断','Interrupted'],failed:['失败','Failed'],
    busy:['已有任务运行','Already running'],disabled:['已关闭','Disabled'],cancelled:['已取消','Cancelled'],withdrawn:['已撤回','Withdrawn'],
    unchanged:['无变化','Unchanged'],paused:['已暂停','Paused'],rejected:['已拒绝','Rejected'],skipped:['已跳过','Skipped'],
    source_denied:['未获来源授权','Source access denied'],external_effect:['涉及外部操作','External effect'],
    already_undone:['已撤销','Already undone'],incomplete_receipt:['回执不完整','Incomplete receipt'],job_not_ready:['任务未就绪','Run not ready'],
    stale_revision:['内容已更新','Revision changed'],conflict:['有冲突','Conflict'],unknownValue:['未知','Unknown'],
    stale:['版本或内容已变化，请刷新后重新操作。','Memory changed. Refresh before trying again.'],
    file_in_use:['记忆文件正被占用。请关闭占用文件的程序，刷新后重试。','A memory file is in use. Close the app using it, then refresh and try again.'],
    denied:['未获授权或内容不可用。','Access denied or content unavailable.'],
    offline:['连不上 Shikigami 后台程序，可能没有运行。请重新打开应用，再点刷新。记忆没有丢失。','Shikigami is not responding and may not be running. Reopen the app, then refresh. Your memories are safe.'],
    unavailable:['暂时无法核验结果，请刷新。','Cannot verify the result. Please refresh.'],
    invalid:['内容无效，请检查。','Invalid content. Please check the details.'],unpriced:['未配置计价','Pricing not configured'],
    migrate:['迁移预览','Migration preview'],rollback:['回退影响','Rollback impact'],restore:['恢复演练','Restore drill'],
    blockers:['阻止切换的原因','Switch blocked by'],backup:['普通备份','Ordinary backup'],
    create:['创建完整恢复点','Create full restore point'],verify:['演练并核验','Rehearse and verify'],
    verified:['演练通过','Drill passed'],unverified:['尚未通过演练','Drill not verified'],
    trial:['切换到 V3 试用','Switch to V3'],returnEngine:['切回原引擎','Return to original engine'],
    rehearsal_required:['请先创建恢复点并通过演练。','Create a restore point and pass the drill first.'],
    incomplete_inventory:['清点不完整，无法安全切换。','Inventory incomplete. Switching is blocked.'],
    incomplete_backup:['普通备份不完整，请核查后重试。','The ordinary backup is incomplete. Check it before retrying.'],
    unbound_profile:['首次创建恢复点将绑定当前人格，并刷新已打开的记忆页面。','The first restore point binds this profile and refreshes open memory pages.'],
    legacy_uncovered:['旧版仍有未处理的输入。','Some input remains unprocessed by the previous engine.'],
    legacy_vector_inventory_unavailable:['无法核验旧向量清单。','The old vector index could not be verified.'],
    legacy_vector_mismatch:['部分旧记忆没有匹配的有效向量。','Some old memories have no matching valid vector.'],
    unattributed:['部分旧记忆没有附带原话。','Some old memories have no original messages attached.'],
    removed:['包含已移除的记录。','Includes removed records.'],
    pending_action:['仍有操作待核实。','Some actions still await verification.'],
    cognition_left_behind:['新版的用户画像和角色自己写的人设不会带回旧版，再次升级也不会恢复。想保留请先复制。','The portrait and any persona the character wrote stay behind. Upgrading again does not bring them back. Copy them first to keep them.'],
    restricted_edit:['部分修改受来源权限限制。','Source permissions restrict some edits.'],
    unverified_edit:['部分更正尚未核实。','Some corrections remain unverified.'],
    legacy_changed:['旧库已变化，无法直接回退。','The original store changed. Rollback is blocked.'],
    unverified_return:['无法核实回退所需的记录。','The records required for rollback could not be verified.'],
    scope:['影响范围','Scope'],consequences:['后果','Consequences'],warnings:['警告','Warnings'],
    undo:['撤销变更','Undo change'],undoRun:['撤销整次整理','Undo run'],merge:['合并主题','Merge topics'],
    restoreVersion:['恢复旧版','Restore version'],recover:['恢复记忆','Recover memory'],
    changes:['实际变更','Changes'],conflicts:['冲突','Conflicts'],decisions:['原决定','Decisions'],rejections:['拒绝原因','Rejections'],
    receipts:['工作区回执','Workspace receipts'],usage:['调用与费用','Usage and cost'],
    add:['新增','Add'],update:['更新','Update'],reinforce:['强化','Reinforce'],link:['关联','Link'],
    consolidate:['归纳','Consolidate'],archive:['归档','Archive'],keep:['保留','Keep'],forget:['遗忘','Forget'],
    repair:['远程重建索引','Rebuild index remotely'],localRepair:['本地重建索引','Rebuild index locally'],
    rebuild:['重建索引','Rebuild index'],
    remoteDisclosure:['将把有效记忆、主题及总结发送给配置的嵌入服务，可能产生费用。','This will send active memories, topics and summaries to the configured embedding service and may incur charges.'],
    resume:['继续整理','Resume'],manual:['手动整理','Run now'],
    discarded:['预览已丢弃','Preview discarded'],
    classification:['重新整理全部活跃记忆','Reclassify all active memories'],
    page_capacity:['单页放不下，请检查单页字符设置、主题目录和过长记录。增加费用额度无效。','Page too small. Check the page character limit, topic list and long entries. Increasing the budget will not help.'],
    partial_assignment:['模型漏分了部分记忆，已保存完成项。请确认后继续。','Some assignments were missing. Completed items are saved. Confirm to continue.'],
    daily_calls:['今日请求次数已用完，次日可继续。','Daily call limit reached. Resume tomorrow.'],
    daily_amount:['今日剩余金额不足，请核对预留费用或次日继续。','Insufficient daily funds. Check reservations or resume tomorrow.'],
    rate_unknown:['缺少可信费率或用量上限，请检查模型计价和输出设置。','Check model rates and output limits before resuming.'],
    budget_denied:['请求未获批准，请检查费用账本与模型设置。','Request denied. Check usage and model settings.'],
    organize:['整理旧记忆主题','Organize old memories'],
    backfill:['核验并恢复旧库索引','Verify and restore the legacy index'],
    remote_pending:['远程索引待重建，请前往维护','Remote index pending. Rebuild it in Maintenance.'],
    needsReview:['需模型整理','Need model review'],
    covered:['已归入主题','Assigned to topics'],
    max_requests:['已达本次请求上限，可确认后继续','Run request limit reached. Confirm to continue.'],
    budget_or_capacity:['请检查预算、计价和单页容量','Check the budget, pricing and page capacity.'],
    page_failed:['本页整理失败，请核对记忆模型设置后重试','Page failed. Check the memory model settings and retry.'],
    pin:['珍藏','Pin'],unpin:['取消珍藏','Unpin'],correct:['纠正','Correct'],versions:['旧版','Versions'],
    timeline:['事件时间线','Timeline'],recovery:['恢复区','Recovery'],history:['聊天记录','Chat history'],
    summary:['旧版客观摘要','Earlier objective summary'],diary:['日摘要 · 随记','Daily diary'],user:['用户','User'],assistant:['助手','Assistant'],
    ready:['就绪','Ready'],unavailable_index:['索引不可用','Index unavailable'],enabled:['已启用','Enabled'],
    degraded:['索引不完整','Index degraded'],untrusted_remote:['远程索引未获信任','Untrusted remote index'],
    local:['本地','Local'],none:['无','None'],single:['单聊','Direct chat'],blocked:['已阻止','Blocked'],
    topic_merge:['合并主题','Merge topics'],undone:['已撤销','Undone'],
    merges:['合并历史','Merge history'],
    request_limit:['已达请求上限','Request limit reached'],timeout:['请求超时','Request timed out'],
    revoked:['授权已撤销','Authorization revoked'],scope_changed:['记忆、权限或设置已变化，请刷新后重新预览。','Memory, permissions or settings changed. Refresh and preview again.'],
    unknown_outcome:['已暂停，可能已计费。请先核对用量，再决定是否重试。','Paused. Charges may apply. Check usage before retrying.'],no_progress:['无进展','No progress'],
    reserved:['已预留','Reserved'],sending:['发送中','Sending'],settled:['已结算','Settled'],
    ledger_unavailable:['无法读取费用账本','Ledger unavailable'],day:['日摘要','Daily summary'],
    portrait:['用户画像','User portrait'],evolution:['人格演化','Persona evolution'],anchor:['核心锚点','Core anchor'],
    management:['记忆管理','Memory management'],maintenance:['记忆维护','Maintenance'],
    write:['写入','Write'],mandates:['委托','Commitments'],delivering:['正在交付','Delivering'],
    reassessed:['已重新评估，保留原记忆','Reassessed and kept'],
    check_mandate:['检查长期委托','Check commitment'],record:['记录','Record'],
    unknown_specialist:['不支持此类处理','Unsupported processing task'],
    cognition_unavailable:['认知更新暂不可用','Cognitive updates unavailable'],
    invalid_cognition:['认知更新内容无效','Invalid cognitive update'],
    profile_changed:['人格已更改，请刷新。','Profile changed. Please refresh.'],
    budget:['预算限制','Budget limit'],search:['搜索','Search'],
    missing_target_or_revision:["整理提议缺少目标记忆或版本，未写入。", "The target memory or its version is missing. The proposal was not applied."],
    'Source already belongs to another event':['该来源已归属其他事件','Source already belongs to another event'],
    items_for_review:['未写入的提议已留在任务详情中供复核，后续整理照常进行。','Rejected proposals are in the job details for review. Later runs can proceed.'],
    manual_limit:['本次预算已用完，需手动继续，不会自动重试。','This run reached its limit. Resume manually. No automatic retries.'],
    work_deferred:['已按你的选择搁置本页剩余工作，保留已写入的记忆。本次搁置未调用模型。','Remaining work on this page was set aside. Saved memories are retained. No model was called to set it aside.'],
    ineligible_review:["该记忆不符合本次审阅条件，请检查是否仍有效、可见且有必要的来源依据。", "This memory cannot be reviewed. Check that it is active, visible and has the required sources."],
    outside_review:["目标不在本次审阅范围内", "Memory outside this review"],
    forget_disabled:["未开启自主遗忘", "Autonomous forgetting is off"],
    inactive_target:["目标记忆已失效", "Memory no longer active"],
    protected:["该记忆受保护", "Protected memory"],
    unknown_target:["找不到目标记忆，请刷新。", "Memory not found. Please refresh."],
    unknown_reference:["找不到引用的记录", "Referenced record not found"],
    unknown_operation:["不支持此操作", "Unsupported action"],
    unknown_job:["找不到整理任务", "Run not found"],
    unknown_change:["找不到这次变更", "Change not found"],
    not_found:["找不到记录，请刷新。", "Record not found. Please refresh."],
    invalid_members_or_revisions:["成员记忆或版本信息无效", "Invalid memories or versions"],
    missing_user_evidence:["缺少用户原话作为依据", "Missing supporting user message"],
    missing_evidence:["缺少来源依据", "Supporting source missing"],
    missing_exact_quote:["缺少准确的原文引用", "Exact source quote missing"],
    ambiguous_quote:["原文引用匹配多处", "Quote matches multiple passages"],
    invalid_quote_start:["引用位置无效", "Invalid quote position"],
    full_source_required:["需要完整来源", "Full source required"],
    source_changed:["来源已更改，请重新核对。", "Source changed. Check it again."],
    invalid_source:["来源无效", "Invalid source"],
    invalid_source_time:["来源时间无效", "Invalid source timestamp"],
    mismatched_reference:["引用与来源不符", "Reference does not match the source"],
    incompatible_provenance:["来源不兼容，无法合并", "Incompatible sources prevent merging"],
    subject_mismatch:["记忆主体不一致", "Memory subjects differ"],
    invalid_subject:["记忆主体无效", "Invalid memory subject"],
    date_conflict:["日期冲突", "Conflicting dates"],
    unverified_date:["日期尚未核实", "Date not verified"],
    future_completion:["未来事件不能标为已完成", "A future event cannot be marked complete"],
    existing_event:["事件已存在", "Event already exists"],
    metrics_require_occurrence:["记录数值需要对应的事件", "Measurements require an event"],
    invalid_metrics:["数值记录无效", "Invalid measurements"],
    invalid_topics:["主题无效", "Invalid topics"],
    invalid_weight:["记忆权重无效", "Invalid memory weight"],
    invalid_protection:["保护设置无效", "Invalid protection setting"],
    invalid_kind:["记录类型无效", "Invalid record type"],
    invalid_group:["分组无效", "Invalid group"],
    invalid_review:["审阅结果无效", "Invalid review result"],
    invalid_job_id:["任务标识无效", "Invalid run identifier"],
    invalid_fields:["操作字段无效", "Invalid action fields"],
    unexpected_fields:["操作包含不支持的字段", "Unsupported action fields"],
    missing_summary:["缺少摘要", "Summary missing"],
    operation_conflict:["操作冲突", "Conflicting actions"],
    same_target:["选择了相同的目标", "Same target selected twice"],
    unconfirmed:["尚未确认", "Not confirmed"],
    group_rolled_back:["同组操作失败，已撤回本组更改", "Group changes reverted after an action failed"],
    no_change:["内容未变化", "No change"],
    replay:["已处理过，未重复执行", "Already processed"],
    review:["记忆审阅", "Memory review"],
    duplicate_request:["重复请求", "Duplicate request"],
    duplicate:["重复记录", "Duplicate entry"],
    in_progress:["正在处理", "In progress"],
    stale_page:["本页内容已变化，请刷新。", "Page changed. Please refresh."],
    stale_engine:["记忆引擎已切换，请刷新。", "Memory engine changed. Please refresh."],
    invalid_decision:["模型返回的整理决定无效", "Invalid memory decision from the model"],
    awaiting_decision:["等待整理决定", "Awaiting a decision"],
    specialist_pending:["等待专项处理", "Additional processing pending"],
    specialist_unavailable:["专项处理暂不可用", "Additional processing unavailable"],
    commitments_unavailable:["长期委托暂不可用", "Commitments unavailable"],
    entry_unverified:["记录尚未核实", "Entry not verified"],
    invalid_skip:["跳过记录的决定无效", "Invalid decision to skip an entry"],
    unrelated:["与委托无关", "Unrelated to the commitment"],
    insufficient_evidence:["依据不足", "Insufficient evidence"],
    transport_budget:["请求受预算限制，请检查额度和计价。", "Request limited by budget. Check limits and pricing."],
    invalid_usage:["用量数据无效", "Invalid usage data"],
    model_mismatch:["实际模型与设置不符", "Model differs from settings"],
    invalid_response:["模型响应格式异常", "Invalid model response format"],
    content_filter:["模型服务过滤了输出", "Output filtered by the model provider"],
    empty_response:["模型未返回正文", "The model returned no text"],
    response_truncated:["模型输出达到长度限制", "The response reached the length limit"],
    provider_interrupted:["模型服务中断了生成", "Generation interrupted by the model provider"],
    settlement_failed:["用量结算失败，请先核对账本。", "Settlement failed. Check usage first."],
    network_error:["网络请求失败，请检查连接。", "Network request failed. Check your connection."],
    step_failed:["整理步骤失败，请检查任务详情。", "Processing failed. Check run details."],
    manual_repair_required:["请手动重建索引", "Rebuild the index manually"],
    daily_cost:["每日金额已达上限或有费用待结算", "Daily cost limit reached or charges pending"],
    auto:["自动", "Automatic"],
    preview:["预览", "Preview"],
    deleted:["已删除", "Deleted"],
    fact:["事实", "Fact"],
    topic:["主题", "Topic"],
    self:["角色", "Character"],
    third_party:["第三方", "Third party"],
    shared:["共同经历", "Shared"],
    group:["群聊", "Group chat"],
    system:["系统", "System"],
    proposed:["待批准", "Awaiting approval"],
    updated:["已更新", "Updated"],
    skip:["跳过", "Skip"],
    commitment:["长期委托", "Commitment"],
    invalid_entry:['记录无效','Invalid entry'],ambiguous_entry:['记录不明确','Ambiguous entry'],
    group_conflict:['分组冲突','Group conflict'],outside_scope:['超出范围','Outside scope'],
    missing_disposition:['缺少处理决定','Missing decision'],stale_entry:['记录已更改','Entry changed'],
    expired:['已到期','Expired'],forgotten:['已遗忘','Forgotten'],allowed:['获准','Allowed'],eligible:['可召回','Eligible'],
  };
  const pages = ['topics','facts','vectors','days','history','advanced'];
  const lists = ['old','audits','vectors','topics','merges','timeline','facts','versions','jobs','days','recovery','history'];
  const components = window.SK_COMPONENTS ??= {};
  if(window.MemoryEntries) components['memory-entries']=window.MemoryEntries;
  if(window.MemoryHistory) components['memory-history']=window.MemoryHistory;
  const localized = {
    lang(zh,en) { return this.locale === 'en' ? en : zh; },
    label(code) {
      const text = typeof code === 'string' ? code.trim() : '';
      const pair = labels[text] || labels[text.toLowerCase()];
      return Array.isArray(pair) ? this.lang(...pair) : text ? this.lang('未提供可显示的说明，请刷新后核对。','No details available. Refresh to check again.') : '—';
    },
    when(ts) { return Number.isFinite(ts) ? new Date(ts*1000).toLocaleString(this.locale==='en'?'en-GB':'zh-CN') : '—'; },
    money(n) {
      if (!Number.isSafeInteger(n) || n < 0) return this.label('unknownValue');
      const s=String(n).padStart(10,'0'), fraction=s.slice(-9).replace(/0+$/,'');
      return '¥'+s.slice(0,-9)+(fraction?'.'+fraction:'');
    },
  };
  // History can contain either a model explanation or a machine reason.
  function reviewReason(reason,locale) {
    const value=typeof reason==='string' ? reason.trim() : '';
    if (!value || /^(unknown|未知)$/i.test(value) || Object.hasOwn(labels,value) ||
        /^[a-z0-9]+(?:_[a-z0-9]+)+$/i.test(value))
      return localized.label.call({locale,lang:localized.lang},value || 'unavailable');
    return value;
  }
  components['memory-v3-sources'] = {
    props:['sources','locale'],methods:localized,
    template:`<details v-if="sources?.length" class="mv3-sources">
      <summary>{{ lang('查看来源','Sources') }} · {{ sources.length }}</summary>
      <div v-for="(source,i) in sources" :key="i">
        <template v-if="source.allowed === true">
          <small>{{ label('allowed') }} · {{ label(source.source) }} {{ source.id }} · {{ label(source.speaker_role) }} · {{ when(source.timestamp) }}</small>
          <blockquote v-if="source.quote">{{ source.quote }}</blockquote>
        </template>
        <small v-else>{{ label('source_denied') }} · {{ label(source.reason) }}</small>
      </div>
    </details>`,
  };

  components['memory-v3-center'] = {
    computed:{
      center(){return this;},
      topicMatches() {
        const rows=this.result?.items || [];
        const q=this.query.trim().toLowerCase();
        return q ? rows.filter(row=>[row.content,...row.before,...row.after,...row.aliases]
          .some(text=>text.toLowerCase().includes(q))) : rows;
      },
      listsPage(){return lists.includes(this.route.kind);},
      maintenanceHint() {
        const sections = {
          advanced: ['找不到记忆时，在这里检查检索索引、备份和恢复点。重建索引可能调用模型并产生费用。','If memories are missing, check the search index, backups and restore points. Rebuilding the index may incur model charges.'],
          overview: ['想知道新消息有没有被整理？查看最近一次处理、积压数量和剩余额度。','Check when new messages were last processed, the backlog and remaining budget.'],
          jobs: ['查某次整理写入或修改了什么。打开记录可查看详情和可撤销的变更。','Inspect what a run added or changed and see which changes can be undone.'],
          old: ['查看哪些旧记忆需要重新评估。开始审阅前先检查范围和费用。','See which older memories need reassessment. Check the scope and cost before starting a review.'],
          audits: ['回看之前的遗忘审阅，了解哪些记忆被保留或归档以及原因。','Review earlier decisions to keep or archive memories and the reasons behind them.'],
        };
        return this.lang(...(sections[this.route.page] || sections.advanced));
      },
      maintenance(){return ['advanced','recovery','jobs','overview','old','audits','audit'].includes(this.route.page);}
    },
    props:['scope','locale','start'],emits:['identity','refresh'],
    data() {
      return {pages,stats:null,route:{page:'facts'},result:null,notice:null,error:'',busy:false,saving:false,
        controller:null,confirmation:null,migration:null,edit:null,mergeSource:null,mergeUndo:null,
        query:'',topicOffset:0,state:'all',date:'',backstack:[],focusOrigin:null};
    },
    watch:{
      // Load migration progress only on demand in Maintenance.
      async result(page) {
        if (!page || !this.controller || this.route.kind!=='advanced') return;
        const signal=this.controller.signal;
        page.loadingOverview=true;
        try {
          const overview=await this.request('overview',signal);
          if (this.current(signal) && page===this.result) {
            page.overview=overview;
            this.stats={...overview.counts,...overview.inventory};
          }
        } catch(e) {
          if (!this.current(signal) || page!==this.result) return;
          if (['stale','denied'].includes(e.message)) this.fail(e,signal);
          else page.overviewError=true;
        } finally {
          if (this.current(signal) && page===this.result) page.loadingOverview=false;
        }
      },
    },
    mounted() {
      this.scope.signal.addEventListener('abort',this.expire,{once:true});
      if (this.scope.version.engine !== 'v3') {
        const vectors=this.start==='migration-vectors:'+this.scope.key;
        if (vectors || ['migration','advanced'].includes(this.start)) this.migrate('migrate',null,vectors);
        return;
      }
      if (this.start === 'repair') {
        return this.go('advanced').then(() => {
          if (this.route.kind==='advanced' && this.result) this.reviewRepair(true);
        });
      }
      if (this.start === 'migration') {
        this.go('advanced').then(() => {
          if (this.route.kind==='advanced' && this.result) this.migrate('rollback');
        });
        return;
      }
      const page = {maintenance:'advanced',summaries:'days'}[this.start] || this.start;
      this.go([...pages,'overview','jobs'].includes(page)?page:'topics');
    },
    beforeUnmount() {
      this.scope.signal.removeEventListener('abort',this.expire);
      this.expire();
    },
    methods:{
      ...localized,
      enc,
      rows(value) { return Array.isArray(value)?value:value?[value]:[]; },
      jobCounts(job) {
        const counts=[];
        if (job.review_count || job.status==='paused_no_progress') counts.push(this.lang('已应用','Applied')+' '+(job.applied_count??0));
        if (job.review_count) counts.push(this.lang('待复核','For review')+' '+job.review_count);
        if (job.read_count) counts.push(this.lang(job.deferred?'已搁置补查':'待补查',job.deferred?'Reads set aside':'Pending reads')+' '+job.read_count);
        if (job.remaining_count) counts.push(this.lang(job.deferred?'已搁置待办':'待办',job.deferred?'Tasks set aside':'Pending tasks')+' '+job.remaining_count);
        if (job.cognition_count) counts.push(this.lang(job.deferred?'已搁置认知任务':'待处理认知任务',job.deferred?'Cognition tasks set aside':'Pending cognition tasks')+' '+job.cognition_count);
        if (job.continued) counts.push(this.lang(job.deferred?'已搁置继续请求':'模型请求继续',job.deferred?'Continuation set aside':'Model requested another step'));
        return counts.length?' · '+counts.join(' · '):'';
      },
      logLine(row) {
        if (!row || typeof row!=='object') return '—';
        const fields=[row.op,row.status,row.reason,row.purpose,row.state].filter(Boolean).map(v=>this.label(v));
        if (row.id) fields.push(row.id);
        if (row.version!=null) fields.push('v'+row.version);
        if (row.input_tokens!=null) fields.push(this.lang('输入','Input')+' '+row.input_tokens);
        if (row.output_tokens!=null) fields.push(this.lang('输出','Output')+' '+row.output_tokens);
        if (row.reasoning_tokens!=null) fields.push(this.lang('推理','Reasoning')+' '+row.reasoning_tokens);
        if (row.elapsed_ms!=null) fields.push(row.elapsed_ms+' ms');
        if (row.calls!=null) fields.push(row.calls+' '+this.lang('次','calls'));
        if ('cost' in row) fields.push(this.money(row.cost));
        return fields.join(' · ') || '—';
      },
      relatedText(items) { return items.map(v=>v.name||v.id||v).join(' · '); },
      amount(budget,key) { return this.money(budget.pricing_configured ? budget[key] : null); },
      async showFacts(state) {
        if(this.saving || this.busy || (this.edit && !await this.discard()))return;
        this.backstack=[];
        this.mergeSource=null;
        return this.load({page:'facts',kind:'facts',path:'facts',state});
      },
      repairLabel(provider) {
        return this.label(provider==='local'?'localRepair':!provider || provider==='none'?'rebuild':'repair');
      },
      reviewRepair(requireReview=false) {
        const {can_repair,revision,vector_provider:provider}=this.result || {};
        if (!can_repair || !revision || !provider || provider==='none' || this.confirmation ||
            this.saving || this.busy || this.scope.signal.aborted) return;
        if (provider==='local' && requireReview!==true) return this.write('advanced/repair',revision);
        this.focusOrigin=typeof document!=='undefined'?document.activeElement:null;
        this.confirmation={action:'repair',revision,provider};
        this.focus('confirm');
      },
      confirmRepair() {
        const item=this.confirmation;
        if (item?.action==='repair' && this.result?.can_repair && item.revision===this.result.revision &&
            item.provider===this.result.vector_provider) return this.write('advanced/repair',item.revision);
      },
      canBackfill(info) {
        return info?.organization?.legacy_index_missing===true &&
          (info.organization.can_backfill ?? info.can_backfill)===true;
      },
      backfill() {
        const info=this.result?.overview;
        if (!this.confirmation && this.canBackfill(info)) return this.write('backfill',info.revision);
      },
      reviewReason(reason) { return reviewReason(reason,this.locale); },
      labelsForNotice(reason) {
        return this.label(reason);
      },
      classify(action) {
        if (this.route.kind!=='classification' || !this.result?.revision) return;
        if (action==='generate' && !this.result.can_generate || action==='apply' && !this.result.ready) return;
        return this.write('classification/'+action,this.result.revision);
      },
      reviewOrganization() {
        const info=this.result?.overview;
        if (this.busy || this.saving || this.scope.signal.aborted || this.confirmation ||
            !info?.revision || info.can_manual===false || info.organization?.legacy_index_missing ||
            !(info.organization?.pending>0)) return;
        this.focusOrigin=typeof document!=='undefined'?document.activeElement:null;
        this.confirmation={action:'organize',revision:info.revision};
        this.focus('confirm');
      },
      organize() {
        const item=this.confirmation;
        if (item?.action==='organize' && item.revision===this.result?.overview?.revision)
          return this.write('organize',item.revision);
      },
      resume(job) { if (job.can_resume) return this.write('jobs/'+enc(job.id)+'/resume',job.revision); },
      deferRemaining(job) {
        if (job.can_defer) return this.write('jobs/'+enc(job.id)+'/resume',job.revision,{defer_remaining:true});
      },
      undo(item) { return this.preview('undo','changes/'+enc(item.id)+'/undo',item.revision); },
      expire() {
        this.controller?.abort();
        this.stats=this.result=this.edit=this.confirmation=this.migration=this.mergeSource=this.mergeUndo=this.notice=null;
        this.backstack=[];
      },
      discard() {
        return window.AppDialog.ask(this, this.lang('放弃尚未保存的纠正？','Discard this correction?'),
          () => [this.scope, this.controller, this.route, this.saving, this.busy, this.edit, JSON.stringify(this.edit)]);
      },
      focus(ref) {
        this.$nextTick(()=>this.$refs[ref]?.focus?.());
      },
      begin() {
        this.controller?.abort();
        this.controller=new AbortController();
        this.busy=true;
        this.error='';
        this.confirmation=this.migration=null;
        return this.controller.signal;
      },
      current(signal) {
        return !this.scope.signal.aborted && !signal.aborted && signal===this.controller?.signal;
      },
      fail(error,signal) {
        if (!this.current(signal)) return;
        this.error=['stale','denied','invalid','offline'].includes(error.message)?error.message:'unavailable';
        if (this.error !== 'invalid') {
          this.result=this.confirmation=this.migration=this.mergeSource=this.mergeUndo=null;
          this.backstack=[];
        }
        this.focus('alert');
      },
      recallReason(key) {
        const labels={
          bm25:['关键词','Keywords'],vector:['语义','Semantic'],pinned:['置顶','Pinned'],
          member:['主题','Topic'],context:['前文','Earlier messages'],exact:['直接匹配','Exact match'],
          recent:['近期','Recent'],linked:['关联','Linked'],related:['相关背景','Background']
        };
        return labels[key]?this.lang(...labels[key]):key;
      },
      async request(path,signal,body,scope=this.scope) {
        const {version,key}=scope;
        if (!this.current(signal) || version.engine!=='v3') throw Error('stale');
        const headers={[header]:key};
        const options={signal,headers,cache:'no-store'};
        if (body) {
          headers['Content-Type']='application/json';
          Object.assign(options,{method:'POST',body:JSON.stringify(body)});
        }
        const res=await connect(base(version.profile_id)+'/v3/'+path,options);
        if (!res.ok) throw Error(({403:'denied',404:'denied',409:'stale',422:'invalid'})[res.status] || 'unavailable');
        if (res.headers.get(header)!==key) throw Error('stale');
        return res.json();
      },
      async go(page,kind=page,path=kind,subject=null) {
        if (this.saving || (this.edit && !await this.discard())) return;
        this.backstack=[];
        this.mergeSource=null;
        this.query=this.date='';
        this.state='all';
        return this.load({page,kind,path,subject});
      },
      async drill(kind,path,subject) {
        if (this.saving || (this.edit && !await this.discard())) return;
        this.backstack.push({...this.route,snapshot:this.result?.snapshot});
        return this.load({page:this.route.page,kind,path,subject});
      },
      async back() {
        if (this.backstack.length && !this.saving && (!this.edit || await this.discard())) return this.load(this.backstack.pop());
      },
      async search() {
        if (this.saving || (this.edit && !await this.discard())) return;
        return this.load({...this.route,q:this.query.trim(),state:this.state,offset:0,snapshot:null});
      },
      async paginate(offset) {
        if (!this.result || this.saving || (this.edit && !await this.discard())) return;
        if (!this.result.snapshot) {this.error='stale';return;}
        return this.load({...this.route,offset,snapshot:this.result.snapshot});
      },
      async load(route,keepNotice=false) {
        if (this.scope.signal.aborted) return;
        const signal=this.begin();
        this.route=route;
        this.topicOffset=0;
        this.query=route.q||'';
        this.state=route.state||'all';
        this.edit=this.result=null;
        if (!keepNotice) this.notice=null;
        const {kind,path,offset=0,snapshot,q='',state='all'}=route;
        try {
          const params={...route.filters,offset,limit:20};
          if (snapshot) params.snapshot=snapshot;
          if (kind==='history') {
            if(route.from) params.start=Date.parse(route.from)/1000;
            if(route.until) params.end=Date.parse(route.until)/1000;
          }
          if (['facts','topics','vectors','history'].includes(kind)) params.q=q;
          if (kind==='facts') params.state=state;
          const url=lists.includes(kind)?path+'?'+new URLSearchParams(params):path;
          const data=await this.request(url,signal,kind==='recall'?{query:q}:undefined);
          if (!this.current(signal)) return;
          if (lists.includes(kind) && (!Array.isArray(data.items) || data.offset!==offset ||
              (snapshot && snapshot!==data.snapshot))) throw Error('stale');
          this.result=data;
          if (data.inventory) this.stats={...this.stats,...data.inventory};
          if (kind==='overview') this.stats={...data.counts,...data.inventory};
          if (kind==='days') this.date='';
          if (['facts','days'].includes(kind) && (this.stats?.topics==null || keepNotice)) {
            this.request('overview',signal).then(info=>{
              if (this.current(signal)) this.stats={...info.counts,...info.inventory};
            }).catch(e=>{if (['stale','denied'].includes(e.message)) this.fail(e,signal);});
          }
          if (kind==='day') this.date=data.date;
          this.$nextTick(()=>{
            const content=this.$refs.content;
            content?.focus?.({preventScroll:true});
            const host=content?.closest?.('.memory-canvas-body, .settings-body');
            if (keepNotice && (kind==='classification' || this.notice?.action==='membership')) {
              this.$refs.receipt?.scrollIntoView?.({block:'start'});
            } else if (host && !keepNotice) host.scrollTop=0;
          });
        } catch(e) {this.fail(e,signal);}
        finally {if (this.current(signal)) this.busy=false;}
      },
      async preview(action,path,revision,params={}) {
        if (!revision || this.saving || this.scope.signal.aborted || (this.edit && !await this.discard())) return;
        this.edit=null;
        this.focusOrigin=typeof document!=='undefined'?document.activeElement:null;
        const signal=this.begin();
        const body={...params,expected_revision:revision};
        try {
          const result=await this.request(path+'/preview',signal,body);
          if (!this.current(signal)) return;
          this.confirmation={action,path,body,result};
          this.focus('confirm');
        } catch(e) {this.fail(e,signal);}
        finally {if (this.current(signal)) this.busy=false;}
      },
      allowed(item) {
        const r=item?.result;
        return item===this.confirmation && r?.can_apply===true && typeof r.signature==='string' &&
          r.signature.length>0 && Array.isArray(r.conflicts) && !r.conflicts.length;
      },
      apply(item) {
        if (!this.allowed(item)) return;
        const {expected_revision,...params}=item.body;
        return this.write(item.path,expected_revision,{...params,signature:item.result.signature});
      },
      cancel() {
        if (this.saving) return;
        this.controller?.abort();
        this.confirmation=this.migration=null;
        this.busy=false;
        this.$nextTick(()=>this.focusOrigin?.focus?.());
      },
      async write(path,revision,params={}) {
        if (this.saving || this.busy || !revision || this.scope.signal.aborted) return;
        const signal=this.begin();
        this.saving=true;
        this.notice=null;
        try {
          const data=await this.request(path,signal,{...params,expected_revision:revision,request_id:crypto.randomUUID()});
          if (!this.current(signal)) return;
          if (typeof data.status!=='string') throw Error('unavailable');
          const success=['applied','completed'].includes(data.status) && !data.warnings?.length;
          this.notice={status:data.status,reason:data.reason,success,sent:data.sent};
          if (path==='classification/generate') Object.assign(this.notice,{
            requests:data.requests,cost:data.usage?.cost,action:'classification'});
          if (path==='backfill') this.notice.action='backfill';
          if (path.endsWith('/membership')) this.notice.action='membership';
          if (success && path==='classification/undo') this.notice.status='undone';
          if (success && path==='classification/cancel') this.notice.status='discarded';
          if (path==='organize' || path==='advanced/repair') {
            const organizing=path==='organize';
            const index=data.vector_status ?? (organizing ? null : data.status==='completed'?'ready':data.status);
            Object.assign(this.notice,{action:organizing?'organize':'repair',index,requests:data.requests,organization:data.organization,
              calls:data.usage?.calls,cost:data.usage?.cost,
              success:success && index==='ready',neutral:success && (index==null || index==='disabled')});
          }
          if (success && path.endsWith('/merge') && data.change_id && data.revision)
            this.mergeUndo={id:data.change_id,revision:data.revision};
          if (success) this.stats=null;
          if (success && path.endsWith('/undo')) this.mergeUndo=null;
          if (!success && this.edit) return;
          this.mergeSource=null;
          const {page,kind}=this.route;
          if (kind==='timeline' && path.endsWith('/membership')) {
            this.backstack=[];
            this.saving=false;
            return await this.load({page:'topics',kind:'topics',path:'topics'},true);
          }
          const keep=['classification','timeline','facts','job','recovery','merges','vectors','old','audits'].includes(kind);
          this.backstack=keep?this.backstack.map(r=>({...r,offset:0,snapshot:null})):[];
          this.saving=false;
          const route=keep?{...this.route,offset:0,snapshot:null}:{page,kind:page,path:page};
          return await this.load(route,true);
        } catch(e) {this.fail(e,signal);}
        finally {if (this.current(signal)) this.busy=this.saving=false;}
      },
      pointId(point) { return typeof point?.id==='string' && point.id.trim(); },
      diagnostic(section,line) {
        if (section==='warnings' && line==='pending') return this.lang('存在待处理记录。','Some records are pending.');
        if (section==='warnings' && line==='denied') return this.lang('部分来源未通过校验。','Some sources failed verification.');
        // Preview responses can include display-ready messages alongside status codes.
        if (typeof line==='string' && line.trim().includes(' ')) return line.trim();
        return this.label(line);
      },
      canSwitch(item) {
        const d=item?.data, point=d?.restore_point;
        return item===this.migration && item?.key===this.scope.key && !this.scope.signal.aborted &&
          !this.busy && !this.saving && item.mode===(this.scope.version.engine==='v3'?'rollback':'migrate') &&
          d?.mode===item.mode && d.simulation===false && d.can_apply===true && !d.blockers.length &&
          (item.mode!=='migrate' || d.legacy_vector_authoritative===item.vectors) &&
          !!this.pointId(point) && point.verified===true && !!point.verified_at &&
          typeof d.signature==='string' && !!d.signature.trim();
      },
      upgradeBlockers(data) {
        return data.upgrade ? data.blockers.filter(k=>!['unbound_profile','rehearsal_required'].includes(k)) : data.blockers;
      },
      async upgrade(item) {
        const plan=item?.data?.upgrade;
        if (!plan?.review || this.busy || this.saving || item!==this.migration ||
            item.key!==this.scope.key || this.scope.signal.aborted || item.data.simulation!==false ||
            item.mode!=='migrate' || item.data.legacy_vector_authoritative!==item.vectors ||
            (item.refine && !plan.organize) || (item.index && !plan.vectors) ||
            this.upgradeBlockers(item.data).length) return;
        const {profile_id:pid,profile_instance:instance,epoch}=this.scope.version;
        const signal=this.begin();
        this.saving=true;
        this.migration={mode:'migrate',loading:true,step:this.lang('创建完整恢复点、演练、复核并切换','Creating restore point, rehearsing, reviewing and switching')};
        let switched=false, outcome='unavailable';
        try {
          const data=await this.trialRequest('migration/upgrade',{request_id:crypto.randomUUID(),
            legacy_vector_authoritative:item.vectors,review:plan.review,confirm:true},signal);
          const fresh=await resolve(pid,signal);
          if (!this.current(signal) || data?.ok!==true || data.switched!==true || data.simulation!==false ||
              data.restore_point?.verified!==true || !data.restore_point.verified_at ||
              fresh.key!==data.version_key || fresh.key===this.scope.key || fresh.version.engine!=='v3' ||
              fresh.version.epoch<=epoch || (instance && instance!==fresh.version.profile_instance) ||
              data.version?.profile_instance!==fresh.version.profile_instance) throw Error('stale');
          switched=true;
          let reviewedScope=data.upgrade_scope;
          const stages=[];
          if (item.refine && plan.organize) stages.push(['overview','organize',this.label('organize')]);
          if (item.index && plan.vectors) stages.push(['advanced','advanced/repair',this.lang('重建索引','Rebuilding index')]);
          for (const [read,path,title] of stages) {
            this.migration.step=title;
            const info=await this.request(read,signal,null,fresh);
            if (!this.current(signal) || !reviewedScope || !info.revision || !plan.config || info.upgrade?.config!==plan.config) throw Error('stale');
            if (path==='advanced/repair' && info.vector_status==='ready' && info.vector_pending===0) continue;
            const receipt=await this.request(path,signal,{expected_revision:info.revision,
              request_id:crypto.randomUUID(),upgrade_config:plan.config,upgrade_scope:reviewedScope,
              ...(path==='organize'?{upgrade_prompt:plan.prompt_key}:{})},fresh);
            if (!this.current(signal)) throw Error('stale');
            if (path==='organize') reviewedScope=receipt.upgrade_scope;
            if (receipt.status!=='completed' || receipt.warnings?.length ||
                (path==='organize' && receipt.organization?.pending!==0)) {
              outcome=receipt.reason || (receipt.status==='completed'?'unavailable':receipt.status || 'unavailable');
              return;
            }
          }
          if (item.index) {
            const final=await this.request('advanced',signal,null,fresh);
            if (final.vector_status!=='ready' || final.vector_pending!==0 ||
                final.upgrade?.config!==plan.config) throw Error('stale');
          }
          outcome='completed';
        } catch(e) {
          outcome=['stale','denied','invalid','file_in_use'].includes(e.message)?e.message:'unavailable';
        } finally {
          this.saving=this.busy=false;
          const ok=switched && outcome==='completed';
          const message=outcome==='file_in_use' ? this.label(outcome) :
            ok ? this.lang('已切换至 V3，所选步骤已完成。','Switched to V3. Selected steps completed.') :
            (switched ? this.lang('已切换至 V3，未完成的步骤请在维护继续。','Switched to V3. Continue unfinished steps in Maintenance.'):
              this.lang('升级未确认，请刷新并核对引擎和恢复点。','Upgrade unconfirmed. Refresh and check the engine and restore point.'))+' '+this.label(outcome);
          invalidate(pid,{upgrade:true,message,type:ok?'success':'warning'});
        }
      },
      estimateCost(value) {
        return Number.isFinite(value)?'¥'+(value/1e9).toFixed(9).replace(/\.?0+$/,''):this.label('unknownValue');
      },
      async trialRequest(path,body,signal) {
        const {key,version}=this.scope;
        // Once sent, a switch may finish even after the drawer closes. Still notify other tabs.
        const res=await fetch(base(version.profile_id)+'/v3/'+path,{
          method:'POST',cache:'no-store',signal,headers:{[header]:key,'Content-Type':'application/json'},
          body:JSON.stringify(body)
        });
        if (!res.ok) throw Error(({403:'denied',409:'stale',422:'invalid',423:'file_in_use'})[res.status] || 'unavailable');
        if (res.headers.get(header)!==key) throw Error('stale');
        const data=await res.json();
        if (path==='migration/upgrade') return data;
        if (data.switched===true) {
          const next=data.version;
          const valid=next?.profile_id===version.profile_id && next.profile_instance &&
            data.version_key && data.version_key!==key;
          const binding=valid && path==='recovery-points/create' && next.engine===version.engine;
          const switched=valid && data.ok===true && data.simulation===false &&
            next.profile_instance===version.profile_instance && next.epoch>version.epoch &&
            ((path==='migration/apply' && next.engine==='v3') ||
             (path==='migration/rollback' && ['classic','v2'].includes(next.engine)));
          const message=binding ? this.lang('已创建恢复点，请继续演练。','Restore point created. Run the drill next.') :
            switched ? this.lang('已切换至 ','Switched to ')+(next.engine==='v3'?'V3':next.engine) : this.label('unavailable');
          // Only carry the user's filter into the freshly bound instance. Always fetch a new signature.
          const vectorStart=binding && !this.scope.signal.aborted && this.migration?.vectors
            ? 'migration-vectors:'+data.version_key : null;
          invalidate(version.profile_id,{binding,vectorStart,message,type:binding||switched?'success':'warning'});
          return null; // Resolve a fresh scope from /version, never install a receipt as a scope.
        }
        return data;
      },
      async migrate(mode,receipt=null,vectors=this.migration?.vectors ?? false) {
        if (this.saving || this.scope.signal.aborted || (this.edit && !await this.discard())) return;
        if (!this.migration) this.focusOrigin=typeof document!=='undefined'?document.activeElement:null;
        const signal=this.begin();
        this.migration={mode,loading:true,receipt,vectors};
        this.focus('migration');
        try {
          const {version,key}=this.scope;
          const provider=migrationPreview;
          const direction=version.engine==='v3'?'rollback':'migrate';
          const body={mode:direction,locale:this.locale};
          if (mode==='migrate') body.legacy_vector_authoritative=vectors;
          const data=provider ? await provider({version,key,signal,mode}) :
            await this.trialRequest('migration/preview',body,signal);
          if (!this.current(signal)) return;
          const fields=['scope','consequences','warnings'];
          if (!provider) fields.push('blockers');
          if (!data || !fields.every(k=>Array.isArray(data[k]) && data[k].every(v=>typeof v==='string')) ||
              (!provider && (data.mode!==direction || (mode==='migrate' &&
                data.legacy_vector_authoritative!==vectors)))) throw Error('unavailable');
          this.migration={mode,data,receipt,vectors,key:provider?null:key};
          if (!provider && this.route.kind==='advanced' && this.result) {
            this.result.restore_point=data.restore_point;
            if (receipt?.action==='backup') this.result.backup=receipt;
          }
        } catch(e) {await this.trialError(e,signal,mode,receipt);}
        finally {if (this.current(signal)) this.busy=false;}
      },
      async trialError(error,signal,mode,receipt) {
        if (!this.current(signal)) return;
        const reason=['denied','stale','invalid','file_in_use'].includes(error.message)?error.message:'unavailable';
        this.migration={mode,error:reason,receipt,vectors:this.migration?.vectors};
        if (reason==='stale') {
          try {
            const fresh=await resolve(this.scope.version.profile_id,signal);
            if (this.current(signal) && fresh.key!==this.scope.key) invalidate(this.scope.version.profile_id);
          } catch { /* Keep the failed preview closed to writes. */ }
        }
      },
      async trialAction(item,action) {
        if (!item || item!==this.migration || item.key!==this.scope.key || this.busy ||
            this.saving || this.scope.signal.aborted) return;
        const switching=action==='switch';
        const id=this.pointId(item.data.restore_point);
        if (switching ? !item.confirming || !this.canSwitch(item) :
            !['create','verify','backup'].includes(action) || (action==='verify' && !id)) return;
        const path=switching ? 'migration/'+(item.mode==='rollback'?'rollback':'apply') : 'recovery-points/'+action;
        const signal=this.begin();
        this.saving=true;
        this.migration={mode:item.mode,loading:true,vectors:item.vectors};
        this.focus('migration');
        try {
          const body={request_id:crypto.randomUUID()};
          if (switching) Object.assign(body,{signature:item.data.signature,confirm:true});
          if (switching && item.mode==='migrate') body.legacy_vector_authoritative=item.vectors;
          if (action==='verify') body.point_id=id;
          const data=await this.trialRequest(path,body);
          if (!this.current(signal) || !data) return;
          if (switching || data.ok===false || (action==='backup' ? data.ok!==true :
              !this.pointId(data.restore_point) || (action==='verify' && this.pointId(data.restore_point)!==id)))
            throw Error('unavailable');
          const warnings=data.warnings || [];
          if (!Array.isArray(warnings) || warnings.some(v=>typeof v!=='string')) throw Error('unavailable');
          const status=action==='verify' ? (data.restore_point.verified===true && data.restore_point.verified_at ?
            'verified':'unverified') : action==='backup' && warnings.length?'warnings':'completed';
          this.saving=false;
          return await this.migrate(item.mode,{action,status,warnings});
        } catch(e) {await this.trialError(e,signal,item.mode);}
        finally {if (this.current(signal)) this.busy=this.saving=false;}
      },
    },
    template:`
<section class="mv3" @keydown.esc="(confirmation || migration) && cancel()">
  <template v-if="scope.version.engine !== 'v3'">
    <button data-v3-action="migrate" type="button" :disabled="saving" @click="migrate('migrate')">V3 · {{ label('migrate') }}</button>
  </template>
  <template v-else>
    <div v-if="stats" class="mem-status-row">
      <div class="mv3-inventory" v-if="stats.all!=null">
        <button v-for="key in ['all','active','archived','expired']" :key="key" type="button"
          :data-v3-filter="key" :aria-pressed="route.kind==='facts' && state===key"
          :disabled="busy || saving" @click="showFacts(key)">
          {{ label(key) }} <b>{{stats[key]}}</b>
        </button>
      </div>
      <button v-if="stats.pinned!=null" type="button" class="mv3-link" :aria-pressed="route.kind==='facts' && state==='pinned'" :disabled="busy || saving" @click="showFacts('pinned')">{{label('pinned')}} {{stats.pinned}}</button>
      <span class="mem-stat-badge" v-for="k in ['topics','diaries']" :key="k">
        {{ label(k) }} {{ stats[k] ?? '—' }}
      </span>
      <div class="mv3-identities">
      <button type="button" class="mv3-link" @click="$emit('identity','portrait')">{{ lang('用户画像','User portrait') }}</button>
      <button type="button" class="mv3-link" @click="$emit('identity','evolution')">{{ lang('人格演化','Persona evolution') }}</button>
      </div>
    </div>
    <nav class="mem-subtab-bar" :aria-label="lang('记忆内容','Memory')">
      <button type="button" v-for="page in pages" :key="page" :data-v3-page="page" class="mem-subtab-btn"
        :aria-current="(page==='advanced'?maintenance:route.page===page)?'page':null" :disabled="saving" @click="go(page)">
        <app-icon :name="({facts:'brain',topics:'folder',vectors:'cpu',days:'book-open',history:'messages-square',advanced:'wrench'})[page]" :size="17"></app-icon>
        {{ label(page) }}
      </button>
    </nav>
    <div class="mv3-row mv3-maint" v-if="maintenance">
      <button v-for="tab in ['advanced','overview','jobs','old','audits']" :key="tab" type="button"
        :aria-pressed="route.page===tab" :disabled="saving" :data-v3-section="tab"
        @click="go(tab,tab,tab==='old'?'maintenance/old':tab==='audits'?'maintenance/history':tab)">
        {{ tab==='advanced'?lang('索引与备份','Index & backup'):label(tab) }}</button>
      <p class="mv3-purpose" role="status">{{ maintenanceHint }}</p>
    </div>
  </template>
  <section class="mv3-review" v-if="migration" ref="migration" data-v3-review="migration" tabindex="-1" @keydown.esc.stop="cancel()">
    <h3>{{ label(migration.mode) }} · {{ scope.version.engine }}</h3>
    <p>{{ lang('仅对当前人格生效，不会自动升级。普通备份不能用于切换。','Only this profile changes. No automatic upgrade. An ordinary backup cannot authorize a switch.') }}</p>
    <div v-if="migration.mode==='migrate' && !migration.step && migration.data?.counts?.facts!==0" class="mv3-trial">
      <label class="mv3-vectors">
        <input type="checkbox" :checked="migration.vectors" :disabled="saving"
          @change="migrate('migrate',null,$event.target.checked)">
        {{ lang('旧系统曾用删除向量表示遗忘，仅迁移仍有有效向量的记忆','The old system used vector deletion to forget memories. Migrate only memories with valid vectors.') }}
      </label>
      <p>{{ lang('默认关闭。符合条件的旧记忆即使没有原话，也可以直接继承。更改选项后请重新核对预览。','Off by default. Eligible memories can be inherited directly without the original messages. Review the new preview after changing this option.') }}</p>
    </div>
    <div v-if="migration.receipt" role="status" :class="{'mv3-warn':migration.receipt.warnings.length || migration.receipt.status==='unverified'}">
      {{ label(migration.receipt.action) }} · {{ label(migration.receipt.status) }}
      <p v-for="warning in migration.receipt.warnings">{{ diagnostic('warnings',warning) }}</p>
    </div>
    <p v-if="migration.loading" role="status">{{ migration.step || (saving ? lang('正在提交…','Submitting…') : lang('正在读取…','Loading…')) }}</p>
    <template v-else-if="migration.data">
      <p class="mv3-progress" v-if="migration.mode==='migrate' && migration.data.counts?.pending_topics!=null && !migration.data.scope?.length">
        <span>{{ lang('继承主题','Inherited topics') }} · {{ migration.data.counts.topics }}</span>
        <span>{{ label('covered') }} · {{ migration.data.counts.topic_members }}</span>
        <span>{{ label('needsReview') }} · {{ migration.data.counts.pending_topics }}</span>
      </p>
      <div v-if="migration.key && migration.data.upgrade && migration.data.simulation===false" class="mv3-trial">
        <h3>{{ lang('升级到 Memory V3','Upgrade to Memory V3') }}</h3>
        <p>{{ lang('完整恢复点 → 隔离演练 → 复核 → 切换。任一步失败即停止。','Full restore point → isolated drill → review → switch. Stops on failure.') }}</p>
        <template v-if="migration.data.counts.facts">
          <p class="mv3-progress">
            <span>{{ lang('原有记忆','Original records') }} · {{ migration.data.counts.facts }}</span>
            <span>{{ lang('直接继承主题','With inherited topics') }} · {{ migration.data.counts.topic_direct }}</span>
            <span>{{ lang('待归类','Unclassified') }} · {{ migration.data.counts.topic_pending }}</span>
          </p>
          <template v-for="plan in [migration.data.upgrade]">
            <label class="mv3-vectors">
              <input type="checkbox" data-v3-option="organize" v-model="migration.refine" :disabled="!plan.organize || !migration.data.counts.eligible">
              {{ lang('精细整理全部有效记忆','Refine topics for all eligible memories') }} ({{ migration.data.counts.eligible }}) · {{ plan.model || label('disabled') }}
            </label>
            <p v-if="plan.organize">{{ lang('将向记忆模型发送记忆、主题和人格提示词，可能外发并收费。预计请求','Memories, topics and persona prompts go to the memory model. Data may leave this device and incur charges. Estimated requests') }} · {{ plan.pages ?? label('unknownValue') }} · {{ estimateCost(plan.topic_cost) }}</p>
            <p v-else>{{ lang('请检查记忆开关、模型预设和分页容量。','Check memory settings, model preset and page capacity.') }}</p>
            <label class="mv3-vectors">
              <input type="checkbox" data-v3-option="index" v-model="migration.index" :disabled="!plan.vectors || !migration.data.counts.eligible">
              {{ lang('重建向量索引','Rebuild vector index') }} · {{ plan.embedding || label('disabled') }}
            </label>
            <p v-if="plan.remote" class="mv3-warn">{{ lang('有效记忆、主题和总结将发往远程嵌入服务，可能收费。预计请求','Active memories, topics and summaries will go to the remote embedding service. Charges may apply. Estimated requests') }} · {{ plan.batches }} · {{ estimateCost(plan.vector_cost) }}</p>
            <p v-else-if="plan.vectors">{{ lang('本地计算，无远程请求或费用。','Local processing. No remote calls or charges.') }}</p>
            <p v-else>{{ lang('请检查向量开关、模型和服务配置。','Check vector settings, model and service configuration.') }}</p>
            <small>{{ lang('按当前主题和预设预留量估算，新增主题可能改变用量。每项任务最多请求','Estimates use current topics and preset reservations. New topics can change usage. Request limit per task') }} · {{ plan.limit }} · {{ lang('暂停后在维护继续。','Resume in Maintenance if paused.') }}</small>
          </template>
        </template>
        <p v-else>{{ lang('没有旧记忆。','No old memories.') }}</p>
        <p v-if="migration.refine || migration.index">
          {{ lang('所选步骤预计请求 / 费用','Selected steps · estimated requests / cost') }} ·
          {{ (migration.refine ? migration.data.upgrade.pages : 0) + (migration.index ? migration.data.upgrade.batches : 0) }} /
          {{ estimateCost((migration.refine ? migration.data.upgrade.topic_cost ?? NaN : 0) +
                          (migration.index && migration.data.upgrade.remote ? migration.data.upgrade.vector_cost ?? NaN : 0)) }}
        </p>
        <p v-else>{{ lang('仅切换，模型请求 0 次，费用 ¥0。','Switch only. 0 model calls, ¥0.') }}</p>
        <button type="button" class="mv3-primary" data-v3-action="upgrade" @click="upgrade(migration)"
          :disabled="busy || !migration.data.upgrade.review || upgradeBlockers(migration.data).length">
          {{ lang('开始升级','Start upgrade') }}
        </button>
      </div>
      <details v-if="migration.key" :open="!migration.data.upgrade">
        <summary>{{ lang('手动备份与演练','Manual backup and drill') }}</summary>
        <div class="mv3-trial">
        <strong>{{ lang('完整恢复点','Full restore point') }}</strong>
        <p v-if="migration.data.restore_point?.verified===true && migration.data.restore_point.verified_at">
          {{ label('verified') }} · {{ when(migration.data.restore_point.verified_at) }}
        </p>
        <p v-else>{{ label('unverified') }}</p>
        <p>{{ lang('先创建恢复点，再在隔离目录演练。演练不覆盖当前数据。','Create a point, then rehearse in isolation. The drill leaves current data intact.') }}</p>
        <div class="mv3-row" v-if="!migration.confirming">
          <button v-for="action in ['create','verify','backup']" type="button" :data-v3-action="action"
            :disabled="busy || (action==='verify' && !pointId(migration.data.restore_point))"
            @click="trialAction(migration,action)">{{ label(action) }}</button>
        </div>
        </div>
      </details>
      <details v-if="migration.data.upgrade" class="mv3-upgrade-details">
        <summary>{{ lang('查看完整迁移清单','View full inventory') }}</summary>
        <p v-for="line in migration.data.scope">{{ diagnostic('scope',line) }}</p>
      </details>
      <div v-for="k in (migration.data.upgrade ? ['consequences','warnings','blockers'].filter(key=>migration.data[key]?.length) :
          migration.mode==='restore'?['scope']:['scope','consequences','warnings','blockers'])"
        v-show="k!=='blockers' || !migration.data.upgrade || upgradeBlockers(migration.data).length" :key="k" :class="{'mv3-warn': k==='blockers' && migration.data[k]?.length}">
        <strong>{{ label(k) }}</strong>
        <p v-for="line in (k==='blockers'?upgradeBlockers(migration.data):migration.data[k])">{{ diagnostic(k,line) }}</p>
        <p v-if="!migration.data[k]?.length">—</p>
      </div>
      <div v-if="!migration.data.upgrade && canSwitch(migration)" class="mv3-trial">
        <button v-if="!migration.confirming" type="button" data-v3-action="switch"
          @click="migration.confirming=true;focus('switchConfirm')">{{ label(migration.mode==='rollback'?'returnEngine':'trial') }}…</button>
        <template v-else>
          <p ref="switchConfirm" tabindex="-1">{{ lang('确认后立即切换引擎，其他标签页的未提交操作将失效。','Switching now invalidates pending edits in other tabs.') }}</p>
          <button type="button" class="mv3-primary" data-v3-action="confirm-switch" @click="trialAction(migration,'switch')">
            {{ lang('确认','Confirm') }} · {{ label(migration.mode==='rollback'?'returnEngine':'trial') }}
          </button>
        </template>
      </div>
    </template>
    <p v-else role="alert" class="mv3-warn">{{ label(migration.error) }}</p>
    <div class="mv3-row">
      <button v-if="!busy && !migration.confirming" data-v3-action="refresh-preview" type="button" @click="migrate(migration.mode)">{{ lang('刷新预览','Refresh preview') }}</button>
      <button data-v3-action="cancel" type="button" :disabled="saving" @click="cancel">{{ lang('取消','Cancel') }}</button>
    </div>
  </section>
  <template v-if="scope.version.engine==='v3'">
    <p v-if="error" role="alert" ref="alert" tabindex="-1" class="mv3-warn">{{ label(error) }}
      <button type="button" @click="$emit('refresh')">{{ lang('刷新','Refresh') }}</button>
    </p>
    <p v-if="busy && !migration" role="status">{{ saving ? lang('正在提交…','Submitting…') : lang('正在读取…','Loading…') }}</p>
    <p v-if="notice" ref="receipt" role="status" :class="notice.neutral?'':notice.success?'mv3-ok':'mv3-warn'">
      <template v-if="notice.action==='classification'">
        <strong>{{ notice.reason ? labelsForNotice(notice.reason) : notice.success ? lang('预览已生成','Preview ready') : label(notice.status) }}</strong>
        <br>
        <span>{{ notice.sent ? lang('已发送','Sent') : lang('未发送','Not sent') }} · {{ lang('本次请求','Calls') }} {{ notice.requests }} · {{ lang('费用','Cost') }} {{ estimateCost(notice.cost) }}</span>
      </template>
      <template v-else>
        <span v-if="notice.action==='backfill'">{{ label('backfill') }} · </span>
        <span v-if="notice.action==='organize'">{{ lang('主题整理','Topic organization') }} · </span>
        <span v-if="notice.action!=='repair'">{{ label(notice.reason==='partial_assignment'?'partial':notice.status) }}</span>
        <span v-if="notice.action==='organize' || notice.action==='repair'">
          {{ notice.action==='organize'?' · ':'' }}{{ lang('向量索引','Vector index') }} ·
          {{ notice.index==='pending'?lang('待重建','Rebuild pending'):notice.index?label(notice.index):lang('未报告','Not reported') }}
          · {{ lang('用量','Usage') }} · {{ notice.calls==null?label('unknownValue'):notice.calls+' '+lang('次','calls') }}
          · {{ lang('费用','Cost') }} · {{ money(notice.cost) }}
        </span>
        <span v-if="notice.diaryMessage"> · {{ notice.diaryMessage }}</span>
        <span v-if="notice.reason && notice.reason!==notice.index"> · {{ labelsForNotice(notice.reason) }}</span>
        <span v-if="notice.sent!=null"> · {{ notice.sent?lang('已发送','Sent'):lang('未发送','Not sent') }}</span>
        <span v-if="notice.requests!=null"> · {{ lang('本次请求','Requests this run') }} · {{ notice.requests }}</span>
        <span v-if="notice.organization"> · {{ lang('已处理','Processed') }} {{ notice.organization.covered }}</span>
        <span v-if="notice.organization"> · {{ label('needsReview') }} · {{ notice.organization.pending }}</span>
      </template>
      <button v-if="notice.reason==='scope_changed'" type="button" @click="$emit('refresh')">{{ lang('刷新','Refresh') }}</button>
      <span v-if="notice.status==='paused_budget' && !notice.reason && !notice.diaryMessage"> · {{ lang('请在总览检查剩余额度和计价设置。','Check remaining limits and pricing in Overview.') }}</span>
    </p>
    <section class="mv3-review" v-if="confirmation" ref="confirm" data-v3-review="confirmation" tabindex="-1" @keydown.esc.stop="cancel()">
      <h3>{{ confirmation.action==='repair' ? repairLabel(confirmation.provider) : label(confirmation.action) }} · {{ lang('确认前预览','Review before applying') }}</h3>
      <template v-if="confirmation.action==='repair'">
        <p v-if="confirmation.provider!=='local'">{{ label(confirmation.provider) }} · {{ label('remoteDisclosure') }}</p>
        <p>{{ lang('待建总数','Total pending') }} · {{ result.vector_pending ?? '—' }} · {{ lang('预计远程请求','Estimated remote requests') }} · {{ result.vector_estimated_requests ?? '—' }}</p>
        <div class="mv3-row">
          <button type="button" @click="cancel">{{ lang('取消','Cancel') }}</button>
          <button type="button" class="mv3-primary" data-v3-action="confirm-repair" @click="confirmRepair">{{ confirmation.provider==='local' ? label('localRepair') : lang('确认发送并重建','Confirm and rebuild') }}</button>
        </div>
      </template>
      <template v-else-if="confirmation.action==='organize'">
        <p>{{ lang('将把人格设定、主题目录和待整理的旧记忆分批发送给配置的记忆模型。外部服务会收到这些内容，可能产生费用。本次可能请求多次，暂停后继续需再次确认。','This run will send persona details, the topic list and old memories to the configured memory model in batches. External services receive this data and may incur charges. A run may make multiple requests. Resuming requires confirmation.') }}</p>
        <p>{{ lang('开启向量检索后，本地索引会在整理后自动重建。远程向量可在维护中手动重建，开启自动补齐后也会在空闲时补建，本次整理不会向远程嵌入服务发送数据。','With vector search enabled, local indexes rebuild automatically after organization. Remote indexes can be rebuilt manually in Maintenance or automatically when idle if enabled. This run sends no data to a remote embedding service.') }}</p>
        <p>{{ label('needsReview') }} · {{ result.overview.organization.pending }}</p>
        <p>{{ lang('今日剩余额度','Remaining daily budget') }} · {{ result.overview.budget?.daily_cost!=null && result.overview.budget.pricing_configured ? amount(result.overview.budget,'remaining_cost') : lang('费用未知，请先核对预算','Cost unknown. Check your budget.') }}</p>
        <div class="mv3-row">
          <button type="button" @click="cancel">{{ lang('取消','Cancel') }}</button>
          <button type="button" class="mv3-primary" data-v3-action="confirm-organize" @click="organize">{{ lang('确认发送并整理','Confirm and send') }}</button>
        </div>
      </template>
      <template v-else>
      <div v-for="key in ['changes','conflicts']" :key="key">
        <strong>{{ label(key) }} · {{ confirmation.result[key]?.length || 0 }}</strong>
        <p v-for="item in confirmation.result[key]">{{ label(item.op) }}
          <span v-if="item.source && item.destination">
            {{ lang('主记录 / 关联','Primary / related') }} · {{ item.source.name }} ({{ item.source.primary }} / {{ item.source.related }})
            → {{ item.destination.name }} ({{ item.destination.primary }} / {{ item.destination.related }})
            · {{ lang('重复','Duplicates') }} {{ item.duplicates }}
          </span>
          <span v-else-if="item.op==='topic_merge' && item.source_name && item.target_name">{{ item.source_name }} → {{ item.target_name }}</span>
          <template v-else>{{ item.id }}<span v-if="item.target_id"> → {{ item.target_id }}</span></template>
          {{ item.reason ? label(item.reason) : '' }}
        </p>
      </div>
      <p v-if="!allowed(confirmation)" class="mv3-warn">{{ lang('无法安全应用，请取消后检查记录。','Cannot apply safely. Cancel and review the records.') }}</p>
      <div class="mv3-row">
        <button data-v3-action="cancel" type="button" @click="cancel">{{ lang('取消','Cancel') }}</button>
        <button data-v3-action="apply" v-if="allowed(confirmation)" class="mv3-primary" type="button" @click="apply(confirmation)">{{ lang('确认','Confirm') }} · {{ label(confirmation.action) }}</button>
      </div>
      </template>
    </section>
    <div ref="content" :data-v3-view="route.page" :data-v3-kind="route.kind" tabindex="-1" class="mv3-content" :inert.prop="!!(busy || confirmation || migration)">
      <div v-if="backstack.length" class="mv3-row">
        <button type="button" @click="back">← {{ lang('返回','Back') }}</button>
        <h3>{{ route.subject?.name || label(route.kind) }}</h3>
      </div>
      <template v-if="result">
        <article v-if="['overview','recall'].includes(route.kind)">
          <h3>{{ lang('召回预览','Recall preview') }}</h3>
          <form class="mv3-row" @submit.prevent="load({page:'overview',kind:'recall',path:'recall/preview',q:query})">
            <input v-model="query" required :placeholder="lang('输入一句话试试','Try a message')">
            <button class="mv3-primary" :disabled="!query.trim()">{{ lang('预览','Preview') }}</button>
            <button v-if="route.kind==='recall'" type="button" @click="go('overview')">{{ lang('返回','Back') }}</button>
          </form>
          <small>{{ lang('仅预览单聊事实段，不发消息，不调用远程向量服务。','Direct chat facts only. No message or remote embedding request is sent.') }}</small>
          <template v-if="route.kind==='recall'">
            <p>{{ result.selected.length }} · ≈ {{ result.tokens }} tokens</p>
            <p v-if="!result.selected.length">{{ lang('没有命中','No matches') }}</p>
            <article v-for="item in result.selected" :key="item.id">
              <small>{{ recallReason(item.reason) }}</small>
              <p style="white-space:pre-wrap;overflow-wrap:anywhere">{{ item.text }}</p>
            </article>
            <details v-if="result.text"><summary>{{ lang('查看注入原文','View prompt text') }}</summary>
              <p style="white-space:pre-wrap;overflow-wrap:anywhere">{{ result.text }}</p>
            </details>
          </template>
        </article>
        <template v-if="route.kind==='overview'">
          <article>
            <h3>{{ lang('最近整理','Latest run') }} <small>{{ result.engine }} · {{ label(result.enabled?'enabled':'disabled') }}</small></h3>
            <p v-if="result.latest_job">{{ when(result.latest_job.started_at) }} · {{ label(result.latest_job.status) }}{{ jobCounts(result.latest_job) }}
              <span v-if="result.latest_job.reason"> · {{ label(result.latest_job.reason) }}</span>
            </p>
            <p v-else>{{ label('pending') }}</p>
            <p>{{ lang('待处理批次','Pending batches') }} · {{ result.pending?.windows ?? '—' }}　{{ lang('最早','Oldest') }} · {{ when(result.pending?.oldest_at) }}</p>
            <p v-for="r in result.pending?.ranges">{{ label(r.source) }} · {{ lang('已处理至','Processed through') }} {{ r.committed }} · {{ lang('待处理至','Pending through') }} {{ r.sealed }}</p>
            <p class="mv3-warn" v-if="result.pause_reason">{{ label(result.pause_reason) }}</p>
            <div class="mv3-row">
              <button data-v3-action="resume" type="button" v-if="result.latest_job?.can_resume" class="mv3-primary" @click="resume(result.latest_job)">{{ label('resume') }} · {{ lang('可能计费','Charges may apply') }}</button>
              <button type="button" v-if="result.latest_job?.can_defer" @click="drill('job','jobs/'+enc(result.latest_job.id),result.latest_job)">{{ lang('处理停滞项','Review stalled work') }}</button>
              <button data-v3-action="manual" type="button" :disabled="!result.can_manual" @click="write('manual',result.revision)">{{ label('manual') }}</button>
              <button type="button" @click="go('jobs')">{{ label('jobs') }}</button>
            </div>
          </article>
          <details v-if="result.budget"><summary>{{ lang('请求与费用','Requests & cost') }}</summary>
          <article>
            <h3>{{ lang('今日预算','Daily budget') }}</h3>
            <p v-if="!result.budget.pricing_configured" class="mv3-warn">{{ label(result.budget.reason || 'unpriced') }}</p>
            <dl>
              <dt>{{ lang('金额上限','Spending limit') }}</dt><dd>{{ result.budget.daily_cost==null?lang('按次数限制','Call limit only'):money(result.budget.daily_cost) }}</dd>
              <dt>{{ lang('已结算','Settled') }}</dt><dd>{{ amount(result.budget,'spent_cost') }}</dd>
              <dt>{{ lang('剩余','Remaining') }}</dt><dd>{{ amount(result.budget,'remaining_cost') }}</dd>
              <dt>{{ lang('待核实','Unverified') }}</dt><dd>{{ amount(result.budget,'pending_cost') }} · {{ result.budget.pending_calls ?? '—' }} {{ lang('次','calls') }}</dd>
            </dl>
          </article></details>
        </template>

        <div class="mv3-row" v-if="['topics','merges'].includes(route.kind)">
          <button data-v3-action="topics" type="button" :aria-pressed="route.kind==='topics'" @click="go('topics')">{{ lang('主题目录','Topic directory') }}</button>
          <button type="button" @click="showFacts('all')">{{ lang('全部记忆','All memories') }}</button>
          <button data-v3-action="merge-history" type="button" :aria-pressed="route.kind==='merges'" @click="go('topics','merges','topics/merges')">{{ label('merges') }}</button>
        </div>
        <template v-if="route.kind==='merges'">
          <article v-for="entry in result.items" :key="entry.id">
            <h3>{{ entry.source_name }} → {{ entry.target_name }}</h3>
            <small>{{ label(entry.status) }}<span v-if="entry.reason && entry.status!=='undone'"> · {{ label(entry.reason) }}</span></small>
            <button v-if="entry.can_undo" data-v3-action="merge-history-undo" type="button" @click="undo(entry)">{{ label('undo') }}</button>
          </article>
        </template>
        <form class="mv3-row" v-if="route.kind==='topics'" @submit.prevent="search">
          <input type="search" class="form-input" maxlength="256" :aria-label="lang('搜索','Search')" v-model="query" :placeholder="lang('搜索','Search')">
          <button data-v3-action="search" type="submit">{{ lang('搜索','Search') }}</button>
        </form>
        <template v-if="route.kind==='topics'">
          <div class="mv3-row" v-if="mergeSource">
            <strong>{{ lang('将此主题并入所选目标','Merge into a destination') }} · {{ mergeSource.name }}</strong>
            <button type="button" @click="mergeSource=null">{{ lang('取消','Cancel') }}</button>
          </div>
          <button data-v3-action="merge-undo" v-if="mergeUndo" type="button" @click="undo(mergeUndo)">{{ lang('撤销上次合并','Undo last merge') }}</button>
          <p class="form-hint" v-if="!result.items.length">{{ query ? lang('没有匹配的主题','No matching topics') : lang('暂时还没有主题。可以先查看全部记忆。','No topics yet. Browse all memories instead.') }}</p>
          <div class="mv3-topic-grid">
            <article v-for="topic in result.items" :key="topic.id">
              <button type="button" class="mv3-topic-open" data-v3-action="timeline"
                      @click="drill('timeline','topics/'+enc(topic.id)+'/timeline',topic)">
                <span class="mv3-topic-title"><app-icon name="folder" :size="17"></app-icon><strong>{{ topic.name }}</strong><app-icon name="chevron-right" :size="16"></app-icon></span>
                <small v-if="topic.count!=null">{{ lang(topic.count+' 条记忆',topic.count+' memories') }}</small>
                <span v-if="topic.summary" class="mv3-topic-summary">{{ topic.summary }}</span>
              </button>
              <details class="mv3-topic-detail" v-if="!mergeSource">
                <summary>{{ lang('主题详情与合并','Details & merge') }}</summary>
                <p v-if="topic.aliases?.length">{{ lang('别名','Aliases') }} · {{ topic.aliases.join(' · ') }}</p>
                <p v-if="topic.summary">{{ topic.summary }}</p>
                <p v-if="topic.related?.length">{{ lang('关联','Related') }} · {{ relatedText(topic.related) }}</p>
                <button data-v3-action="merge" type="button" @click="mergeSource=topic">{{ label('merge') }}</button>
              </details>
              <button v-else-if="mergeSource.id!==topic.id" data-v3-action="merge-preview" type="button" @click="preview('merge','topics/'+enc(mergeSource.id)+'/merge',mergeSource.revision,{target_id:topic.id,target_revision:topic.revision})">{{ lang('预览并入此主题','Preview merge here') }}</button>
            </article>
          </div>
        </template>
        <memory-entries v-if="['facts','timeline','versions','vectors'].includes(route.kind)" :center="center" :locale="locale"></memory-entries>
        <memory-history v-if="route.kind==='history'" :center="center" :locale="locale" mode="history"></memory-history>
        <memory-diary v-if="route.page==='days'" :center="center" :locale="locale"></memory-diary>
        <memory-review v-if="['old','audits','audit'].includes(route.kind)" :center="center" :locale="locale"></memory-review>
        <template v-if="route.page==='jobs'">
          <article v-for="job in route.kind==='job'?[result]:result.items" :key="job.id">
            <h3>{{ label(job.status) }}{{ jobCounts(job) }} <small>{{ when(job.started_at) }} – {{ when(job.finished_at) }}</small></h3>
            <p v-if="job.reason">{{ label(job.reason) }}</p>
            <p>{{ lang('调用','Calls') }} · {{ job.calls ?? '—' }}　{{ lang('费用','Cost') }} · {{ money(job.cost) }}</p>
            <div class="mv3-row">
              <button data-v3-action="resume" type="button" v-if="job.can_resume" @click="resume(job)">{{ label('resume') }} · {{ lang('可能计费','Charges may apply') }}</button>
              <button data-v3-action="job" type="button" v-if="route.kind==='jobs'" @click="drill('job','jobs/'+enc(job.id),job)">{{ lang('详情','Details') }}</button>
              <button data-v3-action="undo-run" type="button" v-else :disabled="!job.revision || !job.changes?.length" @click="preview('undoRun','jobs/'+enc(job.id)+'/undo',job.revision)">{{ label('undoRun') }}</button>
            </div>
            <template v-if="route.kind==='job'">
              <details v-if="job.can_defer">
                <summary>{{ lang('仍无进展？处理停滞项','Still stalled? Review remaining work') }}</summary>
                <p>{{ lang('继续整理会按预算重试，可能计费。搁置会结束本页，保留记录，不再执行剩余补查、待办和认知任务。','Resuming within budget may incur charges. Setting this page aside keeps the record and ends all remaining reads, tasks and cognition work.') }}</p>
                <button type="button" data-v3-action="defer" @click="deferRemaining(job)">{{ lang('搁置全部剩余工作（不调用模型）','Set aside all remaining work without calling the model') }}</button>
              </details>
              <section v-for="k in ['decisions','rejections','changes','receipts','usage']" class="mv3-log">
                <h4>{{ label(k) }}</h4>
                <p v-if="!rows(job[k]).length">—</p>
                <div v-for="entry in rows(job[k])" class="mv3-row">
                  <span>{{ logLine(entry) }}</span>
                  <button data-v3-action="undo-change" v-if="k==='changes' && entry.can_undo" type="button" @click="undo(entry)">{{ label('undo') }}</button>
                </div>
              </section>
            </template>
          </article>
        </template>

        <article v-if="route.kind==='classification'">
          <p v-if="result.stale" class="mv3-warn">{{ label('scope_changed') }}</p>
          <template v-else>
            <div class="mv3-progress">
              <strong>{{ scope.version.profile_id }}</strong>
              <span>{{ lang('活跃','Active') }} {{ result.total }}</span>
              <span>{{ lang('人工保留','Locked') }} {{ result.locked }}</span>
              <span>{{ lang('待处理','Pending') }} {{ result.pending }}</span>
              <span>{{ lang('当前主题','Current topics') }} {{ result.topics }}</span>
            </div>
            <small>{{ lang('仅处理已授权记录。归档、到期、拒记和撤权项不参与，手动调整保持不变。','Only authorized memories. Archived, expired, rejected and revoked items are excluded. Manual choices stay locked.') }}</small>
            <template v-if="result.pending">
              <dl>
                <dt>{{ lang('记忆模型','Memory model') }}</dt><dd>{{ result.model || label('disabled') }}</dd>
                <dt>{{ lang('预计剩余页数与请求数','Est. pages and calls left') }}</dt><dd>{{ result.pages ?? label('unknownValue') }}</dd>
                <dt>{{ lang('预计费用','Estimated cost') }}</dt><dd>{{ result.cost==null ? lang('费率或用量上限未知','Rate or usage bound unknown') : '¥0 – '+estimateCost(result.cost) }}</dd>
                <dt>{{ lang('本批请求上限','Calls per run') }}</dt><dd>{{ result.limit }}</dd>
                <dt>{{ lang('人格每日请求上限','Daily profile limit') }}</dt><dd>{{ result.daily_calls ?? '—' }}</dd>
                <dt>{{ lang('全局每日请求上限','Daily global limit') }}</dt><dd>{{ result.global_calls ?? '—' }}</dd>
                <dt>{{ lang('每日费用上限','Daily cost cap') }}</dt><dd>{{ estimateCost(result.budget?.daily_cost) }}</dd>
                <dt>{{ lang('剩余额度','Remaining budget') }}</dt><dd>{{ estimateCost(result.budget?.remaining_cost) }}</dd>
              </dl>
              <p class="mv3-warn">{{ lang('生成预览会把人格提示词、主题和记忆正文发给模型，可能外发并计费。新增主题和漏项会改变估算。不会请求远程嵌入。','Preview sends persona prompts, topics and memory text to the model. External processing and charges may apply. New topics and omissions affect estimates. No remote embedding requests.') }}</p>
              <p v-if="result.reason || result.budget?.reason" class="mv3-warn">{{ labelsForNotice(result.reason || result.budget.reason) }}</p>
              <p v-if="!result.model" class="mv3-warn">{{ lang('请在记忆设置中选择可用的模型。','Select a model in memory settings.') }}</p>
            </template>
            <template v-if="result.saved">
              <div class="mv3-progress">
                <span>{{ lang('新主题','New topics') }} {{ result.added }}</span>
                <span>{{ lang('原归属不变','Unchanged') }} {{ result.kept }}</span>
                <span>{{ lang('更换主主题','Moved') }} {{ result.moved }}</span>
                <span>{{ lang('主记录','Primary') }} {{ result.primary }}</span>
                <span>{{ lang('关联','Related') }} {{ result.related }}</span>
              </div>
              <p>{{ lang('预览已保存，当前目录未改变。应用只调整归属，不会合并主题。','Preview saved. Current topics are unchanged. Applying changes moves records without merging topics.') }}</p>
              <details v-if="result.combined?.length">
                <summary>{{ lang('检查多个主题归入同一主主题','Review topics grouped together') }} · {{ result.combined.length }}</summary>
                <p v-for="group in result.combined" :key="group.destination">{{ group.sources.join(' · ') }} → {{ group.destination }}</p>
              </details>
            </template>
          </template>
          <div class="mv3-row">
            <button v-if="result.can_generate" class="mv3-primary" type="button" data-v3-action="generate-preview" @click="classify('generate')">{{ result.saved ? lang('确认发送剩余项','Send remaining items') : lang('确认发送并生成预览','Send and generate preview') }}</button>
            <button v-if="result.ready" class="mv3-primary" type="button" data-v3-action="apply-preview" @click="classify('apply')">{{ lang('应用变更（不再生成）','Apply without generating again') }}</button>
            <button v-if="result.saved" type="button" @click="classify('cancel')">{{ lang('丢弃预览','Discard preview') }}</button>
            <button v-if="result.can_undo" type="button" @click="classify('undo')">{{ lang('撤销上次主题调整','Undo last assignment batch') }}</button>
          </div>
          <template v-if="result.items?.length">
            <small>{{ lang('每行首项为主主题，其余为关联。','First topic is primary, followed by related topics.') }}</small>
            <form class="mv3-row" @submit.prevent>
              <input v-model="query" @input="topicOffset=0" class="form-input" type="search" :aria-label="label('search')" :placeholder="lang('主题、别名或正文','Topic, alias or text')">
              <span>{{ topicMatches.length }}</span>
            </form>
            <div v-if="topicMatches.length>20" class="mv3-row mv3-pages">
              <button type="button" :disabled="!topicOffset" @click="topicOffset-=20">{{ lang('上一页','Previous') }}</button>
              <span>{{ topicOffset+1 }}–{{ Math.min(topicOffset+20,topicMatches.length) }}</span>
              <button type="button" :disabled="topicOffset+20>=topicMatches.length" @click="topicOffset+=20">{{ lang('下一页','Next') }}</button>
            </div>
            <div class="mv3-log" v-for="row in topicMatches.slice(topicOffset,topicOffset+20)" :key="row.id">
              <strong v-if="row.locked">{{ lang('人工保留','Locked') }} · </strong>{{ row.content }}
              <p><small>{{ row.before.join(' · ') || '—' }}</small>
                <template v-if="result.saved"> → {{ row.after.join(' · ') || lang('待处理','Pending') }}</template>
              </p>
            </div>
          </template>
        </article>
        <template v-if="route.kind==='advanced'">
          <article>
            <h3>{{ label('classification') }}</h3>
            <button type="button" data-v3-action="classification" :disabled="result.loadingOverview" @click="drill('classification','classification')">{{ result.loadingOverview ? lang('正在核对目录…','Checking topics…') : lang('本地估算、查看预览或撤销','Estimate locally, review or undo') }}</button>
          </article>
          <article>
            <h3>{{ lang('事实与向量对账','Facts and vector index') }}</h3>
            <dl>
              <template v-for="k in ['active','expired','forgotten']">
                <dt>{{ label(k) }}</dt><dd>{{ result[k] ?? '—' }}</dd>
              </template>
              <dt>{{ lang('索引','Index') }}</dt><dd>{{ label(result.vector_provider) }} · {{ result.vector_status==='pending'?lang('待重建','Rebuild pending'):label(result.vector_status) }}</dd>
              <dt>{{ lang('有效事实向量','Valid fact vectors') }}</dt><dd>{{ result.vector_count ?? '—' }}</dd>
              <dt>{{ lang('待建总数（事实、主题、总结）','Total pending (facts, topics, summaries)') }}</dt><dd>{{ result.vector_pending ?? '—' }}</dd>
              <dt>{{ lang('预计远程请求','Estimated remote requests') }}</dt><dd>{{ result.vector_estimated_requests ?? '—' }}</dd>
            </dl>
            <p class="mv3-warn" v-if="result.vector_auto_paused">{{ lang('自动补齐已暂停。上次发送未完成，请核对服务和用量后手动重建。','Automatic indexing paused. Check the service and usage before manually rebuilding an incomplete batch.') }}</p>
            <p v-else-if="result.vector_auto_rebuild && result.vector_pending && result.vector_provider!=='local'">{{ lang('空闲时将自动补齐。','Missing entries will be indexed automatically when idle.') }} {{ label('remoteDisclosure') }}</p>
            <p v-else-if="result.vector_status==='max_requests'">{{ lang('确认继续重建，只处理剩余索引。','Confirm another rebuild to process only the remaining entries.') }}</p>
            <p class="mv3-warn" v-if="['degraded','unavailable_index','untrusted_remote','paused_budget'].includes(result.vector_status)">
              {{ lang('向量检索暂不完整，仍可用关键词检索（BM25）查找事实和主题。','Vector search is incomplete. Keyword search (BM25) remains available for facts and topics.') }}
              {{ result.vector_status==='paused_budget' ? lang('请检查预算。','Check your budget.') : result.vector_provider==='local' ? lang('请检查本地模型并重建索引。','Check the local model and rebuild the index.') : lang('请检查远程向量服务配置和授权。','Check the remote embedding service settings and permissions.') }}
            </p>
            <div class="mv3-row">
              <button data-v3-action="repair" type="button" :disabled="!result.can_repair || !result.revision || !result.vector_provider || result.vector_provider==='none'" @click="reviewRepair">{{ repairLabel(result.vector_provider) }}</button>
              <button data-v3-action="recovery" type="button" @click="drill('recovery','recovery')">{{ label('recovery') }}</button>
            </div>
          </article>
          <p v-if="result.overviewError" class="mv3-warn">{{ label('unavailable') }}</p>
          <article v-if="result.overview?.organization?.pending || result.overview?.organization?.can_backfill || (result.overview?.organization?.legacy_index_missing && result.overview.organization.total)">
            <h3>{{ lang('旧记忆主题','Old memory topics') }}</h3>
            <template v-if="result.overview.organization.legacy_index_missing">
              <p class="mv3-warn">{{ lang('旧库索引缺失，暂时无法核对整理进度。','The legacy index is missing. Organization progress is unavailable.') }}</p>
              <template v-if="canBackfill(result.overview)">
                <p>{{ lang('仅在本机核验并恢复索引，不调用模型，不外发数据。','Verification and recovery run locally. No model calls and no data sent externally.') }}</p>
                <button type="button" data-v3-action="backfill" :disabled="!result.overview.revision" @click="backfill">{{ label('backfill') }}</button>
              </template>
              <p v-else>{{ lang('无可验证基线，无法恢复旧库索引。','No verifiable baseline is available to restore the legacy index.') }}</p>
            </template>
            <p v-else class="mv3-progress">
              <span v-if="result.overview.organization.inherited_topics!=null">{{ lang('继承主题','Inherited topics') }} · {{ result.overview.organization.inherited_topics }}</span>
              <span v-else>{{ lang('当前主题（含继承主题）','Current topics including inherited topics') }} · {{ result.overview.organization.topics }}</span>
              <span>{{ lang('模型已整理','Reviewed by model') }} · {{ result.overview.organization.covered }} / {{ result.overview.organization.total }}</span>
              <span>{{ label('needsReview') }} · {{ result.overview.organization.pending }}</span>
            </p>
            <template v-if="!result.overview.organization.legacy_index_missing && result.overview.organization.pending>0">
              <button type="button" data-v3-action="organize" :disabled="!result.overview.revision || result.overview.can_manual===false" @click="reviewOrganization">
                {{ notice?.organization ? lang('继续整理旧记忆主题','Continue organizing old memories') : label('organize') }}…
              </button>
              <small v-if="result.overview.can_manual===false">{{ lang('请检查记忆开关和记忆模型设置。','Check that memory and its model are enabled.') }}</small>
            </template>
          </article>
          <article>
            <h3>{{ lang('引擎与恢复','Engine and recovery') }} · {{ scope.version.engine }}</h3>
            <p>{{ lang('普通备份不包含完整恢复所需的全部数据。','An ordinary backup does not cover a full restore.') }}</p>
            <p>{{ lang('普通备份','Ordinary backup') }} · {{ label(result.backup?.warnings?.length?'warnings':result.backup?.status || 'unknownValue') }}</p>
            <p>{{ lang('完整恢复点','Full restore point') }} · {{ result.restore_point?.verified===true && result.restore_point?.verified_at ? lang('验证通过','Verified')+' · '+when(result.restore_point.verified_at) : lang('尚未核验','Not verified') }}</p>
            <div class="mv3-row">
              <button :data-v3-action="mode" v-for="mode in (scope.version.epoch === 0 ? ['restore'] : ['rollback','restore'])" type="button" @click="migrate(mode)">{{ label(mode) }}</button>
            </div>
          </article>
        </template>
        <memory-history v-if="route.kind==='advanced'" :center="center" :locale="locale" mode="cleanup"></memory-history>
        <template v-if="route.kind==='recovery'">
          <article v-for="row in result.items" :key="row.id">
            <small>{{ row.date }}</small><p>{{ row.content }}</p>
            <button data-v3-action="recover" type="button" :disabled="!row.can_restore" @click="preview('recover','recovery/'+enc(row.id)+'/restore',row.revision)">{{ label('recover') }}</button>
          </article>
        </template>
        <template v-if="result.items && listsPage">
          <p v-if="!result.items.length">{{ lang('没有记录','No records') }}</p>
          <div class="mv3-row mv3-pages" v-if="result.total>result.limit">
            <button data-v3-action="previous" type="button" :disabled="!result.offset" @click="paginate(Math.max(0,result.offset-result.limit))">{{ lang('上一页','Previous') }}</button>
            <span>{{ result.offset+1 }}–{{ result.offset+result.items.length }} / {{ result.total }}</span>
            <button data-v3-action="next" type="button" :disabled="result.offset+result.limit>=result.total" @click="paginate(result.offset+result.limit)">{{ lang('下一页','Next') }}</button>
          </div>
        </template>
      </template>
    </div>
  </template>
</section>`,
  };
  return {resolve,invalidate,reviewReason,setMigrationPreview(provider) { migrationPreview=provider; }};
})();
