'use strict';

// Exercise the actual Studio code with delayed / malformed PageAPI replies. Layout,
// selection ranges and touch events run against the SDK in the browser suite.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { createContext, runInContext } = require('node:vm');

const filename = join(__dirname, '../pages/webui/app.js');
const source = readFileSync(filename, 'utf8');
const copy = value => JSON.parse(JSON.stringify(value));
function deferred() {
  let send;
  const promise = new Promise(resolve => { send = resolve; });
  return {promise, send};
}
const snapshot = () => ({success:true, chat_providers:[], decision_providers:[], settings:{
  optimizer_config:{optimizer_provider_id:'text', vision_provider_id:'vision', optimizer_prompt:'润色', smart_parameters:false},
  prompt_config:{decision:'', reuse:''}, reference_fallback_config:{caption_prompt:'旧版识图'},
  task_config:{}, quota_config:{}, persona_config:{max_companions:2}, storage_config:{}, baidu_config:{},
  reference_compress_config:{max_edge:1536, jpeg_quality:85, target_mb:0.125, min_mb:0.03125, keep_alpha:true},
  reference_decision_config:{enable:false, provider_id:'default', mode:'tags', max_dynamic:2},
  finished_library_config:{enable:false, cooldown_seconds:3600},
}});
function boot(...replies) {
  const nodes = new Map(), calls = [];
  function element() {
    const classes = new Set();
    return {style:{}, dataset:{}, value:'', attrs:{}, listeners:{},
      classList:{toggle(name, value) { if (value) classes.add(name); else classes.delete(name); },
        add:name => classes.add(name), remove:name => classes.delete(name), contains:name => classes.has(name)},
      querySelector:el, querySelectorAll:() => [], closest:() => null,
      getAttribute(k) { return this.attrs[k] ?? null; },
      setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
      addEventListener(k, fn) { this.listeners[k] = fn; }, append(x) { this.last = x; }, focus() {},
    };
  }
  function el(key) { if (!nodes.has(key)) nodes.set(key, element()); return nodes.get(key); }
  const request = method => (route, body) => { calls.push([method, route, copy(body)]); return replies.shift(); };
  const window = {addEventListener() {}, AstrBotPluginPage:{apiGet:request('GET'), apiPost:request('POST')}};
  const document = {querySelector:el, querySelectorAll:() => [], createElement:element, addEventListener() {}};
  const ctx = createContext({window, document, setTimeout() {}});
  runInContext(source, ctx, {filename});
  const api = runInContext(`({editSetting, editPrompt, loadPrompts, savePrompts, promptAction, testModel,
    applyCompression, syncCompression, validCooldown, loadFinished, writeFinished, finishedCard, annotationFields,
    addFinished, renderTask, taskDetailHtml, remixTask, selectView, playgroundReply, timelineHtml,
    stepTaskOutput, loadTaskThumb,
    bindControls, renderPresetControls})`, ctx);
  const ui = window.__imagoWebui;
  ui.applySettings(snapshot());
  ui.state.view = 'settings';
  return {...api, ...ui, el, calls, replies};
}

const templates = ['prompt_config.decision', 'optimizer_config.optimizer_prompt', 'reference_fallback_config.caption_prompt']
  .map(field => ({field, title:'<标题>', group:'场景', help:'说明', default:'内置 {{prompt}}', tokens:[{label:'需求', token:'{{prompt}}'}]}));
function editor(ui, path) {
  const field = {dataset:{promptField:path}, querySelector:ui.el};
  const input = ui.el('textarea');
  input.closest = () => field;
  return {
    type(value) { input.value = value; ui.editPrompt(input); },
    press(key) { ui.promptAction({dataset:{[key]:''}, closest:() => field}); },
  };
}

test('模板：旧两字段与新字段同页，失败和回执缺项不污染基线或其他配置，成功只写改动', async () => {
  const ui = boot({success:true, prompts:templates}, {success:false, message:'冲突'}, snapshot());
  await ui.loadPrompts();
  const list = ui.el('#prompts-list').innerHTML;
  assert.equal(list.match(/data-prompt-help/g).length, 3);
  assert.ok(list.includes('&lt;标题&gt;') && !list.includes('<标题>'));
  ui.editSetting('optimizer_config.optimizer_provider_id', '未保存');
  const caption = editor(ui, templates[2].field);
  caption.press('promptFill');
  assert.equal(ui.state.promptEdits.get(templates[2].field), '内置 {{prompt}}');
  caption.press('promptReset');
  editor(ui, templates[1].field).type('润色'); // same as saved
  editor(ui, templates[0].field).type('选择 {{prompt}}');
  const patch = {prompt_config:{decision:'选择 {{prompt}}'}, reference_fallback_config:{caption_prompt:''}};
  for (const error of [/冲突/, /未按预期/]) {
    await ui.savePrompts();
    assert.match(ui.state.promptError, error);
    assert.equal(ui.state.promptEdits.size, 2);
    assert.deepEqual(copy(ui.state.settingsBaseline), snapshot().settings);
  }
  ui.replies.push({success:true, settings:patch});
  await ui.savePrompts();
  assert.equal(ui.state.promptEdits.size, 0);
  assert.equal(ui.state.settingsBaseline.reference_fallback_config.caption_prompt, '');
  assert.equal(ui.state.config.optimizer_config.optimizer_provider_id, '未保存');
  assert.equal(ui.state.settingsEdits.size, 1);
  assert.deepEqual(ui.calls.slice(1), Array(3).fill(['POST', 'settings/save', {settings:patch}]));
  const normal = snapshot();
  normal.settings.optimizer_config.optimizer_provider_id = '未保存';
  Object.assign(normal.settings.prompt_config, patch.prompt_config);
  Object.assign(normal.settings.reference_fallback_config, patch.reference_fallback_config);
  ui.replies.push(normal);
  editor(ui, templates[1].field).type('保留的草稿');
  await ui.saveAll();
  assert.deepEqual(ui.calls.at(-1)[2], {settings:{optimizer_config:{optimizer_provider_id:'未保存'}}});
  assert.equal(ui.state.promptEdits.get(templates[1].field), '保留的草稿');
  assert.equal(ui.state.settingsEdits.size, 0);
});

test('模板：拒绝非提示词字段与重复路径，允许重读；迟到的开关回执不覆盖已保存模板', async () => {
  const old = deferred();
  const ui = boot({success:true, prompts:[{...templates[0], field:'optimizer_config.optimizer_provider_id'}]},
    {success:true, prompts:[templates[0], templates[0]]}, {success:true, prompts:templates}, old.promise,
    {success:true, settings:{prompt_config:{decision:'新模板'}}});
  for (let i=0; i<2; i++) {
    await ui.loadPrompts();
    assert.equal(ui.state.prompts.length, 0);
    assert.equal(ui.el('#prompts-retry').hidden, false);
  }
  await ui.loadPrompts();
  const pending = ui.toggleSettingsField({checked:true}, 'optimizer_config.smart_parameters');
  editor(ui, templates[0].field).type('新模板');
  await ui.savePrompts();
  const previous = snapshot();
  previous.settings.optimizer_config.smart_parameters = true;
  old.send(previous);
  await pending;
  assert.deepEqual(ui.calls[3][2], {settings:{optimizer_config:{smart_parameters:true}}});
  assert.equal(ui.state.settingsBaseline.prompt_config.decision, '新模板');
  assert.equal(ui.state.config.optimizer_config.smart_parameters, true);
});

test('测试模型：测试四个用途的当前选择，不写配置；区分在线、延时、视觉失败及选项变更后的旧回执', async () => {
  const stale = deferred();
  const ok = {success:true, online:true, elapsed_ms:0, vision:null};
  const ui = boot(stale.promise, ok, {...ok, vision:true}, {...ok, vision:false, message:'识别错误'},
    {success:false, online:false, elapsed_ms:15, vision:false, message:'鉴权失败'});
  ui.state.config.image_review_config = {provider_id:''};
  const result = purpose => ui.el(`[data-model-result="${purpose}"]`).textContent;
  const first = ui.testModel('optimizer');
  await ui.testModel('optimizer');
  ui.editSetting('optimizer_config.optimizer_provider_id', 'draft-text');
  await ui.testModel('optimizer');
  stale.send({success:false, message:'过时'});
  await first;
  assert.match(result('optimizer'), /在线 · 0 ms · 未验证视觉$/);
  ui.editSetting('optimizer_config.vision_provider_id', 'draft-image');
  await ui.testModel('vision');
  assert.match(result('vision'), /视觉验证通过/);
  ui.editSetting('reference_decision_config.provider_id', 'draft-decision');
  ui.editSetting('reference_decision_config.mode', 'vision');
  await ui.testModel('decision');
  assert.match(result('decision'), /在线.*视觉验证失败.*识别错误/);
  await ui.testModel('review');
  assert.match(result('review'), /离线.*15 ms.*鉴权失败/);
  assert.deepEqual(ui.calls, [
    {purpose:'optimizer', provider_id:'text'}, {purpose:'optimizer', provider_id:'draft-text'},
    {purpose:'vision', provider_id:'draft-image'}, {purpose:'decision', provider_id:'draft-decision', mode:'vision'},
    {purpose:'review', provider_id:'', decision_provider_id:'draft-decision'},
  ].map(body => ['POST', 'models/test', body]));
  ui.editSetting('reference_decision_config.provider_id', 'changed');
  assert.equal(result('review'), '');
  assert.equal(result('decision'), '');
});

test('压缩：按实值识别档位，切回均衡撤销草稿；旧浮点值只展示不改写', () => {
  const ui = boot();
  const label = () => ui.el('#compression-summary').textContent;
  ui.applyCompression('fast');
  assert.match(label(), /极速省流.*1024 px.*75%.*64 KB.*16 KB/);
  ui.applyCompression('quality');
  assert.match(label(), /高清保真.*2560 px.*95%.*512 KB.*128 KB/);
  assert.equal(ui.state.settingsEdits.size, 4);
  ui.applyCompression('balanced');
  assert.equal(ui.state.settingsEdits.size, 0);
  const old = snapshot();
  Object.assign(old.settings.reference_compress_config, {max_edge:0, jpeg_quality:93, target_mb:1.375, min_mb:0.015123});
  ui.applySettings(old);
  ui.syncCompression();
  assert.match(label(), /自定义.*不缩放.*93%.*1.375 MB.*KB/);
  assert.equal(ui.state.settingsEdits.size, 0);
  assert.deepEqual(copy(ui.state.config.reference_compress_config), old.settings.reference_compress_config);
});

test('冷却：两端有效，拒绝负数、空值和小数；开关失败回滚而不提交冷却草稿', async () => {
  const ui = boot({success:false, message:'写入失败'});
  const path = 'finished_library_config.cooldown_seconds';
  for (const invalid of [-1, 604801, null, 1.5]) {
    ui.editSetting(path, invalid);
    assert.equal(await ui.saveSettings(), false);
  }
  assert.equal(ui.calls.length, 0);
  for (const value of [0, 604800]) assert.equal(ui.validCooldown(value), true);
  ui.editSetting(path, 0);
  const toggle = ui.el('#finished-enable');
  toggle.checked = true;
  await ui.toggleSettingsField(toggle, 'finished_library_config.enable');
  assert.equal(toggle.checked, false);
  assert.deepEqual(ui.calls[0][2], {settings:{finished_library_config:{enable:true}}});
  assert.equal(ui.state.settingsEdits.get(path), 0);
  const changed = snapshot();
  changed.settings.finished_library_config.cooldown_seconds = 0;
  ui.replies.push(changed);
  assert.equal(await ui.saveSettings(), true);
  assert.deepEqual(ui.calls[1][2], {settings:{finished_library_config:{cooldown_seconds:0}}});
});

const row = {id:'entry', cast:['<角色>'], tags:[], note:'', enabled:true, created_at:1700000000};
const item = {task_id:'job', state:'succeeded', output_name:'result.png', mode:'t2i'};

test('画廊：只对成功交付显示操作；只相信严格布尔命中，不从收录状态反推；收录去重且不发送角色', async () => {
  const deferredAdd = deferred();
  const ui = boot(deferredAdd.promise);
  for (const patch of [{state:'failed'}, {live:true}, {output_name:''}]) {
    assert.doesNotMatch(ui.renderTask({...item, ...patch}, 0), /data-finished-add|data-remix/);
  }
  const hit = {...item, finished_hit:true};
  assert.match(ui.renderTask(hit, 0), /命中成图素材库.*|data-finished-hit/);
  assert.doesNotMatch(ui.renderTask({...item, finished_hit:'false'}, 0), /命中成图素材库/);
  assert.match(ui.taskDetailHtml({finished_hit:true}, item, []), /命中成图素材库/);
  assert.match(ui.timelineHtml({timeline:[{trigger:'finished_reuse'}]}), /第 1 轮 · 命中成图素材库/);
  assert.doesNotMatch(ui.taskDetailHtml({finished_hit:false}, hit, []), /命中成图素材库/);
  const button = ui.el('add');
  const first = ui.addFinished(item, button);
  await ui.addFinished({...item}, button);
  assert.equal(button.disabled, true);
  // A filter change during the POST may replace that button while the item is still busy.
  const redrawn = {dataset:{finishedAdd:'job'}, disabled:true};
  const other = {dataset:{finishedAdd:'other'}, disabled:true};
  ui.el('#task-list').querySelectorAll = () => [redrawn, other];
  deferredAdd.send({success:true, item:row});
  await first;
  assert.deepEqual(ui.calls, [['POST', 'finished/add', {task_id:'job', filename:'result.png'}]]);
  assert.equal(button.disabled, false);
  assert.equal(redrawn.disabled, false);
  assert.equal(other.disabled, true);
  assert.doesNotMatch(ui.renderTask(item, 0), /命中成图素材库/);
});

test('多图画廊：切换后只收录选中图，先前的慢缩略图不能覆盖它', async () => {
  const slow = deferred();
  const ui = boot(slow.promise, {success:true, data_url:'data:image/png;base64,QUJD'}, {success:true, item:row});
  const original = {...item, output_names:['result.png', 'other.png']};
  ui.state.tasks = [original];
  assert.match(ui.renderTask(original, 0), /data-task-position[^>]*>1 \/ 2/);
  const pending = ui.loadTaskThumb(original, 0);
  await ui.stepTaskOutput('job', 1);
  const [selected] = ui.state.tasks;
  assert.equal(selected.output_name, 'other.png');
  assert.equal(original.output_name, 'result.png');
  slow.send({success:true, data_url:'data:image/png;base64,AAAA'});
  await pending;
  assert.match(ui.renderTask(selected, 0), /QUJD/);
  assert.match(ui.renderTask(selected, 0), /data-task-position[^>]*>2 \/ 2/);
  assert.match(ui.el('#task-list [data-task-preview="0"]').innerHTML, /QUJD/);
  await ui.addFinished(selected, ui.el('add'));
  assert.deepEqual(ui.calls.map(([, , body]) => body.name || body.filename), ['result.png','other.png','other.png']);
});

test('成图：同图串行写；完整回执才更新，标注校验与转义，删除只发编号', async () => {
  const change = deferred();
  const tagged = {...row, tags:['<光线>'], note:'<备注>'};
  const ui = boot({success:true, items:[row]}, change.promise, {success:true, item:tagged}, {success:true});
  await ui.loadFinished();
  assert.match(ui.finishedCard({...row, cast_known:false}), /仅归档/);
  assert.doesNotMatch(ui.finishedCard(tagged), /<备注>|<光线>|<角色>/);
  ui.el('#finished-tags').value = '蓝色，夜景、蓝色';
  ui.el('#finished-note').value = ' 室外 ';
  assert.deepEqual(copy(ui.annotationFields('finished')), {tags:['蓝色', '夜景'], note:'室外'});
  ui.el('#finished-note').value = '长'.repeat(161);
  assert.throws(() => ui.annotationFields('finished'), /160/);
  const pending = ui.writeFinished(row, 'update', {enabled:false});
  await assert.rejects(ui.writeFinished(row, 'delete'), /处理/);
  change.send({success:true, item:row});
  await assert.rejects(pending, /回执/);
  assert.equal(ui.state.finished[0].enabled, true);
  await ui.writeFinished(row, 'auto-tag');
  assert.equal(ui.state.finished[0].note, '<备注>');
  await ui.writeFinished(tagged, 'delete');
  assert.equal(ui.state.finished.length, 0);
  assert.deepEqual(ui.calls.slice(1), [
    ['POST', 'finished/update', {id:'entry', enabled:false}], ['POST', 'finished/auto-tag', {id:'entry'}],
    ['POST', 'finished/delete', {id:'entry'}],
  ]);
});

test('预览与绘图显式参数相同；历史轮次仅渲染本轮快照和一次尺寸恢复，异常字段转义', () => {
  const ui = boot();
  Object.assign(ui.state.pg, {prompt:'海边', size:'1024X1536', thinking:'high'});
  for (const generate of [false, true]) {
    const body = ui.playgroundPayload(generate);
    assert.equal(body.size, '1024x1536');
    assert.equal(body.thinking, 'high');
  }
  ui.state.pg.ratio = '3:4';
  assert.throws(() => ui.playgroundPayload(false), /同时填写/);
  ui.state.pg.size = '';
  ui.state.pg.thinking = 'bad';
  assert.throws(() => ui.playgroundPayload(false), /思考强度/);
  const decision = {smart:true, size:'1024x1536', size_source:'optimizer', thinking:'high', thinking_source:'user',
    thinking_field:'reasoning_effort', thinking_value:'high', note:'<提示>'};
  const preview = ui.playgroundReply({success:true, layers:[], final_prompt:'', parameter_decision:decision,
    reference_stats:{count:0, raw_kb:0, estimated_kb:0, compress_enabled:true}}, false);
  assert.deepEqual(preview.parameter_decision, decision);
  const html = ui.timelineHtml({timeline:[{trigger:'initial', parameter_decision:decision},
    {trigger:'size_recovery', parameter_decision:{size:'auto', size_source:'recovery'}}]});
  assert.match(html, /副脑决策.*1024x1536/);
  assert.match(html, /手动指定.*reasoning_effort=high/);
  assert.doesNotMatch(html, /<提示>/);
  assert.equal(html.match(/尺寸 400 自愈/g).length, 1);
  assert.doesNotMatch(ui.timelineHtml({timeline:[{trigger:'initial'}]}), /data-parameters/);
});

const previewReply = {success:true, layers:[], final_prompt:'新预览', parameter_decision:{size:'1024x1536', size_source:'user'},
  reference_stats:{count:0, raw_kb:0, estimated_kb:0, compress_enabled:true}};
const generated = {success:true, layers:[], final_prompt:'旧图', image:{data_url:'data:image/png;base64,AAAA'},
  task_id:'old-task', node_id:'node', model:'model', elapsed_ms:100};
function studio(...replies) {
  const ui = boot(...replies);
  ui.bindControls();
  ui.state.bridgeReady = true;
  ui.state.pg.prompt = '海边';
  ui.selectView('playground');
  return ui;
}

test('出图后修改尺寸并重新预览：保留图像但明确区分上次出图与当前参数', async () => {
  const ui = studio(generated, previewReply);
  const meta = ui.el('#pg-stage-meta');
  await ui.runPlayground(true);
  assert.match(meta.innerHTML, /old-task/);
  assert.doesNotMatch(meta.innerHTML, /上次出图/);
  await ui.el('#pg-size').listeners.input({target:{value:'1024x1536'}});
  assert.match(meta.innerHTML, /上次出图/);
  await ui.runPlayground(false);
  assert.equal(ui.el('#pg-result-img').hidden, false);
  assert.match(meta.innerHTML, /上次出图/);
  assert.match(ui.el('#pg-parameter-decision').innerHTML, /1024x1536/);
  assert.equal(ui.el('#pg-final-prompt').textContent, '新预览');
});

test('预览中改输入：只提示重新预览，不让迟到的成功提示覆盖提醒', async () => {
  const stale = deferred();
  const ui = studio(stale.promise, previewReply);
  const first = ui.runPlayground(false);
  await ui.el('#pg-prompt').listeners.input({target:{value:'船'}});
  stale.send(previewReply);
  await first;
  assert.match(ui.el('#toast-wrap').last.textContent, /输入已更改.*重新预览/);
  assert.equal(ui.el('#pg-parameter-decision').innerHTML, '');
  await ui.runPlayground(false);
  assert.match(ui.el('#toast-wrap').last.textContent, /提示词预览完成/);
  assert.equal(ui.el('#pg-final-prompt').textContent, '新预览');
});

const replay = {mode:'persona', main_persona_id:'甲', companion_ids:['乙','乙','不存在'], prompt:'散步',
  size:'1024x1536', thinking:'medium', use_optimizer:true, use_baidu:false, node_id:'old'};
const details = {success:true, task:{task_id:'job', replay, reference_thumbnails:[
  {source:'external', mime_type:'image/png', data_url:'data:image/png;base64,AAAA'},
]}};

test('回炉：原图仅在明确选择时读 full，保留角色、尺寸、思考强度；旧任务不得沿用场景、图、角色或上次参数', async () => {
  const ui = boot(details, {success:true, data_url:'data:image/jpeg;base64,YWJj'}, details,
    {success:true, task:{outbound_prompt:'旧提示词'}});
  ui.state.view = 'tasks';
  ui.state.personas = ['甲','乙'];
  const pg = ui.state.pg;
  Object.assign(pg, {scene:{id:'old'}, mainPersona:'残留', useBaidu:true, i2iFiles:[{url:'old'}], result:{image:'old'}});
  await ui.remixTask(item, true);
  assert.equal(ui.state.view, 'playground');
  assert.deepEqual(ui.calls, [['GET', 'tasks/detail', {task_id:'job'}], ['GET', 'task-image', {task_id:'job', name:'result.png', size:'full'}]]);
  const body = copy(ui.playgroundPayload(true));
  assert.equal(body.mode, 'persona');
  assert.equal(body.main_persona_id, '甲');
  assert.deepEqual(body.companion_ids, ['乙']);
  assert.equal(body.prompt, '散步');
  assert.equal(body.node_id, 'auto');
  assert.equal(body.size, replay.size);
  assert.equal(body.thinking, replay.thinking);
  assert.equal(body.use_baidu, false);
  assert.deepEqual(body.reference_images, [{name:'result.png', data:'YWJj', mime_type:'image/jpeg'}]);
  assert.equal(pg.scene, null);
  assert.equal(pg.result, null);
  ui.state.view = 'tasks';
  await ui.remixTask(item, false);
  assert.equal(pg.i2iFiles.length, 0);
  ui.state.view = 'tasks';
  await ui.remixTask(item, false);
  assert.equal(pg.prompt, '旧提示词');
  assert.equal(pg.mainPersona, '');
  assert.equal(pg.companions.length, 0);
  assert.equal(pg.useOptimizer, false);
  assert.deepEqual([pg.ratio, pg.size, pg.thinking], ['', '', '']);
  assert.match(pg.restoreNotice, /不完整/);
  assert.equal(ui.calls.length, 4);
});

test('回炉：移除原图或实际提交出图后，过期提示不再显示，切页返回也不恢复', async () => {
  const image = {success:true, data_url:'data:image/jpeg;base64,YWJj'};
  const ui = studio(details, image, details, image, generated);
  ui.state.personas = ['甲','乙'];
  const notice = ui.el('#pg-restore-notice');
  for (const submit of [false, true]) {
    ui.state.view = 'tasks';
    await ui.remixTask(item, true);
    assert.equal(notice.hidden, false);
    assert.match(notice.textContent, /未发起生成请求.*唯一外部参考/);
    if (submit) await ui.runPlayground(true);
    else await ui.el('#pg-i2i-thumbs').listeners.click({target:{closest:() => ({dataset:{rmI2i:'0'}})}});
    assert.equal(notice.hidden, true);
    ui.selectView('settings');
    ui.selectView('playground');
    assert.equal(notice.hidden, true);
  }
  assert.equal(ui.calls.at(-1)[1], 'playground/generate');
});

test('场景预设：空库及新建时明确不保存尺寸和思考强度', () => {
  const ui = studio();
  ui.state.presetLoaded = true;
  ui.renderPresetControls();
  assert.match(ui.el('#pg-preset-status').textContent, /不保存.*尺寸.*思考强度/);
  ui.el('#pg-preset-save').listeners.click();
  assert.match(ui.el('#modal-desc').textContent, /不保存.*尺寸.*思考强度/);
});

test('回炉：无法还原的人设图要求重新选主角色，不能静默当成文生图或猜测角色', async () => {
  const ui = boot({success:true, task:{replay:{mode:'t2i', partial:true, prompt:'旧合照'}}});
  ui.state.view = 'tasks';
  ui.state.personas = ['甲'];
  ui.state.pg.mainPersona = '甲';
  await ui.remixTask({...item, kind:'persona'}, false);
  assert.equal(ui.state.pg.mode, 'persona');
  assert.equal(ui.state.pg.mainPersona, '');
  assert.match(ui.state.pg.restoreNotice, /未记录主角色/);
  assert.throws(() => ui.playgroundPayload(true), /请选择主角色/);
});

test('回炉：原图无效、无提示词、读取中离开画廊，均不触碰原草稿或触发出图', async () => {
  const pending = deferred();
  const ui = boot(details, {success:true, data_url:'data:text/plain;base64,YWJj'}, {success:true, task:{}}, pending.promise);
  ui.state.view = 'tasks';
  ui.state.pg.prompt = '不要替换';
  const before = copy(ui.state.pg);
  await assert.rejects(ui.remixTask(item, true), /原图/);
  await assert.rejects(ui.remixTask(item, true), /提示词/);
  const read = ui.remixTask(item, false);
  ui.selectView('settings');
  pending.send(details);
  await read;
  assert.deepEqual(copy(ui.state.pg), before);
  assert.ok(ui.calls.every(([method]) => method === 'GET'));
});
