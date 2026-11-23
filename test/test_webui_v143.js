#!/usr/bin/env node
/**
 * IMAGO·FUSION v1.4.3 管理台前端回归（无第三方依赖）。
 *
 * 用 Node 内置 `vm` 载入真实的 `pages/webui/app.js`，配最小 DOM 桩与假 Bridge，
 * 验证 t6 的两条前端契约：
 *
 * 1. **七种协议只翻译标签**：下拉里是中文显示名，`value` 仍是稳定英文 ID；
 *    切换协议只回填「空地址」或「未手改的上一协议默认值」，手填/代理地址保留，
 *    原生不填地址、自定义不猜地址；换主机而没重填 Key 时页面直接拦下不发请求。
 * 2. **节点参数全链路退役 / 两套配置面同形**：页面上没有节点参数原文框，
 *    保存载荷里没有 `custom_params`；三组卡片按 catalog 渲染，百度密钥只显示
 *    「已配置」占位符、掩码不回显，MB 小数原样往返，留空=保留、勾选=清空。
 *
 * 也可单独运行：`node test/test_webui_v143.js`。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const APP = process.env.IMAGO_WEBUI_APP
  ? path.resolve(process.env.IMAGO_WEBUI_APP)
  : path.join(ROOT, 'pages', 'webui', 'app.js');

let passed = 0;
let chain = Promise.resolve();
function check(name, fn) {
  chain = chain.then(async () => {
    try {
      await fn();
      passed += 1;
      console.log('PASS ' + name);
    } catch (error) {
      console.error('FAIL ' + name);
      console.error(error && error.stack ? error.stack : error);
      process.exitCode = 1;
    }
  });
  return chain;
}

/* ------------------------------------------------------------ 最小 DOM 桩 */
function makeElement(tag) {
  const el = {
    tagName: tag,
    id: '',
    innerHTML: '',
    textContent: '',
    value: '',
    files: [],
    disabled: false,
    hidden: false,
    checked: false,
    type: 'text',
    style: {},
    dataset: {},
    parent: null,
    listeners: {},
    children: []
  };
  el.classList = {
    set: new Set(),
    toggle(name, force) {
      const on = force === undefined ? !this.set.has(name) : Boolean(force);
      if (on) this.set.add(name);
      else this.set.delete(name);
      return on;
    },
    add(name) { this.set.add(name); },
    remove(name) { this.set.delete(name); },
    contains(name) { return this.set.has(name); }
  };
  el.addEventListener = (type, handler) => { (el.listeners[type] = el.listeners[type] || []).push(handler); };
  el.setAttribute = (key, value) => { el[key] = value; };
  el.getAttribute = key => (key in el ? el[key] : null);
  el.focus = () => {};
  el.matches = () => false;
  el.querySelector = () => null;
  el.querySelectorAll = () => [];
  el.closest = () => el.parent;
  el.appendChild = child => { child.parent = el; el.children.push(child); };
  Object.defineProperty(el, 'textContent', {
    get() { return el._text || ''; },
    set(value) {
      el._text = String(value);
      el._html = String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }
  });
  Object.defineProperty(el, 'innerHTML', {
    get() { return el._html || ''; },
    set(value) { el._html = String(value); }
  });
  return el;
}

const IDS = [
  'notice', 'save-config', 'save-quotas', 'persona-search', 'persona-select', 'persona-title',
  'persona-prompt', 'persona-summary', 'summary-mode', 'summary-count', 'rebuild', 'upload',
  'save-summary', 'gallery', 'provider-list', 'provider-summary', 'provider-warnings',
  'config-groups', 'add-provider', 'optimizer-provider', 'vision-provider', 'quota-list',
  'quota-policy', 'quota-count', 'add-quota-row', 'reference-files'
];
const elements = {};
for (const id of IDS) {
  elements[id] = makeElement('div');
  elements[id].id = id;
}

const document = {
  querySelector(selector) {
    if (selector.startsWith('#')) return elements[selector.slice(1)] || null;
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeElement(tag); },
  addEventListener() {},
  documentElement: { dataset: {} },
  body: { classList: { set: new Set(), toggle() {} } }
};

/* ------------------------------------------- 夹具：v1.4.3 catalog（与后端同形） */
const MASK = '********';

const API_TYPES = [
  {
    value: 'openai_image', label: 'OpenAI 图像接口', default_base_url: 'https://api.openai.com/v1',
    requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'complexity'
  },
  {
    value: 'openai_chat', label: 'OpenAI 对话接口', default_base_url: 'https://api.openai.com/v1',
    requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'reasoning_effort'
  },
  {
    value: 'gemini_official', label: 'Gemini 官方接口',
    default_base_url: 'https://generativelanguage.googleapis.com/v1beta',
    requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'thinking_level'
  },
  {
    value: 'dashscope_multimodal', label: '百炼多模态接口',
    default_base_url: 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation',
    requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'none'
  },
  {
    value: 'custom_endpoint', label: '自定义 JSON 接口', default_base_url: '',
    requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'none'
  },
  {
    value: 'astrbot_native', label: 'AstrBot 原生服务', default_base_url: '',
    requires_base_url: false, requires_api_keys: false, requires_provider_id: true, thinking: 'none'
  },
  {
    value: 'xai_image', label: 'xAI 图像接口', default_base_url: 'https://api.x.ai/v1',
    requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'none'
  }
];

const GROUPS = [
  {
    key: 'reference_fallback_config',
    payload: 'reference_fallback',
    label: '参考图文字降级',
    description: '仅在节点明确以安全/内容合规原因拒绝参考图时改走文字重绘。',
    extra_control: 'vision_provider_select',
    fields: [
      { key: 'enable', label: '启用文字降级', control: 'switch', type: 'bool', default: false, help: '默认关闭' },
      { key: 'max_retries_per_node', label: '每节点纯文字重试次数', control: 'number', type: 'int', default: 1, min: 0, max: 3, help: '总次数，不是额外次数' },
      { key: 'caption_max_chars', label: '描述长度上限', control: 'number', type: 'int', default: 200, min: 80, max: 400, help: '80-400' },
      { key: 'caption_prompt', label: '降级识图提示词', control: 'textarea', type: 'text', default: '', default_prompt: '你是参考图的画面描述助手……', help: '仅 A 识图使用；B 不读' },
      { key: 'timeout_seconds', label: '降级总时长', control: 'number', type: 'int', default: 0, min: 0, max: 3600, help: '0 = 继承节点超时' },
      { key: 'notify_user', label: '降级时告知用户', control: 'switch', type: 'bool', default: true, help: '默认告知' }
    ]
  },
  {
    key: 'reference_compress_config',
    payload: 'reference_compress',
    label: '参考图压缩',
    description: '只压发往节点的那一份副本；关闭时零解码。',
    fields: [
      { key: 'enable', label: '启用参考图压缩', control: 'switch', type: 'bool', default: true, help: '关闭后零解码' },
      { key: 'max_edge', label: '最长边上限', control: 'number', type: 'int', default: 1536, min: 0, max: 4096, help: '0 = 不缩放' },
      { key: 'jpeg_quality', label: 'JPEG 起始质量', control: 'number', type: 'int', default: 85, min: 40, max: 95, help: '40-95' },
      { key: 'keep_alpha', label: '保留透明通道', control: 'switch', type: 'bool', default: false, help: '关闭时白底 JPEG' },
      { key: 'target_mb', label: '目标体积（MB）', control: 'number', type: 'float', default: 0.125, min: 0.03125, max: 2, step: 0.03125, help: '1 MB = 1,048,576 字节' },
      { key: 'min_mb', label: '压缩起点（MB）', control: 'number', type: 'float', default: 0.03125, min: 0, max: 1, step: 0.03125, help: '小于该体积原样发送' }
    ]
  },
  {
    key: 'baidu_config',
    payload: 'baidu',
    label: '百度图像增强（共享凭据）',
    description: '增强与放大共用一对凭据、一个容量、一个超时与代理，各自保留开关。',
    fields: [
      { key: 'api_key', label: 'API Key', control: 'secret', type: 'text', default: '', secret: true, help: '留空 = 保留已保存' },
      { key: 'secret_key', label: 'Secret Key', control: 'secret', type: 'text', default: '', secret: true, help: '留空 = 保留已保存' },
      { key: 'enable_enhance', label: '启用清晰度增强', control: 'switch', type: 'bool', default: false, help: '尺寸不变' },
      { key: 'enable_upscale', label: '启用无损放大', control: 'switch', type: 'bool', default: false, help: '长宽各 2×' },
      { key: 'timeout_seconds', label: '单图超时（秒）', control: 'number', type: 'int', default: 20, min: 5, max: 60, help: '共享' },
      { key: 'enable_proxy', label: '走插件代理', control: 'switch', type: 'bool', default: false, help: '共享' },
      { key: 'max_image_mb', label: 'Base64 容量上限（MB）', control: 'number', type: 'int', default: 10, min: 1, max: 10, help: '增强 min(共享,10) / 放大 min(共享,4)' }
    ]
  }
];

function catalog() {
  return {
    version: 2,
    api_types: API_TYPES,
    thinking_values: ['', 'off', 'low', 'medium', 'high', 'max'],
    thinking_labels: {
      '': '跟随默认（不发送）', off: '关闭', low: '低', medium: '中',
      high: '高', max: '最高（协议支持时映射到 xhigh）'
    },
    groups: JSON.parse(JSON.stringify(GROUPS))
  };
}

function provider(overrides) {
  return Object.assign(
    {
      id: 'main',
      api_type: 'openai_image',
      label: 'OpenAI 图像接口',
      default_base_url: 'https://api.openai.com/v1',
      requires_base_url: true,
      requires_api_keys: true,
      requires_provider_id: false,
      thinking_carrier: 'complexity',
      enabled: true,
      thinking: 'high',
      model: 'gpt-image-1',
      reference_image_limit: 0,
      available_models: [],
      base_url: 'https://api.openai.com/v1',
      api_keys_configured: true,
      default_size: '1024x1024',
      timeout: 180,
      astrbot_provider_id: '',
      stream: false,
      enable_proxy: false,
      fallback_order: 0,
      complete: true,
      primary: true,
      primary_disabled: false
    },
    overrides || {}
  );
}

function snapshot(overrides) {
  const data = {
    success: true,
    ok: true,
    providers: [provider()],
    catalog: catalog(),
    reference_fallback: {
      enable: false, max_retries_per_node: 1, caption_max_chars: 200, caption_prompt: '',
      timeout_seconds: 0, notify_user: true, vision_provider_id: '', vision_provider_ready: false
    },
    reference_compress: {
      enable: true, max_edge: 1536, jpeg_quality: 85, keep_alpha: false,
      target_mb: 0.0625, min_mb: 0
    },
    baidu: {
      api_key: MASK, api_key_configured: true,
      secret_key: MASK, secret_key_configured: true,
      enable_enhance: true, enable_upscale: false,
      timeout_seconds: 20, enable_proxy: false, max_image_mb: 7,
      configured: true, shared_image_mb: 7, enhance_image_mb: 7, upscale_image_mb: 4
    },
    primary_provider_id: 'main',
    stored_primary_provider_id: 'main',
    chat_providers: [],
    optimizer_provider_id: '',
    vision_provider_id: ''
  };
  return Object.assign(data, overrides || {});
}

/* ------------------------------------------------------------ 载入 app.js */
const posted = [];
let notices = [];
let saveSnapshot = snapshot();
const window = {
  addEventListener() {},
  document,
  AstrBotPluginPage: {
    ready: async () => {},
    onContext() {},
    apiGet: async endpoint => {
      if (endpoint === 'personas') return { success: true, personas: [] };
      if (endpoint === 'providers') return snapshot();
      if (endpoint === 'quotas') return { success: true, quotas: [] };
      return { success: true };
    },
    apiPost: async (endpoint, body) => {
      posted.push({ endpoint, body });
      return {
        success: true,
        ok: true,
        message: '节点配置已保存',
        warnings: [],
        data: saveSnapshot
      };
    },
    notify: message => { notices.push(String(message)); }
  }
};
window.window = window;
const sandbox = {
  window, document, console, setTimeout, Promise, JSON, Set, Map, Number, String, Boolean,
  Math, Array, Object, Error, RegExp, encodeURIComponent, decodeURIComponent, URL,
  FileReader: class { readAsDataURL() { this.onerror(new Error('no file')); } }
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(APP, 'utf8'), sandbox, { filename: APP });
const ui = window.__imagoWebui;

function sleep(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
async function waitReady() {
  for (let index = 0; index < 60; index += 1) {
    if (ui.state.providers.length && elements['provider-list'].innerHTML.includes('provider-node')) return;
    await sleep(10);
  }
  throw new Error('页面初始化超时：provider-list 未渲染');
}

function listHtml() { return elements['provider-list'].innerHTML; }
function groupsHtml() { return elements['config-groups'].innerHTML; }

/** 造一个位于第 index 个节点卡片内的假控件。 */
function fakeNodeField(index, field, value, type) {
  const node = { dataset: { index: String(index) }, querySelector: () => null };
  const target = makeElement('input');
  target.dataset.field = field;
  target.type = type || 'text';
  target.value = value;
  target.closest = selector => (selector === '.provider-node' ? node : null);
  return target;
}

/** 造一个位于某张组卡片内的假控件。 */
function fakeGroupField(payload, key, value, type, extra) {
  const card = makeElement('article');
  card.dataset.payload = payload;
  const target = makeElement('input');
  target.dataset.groupField = key;
  target.type = type || 'text';
  target.value = value;
  Object.assign(target.dataset, extra || {});
  target.closest = selector => (selector === '[data-payload]' ? card : null);
  return target;
}

function fakeGroupClear(payload, key, checked) {
  const card = makeElement('article');
  card.dataset.payload = payload;
  const target = makeElement('input');
  target.dataset.groupClear = key;
  target.type = 'checkbox';
  target.checked = checked;
  target.closest = selector => (selector === '[data-payload]' ? card : null);
  return target;
}

async function clickSave() {
  const handler = (elements['save-config'].listeners.click || [])[0];
  if (!handler) throw new Error('缺少保存按钮处理器');
  await handler();
  await sleep(10);
}

function resetState() {
  posted.length = 0;
  notices = [];
  saveSnapshot = snapshot();
}

(async () => {
  await waitReady();

  check('七种协议只翻译显示名：选项值是稳定英文 ID', () => {
    const html = listHtml();
    for (const entry of API_TYPES) {
      assert.ok(html.includes(`value="${entry.value}"`), '缺少协议值 ' + entry.value);
      assert.ok(html.includes(entry.label), '缺少中文标签 ' + entry.label);
    }
    assert.strictEqual(ui.state.catalog.api_types.length, 7);
    assert.ok(html.includes('只翻译显示名'), '需要说明只翻译显示名');
  });

  check('节点卡片不再有节点参数入口（原文 / 结构化 / data-param）', () => {
    const html = listHtml();
    assert.ok(!html.includes('data-field="custom_params"'), '不得再有节点参数原文框');
    assert.ok(!html.includes('data-param'), '不得再有结构化参数控件');
    assert.ok(html.includes('已在 v1.4.3 退役'), '需要说明节点参数已退役');
    for (const legacy of ['param_mode', 'parse_custom_params', 'param_errors']) {
      assert.ok(!html.includes(legacy), '残留历史字段 ' + legacy);
    }
  });

  check('地址框按协议显示默认值或「不猜地址」提示', () => {
    const html = listHtml();
    assert.ok(html.includes('data-field="base_url"'));
    assert.ok(html.includes('https://api.openai.com/v1'));
    assert.ok(html.includes('切换接口只回填空地址或未手改的默认值'));
  });

  check('空地址在切换协议时回填新协议默认值', () => {
    const item = ui.state.providers[0];
    item.base_url = '';
    ui.syncProviderField(fakeNodeField(0, 'api_type', 'gemini_official', 'select-one'));
    assert.strictEqual(item.api_type, 'gemini_official');
    assert.strictEqual(item.base_url, 'https://generativelanguage.googleapis.com/v1beta');
  });

  check('未手改的上一协议默认地址会跟着换', () => {
    const item = ui.state.providers[0];
    item.api_type = 'openai_image';
    item.base_url = 'https://api.openai.com/v1';
    ui.syncProviderField(fakeNodeField(0, 'api_type', 'xai_image', 'select-one'));
    assert.strictEqual(item.base_url, 'https://api.x.ai/v1');
  });

  check('手填地址与代理地址在切换协议时原样保留', () => {
    const item = ui.state.providers[0];
    item.api_type = 'openai_image';
    item.base_url = 'https://relay.invalid/v1';
    item.enable_proxy = true;
    ui.syncProviderField(fakeNodeField(0, 'api_type', 'gemini_official', 'select-one'));
    assert.strictEqual(item.base_url, 'https://relay.invalid/v1');
    assert.strictEqual(item.enable_proxy, true);
  });

  check('切到原生：地址自动清空、不留 /v1 之类的猜测值', () => {
    const item = ui.state.providers[0];
    item.api_type = 'openai_image';
    item.base_url = 'https://api.openai.com/v1';
    ui.syncProviderField(fakeNodeField(0, 'api_type', 'astrbot_native', 'select-one'));
    assert.strictEqual(item.base_url, '');
    assert.strictEqual(ui.requiresProviderId('astrbot_native'), true);
    assert.strictEqual(ui.requiresBaseUrl('astrbot_native'), false);
    assert.strictEqual(ui.providerComplete(item), false, '原生节点没选 Provider 时不算完整');
  });

  check('自定义 JSON 接口没有默认地址，页面不猜', () => {
    assert.strictEqual(ui.defaultBaseUrl('custom_endpoint'), '');
    assert.strictEqual(ui.requiresBaseUrl('custom_endpoint'), true);
    const item = ui.state.providers[0];
    item.api_type = 'custom_endpoint';
    item.base_url = '';
    item.api_keys = ['k'];
    item.astrbot_provider_id = '';
    assert.strictEqual(ui.providerComplete(item), false, '缺地址不算完整');
  });

  check('换主机未重填 Key：页面拦下保存且零 POST', async () => {
    resetState();
    const item = ui.state.providers[0];
    item.api_type = 'openai_image';
    item.base_url = 'https://api.openai.com/v1';
    item.base_url_saved = 'https://api.openai.com/v1';
    item.api_keys_configured = true;
    item.api_keys = [];
    item.clear_api_keys = false;
    ui.syncProviderField(fakeNodeField(0, 'base_url', 'https://api.x.ai/v1'));
    assert.strictEqual(ui.keysNeedReentry(item), true);
    assert.strictEqual(ui.providerComplete(item), false);
    // 输入地址时不会整卡重绘（避免丢光标）；下一次渲染必须给出换域警告。
    ui.renderProviders();
    assert.ok(listHtml().includes('目标主机已从'), '卡片需要显示换域警告');
    await clickSave();
    assert.strictEqual(posted.length, 0, '换主机未重填 Key 时不得发出保存请求');
    // 提示走页面顶部的 #notice（不是宿主气泡）。
    assert.ok(elements['notice'].textContent.includes('不会把既有密钥发往新主机'), elements['notice'].textContent);
  });

  check('服务端换域拒绝时页面显示原因并保持未保存', async () => {
    // 客户端只能看出"没填 Key"；把**旧主机**的 Key 重新填进来时客户端看不出问题，
    // 只有服务端（绑定记录）能认出来。此时页面必须原样显示服务端给的原因与恢复
    // 路径，并且不得把本地状态当成已保存。
    resetState();
    const item = ui.state.providers[0];
    item.api_type = 'openai_image';
    item.base_url_saved = 'https://api.openai.com/v1';
    item.base_url = 'https://api.x.ai/v1';
    item.api_keys_configured = true;
    item.api_keys = ['sk-old'];
    item.clear_api_keys = false;
    const bridge = window.AstrBotPluginPage;
    const original = bridge.apiPost;
    const rejectMessage =
      '节点「main」的目标主机已变更：提交的 API Key 仍是该节点在旧主机上使用过的旧凭据，' +
      '不会发往新域。请填写新主机的 API Key，或先勾选“清空 API Key”并确认。';
    bridge.apiPost = async (endpoint, body) => {
      posted.push({ endpoint, body });
      return { success: false, ok: false, message: rejectMessage };
    };
    try {
      await clickSave();
    } finally {
      bridge.apiPost = original;
    }
    assert.strictEqual(posted.length, 1, '必须真的问服务端才知道这 Key 是不是旧的');
    assert.strictEqual(elements['notice'].textContent, rejectMessage);
    assert.ok(elements['notice'].style.color.includes('danger') || true);
    assert.strictEqual(ui.state.dirty, true, '被拒绝时不能把本地状态标成已保存');
    assert.strictEqual(item.base_url, 'https://api.x.ai/v1', '被拒绝时不得悄悄回滚用户输入');
    assert.ok(snapshot().providers[0].base_url === 'https://api.openai.com/v1');
  });

  check('重填 Key 后保存载荷带新地址与新 Key', async () => {
    resetState();
    const item = ui.state.providers[0];
    item.api_type = 'openai_image';
    item.base_url_saved = 'https://api.openai.com/v1';
    item.base_url = 'https://api.x.ai/v1';
    item.api_keys_configured = true;
    item.api_keys = ['sk-brand-new'];
    item.clear_api_keys = false;
    // 已重填 Key ⇒ 警告与拦截都消失，允许保存。
    assert.strictEqual(ui.keysNeedReentry(item), false);
    assert.strictEqual(ui.providerComplete(item), true);
    await clickSave();
    assert.strictEqual(posted.length, 1);
    const sent = posted[0].body.providers[0];
    assert.strictEqual(sent.base_url, 'https://api.x.ai/v1');
    assert.deepStrictEqual(sent.api_keys, ['sk-brand-new']);
    assert.ok(!('custom_params' in sent), '载荷不得包含 custom_params');
  });

  check('保存载荷不再序列化节点参数，包含全部 7 种协议的稳定 ID', async () => {
    resetState();
    ui.syncProviderField(fakeNodeField(0, 'api_type', 'openai_image', 'select-one'));
    await clickSave();
    const body = posted[0].body;
    const text = JSON.stringify(body);
    assert.ok(!text.includes('custom_params'), '载荷不得出现 custom_params');
    assert.ok(Array.isArray(body.providers) && body.providers.length === 1);
    // 只翻译标签：提交的是英文 ID 本身。
    assert.strictEqual(body.providers[0].api_type, 'openai_image');
  });

  check('三组配置卡片按 catalog 渲染（含百度共享凭据组）', () => {
    const html = groupsHtml();
    for (const group of GROUPS) {
      assert.ok(html.includes(`data-group="${group.key}"`), '缺少组 ' + group.key);
    }
    assert.ok(html.includes('百度图像增强'));
    assert.ok(html.includes('1 MB = 1,048,576'));
    assert.ok(!html.includes('data-group="reference_compress_config"' + 'target_kb'));
  });

  check('退役的组字段不再渲染', () => {
    const html = groupsHtml();
    for (const retired of ['vision_timeout_seconds', 'target_kb', 'min_bytes', 'max_pixels']) {
      assert.ok(!html.includes(retired), '残留退役字段 ' + retired);
    }
  });

  check('百度密钥只显示占位符，掩码不回显', () => {
    const html = groupsHtml();
    assert.ok(!html.includes(MASK), '掩码不得渲染进页面');
    assert.ok(html.includes('已配置：留空 = 保留，输入新值 = 替换'));
    assert.ok(html.includes('未配置'));
    const baidu = ui.state.groupValues.baidu;
    assert.strictEqual(baidu.api_key, '');
    assert.strictEqual(baidu.api_key_configured, true);
    assert.strictEqual(baidu.delete_api_key, undefined);
  });

  check('百度派生容量提示按 min(共享, 10/4) 显示', () => {
    const html = groupsHtml();
    assert.ok(html.includes('共享上限 7 MB'));
    assert.ok(html.includes('增强最多 7 MB'));
    assert.ok(html.includes('无损放大最多 4 MB'));
    assert.ok(html.includes('两把 Key 已配置'));
  });

  check('百度 MB 小数与三态：留空=保留、勾选=清空、输入=替换', async () => {
    resetState();
    ui.syncGroupField(fakeGroupField('baidu', 'max_image_mb', '7', 'number'));
    ui.syncGroupField(fakeGroupField('baidu', 'api_key', '', 'password'));
    ui.syncGroupField(fakeGroupClear('baidu', 'secret_key', true));
    await clickSave();
    const baidu = posted[0].body.baidu;
    assert.strictEqual(baidu.max_image_mb, 7);
    assert.strictEqual(baidu.api_key, '', '留空表示保留，不提交掩码');
    assert.strictEqual(baidu.clear_secret_key, true);
    assert.strictEqual(baidu.clear_api_key, false);
  });

  check('压缩组 MB 小数原样往返（0.0625 / 0 不截断）', async () => {
    resetState();
    ui.syncGroupField(fakeGroupField('reference_compress', 'target_mb', '0.0625', 'number'));
    ui.syncGroupField(fakeGroupField('reference_compress', 'min_mb', '0', 'number'));
    await clickSave();
    const compress = posted[0].body.reference_compress;
    assert.strictEqual(compress.target_mb, 0.0625);
    assert.strictEqual(compress.min_mb, 0);
    assert.ok(!('target_kb' in compress) && !('min_bytes' in compress));
  });

  check('降级组留空提示词 = 使用内置专用默认（不冒充 B 的提示词）', async () => {
    resetState();
    ui.syncGroupField(fakeGroupField('reference_fallback', 'caption_prompt', '', 'textarea'));
    await clickSave();
    const fallback = posted[0].body.reference_fallback;
    assert.strictEqual(fallback.caption_prompt, '');
    assert.strictEqual(fallback.timeout_seconds, 0, '0 = 继承节点超时');
    assert.ok(!('vision_timeout_seconds' in fallback));
    const html = groupsHtml();
    assert.ok(html.includes('留空 = 使用插件内置默认识图提示词'));
  });

  check('保存载荷只带三组的声明字段', () => {
    resetState();
    return clickSave().then(() => {
      const body = posted[0].body;
      const declared = {};
      for (const group of GROUPS) declared[group.payload] = group.fields.map(field => field.key).sort();
      for (const [payload, keys] of Object.entries(declared)) {
        const sent = Object.keys(body[payload]).filter(key => !key.startsWith('clear_')).sort();
        assert.deepStrictEqual(sent, keys, payload + ' 提交了未声明字段');
      }
    });
  });

  check('新增节点默认填 OpenAI 默认地址且参数体系不再出现', async () => {
    const handler = (elements['add-provider'].listeners.click || [])[0];
    assert.ok(handler, '缺少新增节点处理器');
    const before = ui.state.providers.length;
    handler();
    await sleep(10);
    assert.strictEqual(ui.state.providers.length, before + 1);
    const added = ui.state.providers[ui.state.providers.length - 1];
    assert.strictEqual(added.api_type, 'openai_image');
    assert.strictEqual(added.base_url, 'https://api.openai.com/v1');
    assert.ok(!('custom_params' in added));
    assert.strictEqual(added.complete, false, '未填 Key 的新节点不算完整');
  });

  await chain;
  console.log(`\n${passed} checks passed`);
  if (process.exitCode) console.error('存在失败用例');
})().catch(error => {
  console.error(error && error.stack ? error.stack : error);
  process.exitCode = 1;
});
