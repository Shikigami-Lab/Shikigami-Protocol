'use strict';

function quickPanel(host, $, input, tr, profile) {
  const recent = $('recent'), note = $('note'), mic = $('mic');
  const control = action => host.control(action, profile());
  let image = '', serial = 0, saved, recording = false;
  function attach(url) {
    serial++;
    image = url;
    $('attachment').hidden = !url;
    if (url) $('thumb').src = url;
    else $('thumb').removeAttribute('src');
  }
  function select(file) {
    if (!file || input.readOnly) return;
    if (!/^image\/(png|jpeg|webp)$/.test(file.type) || file.size > 8*1024*1024 || !file.size) {
      note.textContent = tr('请使用 8 MB 以内的 PNG、JPEG 或 WebP','Use PNG, JPEG or WebP up to 8 MB');
      return;
    }
    const reader = new FileReader(), n = ++serial;
    reader.onload = () => {
      if (serial !== n || input.readOnly) return;
      attach(reader.result);
      note.textContent = '';
      input.focus();
    };
    reader.readAsDataURL(file);
  }
  $('attachment').onclick = () => { if (!input.readOnly) attach(''); };
  window.addEventListener('dragover', e => e.preventDefault());
  window.addEventListener('drop', e => {
    e.preventDefault();
    if (e.dataTransfer.files.length) {
      if ($('compose').hidden) openInput();
      select(e.dataTransfer.files[0]);
    }
  });
  input.onpaste = e => {
    if (e.clipboardData.files.length) { e.preventDefault(); select(e.clipboardData.files[0]); }
  };
  mic.onclick = () => control('mic');
  $('interrupt').onclick = () => control('stop');
  function feedback(value) {
    recording = value === 'recording';
    mic.classList.toggle('active', recording);
    mic.textContent = recording ? tr('结束','Done') : tr('语音','Mic');
    const hints = {
      recording:tr('正在录音…','Listening…'), processing:tr('识别中…','Transcribing…'),
      unavailable:tr('请检查语音输入设置，或等当前操作结束','Check voice settings or wait until idle'),
      empty:tr('未识别到语音，请检查麦克风和语音服务','Check microphone and transcription service'),
      failed:tr('未收到完整回复，请核对聊天记录','No complete reply. Check chat history.'),
    };
    note.textContent = hints[value] || '';
    if (value === 'failed' && saved && !input.value && !image) {
      input.value = saved.text;
      attach(saved.image);
    }
    if (value === 'failed') saved = null;
  }
  return {
    get image() { return image; },
    open() {
      control('open');
      mic.textContent = tr('语音','Mic');
      $('interrupt').textContent = tr('中断','Stop');
      input.placeholder = tr('输入消息，粘贴或拖入图片','Message, paste or drop image');
    },
    close() {
      control('close');
      recent.replaceChildren();
      recent.hidden = true;
      feedback('idle');
    },
    sent() {
      saved = { text:input.value, image };
      attach('');
      input.value = '';
      input.focus();
    },
    event(e) {
      if (e.type === 'bubble') saved = null;
      if (e.type === 'activity') $('interrupt').hidden = !['speaking','thinking','working'].includes(e.value);
      if (e.type === 'feedback') feedback(e.value);
      if (e.type === 'dictation' && !$('compose').hidden) {
        input.value = [input.value,e.text].filter(Boolean).join(' ');
        input.focus();
      }
      if (e.type === 'recent' && !$('compose').hidden) {
        const bottom = recent.scrollHeight - recent.clientHeight - recent.scrollTop < 24;
        recent.replaceChildren(...e.items.map(m => {
          const line = document.createElement('div');
          line.className = m.role;
          line.textContent = m.text;
          return line;
        }));
        recent.hidden = !e.items.length;
        if (bottom) recent.scrollTop = recent.scrollHeight;
      }
    },
  };
}
