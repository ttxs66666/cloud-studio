// Page <-> native bridge. In the app, messages go through WebView2; opened in an
// ordinary browser (design preview), window.Mock answers instead.
(function () {
  const webview = window.chrome && window.chrome.webview;
  const listeners = Object.create(null);
  const pending = new Map();
  let sequence = 0;

  class BridgeError extends Error {}

  function emit(name, data) {
    (listeners[name] || []).forEach((listener) => {
      try { listener(data); } catch (error) { console.error(error); }
    });
  }

  if (webview) {
    webview.addEventListener('message', (event) => {
      const message = event.data;
      if (!message || typeof message !== 'object') return;
      if (message.type === 'reply') {
        const entry = pending.get(message.id);
        if (!entry) return;
        pending.delete(message.id);
        if (message.ok) entry.resolve(message.data);
        else entry.reject(new BridgeError(message.error || '操作未完成，请重试。'));
      } else if (message.type === 'event') {
        emit(message.name, message.data);
      }
    });
  }

  function call(cmd, args) {
    if (!webview) return window.Mock.call(cmd, args || {}, emit);
    return new Promise((resolve, reject) => {
      const id = ++sequence;
      pending.set(id, { resolve, reject });
      webview.postMessage({ id, cmd, args: args || {} });
      setTimeout(() => {
        if (!pending.has(id)) return;
        pending.delete(id);
        reject(new BridgeError('操作超时，请重试。'));
      }, 90000);
    });
  }

  window.Bridge = {
    native: !!webview,
    call,
    send(cmd, args) { call(cmd, args).catch(() => {}); },
    on(name, listener) { (listeners[name] = listeners[name] || []).push(listener); },
    emit
  };
})();
