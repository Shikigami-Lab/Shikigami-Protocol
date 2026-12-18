// View-only state for the conversation navigation and the shared right column.
// Message streaming, workspace ownership and group persistence stay with the app.
const ConversationLayoutMixin = {
  data() {
    return {
      moreActions: false, railQuery: '', railSearching: false, fileQuery: '', inviteQuery: '',
      detailOpen: window.innerWidth > 1000, detailTab: 'overview',
      detailMember: '', groupTab: 'members', groupSaving: false,
      channelDrafts: new Map(), lastLines: new Map(),
    };
  },
  computed: {
    activityWeek() {
      const daily = this.userActivity.daily || [];
      const peak = Math.max(1,...daily.map(day => day.count));
      return {
        active: daily.filter(day => day.count > 0).length,
        days: daily.map(day => ({ ...day, height: day.count / peak * 100,
          label: day.date.slice(5).replace('-', '/') })),
      };
    },
    detailVisible() {
      return this.detailOpen && !this.agentWorkspaceOpen && !!(this.currentSessionId || this.currentGroupId);
    },
    detailModal() { return this.detailVisible && this.agentDrawerNarrow; },
    detailGroup() { return !!this.currentGroupId && !this.detailMember; },
    detailTarget() { return this.currentGroupId ? this.detailMember : this.currentSessionId; },
    detailName() {
      if (this.detailGroup || !this.currentGroupId) return this.mainTitle;
      return this.participantName(this.currentGroup?.participants?.find(p => p.profile_id === this.detailMember));
    },
    detailAvatar() {
      return this.currentGroupId ? this.roleAvatar(this.detailMember) : this.currentSessionAvatar;
    },
    detailTabs() {
      return this.detailGroup ? [
        ['members', this.t('layoutMembers')], ['rules', this.t('layoutRules')], ['records', this.t('groupSettingsChatHistory')],
      ] : [
        ['overview', this.t('layoutOverview')], ['status', this.t('statusPanelTitle')],
        ['cadence', this.t('layoutActivity')], ['ase', this.t('layoutAwareness')],
      ];
    },
    visibleWorkspaceFiles() {
      const q = this.fileQuery.toLowerCase().trim();
      return this.agentWorkspaceFiles.filter(f => !q || [f.path, f.description,
        this.t('agentWorkspaceCategory_' + this.agentWorkspaceFileMetadata(f).category)]
        .some(x => x?.toLowerCase().includes(q))).sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned));
    },
    railMatches() {
      const q = this.railQuery.trim().toLowerCase();
      if (!q || !this.railSearching) return [];
      const hits = [];
      for (let i=this.messages.length-1;i>=0 && hits.length<20;i--) {
        const m=this.messages[i];
        if (!['user','assistant'].includes(m.role) || !m.content) continue;
        if (!this.currentGroupId && m.session_id !== this.currentSessionId) continue;
        const at=m.content.toLowerCase().indexOf(q);
        if (at !== -1) hits.push({ index:i, text:m.content.slice(Math.max(0,at-14),at+60) });
      }
      return hits;
    },
    railGroups() {
      return this.sortedGroups.filter(g => this.matchesRail(g.display_name || g.group_id));
    },
    railSessions() {
      return this.sessions.filter(s => this.matchesRail(s.display_name || s.id, s.id));
    },
    inviteCandidates() {
      const q = this.inviteQuery.trim().toLowerCase();
      return this.groupSettingsInviteProfiles.filter(p => (p.display_name || p.profile_id).toLowerCase().includes(q));
    },
    draftChannel() {
      return this.currentGroupId ? 'group:' + this.currentGroupId : this.currentSessionId ? 'single:' + this.currentSessionId : '';
    },
    lastVisibleLine() {
      if (!this.currentSessionId || this.currentGroupId) return '';
      const m = this.messages.findLast(item => item.session_id === this.currentSessionId &&
        ['assistant','user'].includes(item.role) && !item.partial && !item.is_command && item.content);
      return (m?.content || '').slice(0, 96).replace(/\s+/g, ' ').trim();
    },
  },
  watch: {
    lastVisibleLine(line) {
      if (this.currentSessionId && !this.currentGroupId) this.lastLines.set(this.currentSessionId, line);
    },
    draftChannel(next, previous) {
      // Only unsent text and images are scoped here. Never transfer tool continuations.
      if (previous) {
        if (this.inputText || this.pendingScreenshot) this.channelDrafts.set(previous, {
          text: this.inputText, image: this.pendingScreenshot, kind: this.pendingImageType,
        });
        else this.channelDrafts.delete(previous);
      }
      const draft = this.channelDrafts.get(next);
      this.inputText = draft?.text || '';
      this.pendingScreenshot = draft?.image || null;
      this.pendingImageType = draft?.kind || 'screenshot';
      this.channelDrafts.delete(next);
      this.moreActions = false;
      this.railQuery = '';
      this.railSearching = false;
      this.detailMember = this.fileQuery = this.inviteQuery = '';
      this.groupTab = 'members';
      this.showGroupSettingsModal = this.confirmingDeleteGroup = false;
      this.groupSaving = false;
      this.groupSettingsRecordList = [];
      this.groupSettingsRecordSearchResults = [];
      this.groupSettingsInviteProfiles = [];
      this.groupSettingsRecordLoading = false;
      this.groupSettingsRecordFilter = this.groupSettingsRecordSearchQuery = '';
      this._groupEditToken = null;
      this.currentStatus = { available_emotions: [] };
      this.userActivity = {};
      this.aseStatus = {};
      this.editAffinityDelta = 0;
      this.setDetailTab('overview');
      if (this.agentDrawerNarrow) this.detailOpen = false;
    },
    agentWorkspaceOpen(open) {
      this.fileQuery = '';
      if (open) {
        if (this.agentDrawerNarrow) this.detailOpen = false;
        this.setDetailTab('overview');
        if (this.sidebarMobile) this.sidebarOpen = false;
      }
    },
    agentDrawerNarrow(narrow) {
      if (narrow && this.detailOpen) this.closeDetails(false);
    },
    sidebarOpen(open) {
      if (open && this.sidebarMobile && this.detailVisible) this.closeDetails(false);
    },
    showGroupSettingsModal(open) {
      if (!open) {
        this._groupEditToken = null;
        this.groupTab = 'members';
        this.confirmingDeleteGroup = false;
      }
    },
  },
  methods: {
    activityTime(seconds) {
      return new Date(seconds * 1000).toLocaleString(this.locale, { dateStyle:'medium',timeStyle:'short' });
    },
    layoutEmotion(id) {
      if (this.locale === 'en') return String(id || '').replaceAll('_',' ');
      const labels = { calm:'平静', joyful:'开心', gentle:'温柔', excited:'兴奋', confident:'自信',
        grateful:'感激', nostalgic:'怀旧', thoughtful:'沉思', dreamy:'遐想', concerned:'担忧',
        playful_teasing:'俏皮', sad:'难过', disappointed:'失望', angry:'生气', sarcastic:'讽刺',
        vulnerable:'脆弱', tired:'疲惫' };
      return Object.hasOwn(labels, id) ? labels[id] : id;
    },
    shortMessageTime(ts) {
      const time = Number(ts);
      const date = new Date(Number.isFinite(time) ? time * (time > 1e12 ? 1 : 1000) : ts);
      if (Number.isNaN(date.valueOf())) return this.formatMsgTime(ts);
      const day = date.toDateString() === new Date().toDateString() ? {} : { month:'short', day:'numeric' };
      return date.toLocaleString(this.locale === 'zh' ? 'zh-CN' : 'en', { ...day, hour:'2-digit', minute:'2-digit', hour12:false });
    },
    matchesRail(name, id) {
      const q = this.railQuery.toLowerCase().trim();
      return !q || String(name).toLowerCase().includes(q) || !!(id && this.lastLines.get(id)?.toLowerCase().includes(q));
    },
    jumpToMessage(index) {
      const channel = this.draftChannel;
      const message = this.messages[index];
      if (!message) return;
      this.msgDisplayCount = Math.max(this.msgDisplayCount, this.messages.length - index);
      if (this.sidebarMobile) this.closeSidebar();
      this.$nextTick(() => {
        if (this.draftChannel !== channel || this.messages[index] !== message) return;
        const row = this.$refs.messagesArea?.querySelector('[data-message-index="' + index + '"]');
        row?.scrollIntoView({block:'center'});
        if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches)
          row?.animate?.([{backgroundColor:'var(--accent-dim)'},{backgroundColor:'transparent'}],{duration:1300});
      });
    },
    toggleRailSearch() {
      this.railSearching = !this.railSearching;
      this.railQuery = '';
      if (this.railSearching) this.$nextTick(() => this.$refs.railInput?.focus());
    },
    roleAvatar(id) { return this.sessions.find(s => s.id === id)?.avatar || ''; },
    groupNameColor(sender) {
      const i = this.currentGroup?.participants?.findIndex(p => this.participantName(p) === sender);
      return i >= 0 ? 'speaker-' + (i % 4) : '';
    },
    participantName(p) {
      return p?.name?.trim() || this.sessions.find(s => s.id === p?.profile_id)?.display_name || p?.profile_id || '';
    },
    setDetailTab(tab) {
      this.detailTab = tab;
      this.showStatusPanel = tab === 'status';
      this.showCadencePanel = tab === 'cadence';
      if (this.showAsePanel !== (tab === 'ase')) this.toggleAsePanel();
      if (tab === 'status') this.fetchStatus();
      if (tab === 'cadence') this.fetchUserActivity();
    },
    openDetails() {
      if (this.agentWorkspaceOpen) this.closeAgentWorkspace({ restoreFocus: false });
      if (this.sidebarMobile) this.sidebarOpen = false;
      this.detailOpen = true;
      if (this.agentDrawerNarrow) this.$nextTick(() => this.$refs.detailClose?.focus());
    },
    closeDetails(focus = true) {
      this.detailOpen = false;
      this.setDetailTab('overview');
      if (focus) this.$nextTick(() => this.$refs.detailToggle?.focus());
    },
    detailFocus(e) {
      if (!this.detailModal) return;
      const list = this.settingsDialogControls(this.$refs.detailPanel);
      if (!list.length) return;
      if (document.activeElement === (e.shiftKey ? list[0] : list.at(-1))) {
        e.preventDefault();
        (e.shiftKey ? list.at(-1) : list[0]).focus();
      }
    },
    chooseDetail(tab) {
      if (!this.detailGroup) return this.setDetailTab(tab);
      this.groupTab = tab;
      if (tab !== 'members' && !this.showGroupSettingsModal) this.openGroupSettings();
    },
    inspectMember(id) {
      if (!id || !this.currentGroup?.participants?.some(p => p.profile_id === id)) return;
      this.openDetails();
      this.detailMember = this.selectedStatusProfileId = this.selectedCadenceProfileId = id;
      this.currentStatus = {};
      this.userActivity = {};
      this.aseStatus = {};
      this.setDetailTab('overview');
      this.fetchStatus();
      this.fetchAseStatus();
    },
    returnToMembers() {
      this.setDetailTab('overview');
      this.detailMember = '';
      this.groupTab = 'members';
    },
    editGroupMember(id) {
      if (!this.showGroupSettingsModal) this.openGroupSettings();
      const p = this.groupSettingsParticipants.find(m => m.profile_id === id);
      if (p) p.muted = !p.muted;
    },
    async openDetailPreferences(tab) {
      const id = this.detailTarget;
      if (!id) return;
      this.openSettings();
      this.activeTab = 'profiles';
      this.profileSubTab = tab;
      if (!this.profiles.some(p => p.profile_id === id)) await this.loadProfiles();
      if (this.settingsOpen && id === this.detailTarget && this.activeTab === 'profiles' &&
          this.profiles.some(p => p.profile_id === id) && this.selectedProfileId !== id) this.selectProfile(id);
    },
  },
};
