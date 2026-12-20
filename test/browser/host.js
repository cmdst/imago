// Test-only adapter around the external Dashboard's original message handlers.
// No Vue app/build or AstrBot credentials are needed; only these two API actions run.
(() => {
  const iframe = document.querySelector('iframe');
  const iframeRef = {value: iframe};
  const pluginName = {value: 'imago_fusion'};
  const allowed = new Set([
    'providers', 'providers/save', 'providers/rename', 'providers/test', 'providers/toggle',
    'quotas', 'quotas/save', 'personas', 'personas/create', 'personas/delete',
    'detail', 'upload', 'delete', 'preview', 'rebuild', 'summary', 'tasks', 'task-image',
    'references/update', 'references/auto-tag',
    'settings', 'settings/save', 'prompts', 'models/test',
    'finished', 'finished/thumbnail', 'finished/add', 'finished/update', 'finished/auto-tag', 'finished/delete',
    'playground/preview-prompt', 'playground/generate',
    'playground/presets', 'playground/presets/thumbnail', 'playground/presets/auto-tag',
    'playground/presets/save', 'playground/presets/delete', 'tasks/detail',
  ]);
  const apiPrefix = '/api/v1/plugins/extensions/imago_fusion/';
  const stats = Object.create(null);
  const bump = key => { stats[key] = (stats[key] || 0) + 1; };
  window.fixtureCount = (method, endpoint, status) => stats[`${method}:${endpoint}:${status}`] || 0;

  async function http(method, path, {params = {}, body} = {}) {
    const endpoint = path.slice(apiPrefix.length);
    if (!path.startsWith(apiPrefix) || !allowed.has(endpoint)) throw new Error('Unsupported fixture endpoint');
    const url = new URL(path, window.location.origin);
    for (const [key, value] of Object.entries(params)) url.searchParams.set(key, String(value));
    const options = {method, redirect: 'error'};
    if (body !== undefined) {
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(body);
    }
    bump(`${method}:${endpoint}:0`);
    const result = await fetch(url, options);
    bump(`${method}:${endpoint}:${result.status}`);
    const response = {data: await result.json()};
    if (!result.ok) throw Object.assign(new Error('Plugin fixture HTTP error'), {response});
    return response;
  }
  const axios = {
    get: (path, options) => http('GET', path, options),
    post: (path, body) => http('POST', path, {body}),
  };

  // @fixture:dashboard-contract

  function sendIframeContext() {
    postToIframe({kind: 'context', context: {
      pluginName: pluginName.value, pageName: 'webui', pageTitle: iframe.title,
      target: 'plugin_page', locale: 'zh-CN', isDark: false,
    }});
  }
  window.fixtureOpaque = () => iframeMessageOrigin === 'null' && iframe.contentDocument === null;
  window.addEventListener('message', handleWindowMessage);
  iframe.addEventListener('load', sendIframeContext);
  iframe.src = '/pages/index.html?theme=light';
})();
