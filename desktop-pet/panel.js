'use strict';

function quickPanel(host, $, input, tr, profile) {
  const recent = $('recent'), note = $('note'), mic = $('mic');
  const control = action => host.control(action, profile());
  const history = $('history'), last = $('last'), answer = $('answer');
  let image = '', serial = 0, saved, recording = false;
  let expanded = false, loaded = false;
  function showAnswer(text) {
    answer.textContent = text || '';
    answer.scrollTop = 0;
    last.hidden = expanded || !text;
  }
  function showHistory(open) {
    expanded = open;
    recent.hidden = !open;
    last.hidden = open || !answer.textContent;
    history.setAttribute('aria-expanded', String(open));
    if (open) recent.scrollTop = recent.scrollHeight;
    localize();
  }
  history.onclick = () => { showHistory(!expanded); input.focus(); };
  $('clear').onclick = () => { showAnswer(''); input.focus(); };
  function refresh() {
    $('send').disabled = input.readOnly || recording || (!input.value.trim() && !image);
  }
  function localize() {
    for (const [id,label] of [
      ['history',expanded ? tr('收起记录','Hide history') : tr('最近消息','Recent messages')],
      ['clear',tr('关闭回复','Dismiss reply')], ['send',tr('发送','Send')],
      ['mic',recording ? tr('结束录音','Finish recording') : tr('语音输入','Dictate')],
      ['back',tr('收起','Collapse')], ['interrupt',tr('中断','Stop')],
      ['attachment',tr('移除图片','Remove image')], ['dismiss',tr('关闭','Dismiss')],
    ]) {
      $(id).title = label;
      $(id).setAttribute('aria-label',label);
    }
    recent.dataset.empty = tr('暂无消息','No messages yet');
    input.placeholder = tr('输入消息…','Message…');
    input.setAttribute('aria-label', tr('输入消息','Message'));
    input.title = tr('Enter 发送，Shift+Enter 换行，可粘贴或拖入图片','Enter to send, Shift+Enter for a new line. Paste or drop an image.');
    if (note.dataset.lang !== document.documentElement.lang) {
      note.textContent = recording ? tr('正在录音…','Listening…') : '';
      note.dataset.lang = document.documentElement.lang;
    }
    refresh();
  }
  input.addEventListener('input',refresh);
  function attach(url) {
    serial++;
    image = url;
    refresh();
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
    localize();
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
    refresh, localize, answer:showAnswer,
    get image() { return image; },
    open() {
      control('open');
      localize();
    },
    close() {
      control('close');
      recent.replaceChildren();
      loaded = false;
      showAnswer('');
      showHistory(false);
      feedback('idle');
    },
    sent() {
      saved = { text:input.value, image };
      showAnswer('');
      attach('');
      input.value = '';
      input.focus();
    },
    event(e) {
      if (e.type === 'bubble') {
        saved = null;
        if (!$('compose').hidden) showAnswer(e.text);
      }
      if (e.type === 'activity') $('interrupt').hidden = !['speaking','thinking','working'].includes(e.value);
      if (e.type === 'feedback') { feedback(e.value); refresh(); }
      if (e.type === 'dictation' && !$('compose').hidden) {
        input.value = [input.value,e.text].filter(Boolean).join(' ');
        refresh();
        input.focus();
      }
      if (e.type === 'recent' && !$('compose').hidden) {
        const bottom = recent.scrollHeight - recent.clientHeight - recent.scrollTop < 24;
        const latest = e.items.at(-1);
        const previous = recent.lastElementChild;
        // When floating bubbles are off, replies still belong in the open chat.
        if (loaded && latest?.role === 'assistant' && previous?.className === 'user') {
          showAnswer(latest.text);
          saved = null;
        }
        loaded = true;
        recent.replaceChildren(...e.items.map(m => {
          const line = document.createElement('div');
          line.className = m.role;
          line.textContent = m.text;
          return line;
        }));
        if (expanded && bottom) {
          const end = recent.lastElementChild;
          recent.scrollTop = end && end.offsetHeight > recent.clientHeight
            ? end.offsetTop : recent.scrollHeight;
        }
      }
    },
  };
}
