// Index the same template used by Vue, not a second copy of the settings schema.
// Only static labels and binding names are indexed. Form values never enter search.
const PreferencesMixin = (() => {
  const pages = [
    ['basic','contact-round','layoutProfile'],
    ['personal','user','layoutPersonal','protagonist'],
    ['prompts','sliders-horizontal','layoutPrompts'],
    ['lorebook','book-open','profileSubTabLorebook'],
    ['portrait','users','navPortrait'],
    ['evolution','sparkles','secPersonaEvolution'],
    ['behavior','moon','navReflection','reflection'],
    ['proactive','message-circle','navSpeechTopics','proactive'],
    ['screen','eye','screenshotBehaviorTitle','screen'],
    ['emotion','sparkles','characterEngineDefaults','emotion'],
    ['memory','brain','memSubTabContent','memory'],
    ['tools','wrench','layoutTools','tools'],
    ['tts','audio-lines','profileSubTabTts','tts'],
    ['pet','monitor','Desktop pet'],
    ['llm','cpu',''], ['usage','chart-no-axes-column',''], ['system','settings',''], ['onboarding','lightbulb',''],
  ];
  const behaviorPages = {reflection:'behavior', protagonist:'personal', proactive:'proactive', screen:'screen', emotion:'emotion', portrait:'portrait'};
  const appPages = new Set(['llm','usage','system','onboarding']);
  const fields = [];
  const source = typeof document === 'undefined' ? null : document.querySelector?.('[ref="settingsBodyScroll"]');
  function index(root, context = {}) {
    for (const el of root.children) {
      const condition = [el.getAttribute('v-if'), el.getAttribute('v-show')].join(' ');
      const match = name => condition.match(new RegExp(name + " === '([\\w-]+)'"))?.[1];
      const tab = match('activeTab') || context.tab;
      const sub = el.dataset?.section || match('profileSubTab') || match('behaviorSubTab') || context.sub;
      const scope = match('memorySettingsScope') || context.scope;
      const memoryTab = match('memoryActiveSubTab') || context.memoryTab;
      const advanced = condition.match(/\b(aseAdvancedOpen|reflectionAdvancedOpen|userPortraitShowAdvanced|topicDiscoveryAdvancedOpen|ttsAdvancedOpen\.\w+|mem(?:Profile|Global)AdvOpen\.\w+)\b/)?.[1] || context.advanced;
      const browser = context.browser || condition.trim() === 'isMemoryBrowser';
      const attr = el.getAttributeNames().find(k => k.startsWith('v-model') ||
        k === ':checked' || k === ':model-value' || (k === ':value' && el.tagName !== 'OPTION'));
      if (tab && (attr || el.classList.contains('s-card-title') || el.tagName === 'COLLAPSIBLE-SECTION')) {
        const key = attr ? el.getAttribute(attr) : '';
        const parent = el.closest('.param-row,.form-field,.settings-param-block,fieldset');
        const label = parent?.querySelector('.param-label,.form-label,.settings-param-label,label') ||
          (el.previousElementSibling?.matches('label,.form-label,.s-card-title') && el.previousElementSibling);
        const text = el.getAttribute(':label') || el.getAttribute(':aria-label') ||
          el.getAttribute(':title') || (attr ? label?.textContent : el.textContent) || '';
        const labelKey = text.match(/\bt\('([\w]+)'\)/)?.[1];
        const id = 'pref-' + fields.length;
        el.setAttribute('data-preference', id);
        fields.push({ id, tab, sub, scope, browser, memoryTab, advanced, key, labelKey, text: text.trim().slice(0,110) });
      }
      if (el.tagName === 'TEMPLATE') index(el.content, { tab, sub, scope, browser, memoryTab, advanced });
      else if (el.childElementCount) index(el, { tab, sub, scope, browser, memoryTab, advanced });
    }
  }
  if (source) index(source);
  const blockSelector = '.s-card-title,.section-collapsible-header,.pet-title,.pet-settings summary,.mem-zone-header,.memory-settings-form .block-header,.settings-disclosure';
  const fieldName = key => key.split('.').at(-1).replace(/([a-z])([A-Z])/g,'$1 $2').replace(/_/g,' ');
  return {
    data() {
      return {
        prefPopup: '', prefQuery: '', prefMenu: false, prefInfo: false,
        prefSections: [], prefOnlyOverrides: false, prefTarget: null,
      };
    },
    computed: {
      prefPages() {
        return pages.filter(([id]) => id !== 'pet' || this.isElectron).map(([id,icon,key,global]) => {
          const tab = this.settingsTabs.find(t => t.id === id);
          let text = id === 'pet' ? (this.locale === 'en' ? 'Desktop pet' : '桌宠') :
            id === 'memory' ? (this.locale === 'en' ? 'Memory' : '记忆') :
            key ? this.t(key) : tab?.[this.locale === 'en' ? 'labelEn' : 'labelZh'];
          return {id, icon, text, global, app:appPages.has(id)};
        });
      },
      prefPage() {
        let id = this.activeTab;
        if (id === 'profiles') id = this.profileSubTab;
        if (id === 'behavior') id = behaviorPages[this.behaviorSubTab] || 'behavior';
        if (id === 'memory-content') id = 'memory';
        return this.prefPages.find(p => p.id === id) || this.prefPages[0];
      },
      prefGlobal() {
        return this.activeTab === 'memory' ? this.memorySettingsScope === 'global' :
          this.activeTab !== 'profiles' && !this.isMemoryBrowser;
      },
      prefId() { return (this.activeTab === 'memory' || this.isMemoryBrowser ? this.memoryProfileId : this.selectedProfileId) || ''; },
      prefRole() { return this.profiles.find(p => p.profile_id === this.prefId); },
      prefName() { return this.prefRole?.display_name || this.prefId || this.t('layoutChooseProfile'); },
      prefScopeKey() {
        return JSON.stringify([this.activeTab,this.profileSubTab,this.behaviorSubTab,this.memorySettingsScope,this.prefId,this.locale]);
      },
      prefProfiles() {
        const q = this.prefQuery.trim().toLowerCase();
        return this.profiles.filter(p => !q || [p.display_name, p.profile_id].some(n => n?.toLowerCase().includes(q)));
      },
      prefMatches() {
        if (this.prefPopup !== 'search') return [];
        const q = this.prefQuery.trim().toLowerCase();
        const results = this.prefPages.filter(p => !q || p.text.toLowerCase().includes(q)).map(page => ({ page, title:page.text, id:page.id }));
        if (!q) return results;
        const seen = new Set();
        for (const item of fields) {
          const id = item.tab === 'profiles' ? (behaviorPages[item.sub] || item.sub || 'basic') :
            item.tab === 'behavior' ? (behaviorPages[item.sub] || 'behavior') : item.tab;
          const page = this.prefPages.find(p => p.id === id);
          if (!page) continue;
          const title = item.labelKey ? this.t(item.labelKey) :
            (item.text.match(/'([^']+)'\s*:\s*'([^']+)'/)?.[this.locale === 'en' ? 1 : 2] ||
            (item.text && !/[{}()]/.test(item.text) ? item.text : fieldName(item.key)));
          const global = item.tab !== 'profiles' && !item.browser && item.scope !== 'persona';
          if (!title || ![title,item.key,item.labelKey,fieldName(item.key)].some(v => v?.toLowerCase().includes(q))) continue;
          const unique = [id,title,global,item.sub].join(':');
          if (seen.has(unique)) continue;
          seen.add(unique);
          results.push({...item, title, page, global});
        }
        return results;
      },
      prefSegments() {
        if (this.activeTab !== 'profiles' || this.profileSubTab !== 'prompts' ||
            !this.selectedProfileId || this.segmentFormProfileId !== this.selectedProfileId) return [];
        return [...this.segmentList, ...this.customSegmentList].map(entry => ({
          ...entry,
          locked: !!(entry.is_core || this.chatSegmentDisabledReason(entry)),
          enabled: !this.chatSegmentDisabledReason(entry) && !!(entry.is_core || entry.enabled),
        })).sort((a,b) => Number(a.priority) - Number(b.priority));
      },
      prefNeedsFiles() {
        const enabled = key => this.getProfileAgentPermission(key) ?? this.agentSavedSettings?.[key];
        return enabled('enabled') && enabled('code_enabled') && !enabled('workspace_enabled');
      },
      prefToolRows() {
        if (this.activeTab !== 'profiles' || this.profileSubTab !== 'tools' || !this.agentSavedSettings || this.toolsLoading) return [];
        const available = k => this.getProfileAgentPermission(k) ?? this.agentSavedSettings[k];
        return ['enabled','autonomy_enabled', ...this.agentCapabilities].map(k => ({
          key:k, label:this.t(k === 'enabled' ? 'agentProfileToolsEnable' : k === 'autonomy_enabled' ?
            'agentAutonomyProfileEnable' : 'agentCapability_' + k),
          override:this.getProfileAgentPermission(k),
          enabled:!!(available('enabled') && available(k) && (k !== 'code_enabled' || available('workspace_enabled'))),
        }));
      },
    },
    watch: {
      settingsOpen(open) {
        this.prefPopup = '';
        this.prefMenu = this.prefInfo = false;
        if (open) this.$nextTick(this.observePreferences);
        else this.disconnectPreferences();
      },
      prefScopeKey() {
        this.prefOnlyOverrides = false;
        this._movingSegment = null;
        this.prefTarget = null;
        if (this.settingsOpen) this.$nextTick(this.updateOutline);
      },
    },
    beforeUnmount() { this.disconnectPreferences(); },
    methods: {
      factCategoryName(category) {
        const builtIn = ['habit','preference','taboo','relationship','milestone','other'];
        return builtIn.includes(category) ? this.t('optFact' + category[0].toUpperCase() + category.slice(1)) : category;
      },
      chooseFirstPreference(e) {
        if (e.isComposing || e.keyCode === 229) return;
        if (this.prefPopup === 'profiles') {
          if (this.prefProfiles.length) this.pickPrefProfile(this.prefProfiles[0].profile_id);
        } else if (this.prefMatches.length) this.choosePrefResult(this.prefMatches[0]);
      },
      async openPrefMemory() {
        if (this.waitMemorySave?.(() => this.openPrefMemory())) return;
        if (!this.prefId) return;
        if (!await this.canLeavePrompts() || await this.selectMemoryProfile(this.prefId) === false) return false;
        this.memoryStart = '';
        this.memoryActiveSubTab = 'facts';
        this.settingsTabBeforeMemory = 'memory';
        this.activeTab = 'memory-content';
        this.openSettings({ memoryBrowser: true });
      },
      cancelSegmentMove() { this._movingSegment = null; },
      beginSegmentMove(event, entry) {
        if (entry.locked) return;
        this._movingSegment = { id:entry.segment_id, owner:this.selectedProfileId };
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', entry.segment_id);
      },
      finishSegmentMove(entry) {
        const from = this._movingSegment;
        this._movingSegment = null;
        if (from?.owner !== this.selectedProfileId) return;
        this.moveSegmentTo(from.id, entry.segment_id);
      },
      moveSegmentBy(entry, direction) {
        const list = this.prefSegments;
        const target = list[list.findIndex(e => e.segment_id === entry.segment_id) + direction];
        if (target) this.moveSegmentTo(entry.segment_id, target.segment_id);
      },
      moveSegmentTo(id, target) {
        if (id === target || this.segmentFormProfileId !== this.selectedProfileId) return;
        const list = this.prefSegments;
        const from = list.findIndex(e => e.segment_id === id);
        const to = list.findIndex(e => e.segment_id === target);
        if (from < 0 || to < 0 || list[from].locked) return;
        const entry = [...this.segmentList,...this.customSegmentList].find(e => e.segment_id === id);
        // Only change the dragged row. Never renumber locked or unrelated prompts.
        const forward = from < to;
        const lower = Number(list[forward ? to : to-1]?.priority ?? -1);
        const upper = Number(list[forward ? to+1 : to]?.priority ?? 201);
        if (!Number.isInteger(lower) || !Number.isInteger(upper) || upper-lower < 2) {
          this.showToastKey('layoutPriorityGap', 'info');
          return;
        }
        entry.priority = Math.floor((lower + upper) / 2);
        this.$nextTick(() => this.focusSegment(id));
      },
      focusSegment(id) {
        this.closePrefPopup();
        this.segmentsExpanded = true;
        this.$nextTick(() => this.focusPreference([...this.$refs.settingsBodyScroll.querySelectorAll('[data-segment]')]
          .find(el => el.dataset.segment === id)));
      },
      togglePrefEditor(event) {
        const button = event.currentTarget;
        const field = button.closest('.form-field');
        if (!field) return;
        const active = field.classList.toggle('editing-long');
        const title = this.t(active ? 'layoutCloseEditor' : 'layoutExpand');
        button.title = title;
        button.setAttribute('aria-label', title);
        button.setAttribute('aria-expanded', String(active));
        if (active) {
          field.scrollIntoView({ block:'start' });
          field.querySelector('textarea').focus({preventScroll:true});
        }
      },
      focusToolSetting(key) {
        this.prefOnlyOverrides = false;
        this.$nextTick(() => this.focusPreference(this.$refs.settingsBodyScroll?.querySelector('[data-permission="' + key + '"]')));
      },
      focusPreferenceAt(index) { this.focusPreference(this._prefAnchors?.[index]); },
      async prefNavigate(item, global = false) {
        if (this.waitMemorySave?.(() => this.prefNavigate(item, global))) return;
        if (item.id !== 'prompts' && (this.$refs?.reflectionEditor || this.$refs?.memoryRules) &&
            !await this.canLeavePrompts()) return false;
        this.prefMenu = this.prefInfo = false;
        this.closePrefPopup();
        this.prefOnlyOverrides = false;
        const key = item.id;
        if (item.app) this.activeTab = key;
        else if (key === 'memory') {
          if (this.activeTab !== 'memory' && this.activeTab !== 'memory-content' && this.selectedProfileId &&
              await this.selectMemoryProfile(this.selectedProfileId) === false) return false;
          this.memorySettingsScope = global ? 'global' : 'persona';
          this.activeTab = 'memory';
        } else if (['personal','behavior','proactive','screen','emotion','portrait'].includes(key)) {
          this.behaviorSubTab = item.global || 'portrait';
          this.activeReflectionSegTab = key === 'proactive' ? 'ase' : 'reflection';
          if (key === 'personal' || key === 'screen' || (global && item.global)) {
            this.activeTab = 'behavior';
          } else {
            this.activeTab = 'profiles';
            this.profileSubTab = 'behavior';
          }
        } else if (global && item.global) {
          this.activeTab = key;
        } else {
          this.activeTab = 'profiles';
          if (key === 'lorebook') this.openProfileLorebookTab();
          else this.profileSubTab = key;
        }
        this.$nextTick(() => { if (this.$refs.settingsBodyScroll) this.$refs.settingsBodyScroll.scrollTop = 0; });
      },
      openPrefPopup(mode) {
        this.prefQuery = '';
        this.prefMenu = this.prefInfo = false;
        this.prefPopup = mode;
        this.$nextTick(() => {
          const dialog = this.$refs.prefDialog;
          if (dialog && !dialog.open) dialog.showModal();
          this.$refs.prefInput?.focus();
        });
      },
      closePrefPopup() {
        this.$refs.prefDialog?.close();
        this.prefPopup = '';
      },
      async pickPrefProfile(id) {
        if (this.waitMemorySave?.(() => this.pickPrefProfile(id))) return;
        if (this.profileDragging || Date.now() - (this._profileDragEndAt || 0) < 300) return;
        this.closePrefPopup();
        if (this.activeTab === 'memory') {
          this.memorySettingsScope = 'persona';
          if (id !== this.memoryProfileId) this.onMemorySettingsProfileChange(id);
          return;
        }
        if (this.isMemoryBrowser) {
          if (id !== this.memoryProfileId) this.onMemoryContentProfileChange(id);
          return;
        }
        const page = this.prefPage;
        if (id !== this.selectedProfileId && await this.selectProfile(id) === false) return false;
        return this.prefNavigate(page);
      },
      async choosePrefResult(item) {
        if (this.waitMemorySave?.(() => this.choosePrefResult(item))) return;
        this.closePrefPopup();
        if (!item.tab) return this.prefNavigate(item.page);
        if (item.browser) {
          if (await (this.prefId ? this.openPrefMemory() : this.openMemoryPanel()) === false) return;
          if (item.memoryTab && this.isMemoryBrowser) {
            this.memoryActiveSubTab = item.memoryTab;
            if (item.memoryTab === 'history') this.loadChatHistory(this.memoryProfileId);
            if (item.memoryTab === 'summaries') this.loadDiaryPreview(this.memoryProfileId);
          }
        }
        else {
          if (await this.prefNavigate(item.page, item.global) === false) return;
          if (item.tab === 'behavior' && item.sub) this.behaviorSubTab = item.sub;
        }
        if (item.advanced) {
          const [section, field] = item.advanced.split('.');
          if (field) this[section][field] = true;
          else this[section] = true;
        }
        this.$nextTick(() => {
          this.prefTarget = item.id;
          this.updateOutline();
          clearTimeout(this._prefDeadline);
          this._prefDeadline = setTimeout(() => {
            if (!this.prefTarget) return;
            this.prefTarget = null;
            this.showToastKey('layoutConditional', 'info');
          }, 1600);
        });
      },
      focusPreference(el) {
        if (!el) return;
        this.prefInfo = false;
        const collapsibles = [];
        for (let n=el; n && n!==this.$refs.settingsBodyScroll; n=n.parentElement) {
          if (n.tagName === 'DETAILS') n.open = true;
          if (n.classList.contains('s-card')) n.firstElementChild?.querySelector('.pref-fold[aria-expanded="false"]')?.click();
          if (n.classList.contains('section-collapsible-body')) collapsibles.unshift(n.previousElementSibling);
        }
        for (const toggle of collapsibles) if (toggle?.getAttribute('aria-expanded') === 'false') toggle.click();
        this.$nextTick(() => {
          if (!el.isConnected || !el.getClientRects().length) {
            if (this.settingsOpen) this.showToastKey('layoutConditional', 'info');
            return;
          }
          el.scrollIntoView({ block:'center' });
          if (el.matches('input,select,button,textarea')) el.focus({preventScroll:true});
          if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches)
            el.animate?.([{backgroundColor:'var(--accent-dim)'},{backgroundColor:'transparent'}],{duration:1200});
        });
      },
      observePreferences() {
        const body = this.$refs.settingsBodyScroll;
        if (!body || !this.settingsOpen) return;
        this._outlineObserver?.disconnect();
        this._outlineObserver = new MutationObserver(() => {
          if (this._outlineFrame) return;
          this._outlineFrame = requestAnimationFrame(() => { this._outlineFrame = 0; this.updateOutline(); });
        });
        this._outlineObserver.observe(body,{childList:true,subtree:true,attributes:true,attributeFilter:['style','open']});
        this.updateOutline();
      },
      updateOutline() {
        const body = this.$refs.settingsBodyScroll;
        if (!this.settingsOpen || !body) return;
        const selector = this.activeTab === 'onboarding'
          ? '.guide-intro h3, .guide-topic > summary' : blockSelector;
        this._prefAnchors = [...body.querySelectorAll(selector)].filter(el =>
          el.getClientRects().length && el.textContent.trim());
        const titles = this._prefAnchors.map(el => {
          const label = el.cloneNode(true);
          label.querySelectorAll('select,button,input,svg,.settings-save-status').forEach(child => child.remove());
          return label.textContent.trim().replace(/\s+/g,' ').slice(0,75);
        });
        if (JSON.stringify(titles)!==JSON.stringify(this.prefSections)) this.prefSections = titles;
        if (this.prefTarget) {
          const el=body.querySelector('[data-preference="'+this.prefTarget+'"]');
          if (el) {
            this.prefTarget = null;
            this.focusPreference(el);
          }
        }
      },
      disconnectPreferences() {
        this._outlineObserver?.disconnect();
        cancelAnimationFrame(this._outlineFrame);
        clearTimeout(this._prefDeadline);
        this._outlineFrame = 0;
        this.prefTarget = null;
        this._prefAnchors = [];
      },
    },
  };
})();
