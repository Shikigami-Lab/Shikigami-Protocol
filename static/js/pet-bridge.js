// The chat owns all generation and playback. Only project its current view into IPC.
const PetBridgeMixin = {
  mounted() {
    const host = typeof window !== 'undefined' && window.electronAPI?.pet;
    if (!host?.emit || !host.onCommand || typeof host.getSettings !== 'function') return;
    const app = this;
    const selected = () => app.currentGroupId ? '' : app.currentSessionId || '';
    let profileId = '', settings, snapshot, lastActivity, lastSend, disposed = false;
    let turns = new WeakSet();
    const starts = new WeakMap();
    let playback, timer, level = 0;
    const options = () => settings?.profiles?.[profileId];
    const enabled = () => !disposed && profileId && profileId === selected() &&
      settings?.enabled && options()?.enabled !== false;

    function emit(type, fields = {}) {
      try { host.emit({ type, profileId, ...fields }); }
      catch (_) { /* A closing desktop window must not interrupt chat or audio. */ }
    }

    function activity(force = false) {
      if (!enabled()) return;
      let value = 'idle';
      if (playback && app._audioCtx?.state === 'running') value = 'speaking';
      else if (app.agentOwnTaskActive) value = 'working';
      else if (app._aseStreaming || (app.isStreaming && app.agentChatIsVisible(app.agentChatContext))) value = 'thinking';
      else if (app.voiceRecording && !app.voiceProbe) value = 'listening';
      if (force || lastActivity !== value) emit('activity', { value });
      lastActivity = value;
    }

    function silence() {
      if (timer != null) clearInterval(timer);
      timer = playback = null;
      level = 0;
      if (profileId && settings?.enabled && options()?.enabled !== false) emit('voice', { level });
    }

    // Read the already decoded PCM at the audio clock, never at packet arrival.
    // No second destination, audio context, microphone or analyser is needed.
    function sample() {
      if (!playback) return;
      if (!enabled() || playback !== app._speechTurn || !playback.sources.size) {
        silence();
        activity();
        return;
      }
      const ctx = app._audioCtx;
      let next = 0;
      if (ctx?.state === 'running') {
        for (const source of playback.sources) {
          const buffer = source.buffer;
          const offset = ctx.currentTime - starts.get(source);
          if (!buffer?.getChannelData || !(offset >= 0 && offset < buffer.duration)) continue;
          const pcm = buffer.getChannelData(0);
          const from = Math.floor(offset * buffer.sampleRate);
          const end = Math.min(pcm.length, from + Math.ceil(buffer.sampleRate * 0.02));
          let sum = 0;
          for (let i = from; i < end; i++) sum += pcm[i] * pcm[i];
          next = Math.min(1, Math.sqrt(sum / Math.max(1, end - from)) * 4);
          break;
        }
      }
      activity();
      // Sustained vowels must refresh the renderer's stale-audio timeout.
      if (next > 0 || next !== level) emit('voice', { level: next });
      level = next;
    }

    function startMeter(turn) {
      if (!enabled() || !turns.has(turn) || turn !== app._speechTurn || !turn.sources.size || playback === turn) return;
      playback = turn;
      timer = setInterval(sample, 32);
      activity();
    }

    function sync() {
      emit('active');
      if (!enabled()) return;
      if (snapshot) emit('state', snapshot);
      startMeter(app._speechTurn);
      activity(true);
      emit('voice', { level });
    }

    function switchView(id) {
      if (profileId) {
        silence();
        emit('reset');
      }
      app._statusRequest = null;
      app._aseStreaming = false;
      app._aseStreamBuf = '';
      profileId = id;
      turns = new WeakSet();
      snapshot = lastActivity = lastSend = null;
      sync();
    }

    async function command(message) {
      if (disposed || !message) return;
      if (message.type === 'sync') return sync();
      if (message.type === 'settings') {
        if (enabled() && (!message.settings?.enabled || message.settings.profiles?.[profileId]?.enabled === false)) {
          silence();
          emit('reset');
        }
        settings = message.settings;
        sync();
        return;
      }
      if (message.type !== 'send') return;
      const { profileId: target, text: original } = message;
      const ack = ok => emit('sent', { profileId: target, text: original, ok });
      const text = typeof original === 'string' ? original.trim() : '';
      if (!enabled() || target !== profileId || app.outOfSyncWithServer ||
          (app._sseSessionId && app._sseSessionId !== target) ||
          app.isStreaming || app.inputText || app.pendingScreenshot || app.agentContinueRunId ||
          app.composeAssistOpen || app.voiceRecording || app.settingsOpen ||
          !text || text.startsWith('/') || lastSend?.pending ||
          (lastSend?.text === text && Date.now() - lastSend.at < 1000)) return ack(false);

      // sendMessage consumes input and allocates its context before the first await.
      // Acknowledge admission now, never retry or wait for a generated response.
      const send = lastSend = { text, at: Date.now(), pending: true };
      const previous = app.agentChatContext;
      let accepted = false;
      try {
        app.inputText = text;
        if (selected() !== target || lastSend !== send || app.inputText !== text) return;
        const result = app.sendMessage();
        accepted = app.agentChatContext !== previous && app.agentChatContext?.sessionId === target;
        if (accepted) ack(true);
        await result;
      } catch (_) {
        // The chat owns error reporting after admission.
      } finally {
        send.pending = false;
        if (!accepted) {
          if (selected() === target && app.inputText === text) app.inputText = '';
          if (lastSend === send) lastSend = null;
          ack(false);
        }
      }
    }

    this.petFeed = {
      status(id) {
        if (!profileId || id !== profileId || selected() !== id) return;
        // Copy just the display values, never Vue proxies or the full status.
        const emotionLayers = app.emotionLayers.map(({ emotion, intensity }) => ({ emotion, intensity }));
        snapshot = { emotionLayers, energy: app.energyPct };
        if (enabled()) emit('state', snapshot);
      },
      bubble(id, text) {
        if (enabled() && id === profileId && options()?.bubble !== false && text?.trim()) {
          emit('bubble', { text: text.trim() });
        }
      },
      reset(id) {
        if (!enabled() || id !== profileId) return;
        silence();
        emit('reset');
        if (snapshot) emit('state', snapshot);
        activity(true);
      },
      track(turn, profile) {
        if (!turn.preview && profileId && (profile ?? selected()) === profileId && selected() === profileId) turns.add(turn);
      },
      scheduled(turn, source, start) {
        if (!turns.has(turn)) return;
        starts.set(source, start);
        startMeter(turn);
      },
      ended(turn, cancelled = false) {
        if (!turns.has(turn)) return;
        if (cancelled) this.reset(profileId);
        else if (playback === turn && !turn.sources.size) {
          silence();
          activity();
        }
      },
    };

    this.$watch(selected, switchView, { immediate: true, flush: 'sync' });
    this.$watch(() => [app.isStreaming, app.agentOwnTaskActive, app._aseStreaming,
      app.voiceRecording, app.voiceProbe], () => activity());
    const unsubscribe = host.onCommand(command);
    this.petFeed.dispose = () => {
      switchView('');
      disposed = true;
      unsubscribe?.();
    };
    Promise.resolve().then(() => host.getSettings()).then(cfg => {
      if (!disposed && !settings && cfg) return command({ type: 'settings', settings: cfg });
    }).catch(() => {});
  },
  beforeUnmount() {
    this.petFeed?.dispose();
    this.petFeed = null;
  },
};
