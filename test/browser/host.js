// Loopback parent for the api:get/api:post slice of PluginViewFrame.vue.
// Leave the actual iframe SDK unmodified. Store only counters, never payloads.
(() => {
  const iframe = document.querySelector('iframe');
  const channel = 'astrbot-plugin-page';
  const origin = window.location.origin;
  const allowed = new Set([
    'providers', 'providers/save', 'providers/rename',
    'quotas', 'quotas/save', 'personas', 'personas/create', 'personas/delete',
    'detail', 'upload', 'delete', 'preview', 'rebuild', 'summary', 'tasks', 'task-image',
  ]);
  const stats = Object.create(null);
  window.fixtureCount = (method, endpoint, status) => stats[`${method}:${endpoint}:${status}`] || 0;
  let iframeMessageOrigin = null;
  window.fixtureOpaque = () => iframeMessageOrigin === 'null' && iframe.contentDocument === null;

  function post(payload) {
    const target = iframeMessageOrigin && iframeMessageOrigin !== 'null' ? iframeMessageOrigin : '*';
    iframe.contentWindow.postMessage({channel, ...payload}, target);
  }
  function sendContext() {
    post({kind: 'context', context: {target: 'plugin_page', locale: 'zh-CN', isDark: false}});
  }
  async function request(message) {
    const {requestId, endpoint, action} = message;
    const reply = (ok, payload) => post({kind: 'response', requestId, ok, ...(ok ? {data: payload} : {error: payload})});
    if (!requestId || !allowed.has(endpoint) || !['api:get', 'api:post'].includes(action)) {
      reply(false, 'Unsupported fixture request');
      return;
    }
    const url = new URL('/api/v1/plugins/extensions/imago_fusion/' + endpoint, origin);
    const method = action === 'api:get' ? 'GET' : 'POST';
    const started = `${method}:${endpoint}:0`;
    stats[started] = (stats[started] || 0) + 1;
    const options = {method, redirect: 'error'};
    if (method === 'GET') {
      for (const [key, value] of Object.entries(message.params || {})) url.searchParams.set(key, String(value));
    } else {
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(message.body || {});
    }
    try {
      const http = await fetch(url, options);
      const key = `${method}:${endpoint}:${http.status}`;
      stats[key] = (stats[key] || 0) + 1;
      const response = {data: await http.json()};
      if (!http.ok || response.data?.status === 'error') {
        reply(false, response.data?.message || 'Plugin request failed');
        return;
      }
      reply(true, response.data?.data ?? response.data);
    } catch {
      reply(false, 'Plugin request failed');
    }
  }
  window.addEventListener('message', (event) => {
    if (event.source !== iframe.contentWindow || (event.origin !== origin && event.origin !== 'null')) return;
    if (iframeMessageOrigin && event.origin !== iframeMessageOrigin) return;
    iframeMessageOrigin = event.origin;
    const message = event.data;
    if (message?.channel !== channel) return;
    if (message.kind === 'ready') sendContext();
    if (message.kind === 'request') void request(message);
  });
  iframe.addEventListener('load', sendContext);
  iframe.src = '/pages/index.html';
})();
