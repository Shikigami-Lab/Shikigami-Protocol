// Audio state stays out of Vue's reactive proxies. Cache only completed turns.
const VoiceMixin = {
  components: typeof VoiceSetup === "undefined" ? {} : {VoiceSetup},
  data() {
    return {
      voicePrefs: {
        live: localStorage.getItem('voice.live') !== 'false',
        interrupt: localStorage.getItem('voice.interrupt') !== 'false',
        echo: localStorage.getItem('voice.echo') !== 'false',
        noise: localStorage.getItem('voice.noise') === 'true',
        warm: localStorage.getItem('voice.warm') !== 'false',
      },
      compareEngine: 'gpt_sovits', voicePlan: 'live', voiceProbe: false, voiceTranscript: '', voiceReport: '',
      voicePreview: '', voiceBusy: false, voiceLaunching: false,
    };
  },
  computed: {
    voiceDevice() {
      return {
        desktop: this.isElectron, local: ['localhost','127.0.0.1'].includes(location.hostname),
        mic: window.isSecureContext && !!navigator.mediaDevices?.getUserMedia,
        worklet: !!window.AudioWorkletNode, playback: this.ttsEnabled,
        micButton: this.toolbarConfig.voiceInput?.enabled, liveButton: this.toolbarConfig.convMode?.enabled,
        input: !!this.sttConfig.enabled, autoStop: !!this.voiceVadEnabled,
        live: this.voicePrefs.live,
        engine: this.activeVoiceProfile.tts_engine || this.setupGuide?.tts?.active,
      };
    },
    speechServiceStatus() {
      const tts = this.setupGuide?.tts;
      if (this.voiceLaunching) return 'voiceStarting';
      if (tts?.gpt_sovits_local === false) return 'voiceExternalStatus';
      if (tts?.gpt_sovits_port_open) return 'ttsStatusRunning';
      return tts?.gpt_sovits_bundle ? 'voiceOnDemand' : 'voiceOffline';
    },
    speechServiceHint() {
      const tts = this.setupGuide?.tts;
      if (tts?.gpt_sovits_local === false) return 'voiceExternal';
      if (tts?.gpt_sovits_port_open) return 'onboardingTtsGptSoVitsOpen';
      return tts?.gpt_sovits_bundle ? 'voiceAutoHint' : 'onboardingTtsGptSoVitsClosed';
    },
    voiceLiveAvailable() {
      return this.sttConfig.silero && window.isSecureContext && !!window.AudioWorkletNode;
    },
    activeVoiceProfile() { return this.profiles.find(p => p.profile_id === this.currentSessionId) || {}; },
    effectiveVoice() {
      const p = this.activeVoiceProfile;
      const e = p.tts_engine || this.ttsForm.engine;
      if (e === 'gpt_sovits') return p.gpt_sovits_ref_audio_path || this.ttsForm.gptsovits_ref_audio_path || e;
      if (e === 'qwen3_tts' && this.ttsForm.qwen3_mode === 'voice_clone')
        return p.qwen3_tts_ref_audio_path || p.gpt_sovits_ref_audio_path || this.ttsForm.qwen3_ref_audio_path || e;
      return e;
    },
    activeVoiceEngine() {
      const key = this.activeVoiceProfile.tts_engine || this.ttsForm.engine;
      return {gpt_sovits:'GPT-SoVITS',kokoro:'Kokoro',qwen3_tts:'Qwen3-TTS',edge_tts:'Edge TTS'}[key] || this.t('optTtsNone');
    },
    voiceProfileEngine() { return this.profileForm?.tts_engine || this.ttsForm.engine; },
  },
  watch: {
    voicePrefs: { deep: true, handler(value) {
      for (const [k,v] of Object.entries(value)) localStorage.setItem('voice.' + k, String(v));
    }},
    currentSessionId(next, old) {
      if (!old || old === next) return;
      this.stopTTSPlayback();
      this.closeLiveMic();
      if (this.voiceConversationMode && next) this._startBargeInMonitor();
    },
    currentGroupId(group) {
      this.stopTTSPlayback();
      if (group && this.voiceConversationMode) this.toggleConversationMode();
      this.closeLiveMic();
    },
    voiceConversationMode(on) {
      if (on && this.ttsEnabled && this.voicePrefs.warm) this.warmVoice();
      if (!on) this.closeLiveMic();
    },
    activeTab(tab) {
      if (this.voiceProbe) this.closeLiveMic();
      this.voicePreview = '';
      if (tab === 'tts') this.loadSttConfig();
    },
    selectedProfileId() { this.voicePreview = ''; },
    ttsSubTab() { if (this.voiceProbe) this.closeLiveMic(); },
    settingsOpen(open) { if (!open && this.voiceProbe) this.closeLiveMic(); },
    'sttConfig.enabled'(on) {
      if (!on && this.voiceConversationMode) this.toggleConversationMode();
      if (!on) this.closeLiveMic();
    },
  },
  beforeUnmount() { this.closeLiveMic(); this.stopTTSPlayback(); },
  methods: {
    async voiceSetupAction(action) {
      if (action === 'playback') {
        this.ttsEnabled = true;
        return;
      }
      if (action === 'refresh') return Promise.all([this.loadSetupGuide(), this.loadSttConfig()]);
      if (action === 'launcher' && this.isElectron && !this.uiPrefsShowLauncher && !this.uiPrefsSaving) {
        this.uiPrefsShowLauncher = true;
        return this.saveUiPrefsLauncher();
      }
      if (!['stt','tts','conversation'].includes(action)) return;
      this.ttsSubTab = action;
      this.activeTab = 'tts';
      if (action === 'stt') this.loadSttConfig();
    },
    voiceConstraints() {
      return {audio:{ echoCancellation:this.voicePrefs.echo, noiseSuppression:this.voicePrefs.noise, channelCount:1 }};
    },
    closeLiveMic() {
      const mic = this._liveMic;
      if (!mic) return;
      this._liveMic = null;
      clearTimeout(mic.timer);
      mic.socket?.close();
      mic.node?.disconnect();
      mic.stream?.getTracks().forEach(t => t.stop());
      mic.ctx?.close().catch(() => {});
      this.voiceRecording = this.voiceProbe = false;
      if (!mic.probe) this.voiceTranscript = '';
    },
    async openLiveMic(probe = false, playback = false) {
      if (this._liveMic) return true;
      if (probe) this.voiceReport = this.t('statusRecognizing');
      const mic = Vue.markRaw({probe});
      this._liveMic = mic;
      this.voiceProbe = probe;
      if (probe) this.voicePreview = '';
      this.voiceTranscript = '';
      const fail = () => {
        if (this._liveMic !== mic) return;
        this.closeLiveMic();
        this.voiceReport = this.t('voiceMicFail');
        this.showToast?.(this.voiceReport, 'error');
        if (!probe && this.voiceConversationMode) this.toggleConversationMode();
      };
      try {
        mic.ctx = new AudioContext({sampleRate:16000});
        await mic.ctx.resume();
        await mic.ctx.audioWorklet.addModule('js/voice-pcm.js');
        if (this._liveMic !== mic) return false;
        const stream = await navigator.mediaDevices.getUserMedia(this.voiceConstraints());
        if (this._liveMic !== mic) { stream.getTracks().forEach(t => t.stop()); return false; }
        mic.stream = stream;
        const params = new URLSearchParams({lang:this.voiceInputLang, pause:this.voiceSilenceTimeoutMs, limit:this.voiceMaxDurationMs});
        const ws = mic.socket = new WebSocket(getWsUrl() + '/ws/stt?' + params);
        mic.timer = setTimeout(fail, 15000);
        ws.onerror = ws.onclose = fail;
        // The recognizer may still be loading when the first word starts.
        // Keep at most 15 s of PCM in memory until the socket is ready.
        const pending = [];
        mic.node = new AudioWorkletNode(mic.ctx, 'voice-frames');
        mic.ctx.createMediaStreamSource(stream).connect(mic.node);
        mic.node.connect(mic.ctx.destination);
        mic.node.port.onmessage = ev => {
          if (this._liveMic !== mic) return;
          if (!mic.ready) {
            if (pending.length >= 470) { fail(); return; }
            pending.push(ev.data);
          } else if (ws.readyState === WebSocket.OPEN) {
            if (ws.bufferedAmount > 512000) { fail(); return; }
            ws.send(ev.data);
          }
        };
        ws.onmessage = e => {
          if (this._liveMic !== mic) return;
          const {type,text} = JSON.parse(e.data);
          if (type === 'ready') {
            clearTimeout(mic.timer);
            mic.ready = true;
            for (const frame of pending) ws.send(frame);
            pending.length = 0;
            if (probe) {
              this.voiceReport = this.t('statusListening');
              mic.timer = setTimeout(() => {
                this.closeLiveMic();
                this.voiceReport = this.t('voiceNoSpeech');
              }, 20000);
            } else this.setStatus('statusListening');
            return;
          }
          if (type === 'speech') {
            // An overheard sound must never cancel a running agent task.
            mic.ignore = !probe && (this.settingsOpen || (this.isStreaming && this.agentChatContext?.runKey) ||
              ((this.isStreaming || this.voiceBusy || this.isPlayingAudio) && !this.voicePrefs.interrupt));
            if (!probe && !mic.ignore) {
              if (this.isPlayingAudio || this.voiceBusy) this.stopTTSPlayback();
              if (this.isStreaming) mic.aborting = this.abortChat();
              this.voiceRecording = true;
            }
          }
          if (mic.ignore) return;
          if (type === 'partial' || type === 'final') this.voiceTranscript = text;
          if (type !== 'final') return;
          if (probe) {
            this.closeLiveMic();
            if (text && playback) this.previewVoice(this.currentSessionId);
            this.voiceReport = text ? this.t('voiceHeard') : this.t('voiceNoSpeech');
          } else {
            this.voiceRecording = false;
            this.voiceTranscript = '';
            this.submitVoice(mic, text);
          }
        };
        return true;
      } catch (_) { fail(); return false; }
    },
    async submitVoice(mic, text) {
      if (!text || !this.voiceConversationMode) return;
      if (mic.aborting) { await mic.aborting; mic.aborting = null; }
      if (this._liveMic !== mic || !this.voiceConversationMode) return;
      if (this.inputText.trim() || this.isStreaming || this.settingsOpen || this.currentGroupId) {
        this.voiceTranscript = text;
        this.showToast?.(this.t('voiceNotSent') + ' ' + text, 'warning');
        return;
      }
      this.inputText = text;
      await this.sendMessage();
    },
    warmVoice() {
      this.connectTTS();
      const ws = this._ttsWs;
      const send = () => {
        if (this.voiceConversationMode && this.ttsEnabled && ws === this._ttsWs)
          ws.send(JSON.stringify({op:'warm'}));
      };
      if (ws?.readyState === WebSocket.OPEN) send();
      else ws?.addEventListener('open', send, {once:true});
    },
    voiceCacheKey(text, profile) {
      return JSON.stringify([profile || this.currentSessionId, text.trim()]);
    },
    startVoiceTurn(profile, preview = false) {
      this.stopTTSPlayback();
      this.connectTTS();
      const ws = this._ttsWs;
      if (!ws) return null;
      const state = Vue.markRaw({ id:String(++this._voiceSequence), profile, ws, preview,
        at:performance.now(), sources:new Set(), frames:[], ready:Promise.resolve(), time:0, rate:0 });
      this._speechTurn = state;
      this.petFeed?.track(state, profile);
      this.voiceBusy = true;

      this.voicePacket(state, {op:'start', profile_id:profile || this.currentSessionId});
      return state;
    },
    voicePacket(state, packet) {
      if (!state || state !== this._speechTurn) return;
      const send = () => {
        if (state === this._speechTurn && state.ws.readyState === WebSocket.OPEN)
          state.ws.send(JSON.stringify({...packet,turn:state.id}));
      };
      if (state.ws.readyState === WebSocket.OPEN) send();
      else state.ws.addEventListener('open', send, {once:true});
    },
    receiveVoice(event) {
      const state = this._speechTurn;
      if (!state) return;
      if (typeof event.data === 'string') {
        const meta = JSON.parse(event.data);
        if (meta.turn !== state.id) return;
        if (meta.type === 'starting') {
          this.showToastKey?.('voiceStarting', 'info');
        } else if (meta.type === 'audio') {
          state.rate = meta.rate;
          this._audioTurnId = meta.turn;
        } else if (meta.type === 'done') {
          state.ready.then(() => { state.done = true; this.finishVoice(state); });
        } else if (meta.type === 'error') this.voiceFailed(state, meta.code);
      } else if (this._audioTurnId === state.id && event.data.byteLength) {
        this.queueVoice(state, {data:event.data, rate:state.rate});
      }
    },
    queueVoice(state, frame) {
      state.frames.push(frame);
      state.ready = state.ready.then(async () => {
        if (state !== this._speechTurn) return;
        const ctx = this._audioCtx;
        if (ctx.state === 'suspended') await ctx.resume();
        let buffer;
        if (frame.rate) {
          const samples = new Int16Array(frame.data);
          buffer = ctx.createBuffer(1, samples.length, frame.rate);
          const channel = buffer.getChannelData(0);
          for (let i=0; i<samples.length; i++) channel[i] = samples[i] / 32768;
        } else buffer = await ctx.decodeAudioData(frame.data.slice(0));
        if (state !== this._speechTurn) return;
        const source = ctx.createBufferSource();
        source.buffer = buffer;
        source.connect(ctx.destination);
        source.onended = () => {
          state.sources.delete(source);
          this.petFeed?.ended(state);
          this.finishVoice(state);
        };
        state.sources.add(source);
        const start = Math.max(state.time, ctx.currentTime + 0.015);
        source.start(start);
        this.petFeed?.scheduled(state, source, start);
        state.time = start + buffer.duration;
        this.isPlayingAudio = true;
        if (state.preview && !state.first) {
          state.first = Math.round(performance.now() - state.at + 15);
          this.voicePreview = this.t('voiceFirst') + ' ' + state.first + ' ms';
        }
      }).catch(() => this.voiceFailed(state));
    },
    voiceErrorKey(code) {
      return ({voice_unreachable:'voiceUnreachable', voice_start_failed:'voiceStartFailed',
        voice_port_changed:'voicePortChanged', voice_start_timeout:'voiceStartTimeout',
        voice_local_only:'voiceLocalOnly'})[code] || 'ttsTestFail';
    },
    voiceFailed(state, code) {
      if (state !== this._speechTurn) return;
      this.voicePreview = this.t(this.voiceErrorKey(code));
      this.stopTTSPlayback();
      this.showToast?.(this.voicePreview, 'error');
      this.resumeLegacyVoice();
    },
    finishVoice(state) {
      if (state !== this._speechTurn || !state.done || state.sources.size) return;
      this._speechTurn = null;
      this.isPlayingAudio = this.voiceBusy = false;
      if (state.cacheKey && state.frames.length) {
        const key = state.cacheKey;
        this._ttsCache[key] = state.frames;
        this._ttsCacheOrder = this._ttsCacheOrder.filter(k => k !== key);
        this._ttsCacheOrder.push(key);
        if (this._ttsCacheOrder.length > 10) delete this._ttsCache[this._ttsCacheOrder.shift()];
      }
      this.resumeLegacyVoice();
    },
    resumeLegacyVoice() {
      if (this.voiceConversationMode && !this._liveMic && !this.voiceRecording &&
          !this.isStreaming && this.sttConfig.enabled && this.currentSessionId) this._startVoiceRecording();
    },
    async compareVoice() {
      const p = this.profileForm;
      const payload = this.buildTtsSavePayload();
      const ref = p.gpt_sovits_ref_audio_path || p.qwen3_tts_ref_audio_path;
      const text = p.gpt_sovits_ref_audio_path ? p.gpt_sovits_ref_text : p.qwen3_tts_ref_text;
      if (!ref) return;
      payload.engine = this.compareEngine;
      if (this.compareEngine === 'qwen3_tts') {
        payload.qwen3_mode = 'voice_clone';
        payload.qwen3_model_id = 'models/Qwen-Qwen3-TTS-12Hz-1.7B-Base';
        payload.qwen3_ref_audio_path = ref;
        payload.qwen3_ref_text = text;
      } else {
        payload.gptsovits_ref_audio_path = ref;
        payload.gptsovits_prompt_text = text;
      }
      await this.testTTSVoice(payload);
    },
    async previewVoice(profile) {
      this.voicePreview = this.t('ttsTestTesting');
      if (this.profileWriteSnapshots?.has(profile)) {
        await this.flushSettingsWrite('profile:' + profile);
        if (this.profileWriteSnapshots.has(profile)) {
          this.voicePreview = this.t('settingsSaveFailed');
          return;
        }
      }
      const turn = this.startVoiceTurn(profile, true);
      this.voicePacket(turn, {op:'text',text:this.t('voiceSample')});
      this.voicePacket(turn, {op:'finish'});
    },
    // Send only complete speech. Keep potentially unfinished markup for the
    // final server-side preprocessor, never speak tool events or draft JSON.
    speakChat(context, text, final) {
      if (!this.ttsEnabled || this.currentGroupId) return;
      const rest = text.slice(context.spoken || 0);
      let chunk = rest;
      if (!final) {
        if (context.runKey) return;
        // Mask complete roleplay asides before looking for a sentence boundary.
        // Preserve offsets, including surrogate pairs. Never split inside markup.
        const speech = rest.replace(/（[^（）]*）|【[^【】]*】|\([^()]*\)|\*[^*]+\*/g, x => ' '.repeat(x.length));
        const boundary = /[。！？!?\n][。！？!?…”’」』»"'\r\n]*/.exec(speech);
        if (!boundary) return;
        const end = boundary.index + boundary[0].length;
        if (/[`*<>|（(【{\[]/.test(speech.slice(0, end))) return;
        // The next token may close a quote. Only hold a quoted boundary
        // at the very end of the buffer; final delivery always flushes it.
        if (end === speech.length && /[。！？!?…]$/.test(speech) &&
            /[“‘「『«"][^”’」』»"]*$/.test(speech)) return;
        chunk = rest.slice(0, end);
      }
      // Advance in the original text even when a late delimiter has no audio.
      context.spoken = (context.spoken || 0) + chunk.length;
      const speakable = /[\p{L}\p{N}]/u.test(chunk);
      if (!context.voice && speakable) context.voice = this.startVoiceTurn(context.sessionId);
      if (!context.voice || context.voice !== this._speechTurn) return;
      if (speakable) this.voicePacket(context.voice, {op:'text',text:chunk});
      if (final) {
        context.voice.cacheKey = this.voiceCacheKey(text,context.sessionId);
        this.voicePacket(context.voice, {op:'finish'});
      }
    },
  },
};
