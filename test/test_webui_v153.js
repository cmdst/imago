'use strict';
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

// Keep wire contracts and controlled in-flight responses on the current app.
// The real opaque iframe and user interactions are covered in test/browser/run.cjs.
const filename = join(__dirname, '../pages/webui/app.js');
const source = readFileSync(filename, 'utf8');
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
const json = value => JSON.parse(JSON.stringify(value));
const double = payload => ({ ...payload, data: payload });
const probe = (models, extra = {}) => double({ success: true, message: 'fixture', models, elapsed_ms: 17, ...extra });
const receipt = (field, value) => double({ success: true, field, value, message: '开关已保存' });

function boot(post) {
  const calls = [], selectors = new Map();
  function element() {
    return {
      dataset: {}, style: {}, value: '', textContent: '', listeners: {}, attributes: {}, children: new Map(), appended: [],
      classList: { toggle() {}, add() {} },
      focus() {},
      append(child) { this.appended.push(child); },
      setAttribute(name, value) { this.attributes[name] = value; },
      addEventListener(name, callback) { this.listeners[name] = callback; },
      querySelector(selector) { return this.children.get(selector); },
      querySelectorAll() { return []; },
      get innerHTML() { return this.markup ?? this.textContent.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); },
      set innerHTML(value) { this.markup = value; },
    };
  }
  const el = selector => {
    if (!selectors.has(selector)) selectors.set(selector, element());
    return selectors.get(selector);
  };
  const window = { addEventListener() {}, AstrBotPluginPage: {
    ready() { return new Promise(() => {}); },
    apiPost(endpoint, data) { calls.push([endpoint, json(data)]); return post(endpoint, data); },
  } };
  const document = { querySelector: el, querySelectorAll: () => [], createElement: element, body: element(), addEventListener() {} };
  runInNewContext(source, { window, document, URL, setTimeout() {}, clearTimeout() {} }, { filename });
  const ui = window.__imagoWebui;
  // Only the provider/settings panels are under test here. Don't emulate the
  // custom selectors of the initial Playground panel in the partial DOM.
  ui.state.view = 'providers';
  const rows = ['alpha', 'beta'].map((id, index) => ({
    id, api_type: 'openai_image', base_url: 'https://fixture.invalid/v1', api_keys_configured: true,
    complete: true, enabled: true, enable_proxy: false, model: `before-${id}`, fallback_order: index,
    primary: index === 0,
  }));
  ui.applySnapshot({ providers: rows, chat_providers: [], primary_provider_id: 'alpha', stored_primary_provider_id: 'alpha',
    task: { debug_mode: false, limit: 10 },
    catalog: { api_types: [
      { value: 'openai_image', supports_model_probe: true },
      { value: 'openai_chat', supports_model_probe: true },
      { value: 'astrbot_native', supports_model_probe: false },
    ], groups: [{ key: 'task_config', payload: 'task', fields: [
      { key: 'debug_mode', type: 'bool', control: 'switch' }, { key: 'limit', type: 'int' },
    ] }] },
  });
  function node(index) {
    const row = el(`#provider-list [data-index="${index}"]`);
    row.dataset.index = String(index);
    return row;
  }
  function nodeField(index, field, props) {
    const row = node(index);
    const control = Object.assign(element(), { dataset: { field }, closest: () => row }, props);
    row.children.set(`[data-field="${field}"]`, control);
    return control;
  }
  function probeView(index = 0) {
    const row = node(index);
    const status = element(), elapsed = element(), candidates = element();
    status.children.set('strong', element());
    status.children.set('[data-probe-elapsed]', elapsed);
    status.children.set('.probe-message', element());
    row.children.set('[data-probe-status]', status);
    row.children.set('[data-probe-candidates]', candidates);
    return { row, status, elapsed, candidates };
  }
  const taskDebugPath = 'task_config.debug_mode';
  const debugControl = () => Object.assign(element(), { dataset: { cfgBool: taskDebugPath }, checked: true, type: 'checkbox' });
  const settings = Object.fromEntries([
    'optimizer_config', 'task_config', 'persona_config', 'storage_config', 'reference_compress_config',
    'reference_fallback_config', 'baidu_config', 'quota_config',
  ].map(name => [name, name === 'task_config' ? { debug_mode: false, limit: 10 } : {}]));
  ui.applySettings(double({ success: true, chat_providers: [], settings }));
  return { ui, calls, el, node, nodeField, probeView, debugControl, taskDebugPath };
}

test('探测只携带约定字段；改主机/协议必须明确输入新 Key；草稿不冒用已存 ID', async () => {
  const { ui, calls, node, nodeField, probeView } = boot(() => probe([]));
  const item = ui.state.providers[0];
  const { status } = probeView();
  await ui.testProvider(node(0), item);
  assert.deepEqual(calls.shift(), ['providers/test', { id: 'alpha', api_type: 'openai_image', base_url: 'https://fixture.invalid/v1', enable_proxy: false }]);
  ui.syncProviderField(nodeField(0, 'base_url', { value: 'https://new.invalid/v1' }));
  await ui.testProvider(node(0), item);
  assert.equal(status.dataset.state, 'error');
  assert.match(status.children.get('.probe-message').textContent, /重新填写 API Key/);
  ui.syncProviderField(nodeField(0, 'api_keys', { value: '********\n  sample-new-key\n' }));
  await ui.testProvider(node(0), item);
  assert.deepEqual(calls[0], ['providers/test', { id: 'alpha', api_type: 'openai_image', base_url: 'https://new.invalid/v1', enable_proxy: false, api_keys: ['sample-new-key'] }]);
  ui.syncProviderField(nodeField(0, 'base_url', { value: 'https://fixture.invalid/v2' }));
  ui.syncProviderField(nodeField(0, 'api_keys', { value: '' }));
  ui.syncProviderField(nodeField(0, 'api_type', { value: 'openai_chat' }));
  await ui.testProvider(node(0), item);
  assert.equal(calls.length, 1);
  assert.equal(status.dataset.state, 'error');
  const draft = { ...item, id: 'new', isNew: true, api_keys_configured: false, api_type: 'openai_image' };
  ui.state.providers.push(draft);
  await ui.testProvider(node(2), draft);
  assert.deepEqual(calls.at(-1), ['providers/test', { api_type: 'openai_image', base_url: 'https://fixture.invalid/v2', enable_proxy: false }]);
});

test('探测去重、显式业务失败；A→B→A 不恢复第一代测试结果', async () => {
  const first = deferred();
  let request = 0;
  const { ui, calls, nodeField, probeView } = boot(() => {
    if (++request === 1) return first.promise;
    if (request === 2) return probe(['fresh', 'fresh', '<model>']);
    return probe([], { success: false, code: 'unsupported', message: 'fixture 不支持' });
  });
  const item = ui.state.providers[0];
  const view = probeView();
  const pending = ui.testProvider(view.row, item);
  await ui.testProvider(view.row, item);
  assert.equal(calls.length, 1);
  assert.equal(view.status.dataset.state, 'pending');
  for (const value of ['https://fixture.invalid/v2', 'https://fixture.invalid/v1']) {
    ui.syncProviderField(nodeField(0, 'base_url', { value }));
    assert.equal(view.status.dataset.state, 'idle');
  }
  await ui.testProvider(view.row, item);
  assert.equal(view.status.dataset.state, 'success');
  assert.equal(view.elapsed.textContent, '17 ms');
  assert.match(view.candidates.innerHTML, /2 个模型/);
  assert.match(view.candidates.innerHTML, /&lt;model&gt;/);
  first.resolve(probe(['stale']));
  await pending;
  assert.doesNotMatch(view.candidates.innerHTML, /stale/);
  await ui.testProvider(view.row, item);
  assert.equal(view.status.dataset.state, 'unsupported');
  assert.equal(view.candidates.innerHTML, '');
});

test('即时开关只写一项；保留地址、Key、其他节点和组草稿；按回执建立回滚基线', async () => {
  const pending = deferred();
  let count = 0;
  const { ui, calls, el, nodeField, debugControl, taskDebugPath } = boot((_, data) => {
    if (++count === 1) return pending.promise;
    if (count === 2) throw new Error('真实失败');
    return receipt(data.field, data.value);
  });
  ui.syncProviderField(nodeField(0, 'base_url', { value: 'https://new.invalid/v2' }));
  ui.syncProviderField(nodeField(0, 'api_keys', { value: 'sample-new-key' }));
  ui.syncProviderField(nodeField(1, 'model', { value: 'unsaved-beta' }));
  ui.state.config.task_config.limit = 42;
  ui.state.settingsEdits.set('task_config.limit', 42);
  const control = nodeField(0, 'enabled', { checked: false, type: 'checkbox' });
  const saving = ui.toggleProviderField(control);
  assert.equal(control.attributes['aria-busy'], 'true');
  assert.equal(el('#btn-save-all').disabled, true);
  control.checked = true;
  await ui.toggleProviderField(control);
  assert.deepEqual(calls, [['providers/toggle', { id: 'alpha', field: 'enabled', value: false }]]);
  assert.equal(control.checked, false);
  pending.resolve(receipt('enabled', false));
  await saving;
  assert.equal(ui.state.primary, 'beta');
  assert.equal(ui.state.dirty, true);
  control.checked = true;
  await ui.toggleProviderField(control);
  assert.equal(control.checked, false);
  assert.equal(control.attributes['aria-checked'], 'false');
  assert.equal(control.attributes['aria-busy'], 'false');
  assert.equal(el('#toast-wrap').appended.at(-1).textContent, '真实失败');
  assert.equal(el('#btn-save-all').disabled, false);
  await ui.toggleSettingsField(debugControl(), taskDebugPath);
  assert.deepEqual(calls.at(-1), ['providers/toggle', { group: 'task', field: 'debug_mode', value: true }]);
  const body = json(ui.buildProviderPayload());
  assert.equal(body.providers[0].base_url, 'https://new.invalid/v2');
  assert.deepEqual(body.providers[0].api_keys, ['sample-new-key']);
  assert.equal(body.providers[0].enabled, false);
  assert.equal(body.providers[1].model, 'unsaved-beta');
  assert.equal(Object.hasOwn(body, 'task'), false, 'node form never serializes settings');
  assert.deepEqual(json(ui.state.settingsBaseline.task_config), { debug_mode: true, limit: 10 });
  assert.deepEqual(json(ui.state.config.task_config), { debug_mode: true, limit: 42 });
  assert.deepEqual(json([...ui.state.settingsEdits]), [['task_config.limit', 42]]);
});

test('草稿开关只改本地；仅即时开关成功不会标记整页未保存', async () => {
  const { ui, calls, el, nodeField, debugControl, taskDebugPath } = boot((_, data) => receipt(data.field, data.value));
  await ui.toggleSettingsField(debugControl(), taskDebugPath);
  assert.equal(ui.state.dirty, false);
  assert.equal(ui.state.settingsEdits.size, 0);
  assert.equal(el('#btn-save-all').disabled, true);
  ui.state.providers.push({ id: 'draft', isNew: true, api_type: 'openai_image', enabled: true });
  await ui.toggleProviderField(nodeField(2, 'enabled', { checked: false, type: 'checkbox' }));
  assert.equal(ui.state.dirty, true);
  assert.equal(ui.state.providers[2].enabled, false);
  assert.equal(calls.length, 1);
});


test('节点可清空默认尺寸并保留协议自定义尺寸，非法整数不得触发任何保存', async () => {
  const {ui,calls,el,nodeField}=boot(() => { throw new Error('invalid draft must never post'); });
  const set=(field,value)=>ui.syncProviderField(nodeField(0,field,{value}));
  for (const [field, invalid, valid] of [
    ['reference_image_limit', ['-1','1.5','','1e2','9007199254740992'],'0'],
    ['timeout', ['9','-2','','10.1','0x10'],'10'],
    ['default_size', ['bad\nrequest','bad\u0000request'],'custom-size@16:9'],
  ]) {
    for(const value of invalid){
      set(field,value);
      assert.equal(ui.state.providers[0][field],value);
      assert.throws(()=>ui.buildProviderPayload(),/参考图上限必须|单次超时必须|默认尺寸必须/);
      await ui.saveAll();await ui.saveProviderConfig();
      assert.deepEqual(calls,[]);
    }
    set(field,valid);
  }
  assert.deepEqual(json(['default_size','reference_image_limit','timeout'].map(key=>ui.buildProviderPayload().providers[0][key])),['custom-size@16:9',0,10]);
  set('default_size','');
  assert.equal(ui.buildProviderPayload().providers[0].default_size,'');
  assert.equal(el('#btn-save-all').disabled,false);
});

test('百度扩展即时开关缺键皆关，逐项只提交布尔字段，拒绝后回滚', async () => {
  const {ui,calls,el}=boot((_,data)=>data.value?receipt(data.field,true):{success:false,message:'fixture toggle reject'});
  for(const field of ['enable_color_enhance','enable_contrast_enhance','enable_dehaze']){
    const path=`baidu_config.${field}`;
    const control={dataset:{cfgBool:path},checked:true,setAttribute(){}};
    await ui.toggleSettingsField(control,path);
    assert.deepEqual(calls.at(-1),['providers/toggle',{group:'baidu',field,value:true}]);
    assert.equal(ui.state.settingsBaseline.baidu_config[field],true);
    control.checked=false;
    await ui.toggleSettingsField(control,path);
    assert.deepEqual(calls.at(-1),['providers/toggle',{group:'baidu',field,value:false}]);
    assert.equal(control.checked,true);
    assert.equal(ui.state.settingsBaseline.baidu_config[field],true);
  }
  assert.equal(ui.state.settingsEdits.size,0);
  assert.equal(el('#btn-save-all').disabled,true);
});
