// Both the pre-launch installer and the in-app guide consume /api/setup/status.
// Choosing a goal only changes the checklist, never the saved speech engines.
(function (root) {
  function planVoice(setup, goal, device) {
    if (!setup || !['live', 'input', 'output'].includes(goal)) return [];
    const items = [];
    const add = (label, ready, note, action) => items.push({label, ready: !!ready, note, action});
    const bundle = id => (setup.bundles || []).find(b => b.id === id);
    if (goal !== 'output') {
      const runtime = setup.sherpa_onnx_installed;
      const model = setup.sherpa_sense_voice_ready;
      add('voiceNeedInput', runtime && model, !runtime ? 'voiceRuntimeMissing' :
        !model ? 'voiceModelMissing' : 'voiceInputFilesReady', !runtime ? 'runtime' : !model ? 'model' : '');
      if (goal === 'live') {
        const vad = bundle('silero_vad');
        const present = setup.silero_installed ?? vad?.installed;
        add('voiceNeedVad', present, present ? 'voiceVadPresent' : 'voiceVadMissing',
          present ? '' : vad?.direct_url ? 'vad' : 'advanced');
      }
      if (device) {
        const mic = device.mic && (goal !== 'live' || device.worklet);
        const enabled = setup.stt_enabled && device.input;
        const toolbar = device.micButton !== false && (goal !== 'live' || device.liveButton !== false);
        const auto = goal !== 'live' || (device.live && device.autoStop);
        add('voiceNeedMic', mic && enabled && toolbar && auto,
          !mic ? 'voiceNeedSecure' : !enabled ? 'voiceEnableInput' :
          !toolbar ? 'voiceToolbarHint' : !auto ? 'voiceEnableLive' : 'voiceMicCheck', !mic ? '' : !enabled ? 'stt' : !toolbar ? '' : !auto ? 'conversation' : '');
      }
    }
    if (goal !== 'input') {
      const tts = setup.tts || {};
      const engine = device?.engine || tts.active;
      const status = {
        gpt_sovits: tts.gpt_sovits_port_open ? 'voicePortReady' :
          (tts.gpt_sovits_bundle && device?.local !== false) ? 'voiceOnDemand' : '',
        edge_tts: 'voiceOnlineReader',
        kokoro: tts.kokoro_installed && tts.kokoro_models_ready && 'voiceLocalReader',
        qwen3_tts: setup.qwen_tts_installed && tts.qwen3_model_ready && 'voiceLocalReader',
      };
      const note = Object.hasOwn(status,engine) && status[engine];
      const name = {gpt_sovits:'GPT-SoVITS',edge_tts:'Edge TTS',kokoro:'Kokoro',qwen3_tts:'Qwen3-TTS'}[engine];
      add('voiceNeedOutput', note, note || (name ? 'voiceCheckReader' : 'voiceChooseReader'),
        note ? '' : device ? 'tts' : 'advanced');
      items.at(-1).engine = name;
      if (device && device.playback === false) {
        add('voiceAutomatic', false, 'voicePlaybackOff', 'playback');
      }
    }
    return items;
  }

  const component = {
    props: ['setup','goal','device','busy','translate','launcherEnabled'],
    emits: ['action','update:goal'],
    mounted() {
      this.panel = this.$el.closest('details');
      this.panel?.addEventListener('toggle', this.reveal);
    },
    beforeUnmount() { this.panel?.removeEventListener('toggle', this.reveal); },
    computed: {
      rows() { return planVoice(this.setup,this.goal,this.device); },
      missing() { return this.rows.filter(row => !row.ready); },
      needsFiles() { return this.missing.some(row => ['runtime','model','vad','advanced'].includes(row.action)); },
    },
    methods: {
      reveal() {
        if (this.panel?.open) this.panel.scrollIntoView({block:'start'});
      },
      tr(key) { return this.translate(key); },
      actions(row) {
        if (!row.action) return [];
        if (this.device) {
          if (row.action === 'playback') return [['playback','voiceEnablePlayback']];
          return ['stt','tts','conversation'].includes(row.action) ? [[row.action,'voiceConfigure']] : [];
        }
        if (row.action === 'runtime') return [['runtime','voiceInstallRuntime']];
        if (row.action === 'model') {
          const data = (this.setup.bundles || []).find(b => b.id === 'sherpa_sense_voice');
          return [...(data?.repo_id ? [['model','voiceGetModel']] : []),
            ...(data?.modelscope_repo_id && this.setup.modelscope_installed ? [['mirror','onboardingBtnModelScope']] : []),
            ['pick','voicePickExisting']];
        }
        if (row.action === 'vad') return [['vad','voiceGetVad']];
        return [['advanced','voiceAdvanced']];
      },
    },
    template: `
      <section class="voice-setup">
        <label class="voice-goal">
          <strong>{{ tr('voiceChoose') }}</strong>
          <select class="form-select" :value="goal" :disabled="busy" @change="$emit('update:goal',$event.target.value)">
            <option value="live">{{ tr('voiceGoalLive') }}</option>
            <option value="input">{{ tr('voiceGoalInput') }}</option>
            <option value="output">{{ tr('voiceGoalOutput') }}</option>
            <option value="text">{{ tr('voiceText') }}</option>
            <option value="custom">{{ tr('voiceAdvanced') }}</option>
          </select>
        </label>
        <p v-if="goal==='text'" class="form-hint">{{ tr('voiceNoExtras') }}</p>
        <template v-else-if="goal!=='custom'">
          <p class="form-hint" role="status">{{ tr(missing.length ? 'voiceMissing' : device ? 'voiceTryNow' : 'voiceFinishInApp') }}</p>
          <ul class="voice-checks">
            <li v-for="row in rows" :key="row.label" :class="{ready:row.ready}">
              <app-icon :name="row.ready?'circle-check':'circle'" :size="16"></app-icon>
              <div><strong>{{ tr(row.label) }}<span v-if="row.engine"> · {{ row.engine }}</span></strong>
                <p>{{ tr(row.note) }}</p>
              </div>
              <div class="voice-check-actions" v-if="actions(row).length">
                <button v-for="[op,label] in actions(row)" :key="op" type="button" class="s-btn s-btn-small s-btn-secondary"
                  :disabled="busy" @click="$emit('action',op)">{{ tr(label) }}</button>
              </div>
            </li>
          </ul>
          <p v-if="device && needsFiles" class="form-hint">{{ tr(!device.desktop ? 'guideBrowser' : launcherEnabled ? 'voiceUseLauncher' : 'voiceOfferLauncher') }}</p>
          <div v-if="device" class="voice-check-actions">
            <button v-if="device.desktop && needsFiles && !launcherEnabled" type="button" class="s-btn s-btn-small s-btn-primary"
              :disabled="busy" @click="$emit('action','launcher')">{{ tr('voiceEnableLauncher') }}</button>
            <button type="button" class="s-btn s-btn-small" :class="missing.length?'s-btn-secondary':'s-btn-primary'"
              :disabled="busy" @click="$emit('action',goal==='live'?'conversation':goal==='input'?'stt':'tts')">
              {{ tr(goal==='live'?'voiceGuideTest':goal==='input'?'ttsSubTabStt':'ttsSubTabTts') }}
            </button>
            <button type="button" class="s-btn s-btn-small s-btn-secondary" :disabled="busy"
              @click="$emit('action','refresh')">{{ tr('onboardingRefresh') }}</button>
          </div>
          <p class="form-hint">{{ tr(device ? 'voiceGuideScope' : 'voiceWizardScope') }}</p>
        </template>
      </section>`,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = {planVoice,component};
  else root.VoiceSetup = component;
})(globalThis);
