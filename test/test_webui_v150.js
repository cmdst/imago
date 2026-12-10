'use strict';
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { createContext, runInContext } = require('node:vm');

// Current Studio, not a historical app: tests drive its delegated handlers.
// test/browser/run.cjs covers these panels in the real opaque iframe.
const filename = join(__dirname, '../pages/webui/app.js');
const source = readFileSync(filename, 'utf8');
const png = { success: true, mime_type: 'image/png', base64_data: 'AAAA' };
const view = (item) => JSON.parse(JSON.stringify(item));
const defer = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };

function boot({ get = () => ({}), post = () => ({ success: true }) } = {}) {
  const calls = [], selectors = new Map();
  function element() {
    let text = '';
    const classes = new Set();
    return {
      style: {}, dataset: {}, listeners: {}, value: '', hidden: false,
      attributes: {}, appended: [],
      classList: {
        contains: name => classes.has(name),
        add: name => classes.add(name),
        remove: name => classes.delete(name),
        toggle(name, force = !classes.has(name)) { if (force) classes.add(name); else classes.delete(name); return force; },
      },
      set textContent(value) { text = String(value); }, get textContent() { return text; },
      get innerHTML() { return this.html ?? text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); },
      set innerHTML(value) { this.html = String(value); },
      addEventListener(type, fn) { this.listeners[type] = fn; },
      querySelector() { return null; }, querySelectorAll() { return []; },
      setAttribute(name, value) { this.attributes[name] = value; },
      removeAttribute(name) { delete this.attributes[name]; delete this[name]; },
      focus() { document.activeElement = this; },
      append(child) { this.appended.push(child); },
    };
  }
  function el(selector) { if (!selectors.has(selector)) selectors.set(selector, element()); return selectors.get(selector); }
  const window = {
    addEventListener() {},
    AstrBotPluginPage: {
      ready: () => new Promise(() => {}), // 每个测试自己控制读写，避免初始化抢占。
      apiGet(endpoint, data) { calls.push(['GET', endpoint, view(data)]); return get(endpoint, data); },
      apiPost(endpoint, data) { calls.push(['POST', endpoint, view(data)]); return post(endpoint, data); },
    },
  };
  const document = {
    querySelector: el, querySelectorAll: () => [], createElement: element, body: element(),
    addEventListener() {},
  };
  const ctx = createContext({ window, document, URL, setTimeout() {} });
  runInContext(source, ctx, { filename });
  // bind exactly the production handlers, without running unrelated Playground
  // rendering or trying to mock custom selects and SDK handshake in Node.
  runInContext('bindControls()', ctx);
  const ui = window.__imagoWebui;
  ui.state.view = 'tasks';
  const click = (panel, dataset, parents = {}) => {
    const target = { dataset, closest: selector => parents[selector] ?? target };
    return el(panel).listeners.click({ target });
  };
  const answerConfirmation = (input) => {
    assert.equal(el('#modal-backdrop').classList.contains('open'), true);
    if (input !== undefined) el('#modal-input').value = input;
    return click('#modal-confirm', {});
  };
  return { ...ui, calls, el, click, answerConfirmation };
}

test('任务请求限制 30 条；并行取两张缩略图，刷新淘汰旧结果；点击才取原图', async () => {
  const slow = defer();
  const task = i => ({ task_id: `task-${i}`, output_name: i < 2 ? 'a.png' : '', state: 'succeeded', output_count: 1 });
  let loads = 0;
  const ui = boot({ get: (path, params) => {
    if (path === 'tasks') return { success: true, tasks: ++loads === 1 ? Array.from({ length: 35 }, (_, i) => task(i)) : [] };
    if (params.task_id === 'task-0' && params.size === 'thumb') return slow.promise;
    return png;
  } });
  const root = ui.el('#task-list');
  const firstThumb = ui.el('#task-list [data-task-preview="0"]');
  const first = ui.loadTasks();
  await new Promise(setImmediate);
  assert.equal(ui.state.tasks.length, 30);
  const firstTask = ui.state.tasks[0], secondTask = ui.state.tasks[1];
  assert.deepEqual(ui.calls, [
    ['GET', 'tasks', { limit: 30 }],
    ['GET', 'task-image', { task_id: 'task-0', name: 'a.png', size: 'thumb' }],
    ['GET', 'task-image', { task_id: 'task-1', name: 'a.png', size: 'thumb' }],
  ]);
  await ui.click('#task-list', { taskPreview: '1' });
  assert.deepEqual(ui.calls.at(-1), ['GET', 'task-image', { task_id: 'task-1', name: 'a.png', size: 'full' }]);
  assert.equal(ui.el('#lightbox-image').hidden, false);
  assert.match(root.innerHTML, /无交付图像/);
  // Closing the image viewer and refreshing tasks are separate Studio actions.
  await ui.click('#lightbox-close', {});
  await ui.loadTasks();
  assert.equal(ui.el('#lightbox-backdrop').classList.contains('open'), false);
  assert.match(ui.el('#task-status').textContent, /还没有任务/);
  slow.resolve(png);
  await first;
  assert.equal(firstThumb.innerHTML, '');
  assert.equal(ui.state.taskThumbs.has(firstTask), false, 'a stale thumbnail does not populate the cache');
  assert.equal(ui.state.taskThumbs.has(secondTask), true, 'an on-time thumbnail reached the cache');
});

test('参考缩略图并行；换人格后不消费过时卡片，也不提交迟到原图', async () => {
  const slowThumb = defer(), slowFull = defer();
  const ui = boot({ get: (path, params) => {
    if (path === 'detail') return { success: true, source: 'persona', references: params.persona_id === 'A' ? [{ name: 'x.png' }, { name: 'y.png' }] : [] };
    if (params.size === 'full') return slowFull.promise;
    return params.filename === 'x.png' ? slowThumb.promise : png;
  } });
  ui.state.current = 'A';
  const render = ui.loadPersonaDetail();
  await new Promise(setImmediate);
  assert.deepEqual(ui.calls.slice(1), ['x.png', 'y.png'].map(filename => ['GET', 'preview', { persona_id: 'A', filename, size: 'thumb' }]));
  slowThumb.resolve(png);
  await render;
  assert.equal(ui.state.galleryPersona, 'A');
  const full = ui.click('#gallery', { previewReference: 'x.png' });
  assert.deepEqual(ui.calls.at(-1), ['GET', 'preview', { persona_id: 'A', filename: 'x.png', size: 'full' }]);
  ui.state.current = 'B';
  const switched = ui.loadPersonaDetail();
  await ui.click('#gallery', { previewReference: 'x.png' });
  await switched;
  assert.equal(ui.calls.filter(([, path, args]) => path === 'preview' && args.size === 'full').length, 1);
  slowFull.resolve(png);
  await full;
  assert.equal(ui.state.galleryPersona, 'B');
  assert.equal(ui.el('#lightbox-backdrop').classList.contains('open'), false);
  assert.equal(ui.el('#lightbox-image').src, undefined);
  assert.match(ui.el('#gallery').innerHTML, /尚无参考图/);
});

test('只删除本地角色；创建后立即可上传，删除当前角色后选回宿主人格', async () => {
  const local = '本地角色 A';
  let created = false;
  const ui = boot({
    get: (path, { persona_id: id }) => path === 'personas'
      ? { success: true, personas: created ? [{ id: 'host' }, { id: local }] : [{ id: 'host' }], sources: { host: 'persona', [local]: 'local' } }
      : { success: true, source: id === 'host' ? 'persona' : 'local', references: [] },
    post(path) { created = path === 'personas/create'; return { success: true, persona_id: local }; },
  });
  await ui.loadPersonas();
  assert.equal(ui.el('#delete-persona').hidden, true);
  await ui.click('#delete-persona', {});
  assert.equal(ui.calls.filter(([method]) => method === 'POST').length, 0);
  const creating = ui.click('#btn-open-create-persona', {});
  await ui.answerConfirmation(` ${local} `);
  await creating;
  assert.equal(ui.state.current, local);
  assert.match(ui.el('#persona-cards').innerHTML, /data-pid="本地角色 A" aria-pressed="true"/);
  // Studio enables Upload once the new local persona has a picked file.
  assert.equal(ui.el('#upload').disabled, true);
  await ui.el('#reference-files').listeners.change({ target: { files: [{}] } });
  assert.equal(ui.el('#upload').disabled, false);
  assert.equal(ui.el('#delete-persona').hidden, false);
  const deleting = ui.click('#delete-persona', {});
  await ui.answerConfirmation();
  await deleting;
  assert.deepEqual(ui.calls.filter(([method]) => method === 'POST'), [
    ['POST', 'personas/create', { name: local }], ['POST', 'personas/delete', { persona_id: local }],
  ]);
  assert.equal(ui.state.current, 'host');
  assert.equal(ui.el('#delete-persona').hidden, true);
});

test('停用节点仍显示；独立改名不发 Key 或 URL，之后换域仍须重填；普通删除保留显式回执入口', async () => {
  const old = { id: 'old', enabled: false, api_type: 'openai_image', base_url: 'https://old.invalid/v1', api_keys_configured: true };
  const snapshot = item => ({ providers: [item], chat_providers: [], catalog: { api_types: [], groups: [] } });
  const ui = boot({ post: () => ({ success: true, data: snapshot({ ...old, id: 'new' }) }) });
  ui.applySnapshot(snapshot(old));
  assert.match(ui.el('#provider-list').innerHTML, /已停用/);
  assert.match(ui.el('#provider-list').innerHTML, /data-field="id"[^>]*readonly/);
  assert.match(ui.el('#provider-list').innerHTML, /删除该节点/);
  const row = { '.provider-node': { dataset: { index: '0' } } };
  const rename = async id => {
    const pending = ui.click('#provider-list', { providerRename: '0' }, row);
    await ui.answerConfirmation(id);
    await pending;
  };
  ui.state.dirty = true;
  await rename('new');
  assert.equal(ui.calls.length, 0);
  ui.state.dirty = false;
  await rename('new/alias');
  assert.equal(ui.calls.length, 0);
  await rename('new');
  assert.deepEqual(ui.calls, [['POST', 'providers/rename', { id: 'old', new_id: 'new' }]]);
  const node = ui.state.providers[0];
  assert.equal(node.api_keys_configured, true);
  assert.equal(node.base_url_saved, 'https://old.invalid/v1');
  ui.syncProviderField({ dataset: { field: 'base_url' }, value: 'https://other.invalid/v1', closest: () => ({ ...row['.provider-node'], querySelector: () => null, classList: { toggle() {} } }) });
  await ui.saveProviderConfig();
  assert.match(ui.el('#toast-wrap').appended.at(-1).textContent, /目标主机已变更/);
  assert.equal(ui.calls.length, 1, 'cross-origin save does not POST the saved key');
  const removing = ui.click('#provider-list', { providerDelete: '0' }, row);
  await ui.answerConfirmation();
  await removing;
  assert.deepEqual(view(ui.buildProviderPayload().deleted_provider_ids), ['new']);
  assert.equal(ui.calls.length, 1, '界面删节点只标记，按保存才写入');
});

test('删除临时回退节点保留停用的存储主节点，恢复后仍是主节点', async () => {
  const ui = boot();
  const a = { id: 'a', api_type: 'astrbot_native', astrbot_provider_id: 'x', enabled: false, complete: true };
  const b = { id: 'b', api_type: 'astrbot_native', astrbot_provider_id: 'x', enabled: true, complete: true, primary: true };
  const snapshot = rows => ({ providers: rows, primary_provider_id: rows.find(row => row.primary)?.id || '', stored_primary_provider_id: 'a', stored_primary_node_id: 'a', chat_providers: [], catalog: { api_types: [], groups: [] } });
  ui.applySnapshot(snapshot([a, b]));
  const removing = ui.click('#provider-list', { providerDelete: '1' }, { '.provider-node': { dataset: { index: '1' } } });
  await ui.answerConfirmation();
  await removing;
  const payload = view(ui.buildProviderPayload());
  assert.deepEqual(payload.deleted_provider_ids, ['b']);
  assert.equal(Object.hasOwn(payload, 'primary_provider_id'), false);
  ui.applySnapshot(snapshot([{ ...a, enabled: true, primary: true }]));
  assert.equal(ui.state.storedPrimary, 'a');
  assert.equal(ui.state.primary, 'a');
});

test('额度按行显式删除，策略行与新增未存行不会进入删除名单', async () => {
  let fail = true;
  const ui = boot({ post: () => ({ success: !fail, quotas: [{ user_id: 'protected', quota: 0 }] }) });
  ui.state.quotas = [{ user_id: 'protected', blocked: true }, { user_id: 'ordinary' }, { user_id: 'draft', isNew: true }];
  const remove = (index, id) => ui.click('#quota-list', { qdel: id }, { '[data-quota-index]': { dataset: { quotaIndex: String(index) } } });
  await remove(0, 'protected');
  await remove(2, 'draft');
  assert.match(ui.el('#quota-list').innerHTML, /data-qdel="protected" disabled/);
  const removing = remove(1, 'ordinary');
  await ui.answerConfirmation();
  await removing;
  assert.deepEqual(ui.calls, []);
  await ui.saveQuotas();
  const expected = ['POST', 'quotas/save', { quotas: [{ user_id: 'protected', quota: 0 }], deleted_user_ids: ['ordinary'] }];
  assert.deepEqual(ui.calls.at(-1), expected);
  assert.equal(ui.state.quotaDirty, true);
  assert.equal(ui.state.deletedQuotaIds.has('ordinary'), true);
  fail = false;
  await ui.saveQuotas();
  assert.deepEqual(ui.calls, [expected, expected], 'retry sends the unchanged staged deletion exactly once');
  assert.equal(ui.state.quotaDirty, false);
  assert.equal(ui.state.deletedQuotaIds.size, 0);
});
