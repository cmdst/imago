#!/usr/bin/env node
/**
 * IMAGO·FUSION v1.4.0 管理台前端回归（无第三方依赖）。
 *
 * 用 Node 内置 `vm` 载入真实的 `pages/webui/app.js`，配一个最小 DOM 桩与假 Bridge，
 * 断言“字段表从 catalog 来、保存载荷无损、停用/主节点/参数错误/移动端样式”等行为。
 * 由 `test/test_v140_webui.py` 以子进程调用，也可单独运行：`node test/test_webui_v140.js`。
 * v1.4.0 起实验遮挡整组删除：这里只留「参考图文字降级」单组的数据驱动渲染、
 * 保存载荷与旧快照兼容（T-U1..T-U3/T-Y1）。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const APP = path.join(ROOT, 'pages', 'webui', 'app.js');
const CSS = path.join(ROOT, 'pages', 'webui', 'style.css');
const HTML = path.join(ROOT, 'pages', 'webui', 'index.html');

let passed = 0;
let chain = Promise.resolve();
function check(name, fn) {
  // 串行等待每个用例（含异步 DOM/Bridge 用例），避免并发导致的 posted 状态串台。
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
      if (on) this.set.add(name); else this.set.delete(name);
      return on;
    },
    add(name) { this.set.add(name); },
    remove(name) { this.set.delete(name); },
    contains(name) { return this.set.has(name); }
  };
  el.addEventListener = (type, handler) => { (el.listeners[type] = el.listeners[type] || []).push(handler); };
  el.setAttribute = (key, value) => { el[key] = value; };
  el.getAttribute = key => el[key] ?? null;
  el.focus = () => {};
  el.matches = selector => selector === '[data-fallback-vision]' ? Boolean(el.dataset.fallbackVision !== undefined) : false;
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
  'quota-policy', 'quota-count', 'add-quota-row', 'reference-files',
  'provider-load-status', 'confirm-dialog', 'confirm-message', 'confirm-accept'
];
const elements = {};
for (const id of IDS) {
  elements[id] = makeElement('div');
  elements[id].id = id;
}

const confirmDialog = elements['confirm-dialog'];
confirmDialog.showModal = () => { confirmDialog.open = true; };
function answerConfirmation(value) {
  assert.equal(confirmDialog.open, true);
  confirmDialog.open = false;
  confirmDialog.returnValue = value;
  confirmDialog.listeners.close.splice(0).forEach(handler => handler());
}

const document = {
  querySelector(selector) {
    if (selector.startsWith('#')) return elements[selector.slice(1)] || null;
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeElement(tag); },
  listeners: {},
  addEventListener(type, handler) { (this.listeners[type] = this.listeners[type] || []).push(handler); },
  documentElement: { dataset: {} },
  body: { classList: { set: new Set(), toggle(name, force) { if (force) this.set.add(name); else this.set.delete(name); } } }
};

/* ------------------------------------------------------------ 夹具（与后端 catalog 形状一致） */
function field(key, label, control, type, extra) {
  return Object.assign({ key, label, control, type, default: '', options: [], placeholder: '', help: '说明', max_length: null }, extra || {});
}
const CATALOG = {
  version: 2,
  api_types: [
    { value: 'openai_image', label: 'OpenAI 图像接口', default_base_url: 'https://api.openai.com/v1',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'complexity' },
    { value: 'openai_chat', label: 'OpenAI 对话接口', default_base_url: 'https://api.openai.com/v1',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'reasoning_effort' },
    { value: 'gemini_official', label: 'Gemini 官方接口', default_base_url: 'https://generativelanguage.googleapis.com/v1beta',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'thinking_level' },
    { value: 'dashscope_multimodal', label: '百炼多模态接口', default_base_url: 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'none' },
    { value: 'custom_endpoint', label: '自定义 JSON 接口', default_base_url: '',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'none' },
    { value: 'astrbot_native', label: 'AstrBot 原生服务', default_base_url: '',
      requires_base_url: false, requires_api_keys: false, requires_provider_id: true, thinking: 'none' },
    { value: 'xai_image', label: 'xAI 图像接口', default_base_url: 'https://api.x.ai/v1',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false, thinking: 'none' }
  ],
  thinking_values: ['', 'off', 'low', 'medium', 'high', 'max'],
  thinking_labels: { '': '跟随默认（不发送）', off: '关闭', low: '低', medium: '中', high: '高', max: '最高（协议支持时映射到 xhigh）' },
  groups: [
    { key: 'reference_fallback_config', payload: 'reference_fallback', label: '参考图文字降级',
      description: '节点以「不支持/无效图片输入」拒绝时才在该节点内改用纯文字重试；安全拒绝不降级。',
      fields: [
        { key: 'enable', label: '启用文字降级', control: 'switch', type: 'bool', default: false, help: '默认关闭' },
        { key: 'max_retries_per_node', label: '每节点文字生成次数', control: 'number', type: 'int', default: 1, min: 0, max: 3, help: '0..3，总数不是额外次数' },
        { key: 'caption_max_chars', label: '描述长度上限', control: 'number', type: 'int', default: 200, min: 80, max: 400, help: '80..400' },
        { key: 'caption_prompt', label: '识图提示词', control: 'textarea', type: 'str', default: '', placeholder: '', help: '留空 = 使用插件内置默认', default_prompt: 'DEFAULT' },
        { key: 'timeout_seconds', label: '整段降级共享时长（秒）', control: 'number', type: 'int', default: 0, min: 0, max: 3600, help: '0 = 继承节点超时' },
        { key: 'notify_user', label: '向用户说明', control: 'switch', type: 'bool', default: true, help: '告知已改用文字说明重绘' }
      ] },
    { key: 'reference_compress_config', payload: 'reference_compress', label: '参考图压缩',
      description: '只压出站发送副本一次；关闭时零解码。',
      fields: [
        { key: 'enable', label: '启用参考图压缩', control: 'switch', type: 'bool', default: true, help: '关闭时按原字节发送' },
        { key: 'max_edge', label: '最长边上限', control: 'number', type: 'int', default: 1536, min: 0, max: 4096, help: '0 = 不缩放' },
        { key: 'jpeg_quality', label: 'JPEG 起始质量', control: 'number', type: 'int', default: 85, min: 40, max: 95, help: '40..95' },
        { key: 'target_mb', label: '目标体积（MB）', control: 'number', type: 'float', default: 0.125, min: 0.03125, max: 2, step: 0.03125, help: '范围 0.03125-2（1 MB = 1,048,576 B）' },
        { key: 'min_mb', label: '压缩起点（MB）', control: 'number', type: 'float', default: 0.03125, min: 0, max: 1, step: 0.03125, help: '小于该体积原样发送' },
        { key: 'keep_alpha', label: '保留下透明', control: 'switch', type: 'bool', default: false, help: '默认转白底 JPEG' }
      ] },
    { key: 'baidu_config', payload: 'baidu', label: '百度图像增强与无损放大',
      description: '一对凭据、两个开关；增强尺寸不变，无损放大长宽各 2 倍。',
      fields: [
        { key: 'api_key', label: 'API Key', control: 'secret', type: 'str', default: '', secret: true, help: '留空 = 保留已保存的值' },
        { key: 'secret_key', label: 'Secret Key', control: 'secret', type: 'str', default: '', secret: true, help: '留空 = 保留已保存的值' },
        { key: 'enable_enhance', label: '启用图像清晰度增强', control: 'switch', type: 'bool', default: false, help: '尺寸不变' },
        { key: 'enable_upscale', label: '启用图像无损放大', control: 'switch', type: 'bool', default: false, help: '长宽各 2×' },
        { key: 'timeout_seconds', label: '单张超时（秒）', control: 'number', type: 'int', default: 20, min: 5, max: 60, help: '5..60，两级共享' },
        { key: 'enable_proxy', label: '走插件出站代理', control: 'switch', type: 'bool', default: false, help: '两级共享' },
        { key: 'max_image_mb', label: '共享容量上限（MB）', control: 'number', type: 'int', default: 10, min: 1, max: 10, help: '放大实际最多 4 MB' }
      ] }
  ]
};
const SNAPSHOT = {
  success: true, ok: true,
  providers: [
    { id: 'main', api_type: 'openai_image', enabled: true, thinking: 'high', thinking_carrier: 'complexity',
      label: 'OpenAI 图像接口', default_base_url: 'https://api.openai.com/v1',
      requires_base_url: true, requires_api_keys: true, requires_provider_id: false,
      model: 'gpt-image', reference_image_limit: 0, available_models: [], base_url: 'https://a.invalid',
      api_keys_configured: true, default_size: '1024x1024', timeout: 180, astrbot_provider_id: '',
      stream: false, enable_proxy: false, fallback_order: 0, complete: true, primary: true, primary_disabled: false },
    { id: 'old<主>', api_type: 'astrbot_native', enabled: false, thinking: '', thinking_carrier: 'none',
      label: 'AstrBot 原生服务', default_base_url: '',
      requires_base_url: false, requires_api_keys: false, requires_provider_id: true,
      model: '', reference_image_limit: 0, available_models: [], base_url: '', api_keys_configured: false,
      default_size: '1024x1024', timeout: 180, astrbot_provider_id: 'cpa/x', stream: true,
      enable_proxy: false, fallback_order: 1, complete: true, primary: false, primary_disabled: true }
  ],
  catalog: CATALOG,
  reference_fallback: { enable: false, max_retries_per_node: 1, caption_max_chars: 200, caption_prompt: '',
    timeout_seconds: 0, notify_user: true, vision_provider_id: '', vision_provider_ready: false },
  reference_compress: { enable: true, max_edge: 1536, jpeg_quality: 85, target_mb: 0.125, min_mb: 0.03125, keep_alpha: false },
  baidu: { api_key: '', api_key_configured: false, secret_key: '', secret_key_configured: false,
    enable_enhance: false, enable_upscale: false, timeout_seconds: 20, enable_proxy: false,
    max_image_mb: 10, configured: false, shared_image_mb: 10, enhance_image_mb: 10, upscale_image_mb: 4 },
  primary_provider_id: 'main',
  stored_primary_provider_id: 'old<主>',
  chat_providers: [], optimizer_provider_id: '', vision_provider_id: ''
};

/* ------------------------------------------------------------ 载入 app.js */
const posted = [];
const window = {
  addEventListener() {},
  document,
  AstrBotPluginPage: {
    ready: async () => {},
    onContext() {},
    apiGet: async endpoint => {
      if (endpoint === 'personas') return { success: true, personas: [] };
      if (endpoint === 'providers') return SNAPSHOT;
      if (endpoint === 'quotas') return { success: true, quotas: [] };
      return { success: true };
    },
    apiPost: async (endpoint, body) => {
      posted.push({ endpoint, body });
      return { success: true, ok: true, message: '节点配置已保存', warnings: [{ code: 'param_invalid_value', key: 'timeout', message: '超时无效' }], data: SNAPSHOT };
    }
  }
};
window.window = window;
const sandbox = {
  window, document, console, setTimeout, Promise, JSON, Set, Map, Number, String, Boolean,
  Math, Array, Object, Error, RegExp, encodeURIComponent, decodeURIComponent,
  FileReader: class { readAsDataURL() { this.onerror(new Error('no file')); } }
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(APP, 'utf8'), sandbox, { filename: APP });
const ui = window.__imagoWebui;

function sleep(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
async function waitReady() {
  for (let index = 0; index < 50; index += 1) {
    if (ui.state.providers.length && elements['provider-list'].innerHTML.includes('provider-node')) return;
    await sleep(10);
  }
  throw new Error('页面初始化超时：provider-list 未渲染');
}

(async () => {
  await waitReady();
  const html = elements['provider-list'].innerHTML;
  const groupsHtml = elements['config-groups'].innerHTML;

  check('初始化后渲染两个节点且主节点取自有效值', () => {
    assert.strictEqual(ui.state.providers.length, 2);
    assert.strictEqual(ui.state.primary, 'main');
    assert.strictEqual(ui.state.storedPrimary, 'old<主>');
    assert.ok(html.includes('provider-node'));
  });

  check('存储主节点停用时展示“当前生效”提示', () => {
    const summary = elements['provider-summary'].innerHTML;
    assert.ok(summary.includes('存储主节点'));
    assert.ok(summary.includes('当前生效'));
    assert.ok(summary.includes('main'));
  });

  check('节点启用开关与停用徽章存在', () => {
    assert.ok(html.includes('data-field="enabled"'));
    assert.ok(html.includes('已停用'));
    assert.ok(html.includes('badge-off'));
  });

  check('七协议只翻译标签：稳定英文 ID、中文显示名、默认地址与必填项', () => {
    const expected = {
      openai_image: ['OpenAI 图像接口', 'https://api.openai.com/v1', false],
      openai_chat: ['OpenAI 对话接口', 'https://api.openai.com/v1', false],
      gemini_official: ['Gemini 官方接口', 'https://generativelanguage.googleapis.com/v1beta', false],
      dashscope_multimodal: ['百炼多模态接口', 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation', false],
      custom_endpoint: ['自定义 JSON 接口', '', false],
      astrbot_native: ['AstrBot 原生服务', '', true],
      xai_image: ['xAI 图像接口', 'https://api.x.ai/v1', false]
    };
    for (const entry of CATALOG.api_types) {
      const want = expected[entry.value];
      assert.ok(want, `夹具缺少 ${entry.value}`);
      assert.strictEqual(ui.protocolOf(entry.value).label, want[0], entry.value);
      assert.strictEqual(ui.defaultBaseUrl(entry.value), want[1], entry.value);
      assert.strictEqual(ui.requiresProviderId(entry.value), want[2], entry.value);
    }
    // 只有两种协议不问密钥/地址：native 走宿主 Provider，其余都要地址+密钥。
    assert.strictEqual(ui.requiresApiKeys('astrbot_native'), false);
    assert.strictEqual(ui.requiresApiKeys('custom_endpoint'), true);
  });

  check('节点卡片显示中文协议名与默认地址提示', () => {
    assert.ok(html.includes('OpenAI 图像接口'));
    assert.ok(html.includes('https://api.openai.com/v1'));
    assert.ok(html.includes('只翻译显示名'));
    // native 节点没有地址输入，只有宿主 Provider 绑定。
    const nativeBlock = elements['provider-list'].innerHTML.split('data-index="1"')[1] || '';
    assert.ok(!nativeBlock.includes('data-field="base_url"'));
    assert.ok(nativeBlock.includes('data-field="astrbot_provider_id"'));
  });

  check('接口类型下拉来自 catalog（7 项，含 xai_image，不硬编码）', () => {
    const select = html.match(/<select data-field="api_type">([\s\S]*?)<\/select>/)[1];
    const values = [...select.matchAll(/<option value="([^"]*)"/g)].map(match => match[1]);
    assert.deepStrictEqual(values, CATALOG.api_types.map(item => item.value));
    assert.ok(values.includes('xai_image'));
    assert.ok(html.includes('xAI 图像接口'));
  });

  check('节点卡片没有任何节点级参数控件', () => {
    assert.ok(!html.includes('data-param="'));
    assert.ok(!html.includes('data-field="custom_params"'));
    assert.ok(!html.includes('高级参数原文'));
    // 退役说明必须在卡片里可见，避免旧用户以为功能丢了。
    assert.ok(html.includes('已在 v1.4.3 退役'));
  });

  check('thinking 下拉来自 vocab（6 值）且按协议说明承载', () => {
    const select = html.match(/<select data-field="thinking">([\s\S]*?)<\/select>/)[1];
    assert.strictEqual((select.match(/<option/g) || []).length, 6);
    // openai_image 承载 complexity；native 没有承载 → 只保存不发送。
    assert.ok(html.includes('complexity'));
    assert.ok(html.includes('只保存、不发送'));
  });

  check('旧节点参数绝不回显到页面', () => {
    const markup = elements['provider-list'].innerHTML;
    assert.ok(!markup.includes('size=1536x1024'));
    assert.ok(!markup.includes('data-field="custom_params"'));
    assert.ok(!markup.includes('data-param='));
    assert.ok(!markup.includes('param_mode'));
  });

  check('原生节点独有字段按条件渲染', () => {
    const nativeBlock = html.split('data-index="1"')[1] || '';
    assert.ok(nativeBlock.includes('data-field="astrbot_provider_id"'));
    assert.ok(nativeBlock.includes('data-field="stream"'));
    const imageBlock = html.split('data-index="0"')[1].split('data-index="1"')[0];
    assert.ok(!imageBlock.includes('data-field="astrbot_provider_id"'));
  });

  check('节点名做 HTML 转义（防注入）', () => {
    assert.ok(html.includes('old&lt;主&gt;'));
    assert.ok(!html.includes('old<主>'));
  });

  check('三组按 catalog 渲染出各自的控件（T-U1）', () => {
    assert.ok(groupsHtml.includes('参考图文字降级'));
    ['enable', 'max_retries_per_node', 'caption_max_chars', 'caption_prompt', 'timeout_seconds', 'notify_user']
      .forEach(key => assert.ok(groupsHtml.includes('data-group-field="' + key + '"'), key));
    assert.ok(groupsHtml.includes('参考图压缩'));
    ['max_edge', 'jpeg_quality', 'target_mb', 'min_mb', 'keep_alpha']
      .forEach(key => assert.ok(groupsHtml.includes('data-group-field="' + key + '"'), key));
    assert.ok(groupsHtml.includes('百度图像增强与无损放大'));
    assert.ok(groupsHtml.includes('data-group-clear="api_key"'));
    assert.ok(groupsHtml.includes('默认关闭'));
    // 实验面彻底消失：没有遮挡节点下拉、没有遮挡文案。
    assert.ok(!groupsHtml.includes('occluder_provider_id'));
    assert.ok(!groupsHtml.includes('occlusion_prompt'));
    assert.ok(!groupsHtml.includes('实验'));
    assert.ok(!groupsHtml.includes('遮挡'));
  });


  check('无上限字段不渲染空的 maxlength 属性', () => {
    ui.renderGroups();
    assert.ok(!elements['config-groups'].innerHTML.includes('maxlength=""'));
  });



  check('新接口类型无需改前端即可出现（catalog 驱动）', () => {
    const extended = JSON.parse(JSON.stringify(CATALOG));
    extended.api_types.push({ value: 'future_type', label: '未来接口', param_mode: 'typed', fields: [], capabilities: { quality: 'none', thinking: 'none', references: false } });
    ui.applySnapshot(Object.assign({}, SNAPSHOT, { catalog: extended }));
    const rendered = elements['provider-list'].innerHTML;
    assert.ok(rendered.includes('future_type'));
    assert.ok(rendered.includes('未来接口'));
    ui.applySnapshot(SNAPSHOT);
  });

  check('切换协议只回填空地址或未手改的旧默认，手填地址保留', () => {
    const node = ui.state.providers[0];
    const swatch = makeElement('article');
    swatch.dataset.index = '0';
    const select = makeElement('select');
    select.dataset.field = 'api_type';
    select.closest = () => swatch;

    // ① 手填/代理地址：切换不得改写。
    node.base_url = 'http://127.0.0.1:8317/v1';
    select.value = 'gemini_official';
    ui.syncProviderField(select);
    assert.strictEqual(node.base_url, 'http://127.0.0.1:8317/v1');

    // ② 未手改的旧默认：跟随新协议默认（重新载入快照，协议回到 openai_image）。
    ui.applySnapshot(SNAPSHOT);
    const current = ui.state.providers[0];
    current.base_url = 'https://api.openai.com/v1';
    const swatch2 = makeElement('article');
    swatch2.dataset.index = '0';
    const select2 = makeElement('select');
    select2.dataset.field = 'api_type';
    select2.closest = () => swatch2;
    select2.value = 'xai_image';
    ui.syncProviderField(select2);
    assert.strictEqual(ui.state.providers[0].base_url, 'https://api.x.ai/v1');

    // ③ 空地址：回填新协议默认。
    ui.state.providers[0].base_url = '';
    const select3 = makeElement('select');
    select3.dataset.field = 'api_type';
    select3.closest = () => swatch2;
    select3.value = 'gemini_official';
    ui.syncProviderField(select3);
    assert.strictEqual(ui.state.providers[0].base_url, 'https://generativelanguage.googleapis.com/v1beta');
    ui.applySnapshot(SNAPSHOT);
  });

  check('保存载荷 15 键且完全没有节点参数通道', () => {
    const payload = ui.buildProviderPayload();
    const entry = payload.providers[0];
    ['enabled', 'thinking', 'api_keys', 'fallback_order', 'timeout', 'default_size', 'base_url'].forEach(key => {
      assert.ok(Object.prototype.hasOwnProperty.call(entry, key), '缺少键 ' + key);
    });
    ['custom_params', 'params', 'param_errors', 'param_mode', 'capabilities'].forEach(key => {
      assert.ok(!Object.prototype.hasOwnProperty.call(entry, key), '不应提交 ' + key);
    });
    // 15 键精确相等：多一个旧键都会让旧客户端「偷偷写回」。
    assert.deepStrictEqual(Object.keys(entry).sort(), [
      'api_keys', 'api_type', 'astrbot_provider_id', 'available_models', 'base_url',
      'default_size', 'enable_proxy', 'enabled', 'fallback_order', 'id', 'model',
      'reference_image_limit', 'stream', 'thinking', 'timeout'].sort());
    assert.strictEqual(JSON.stringify(entry.api_keys), '[]');
    assert.strictEqual(entry.astrbot_provider_id, '');
    assert.strictEqual(entry.stream, false);
  });

  check('保存载荷只发三组声明字段且不含只读/派生值（T-U2）', () => {
    const payload = ui.buildProviderPayload();
    assert.deepStrictEqual(Object.keys(payload.reference_fallback).sort(),
      ['caption_max_chars', 'caption_prompt', 'enable', 'max_retries_per_node', 'notify_user', 'timeout_seconds'].sort());
    assert.deepStrictEqual(Object.keys(payload.reference_compress).sort(),
      ['enable', 'jpeg_quality', 'keep_alpha', 'max_edge', 'min_mb', 'target_mb'].sort());
    // 百度组额外带两个显式 clear 标记（三态：留空=保留，非空=替换，勾选=清空）。
    assert.deepStrictEqual(Object.keys(payload.baidu).sort(),
      ['api_key', 'clear_api_key', 'clear_secret_key', 'enable_enhance', 'enable_proxy',
       'enable_upscale', 'max_image_mb', 'secret_key', 'timeout_seconds'].sort());
    assert.strictEqual(payload.baidu.clear_api_key, false);
    assert.strictEqual(payload.baidu.clear_secret_key, false);
    // 只读/派生值绝不回传。
    ['vision_provider_id', 'vision_provider_ready', 'configured', 'shared_image_mb',
     'enhance_image_mb', 'upscale_image_mb'].forEach(key => {
      for (const group of ['reference_fallback', 'reference_compress', 'baidu']) {
        assert.ok(!(key in payload[group]), group + ' 不应提交 ' + key);
      }
    });
    assert.ok(!('experimental_reference' in payload));
  });



  check('改动字段会标脏并更新 payload', () => {
    const nodeElement = makeElement('article');
    nodeElement.dataset.index = '0';
    const target = makeElement('input');
    target.dataset.field = 'thinking';
    target.value = 'low';
    target.type = 'text';
    target.parent = nodeElement;
    nodeElement.closest = () => nodeElement;
    target.closest = () => nodeElement;
    ui.syncProviderField(target);
    assert.strictEqual(ui.state.providers[0].thinking, 'low');
    assert.strictEqual(ui.state.dirty, true);
    const payload = ui.buildProviderPayload();
    assert.strictEqual(payload.providers[0].thinking, 'low');
  });

  check('FF-01 未点选主节点时普通保存不提交 primary_provider_id', () => {
    assert.ok(!('primary_provider_id' in ui.buildProviderPayload()));
    const fake = makeElement('button');
    fake.dataset.primary = '0';
    fake.closest = selector => selector === '[data-primary]' ? fake : null;
    document.listeners.click[0]({ target: fake });
    assert.strictEqual(ui.state.primaryChosen, true);
    assert.strictEqual(ui.buildProviderPayload().primary_provider_id, ui.state.primary);
    ui.state.primaryChosen = false;
  });

  check('FF-07 已有节点 ID 只读；新增节点连续键入不重渲染', () => {
    assert.ok(html.includes('已有节点的 ID 只读'));
    const before = elements['provider-list'].innerHTML;
    assert.ok(/data-field="id"[^>]*readonly/.test(before));
    elements['add-provider'].listeners.click[0]();
    const index = ui.state.providers.length - 1;
    assert.strictEqual(ui.state.providers[index].isNew, true);
    const root = elements['provider-list'];
    let htmlValue = root.innerHTML;
    let renders = 0;
    Object.defineProperty(root, 'innerHTML', {
      configurable: true,
      get() { return htmlValue; },
      set(value) { renders += 1; htmlValue = String(value); }
    });
    const nodeElement = makeElement('article');
    nodeElement.dataset.index = String(index);
    nodeElement.closest = () => nodeElement;
    const fieldInput = makeElement('input');
    fieldInput.dataset.field = 'id';
    fieldInput.type = 'text';
    fieldInput.closest = () => nodeElement;
    renders = 0;
    fieldInput.value = 'my-node';
    ui.syncProviderField(fieldInput);
    fieldInput.value = 'my-node-2';
    ui.syncProviderField(fieldInput);
    assert.strictEqual(renders, 0, 'ID 输入过程中不应整体重渲染');
    assert.strictEqual(ui.state.providers[index].id, 'my-node-2');
    ui.state.providers.pop();
    ui.renderProviders();
  });

  check('FF-R2-01 确认文案区分 HTTP 强制停用与 native 保留鉴权/启停', () => {
    const httpMsg = ui.clearConfirmMessage([{ id: 'main', api_type: 'openai_image' }]);
    assert.ok(httpMsg.includes('强制停用'), 'HTTP 文案必须说明服务端强制停用');
    assert.ok(httpMsg.includes('无法发起调用'));
    const nativeMsg = ui.clearConfirmMessage([{ id: 'old<主>', api_type: 'astrbot_native' }]);
    assert.ok(nativeMsg.includes('原生 Provider 鉴权'), nativeMsg);
    assert.ok(nativeMsg.includes('节点启停'), nativeMsg);
    assert.ok(!nativeMsg.includes('强制停用该节点'), 'native 不应被描述为强制停用');
  });

  check('FF-R2-01 取消零 POST；确认后 clear flag 进入 POST 并保留到成功', async () => {
    ui.applySnapshot(SNAPSHOT);
    let released = ui.state.providers.find(item => item.id === 'main');
    released.api_keys_configured = true;
    released.clear_api_keys = true;
    const postedBefore = posted.length;
    elements['save-config'].listeners.click[0]();
    answerConfirmation('cancel');
    await sleep(30);
    assert.strictEqual(posted.length, postedBefore, '取消时不得发送保存请求');
    released = ui.state.providers.find(item => item.id === 'main');
    assert.strictEqual(released.clear_api_keys, false, '取消后应复位临时 flag');
    assert.strictEqual(released.enabled, true, '取消不得本地改启停');

    released.api_keys_configured = true;
    released.clear_api_keys = true;
    released.enabled = true;
    elements['save-config'].listeners.click[0]();
    answerConfirmation('accept');
    await sleep(50);
    const body = posted[posted.length - 1].body;
    const entry = body.providers.find(item => item.id === 'main');
    assert.strictEqual(entry.clear_api_keys, true, '确认后必须把 clear flag 带进 POST');
    assert.strictEqual(entry.enabled, true, '服务端负责强制停用，前端不得伪造 enabled=false');
    const after = ui.state.providers.find(item => item.id === 'main');
    assert.strictEqual(after.clear_api_keys, false, '成功回包后应由 snapshot 复位临时 flag');
  });

  check('FF-03 删除只提交显式名单（旧快照有、当前列表没有的 ID）', () => {
    ui.applySnapshot(SNAPSHOT);
    ui.state.providers = ui.state.providers.filter(item => item.id !== 'old<主>');
    const payload = ui.buildProviderPayload();
    assert.strictEqual(JSON.stringify(payload.deleted_provider_ids), JSON.stringify(['old<主>']));
    ui.applySnapshot(SNAPSHOT);
  });

  check('保存后应用返回快照并展示 warnings', async () => {
    elements['save-config'].listeners.click[0]();
    await sleep(50);
    assert.ok(posted.length >= 1);
    assert.strictEqual(posted[posted.length - 1].endpoint, 'providers/save');
    assert.ok(elements['provider-warnings'].innerHTML.includes('超时无效'));
  });

  check('style.css 仅一个 max-width 断点且新字段区在窄屏单列', () => {
    const css = fs.readFileSync(CSS, 'utf8');
    const breaks = css.match(/@media\s*\(max-width/g) || [];
    assert.strictEqual(breaks.length, 1);
    assert.ok(css.includes('@media(max-width:760px)'));
    const mobile = css.slice(css.indexOf('@media(max-width:760px)'));
    assert.ok(mobile.includes('.field-grid'));
    assert.ok(mobile.includes('.group-fields'));
    assert.ok(mobile.includes('grid-template-columns:1fr'));
  });

  check('index.html 引入新增容器且不含内联脚本', () => {
    const source = fs.readFileSync(HTML, 'utf8');
    ['provider-summary', 'provider-warnings', 'config-groups', 'provider-list'].forEach(id => {
      assert.ok(source.includes('id="' + id + '"'), '缺少 #' + id);
    });
    assert.ok(!/<script(?![^>]*src=)/.test(source));
  });

  check('app.js 不复制字段表（无 7 类型硬编码数组）', () => {
    const source = fs.readFileSync(APP, 'utf8');
    assert.ok(!source.includes("'openai_image','openai_chat'"));
    assert.ok(!source.includes('"openai_image","openai_chat"'));
    assert.ok(!source.includes("quality:'high'"));
  });

  if (process.env.IMAGO_WEBUI_CATALOG) {
    check('夹具 catalog 与真实 API 输出一致（桥接）', () => {
      const live = JSON.parse(fs.readFileSync(process.env.IMAGO_WEBUI_CATALOG, 'utf8'));
      assert.strictEqual(CATALOG.version, live.version);
      const liveByValue = {};
      for (const entry of live.api_types) liveByValue[entry.value] = entry;
      assert.deepStrictEqual(CATALOG.api_types.map(item => item.value), live.api_types.map(item => item.value));
      assert.deepStrictEqual(live.groups.map(group => group.key), [...CATALOG.groups.map(group => group.key), 'task_config']);
      const task = live.groups.find(group => group.key === 'task_config');
      assert.strictEqual(task.payload, 'task');
      assert.deepStrictEqual(task.fields.map(({ key, control, type, default: initial }) => [key, control, type, initial]),
        [['debug_mode', 'switch', 'bool', false]]);
      for (const entry of CATALOG.api_types) {
        const real = liveByValue[entry.value];
        assert.ok(real, '真实 catalog 缺少 ' + entry.value);
        assert.strictEqual(entry.label, real.label, entry.value + ' label');
        assert.strictEqual(entry.default_base_url, real.default_base_url, entry.value + ' default_base_url');
        assert.strictEqual(entry.requires_base_url, real.requires_base_url, entry.value + ' requires_base_url');
        assert.strictEqual(entry.requires_api_keys, real.requires_api_keys, entry.value + ' requires_api_keys');
        assert.strictEqual(entry.requires_provider_id, real.requires_provider_id, entry.value + ' requires_provider_id');
        assert.strictEqual(entry.thinking, real.thinking, entry.value + ' thinking');
      }
      for (const group of CATALOG.groups) {
        const real = live.groups.find(item => item.key === group.key);
        assert.deepStrictEqual(group.fields.map(f => f.key), real.fields.map(f => f.key), group.key + ' fields');
      }
    });
  }

  await chain;
  if (process.exitCode) {
    console.error('前端回归失败：' + passed + ' 项通过，存在失败项');
    process.exit(1);
  }
  console.log('PASS 全部 ' + passed + ' 项前端回归');
})().catch(error => {
  console.error('FAIL 测试运行异常');
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
