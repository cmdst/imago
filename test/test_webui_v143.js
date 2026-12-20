#!/usr/bin/env node
'use strict';

// Live Studio compatibility contracts inherited from v1.4.3. The browser suite
// covers full UI/SDK wiring; these isolated tests assert exact bridge bodies and
// state transitions against the same app.js, without a browser dependency.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');
const { createContext, runInContext } = require('node:vm');

const filename = resolve(process.env.IMAGO_WEBUI_APP || `${__dirname}/../pages/webui/app.js`);
const source = readFileSync(filename, 'utf8');
const mask = '********';
const openai = 'https://api.openai.com/v1';
const xai = 'https://api.x.ai/v1';
const gemini = 'https://generativelanguage.googleapis.com/v1beta';
const protocols = [
  ['openai_image', 'OpenAI 图像接口', openai],
  ['openai_chat', 'OpenAI 对话接口', openai],
  ['gemini_official', 'Gemini 官方接口', gemini],
  ['dashscope_multimodal', '百炼多模态接口', 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation'],
  ['custom_endpoint', '自定义 JSON 接口', ''],
  ['astrbot_native', 'AstrBot 原生服务', ''],
  ['xai_image', 'xAI 图像接口', xai],
];
const json = value => JSON.parse(JSON.stringify(value ?? null));

function providerSnapshot() {
  return {
    success: true, chat_providers: [], stored_primary_provider_id: 'main', primary_provider_id: 'main',
    providers: [{ id: 'main', enabled: true, complete: true, api_type: 'openai_image', base_url: openai,
      model: 'fixture-image', api_keys_configured: true }],
    catalog: { api_types: protocols.map(([value, label, default_base_url]) => ({
      value, label, default_base_url, requires_base_url: value !== 'astrbot_native',
      requires_api_keys: value !== 'astrbot_native', requires_provider_id: value === 'astrbot_native',
    })), thinking_values: ['', 'low'], thinking_labels: { '': '跟随默认', low: '低' } },
  };
}
function settingsSnapshot(settings = {}) {
  return { success: true, chat_providers: [], settings: {
    optimizer_config: {}, task_config: {}, persona_config: {}, storage_config: {}, quota_config: {},
    reference_compress_config: { target_mb: 0.125, min_mb: 0.03125, target_kb: 128, min_bytes: 32768, max_pixels: 4096 },
    reference_fallback_config: { caption_prompt: '旧提示词', timeout_seconds: 1, vision_timeout_seconds: 20 },
    baidu_config: { api_key: mask, secret_key: mask, max_image_mb: 7 }, ...settings,
  } };
}
function boot(respond = () => ({ success: false, message: 'unexpected POST' })) {
  const elements = new Map(), posts = [];
  function element() {
    const classes = new Set(), children = new Map();
    return {
      style: {}, dataset: {}, value: '', html: '', listeners: {}, attributes: {}, appended: [], children,
      classList: { add: x => classes.add(x), remove: x => classes.delete(x), contains: x => classes.has(x),
        toggle(x, on = !classes.has(x)) { if (on) classes.add(x); else classes.delete(x); return on; } },
      addEventListener(type, fn) { this.listeners[type] = fn; }, append(child) { this.appended.push(child); },
      querySelector(selector) { return children.get(selector) ?? null; }, querySelectorAll() { return []; }, closest() { return null; },
      setAttribute(key, value) { this.attributes[key] = value; }, removeAttribute(key) { delete this.attributes[key]; },
      get innerHTML() { return this.html || String(this.textContent ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); },
      set innerHTML(value) { this.html = value; }, focus() {},
    };
  }
  function el(selector) { if (!elements.has(selector)) elements.set(selector, element()); return elements.get(selector); }
  const document = { querySelector: el, querySelectorAll: () => [], createElement: element, addEventListener() {} };
  const window = { addEventListener() {}, AstrBotPluginPage: {
    apiGet: route => (route === 'providers' ? providerSnapshot() : settingsSnapshot()),
    apiPost(endpoint, payload) { posts.push([endpoint, json(payload)]); return respond(endpoint, payload); },
  } };
  const ctx = createContext({ window, document, URL, setTimeout() {} });
  runInContext(source, ctx, { filename });
  runInContext('bindControls()', ctx);
  const ui = window.__imagoWebui;
  ui.state.view = 'settings'; // Startup's Playground and custom-select events are browser-tested.
  ui.state.settingsSub = 'reference';
  const fire = (selector, type, dataset = {}, props = {}) => {
    const target = { dataset, closest: () => target, ...props };
    return el(selector).listeners[type]({ target });
  };
  const click = (selector, dataset) => fire(selector, 'click', dataset);
  const choose = sub => click('#settings-sub-seg', { sub });
  const field = (name, value) => {
    const row = element(); row.dataset.index = '0';
    ui.syncProviderField({ dataset: { field: name }, value, closest: () => row });
  };
  const input = (cfgControl, path, value) => fire('#settings-panel', 'input', { [cfgControl]: path }, { value });
  const clear = (key, checked) => fire('#settings-panel', 'change', { cfgBool: `baidu_config.clear_${key}` }, { checked });
  const toast = () => el('#toast-wrap').appended.at(-1)?.textContent;
  return { ui, posts, el, element, click, field, input, clear, toast, choose };
}

test('七种接口保留稳定英文 ID 与中文显示名，退役节点字段不渲染、不保存', async () => {
  const { ui, el, element, field } = boot();
  const root = el('#provider-list'), row = element(), apiMenu = element();
  root.children.set('[data-index="0"]', row);
  for (const [name, mount] of [['api_type', apiMenu], ['thinking', element()]]) {
    row.children.set(`[data-node-select="${name}"]`, mount);
    const menu = element(); menu.children.set('.cselect-trigger', element());
    mount.children.set('.cselect', menu);
  }
  await ui.loadProviders();
  assert.doesNotMatch(root.innerHTML, /custom_params|data-param|param_mode|parse_custom_params|param_errors/);
  assert.match(root.innerHTML, /切换接口只回填空地址或未手改的默认值/);
  for (const [value, label] of protocols) {
    assert.ok(apiMenu.innerHTML.includes(`data-val="${value}"`), value);
    assert.ok(apiMenu.innerHTML.includes(label), label);
    field('api_type', value);
    assert.equal(ui.buildProviderPayload().providers[0].api_type, value);
  }
  ui.state.providers[0].custom_params = 'obsolete';
  assert.doesNotMatch(JSON.stringify(ui.buildProviderPayload()), /custom_params|reference_fallback|baidu/);
});

test('接口变更只回填空地址或未经修改的旧默认地址；自定义/原生不猜', async () => {
  const { ui, field } = boot();
  await ui.loadProviders();
  const item = ui.state.providers[0];
  field('base_url', ''); field('api_type', 'gemini_official');
  assert.equal(item.base_url, gemini);
  field('api_type', 'xai_image');
  assert.equal(item.base_url, xai);
  field('base_url', 'https://relay.invalid/v1'); field('enable_proxy', true); field('api_type', 'gemini_official');
  assert.equal(item.base_url, 'https://relay.invalid/v1');
  assert.equal(item.enable_proxy, true);
  field('base_url', gemini); field('api_type', 'astrbot_native');
  assert.equal(item.base_url, '');
  assert.equal(item.complete, false, 'native requires a provider selection');
  field('api_type', 'custom_endpoint'); field('api_keys', 'fixture-key');
  assert.equal(item.base_url, '');
  assert.equal(item.complete, false, 'custom HTTP requires an explicit address');
});

test('地址换域时拒绝沿用凭据，服务端拒绝保留草稿，重填后发送新地址与 Key', async () => {
  const rejection = '仍是旧主机使用过的凭据，不会发往新域';
  const { ui, el, posts, field, toast } = boot((_endpoint, body) => {
    if (body.providers[0].api_keys.includes('fixture-old')) return { success: false, message: rejection };
    const receipt = providerSnapshot();
    receipt.providers[0].base_url = body.providers[0].base_url;
    return receipt;
  });
  await ui.loadProviders();
  field('base_url', xai);
  assert.equal(ui.state.providers[0].complete, false);
  ui.renderProviders();
  assert.match(el('#provider-list').innerHTML, /目标主机已从/);
  await ui.saveProviderConfig();
  assert.deepEqual(posts, []);
  assert.match(toast(), /不会把既有密钥发往新主机/);
  field('api_keys', 'fixture-old'); await ui.saveProviderConfig();
  assert.equal(posts.length, 1);
  assert.equal(toast(), rejection);
  assert.equal(ui.state.dirty, true);
  assert.equal(ui.state.providers[0].base_url, xai);
  field('api_keys', `fixture-new\n${mask}`); await ui.saveProviderConfig();
  assert.equal(posts.length, 2);
  assert.equal(posts[1][0], 'providers/save');
  assert.equal(posts[1][1].providers[0].base_url, xai);
  assert.deepEqual(posts[1][1].providers[0].api_keys, ['fixture-new']);
  assert.equal(ui.state.dirty, false);
});

test('设置精确保留浮点 MB、零超时；识图提示词改由独立页面提交', async () => {
  const draft = { reference_compress_config: { target_mb: 0.0625, min_mb: 0 }, reference_fallback_config: { timeout_seconds: 0 } };
  const saved = { ...draft, reference_fallback_config: { ...draft.reference_fallback_config, caption_prompt: '旧提示词' } };
  const { ui, el, posts, input } = boot(() => settingsSnapshot(saved));
  await ui.loadSettings();
  const html = el('#settings-panel').innerHTML;
  assert.match(html, /参考图压缩管线/);
  assert.match(html, /参考图文字降级/);
  assert.doesNotMatch(html, /target_kb|min_bytes|max_pixels|vision_timeout_seconds/);
  await input('cfgNum', 'reference_compress_config.target_mb', '0.0625');
  await input('cfgNum', 'reference_compress_config.min_mb', '0');
  assert.doesNotMatch(html, /data-cfg-str="reference_fallback_config.caption_prompt"/);
  await input('cfgStr', 'reference_fallback_config.caption_prompt', ''); // 过期控件事件不混入普通配置
  await input('cfgNum', 'reference_fallback_config.timeout_seconds', '0');
  await ui.saveAll();
  assert.deepEqual(posts, [['settings/save', { settings: draft }]]);
  assert.deepEqual(json(ui.state.settingsBaseline.reference_compress_config), draft.reference_compress_config);
  assert.deepEqual(json(ui.state.settingsBaseline.reference_fallback_config), saved.reference_fallback_config);
  assert.equal(ui.state.settingsEdits.size, 0);
});

test('百度凭据留空保留、勾选后须确认才清空、输入取消清空并替换', async () => {
  const { ui, el, posts, choose, input, clear, click } = boot((_endpoint, body) => {
    const change = body.settings.baidu_config;
    return settingsSnapshot({ baidu_config: {
      api_key: mask, secret_key: change.clear_secret_key ? '' : ui.state.settingsBaseline.baidu_config.secret_key,
      max_image_mb: change.max_image_mb ?? ui.state.settingsBaseline.baidu_config.max_image_mb,
    } });
  });
  await ui.loadSettings(); await choose('baidu');
  const html = el('#settings-panel').innerHTML;
  assert.match(html, /百度图像增强（共享凭据）/);
  assert.match(html, /placeholder="\*{8}（留空保留）"/);
  assert.doesNotMatch(html, /value="\*{8}"/);
  await input('cfgStr', 'baidu_config.api_key', '');
  await input('cfgNum', 'baidu_config.max_image_mb', '8');
  await clear('secret_key', true);
  let pending = ui.saveAll();
  assert.match(el('#modal-desc').textContent, /确认清空已保存的百度 Secret Key/);
  assert.deepEqual(posts, []);
  await click('#modal-cancel'); await pending;
  assert.deepEqual(posts, []);
  assert.equal(ui.state.settingsEdits.get('baidu_config.clear_secret_key'), true);
  pending = ui.saveAll();
  await click('#modal-confirm'); await pending;
  assert.deepEqual(posts, [['settings/save', { settings: { baidu_config: { max_image_mb: 8, clear_secret_key: true } } }]]);
  assert.equal(ui.state.settingsBaseline.baidu_config.secret_key, '');
  assert.doesNotMatch(el('#settings-panel').innerHTML, /data-cfg-bool="baidu_config.clear_secret_key"/);
  await clear('api_key', true);
  await input('cfgStr', 'baidu_config.api_key', 'fixture-baidu-new');
  assert.equal(ui.state.settingsEdits.has('baidu_config.clear_api_key'), false);
  await ui.saveAll();
  assert.deepEqual(posts[1], ['settings/save', { settings: { baidu_config: { api_key: 'fixture-baidu-new' } } }]);
});

test('用当前新增对话创建默认 OpenAI 草稿，缺少模型和 Key 时不完整', async () => {
  const { ui, el, click, posts } = boot();
  await ui.loadProviders();
  const adding = click('#add-provider');
  el('#modal-input').value = 'second';
  await click('#modal-confirm'); await adding;
  const item = ui.state.providers[1];
  assert.equal(item.id, 'second');
  assert.equal(item.api_type, 'openai_image');
  assert.equal(item.base_url, openai);
  assert.equal(item.complete, false);
  assert.equal(Object.hasOwn(item, 'custom_params'), false);
  assert.deepEqual(posts, []);
});
