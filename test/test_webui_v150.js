'use strict';
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const source = readFileSync(join(__dirname, '../pages/webui/app.js'), 'utf8');
const png = { success: true, mime_type: 'image/png', base64_data: 'AAAA' };
const view = (item) => JSON.parse(JSON.stringify(item));
const defer = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };

function boot({ get = () => ({}), post = () => ({ success: true }) } = {}) {
  const calls = [], selectors = new Map(), listeners = {};
  function element() {
    let text = '';
    return {
      style: {}, dataset: {}, listeners: {}, value: '', open: false, hidden: false,
      classList: { toggle() {} },
      set textContent(value) { text = String(value); }, get textContent() { return text; },
      get innerHTML() { return this.html ?? text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); },
      set innerHTML(value) { this.html = String(value); },
      addEventListener(type, fn) { this.listeners[type] = fn; },
      querySelectorAll() { return this.children || []; },
      setAttribute() {}, removeAttribute(name) { delete this[name]; },
      showModal() { this.open = true; }, close() { this.open = false; },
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
    addEventListener(type, fn) { listeners[type] = fn; },
  };
  function click(match, dataset) {
    const target = { dataset, closest: selector => selector === match ? target : null };
    return listeners.click({ target });
  }
  runInNewContext(source, { window, document, URL });
  function answerConfirmation(value) {
    const dialog = el('#confirm-dialog');
    assert.equal(dialog.open, true);
    dialog.close();
    dialog.returnValue = value;
    const onClose = dialog.listeners.close;
    delete dialog.listeners.close;
    onClose();
  }
  return { ...window.__imagoWebui, calls, el, window, click, element, answerConfirmation };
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
  const buttons = Array.from({ length: 2 }, (_, i) => Object.assign(ui.element(), { dataset: { taskPreview: String(i) } }));
  root.children = buttons;
  const first = ui.loadTasks();
  await new Promise(setImmediate);
  assert.equal(ui.state.tasks.length, 30);
  assert.deepEqual(ui.calls, [
    ['GET', 'tasks', { limit: 30 }],
    ['GET', 'task-image', { task_id: 'task-0', name: 'a.png', size: 'thumb' }],
    ['GET', 'task-image', { task_id: 'task-1', name: 'a.png', size: 'thumb' }],
  ]);
  await ui.click('[data-task-preview]', { taskPreview: '1' });
  assert.deepEqual(ui.calls.at(-1), ['GET', 'task-image', { task_id: 'task-1', name: 'a.png', size: 'full' }]);
  assert.equal(ui.el('#lightbox-image').hidden, false);
  assert.match(root.innerHTML, /无可预览结果/);
  root.children = [];
  await ui.loadTasks();
  assert.equal(ui.el('#image-lightbox').open, false);
  assert.match(ui.el('#task-status').textContent, /还没有任务/);
  slow.resolve(png);
  await first;
  assert.equal(buttons[0].innerHTML, '');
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
  const full = ui.click('[data-preview-reference]', { previewReference: 'x.png' });
  assert.deepEqual(ui.calls.at(-1), ['GET', 'preview', { persona_id: 'A', filename: 'x.png', size: 'full' }]);
  ui.state.current = 'B';
  const switched = ui.loadPersonaDetail();
  await ui.click('[data-preview-reference]', { previewReference: 'x.png' });
  await switched;
  assert.equal(ui.calls.filter(([, path, args]) => path === 'preview' && args.size === 'full').length, 1);
  slowFull.resolve(png);
  await full;
  assert.equal(ui.state.galleryPersona, 'B');
  assert.equal(ui.el('#image-lightbox').open, false);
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
  await ui.deleteLocalPersona();
  assert.equal(ui.calls.filter(([method]) => method === 'POST').length, 0);
  const input = ui.el('#local-persona-name');
  input.value = ` ${local} `;
  await ui.createLocalPersona(input, ui.element());
  assert.equal(ui.state.current, local);
  assert.match(ui.el('#persona-select').innerHTML, /本地角色 A（本地）/);
  assert.equal(ui.el('#upload').disabled, false);
  assert.equal(ui.el('#delete-persona').hidden, false);
  const deleting = ui.deleteLocalPersona();
  ui.answerConfirmation('accept');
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
  assert.match(ui.el('#provider-list').innerHTML, /删除节点/);
  ui.state.dirty = true;
  await ui.renameProvider(0, 'new');
  assert.equal(ui.calls.length, 0);
  ui.state.dirty = false;
  await ui.renameProvider(0, 'new/alias');
  assert.equal(ui.calls.length, 0);
  await ui.renameProvider(0, 'new');
  assert.deepEqual(ui.calls, [['POST', 'providers/rename', { id: 'old', new_id: 'new' }]]);
  const node = ui.state.providers[0];
  assert.equal(node.api_keys_configured, true);
  assert.equal(node.base_url_saved, 'https://old.invalid/v1');
  node.base_url = 'https://other.invalid/v1';
  assert.equal(ui.keysNeedReentry(node), true);
  const removing = ui.removeProvider(0);
  ui.answerConfirmation('accept');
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
  const removing = ui.removeProvider(1);
  ui.answerConfirmation('accept');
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
  const ui = boot({ get: () => ({ success: true, quotas: [] }), post: () => ({ success: !fail }) });
  ui.state.quotas = [{ user_id: 'protected', blocked: true }, { user_id: 'ordinary' }, { user_id: 'draft', isNew: true }];
  await ui.removeQuota(0);
  await ui.removeQuota(2);
  const removing = ui.removeQuota(1);
  ui.answerConfirmation('accept');
  await removing;
  assert.deepEqual(ui.calls, []);
  await ui.saveQuotas();
  const expected = ['POST', 'quotas/save', { quotas: [{ user_id: 'protected', quota: 0 }], deleted_user_ids: ['ordinary'] }];
  assert.deepEqual(ui.calls.at(-1), expected);
  assert.equal(ui.state.quotaDirty, true);
  assert.equal(ui.state.deletedQuotaIds.has('ordinary'), true);
  fail = false;
  await ui.saveQuotas();
  assert.deepEqual(ui.calls.at(-2), expected);
  assert.equal(ui.state.quotaDirty, false);
  assert.equal(ui.state.deletedQuotaIds.size, 0);
});
