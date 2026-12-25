// One top-layer dialog for the SPA and the standalone installer. Never queue approvals.
(() => {
  let active;
  function show(owner, message, context, notice, options = {}) {
    if (active && !notice) return Promise.resolve(false);
    active?.cancel();
    const root = owner.$root || owner;
    const locale = owner.locale || root.locale || root.wizardUiLocale;
    const en = locale === 'en';
    const snapshot = () => [
      root.currentSessionId, root.currentGroupId, root.selectedProfileId, root.memoryProfileId,
      root.memoryViewGeneration, root.settingsOpen, root.activeTab, root.profileSubTab,
      ...(context?.() || []),
    ];
    const initial = snapshot();
    const current = () => !owner.$?.isUnmounted &&
      snapshot().every((value, i) => Object.is(value, initial[i]));
    const origin = document.activeElement;
    const dialog = document.createElement('dialog');
    dialog.className = 'app-dialog';
    dialog.setAttribute('role', 'alertdialog');
    dialog.setAttribute('aria-labelledby', 'app-dialog-title');
    dialog.setAttribute('aria-describedby', 'app-dialog-message');
    const title = document.createElement('h2');
    title.id = 'app-dialog-title';
    title.textContent = options.title || (notice ? (en ? 'Error' : '操作失败') : (en ? 'Confirm action' : '确认操作'));
    const body = document.createElement('p');
    body.id = 'app-dialog-message';
    body.textContent = message;
    const actions = document.createElement('div');
    dialog.append(title, body, actions);
    return new Promise(resolve => {
      let unwatch;
      const cancel = () => finish(false);
      const observer = new MutationObserver(() => {
        if (!dialog.isConnected || owner.$?.isUnmounted) cancel();
      });
      function finish(approved) {
        if (active?.cancel !== cancel) return;
        active = null;
        unwatch?.();
        observer.disconnect();
        window.removeEventListener('pagehide', cancel);
        dialog.close();
        dialog.remove();
        if (origin?.isConnected) origin.focus?.({preventScroll:true});
        resolve(approved && current());
      }
      function button(label, primary, click) {
        const el = document.createElement('button');
        el.type = 'button';
        el.className = 's-btn ' + (primary ? (options.danger ? 's-btn-danger' : 's-btn-primary') : 's-btn-secondary');
        el.textContent = label;
        el.onclick = click;
        actions.append(el);
      }
      if (!notice) button(en ? 'Cancel' : '取消', false, cancel);
      button(notice ? (en ? 'Close' : '关闭') : options.action || (en ? 'Confirm' : '确认'), true, () => finish(true));
      actions.firstChild.autofocus = true;
      dialog.oncancel = e => { e.preventDefault(); cancel(); };
      dialog.onclose = cancel;
      dialog.onclick = e => {
        if (e.target !== dialog) return;
        const r = dialog.getBoundingClientRect();
        if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) cancel();
      };
      dialog.onkeydown = e => {
        e.stopPropagation();
        if (e.isComposing) return;
        if (e.key === 'Escape') { e.preventDefault(); cancel(); }
        if (e.key === 'Tab') {
          e.preventDefault();
          (document.activeElement === actions.firstChild ? actions.lastChild : actions.firstChild).focus();
        }
      };
      active = {cancel};
      window.addEventListener('pagehide', cancel);
      document.body.append(dialog);
      observer.observe(document.body, {childList:true, subtree:true});
      // Sync observation also invalidates an A → B → A switch within one Vue tick.
      unwatch = owner.$watch?.(current, valid => { if (!valid) cancel(); }, {flush:'sync'});
      dialog.showModal();
    });
  }
  window.AppDialog = {
    ask: (owner, message, context, options) => show(owner, message, context, false, options),
    error: (owner, message) => show(owner, message, null, true),
  };
})();
