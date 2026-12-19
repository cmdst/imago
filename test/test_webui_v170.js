'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { createContext, runInContext } = require('node:vm');

const filename = join(__dirname, '../pages/webui/app.js');
const source = readFileSync(filename, 'utf8');
const copy = value => JSON.parse(JSON.stringify(value));
const deferred = () => { let send; const promise = new Promise(resolve => { send = resolve; }); return { promise, send }; };
const review = {
  enable: false, provider_id: '', safety: true, safety_level: 'standard', defects: true, defects_level: 'standard',
  semantics: true, semantics_level: 'standard', max_redraws: 1, network_retries: 1, final_policy: 'block', timeout_seconds: 15,
};
const snapshot = patch => ({success: true, chat_providers: [], settings: {
  optimizer_config: {}, task_config: {}, persona_config: {}, storage_config: {}, quota_config: {},
  reference_compress_config: {}, reference_fallback_config: {}, baidu_config: {},
  image_review_config: {...review, ...patch},
}});

// Node controls races and malformed receipts precisely. Delegation, layout and the
// opaque SDK frame run separately against Chromium in test/browser/studio-v170.cjs.
function boot(...responses) {
  const calls = [], nodes = new Map(), timers = new Map();
  const element = () => ({
    classList: {toggle() {}}, value: '', attributes: {}, querySelectorAll: () => [],
    setAttribute(key, value) { this.attributes[key] = value; }, append(node) { this.last = node; },
    focus() {},
  });
  const el = key => { if (!nodes.has(key)) nodes.set(key, element()); return nodes.get(key); };
  const bridge = (path, data) => { calls.push([path, copy(data)]); return responses.shift(); };
  const document = {querySelector: el, createElement: element, addEventListener() {}};
  const window = {addEventListener() {}, AstrBotPluginPage: {apiGet: bridge, apiPost: bridge}};
  const ctx = createContext({window, document,
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; }, clearTimeout(fn) { timers.delete(fn); },
  });
  runInContext(source, ctx, {filename});
  const ui = window.__imagoWebui;
  const internals = runInContext('({editSetting,stopTaskPolling,stageName,timelineHtml,taskElapsed,assignmentHtml,playgroundCompanionLimit})', ctx);
  ui.state.view = 'tasks';
  const toggle = (key, checked) => {
    const path = `image_review_config.${key}`;
    const input = el(`#review-panel [data-cfg-bool="${path}"]`);
    input.checked = checked;
    return ui.toggleSettingsField(input, path);
  };
  const tick = () => {
    assert.equal(timers.size, 1, 'exactly one next poll');
    const [[fn, ms]] = timers;
    assert.ok(ms >= 1000 && ms <= 5000);
    timers.delete(fn);
    return fn();
  };
  return {...ui, ...internals, calls, el, document, timers, tick, toggle};
}

test('审查：接受边界与旧版缺组；读过新配置后拒绝回退或损坏的全量回执', () => {
  const ui = boot();
  const old = snapshot();
  delete old.settings.image_review_config;
  ui.applySettings(old);
  assert.equal(ui.state.config.image_review_config, undefined);
  ui.applySettings(snapshot({max_redraws: 0, network_retries: 2, timeout_seconds: 3, safety_level: 'strict'}));
  const maximum = snapshot({max_redraws: 2, network_retries: 0, timeout_seconds: 60, defects_level: 'lenient', final_policy: 'warn'});
  ui.applySettings(maximum);
  assert.throws(() => ui.applySettings(old), /成图审查/);
  for (const [key, value] of Object.entries({enable: 0, provider_id: null, safety: 'false', defects: 1, semantics: [],
    safety_level: 'low', defects_level: 'constructor', semantics_level: 'toString', final_policy: 'pass',
    max_redraws: 3, network_retries: false, timeout_seconds: '15'})) {
    assert.throws(() => ui.applySettings(snapshot({[key]: value})), /审查|重绘/, key);
    assert.deepEqual(copy(ui.state.settingsBaseline), maximum.settings);
  }
});

test('审查：超界、小数、空字段不发请求；错误或前后不一致的保存回执保留草稿', async () => {
  for (const [key, values] of Object.entries({max_redraws: [-1, 3, 1.1, null], network_retries: [-1, 3, 1.1, null], timeout_seconds: [2, 61, 3.5, null]})) {
    const ui = boot();
    ui.applySettings(snapshot());
    for (const value of values) {
      ui.editSetting(`image_review_config.${key}`, value);
      assert.equal(await ui.saveSettings(), false);
      assert.equal(ui.state.settingsEdits.size, 1);
    }
    assert.deepEqual(ui.calls, []);
  }
  const ui = boot({success: false, message: '写入被拒绝'}, snapshot());
  ui.applySettings(snapshot({provider_id: 'old'}));
  ui.editSetting('image_review_config.provider_id', '');
  ui.editSetting('image_review_config.timeout_seconds', 60);
  await assert.rejects(ui.saveSettings(), /写入被拒绝/);
  await assert.rejects(ui.saveSettings(), /未按预期保存/);
  assert.equal(ui.state.settingsEdits.size, 2);
  assert.deepEqual(ui.calls, Array(2).fill(['settings/save', {settings: {image_review_config: {provider_id:'',timeout_seconds:60}}}]));
  assert.equal(ui.state.settingsBaseline.image_review_config.provider_id, 'old');
});

test('审查：两个开关逆序完成、同字段连击、失败回滚均不覆盖其他开关及跨页草稿', async () => {
  const a = deferred(), b = deferred();
  const ui = boot(a.promise, b.promise, snapshot({safety:true}), {success:true,settings:{}}, {success:false});
  ui.applySettings(snapshot());
  ui.editSetting('task_config.timeout', 90);
  ui.editSetting('image_review_config.safety_level', 'strict');
  const first = ui.toggle('enable', true);
  const second = ui.toggle('defects', false);
  await ui.toggle('enable', false);
  await ui.saveAll();
  assert.equal(ui.state.pendingToggles.size, 2);
  assert.deepEqual(ui.calls, [
    ['settings/save', {settings: {image_review_config: {enable:true}}}],
    ['settings/save', {settings: {image_review_config: {defects:false}}}],
  ]);
  b.send(snapshot({defects:false}));
  await second;
  ui.editSetting('image_review_config.timeout_seconds', 42);
  a.send(snapshot({enable:true}));
  await first;
  for (const key of ['safety','semantics','safety']) {
    await ui.toggle(key, false);
    const input = ui.el(`#review-panel [data-cfg-bool="image_review_config.${key}"]`);
    assert.ok(input.checked && !input.disabled && input.attributes['aria-checked'] === 'true');
    assert.equal(input.attributes['aria-busy'], 'false');
  }
  const saved = {...review, enable:true, defects:false};
  assert.deepEqual(copy(ui.state.settingsBaseline.image_review_config), saved);
  assert.deepEqual(copy(ui.state.config.image_review_config), {...saved, safety_level:'strict', timeout_seconds:42});
  assert.equal(ui.state.config.task_config.timeout, 90);
  assert.equal(ui.state.settingsEdits.size, 3);
  assert.equal(ui.state.pendingToggles.size, 0);
});

const active = id => ({task_id:id, state:'running', live:true, stage:'deciding_references', elapsed_seconds:3});
const history = {task_id:'old', output_name:'fixture.png', state:'succeeded', elapsed_ms:2000};
const list = (...tasks) => ({success:true, tasks, active_count:tasks.filter(row => row.live).length});

test('画廊：新增和重复 ID 合并，两个活动 ID 同时消失也只补一次全量，缓存缩略图不重取', async () => {
  const a = active('a'), b = active('b');
  const ui = boot(list(a, history), {success:true, data_url:'data:image/png;base64,AAAA'},
    list(b, a, {...a, stage:'rewriting'}), list(), list({...a, live:false, state:'failed'}, history));
  await ui.loadTasks();
  await ui.tick();
  assert.deepEqual(copy(ui.state.tasks).map(row => row.task_id), ['b','a','old']);
  assert.match(ui.el('#task-list').innerHTML, /改写提示词/);
  await ui.tick();
  assert.equal(ui.timers.size, 0);
  assert.equal(ui.state.tasks[0].state, 'failed');
  assert.deepEqual(ui.calls, [['tasks',{limit:30}],['task-image',{task_id:'old',name:'fixture.png',size:'thumb'}],
    ['tasks',{live:1}],['tasks',{live:1}],['tasks',{limit:30}]]);
});

test('画廊：活动数大于历史上限时跟踪所有活动 ID；离页后忽略迟到结果', async () => {
  const slow = deferred();
  const ui = boot(list(...Array.from({length:31}, (_, i) => active(`job-${i}`))), slow.promise);
  await ui.loadTasks();
  assert.equal(ui.state.tasks.length, 31);
  const pending = ui.tick();
  assert.equal(ui.timers.size, 0);
  ui.state.view = 'review';
  ui.stopTaskPolling();
  slow.send(list());
  await pending;
  assert.equal(ui.calls.length, 2);
  assert.equal(ui.state.tasks.length, 31);
  assert.equal(ui.timers.size, 0);
});

test('画廊：旧 running 不触发轮询；离页或后台不读取；旧时长、阶段兼容', async () => {
  const ui = boot({success:true,tasks:[{task_id:'old', state:'running'}]});
  await ui.loadTasks();
  ui.document.hidden = true;
  await ui.loadTasks();
  ui.document.hidden = false;
  ui.state.view = 'settings';
  await ui.loadTasks();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.timers.size, 0);
  assert.equal(ui.taskElapsed(history), '2.00s');
  assert.equal(ui.taskElapsed({...history,elapsed_seconds:0}), '0.0 秒');
  for (const [stage, label] of Object.entries({deciding_references:'选择参考图', retrying_text:'改用文生图重试', rewriting:'改写提示词', reviewing:'审查成图', redrawing:'重新绘制'})) {
    assert.equal(ui.stageName({stage}), label);
  }
});

test('时间线：触发原因、终态、动作、实际阈值与文本转义；旧记录不伪造审查', () => {
  const {timelineHtml} = boot();
  assert.equal(timelineHtml({}), '');
  assert.equal(timelineHtml({timeline:[null]}), '');
  const timeline = ['initial','fallback','safety_rewrite','text_fallback','review_redraw'].map((trigger,i) => ({
    trigger, status:['failed','timed_out','cancelled','rejected','succeeded'][i], reference_count:0,
    prompt:'<script>', model:'<image>', feedback:'<tag>', error:'<b>', error_code:'err & 1', elapsed_seconds:1,
  }));
  timeline[3].reviews = [
    {status:'unavailable',action:'block',reason:'<blocked>',network_retries:['请求超时','<retry>']}, {status:'disabled',action:'pass'},
    {status:'rejected',action:'redraw',dimensions:{safety:{severity:1,threshold:1,reason:'<why>'},defects:{severity:2,threshold:3}}},
    {status:'passed',action:'pass'}, {status:'rejected',action:'warn'},
  ];
  const html = timelineHtml({timeline});
  for (const label of ['首次绘制','节点回退','安全改写','转为文生图','审查重绘','失败','超时','已取消','未通过','成功',
    '不可用','审查网络重试 2 次：请求超时、&lt;retry&gt;','未启用','重绘','放行','拦截','警告后发送','严重度 1 · 阈值 1 · 未通过','严重度 2 · 阈值 3',
    '&lt;script&gt;','&lt;image&gt;','&lt;tag&gt;','&lt;b&gt;','err &amp; 1','&lt;blocked&gt;','&lt;why&gt;']) assert.ok(html.includes(label),label);
  assert.doesNotMatch(html,/严重度 2 · 阈值 3 · 未通过|<script>|<blocked>/);
});

test('合照：限制取已保存人数与节点上限的交集，旧历史不补造换装', async () => {
  const ui = boot();
  const data = snapshot();
  data.settings.persona_config.max_companions = 3;
  ui.applySettings(data);
  ui.state.pg.nodeId = 'demo';
  ui.state.providerBaselines.set('demo', {reference_image_limit:2});
  assert.equal(ui.playgroundCompanionLimit(), 1);
  for (const n of [0, -1, 6, 2.2, null]) {
    ui.editSetting('persona_config.max_companions', n);
    assert.equal(await ui.saveSettings(), false);
  }
  assert.equal(ui.calls.length, 0);
  ui.state.providerBaselines.get('demo').reference_image_limit = 0;
  assert.equal(ui.playgroundCompanionLimit(), 3);
  assert.equal(ui.assignmentHtml({}), '');
  const html = ui.assignmentHtml({collage:{optimizer:'fallback',roles:[{name:'<guest>',count:0,outfit_changed:null}]}});
  assert.match(html,/副脑不可用/);
  assert.match(html,/&lt;guest&gt;.*未分配参考图/);
  assert.doesNotMatch(html,/指定换装|保留常服/);
});
