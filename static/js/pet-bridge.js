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

    // The isolated window has no access to the app stylesheet or preferences.
    // Send only the resolved design tokens, including custom bubble sizing.
    const root = document.documentElement;
    let observer;
    function appearance() {
      if (disposed || !root || typeof getComputedStyle !== 'function') return;
      const css = getComputedStyle(root);
      const tokens = {};
      for (const name of ['bg-app','bg-panel','bg-bubble-user','bg-bubble-ai','border','bubble-user-border',
        'accent','accent-hover','accent-dim','text-primary','text-secondary','red','font-size-bubble',
        'bubble-max-width','fs-base','fs-md','fs-sm','font-ui','radius-md','radius-xl','shadow-1']) {
        const value = css.getPropertyValue('--' + name).trim();
        if (value) tokens[name] = value;
      }
      emit('appearance', { locale:app.locale, tokens });
    }
    if (root && typeof MutationObserver !== 'undefined') {
      observer = new MutationObserver(appearance);
      observer.observe(root, { attributes:true, attributeFilter:['data-theme','style','lang'] });
    }
    this.$watch(() => app.locale, appearance);
    function sync() {
      appearance();
      emit('active');
      if (!enabled()) return;
      if (snapshot) emit('state', snapshot);
      startMeter(app._speechTurn);
      activity(true);
      emit('voice', { level });
    }

    let panel = false, clip = null;
    function closePanel() {
      panel = false;
      const recording = clip?.recording;
      clip = null;
      if (recording && app.voiceRecording) app._stopVoiceRecording();
    }
    function recent() {
      if (!panel || !enabled()) return;
      const items = app.messages.slice(-20).filter(m => m.session_id === profileId &&
        ['user','assistant'].includes(m.role) && m.content && !m._streaming && !m.partial && !m.is_command)
        .map(m => ({ role:m.role, text:String(m.content).slice(0,5000) }));
      emit('recent', { items });
    }
    async function panelAction(action) {
      if (action === 'close') return closePanel();
      if (!enabled()) return;
      if (action === 'open') { panel = true; recent(); activity(true); return; }
      if (!panel) return;
      if (action === 'stop') {
        if (app._speechTurn && turns.has(app._speechTurn)) app.stopTTSPlayback();
        if (app.agentOwnTaskActive || (app.isStreaming && app.agentChatIsVisible(app.agentChatContext))) await app.abortChat();
        return;
      }
      if (action !== 'mic') return;
      if (clip) {
        if (clip.recording && app.voiceRecording) app._stopVoiceRecording();
        return;
      }
      if (!app.sttConfig?.enabled || !app.toolbarConfig?.voiceInput?.enabled ||
          app.voiceRecording || app.voiceConversationMode || app._liveMic || app.isStreaming) {
        emit('feedback', { value:'unavailable' }); return;
      }
      const ticket = clip = {
        recording:true,
        current:() => clip === ticket && panel && enabled(),
        async finish(blob) {
          if (!ticket.current()) return;
          ticket.recording = false;
          emit('feedback', { value:'processing' });
          let text = '';
          try { if (blob?.size) text = await app._sendAudioToStt(blob, true); }
          finally {
            if (ticket.current()) {
              clip = null;
              app.statusText = app.t('statusReady');
              emit('feedback', { value:text ? 'idle' : 'empty' });
              if (text) emit('dictation', { text });
            }
          }
        },
      };
      emit('feedback', { value:'recording' });
      await app._startVoiceRecording(ticket);
    }
    function switchView(id) {
      closePanel();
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
      if (message.type === 'panel' && message.profileId === profileId) return panelAction(message.action);
      if (message.type !== 'send') return;
      const { profileId: target, text: original } = message;
      const ack = (ok, reason) => emit('sent', { profileId: target, text: original, ok, ...(reason && { reason }) });
      const text = typeof original === 'string' ? original.trim() : '';
      if (!enabled() || target !== profileId || (!text && !message.image) || text.startsWith('/')) return ack(false);
      if (app.outOfSyncWithServer || (app._sseSessionId && app._sseSessionId !== target)) return ack(false, 'session');
      if (app.voiceRecording || clip) return ack(false, 'recording');
      if (app.isStreaming || app.composeAssistBusy || lastSend?.pending) return ack(false, 'busy');
      if (!message.image && lastSend?.text === text && Date.now() - lastSend.at < 1000) return ack(false, 'duplicate');

      // sendMessage allocates its context before the first await.
      // Acknowledge admission now, never retry or wait for a generated response.
      const send = lastSend = { text, at: Date.now(), pending: true };
      const previous = app.agentChatContext;
      let accepted = false;
      try {
        const result = app.sendMessage({ petText: text, petImage: message.image });
        const context = app.agentChatContext;
        accepted = app.agentChatContext !== previous && app.agentChatContext?.sessionId === target;
        if (accepted) ack(true);
        await result;
        if (accepted && lastSend === send && app.agentChatIsVisible(context) && !context.petComplete) {
          emit('feedback', { value:'failed' });
        }
      } catch (_) {
        // The chat owns error reporting after admission.
      } finally {
        send.pending = false;
        if (!accepted) {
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

    this.$watch(() => app.messages.slice(-20).map(m => [m.session_id,m.content,m.partial,m._streaming]), recent);
    this.$watch(selected, switchView, { immediate: true, flush: 'sync' });
    this.$watch(() => [app.isStreaming, app.agentOwnTaskActive, app._aseStreaming,
      app.voiceRecording, app.voiceProbe], () => activity());
    const unsubscribe = host.onCommand(command);
    this.petFeed.dispose = () => {
      observer?.disconnect();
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
