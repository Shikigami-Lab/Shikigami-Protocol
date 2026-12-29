// Shikigami Protocol — Frontend App (Vue 3 Options API, no build step)
// P2: SSE streaming chat + WebSocket TTS audio
// P3: Electron detection + screenshot IPC
// P5: History loading + SSE broadcast sync (multi-client / LAN)

// 每次请求时按当前页 location 计算，避免缓存或加载顺序导致 HTTPS 页仍用 http/ws（内网穿透必用）
function getBaseUrl() {
  const o = window.location.origin;
  const p = window.location.protocol || 'http:';
  const h = window.location.hostname || '127.0.0.1';
  const port = window.location.port || '7788';
  if (o && o !== 'null' && p !== 'file:') return o;
  return (p === 'file:' ? 'http:' : p) + '//' + h + ':' + port;
}
function getWsUrl() {
  const p = window.location.protocol || 'http:';
  const h = window.location.hostname || '127.0.0.1';
  const port = window.location.port || '7788';
  // 页面为 HTTPS 或通过隧道域名访问时必须用 wss，否则浏览器会拦截
  const pageIsHttps = (p === 'https:') || (typeof window.location.href === 'string' && window.location.href.indexOf('https://') === 0);
  const isTunnelHost = h && !/^localhost$|^127\.0\.0\.1$|^\[::1\]$/.test(h) && (/\.(cpolar|ngrok|natapp|frp|sakura|loophole)\./i.test(h) || /\.[a-z]{2,}$/.test(h));
  const isSecure = pageIsHttps || isTunnelHost;
  const scheme = isSecure ? 'wss:' : 'ws:';
  const portPart = (isSecure && !window.location.port) ? '' : (':' + (window.location.port || port));
  return scheme + '//' + h + portPart;
}
window.getBaseUrl = getBaseUrl;
window.getWsUrl = getWsUrl;

function observeChatInput(vm) {
  const input = vm.$refs.chatTextarea;
  const messages = vm.$refs.messagesArea;
  const nativeSizing = window.CSS?.supports('field-sizing', 'content');
  // Older browsers need explicit sizing, including drafts inserted by Vue.
  const fit = () => {
    const top = messages.scrollTop;
    input.style.height = 'auto';
    if (!input.value) return;
    const border = input.offsetHeight - input.clientHeight;
    input.style.height = (input.scrollHeight + border) + 'px';
    // The temporary shrink can clamp the scroll offset while we measure.
    if (messages.scrollTop !== top) messages.scrollTop = top;
  };
  if (!nativeSizing) vm.$watch('inputText', fit, { flush: 'post' });
  if (!window.ResizeObserver) return;
  let width = 0;
  let height = input.offsetHeight;
  const observer = new ResizeObserver(() => {
    if (!nativeSizing && width !== input.clientWidth) {
      fit();
      width = input.clientWidth;
    }
    const growth = input.offsetHeight - height;
    height = input.offsetHeight;
    // Keep the latest bubble in view without pulling a reader out of history.
    if (growth > 0 && messages.scrollHeight - messages.clientHeight - messages.scrollTop <= growth + 2) {
      messages.scrollTop = messages.scrollHeight;
    }
  });
  observer.observe(input);
  return observer;
}

// ── Chat command registry: the single source for the ⌘ panel and inline "/" suggestions ──
// Trailing space in insert = takes an argument; run: true = no argument, runs on click; kw = zh/en search words
const CHAT_COMMANDS = [
  { insert: 'AI 续写', labelKey: 'cmdAiContinueLabel', descKey: 'cmdAiContinueDesc', groupKey: 'commandsGroupWriting', composeAssistMode: 'continue', kw: 'ai continue writing 续写 草稿' },
  { insert: 'AI 帮我写回复', labelKey: 'cmdAiReplyLabel', descKey: 'cmdAiReplyDesc', groupKey: 'commandsGroupWriting', composeAssistMode: 'reply', kw: 'ai reply response 回复 起草' },
  { insert: '/topic',          argKey: '',                   descKey: 'cmdTopicDesc',        groupKey: 'commandsGroupTopic',  run: true,  kw: 'topic new fresh 话题 新鲜 趋势' },
  { insert: '/fact list',      argKey: '',                   descKey: 'cmdFactListDesc',     groupKey: 'commandsGroupMemory', run: true,  kw: 'fact list 事实 列出 置顶' },
  { insert: '/fact add ',      argKey: 'cmdFactAddArg',      descKey: 'cmdFactAddDesc',      groupKey: 'commandsGroupMemory', run: false, kw: 'fact add 记住 添加 事实' },
  { insert: '/fact delete ',   argKey: 'cmdFactDeleteArg',   descKey: 'cmdFactDeleteDesc',   groupKey: 'commandsGroupMemory', run: false, kw: 'fact delete 删除 忘记' },
  { insert: '/recall ',        argKey: 'cmdRecallArg',       descKey: 'cmdRecallDesc',       groupKey: 'commandsGroupMemory', run: false, kw: 'recall 回忆 搜索 记忆' },
  { insert: '/memory status',  argKey: '',                   descKey: 'cmdMemoryStatusDesc', groupKey: 'commandsGroupMemory', run: true,  kw: 'memory status 记忆 状态' },
  { insert: '/todo list',      argKey: '',                   descKey: 'cmdTodoListDesc',     groupKey: 'commandsGroupTodo',   run: true,  kw: 'todo list 待办 列出' },
  { insert: '/todo add ',      argKey: 'cmdTodoAddArg',      descKey: 'cmdTodoAddDesc',      groupKey: 'commandsGroupTodo',   run: false, kw: 'todo add 待办 添加' },
  { insert: '/todo complete ', argKey: 'cmdTodoCompleteArg', descKey: 'cmdTodoCompleteDesc', groupKey: 'commandsGroupTodo',   run: false, kw: 'todo complete 待办 完成' },
  { insert: '/todo delete ',   argKey: 'cmdTodoDeleteArg',   descKey: 'cmdTodoDeleteDesc',   groupKey: 'commandsGroupTodo',   run: false, kw: 'todo delete 待办 删除' },
  { insert: '/timer ',         argKey: 'cmdTimerArg',        descKey: 'cmdTimerDesc',        groupKey: 'commandsGroupTimer',  run: false, kw: 'timer 计时 倒计时 提醒' },
  { insert: '/timer list',     argKey: '',                   descKey: 'cmdTimerListDesc',    groupKey: 'commandsGroupTimer',  run: true,  kw: 'timer list 计时 列出' },
  { insert: '/timer stop ',    argKey: 'cmdTimerStopArg',    descKey: 'cmdTimerStopDesc',    groupKey: 'commandsGroupTimer',  run: false, kw: 'timer stop 计时 停止' },
  { insert: '/search ',        argKey: 'cmdSearchArg',       descKey: 'cmdSearchDesc',       groupKey: 'commandsGroupSearch', run: false, kw: 'search 搜索 查' },
  { insert: '/help',           argKey: '',                   descKey: 'cmdHelpDesc',         groupKey: 'commandsGroupOther',  run: true,  kw: 'help 帮助 命令' },
];

/**
 * Inline "/" suggestions for the chat input, derived from CHAT_COMMANDS.
 * Returns { mode, items }; mode decides what Enter does:
 *   'token'    Still typing the command token ("/rec", or "/rec " with nothing after it).
 *              Keyword filter over name, keywords and description; Enter completes.
 *   'args'     The first token is a known command ("/recall", "/todo") and whitespace follows.
 *              Only that command family is listed, matched by name prefix and never by
 *              description words; Enter sends the text exactly as typed.
 *   'keywords' Unknown first token followed by more words ("/ reminder"). Keyword search for
 *              discovery; Tab or click picks a command, Enter sends the text as typed.
 */
function suggestSlashCommands(txt, t) {
  if (!txt.startsWith('/') || txt.includes('\n') || txt.length > 40) return { mode: '', items: [] };
  const [, token, gap, rest] = /^\/(\S*)(\s*)([\s\S]*)$/.exec(txt);
  const head = '/' + token.toLowerCase();
  const headOf = c => c.insert.split(' ')[0].toLowerCase();
  if (gap && CHAT_COMMANDS.some(c => headOf(c) === head)) {
    const typed = txt.toLowerCase().replace(/\s+/g, ' ');
    const name = c => c.insert.trim().toLowerCase();
    // leadsTo: the typed text is still a prefix of this command name (a subcommand being typed).
    // Those rank before names that are already complete and followed by an argument.
    const leadsTo = c => (name(c) + ' ').startsWith(typed);
    const items = CHAT_COMMANDS
      .filter(c => headOf(c) === head && (leadsTo(c) || typed.startsWith(name(c) + ' ')))
      .sort((a, b) => leadsTo(b) - leadsTo(a));
    return { mode: 'args', items: items.slice(0, 8) };
  }
  const words = txt.slice(1).toLowerCase().split(/\s+/).filter(Boolean);
  // Names starting with the typed token rank before description-only hits, so an exact
  // "/search" is not completed to /recall (whose English description mentions "search").
  const byName = c => c.insert.toLowerCase().startsWith(head);
  const items = CHAT_COMMANDS
    .filter(c => !c.composeAssistMode && words.every(w => (c.insert + ' ' + c.kw + ' ' + t(c.descKey)).toLowerCase().includes(w)))
    .sort((a, b) => byName(b) - byName(a));
  return { mode: rest ? 'keywords' : 'token', items: items.slice(0, 8) };
}

/** Recently used commands from localStorage; anything but an array of strings yields []. */
function loadRecentCommands() {
  try {
    const list = JSON.parse(localStorage.getItem('recentCommands') || '[]');
    return Array.isArray(list) && list.every(x => typeof x === 'string') ? list : [];
  } catch (_) {
    return [];   // malformed JSON or blocked storage must never stop the app from mounting
  }
}

// Detect Electron runtime (preload.js sets window.electronAPI)
const IS_ELECTRON = !!(window.electronAPI && window.electronAPI.isElectron);

/** 首次访问且无服务端/本地已保存语言时：浏览器任意语言标签以 zh 开头 → 中文界面，否则英文。 */
function inferLocaleFromNavigator() {
  try {
    const list = (typeof navigator !== 'undefined' && navigator.languages && navigator.languages.length)
      ? navigator.languages.slice()
      : [];
    if (typeof navigator !== 'undefined' && navigator.language) {
      list.push(navigator.language);
    }
    for (const tag of list) {
      const low = String(tag).toLowerCase();
      if (low.startsWith('zh')) return 'zh';
    }
    return 'en';
  } catch (_) {
    return 'zh';
  }
}

// Unique ID for this browser tab — used to suppress duplicate messages from our own sends
const CLIENT_ID = ([1e7]+-1e3+-4e3+-8e3+-1e11).replace(/[018]/g, c =>
  (c ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> c / 4).toString(16));

function createChatRequestId() {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  // LAN HTTP pages may not expose randomUUID; retain a cryptographic v4 fallback.
  return ([1e7]+-1e3+-4e3+-8e3+-1e11).replace(/[018]/g, c =>
    (c ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> c / 4).toString(16));
}

// A lost transport may already have started a tool. Ask only for the original
// receipt, never for a new generation. Keep the frozen post-VLM payload in RAM.
async function recoverChatReceipt(url, payload, signal) {
  if (signal.aborted) return null;
  try {
    const response = await fetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
      body: JSON.stringify({ ...payload, replay_only: true }),
    });
    if (!response.ok) return null;
    const line = (await response.text()).split('\n').find(row => row.startsWith('data: '));
    const data = JSON.parse(line.slice(6));
    if (data.replay && data.request_id === payload.request_id && data.turn_id) return data;
  } catch (_) { /* Keep the original transport error. */ }
  return null;
}

// Configure marked
marked.setOptions({ breaks: true, gfm: true });

// ── External link clicks ─────────────────────────────────────────────────────
// marked renders bare <a href="https://…"> without a target. In Electron a click navigates the
// main window in place: the whole Vue app is replaced by the external page, and with the menu
// bar hidden there is no way back except restarting. So every external link is handed to the
// system browser here and the app window itself never leaves.
// main.js's will-navigate guard is the backstop for the same problem if anything slips past this.
// A document-level delegate instead of overriding marked's renderer.link: it does not depend on
// the marked version (v15's link({href,title,tokens}) signature differs from older releases) and
// it covers dynamically inserted links from any source.
document.addEventListener('click', (e) => {
  const a = e.target && e.target.closest && e.target.closest('a[href]');
  if (!a) return;
  const href = a.getAttribute('href') || '';
  // Anchors, relative paths, mailto etc. keep native behaviour (in-app links like docs-viewer use target=_blank)
  if (!/^https?:\/\//i.test(href)) return;
  if (a.origin === window.location.origin) return;   // same origin (local server): allow
  e.preventDefault();
  if (IS_ELECTRON && window.electronAPI) window.electronAPI.openExternal(href);
  else window.open(href, '_blank', 'noopener,noreferrer');
});

// ── UI debug logger ───────────────────────────────────────────────────────────
// Only fixed actions may reach either sink. Never stringify caller-supplied details.
const UI_LOG_ACTIONS = new Map([
  ['VLM', [
    'image pending, requesting description...', 'description received', 'description request failed',
    'screen capture stopped', 'screen share ended by user', 'screen capture started',
    'screen capture failed', 'grabFrame failed', 'screenshot captured', 'image attached',
  ]],
  ['heartbeat', [
    'token stream done, TTS fired', 'screenshot_request received, capturing...',
    'Electron screenshot captured', 'Electron capture failed', 'browser screenshot captured',
    'no screenshot available (enable screen share in toolbar)', 'screenshot uploaded', 'screenshot upload error',
  ]],
  ['conv', ['barge-in monitor started', 'barge-in monitor failed (mic permission?)', 'barge-in: interrupting TTS']],
  ['stt', ['wav convert failed']],
  ['todos', ['addTodo failed', 'addTodo error']],
]);

function writeUiEvent(level, prefix, msg) {
  if (level !== 'debug' && level !== 'warn') return;
  if (!UI_LOG_ACTIONS.get(prefix)?.includes(msg)) return;
  console[level](`[${prefix}]`, msg);
  fetch(getBaseUrl() + API_PATHS.debugUiLog(), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    referrerPolicy: 'no-referrer',
    body: JSON.stringify({ prefix, level, msg, data: {} }),
  }).catch(() => {});
}
function uiLog(prefix, msg) { writeUiEvent('debug', prefix, msg); }
function uiWarn(prefix, msg) { writeUiEvent('warn', prefix, msg); }

const App = {
  mixins: [SettingsMixin, AgentUIMixin, ComposeAssistMixin],
  // 把 t() 注入给全局组件（components.js）。子组件 inject('gt') 即可调用；
  // 因 t() 内部读 this.locale（响应式），子组件渲染时建立依赖，切语言会重渲染。
  provide() {
    return { gt: this.t.bind(this) };
  },
  data() {
    return {
      // Chat state
      messages: [],
      inputText: '',
      pendingEdit: null,
      committingEdit: false,
      isStreaming: false,
      streamingText: '',

      // Session state
      sessions: [],
      proactiveNotices: {},
      proactiveSeen: {},
      sessionDragging: false,
      sessionDragOverId: null,
      sessionDragActiveId: null,   // 触屏拖拽：当前被拖动的 session id
      supportsHtml5Drag: true,     // 是否启用 draggable（移动端通常不可靠）
      currentSessionId: null,
      currentSessionName: '...',
      currentSessionAvatar: '',
      outOfSyncWithServer: false,  // 本端显示的人物与服务器当前人物不一致时为 true

      // 群聊（步骤 4b）
      groups: [],
      pinnedGroupIds: [],  // 置顶群组 id 列表，顺序即显示顺序，存 localStorage
      currentGroupId: null,
      currentGroup: null,
      showCreateGroupModal: false,
      createGroupName: '',
      createGroupSelectedIds: [],
      createGroupProfiles: [],
      groupChatStreamingSender: '',  // 当前正在流式回复的 AI 名字
      _groupChatAbortController: null,  // 群聊流式请求的中断控制器
      _chatAbortController: null,       // 单聊流式请求的中断控制器
      showGroupSettingsModal: false,
      confirmingDeleteGroup: false,  // 内联二次确认，与设置页 confirm-bar 风格一致
      groupSettingsName: '',
      groupSettingsParticipants: [],
      groupSettingsInviteProfiles: [],
      groupSettingsMaxReplies: 0,  // 0 = 不限制（步骤6）
      groupSettingsOrchestrator: 'random',  // random | fixed
      groupSettingsSystemHint: '',
      groupChatSenderFilter: '',   // 主聊天视图：按 sender 筛选，空=全部
      groupChatSearchQuery: '',    // 主聊天视图：搜索群内消息
      groupSearchResults: [],      // 主聊天视图：搜索结果（可选）
      // 群组设置弹窗内「记录编辑」独立状态（仅影响弹窗内列表，不影响主视图）
      groupSettingsRecordFilter: '',
      groupSettingsRecordSearchQuery: '',
      groupSettingsRecordSearchResults: [],
      groupSettingsRecordList: [],       // 最近记录（打开设置自动加载 + 加载更多）
      groupSettingsRecordTotal: 0,
      groupSettingsRecordOffset: 0,
      groupSettingsRecordLimit: 50,
      groupSettingsRecordLoading: false,

      // Locale（首访实际默认值在 mounted 里按 navigator 推断，此处仅作占位）
      localeRevision: 0,
      savedLocale: null,
      locale: localStorage.getItem('locale') || 'zh',

      // UI state
      statusText: '',
      statusSource: null,
      ttsEnabled: false,
      isElectron: IS_ELECTRON,
      sidebarOpen: window.innerWidth >= 769,
      sidebarMobile: window.innerWidth < 769,
      appVersion: '…',   // 从 GET /version 拉取，设置页显示

      // TTS WebSocket
      _ttsWs: null,
      isPlayingAudio: false,
      _audioCtx: null,
      _audioUnlockAttached: false,
      _audioUnlockRef: null,       // ref for removing unlock listener on unmount

      // Completed replays are scoped to the speaking profile and message.
      // Only committed to _ttsCache on natural playback completion (not on interrupt).
      _ttsCache: {},
      _voiceSequence: 0,
      _ttsCacheOrder: [],           // insertion order for LRU eviction (max 10 entries)

      // SSE broadcast subscription (multi-client sync)
      _sseSource: null,
      historyRefreshPending: false,
      _sseSessionId: null,  // 当前已订阅的 sessionId，用于幂等：同一 session 不重复建连

      // ASE proactive speech streaming state (tokens arrive via SSE broadcast)
      _aseStreaming: false,
      _aseStreamBuf: '',

      // Screen capture — persistent stream for browser (non-Electron) ASE screenshots
      _screenStream: null,
      screenShareActive: false,

      // VLM — pending screenshot captured by Electron IPC (base64 data URL)
      pendingScreenshot: null,
      pendingImageType: 'screenshot',  // 'screenshot' | 'upload' — 随 pendingScreenshot 一起设置，供 VLM 用不同 prompt

      // P4 — Status panel（群聊下用人格选择器选中的 profile 查状态）
      showStatusPanel: false,
      selectedStatusProfileId: null,  // 群聊时「查看谁的状态」
      currentStatus: { emotion_state: null, affinity_state: null, available_emotions: [] },

      // 频率面板（与状态面板并列；单聊=当前人格，群聊可切换人格）
      showCadencePanel: false,
      selectedCadenceProfileId: null,
      userActivity: {},
      editEnergy: 80,
      editEmotion: '',
      editAffinityDelta: 0,
      _statusPollTimer: null,

      // ASE / Reflection panel
      showAsePanel: false,
      aseStatus: {},
      _asePollTimer: null,

      // Pagination — only render the most recent N messages
      msgDisplayCount: 60,

      // P5-B — Bubble operations
      _historyOffset: 0,   // messages skipped by limit=200 loading (for store-index calc)

      // P5-C — Toolbar panel toggles
      showCommandsPanel: false,
      showToolbarConfig: false,

      // Command UX: inline "/" suggestions, panel search, recently used
      slashSelIdx: 0,
      slashDismissed: false,   // Esc hides the dropdown until the input changes again
      cmdPanelQuery: '',
      recentCommands: loadRecentCommands(),

      // Toolbar button visibility config (P5-C)
      toolbarConfig: {
        tts:         { label: 'TTS',   icon: 'volume-2', enabled: true },
        voiceInput:  { label: '语音输入', icon: 'mic', enabled: true },
        convMode:    { label: '对话模式', icon: 'audio-lines', enabled: true, sttRequired: true },
        screenshot:  { label: '截图',  icon: 'camera', enabled: true, electronOnly: true },
        screenShare: { label: '屏幕共享', icon: 'monitor-up', enabled: true, webOnly: true },
        uploadImage: { label: '上传图片', icon: 'image-plus', enabled: true },
        commands:    { label: '命令',  icon: 'command', enabled: true },
      },

      // Workspace Plans tab
      todos: [],
      todoOwner: 'user',
      workspaceProfileEpoch: 0,
      todoFetchSequence: 0,
      newTodoText: '',

      // Workspace Reminders tab
      timerList: [],
      timerFetchSequence: 0,
      newTimerLabel: '',
      newTimerMinutes: 1,
      newTimerSeconds: 0,
      timerSaving: false,
      timerError: '',
      _timerRefreshId: null,

      // STT 语音输入（方案 B：服务端 faster-whisper）
      sttConfig: { enabled: true, language: 'zh' },
      voiceRecording: false,
      _mediaRecorder: null,
      _voiceStream: null,
      _voiceVadSilenceStart: null,
      _voiceRecordStartTime: 0,
      _voiceVadIntervalId: null,
      _voiceConversationTimerId: null,  // 语音对话模式：回复结束后自动再次开始录音的定时器
      voiceInputResultMode: 'fill',  // 'fill' | 'send'，从 localStorage 恢复
      voiceConversationMode: false,  // 语音对话模式：识别后立即发送，回复结束后自动再次录音
      voiceConversationResumeDelayMs: 3500,  // 回复结束或未说话后多少毫秒自动开始下一轮录音（TTS 禁用时生效）
      voiceInputLang: 'zh',
      // 对话模式 barge-in 监听器（TTS 播放中检测到说话 → 立即打断并开始录音）
      _bargeInMonitorId: null,
      _bargeInStream: null,
      _bargeInCtx: null,
      sttNoSpeechThreshold: 0.9,
      sttLogProbThreshold: -2.0,
      voiceSilenceTimeoutMs: 500,
      voiceMaxDurationMs: 30000,
      voiceMinDurationMs: 500,
      voiceVadEnabled: true,
    };
  },

  async mounted() {
    this._composerObserver = observeChatInput(this);
    this._sidebarMedia = window.matchMedia('(max-width: 768px)');
    this._sidebarMedia.addEventListener('change', this.onSidebarMediaChange);
    // Locale 优先级：服务端 ui_prefs > localStorage > 浏览器语言推断（仅当两者皆无有效值）
    const startupLocaleRevision = this.localeRevision;
    let preferencesLoaded = false;
    let prefs = {};
    try {
      const prefsRes = await fetch(getBaseUrl() + '/api/preferences', {cache:'no-store'});
      if (prefsRes.ok) {
        prefs = await prefsRes.json();
        preferencesLoaded = true;
        if (prefs.locale === 'zh' || prefs.locale === 'en') {
          if (this.localeRevision === startupLocaleRevision) {
            this.savedLocale = prefs.locale;
            this.applyLocale(prefs.locale);
          }
        }
        if (Object.prototype.hasOwnProperty.call(prefs, 'theme') && typeof prefs.theme === 'string') {
          document.documentElement.setAttribute('data-theme', prefs.theme);
          localStorage.setItem('theme', prefs.theme);
        }
      }
    } catch (_) {}

    if (!Object.prototype.hasOwnProperty.call(prefs, 'theme') || typeof prefs.theme !== 'string') {
      const ts = localStorage.getItem('theme');
      if (ts !== null) {
        document.documentElement.setAttribute('data-theme', ts);
        try {
          await fetch(getBaseUrl() + '/api/preferences', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ theme: ts }),
          });
        } catch (_) {}
      }
    }

    if (this.localeRevision === startupLocaleRevision && !this.savedLocale) {
      const stored = localStorage.getItem('locale');
      const initial = ['zh','en'].includes(stored) ? stored : inferLocaleFromNavigator();
      this.applyLocale(initial);
      if (preferencesLoaded) await this.persistLocale(initial);
      else if (initial !== 'zh') this.showToastKey('localeReadFailed', 'error');
    }

    if (typeof this.loadEmotionStandardKeys === 'function')
      await this.loadEmotionStandardKeys();

    // Set initial statusText with correct locale
    this.setStatus('statusConnecting');

    // 移动端/触屏环境：HTML5 draggable 通常不可用 → 用 Pointer Events 自己做拖拽排序
    try {
      const hoverNone = window.matchMedia && window.matchMedia('(hover: none)').matches;
      const hasPointer = typeof window.PointerEvent === 'function';
      this.supportsHtml5Drag = !(hoverNone && hasPointer);
    } catch (_) {
      this.supportsHtml5Drag = true;
    }

    // Restore TTS state before doing anything (so watch fires if true)
    const savedTts = localStorage.getItem('ttsEnabled');
    if (savedTts === 'true') this.ttsEnabled = true;
    const savedVoiceMode = localStorage.getItem('voiceInputResultMode');
    if (savedVoiceMode === 'send' || savedVoiceMode === 'fill') this.voiceInputResultMode = savedVoiceMode;
    // Continuous capture always starts from the conversation button or an active call.
    const resumeDelay = localStorage.getItem('voiceConversationResumeDelayMs');
    if (resumeDelay != null) this.voiceConversationResumeDelayMs = Math.max(2000, Math.min(30000, parseInt(resumeDelay, 10) || 3500));
    const v = localStorage.getItem('voiceInputLang'); if (['zh','en','ja','ko','auto'].includes(v)) this.voiceInputLang = v;
    const ns = localStorage.getItem('sttNoSpeechThreshold'); if (ns != null) this.sttNoSpeechThreshold = Math.max(0.5, Math.min(0.95, parseFloat(ns) || 0.9));
    const lp = localStorage.getItem('sttLogProbThreshold'); if (lp != null) this.sttLogProbThreshold = Math.max(-3, Math.min(0, parseFloat(lp) || -2));
    const t = localStorage.getItem('voiceSilenceTimeoutMs'); if (t != null) this.voiceSilenceTimeoutMs = Math.max(300, parseInt(t, 10) || 500);
    const m = localStorage.getItem('voiceMaxDurationMs'); if (m != null) this.voiceMaxDurationMs = Math.max(5000, parseInt(m, 10) || 30000);
    const n = localStorage.getItem('voiceMinDurationMs'); if (n != null) this.voiceMinDurationMs = Math.max(200, parseInt(n, 10) || 500);
    this.voiceVadEnabled = localStorage.getItem('voiceVadEnabled') !== 'false';

    fetch(getBaseUrl() + API_PATHS.version()).then(r => r.json()).then(d => {
      this.appVersion = 'v' + (d.version || '0.0.0');
    }).catch(() => { this.appVersion = 'v0.0.0'; });

    if (window.electronAPI && window.electronAPI.onUpdateStatus) {
      window.electronAPI.onUpdateStatus(({ status, version, percent }) => {
        this.updateStatus = status;
        if (version)  this.updateVersion = version;
        if (percent !== undefined) this.updatePercent = percent;
      });
    }

    await this.loadSessions();
    await this.loadGroups();
    try {
      const pinned = localStorage.getItem('pinnedGroupIds');
      if (pinned) {
        const arr = JSON.parse(pinned);
        if (Array.isArray(arr)) this.pinnedGroupIds = arr;
      }
    } catch (_) {}
    let restoredGroup = false;
    try {
      const savedGroupId = localStorage.getItem('currentGroupId');
      if (savedGroupId && this.groups && this.groups.length) {
        const g = this.groups.find(gr => gr.group_id === savedGroupId);
        if (g) {
          await this.switchToGroup(g);
          restoredGroup = true;
        } else {
          localStorage.removeItem('currentGroupId');
        }
      }
    } catch (_) {}
    if (!restoredGroup && this.currentSessionId) {
      await this.loadHistory(this.currentSessionId);
      this.subscribeEvents(this.currentSessionId);
      this.fetchStatus();
      this.fetchAseStatus();
      if (!this._statusPollTimer) {
        this._statusPollTimer = setInterval(() => this.fetchStatus(), 30000);
      }
    }
    this.setStatus('statusReady');
    this.loadSystemConfig();
    this.loadSttConfig();
    this._loadToolbarConfig();
    if (this.currentSessionId) await this.refreshTodos();

    // 辅助引擎健康检查（启动时 + 每60s轮询）
    this.loadEngineWarnings();
    this._engineWarnTimer = setInterval(() => this.loadEngineWarnings(), 60000);

    // 启动时检测配置是否完整，用于显示设置按钮红点
    this.loadSetupGuide();

    // Close toolbar panels when clicking outside
    this._outsideClickHandler = (e) => {
      if (!e.target.closest('.toolbar-panel-wrap') && !e.target.closest('.toolbar-btn.toolbar-gear')) {
        this.showCommandsPanel = false;
        this.showToolbarConfig = false;
      }
    };
    document.addEventListener('click', this._outsideClickHandler);

    // 多端对齐：切回本页时以服务端当前会话为准（群聊时不做切换，避免最小化恢复后回到单聊）
    this._visibilityHandler = () => {
      if (document.visibilityState !== 'visible') return;
      if (this.currentGroupId || this.isStreaming || this.pendingEdit) return this.refreshVisibleHistory();
      const prevId = this.currentSessionId;
      this.loadSessions().then(() => {
        if (this.currentGroupId) return;
        if (this.currentSessionId === prevId) return this.refreshVisibleHistory();
        if (this.currentSessionId && this.currentSessionId !== prevId) {
          this.loadHistory(this.currentSessionId);
          this.subscribeEvents(this.currentSessionId);
          this.fetchStatus();
          this.fetchAseStatus();
          this.refreshTodos();
        }
      });
    };
    document.addEventListener('visibilitychange', this._visibilityHandler);

    // 周期性检测与服务器当前人物是否一致（仅单聊；群聊下不比较，不显示「与服务器人物不一致」）
    this._sessionSyncTimer = setInterval(() => {
      if (document.visibilityState !== 'visible') return;
      if (this.currentGroupId) return;
      fetch(getBaseUrl() + API_PATHS.sessionsCurrent())
        .then(r => r.ok ? r.json() : {})
        .then(data => {
          const serverCurrent = data.current_id || null;
          if (serverCurrent != null && this.currentSessionId !== serverCurrent) {
            this.outOfSyncWithServer = true;
          }
        })
        .catch(() => {});
    }, 20000);

    // Fix iOS/iPadOS Safari: virtual keyboard causes two problems:
    //   1. height shrinks when keyboard appears (visualViewport.height decreases)
    //   2. browser scrolls layout viewport so input is visible → visualViewport.offsetTop > 0
    //      → #app (position:fixed; top:0) drifts above the visible area
    //
    // Two-track solution:
    //   TRACK A — keyboard appear: visualViewport resize/scroll → apply vv.height + offsetTop
    //   TRACK B — keyboard dismiss: focusout → after 300ms animation, if no input is focused,
    //             clear inline styles so CSS (height:100dvh; top:0) takes over cleanly.
    //   This avoids relying on iPad's unreliable vp events for the "restore" path.
    const appEl = document.getElementById('app');
    if (window.visualViewport && appEl) {
      const clearVpStyles = () => {
        appEl.style.height = '';
        appEl.style.top    = '';
        window.scrollTo(0, 0);
        document.documentElement.scrollTop = 0;
        document.body.scrollTop = 0;
      };

      this._vpResizeHandler = () => {
        const vv = window.visualViewport;
        // 仅在大屏（iPad/桌面）做“键盘已关”判断，避免手机端误清导致键盘弹起时看不到输入框
        const isWide = window.innerWidth >= 768;
        const threshold = window.innerHeight * 0.7;
        if (isWide && vv.height >= threshold) {
          clearVpStyles();
          return;
        }
        appEl.style.height = vv.height + 'px';
        appEl.style.top    = vv.offsetTop + 'px';
      };
      window.visualViewport.addEventListener('resize', this._vpResizeHandler);
      window.visualViewport.addEventListener('scroll', this._vpResizeHandler);
      this._vpResizeHandler();

      // TRACK B: on focusout, wait for keyboard animation then reset if no input focused
      this._vpFocusOutHandler = () => {
        setTimeout(() => {
          const a = document.activeElement;
          if (!a || (a.tagName !== 'INPUT' && a.tagName !== 'TEXTAREA')) {
            clearVpStyles();
          }
        }, 300);
      };
      document.addEventListener('focusout', this._vpFocusOutHandler);
    }
  },

  unmounted() {
    this._composerObserver?.disconnect();
    this._sidebarMedia?.removeEventListener('change', this.onSidebarMediaChange);
    if (this._captureErrorResetTimer) clearTimeout(this._captureErrorResetTimer);
    if (this._audioUnlockRef) {
      document.removeEventListener('click', this._audioUnlockRef);
      document.removeEventListener('touchstart', this._audioUnlockRef);
      document.removeEventListener('keydown', this._audioUnlockRef);
      this._audioUnlockRef = null;
    }
    if (this._sseSource) this._sseSource.close();
    if (this._screenStream) {
      this._screenStream.getTracks().forEach(t => t.stop());
      this._screenStream = null;
    }
    if (this._statusPollTimer) clearInterval(this._statusPollTimer);
    if (this._asePollTimer) clearInterval(this._asePollTimer);
    this.stopTimerDisplay();
    if (this._engineWarnTimer) clearInterval(this._engineWarnTimer);
    if (this._outsideClickHandler) document.removeEventListener('click', this._outsideClickHandler);
    if (this._visibilityHandler) document.removeEventListener('visibilitychange', this._visibilityHandler);
    if (this._sessionSyncTimer) clearInterval(this._sessionSyncTimer);
    if (this._vpResizeHandler) {
      window.visualViewport?.removeEventListener('resize', this._vpResizeHandler);
      window.visualViewport?.removeEventListener('scroll', this._vpResizeHandler);
    }
    if (this._vpFocusOutHandler) document.removeEventListener('focusout', this._vpFocusOutHandler);
  },

  methods: {
    /* ─────────────────── i18n ─────────────────── */

    t(key) {
      return window.LOCALES?.[this.locale]?.[key] ?? key;
    },
    displaySender(message) {
      if (message.role === 'user' && (!message.sender || message.sender === '用户')) return this.t('groupSettingsRoleUser');
      return message.sender || '';
    },
    setStatus(key, params, suffix = '') {
      // Preserve the string interface for integrations and keep the translation
      // key separately. Never infer a key from chat text or an error string.
      const source = { key, params, suffix };
      this.statusText = params ? this.formatNotice(source) : this.t(key) + suffix;
      this.statusSource = { ...source, text: this.statusText };
    },
    setLocale(lang) {
      if (!['en','zh'].includes(lang)) return;
      if (!this.savedLocale) this.savedLocale = this.locale;
      this.localeRevision++;
      this.applyLocale(lang);
      return this.persistLocale(lang);
    },
    applyLocale(lang) {
      this.locale = lang;
      document.documentElement.lang = lang;
      try { localStorage.setItem('locale', lang); } catch (_) {}
      const source = this.statusSource;
      if (source && this.statusText === source.text) {
        source.text = this.statusText = this.formatNotice(source);
      }
      for (const toast of this.toasts || []) {
        if (toast.source) toast.msg = this.formatNotice(toast.source);
      }
    },
    persistLocale(lang) {
      const revision = this.localeRevision;
      return this.queueSettingsWrite('ui-locale', async () => {
        try {
          const response = await fetch(getBaseUrl() + '/api/preferences', {
            method:'POST', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({locale:lang}),
          });
          if (!response.ok || (await response.json()).locale !== lang) throw new Error();
          this.savedLocale = lang;
          return true;
        } catch (_) {
          if (revision === this.localeRevision) {
            this.applyLocale(this.savedLocale || 'zh');
            this.showToastKey('localeSaveFailed','error');
          }
          return false;
        }
      });
    },

    /* ─────────────────── Sessions ─────────────────── */

    closeSidebar() {
      this.$refs.sidebarGroups?.hidePopover();
      this.sidebarOpen = false;
      this.$nextTick(() => this.$refs.sidebarToggle?.focus());
    },
    openSidebar() {
      this.sidebarOpen = true;
      if (this.sidebarMobile) this.$nextTick(() => this.$refs.sidebarMobileClose?.focus());
    },
    toggleSidebar() {
      if (this.sidebarOpen) this.closeSidebar();
      else this.openSidebar();
    },
    onSidebarEscape() {
      if (this.sidebarMobile && !this.$refs.sidebarGroups?.matches(':popover-open')) this.closeSidebar();
    },
    trapSidebarFocus(event) {
      if (!this.sidebarMobile || !this.sidebarOpen || event.defaultPrevented || !this.$refs.chatSidebar) return;
      const controls = this.settingsDialogControls(this.$refs.chatSidebar);
      const first = controls[0], last = controls.at(-1);
      if (!first || document.activeElement === (event.shiftKey ? first : last)) {
        event.preventDefault();
        ((event.shiftKey ? last : first) || this.$refs.sidebarMobileClose)?.focus();
      }
    },
    onSidebarMediaChange({ matches }) {
      const focused = document.activeElement;
      this.sidebarMobile = matches;
      if (!this.sidebarOpen) return;
      if (matches && focused.closest('.chat-main')) {
        this.$nextTick(() => this.$refs.sidebarMobileClose?.focus());
      } else if (!matches && focused === this.$refs.sidebarMobileClose) {
        this.$nextTick(() => this.$refs.sidebarToggle?.focus());
      }
    },

    hasUnreadProactive(sessionId) {
      return (this.proactiveNotices?.[sessionId]?.timestamp ?? 0) > (this.proactiveSeen?.[sessionId] ?? 0);
    },

    rememberProactiveRead(sessionId, timestamp) {
      if (timestamp <= (this.proactiveSeen?.[sessionId] ?? 0)) return;
      this.proactiveSeen = { ...this.proactiveSeen, [sessionId]: timestamp };
      try { localStorage.setItem('proactiveSeen:' + sessionId, String(timestamp)); } catch (_) {}
    },

    receiveProactiveNotice(sessionId, notice) {
      if (typeof sessionId !== 'string' || !sessionId || !Number.isSafeInteger(notice?.message_id)
          || notice.message_id <= 0 || !Number.isFinite(notice.timestamp) || notice.timestamp <= 0) return;
      const prior = this.proactiveNotices?.[sessionId];
      try {
        const saved = Number(localStorage.getItem('proactiveSeen:' + sessionId));
        if (Number.isFinite(saved) && saved > (this.proactiveSeen?.[sessionId] ?? 0)) {
          this.proactiveSeen = { ...this.proactiveSeen, [sessionId]: saved };
        }
      } catch (_) {}
      if (notice.removed) {
        if (prior?.message_id === notice.message_id && prior.timestamp === notice.timestamp) {
          const next = { ...this.proactiveNotices };
          delete next[sessionId];
          this.proactiveNotices = next;
        }
        this.rememberProactiveRead(sessionId, notice.timestamp);
      } else if (!prior || notice.timestamp > prior.timestamp) {
        this.proactiveNotices = { ...this.proactiveNotices, [sessionId]: notice };
      }
    },

    markProactiveRead(sessionId) {
      const notice = this.proactiveNotices?.[sessionId];
      if (notice) this.rememberProactiveRead(sessionId, notice.timestamp);
    },

    acknowledgeProactiveChat(sessionId) {
      const notice = this.proactiveNotices?.[sessionId];
      if (notice && this.messages.some(message => message.id === notice.message_id && !message._streaming)) {
        this.markProactiveRead(sessionId);
      }
    },

    async openUnreadProactive() {
      const session = this.sessions.filter(s => this.hasUnreadProactive(s.id))
        .sort((a, b) => this.proactiveNotices[b.id].timestamp - this.proactiveNotices[a.id].timestamp)[0];
      if (!session) return;
      await this.switchSession(session.id);
      if (this.currentSessionId === session.id && !this.currentGroupId) {
        this.$nextTick(() => this.$refs?.chatTextarea?.focus());
      }
    },

    reconcileProactiveNotices(notices, before = this.proactiveNotices || {}) {
      const next = { ...this.proactiveNotices };
      for (const sessionId of Object.keys(before)) {
        if (!Object.hasOwn(notices, sessionId) && next[sessionId] === before[sessionId]) delete next[sessionId];
      }
      this.proactiveNotices = next;
      for (const [sessionId, notice] of Object.entries(notices)) this.receiveProactiveNotice(sessionId, notice);
    },

    async loadSessions() {
      const noticesBefore = this.proactiveNotices || {};
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessions());
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        this.sessions = data.sessions || [];
        this.reconcileProactiveNotices(Object.fromEntries(this.sessions.filter(s => s.last_proactive_message)
          .map(s => [s.id, s.last_proactive_message])), noticesBefore);
        // 以服务端 current_id 为准，多端对齐：谁后切换/谁后刷新，当前会话都一致
        const serverCurrentId = data.current_id || null;
        const current = serverCurrentId
          ? this.sessions.find(s => s.id === serverCurrentId)
          : this.sessions.find(s => s.is_current);
        if (current) {
          this.currentSessionId = current.id;
          this.currentSessionName = current.display_name;
          this.currentSessionAvatar = current.avatar || '';
        } else if (serverCurrentId && this.sessions.length) {
          this.currentSessionId = serverCurrentId;
          this.currentSessionName = serverCurrentId;
          this.currentSessionAvatar = '';
        } else {
          this.currentSessionId = null;
          this.currentSessionName = '...';
          this.currentSessionAvatar = '';
          this.messages = [];
          this.streamingText = '';
        }
        this.outOfSyncWithServer = false;
      } catch (e) {
        this.setStatus('statusCannotConnect', {}, `: ${e.message}`);
      }
    },

    /** 手动与服务器同步当前人物（手机端切了人物后，电脑端点此刷新） */
    async syncSessionsFromServer() {
      const prevId = this.currentSessionId;
      await this.loadSessions();
      this.outOfSyncWithServer = false;
      if (this.currentSessionId && this.currentSessionId !== prevId) {
        await this.loadHistory(this.currentSessionId);
        this.subscribeEvents(this.currentSessionId);
        this.fetchStatus();
        this.fetchAseStatus();
        if (this.currentSessionId) await this.refreshTodos();
        this.setStatus('statusSyncedTo', { name: this.currentSessionName });
      } else {
        this.setStatus('statusSynced');
      }
    },

    sessionDragStart(ev, sessionId) {
      if (!this.supportsHtml5Drag) return;
      this.sessionDragging = true;
      this.sessionDragActiveId = sessionId;
      ev.dataTransfer.setData('text/plain', sessionId);
      ev.dataTransfer.effectAllowed = 'move';
    },
    sessionDragEnd() {
      this.sessionDragging = false;
      this.sessionDragOverId = null;
      this.sessionDragActiveId = null;
    },

    sessionPointerDown(ev, sessionId) {
      // Desktop: HTML5 draggable handles it; only handle touch/pointer here
      if (this.supportsHtml5Drag) return;

      ev.preventDefault(); // 触屏：避免滚动/选中文本；桌面不能 prevent，否则手柄无法启动原生 drag
      this.sessionDragging = true;
      this.sessionDragActiveId = sessionId;
      this.sessionDragOverId = null;

      const startY = ev.clientY;
      let hasMoved = false;

      const onMove = (e) => {
        if (!hasMoved && Math.abs(e.clientY - startY) > 6) hasMoved = true;
        if (!hasMoved) return;
        const el = document.elementFromPoint(e.clientX, e.clientY);
        const item = el && el.closest('[data-session-id]');
        const overId = item ? item.getAttribute('data-session-id') : null;
        this.sessionDragOverId = (overId && overId !== sessionId) ? overId : null;
      };

      const onUp = async () => {
        document.removeEventListener('pointermove', onMove);
        document.removeEventListener('pointerup', onUp);
        document.removeEventListener('pointercancel', onUp);

        const targetId = this.sessionDragOverId;
        this.sessionDragging = false;
        this.sessionDragOverId = null;
        this.sessionDragActiveId = null;

        if (hasMoved && targetId && targetId !== sessionId) {
          const fromIdx = this.sessions.findIndex(s => s.id === sessionId);
          const toIdx = this.sessions.findIndex(s => s.id === targetId);
          if (fromIdx !== -1 && toIdx !== -1) {
            const copy = this.sessions.slice();
            const [moved] = copy.splice(fromIdx, 1);
            copy.splice(toIdx, 0, moved);
            this.sessions = copy;
            await this.saveSessionOrder();
          }
        }
      };

      document.addEventListener('pointermove', onMove);
      document.addEventListener('pointerup', onUp);
      document.addEventListener('pointercancel', onUp);
    },
    sessionDragOver(ev, sessionId) {
      ev.dataTransfer.dropEffect = 'move';
      this.sessionDragOverId = sessionId;
    },
    async sessionDrop(ev, dropTargetId) {
      this.sessionDragOverId = null;
      const draggedId = ev.dataTransfer.getData('text/plain');
      if (!draggedId || draggedId === dropTargetId) return;
      const fromIdx = this.sessions.findIndex(s => s.id === draggedId);
      const toIdx = this.sessions.findIndex(s => s.id === dropTargetId);
      if (fromIdx === -1 || toIdx === -1) return;
      const copy = this.sessions.slice();
      const [item] = copy.splice(fromIdx, 1);
      copy.splice(toIdx, 0, item);
      this.sessions = copy;
      await this.saveSessionOrder();
    },

    async saveSessionOrder() {
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.profilesOrder(), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ profile_ids: this.sessions.map(s => s.id) }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
          this.setStatus('statusOrderSaved');
        } else {
          this.setStatus('statusOrderSaveFailed', {}, res.ok ? '' : `: HTTP ${res.status}`);
        }
      } catch (e) {
        this.setStatus('statusOrderSaveFailed', {}, `: ${e.message}`);
      }
    },

    async moveSidebarRole(event, sessionId, direction) {
      const button = event.currentTarget;
      const saving = direction === 'up' ? this.moveSessionUp(sessionId) : this.moveSessionDown(sessionId);
      // Moving a keyed row can blur its focused button.
      await this.$nextTick(() => button.focus({ preventScroll: true }));
      return saving;
    },
    async moveSessionUp(sessionId) {
      const idx = this.sessions.findIndex(s => s.id === sessionId);
      if (idx <= 0) return;
      const copy = this.sessions.slice();
      [copy[idx - 1], copy[idx]] = [copy[idx], copy[idx - 1]];
      this.sessions = copy;
      await this.saveSessionOrder();
    },
    async moveSessionDown(sessionId) {
      const idx = this.sessions.findIndex(s => s.id === sessionId);
      if (idx < 0 || idx >= this.sessions.length - 1) return;
      const copy = this.sessions.slice();
      [copy[idx], copy[idx + 1]] = [copy[idx + 1], copy[idx]];
      this.sessions = copy;
      await this.saveSessionOrder();
    },

    async switchSession(sessionId) {
      const canDetach = !this.currentGroupId && !!this.agentChatContext?.runKey;
      if (sessionId === this.currentSessionId && !this.currentGroupId) {
        this.acknowledgeProactiveChat(sessionId);
        if (this.sidebarMobile && this.sidebarOpen) this.closeSidebar();
        return;
      }
      if (this.isStreaming && !canDetach) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionSwitch(), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: sessionId }),
        });
        const data = await res.json();
        if (data.ok) {
          this.currentGroupId = null;
          this.currentGroup = null;
          try { localStorage.removeItem('currentGroupId'); } catch (_) {}
          this.currentSessionId = sessionId;
          this.currentSessionName = data.display_name;
          this.currentSessionAvatar = this.sessions.find(s => s.id === sessionId)?.avatar || '';
          this.outOfSyncWithServer = false;
          this.messages = [];
          this.streamingText = '';
          this.msgDisplayCount = 60;
          this.setStatus('statusSwitchedTo', { name: data.display_name });
          this.sessions = this.sessions.map(s => ({
            ...s,
            is_current: s.id === sessionId,
          }));
          // Let the profile watcher establish the new view before requesting history.
          await this.$nextTick();
          await this.loadHistory(sessionId);
          if (this.currentSessionId !== sessionId || this.currentGroupId) return;
          this.acknowledgeProactiveChat(sessionId);
          this.subscribeEvents(sessionId);
          this.fetchStatus();
          this.fetchAseStatus();
          if (this.sidebarMobile && this.sidebarOpen) this.closeSidebar();
        }
      } catch (e) {
        this.setStatus('statusSwitchFailed', {}, `: ${e.message}`);
      }
    },

    async loadGroups() {
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groups());
        if (!res.ok) return;
        const data = await res.json();
        this.groups = data.groups || [];
      } catch (e) {
        console.warn('[group] loadGroups failed');
      }
    },
    isGroupPinned(groupId) {
      return (this.pinnedGroupIds || []).indexOf(groupId) >= 0;
    },
    toggleGroupPin(groupId) {
      let ids = (this.pinnedGroupIds || []).slice();
      const i = ids.indexOf(groupId);
      if (i >= 0) ids.splice(i, 1);
      else ids.push(groupId);
      this.pinnedGroupIds = ids;
      try { localStorage.setItem('pinnedGroupIds', JSON.stringify(ids)); } catch (_) {}
    },
    async switchToGroup(group) {
      if (!group || this.isStreaming) return;
      this.currentSessionId = null;
      this.currentGroupId = group.group_id;
      this.currentGroup = group;
      this.messages = [];
      this.streamingText = '';
      this.groupChatStreamingSender = '';
      this.msgDisplayCount = 60;
      this.outOfSyncWithServer = false;
      this.showStatusPanel = false;
      try { localStorage.setItem('currentGroupId', group.group_id); } catch (_) {}
      this.setStatus('statusGroupEntered', { name: group.display_name || group.group_id });
      this.selectedStatusProfileId = (group.participants && group.participants[0]) ? group.participants[0].profile_id : null;
      this.selectedCadenceProfileId = (group.participants && group.participants[0]) ? group.participants[0].profile_id : null;
      const epoch = this.workspaceProfileEpoch;
      await this.loadGroupHistory(group.group_id);
      if (epoch !== this.workspaceProfileEpoch || group.group_id !== this.currentGroupId) return;
      this.subscribeEvents('group:' + group.group_id);
      if (this.sidebarMobile && this.sidebarOpen) this.closeSidebar();
      if (this.selectedStatusProfileId) this.fetchStatus();
      if (this.selectedCadenceProfileId) this.fetchUserActivity();
    },
    async loadGroupHistory(groupId, controller = null, refresh = false) {
      const sequence = ++this.agentHistorySequence;
      const current = () => groupId === this.currentGroupId && sequence === this.agentHistorySequence &&
        (!controller || this._groupChatAbortController === controller);
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groupHistory(groupId, 200), { signal: controller?.signal, cache: 'no-store' });
        if (!res.ok) return;
        const data = await res.json();
        if (!current()) return;
        if (refresh && this.deferHistoryRefresh()) return;
        const msgs = (data.messages || [])
          .filter(m => m.role === 'user' || m.role === 'assistant')
          .map(m => ({ id: m.id, role: m.role, content: m.content, timestamp: m.timestamp, sender: m.sender || '' }));
        this._historyOffset = Math.max(0, (data.total || msgs.length) - msgs.length);
        this.messages = msgs;
        if (refresh) return;
        this.msgDisplayCount = 60;
        await this.$nextTick();
        requestAnimationFrame(() => { if (current()) this.scrollToBottom(); });
      } catch (e) {
        if (!controller?.signal.aborted) console.warn('[group] loadGroupHistory failed');
      }
    },
    async leaveGroupChat() {
      this.abortGroupChat();
      this.currentGroupId = null;
      this.currentGroup = null;
      this.selectedStatusProfileId = null;
      this.selectedCadenceProfileId = null;
      this.messages = [];
      this.streamingText = '';
      this.msgDisplayCount = 60;
      try { localStorage.removeItem('currentGroupId'); } catch (_) {}
      await this.loadSessions();
      if (this.currentSessionId) {
        await this.loadHistory(this.currentSessionId);
        this.subscribeEvents(this.currentSessionId);
        this.fetchStatus();
      }
      this.setStatus('statusGroupLeft');
    },
    closeCreateGroupModal() {
      this.showCreateGroupModal = false;
      this.$nextTick(() => (this.$refs.railCreate || this.$refs.sidebarGroupsTrigger)?.focus());
    },
    async openCreateGroupModal() {
      this.showCreateGroupModal = true;
      this.$nextTick(() => this.$refs.createGroupNameInput?.focus());
      this.createGroupName = '';
      this.createGroupSelectedIds = [];
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.profiles());
        if (res.ok) {
          const data = await res.json();
          this.createGroupProfiles = data.profiles || [];
        }
      } catch (e) {
        console.warn('[group] load profiles failed');
        this.createGroupProfiles = [];
      }
    },
    toggleCreateGroupParticipant(profileId) {
      const i = this.createGroupSelectedIds.indexOf(profileId);
      if (i >= 0) {
        this.createGroupSelectedIds = this.createGroupSelectedIds.filter(id => id !== profileId);
      } else {
        this.createGroupSelectedIds = this.createGroupSelectedIds.slice();
        this.createGroupSelectedIds.push(profileId);
      }
    },
    async openGroupSettings() {
      if (!this.currentGroup || !this.currentGroupId) return;
      const token = this._groupEditToken = Symbol();
      const gid = this.currentGroupId;
      this.confirmingDeleteGroup = false;
      this.inviteQuery = '';
      this.groupSettingsRecordFilter = '';
      this.groupSettingsRecordList = [];
      this.groupSettingsRecordTotal = 0;
      this.groupSettingsRecordSearchQuery = '';
      this.groupSettingsRecordSearchResults = [];
      this.groupSettingsInviteProfiles = [];
      this.showGroupSettingsModal = true;
      this.groupSettingsName = this.currentGroup.display_name || '';
      this.groupSettingsParticipants = (this.currentGroup.participants || []).map(p => ({ ...p, muted: !!p.muted }));
      this.groupSettingsMaxReplies = Math.max(0, parseInt(this.currentGroup.max_replies_per_turn, 10) || 0);
      this.groupSettingsOrchestrator = (this.currentGroup.orchestrator || 'random').trim() || 'random';
      this.groupSettingsSystemHint = (this.currentGroup.system_hint || '').trim();
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.profiles());
        const data = res.ok ? await res.json() : { profiles: [] };
        if (this._groupEditToken !== token || gid !== this.currentGroupId) return;
        const all = data.profiles || [];
        const inGroup = new Set((this.currentGroup.participants || []).map(p => p.profile_id));
        this.groupSettingsInviteProfiles = all.filter(p => !inGroup.has(p.profile_id));
      } catch (e) {
        if (this._groupEditToken !== token || gid !== this.currentGroupId) return;
        this.groupSettingsInviteProfiles = [];
      }
      if (this.showGroupSettingsModal) this.loadGroupSettingsRecords(true);
    },
    /** 打开设置时加载最近记录；reset=true 清空并拉第一页，false 追加下一页 */
    async loadGroupSettingsRecords(reset) {
      const gid = this.currentGroupId;
      if (!gid) return;
      const token = this._groupEditToken;
      if (reset) {
        this.groupSettingsRecordOffset = 0;
        this.groupSettingsRecordList = [];
      }
      this.groupSettingsRecordLoading = true;
      try {
        const limit = this.groupSettingsRecordLimit || 50;
        const offset = reset ? 0 : this.groupSettingsRecordOffset;
        const url = getBaseUrl() + API_PATHS.groupHistory(gid, limit, offset);
        const res = await fetch(url);
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        const msgs = data.messages || [];
        if (gid !== this.currentGroupId || token !== this._groupEditToken) return;
        if (reset) this.groupSettingsRecordList = msgs;
        else this.groupSettingsRecordList.push(...msgs);
        this.groupSettingsRecordTotal = data.total ?? 0;
        this.groupSettingsRecordOffset = this.groupSettingsRecordList.length;
      } catch (e) {
        if (gid !== this.currentGroupId || token !== this._groupEditToken) return;
        this.showToastKey('uiChatLoadFailed', 'error', e.message ? ': ' + e.message : '');
      } finally {
        if (token === this._groupEditToken) this.groupSettingsRecordLoading = false;
      }
    },
    loadGroupSettingsRecordsMore() {
      if (this.groupSettingsRecordList.length >= this.groupSettingsRecordTotal || this.groupSettingsRecordLoading) return;
      this.loadGroupSettingsRecords(false);
    },
    /** 群组设置弹窗内：仅搜索本群记录，结果只显示在弹窗内，不影响主聊天视图 */
    async runGroupSettingsRecordSearch() {
      const gid = this.currentGroupId;
      const token = this._groupEditToken;
      const q = (this.groupSettingsRecordSearchQuery || '').trim();
      if (!gid) return;
      if (!q) {
        this.groupSettingsRecordSearchResults = [];
        return;
      }
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groupMessagesSearch(gid, q, 100));
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (gid !== this.currentGroupId || token !== this._groupEditToken || q !== this.groupSettingsRecordSearchQuery.trim()) return;
        this.groupSettingsRecordSearchResults = data.items || [];
      } catch (e) {
        if (gid !== this.currentGroupId || token !== this._groupEditToken) return;
        this.groupSettingsRecordSearchResults = [];
        this.showToastKey('uiSearchFailed', 'error', e.message ? ': ' + e.message : '');
      }
    },
    deleteCurrentGroup() {
      if (!this.currentGroupId) return;
      this.confirmingDeleteGroup = true;
    },
    cancelDeleteGroup() {
      this.confirmingDeleteGroup = false;
    },
    async confirmDeleteGroup() {
      if (!this.currentGroupId) return;
      const groupId = this.currentGroupId;
      this.confirmingDeleteGroup = false;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.group(groupId), { method: 'DELETE' });
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
        this.channelDrafts?.delete('group:' + groupId);
        if (this.currentGroupId === groupId) {
          this.inputText = '';
          this.pendingScreenshot = null;
          this.showGroupSettingsModal = false;
        }
        this.groups = (this.groups || []).filter(g => g.group_id !== groupId);
        if (this.currentGroupId === groupId) await this.leaveGroupChat();
        this.setStatus('statusGroupDeleted');
      } catch (e) {
        this.setStatus('statusGroupDeleteFailed', {}, `: ${e.message}`);
      }
    },
    async saveGroupSettings() {
      if (!this.currentGroupId || this.groupSaving) return;
      const token = this._groupEditToken;
      const gid = this.currentGroupId;
      this.groupSaving = true;
      const name = (this.groupSettingsName || '').trim() || '未命名群组';
      const participants = this.groupSettingsParticipants.map(p => ({
        profile_id: p.profile_id,
        type: 'ai',
        name: (p.name || '').trim() || this.sessions.find(s => s.id === p.profile_id)?.display_name || p.profile_id,
        muted: !!p.muted,
      }));
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.group(this.currentGroupId), {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            display_name: name,
            participants,
            max_replies_per_turn: Math.max(0, parseInt(this.groupSettingsMaxReplies, 10) || 0),
            orchestrator: (this.groupSettingsOrchestrator || 'random').trim() || 'random',
            system_hint: (this.groupSettingsSystemHint || '').trim(),
          }),
        });
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
        const updated = await res.json();
        if (gid !== this.currentGroupId || token !== this._groupEditToken) return;
        this.currentGroup = updated;
        await this.loadGroups();
        if (gid !== this.currentGroupId || token !== this._groupEditToken) return;
        this.showGroupSettingsModal = false;
        this.setStatus('statusGroupSettingsSaved');
      } catch (e) {
        if (token === this._groupEditToken) this.setStatus('statusSaveFailed', {}, `: ${e.message}`);
      } finally {
        if (token === this._groupEditToken) this.groupSaving = false;
      }
    },
    removeGroupParticipant(profileId) {
      const removed = this.groupSettingsParticipants.find(p => p.profile_id === profileId);
      this.groupSettingsParticipants = this.groupSettingsParticipants.filter(p => p.profile_id !== profileId);
      const displayName = (removed && removed.name) || this.sessions.find(s => s.id === profileId)?.display_name || profileId;
      this.groupSettingsInviteProfiles = [...(this.groupSettingsInviteProfiles || []), { profile_id: profileId, display_name: displayName }];
    },
    async clearGroupHistory() {
      const gid = this.currentGroupId;
      if (!gid) return;
      if (!await window.AppDialog.ask(this, this.t('uiGroupErase'), () => [this.showGroupSettingsModal]) || gid !== this.currentGroupId) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groupMessagesClear(gid), { method: 'DELETE' });
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
        if (gid !== this.currentGroupId) return;
        this.showGroupSettingsModal = false;
        this.messages = [];
        this.setStatus('statusGroupHistoryCleared');
      } catch (e) {
        this.setStatus('statusGroupClearFailed', {}, `: ${e.message}`);
      }
    },
    async exportGroupHistory(format) {
      const gid = this.currentGroupId;
      if (!gid) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groupHistoryExport(this.currentGroupId, format));
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `group_${gid}_${format || 'json'}.${format === 'txt' ? 'txt' : format === 'json' ? 'json' : 'txt'}`;
        a.click();
        URL.revokeObjectURL(url);
        this.setStatus('statusGroupHistoryExported');
      } catch (e) {
        this.setStatus('statusGroupExportFailed', {}, `: ${e.message}`);
      }
    },
    groupChatMessageVisible(msg) {
      if (this.groupChatSenderFilter) {
        if (this.groupChatSenderFilter === '用户') {
          if (msg.role !== 'user') return false;
        } else if ((msg.sender || '').trim() !== this.groupChatSenderFilter) return false;
      }
      const q = (this.groupChatSearchQuery || '').trim().toLowerCase();
      if (q && !(msg.content || '').toLowerCase().includes(q)) return false;
      return true;
    },
    async runGroupSearch() {
      const q = (this.groupChatSearchQuery || '').trim();
      if (!q || !this.currentGroupId) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groupMessagesSearch(this.currentGroupId, q, 100));
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        this.groupSearchResults = data.items || [];
        this.setStatus(this.groupSearchResults.length ? 'statusSearchResults' : 'statusNoMatch', { n: this.groupSearchResults.length });
      } catch (e) {
        this.groupSearchResults = [];
        this.setStatus('statusSearchFailed', {}, `: ${e.message}`);
      }
    },
    addGroupParticipant(profile) {
      this.groupSettingsParticipants = [...this.groupSettingsParticipants, { profile_id: profile.profile_id, type: 'ai', name: profile.display_name || profile.profile_id, muted: false }];
      this.groupSettingsInviteProfiles = this.groupSettingsInviteProfiles.filter(p => p.profile_id !== profile.profile_id);
    },
    /** 参与者列表顺序即「按列表顺序」时的发言顺序；上移/下移后需点保存生效 */
    moveGroupParticipantUp(idx) {
      if (idx <= 0 || !this.groupSettingsParticipants.length) return;
      const copy = this.groupSettingsParticipants.slice();
      [copy[idx - 1], copy[idx]] = [copy[idx], copy[idx - 1]];
      this.groupSettingsParticipants = copy;
    },
    moveGroupParticipantDown(idx) {
      if (idx < 0 || idx >= this.groupSettingsParticipants.length - 1) return;
      const copy = this.groupSettingsParticipants.slice();
      [copy[idx], copy[idx + 1]] = [copy[idx + 1], copy[idx]];
      this.groupSettingsParticipants = copy;
    },
    async createGroupSubmit() {
      const name = (this.createGroupName || '').trim() || '未命名群组';
      if (this.createGroupSelectedIds.length === 0) {
        this.setStatus('statusSelectParticipant');
        return;
      }
      const profiles = this.createGroupProfiles.filter(p => this.createGroupSelectedIds.includes(p.profile_id));
      const participants = profiles.map(p => ({
        profile_id: p.profile_id,
        type: 'ai',
        name: (p.display_name || p.profile_id).trim(),
      }));
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.groups(), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ display_name: name, participants }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          this.setStatus('statusGroupCreateFailed', {}, `: ${err.detail || 'HTTP ' + res.status}`);
          return;
        }
        const group = await res.json();
        this.closeCreateGroupModal();
        await this.loadGroups();
        this.switchToGroup(group);
        this.setStatus('statusGroupCreated', { name });
      } catch (e) {
        this.setStatus('statusGroupCreateFailed', {}, `: ${e.message}`);
      }
    },

    /* ─────────────────── History & Live Sync ─────────────────── */

    deferHistoryRefresh() {
      this.historyRefreshPending = !!(this.isStreaming || this.pendingEdit || this._aseStreaming);
      return this.historyRefreshPending;
    },

    refreshVisibleHistory() {
      if (this.deferHistoryRefresh()) return;
      if (this.currentGroupId) return this.loadGroupHistory(this.currentGroupId, null, true);
      if (this.currentSessionId) return this.loadHistory(this.currentSessionId, true);
    },

    async loadHistory(sessionId, refresh = false) {
      const viewVersion = this.agentViewVersion, sequence = ++this.agentHistorySequence;
      const before = this.messages.map(message => ({ ...message }));
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionHistory(sessionId) + '?limit=200', { cache: 'no-store' });
        if (!res.ok) return;
        const data = await res.json();
        if (sessionId !== this.currentSessionId || this.currentGroupId || viewVersion !== this.agentViewVersion || sequence !== this.agentHistorySequence) return;
        if (refresh && this.deferHistoryRefresh()) return;
        const msgs = (data.messages || [])
          .filter(m => m.role === 'user' || m.role === 'assistant')
          .map(m => ({ id: m.id, role: m.role, content: m.content, timestamp: m.timestamp, sender: m.sender || '',
            request_id: m.request_id, partial: m.generation_status === 'completed' ? false : (m.partial === true || ['cancelled', 'failed'].includes(m.generation_status)),
            generation_status: m.generation_status, agent_run_id: m.agent_run_id, session_id: sessionId, _serverConfirmed: true }));
        // If history is truncated, prepend a system notice
        const total = data.total || msgs.length;
        // Store the offset so bubble-delete ops can compute the correct store index
        this._historyOffset = Math.max(0, total - msgs.length);
        // A broadcast/local partial can arrive while this history snapshot is in flight.
        for (const live of this.messages.filter(m => (m.request_id || m.id != null) && m.session_id === sessionId)) {
          const same = m => m.role === live.role && ((live.id != null && m.id === live.id) ||
            (live.request_id && m.request_id === live.request_id));
          const saved = msgs.find(same);
          const previous = before.find(same);
          const arrived = !previous || previous.content !== live.content ||
            previous.generation_status !== live.generation_status || previous.partial !== live.partial || previous.id !== live.id;
          if (saved) {
            // A broadcast received after this GET began is newer than its snapshot.
            if (live._serverConfirmed && arrived) {
              Object.assign(saved, live);
            }
            if (!saved.request_id) saved.request_id = live.request_id;
          } else if (arrived || (live.id == null && !live._serverConfirmed)) msgs.push(live);
        }
        if (!refresh) this.msgDisplayCount = 60;
        if (total > msgs.length) {
          this.messages = [
            { role: 'system_notice', notice: { key: 'noticeRecentMessages', params: { count: msgs.length, total } } },
            ...msgs,
          ];
        } else {
          this.messages = msgs;
        }
        if (refresh) return;
        // Double-tick + rAF to ensure browser has painted before scrolling
        await this.$nextTick();
        await this.$nextTick();
        requestAnimationFrame(() => this.scrollToBottom());
      } catch (e) {
        // Non-fatal — continue with empty history
      }
    },

    subscribeEvents(sessionId) {
      // 幂等：本端已订阅该 session 且连接未关闭则不再建连，避免同一页面产生两个 SSE（多设备各建各的，不受影响）
      if (this._sseSource && this._sseSessionId === sessionId && this._sseSource.readyState !== 2) return;

      if (this._sseSource) {
        this._sseSource.close();
        this._sseSource = null;
      }
      this._sseSessionId = sessionId;
      const url = getBaseUrl() + API_PATHS.events(sessionId);
      const source = new EventSource(url);
      this._sseSource = source;
      let connected = false;

      source.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          if (data.agent_event) {
            this.receiveAgentEvent(data.agent_event, { sessionId });
            return;
          }
          if (source !== this._sseSource) return;
          if (data.type === 'commitment_started') {
            if (!this.currentGroupId && this.currentSessionId === sessionId) {
              this.showToastKey('commitmentStarted', 'success', '', { title: data.title });
            }
            return;
          }
          if (data.type === 'todos_changed') {
            if (!this.currentGroupId && this.currentSessionId === sessionId) this.refreshTodos();
            return;
          }
          if (data.type === 'connected') {
            if (data.proactive_notices) this.reconcileProactiveNotices(data.proactive_notices);
            if (connected) this.refreshVisibleHistory();
            connected = true;
            return;
          }
          if (data.type === 'proactive_message') {
            this.receiveProactiveNotice(data.session_id, data);
            if (data.source === 'daily_report') {
              const owner = data.profile_instance || data.timestamp;
              this.notifyDatedReminder(`daily-report-${data.session_id}:${owner}:${data.message_id}`, this.t('dailyReportTitle'));
            }
            return;
          }
          if (data.type === 'timer_expired' && data.session_id) {
            this.notifyDatedReminder(data.timer_id, data.label);
            if (data.session_id === this.currentSessionId && !this.currentGroupId && this.agentRemindersVisible) {
              this.refreshTimers();
            }
            return;
          }
          if (sessionId !== this.currentSessionId || this.currentGroupId ||
              (data.session_id != null && data.session_id !== sessionId) ||
              (data.profile_id != null && data.profile_id !== sessionId)) return;

          if (data.type === 'proactive_stream_discard') {
            const discarded = this._aseStreaming;
            const index = this.messages.findLastIndex(message => message._streaming);
            if (this._aseStreaming && index >= 0) this.messages.splice(index, 1);
            this._aseStreaming = false;
            this._aseStreamBuf = '';
            if (discarded) this.petFeed?.reset(sessionId);
            return;
          }

          // ── ASE proactive token stream ─────────────────────────────────────
          // Normal chat tokens come via HTTP response; only ASE/heartbeat tokens
          // arrive via SSE broadcast. Handle them here to stream + trigger TTS.
          if ('token' in data) {
            if (data.done) {
              // Stream finished — finalize bubble and fire TTS
              if (this._aseStreaming) {
                const last = this.messages.findLast(message => message._streaming);
                if (last) delete last._streaming;
                if (last) last.sender = this.sessions.find(s => s.id === this.currentSessionId)?.display_name || '';
                if (this.ttsEnabled && this._aseStreamBuf.trim()) {
                  this.sendToTTS(this._aseStreamBuf);
                }
                this.petFeed?.bubble(sessionId, this._aseStreamBuf);
                this._aseStreaming = false;
                this._aseStreamBuf = '';
                this.$nextTick(() => this.scrollToBottom());
                uiLog('heartbeat', 'token stream done, TTS fired');
              }
            } else if (data.token) {
              // Accumulate token into streaming bubble
              this._aseStreamBuf += data.token;
              if (!this._aseStreaming) {
                this._aseStreaming = true;
                const displayName = this.sessions.find(s => s.id === this.currentSessionId)?.display_name || '';
                this.messages.push({ role: 'assistant', content: data.token, _streaming: true, timestamp: this._now(), sender: displayName });
              } else {
                const last = this.messages.findLast(message => message._streaming);
                if (last) last.content += data.token;
              }
              this.$nextTick(() => this.scrollToBottom());
            }
            return;
          }

          // ── Regular broadcast events ───────────────────────────────────────
          if (data.type === 'new_message') {
            const own = data.client_id === CLIENT_ID;
            const context = this.agentChatContext;
            const message = { id: data.message_id, role: data.role, content: data.content,
              timestamp: data.timestamp || this._now(), sender: data.sender || '',
              request_id: data.request_id, partial: data.generation_status === 'completed' ? false : (data.partial === true || ['cancelled', 'failed'].includes(data.generation_status)),
              generation_status: data.generation_status, agent_run_id: data.agent_run_id, session_id: sessionId };
            // Only the still-visible owning stream may defer its own assistant broadcast.
            // Retain the authoritative payload in case abort arrives before the done frame.
            if (own && data.role === 'assistant' && data.request_id && context?.requestId === data.request_id &&
                this.isStreaming && this.agentChatIsVisible(context)) {
              context.serverReply = message;
              return;
            }
            if (own && data.role !== 'assistant' && !data.request_id) return;
            // Skip ASE new_message if we already rendered it token-by-token
            if (this._aseStreaming && data.client_id === '' && data.source !== 'daily_report') {
              const last = this.messages.findLast(message => message._streaming);
              if (last && last._streaming && data.message_id != null) {
                last.id = data.message_id;
                if (data.agent_run_id) {
                  last.agent_run_id = data.agent_run_id;
                  last.session_id = sessionId;
                }
              }
              return;
            }
            const reconciled = this.reconcileChatMessage(message, true);
            if (reconciled.added && message.role === 'assistant' && !message.partial && message.content?.trim()) {
              // Only server-originated messages start playback here. Our own stream owns its final bubble.
              if (data.client_id === '' && this.ttsEnabled) this.sendToTTS(message.content);
              if (!own) this.petFeed?.bubble(sessionId, message.content);
            }
            this.$nextTick(() => this.scrollToBottom());
          } else if (data.type === 'message_deleted') {
            this._applyMessageDeleted(data.message_id, sessionId);
          } else if (data.type === 'timer_expired') {
            this.notifyDatedReminder(data.timer_id, data.label);
            if (this.agentRemindersVisible) this.refreshTimers();
            // system_trigger 已由后端直接处理，前端只负责 UI 刷新
          } else if (data.type === 'foreground_screenshot_request') {
            this._observeWindow(sessionId, data);
          } else if (data.type === 'heartbeat_screenshot_request') {
            uiLog('heartbeat', 'screenshot_request received, capturing...');
            this._sendHeartbeatScreenshot(sessionId);
          }
        } catch (_) { /* ignore malformed */ }
      };

      source.onerror = () => {
        // A broken SSE stream cannot deliver the end of its proactive reply.
        if (source !== this._sseSource || !this._aseStreaming) return;
        this._aseStreaming = false;
        this._aseStreamBuf = '';
        this.messages = this.messages.filter(message => !message._streaming);
      };
    },

    /* ─────────────────── Chat ─────────────────── */

    async sendMessage(options) {
      // A desktop reply shares the conversation, never the main composer's draft.
      const quick = typeof options?.petText === 'string';
      const text = (quick ? options.petText : this.inputText || '').trim();
      if (quick && (this.currentGroupId || text.startsWith('/'))) return;
      const attachment = quick ? options.petImage : this.pendingScreenshot;
      const hasImage = !!attachment;
      const continueRunId = quick ? undefined : this.agentContinueRunId || undefined;
      if ((!text && !hasImage) || this.isStreaming || this.committingEdit) return;
      const backgroundReply = this.agentOwnTaskActive || this.agentChatReplyPending;
      if (this._speechTurn) this.stopTTSPlayback();
      if (continueRunId && (backgroundReply || text.startsWith('/'))) { this.setStatus('agentContinueBlocked'); return; }
      if (!quick && this.pendingEdit && !await this.commitEdit()) return;
      if (text.startsWith('/')) this._recordRecentCommand(text);

      if (this.currentGroupId) {
        await this.sendGroupMessage(text || '请根据当前画面回复', hasImage);
        return;
      }

      // Allocate once per user send, before VLM/streaming; replaying this request
      // must reuse context.requestId rather than minting an ID per fetch attempt.
      const context = { sessionId: this.currentSessionId, viewVersion: this.agentViewVersion,
        runKey: null, requestId: createChatRequestId(),
        continueRunId, conversationOnly: backgroundReply || undefined };
      this.agentChatContext = context;
      const controller = new AbortController();
      const displayText = text || '请根据当前画面回复';
      if (!quick) this.inputText = '';
      this.isStreaming = true;
      this.streamingText = '';
      this.setStatus('statusThinking');
      this._chatAbortController = controller;

      // Show user bubble immediately (sender 与后端一致，单聊为「用户」)
      const localUserMessage = { role: 'user', content: displayText, timestamp: this._now(), is_command: displayText.startsWith('/'), sender: '用户',
        request_id: context.requestId, session_id: context.sessionId };
      this.messages.push(localUserMessage);
      await this.$nextTick();
      this.scrollToBottom();

      // VLM: if screenshot/image is pending, describe it and append context to the message
      let messageToSend = displayText;
      if (hasImage) {
        const screenshotB64 = attachment.split(',')[1];
        const imageType = quick ? 'upload' : this.pendingImageType || 'screenshot';
        if (!quick) {
          this.pendingScreenshot = null;
          this.pendingImageType = 'screenshot';
        }
        try {
          uiLog('VLM', 'image pending, requesting description...');
          const vlmResp = await fetch(getBaseUrl() + API_PATHS.vlm(), {
            signal: controller.signal,
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              session_id: context.sessionId,
              image_b64: screenshotB64,
              source: 'chat',
              image_type: imageType,
            }),
          });
          if (quick && !vlmResp.ok) throw Error('Image request failed');
          if (vlmResp.ok) {
            const vlmData = await vlmResp.json();
            if (quick && !vlmData.description) throw Error('No image description');
            if (vlmData.description) {
              messageToSend = `${messageToSend}\n[当前屏幕：${vlmData.description}]`;
              uiLog('VLM', 'description received');
            }
          }
        } catch (e) {
          uiLog('VLM', 'description request failed');
          if (quick) {
            if (this.agentChatIsVisible(context)) {
              this.messages = this.messages.filter(m => m.request_id !== context.requestId);
              this._chatAbortController = null;
              this.isStreaming = false;
              this.setStatus('statusSendFailed');
            }
            return;
          }
        }
      }

      const url = getBaseUrl() + API_PATHS.chat();
      const payload = {
        message: messageToSend, client_id: CLIENT_ID, request_id: context.requestId,
        continue_run_id: context.continueRunId, conversation_only: context.conversationOnly,
        session_id: context.sessionId,
      };
      let receivedDone = false;
      try {
        if (controller.signal.aborted || !this.agentChatIsVisible(context)) throw new DOMException('Chat view changed or stopped', 'AbortError');
        this.agentPendingChatReplies[context.requestId] = context.sessionId;
        const response = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: controller.signal,
        });

        if (!response.ok) throw new Error(`HTTP ${response.status}`);

        if (continueRunId && this.agentChatIsVisible(context) && this.agentContinueRunId === continueRunId) this.agentContinueRunId = '';
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        while (true) {
          const { done, value } = await reader.read();
          if (done) {
            if (!receivedDone) throw new TypeError('Incomplete chat stream');
            break;
          }

          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split('\n');
          buffer = lines.pop(); // last incomplete line stays in buffer

          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const data = JSON.parse(line.slice(6));
              if (data.done) receivedDone = true;
              if (data.agent_event) {
                this.receiveAgentEvent(data.agent_event, context);
                continue;
              }
              if (context.detached) { this.receiveDetachedChatFrame(context, data); continue; }
              if (!this.agentChatIsVisible(context) || controller.signal.aborted || context.replyDone) continue;

              // Slash commands run directly, without a Harness tool receipt.
              if (data.done && localUserMessage.is_command && displayText.split(' ', 1)[0] === '/timer') {
                this.refreshTimers();
              }
              if (data.message_role === 'user' && data.message_id != null) {
                localUserMessage.id = data.message_id;
                localUserMessage.turn_id = data.turn_id;
              }

              if (typeof data.command_result === 'string') {
                context.replyDone = true;
                this.stopTTSPlayback();
                this.petFeed?.reset(context.sessionId);
                this.setStatus('statusReady');
                this.$refs.commandOutputText.textContent = data.command_result;
                this.$refs.commandOutput.showModal();
                return;
              }
              if (data.error) {
                this.preserveChatReply(context);
                this.setStatus('statusError', {}, `: ${data.error}`);
                this.isStreaming = false;
                this.streamingText = '';
                return;
              }

              if (data.token) {
                this.streamingText += data.token;
                if (this.ttsEnabled && this.speakChat) this.speakChat(context, this.streamingText, false);
                await this.$nextTick();
                this.scrollToBottom();
              }

              if (data.done) {
                const run = this.agentRuns[context.runKey];
                const partial = !!(data.partial || data.cancelled || data.generation_status === 'cancelled' || data.generation_status === 'failed' || (run && (run.cancelling || run.state === 'cancelled')));
                if (data.discard_partial) {
                  this.streamingText = '';
                  this.messages = this.messages.filter(m => !(m.role === 'assistant' && m.partial && m.request_id === context.requestId));
                }
                const reply = data.discard_partial ? null : this.preserveChatReply(context, { id: data.message_id, partial });
                if (reply) {
                  if (data.agent_run_id) reply.agent_run_id = data.agent_run_id;
                  if (data.generation_status) reply.generation_status = data.generation_status;
                }
                const finalText = reply?.content || '';
                context.replyDone = true;
                if (quick) context.petComplete = !!finalText.trim() && !partial;
                this.streamingText = '';
                this.isStreaming = false;
                if (run) this.setAgentStatus(run);
                else this.setStatus('statusReady');

                const complete = !partial && !reply?.partial && !controller.signal.aborted && finalText.trim();
                if (this.ttsEnabled && complete) {
                  if (this.speakChat) this.speakChat(context, finalText, true);
                  else this.sendToTTS(finalText);
                } else if (context.voice && this._speechTurn === context.voice) {
                  this.stopTTSPlayback();
                }
                if (complete) this.petFeed?.bubble(context.sessionId, finalText);
                else this.petFeed?.reset(context.sessionId);

                // Refresh status panel after reply (engines may have updated state)
                setTimeout(() => { this.fetchStatus(); if (this.showCadencePanel) this.fetchUserActivity(); }, 1500);
              }
            } catch (_) { /* ignore malformed JSON */ }
          }
        }
      } catch (e) {
        if (!receivedDone && e.name === 'TypeError' && this.agentChatIsVisible(context)) {
          const receipt = await recoverChatReceipt(url, payload, controller.signal);
          if (receipt?.message_id && !controller.signal.aborted && this.agentChatIsVisible(context)) {
            localUserMessage.id = receipt.message_id;
            localUserMessage.turn_id = receipt.turn_id;
            if (receipt.turn_status === 'completed') {
              context.replyDone = true;
              this.streamingText = '';
              await this.loadHistory(context.sessionId);
              if (this.agentChatIsVisible(context)) this.setStatus('statusReady');
              return;
            }
          }
        }
        if (context.detached) this.receiveDetachedChatFrame(context, { error: e.message, generation_status: e.name === 'AbortError' ? 'cancelled' : 'failed' });
        if (!this.agentChatIsVisible(context)) return;
        this.preserveChatReply(context);
        if (e && e.name === 'AbortError') {
          const run = this.agentRuns[context.runKey];
          if (run) this.setAgentStatus(run);
          else this.setStatus('statusAborted');
          // Cancelled replies have no playback completion event.
          if (this.voiceConversationMode && !this.voiceRecording) {
            this._scheduleVoiceConversationNext();
          }
        } else {
          this.setStatus('statusSendFailed', {}, `: ${e.message}`);
        }
        this.isStreaming = false;
        this.streamingText = '';
      } finally {
        if (!context.replyDone && context.voice && context.voice === this._speechTurn) this.stopTTSPlayback();
        delete this.agentPendingChatReplies[context.requestId];
        if (this.agentChatIsVisible(context)) {
          if (!context.replyDone) this.preserveChatReply(context);
          this._chatAbortController = null;
          this.isStreaming = false;
          this.streamingText = '';
          if (!context.replyDone) this.petFeed?.reset(context.sessionId);
        }
      }
    },

    releaseGroupChat(controller) {
      if (this._groupChatAbortController !== controller) return;
      this._groupChatAbortController = null;
      this.isStreaming = false;
      this.streamingText = '';
      this.groupChatStreamingSender = '';
    },

    abortGroupChat() {
      const controller = this._groupChatAbortController;
      if (!controller) return;
      controller.abort();
      this.releaseGroupChat(controller);
      this.setStatus('statusAborted');
    },

    async abortChat() {
      if (this.currentGroupId) { this.abortGroupChat(); return; }
      // Capture ownership before awaiting: a later profile switch or new send
      // must never redirect these controls to a different chat or controller.
      const profile = this.currentSessionId, controller = this._chatAbortController;
      const context = this.agentChatContext;
      const runs = Object.values(this.agentRuns).filter(run => run.profile_id === profile && !this.agentTerminal(run.state));
      const confirmations = await Promise.all(runs.map(run => this.cancelAgentRun(run, null, { abortAttached: false })));
      if (confirmations.every(Boolean)) {
        if (controller) controller.abort();
      } else if (context && this.agentChatIsVisible(context)) {
        const errors = runs.map(run => this.agentRuns[this.agentRunKey(run)]?.error).filter(Boolean);
        if (errors.length) {
          this.statusSource = null;
          this.statusText = errors.join('; ');
        } else this.setStatus('agentCancelRejected');
      }
    },

    async sendGroupMessage(displayText, hasImage) {
      if (!this.currentGroupId || this.isStreaming) return;
      const groupId = this.currentGroupId, requestId = createChatRequestId();
      const userSender = (this.currentGroup && this.currentGroup.user_name) || '用户';
      this.inputText = '';
      this.isStreaming = true;
      this.streamingText = '';
      this.groupChatStreamingSender = '';
      const controller = this._groupChatAbortController = new AbortController();
      // The user can return to this same group while an aborted read is still settling.
      const ownsStream = () => this._groupChatAbortController === controller &&
        this.currentGroupId === groupId && !controller.signal.aborted;
      this.setStatus('statusGroupReplying');
      const localUserMessage = { role: 'user', content: displayText, timestamp: this._now(), sender: userSender, request_id: requestId };
      this.messages.push(localUserMessage);
      const url = getBaseUrl() + API_PATHS.groupChat(groupId);
      let payload;
      try {
        await this.$nextTick();
        if (!ownsStream()) return;
        this.scrollToBottom();

        let messageToSend = displayText;
        if (hasImage && this.pendingScreenshot) {
          const screenshotB64 = this.pendingScreenshot.split(',')[1];
          this.pendingScreenshot = null;
          try {
            const vlmResp = await fetch(getBaseUrl() + API_PATHS.vlm(), {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              signal: controller.signal,
              body: JSON.stringify({
                session_id: this.currentSessionId || '',
                image_b64: screenshotB64,
                source: 'chat',
                image_type: this.pendingImageType || 'screenshot',
              }),
            });
            if (vlmResp.ok) {
              const vlmData = await vlmResp.json();
              if (vlmData.description) messageToSend = `${messageToSend}\n[当前屏幕：${vlmData.description}]`;
            }
          } catch (e) { if (!controller.signal.aborted) console.warn('[group] VLM failed'); }
        }
        if (!ownsStream()) return;
        payload = { message: messageToSend, client_id: CLIENT_ID, request_id: requestId };
        const response = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: controller.signal,
        });
        if (!ownsStream()) return;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '', failed = false;
        while (true) {
          const { done, value } = await reader.read();
          if (!ownsStream()) return;
          if (done) throw new TypeError('Incomplete group stream');
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split('\n');
          buffer = lines.pop();
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const data = JSON.parse(line.slice(6));
              if (data.discard_partial) {
                this.streamingText = '';
                this.groupChatStreamingSender = '';
                if (data.done && !data.sender) {
                  this.setStatus('statusAborted');
                  return;
                }
                continue;
              }
              if (data.message_role === 'user' && data.message_id != null) {
                localUserMessage.id = data.message_id;
                localUserMessage.turn_id = data.turn_id;
              }
              if (data.error) {
                this.setStatus('statusError', {}, `: ${data.error}`);
                this.streamingText = '';
                this.groupChatStreamingSender = '';
                if (data.sender) { failed = true; continue; } // Other members still reply.
                return;
              }
              // 仅 sender：后端在每条 AI 回复开始前先发，用于立即显示「正在说话的 AI」头像
              if (data.sender && data.token === undefined && !data.done) {
                this.groupChatStreamingSender = data.sender;
                await this.$nextTick();
                if (!ownsStream()) return;
                this.scrollToBottom();
              }
              if (data.token !== undefined) {
                this.streamingText += data.token || '';
                if (data.sender) this.groupChatStreamingSender = data.sender;
                await this.$nextTick();
                if (!ownsStream()) return;
                this.scrollToBottom();
              }
              if (data.done) {
                if (this.streamingText.trim() || data.sender) {
                  this.messages.push({
                    id: data.message_id,
                    role: 'assistant',
                    content: this.streamingText.trim(),
                    timestamp: this._now(),
                    sender: data.sender || this.groupChatStreamingSender || '',
                  });
                  this.streamingText = '';
                  this.groupChatStreamingSender = data.sender || '';
                  await this.$nextTick();
                  if (!ownsStream()) return;
                  this.scrollToBottom();
                }
                if (!data.sender) {
                  if (!failed) this.setStatus('statusReady');
                  return;
                }
              }
            } catch (_) { /* ignore */ }
          }
        }
      } catch (e) {
        if (!ownsStream()) return;
        if (payload && e.name === 'TypeError') {
          const receipt = await recoverChatReceipt(url, payload, controller.signal);
          if (receipt?.message_id && ownsStream()) {
            await this.loadGroupHistory(groupId, controller);
            if (receipt.turn_status === 'completed' && ownsStream()) {
              this.setStatus('statusReady');
              return;
            }
          }
        }
        if (!ownsStream()) return;
        if (e.name === 'AbortError') {
          this.setStatus('statusAborted');
        } else {
          this.setStatus('statusGroupSendFailed', {}, `: ${e.message}`);
        }
      } finally {
        this.releaseGroupChat(controller);
      }
    },

    /* ─────────────────── VLM / Heartbeat ─────────────────── */

    async _observeWindow(sessionId, request) {
      const current = () => this.currentSessionId === sessionId && !this.currentGroupId;
      if (this.captureBusy || this.captureMode === 'off' || !IS_ELECTRON || !window.electronAPI?.observeWindow || !current() ||
          !/^[a-f0-9]{40}$/.test(request.capture_id)) return;
      try {
        const image = await window.electronAPI.observeWindow(request.window_id);
        if (!current() || this.captureBusy || this.captureMode === 'off') return;
        await fetch(getBaseUrl() + API_PATHS.sessionScreenshot(sessionId), {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ image_b64: image || '', capture_id: request.capture_id,
            triggered_by: 'foreground' }),
        });
      } catch { /* a missing frame must not interrupt chat */ }
    },

    async _sendHeartbeatScreenshot(sessionId = this.currentSessionId) {
      // Called when ASE broadcasts "heartbeat_screenshot_request" via SSE.
      // Tries Electron IPC first, then falls back to a pre-authorized browser stream.
      if (!sessionId || sessionId !== this.currentSessionId || this.currentGroupId || this.captureBusy || this.captureMode === 'off') return;

      let b64 = null;

      if (IS_ELECTRON && window.electronAPI) {
        // Electron path — native screen capture via IPC
        try {
          const dataUrl = await window.electronAPI.captureScreen();
          if (dataUrl) b64 = dataUrl.split(',')[1];
          uiLog('heartbeat', 'Electron screenshot captured');
        } catch (e) {
          uiLog('heartbeat', 'Electron capture failed');
          this._setCaptureErrorStatus('uiCaptureProactive');
        }
      } else if (this._screenStream) {
        // Browser path — use pre-authorized getDisplayMedia stream
        b64 = await this._grabFrameFromStream();
        if (b64) uiLog('heartbeat', 'browser screenshot captured');
      }

      if (!b64) {
        uiLog('heartbeat', 'no screenshot available (enable screen share in toolbar)');
        this._setCaptureErrorStatus('uiCaptureProactive');
        return;
      }

      try {
        if (sessionId !== this.currentSessionId || this.currentGroupId || this.captureBusy || this.captureMode === 'off') return;
        await fetch(getBaseUrl() + API_PATHS.sessionScreenshot(sessionId), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ image_b64: b64, triggered_by: 'ase' }),
        });
        uiLog('heartbeat', 'screenshot uploaded');
      } catch (e) {
        uiLog('heartbeat', 'screenshot upload error');
      }
    },

    async toggleScreenCapture() {
      // Toggle persistent screen capture stream for browser-based ASE screenshots.
      // getDisplayMedia shows a one-time permission dialog; subsequent grabs are silent.
      if (this._screenStream) {
        this._screenStream.getTracks().forEach(t => t.stop());
        this._screenStream = null;
        this.screenShareActive = false;
        uiLog('VLM', 'screen capture stopped');
        return;
      }
      try {
        const stream = await navigator.mediaDevices.getDisplayMedia({
          video: { cursor: 'always' },
          audio: false,
        });
        this._screenStream = stream;
        this.screenShareActive = true;
        // Auto-reset when user ends share via browser UI
        stream.getVideoTracks()[0].addEventListener('ended', () => {
          this._screenStream = null;
          this.screenShareActive = false;
          uiLog('VLM', 'screen share ended by user');
        });
        uiLog('VLM', 'screen capture started');
      } catch (e) {
        this.screenShareActive = false;
        uiLog('VLM', 'screen capture failed');
        this._setCaptureErrorStatus('uiScreenShare');
      }
    },

    async _grabFrameFromStream() {
      // Capture a single JPEG frame from the active screen share stream.
      if (!this._screenStream) return null;
      try {
        const track = this._screenStream.getVideoTracks()[0];
        if (!track || track.readyState !== 'live') return null;

        if (typeof ImageCapture !== 'undefined') {
          const capture = new ImageCapture(track);
          const bitmap = await capture.grabFrame();
          const canvas = document.createElement('canvas');
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
          canvas.getContext('2d').drawImage(bitmap, 0, 0);
          return canvas.toDataURL('image/jpeg', 0.85).split(',')[1];
        }

        // Fallback: draw via video element (Firefox / older browsers)
        return await new Promise((resolve) => {
          const video = document.createElement('video');
          video.muted = true;
          video.srcObject = new MediaStream([track]);
          video.onloadedmetadata = () => {
            video.play().then(() => {
              const canvas = document.createElement('canvas');
              canvas.width = video.videoWidth;
              canvas.height = video.videoHeight;
              canvas.getContext('2d').drawImage(video, 0, 0);
              video.pause();
              video.srcObject = null;
              resolve(canvas.toDataURL('image/jpeg', 0.85).split(',')[1] || null);
            }).catch(() => resolve(null));
          };
          video.onerror = () => resolve(null);
          setTimeout(() => resolve(null), 4000);
        });
      } catch (e) {
        uiLog('VLM', 'grabFrame failed');
        return null;
      }
    },

    /* ─────────────────── TTS ─────────────────── */

    connectTTS() {
      if (this._ttsWs && this._ttsWs.readyState <= WebSocket.OPEN) return;

      // Create AudioContext if needed; do NOT resume here — page may have loaded without user gesture (e.g. HTTPS tunnel).
      // Resume on first user interaction so autoplay policy doesn't block (see _attachAudioUnlock).
      if (!this._audioCtx) {
        this._audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        this._attachAudioUnlock();
      }

      try {
        this._ttsWs = new WebSocket(`${getWsUrl()}/ws/tts`);
        this._ttsWs.binaryType = 'arraybuffer';



        const socket = this._ttsWs;
        socket.onmessage = event => { if (socket === this._ttsWs) this.receiveVoice(event); };
        socket.onerror = () => {
          if (socket !== this._ttsWs) return;
          this.setStatus('statusTtsConnectError');
          this.ttsEnabled = false;
        };

        socket.onclose = () => {
          if (socket !== this._ttsWs) return;
          if (this._speechTurn) this.voiceFailed(this._speechTurn);
          if (this.ttsEnabled) this.setStatus('statusTtsDisconnected');
        };
      } catch (e) {
        this.setStatus('uiTtsSocket', {}, `: ${e.message}`);
      }
    },

    _attachAudioUnlock() {
      if (this._audioUnlockAttached || !this._audioCtx) return;
      this._audioUnlockAttached = true;
      const unlock = () => {
        if (this._audioCtx && this._audioCtx.state === 'suspended') {
          this._audioCtx.resume();
        }
        document.removeEventListener('click', this._audioUnlockRef);
        document.removeEventListener('touchstart', this._audioUnlockRef);
        document.removeEventListener('keydown', this._audioUnlockRef);
      };
      this._audioUnlockRef = unlock;
      document.addEventListener('click', unlock);
      document.addEventListener('touchstart', unlock);
      document.addEventListener('keydown', unlock);
    },

    disconnectTTS() {
      this.stopTTSPlayback();
      if (this._ttsWs) {
        this._ttsWs.close();
        this._ttsWs = null;
      }
      this.isPlayingAudio = false;
      if (this._audioCtx) {
        this._audioCtx.close();
        this._audioCtx = null;
      }
      this._audioUnlockAttached = false;
      if (this._audioUnlockRef) {
        document.removeEventListener('click', this._audioUnlockRef);
        document.removeEventListener('touchstart', this._audioUnlockRef);
        document.removeEventListener('keydown', this._audioUnlockRef);
        this._audioUnlockRef = null;
      }
    },

    stopTTSPlayback() {
      const state = this._speechTurn;
      this._speechTurn = null;
      this.voiceBusy = this.isPlayingAudio = false;
      if (!state) return;
      this.petFeed?.ended(state, true);
      if (state.ws?.readyState === WebSocket.OPEN) state.ws.send(JSON.stringify({op:'cancel'}));
      for (const source of state.sources) {
        source.onended = null;
        source.stop();
      }
    },

    /** 群聊下根据消息的 sender 显示名解析出 profile_id，供 TTS 按人选音色。 */
    _getProfileIdForSender(senderDisplayName) {
      if (!this.currentGroupId || !this.currentGroup || !this.currentGroup.participants) return null;
      const p = this.currentGroup.participants.find(p => {
        const name = (p.name || '').trim() || this.sessions.find(s => s.id === p.profile_id)?.display_name || p.profile_id;
        return name === senderDisplayName;
      });
      return p ? p.profile_id : null;
    },

    sendToTTS(text, retryCount, profileId) {
      // 群聊下仅当带 profile_id（播放键）时才播；单聊无 profile_id 照常播
      if (this.currentGroupId && profileId == null) return;
      const state = this.startVoiceTurn(profileId);
      if (!state) return;
      state.cacheKey = this.voiceCacheKey(text, profileId);
      this.voicePacket(state, {op:'text', text});
      this.voicePacket(state, {op:'finish'});
    },

    async loadSttConfig() {
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sttConfig());
        if (res.ok) {
          const d = await res.json();
          this.sttConfig = { silero: !!d.silero, enabled: !!d.enabled, language: d.language || 'zh' };
        }
      } catch (e) {
        this.sttConfig = { enabled: true, language: 'zh' };
      }
    },

    async onSttServerEnabledToggle(ev) {
      const enabled = !!(ev && ev.target && ev.target.checked);
      const prev = !!this.sttConfig.enabled;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.settingsSttEnabled(), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled }),
        });
        const j = await res.json().catch(() => ({}));
        if (!res.ok || j.ok === false) {
          if (ev && ev.target) ev.target.checked = prev;
          const msg = (j.detail || j.error || res.statusText || 'Save failed');
          if (this.showToast) this.showToast(String(msg), 'error');
          return;
        }
        await this.loadSttConfig();
        if (ev && ev.target) ev.target.checked = !!this.sttConfig.enabled;
        if (this.showToast) this.showToastKey('toastSttEnabledSaved', 'success');
      } catch (e) {
        if (ev && ev.target) ev.target.checked = prev;
        if (this.showToast) this.showToast(String(e.message || e), 'error');
      }
    },

    async toggleVoiceInput() {
      if (this._liveMic) return;
      if (!this.toolbarConfig.voiceInput || !this.toolbarConfig.voiceInput.enabled) return;
      if (!this.sttConfig.enabled) {
        this.showToastKey('toastSTTNotEnabled', 'error');
        return;
      }
      if (this.voiceRecording) {
        this._stopVoiceRecording();
        return;
      }
      await this._startVoiceRecording();
    },

    async _startVoiceRecording(clip) {
      if (this._liveMic || this._startingVoice || this.voiceRecording) {
        if (clip) clip.finish(null);
        return;
      }
      this._startingVoice = true;
      const chunks = [];
      const draft = this.voiceDraft();
      const current = () => clip ? clip.current() : draft.epoch === this.workspaceProfileEpoch;
      this._voiceVadSilenceStart = null;
      this._voiceHadSpeech = false;
      this._voiceRecordStartTime = Date.now();
      const silenceTimeoutMs = this.voiceSilenceTimeoutMs || 500;
      const maxDurationMs = this.voiceMaxDurationMs || 30000;
      const minDurationMs = this.voiceMinDurationMs || 500;
      const vadEnabled = this.voiceVadEnabled;

      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (!current()) { stream.getTracks().forEach(t => t.stop()); return; }
        const track = stream.getAudioTracks?.()[0];
        if (track?.applyConstraints) await track.applyConstraints(this.voiceConstraints().audio).catch(() => {});
        if (!current()) { stream.getTracks().forEach(t => t.stop()); return; }
        this._voiceStream = stream;
        const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : 'audio/webm';
        this._voiceMime = mime;
        this._mediaRecorder = new MediaRecorder(this._voiceStream);
        this._mediaRecorder.ondataavailable = (e) => {
          if (e.data && e.data.size > 0) chunks.push(e.data);
        };
        this._mediaRecorder.onstop = () => {
          this._cleanupVoiceStream();
          const blob = new Blob(chunks, { type: mime });
          if (clip) { clip.finish(blob); return; }
          if (!current()) return;
          // 整段录音从未检测到声音：跳过 STT 请求，直接重启监听
          if (!this._voiceHadSpeech && this.voiceConversationMode) {
            this.setStatus('statusReady');
            this._scheduleVoiceConversationNext(0);
            return;
          }
          if (blob.size > 0) this._sendAudioToStt(blob, false, draft);
        };
        this._mediaRecorder.start(500);
        this.voiceRecording = true;
        this.setStatus('statusListening');

        this._voiceMaxTimer = setTimeout(() => {
          if (this.voiceRecording) this._stopVoiceRecording();
        }, maxDurationMs);

        if (vadEnabled && window.AudioContext) {
          const ctx = new (window.AudioContext || window.webkitAudioContext)();
          const src = ctx.createMediaStreamSource(this._voiceStream);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 256;
          analyser.smoothingTimeConstant = 0.8;
          src.connect(analyser);
          const data = new Uint8Array(analyser.frequencyBinCount);
          this._voiceVadIntervalId = setInterval(() => {
            if (!this.voiceRecording) return;
            analyser.getByteFrequencyData(data);
            const avg = data.reduce((a, b) => a + b, 0) / data.length;
            const elapsed = Date.now() - this._voiceRecordStartTime;
            if (avg < 15) {
              if (this._voiceVadSilenceStart == null) this._voiceVadSilenceStart = Date.now();
              if (Date.now() - this._voiceVadSilenceStart >= silenceTimeoutMs && elapsed >= minDurationMs)
                this._stopVoiceRecording();
            } else {
              this._voiceHadSpeech = true;
              this._voiceVadSilenceStart = null;
            }
          }, 200);
          this._voiceVadCtx = ctx;
        }
      } catch (e) {
        if (clip) { this._cleanupVoiceStream(); clip.finish(null); return; }
        this.showToastKey('uiMicAccess', 'error', ': ' + e.message);
      } finally { this._startingVoice = false; }
    },

    _stopVoiceRecording() {
      if (this._liveMic || !this.voiceRecording) return;
      this.voiceRecording = false;
      if (this._voiceConversationTimerId) {
        clearTimeout(this._voiceConversationTimerId);
        this._voiceConversationTimerId = null;
      }
      if (this._voiceMaxTimer) {
        clearTimeout(this._voiceMaxTimer);
        this._voiceMaxTimer = null;
      }
      if (this._voiceVadIntervalId) {
        clearInterval(this._voiceVadIntervalId);
        this._voiceVadIntervalId = null;
      }
      if (this._voiceVadCtx) {
        this._voiceVadCtx.close();
        this._voiceVadCtx = null;
      }
      if (this._mediaRecorder && this._mediaRecorder.state !== 'inactive') {
        this._mediaRecorder.stop();
      } else {
        this._cleanupVoiceStream();
      }
      this._mediaRecorder = null;
      this.setStatus('statusReady');
    },

    _cleanupVoiceStream() {
      if (this._voiceStream) {
        this._voiceStream.getTracks().forEach(t => t.stop());
        this._voiceStream = null;
      }
    },

    _scheduleVoiceConversationNext(overrideDelayMs) {
      if (this._voiceConversationTimerId) clearTimeout(this._voiceConversationTimerId);
      const delayMs = overrideDelayMs !== undefined ? overrideDelayMs : (this.voiceConversationResumeDelayMs ?? 3500);
      this._voiceConversationTimerId = setTimeout(() => {
        this._voiceConversationTimerId = null;
        if (!this.voiceConversationMode || this.voiceRecording) return;
        if (!this.toolbarConfig.voiceInput?.enabled || !this.sttConfig.enabled) return;
        if (!this.currentSessionId) return;
        this._startVoiceRecording();
      }, delayMs);
    },

    /* ─────── 对话模式：Barge-in 监听 ─────── */

    /** 开启 barge-in 监听器：TTS 播放期间检测到麦克风有声音就立即打断。 */
    async _startBargeInMonitor() {
      if (this.voicePrefs.live && this.voiceLiveAvailable && this.voiceVadEnabled) {
        await this.openLiveMic();
        return;
      }
      if (!this.voicePrefs.interrupt) return;
      if (this._bargeInMonitorId) return; // 已在运行
      try {
        const stream = await navigator.mediaDevices.getUserMedia(this.voiceConstraints());
        this._bargeInStream = stream;
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const src = ctx.createMediaStreamSource(stream);
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 256;
        analyser.smoothingTimeConstant = 0.7;
        src.connect(analyser);
        this._bargeInCtx = ctx;
        const data = new Uint8Array(analyser.frequencyBinCount);
        // 连续超阈值帧数，避免单帧噪音误触发
        let aboveCount = 0;
        this._bargeInMonitorId = setInterval(() => {
          if (!this.voiceConversationMode) { this._stopBargeInMonitor(); return; }
          if (!this.isPlayingAudio) { aboveCount = 0; return; } // 只在 TTS 播放期间检测
          if (this.voiceRecording) { aboveCount = 0; return; }  // 已在录音就跳过
          analyser.getByteFrequencyData(data);
          const avg = data.reduce((a, b) => a + b, 0) / data.length;
          if (avg > 18) {
            aboveCount++;
            if (aboveCount >= 2) { // 连续 2 帧（约 300ms）才触发
              aboveCount = 0;
              this._bargeIn();
            }
          } else {
            aboveCount = 0;
          }
        }, 150);
        uiLog('conv', 'barge-in monitor started');
      } catch (e) {
        uiLog('conv', 'barge-in monitor failed (mic permission?)');
      }
    },

    _stopBargeInMonitor() {
      this.closeLiveMic();
      if (this._bargeInMonitorId) {
        clearInterval(this._bargeInMonitorId);
        this._bargeInMonitorId = null;
      }
      if (this._bargeInCtx) {
        try { this._bargeInCtx.close(); } catch (_) {}
        this._bargeInCtx = null;
      }
      if (this._bargeInStream) {
        this._bargeInStream.getTracks().forEach(t => t.stop());
        this._bargeInStream = null;
      }
    },

    /** 打断当前 TTS 播放并立即开始录音。 */
    _bargeIn() {
      uiLog('conv', 'barge-in: interrupting TTS');
      this.stopTTSPlayback();
      if (!this.voiceRecording) {
        this._startVoiceRecording();
      }
    },

    /** 开启/关闭完整对话模式（带 barge-in）。 */
    async toggleConversationMode() {
      this.voiceConversationMode = !this.voiceConversationMode;
      localStorage.setItem('voiceConversationMode', String(this.voiceConversationMode));
      if (this.voiceConversationMode) {
        if (!this.sttConfig || !this.sttConfig.enabled) {
          this.showToastKey('toastSTTNotEnabled', 'error');
          this.voiceConversationMode = false;
          localStorage.setItem('voiceConversationMode', 'false');
          return;
        }
        // TTS 建议开启（barge-in 依赖 TTS 播放状态）
        if (!this.ttsEnabled) {
          this.setStatus('statusTtsTip');
        }
        await this._startBargeInMonitor();
        if (this.voiceConversationMode && !this.voiceRecording && this.currentSessionId) {
          await this._startVoiceRecording();
        }
      } else {
        // 关闭对话模式
        this._stopBargeInMonitor();
        if (this.voiceRecording) {
          this._stopVoiceRecording();
        }
        if (this._voiceConversationTimerId) {
          clearTimeout(this._voiceConversationTimerId);
          this._voiceConversationTimerId = null;
        }
        this.setStatus('statusReady');
      }
    },

    /** 将任意浏览器音频 Blob 解码并重新编码为 16-bit PCM WAV，避免服务端依赖 ffmpeg/torchcodec。
     *  复用单例 AudioContext，避免 Chrome 6-context 上限导致多次录音后 decodeAudioData 失败。 */
    async _blobToWav(blob) {
      if (!this._wavCtx || this._wavCtx.state === 'closed') {
        this._wavCtx = new (window.AudioContext || window.webkitAudioContext)();
      }
      const ctx = this._wavCtx;
      const arrayBuffer = await blob.arrayBuffer();
      const audioBuffer = await ctx.decodeAudioData(arrayBuffer);
      const numCh = 1;
      const sr = audioBuffer.sampleRate;
      const pcm = audioBuffer.getChannelData(0);
      const dataLen = pcm.length * 2;
      const buf = new ArrayBuffer(44 + dataLen);
      const v = new DataView(buf);
      const s = (o, str) => { for (let i = 0; i < str.length; i++) v.setUint8(o + i, str.charCodeAt(i)); };
      s(0, 'RIFF'); v.setUint32(4, 36 + dataLen, true);
      s(8, 'WAVE'); s(12, 'fmt ');
      v.setUint32(16, 16, true); v.setUint16(20, 1, true);
      v.setUint16(22, numCh, true); v.setUint32(24, sr, true);
      v.setUint32(28, sr * numCh * 2, true); v.setUint16(32, numCh * 2, true);
      v.setUint16(34, 16, true);
      s(36, 'data'); v.setUint32(40, dataLen, true);
      let off = 44;
      for (let i = 0; i < pcm.length; i++) {
        const x = Math.max(-1, Math.min(1, pcm[i]));
        v.setInt16(off, x < 0 ? x * 0x8000 : x * 0x7fff, true);
        off += 2;
      }
      return new Blob([buf], { type: 'audio/wav' });
    },

    voiceDraft() {
      return { epoch: this.workspaceProfileEpoch, text: this.inputText, image: this.pendingScreenshot };
    },

    async _sendAudioToStt(blob, transcribeOnly = false, draft = this.voiceDraft()) {
      const switched = () => !transcribeOnly && draft.epoch !== this.workspaceProfileEpoch;
      this.setStatus('statusRecognizing');
      const lang = this.voiceInputLang || this.sttConfig.language || 'zh';
      const params = new URLSearchParams({ lang, short: '1' });

      // SenseVoice 需要 WAV；用 Web Audio API 在前端转换
      let audioBlob;
      try {
        audioBlob = await this._blobToWav(blob);
      } catch (e) {
        if (switched()) return;
        if (transcribeOnly) return '';
        uiLog('stt', 'wav convert failed');
        this.showToastKey('uiAudioConversion', 'error');
        if (this.voiceConversationMode) this._scheduleVoiceConversationNext(0);
        return;
      }

      if (switched()) return;
      const formData = new FormData();
      formData.append('audio', audioBlob, 'audio.wav');
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.stt() + '?' + params.toString(), {
          method: 'POST',
          body: formData,
        });
        const data = await res.json().catch(() => ({}));
        if (switched()) return;
        if (!res.ok) {
          if (transcribeOnly) return '';
          const err = data.error || res.statusText;
          this.showToastKey('uiSttFailed', 'error', ': ' + err);
          if (this.voiceConversationMode) this._scheduleVoiceConversationNext(0);
          return;
        }
        const text = (data.text || '').trim();
        if (transcribeOnly) return text;
        if (!text) {
          // 无识别结果（静默/噪声）：立即重新监听，不等 resumeDelay
          this.setStatus('statusReady');
          if (this.voiceConversationMode) this._scheduleVoiceConversationNext(0);
          return;
        }
        const mode = this.voiceConversationMode ? 'send' : (this.voiceInputResultMode || 'fill');
        if (mode === 'send' && this.inputText === draft.text && this.pendingScreenshot === draft.image) {
          this.inputText = text;
          await this.sendMessage();
          if (switched()) return;
          // TTS completion resumes listening after the last scheduled source ends.
          // 对话模式 + TTS 关闭：用固定延迟（给 AI 一些时间回答）
          if (this.voiceConversationMode && !this.ttsEnabled) this._scheduleVoiceConversationNext();
        } else {
          // Preserve edits made during recognition and leave them unsent.
          this.inputText = this.inputText ? this.inputText + ' ' + text : text;
        }
        this.setStatus('statusReady');
      } catch (e) {
        if (switched()) return;
        if (transcribeOnly) return '';
        this.showToastKey('uiSttRequestFailed', 'error', ': ' + e.message);
        if (this.voiceConversationMode) this._scheduleVoiceConversationNext(0);
      }
    },

    /* ─────────────────── Electron IPC ─────────────────── */

    _setCaptureErrorStatus(key) {
      this.setStatus(key);
      const source = this.statusSource;
      if (this._captureErrorResetTimer) clearTimeout(this._captureErrorResetTimer);
      this._captureErrorResetTimer = setTimeout(() => {
        this._captureErrorResetTimer = null;
        if (this.statusSource === source && this.statusText === source.text) this.setStatus('statusReady');
      }, 10000);
    },

    async takeScreenshot() {
      if (!IS_ELECTRON || !window.electronAPI) return;
      this.setStatus('statusScreenshotting');
      try {
        const dataUrl = await window.electronAPI.captureScreen();
        if (!dataUrl) {
          this._setCaptureErrorStatus('uiCaptureScreen');
          return;
        }
        // Store screenshot for VLM; description appended to next message automatically
        this.pendingScreenshot = dataUrl;
        this.pendingImageType = 'screenshot';
        uiLog('VLM', 'screenshot captured');
        this.setStatus('statusScreenshotReady');
      } catch (e) {
        this._setCaptureErrorStatus('uiCaptureScreen');
      }
    },

    clearPendingImage() {
      this.pendingScreenshot = null;
      this.pendingImageType = 'screenshot';
    },

    _attachImageFile(file, imageType = 'upload') {
      if (!file || !file.type.startsWith('image/')) return;
      const reader = new FileReader();
      reader.onload = (e) => {
        const dataUrl = e.target && e.target.result;
        if (dataUrl) {
          this.pendingScreenshot = dataUrl;
          this.pendingImageType = imageType;
          this.setStatus('statusUploadReady');
          uiLog('VLM', 'image attached');
        }
      };
      reader.onerror = () => {
        this.setStatus('statusUploadError');
      };
      reader.readAsDataURL(file);
    },

    onUploadImage(event) {
      const file = event.target.files && event.target.files[0];
      this._attachImageFile(file, 'upload');
      event.target.value = '';
    },

    onChatPaste(event) {
      const items = Array.from((event.clipboardData && event.clipboardData.items) || []);
      const imageItem = items.find(item => item.kind === 'file' && item.type.startsWith('image/'));
      if (!imageItem) return;
      const file = imageItem.getAsFile();
      if (!file) return;
      event.preventDefault();
      this._attachImageFile(file, 'screenshot');
    },

    /* ─────────────────── Helpers ─────────────────── */

    toastIcon(type) {
      return { success: 'check', error: 'circle-x', timer: 'timer' }[type];
    },

    _now() {
      return new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
    },
    /** 气泡下时间戳：数字为 Unix 秒则格式化为本地时间，已是字符串则原样显示 */
    formatMsgTime(ts) {
      if (ts == null) return '';
      if (typeof ts === 'string') return ts;
      const ms = Number(ts);
      if (Number.isNaN(ms)) return '';
      const date = ms > 1e12 ? new Date(ms) : new Date(ms * 1000);
      return date.toLocaleString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
    },

    async copyMessage(content) {
      try {
        await navigator.clipboard.writeText(content);
      } catch (_) {
        // Fallback for environments without clipboard API
        const ta = document.createElement('textarea');
        ta.value = content;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
      }
    },

    renderMarkdown(text) {
      if (!text) return '';
      try {
        return marked.parse(text);
      } catch (_) {
        return text.replace(/</g, '&lt;').replace(/>/g, '&gt;');
      }
    },

    scrollToBottom() {
      const el = this.$refs.messagesArea;
      if (el) el.scrollTop = el.scrollHeight;
    },

    loadMoreHistory() {
      const el = this.$refs.messagesArea;
      const prevHeight = el ? el.scrollHeight : 0;
      this.msgDisplayCount = Math.min(this.msgDisplayCount + 60, this.messages.length);
      this.$nextTick(() => {
        if (el) el.scrollTop = el.scrollHeight - prevHeight;
      });
    },

    handleMessagesScroll(e) {
      const el = e.target;
      if (el.scrollTop < 80 && this.msgDisplayCount < this.messages.length) {
        this.loadMoreHistory();
      }
    },

    handleKeydown(e) {
      // Leave every key to the IME while a composition is active: Enter confirms the candidate
      // and arrows move inside it. keyCode 229 also covers Safari, where the confirming keydown
      // arrives with isComposing already false.
      if (e.isComposing || e.keyCode === 229) return;
      // Inline "/" suggestions: while the dropdown is open, Up/Down/Tab/Esc drive it. Enter
      // completes only while the command token is still being typed; once an argument or search
      // words follow, it sends the text exactly as typed (see suggestSlashCommands).
      const { mode, items: matches } = this.slashSuggest;
      if (matches.length) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          this.slashSelIdx = (this.slashSelIdx + 1) % matches.length;
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          this.slashSelIdx = (this.slashSelIdx - 1 + matches.length) % matches.length;
          return;
        }
        if (e.key === 'Escape') {
          this.slashDismissed = true;
          return;
        }
        if (e.key === 'Tab') {
          e.preventDefault();
          this.completeSlash(matches[this.slashSelIdx]);
          return;
        }
        if (e.key === 'Enter' && !e.shiftKey && mode === 'token') {
          const sel = matches[this.slashSelIdx];
          if (sel && this.inputText.trim() !== sel.insert.trim()) {
            e.preventDefault();
            this.completeSlash(sel);
            return;
          }
        }
      }
      // Enter sends; Shift+Enter inserts newline
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        this.sendMessage();
      }
    },

    /** Fill in a suggested command; commands that take an argument keep a trailing space */
    completeSlash(item) {
      if (!item) return;
      const typed = (this.inputText || '').toLowerCase().replace(/\s+/g, ' ');
      const name = item.insert.trim().toLowerCase();
      // Already typed in full with an argument after it: completing would discard the argument
      const hasArgument = typed.startsWith(name + ' ') && typed.trim() !== name;
      if (!hasArgument) this.inputText = item.insert;
      this.$nextTick(() => this.$refs.chatTextarea?.focus());
    },

    /** ⌘ panel: commands without an argument run on click (in group chat they are only inserted) */
    runCommandNow(item) {
      if (this.isGroupChat) { this.insertCommand(item.insert); return; }
      this.inputText = item.insert.trim();
      this.showCommandsPanel = false;
      this.sendMessage();
    },

    /** Record a sent command under "recently used" (localStorage, capped at 4) */
    _recordRecentCommand(text) {
      if (!text.startsWith('/')) return;
      // Longest registry insert that prefixes the input (/fact add xxx → /fact add )
      let best = null;
      for (const c of CHAT_COMMANDS) {
        const base = c.insert.trim();
        if ((text === base || text.startsWith(base + ' ') || text.startsWith(c.insert)) &&
            (!best || c.insert.length > best.insert.length)) {
          best = c;
        }
      }
      if (!best) return;
      const prev = Array.isArray(this.recentCommands) ? this.recentCommands : [];
      const list = [best.insert, ...prev.filter(x => x !== best.insert)].slice(0, 4);
      this.recentCommands = list;
      try { localStorage.setItem('recentCommands', JSON.stringify(list)); } catch (_) {}
    },

    /* ─────────────────── Status Panel (P4) ─────────────────── */

    async fetchStatus() {
      const sid = this.currentGroupId ? this.selectedStatusProfileId : this.currentSessionId;
      if (!sid) return;
      const request = this._statusRequest = Symbol();
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionStatus(sid));
        if (!res.ok) return;
        const data = await res.json();
        if (request !== this._statusRequest || sid !== (this.currentGroupId ? this.selectedStatusProfileId : this.currentSessionId)) return;
        this.currentStatus = data;
        if (!this.captureBusy && data.screen_mode) this.captureMode = data.screen_mode;
        if (!this.currentGroupId) this.petFeed?.status(sid);
        const es = data.emotion_state;
        if (es) {
          this.editEnergy = Math.round(es.energy_level ?? 80);
          this.editEmotion = '';  // 默认"不修改"，用户主动选择才覆盖
        }
        this.editAffinityDelta = 0;
      } catch (_) {}
    },

    async fetchUserActivity() {
      const sid = this.cadenceProfileId;
      if (!sid) return;
      const token = this._activityRequest = Symbol();
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionUserActivity(sid));
        if (!res.ok) return;
        const result = await res.json();
        if (token === this._activityRequest && this.cadenceProfileId === sid) this.userActivity = result;
      } catch (_) {
        if (token === this._activityRequest && this.cadenceProfileId === sid) this.userActivity = {};
      }
    },

    async saveStatusAdjust() {
      const sid = this.currentGroupId ? this.selectedStatusProfileId : this.currentSessionId;
      if (!sid) return;
      try {
        const body = { energy_level: this.editEnergy };
        if (this.editEmotion) body.primary_emotion = this.editEmotion;
        if (this.editAffinityDelta !== 0 && this.currentStatus.affinity_state) {
          body.affinity = (this.currentStatus.affinity_state.affinity || 0) + this.editAffinityDelta;
        }
        const res = await fetch(getBaseUrl() + API_PATHS.sessionStatus(sid), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data = await res.json();
        if (sid !== (this.currentGroupId ? this.selectedStatusProfileId : this.currentSessionId)) return;
        if (data.ok) {
          this.setStatus('statusAdjustSaved');
          this.editAffinityDelta = 0;
          await this.fetchStatus();
        } else {
          this.setStatus('uiUpdateFailed', {}, `: ${data.error || ''}`);
        }
      } catch (e) {
        this.setStatus('uiUpdateFailed', {}, `: ${e.message}`);
      }
    },

    /* ─────────────────── ASE / Reflection panel ─────────────────── */

    async fetchAseStatus() {
      const sid = this.currentGroupId ? this.detailMember : this.currentSessionId;
      if (!sid) return;
      const token = this._aseRequest = Symbol();
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionAseStatus(sid));
        if (!res.ok) return;
        const result = await res.json();
        if (token === this._aseRequest && sid === (this.currentGroupId ? this.detailMember : this.currentSessionId)) this.aseStatus = result;
      } catch (_) {}
    },

    toggleAsePanel() {
      this.showAsePanel = !this.showAsePanel;
      // Always clear and restart timer at the appropriate interval:
      // 5s while panel is open, 30s in background when closed.
      if (this._asePollTimer) { clearInterval(this._asePollTimer); this._asePollTimer = null; }
      if (this.showAsePanel) {
        this.fetchAseStatus();
        this._asePollTimer = setInterval(() => this.fetchAseStatus(), 5000);
      } else if (this.currentSessionId && !this.currentGroupId) {
        this._asePollTimer = setInterval(() => this.fetchAseStatus(), 30000);
      }
    },

    /* ─────────────────── P5-C: Toolbar config ─────────────────── */

    _loadToolbarConfig() {
      const saved = localStorage.getItem('toolbarConfig');
      if (saved) {
        try {
          const parsed = JSON.parse(saved);
          // Merge saved enabled flags onto defaults (preserves new keys)
          for (const key of Object.keys(this.toolbarConfig)) {
            if (parsed[key] !== undefined) {
              this.toolbarConfig[key].enabled = parsed[key].enabled ?? this.toolbarConfig[key].enabled;
            }
          }
        } catch (_) {}
      }
    },

    _saveToolbarConfig() {
      localStorage.setItem('toolbarConfig', JSON.stringify(this.toolbarConfig));
    },

    toggleToolbarBtn(key) {
      this.toolbarConfig[key].enabled = !this.toolbarConfig[key].enabled;
      this._saveToolbarConfig();
    },

    /* ─────────────────── P5-C: Todos panel ─────────────────── */

    workspaceProfileContext() {
      return { profile: this.currentSessionId, epoch: this.workspaceProfileEpoch };
    },

    workspaceProfileIsCurrent(context) {
      return !!context.profile && !this.currentGroupId && context.profile === this.currentSessionId &&
        context.epoch === this.workspaceProfileEpoch;
    },

    resetWorkspaceProfile() {
      this.workspaceProfileEpoch++;
      this.dailyReport = null;
      this.todoFetchSequence++;
      this.todos = [];
      this.todoOwner = 'user';
      this.newTodoText = '';
      this.newTimerLabel = '';
      this.newTimerMinutes = 1;
      this.newTimerSeconds = 0;
      this.timerSaving = false;
      this.timerError = '';
    },

    selectTodoOwner(owner) {
      if (owner === 'user' || owner === 'ai') this.todoOwner = owner;
    },

    async refreshTodos(context = this.workspaceProfileContext()) {
      if (!this.workspaceProfileIsCurrent(context)) return;
      const sequence = ++this.todoFetchSequence;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionTodos(context.profile));
        if (!res.ok) return;
        const data = await res.json();
        if (!this.workspaceProfileIsCurrent(context) || sequence !== this.todoFetchSequence) return;
        this.todos = (Array.isArray(data.todos) ? data.todos : []).map(item => ({
          ...item, _todoProfileId: context.profile, _todoViewEpoch: context.epoch,
        }));
      } catch (_) {}
    },

    async addTodo() {
      const context = this.workspaceProfileContext(), owner = this.todoOwner;
      const draft = this.newTodoText, text = (draft || '').trim();
      if (!text || !this.workspaceProfileIsCurrent(context)) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionTodos(context.profile), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content: text, owner }),
        });
        if (!res.ok) { uiWarn('todos', 'addTodo failed'); return; }
        if (!this.workspaceProfileIsCurrent(context)) return;
        if (this.todoOwner === owner && this.newTodoText === draft) this.newTodoText = '';
        await this.refreshTodos(context);
      } catch (e) { uiWarn('todos', 'addTodo error'); }
    },

    async toggleTodo(id) {
      const context = this.workspaceProfileContext();
      if (!this.workspaceProfileIsCurrent(context)) return;
      const t = this.visibleTodos.find(t => t.id === id);
      if (!t) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionTodoById(context.profile, id), {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ done: !t.done }),
        });
        if (res.ok && this.workspaceProfileIsCurrent(context)) await this.refreshTodos(context);
      } catch (_) {}
    },

    async deleteTodo(id) {
      const context = this.workspaceProfileContext();
      if (!this.workspaceProfileIsCurrent(context) || !this.visibleTodos.some(t => t.id === id)) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionTodoById(context.profile, id), { method: 'DELETE' });
        if (res.ok && this.workspaceProfileIsCurrent(context)) await this.refreshTodos(context);
      } catch (_) {}
    },

    async clearDoneTodos() {
      const context = this.workspaceProfileContext(), owner = this.todoOwner;
      if (!this.workspaceProfileIsCurrent(context) || !this.visibleTodos.some(t => t.done)) return;
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.sessionTodos(context.profile) + '?owner=' + encodeURIComponent(owner), { method: 'DELETE' });
        if (res.ok && this.workspaceProfileIsCurrent(context)) await this.refreshTodos(context);
      } catch (_) {}
    },

    todoArtifactPath(todo, field) {
      if (todo?.owner !== 'ai' || !['source_path', 'evidence_path'].includes(field) ||
          !this.workspaceProfileIsCurrent({ profile: todo._todoProfileId, epoch: todo._todoViewEpoch })) return '';
      return this.agentArtifactPath(todo[field]);
    },

    openTodoArtifact(todo, field) {
      const path = this.todoArtifactPath(todo, field);
      if (path) return this.openAgentArtifact({ path, profile_id: todo._todoProfileId });
    },

    /* ─────────────────── Workspace Reminders ─────────────────── */

    stopTimerDisplay() {
      if (this._timerRefreshId == null) return;
      clearInterval(this._timerRefreshId);
      this._timerRefreshId = null;
    },

    /** 根据服务端返回的 end_timestamp 更新剩余秒数（不请求网络） */
    _tickTimerDisplay() {
      const list = this.timerList;
      if (!list || !list.length) return;
      const now = Date.now() / 1000;
      let needSync = false;
      for (const t of list) {
        if (t.kind === 'reminder') {
          if (this.agentRemindersVisible && t.status === 'scheduled' && t.end_timestamp <= now) needSync = true;
          continue;
        }
        const end = t.end_timestamp != null ? Number(t.end_timestamp) : (now + (t.remaining || 0));
        if (t.end_timestamp == null) t.end_timestamp = end;
        const prev = t.remaining;
        const rem = Math.max(0, Math.ceil(end - now));
        t.remaining = rem;
        if (prev > 0 && rem === 0) needSync = true;
      }
      if (needSync) this.refreshTimers();
    },

    async refreshTimers() {
      const context = this.workspaceProfileContext();
      const sessionId = context.profile;
      const sequence = this.timerFetchSequence = (this.timerFetchSequence || 0) + 1;
      if (!this.workspaceProfileIsCurrent(context)) { this.timerList = []; return; }
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.timers(sessionId));
        if (!res.ok) return;
        const raw = (await res.json()).timers || [];
        if (!this.workspaceProfileIsCurrent(context) || sequence !== this.timerFetchSequence) return;
        const now = Date.now() / 1000;
        this.timerList = raw.filter(t => t.kind === 'reminder'
          ? t.session_id === sessionId : !t.session_id || t.session_id === sessionId).map((t) => {
          if (t.kind === 'reminder') return t;
          const end = t.end_timestamp != null ? Number(t.end_timestamp) : (now + (t.remaining || 0));
          const rem = Math.max(0, Math.ceil(end - now));
          return { ...t, end_timestamp: end, remaining: rem };
        });
        for (const timer of this.timerList) {
          if (timer.kind === 'reminder' && timer.status !== 'scheduled' && !timer.seconds) {
            this.notifyDatedReminder(timer.id, timer.label);
          }
        }
      } catch (_) {}
    },

    notifyDatedReminder(id, label) {
      if (!id) return;
      if (!this._seenDatedReminders) {
        try {
          const saved = JSON.parse(localStorage.getItem('datedReminderNotices') || '[]');
          this._seenDatedReminders = new Set(Array.isArray(saved) ? saved : []);
        } catch (_) { this._seenDatedReminders = new Set(); }
      }
      if (this._seenDatedReminders.has(id)) return;
      this._seenDatedReminders.add(id);
      try { localStorage.setItem('datedReminderNotices', JSON.stringify([...this._seenDatedReminders].slice(-256))); }
      catch (_) {}
      const message = this.t('timerReminderNotice').replace('{label}', () => label);
      this.showToastKey('timerReminderNotice', 'timer', '', { label });
      const payload = { id: String(id), label: String(label || ''), message };
      if (typeof window.electronAPI?.showReminderNotification === 'function') {
        Promise.resolve(window.electronAPI.showReminderNotification(payload)).catch(() => {});
        return;
      }
      if (typeof Notification === 'undefined') return;
      const showBrowserNotice = () => {
        const notice = new Notification('Shikigami Protocol', {
          body: message, tag: `shikigami-reminder-${id}`,
        });
        notice.onclick = () => { window.focus(); notice.close(); };
      };
      try {
        if (Notification.permission === 'granted') showBrowserNotice();
        else if (Notification.permission === 'default') {
          Promise.resolve(Notification.requestPermission()).then(permission => {
            if (permission === 'granted') showBrowserNotice();
          }).catch(() => {});
        }
      } catch (_) { /* The in-app toast and due state remain available. */ }
    },

    async createTimer() {
      const context = this.workspaceProfileContext();
      const draftLabel = this.newTimerLabel, seconds = this.timerDuration;
      if (this.timerSaving || !Number.isSafeInteger(seconds) || seconds <= 0 ||
          !this.workspaceProfileIsCurrent(context)) return;
      const label = draftLabel.trim() || this.t('toolLabel_timer');
      this.timerSaving = true;
      this.timerError = '';
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.timers(), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ seconds, label, session_id: context.profile }),
        });
        if (!res.ok) throw new Error();
        if (!this.workspaceProfileIsCurrent(context)) return;
        if (this.newTimerLabel === draftLabel) this.newTimerLabel = '';
        await this.refreshTimers();
      } catch (_) {
        if (this.workspaceProfileIsCurrent(context)) this.timerError = 'timerWriteFailed';
      } finally {
        if (this.workspaceProfileIsCurrent(context)) this.timerSaving = false;
      }
    },

    async cancelTimer(id) {
      const context = this.workspaceProfileContext();
      if (!this.workspaceProfileIsCurrent(context)) return;
      this.timerError = '';
      try {
        const res = await fetch(getBaseUrl() + API_PATHS.timerById(id, context.profile), { method: 'DELETE' });
        if (!res.ok && res.status !== 404) throw new Error();
        if (this.workspaceProfileIsCurrent(context)) await this.refreshTimers();
      } catch (_) {
        if (this.workspaceProfileIsCurrent(context)) this.timerError = 'timerWriteFailed';
      }
    },

    fmtReminderTime(timestamp) {
      return new Date(timestamp * 1000).toLocaleString(this.locale === 'zh' ? 'zh-CN' : 'en', {
        year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
      });
    },

    fmtRemaining(secs) {
      if (secs <= 0) return this.t('timerReminder_due');
      const h = Math.floor(secs / 3600);
      const m = Math.floor((secs % 3600) / 60);
      const s = secs % 60;
      if (h > 0) return `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`;
      return `${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`;
    },

    /* ─────────────────── P5-C: Commands panel ─────────────────── */

    toggleCommandsPanel() {
      this.showCommandsPanel = !this.showCommandsPanel;
      if (this.showCommandsPanel) {
        this.showToolbarConfig = false;
        this.cmdPanelQuery = '';   // clear the previous search on reopen so "recently used" shows
      }
    },

    insertCommand(cmd) {
      this.inputText = cmd;
      this.showCommandsPanel = false;
      this.$nextTick(() => this.$refs.chatTextarea?.focus());
    },

    /* ─────────────────── P5-B: Bubble operations ─────────────────── */

    // Map display index → absolute index in this.messages[]
    _absoluteIdx(displayIdx) {
      const offset = Math.max(0, this.messages.length - this.msgDisplayCount);
      return offset + displayIdx;
    },

    // Map absolute messages[] index → store (chat_records.json) index
    // system_notice entries are frontend-only and must be excluded from the count
    _storeIdx(absIdx) {
      const hasNotice = this.messages.length > 0 && this.messages[0].role === 'system_notice';
      return (this._historyOffset || 0) + absIdx - (hasNotice ? 1 : 0);
    },

    _applyMessageDeleted(messageId, channelId = '') {
      if (messageId == null) return false;
      const before = this.messages.length;
      const activeChannelId = this.currentGroupId ? `group:${this.currentGroupId}` : this.currentSessionId;
      if (!channelId || channelId === activeChannelId) {
        this.agentHistorySequence++;
        this.messages = this.messages.filter(m => m.id !== messageId);
        if (!this.currentGroupId) this.clearAgentTaskSearch?.();
      }

      this.removeMemoryHistoryMessage?.(channelId, messageId);
      return this.messages.length < before;
    },

    async deleteMessage(displayIdx) {
      const absIdx = this._absoluteIdx(displayIdx);
      const msg = this.messages[absIdx];
      if (!msg) return;
      if (msg.id == null) {
        if (this.currentGroupId) await this.loadGroupHistory(this.currentGroupId);
        else if (this.currentSessionId) await this.loadHistory(this.currentSessionId);
        this.showToastKey('noticeHistoryRefreshed', 'error');
        return;
      }

      const channelId = this.currentGroupId ? `group:${this.currentGroupId}` : this.currentSessionId;
      const path = this.currentGroupId
        ? API_PATHS.groupMessageById(this.currentGroupId, msg.id)
        : API_PATHS.sessionMessageById(this.currentSessionId, msg.id);
      try {
        const res = await fetch(getBaseUrl() + path, { method: 'DELETE' });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(data.detail || `HTTP ${res.status}`);
        }
        this._applyMessageDeleted(msg.id, channelId);
      } catch (e) {
        this.showToastKey('uiDeleteFailed', 'error', `: ${e.message}`);
      }
    },

    editMessage(displayIdx) {
      this.stageEdit(this._absoluteIdx(displayIdx));
    },

    stageEdit(index) {
      const message = this.messages[index];
      if (!message || this.committingEdit || this.isStreaming) return false;
      this.pendingEdit = {
        index, message, group: this.currentGroupId, session: this.currentSessionId,
        draft: this.pendingEdit?.draft ?? this.inputText,
      };
      this.inputText = message.content;
      this.$nextTick(() => this.$refs.chatTextarea?.focus());
      return true;
    },

    cancelEdit() {
      if (!this.pendingEdit) return;
      this.inputText = this.pendingEdit.draft;
      this.pendingEdit = null;
    },

    async commitEdit() {
      const edit = this.pendingEdit;
      const current = () => this.pendingEdit === edit && this.currentGroupId === edit.group
        && this.currentSessionId === edit.session && this.messages[edit.index] === edit.message;
      if (!current() || (!edit.group && !edit.session)) {
        this.showToastKey('uiDeleteFailed', 'error');
        return false;
      }
      const index = this._storeIdx(edit.index);
      const path = edit.group ? API_PATHS.groupMessagesFrom(edit.group, index)
                              : API_PATHS.sessionMessagesFrom(edit.session, index);
      const id = edit.message.id;
      const guard = id == null ? '' : '?expected_id=' + encodeURIComponent(id);
      this.committingEdit = true;
      try {
        const response = await fetch(getBaseUrl() + path + guard, {method: 'DELETE'});
        if (!response.ok || !(await response.json()).ok) throw new Error();
        if (!current()) return false;
        this.messages.splice(edit.index);
        this.pendingEdit = null;
        return true;
      } catch {
        this.showToastKey('uiDeleteFailed', 'error');
        return false;
      } finally {
        this.committingEdit = false;
      }
    },

    async rewriteMessage(displayIdx) {
      for (let i = this._absoluteIdx(displayIdx) - 1; i >= 0; i--) {
        if (this.messages[i].role === 'user') {
          if (this.stageEdit(i)) await this.sendMessage();
          return;
        }
      }
    },

    toggleCollapse(displayIdx) {
      const absIdx = this._absoluteIdx(displayIdx);
      const msg = this.messages[absIdx];
      if (msg) msg.collapsed = !msg.collapsed;
    },

    replayTTS(displayIdx) {
      if (!this.ttsEnabled) {
        const previous = this.statusSource, text = this.statusText;
        this.setStatus('statusEnableTtsFirst');
        const hint = this.statusSource;
        setTimeout(() => {
          if (this.statusSource !== hint || this.statusText !== hint.text) return;
          if (previous && previous.text === text) this.setStatus(previous.key, previous.params, previous.suffix);
          else { this.statusSource = null; this.statusText = text; }
        }, 2000);
        return;
      }
      const absIdx = this._absoluteIdx(displayIdx);
      const msg = this.messages[absIdx];
      if (!msg || msg.partial) return;
      const profile = this.currentGroupId && msg.sender ? this._getProfileIdForSender(msg.sender) : undefined;
      if (this.currentGroupId && !profile) return;
      const cached = this._ttsCache[this.voiceCacheKey(msg.content,profile)];
      if (!cached?.length) return this.sendToTTS(msg.content, 0, profile);
      this.stopTTSPlayback();
      const state = Vue.markRaw({sources:new Set(), frames:[], ready:Promise.resolve(), time:0});
      this._speechTurn = state;
      this.petFeed?.track(state, profile);
      this.voiceBusy = true;
      for (const frame of cached) this.queueVoice(state, frame);
      state.ready.then(() => { state.done = true; this.finishVoice(state); });
    },
  },

  watch: {
    historyRefreshReady(ready) {
      if (ready) this.refreshVisibleHistory();
    },
    unreadProactiveCount(count) {
      document.title = count ? `(${count}) Shikigami Protocol` : 'Shikigami Protocol';
    },
    // Synchronous invalidation also covers A -> B -> A within one Vue tick.
    workspaceProfileKey: { flush: 'sync', handler() { this.historyRefreshPending = false; this.resetWorkspaceProfile(); } },
    timerClockNeeded: {
      flush: 'sync',
      handler(visible) {
        if (!visible) { this.stopTimerDisplay(); return; }
        let ticks = 0;
        this._timerRefreshId = setInterval(() => {
          this._tickTimerDisplay();
          if (++ticks % 15 === 0 && this.agentRemindersVisible && this.dailyReport?.loaded && !this.dailyReport.saving && !this.dailyReport.error) {
            this.refreshDailyReport();
          }
        }, 1000);
      },
    },
    todoToolRevision() {
      if (!this.currentGroupId && this.agentWorkspaceOpen && this.agentWorkspaceTab === 'plans') this.refreshTodos();
    },
    inputText() {
      // Any input change resets the selected suggestion and lifts a temporary Esc dismissal
      this.slashSelIdx = 0;
      this.slashDismissed = false;
    },
    currentGroupId() { this.cancelEdit(); },
    currentSessionId(newId) {
      this.cancelEdit();
      // 单聊会话激活↔轮询的唯一生命周期 owner：激活时启动 status/ASE 轮询，
      // 切到群聊(null)时停掉，避免进群再退群后 _statusPollTimer 永久失效 / _asePollTimer 泄漏。
      if (newId) {
        if (!this._statusPollTimer) {
          this._statusPollTimer = setInterval(() => this.fetchStatus(), 30000);
        }
        if (!this._asePollTimer) {
          this._asePollTimer = setInterval(() => this.fetchAseStatus(), 30000);
        }
      } else {
        if (this._statusPollTimer) { clearInterval(this._statusPollTimer); this._statusPollTimer = null; }
        if (this._asePollTimer) { clearInterval(this._asePollTimer); this._asePollTimer = null; }
      }
    },
    ttsEnabled(val) {
      localStorage.setItem('ttsEnabled', val);
      if (val) {
        this.connectTTS();
      } else {
        this.disconnectTTS();
      }
    },
  },

  computed: {
    countdowns() {
      return this.timerList.filter(item => item.kind !== 'reminder' && item.remaining > 0)
        .sort((a, b) => a.remaining - b.remaining);
    },
    datedReminders() { return this.timerList.filter(item => item.kind === 'reminder'); },
    timerClockNeeded() { return this.agentRemindersVisible || this.countdowns.length > 0; },
    timerDuration() { return Number(this.newTimerMinutes) * 60 + Number(this.newTimerSeconds); },
    unreadProactiveCount() { return this.sessions.filter(session => this.hasUnreadProactive(session.id)).length; },
    historyRefreshReady() { return this.historyRefreshPending && !this.isStreaming && !this.pendingEdit && !this._aseStreaming; },
    workspaceProfileKey() { return JSON.stringify([this.currentSessionId, this.currentGroupId]); },
    visibleTodos() {
      return this.currentGroupId ? [] : this.todos.filter(item => (item.owner ?? 'user') === this.todoOwner);
    },
    todoToolRevision() {
      if (this.currentGroupId || !this.currentSessionId) return '';
      // Both live streams and the existing agent poll feed agentRuns.
      return Object.values(this.agentRuns).filter(run => run.profile_id === this.currentSessionId && run.session_id === this.currentSessionId)
        .flatMap(run => {
          const calls = new Map(), revisions = [];
          for (const event of run.events || []) {
            if (event.profile_id !== this.currentSessionId || event.session_id !== this.currentSessionId) continue;
            if (event.type === 'tool_call' && event.call_id) calls.set(event.call_id, event.tool_name);
            if (event.type !== 'tool_result' || event.is_error !== false) continue;
            // Native results carry call_id, not tool_name. Resolve only prior calls in this run.
            const name = calls.get(event.call_id) || event.tool_name;
            if (String(name || '').replace(/^mcp__shikigami__/, '').startsWith('todo_')) {
              revisions.push(JSON.stringify([run.run_id || run.id, event.sequence]));
            }
          }
          return revisions;
        }).sort().join('|');
    },
    /** 群组列表：置顶在前（按 pinnedGroupIds 顺序），其余按 created_at 降序 */
    sortedGroups() {
      const list = this.groups || [];
      const pinned = this.pinnedGroupIds || [];
      const pinnedSet = new Set(pinned);
      const a = pinned.filter(id => list.some(g => g.group_id === id)).map(id => list.find(g => g.group_id === id));
      const b = list.filter(g => !pinnedSet.has(g.group_id)).sort((x, y) => (y.created_at || 0) - (x.created_at || 0));
      return [...a, ...b];
    },
    isGroupChat() {
      return !!this.currentGroupId;
    },
    /** Inline "/" suggestion state { mode, items }, single chat only; see suggestSlashCommands() */
    slashSuggest() {
      if (this.isGroupChat || this.isStreaming || this.slashDismissed) return { mode: '', items: [] };
      return suggestSlashCommands(this.inputText || '', k => this.t(k));
    },
    /** Inline "/" suggestions rendered above the chat input (at most 8) */
    slashMatches() {
      return this.slashSuggest.items;
    },
    /** ⌘ panel groups (with search filter), keeping the registry's group order */
    cmdPanelGroups() {
      const q = (this.cmdPanelQuery || '').trim().toLowerCase();
      const groups = [];
      for (const c of CHAT_COMMANDS) {
        if (q && !(c.insert + ' ' + (c.labelKey ? this.t(c.labelKey) : '') + ' ' + c.kw + ' ' + this.t(c.descKey)).toLowerCase().includes(q)) continue;
        let g = groups.find(x => x.key === c.groupKey);
        if (!g) { g = { key: c.groupKey, items: [] }; groups.push(g); }
        g.items.push(c);
      }
      return groups;
    },
    /** Recently used command entries (most recent first) */
    recentCommandItems() {
      return (this.recentCommands || [])
        .map(ins => CHAT_COMMANDS.find(c => c.insert === ins))
        .filter(Boolean);
    },
    mainTitle() {
      return this.isGroupChat ? (this.currentGroup && this.currentGroup.display_name) || this.currentGroupId : this.currentSessionName;
    },
    mainInitial() {
      return (this.mainTitle || '?').charAt(0).toUpperCase();
    },
    /** 群聊下 sender 显示名 → 头像 URL（从 participants.profile_id 对应 session 的 avatar） */
    groupSenderToAvatar() {
      if (!this.currentGroup || !Array.isArray(this.currentGroup.participants)) return {};
      const m = {};
      for (const p of this.currentGroup.participants) {
        const name = (p.name || '').trim() || this.sessions.find(s => s.id === p.profile_id)?.display_name || p.profile_id;
        const avatar = this.sessions.find(s => s.id === p.profile_id)?.avatar || '';
        if (name) m[name] = avatar;
      }
      return m;
    },
    currentSessionInitial() {
      return (this.currentSessionName || '?').charAt(0).toUpperCase();
    },
    /** 当前查看状态的人格 ID（单聊=当前 session，群聊=选择器选中） */
    statusProfileId() {
      return this.currentGroupId ? this.selectedStatusProfileId : this.currentSessionId;
    },
    /** 当前查看状态的人格显示名（用于状态面板标题） */
    statusProfileDisplayName() {
      if (!this.currentGroupId) return this.currentSessionName || '';
      if (!this.selectedStatusProfileId || !this.currentGroup || !this.currentGroup.participants) return '';
      const p = this.currentGroup.participants.find(x => x.profile_id === this.selectedStatusProfileId);
      return (p && ((p.name || '').trim() || this.sessions.find(s => s.id === p.profile_id)?.display_name)) || this.selectedStatusProfileId;
    },
    /** 频率面板当前查看的人格 ID */
    cadenceProfileId() {
      return this.currentGroupId ? this.selectedCadenceProfileId : this.currentSessionId;
    },
    /** 频率面板当前人格显示名 */
    cadenceProfileDisplayName() {
      if (!this.currentGroupId) return this.currentSessionName || '';
      if (!this.selectedCadenceProfileId || !this.currentGroup || !this.currentGroup.participants) return '';
      const p = this.currentGroup.participants.find(x => x.profile_id === this.selectedCadenceProfileId);
      return (p && ((p.name || '').trim() || this.sessions.find(s => s.id === p.profile_id)?.display_name)) || this.selectedCadenceProfileId;
    },
    /** 上次聊天时间文案（与 time_context 一致），放 computed 避免模板里当方法引用显示成 function） */
    lastUserActivityLabel() {
      const ts = this.userActivity && this.userActivity.last_user_ts;
      if (ts == null) return this.locale === 'en' ? 'No messages yet' : '尚未有过对话记录';
      const s = (Date.now() / 1000) - ts;
      const min = Math.floor(s / 60);
      if (min < 2) return this.locale === 'en' ? 'Just now' : '刚刚';
      if (min < 60) return min + (this.locale === 'en' ? ' min ago' : ' 分钟前');
      const h = Math.floor(min / 60);
      if (h < 24) return h + (this.locale === 'en' ? ' hr ago' : ' 小时前');
      return Math.floor(h / 24) + (this.locale === 'en' ? ' d ago' : ' 天前');
    },
    hasMessages() {
      return this.messages.length > 0 || this.isStreaming;
    },
    displayMessages() {
      const offset = Math.max(0, this.messages.length - this.msgDisplayCount);
      return this.messages.slice(offset);
    },
    // Drawer refreshes and timer ticks do not change the conversation.
    displayMessageHtml() {
      return this.displayMessages.map(msg => msg.role === 'system_notice' ? '' : this.renderMarkdown(msg.content));
    },
    hasMoreHistory() {
      return this.messages.length > this.msgDisplayCount;
    },
    /** 群组设置弹窗内：按当前筛选条件过滤后的搜索结果（仅弹窗内使用） */
    filteredGroupSettingsRecordResults() {
      const isSearching = (this.groupSettingsRecordSearchQuery || '').trim().length > 0;
      const list = isSearching ? (this.groupSettingsRecordSearchResults || []) : (this.groupSettingsRecordList || []);
      const senderFilter = (this.groupSettingsRecordFilter || '').trim();
      if (!senderFilter) return list;
      if (senderFilter === '用户') return list.filter(m => (m.role || '') === 'user');
      return list.filter(m => (m.sender || '').trim() === senderFilter);
    },
    /** 群聊下按 sender 筛选后的消息列表（用于「从此处重新开始」等需遍历时） */
    filteredGroupMessages() {
      if (!this.isGroupChat || !this.groupChatSenderFilter) return this.displayMessages;
      return this.displayMessages.filter(m => (m.sender || (m.role === 'user' ? '用户' : '')) === this.groupChatSenderFilter);
    },
    emotionLayers() {
      const es = this.currentStatus.emotion_state;
      if (!es) return [];
      if (Array.isArray(es.emotion_layers) && es.emotion_layers.length) {
        return es.emotion_layers.slice(0, 3);
      }
      // Fallback from legacy fields
      const layers = [];
      if (es.primary_emotion) layers.push({ emotion: es.primary_emotion, intensity: es.primary_weight ?? 1.0 });
      if (es.secondary_emotion) layers.push({ emotion: es.secondary_emotion, intensity: es.secondary_weight ?? 0.3 });
      if (es.tertiary_emotion) layers.push({ emotion: es.tertiary_emotion, intensity: es.tertiary_weight ?? 0.2 });
      return layers;
    },
    toolbarStatus() {
      const text = this.statusText;
      if (this.engineWarning && text === this.t('statusReady')) {
        return { icon: 'triangle-alert', text: this.engineWarning };
      }
      if (text === this.t('statusAdjustSaved')) return { icon: 'check', text };
      if (text === this.t('statusEnableTtsFirst')) return { icon: 'volume-2', text };
      const toast = this.toasts.at(-1);
      return { icon: toast && toast.msg === text ? this.toastIcon(toast.type) : undefined, text };
    },
    statusSummary() {
      const es = this.currentStatus.emotion_state;
      if (!es) return this.locale === 'en' ? 'Status' : '状态';
      const topEmotion = this.emotionLayers[0] ? this.emotionLayers[0].emotion : '-';
      return `${topEmotion} E:${Math.round(es.energy_level ?? 80)}`;
    },
    energyPct() {
      const es = this.currentStatus.emotion_state;
      return es ? Math.min(100, Math.max(0, Math.round(es.energy_level ?? 80))) : 80;
    },
    currentEmotionLabel() {
      if (!this.emotionLayers.length) return '-';
      // Show top 2 emotions in toolbar label
      if (this.emotionLayers.length >= 2) {
        return `${this.emotionLayers[0].emotion}/${this.emotionLayers[1].emotion}`;
      }
      return this.emotionLayers[0].emotion;
    },

    aseOverallLabel() {
      const map = {
        disabled:          'aseOverallDisabled',
        daily_limit:       'aseOverallDailyLimit',
        consecutive_limit: 'aseOverallConsecutiveLimit',
        waiting_silence:   'aseOverallWaitingSilence',
        waiting_urgency:   'aseOverallWaitingUrgency',
        waiting_cooldown:  'aseOverallWaitingCooldown',
        waiting_check:     'aseOverallWaitingCheck',
        ready:             'aseOverallReady',
      };
      const key = map[this.aseStatus.overall_status];
      return key ? this.t(key) : '—';
    },
    aseOverallStyle() {
      const s = this.aseStatus.overall_status;
      if (s === 'ready') return 'background:var(--green,#4caf50);color:#fff;';
      if (s === 'waiting_check') return 'background:#8bc34a;color:#fff;';
      if (s === 'disabled' || s === 'daily_limit' || s === 'consecutive_limit')
        return 'background:var(--accent);color:#fff;';
      return 'background:var(--accent-dim);color:var(--text-secondary);';
    },
  },
};

if (typeof ConversationLayoutMixin !== 'undefined') App.mixins.push(ConversationLayoutMixin);
if (typeof PreferencesMixin !== 'undefined') App.mixins.push(PreferencesMixin);
if (typeof VoiceMixin !== "undefined") App.mixins.push(VoiceMixin);
if (typeof PetBridgeMixin !== "undefined" && window.electronAPI?.pet) App.mixins.push(PetBridgeMixin);
const vueApp = Vue.createApp(App);
// 注册全局组件（定义见 components.js）
Object.entries(window.SK_COMPONENTS || {}).forEach(([name, def]) => vueApp.component(name, def));
if (window.SK_ICONS) vueApp.component('app-icon', window.SK_ICONS.component);
vueApp.mount('#app');
