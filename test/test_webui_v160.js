'use strict';
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

// The Chromium suite covers the actual controls. Hold bridge replies here to
// exercise same-name, same-persona and partial-failure windows deterministically.
const filename = join(__dirname, '../pages/webui/app.js');
const source = readFileSync(filename, 'utf8');
const reference = { name:'shared.png', pinned:false, tags:[], note:'' };
function deferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return {promise, resolve};
}
function boot(post, getDetail = () => [reference]) {
  const calls = [], nodes = new Map();
  const element = () => ({
    value:'', dataset:{}, listeners:{}, classList:{contains:() => false, toggle(){}, remove(){}},
    addEventListener(event, callback) { this.listeners[event] = callback; },
    setAttribute(){}, removeAttribute(){}, append(){}, querySelectorAll:() => [],
  });
  const el = selector => {
    if (!nodes.has(selector)) nodes.set(selector, element());
    return nodes.get(selector);
  };
  const document = {querySelector:el, querySelectorAll:() => [], createElement:element, addEventListener(){}};
  const window = {addEventListener(){}, AstrBotPluginPage:{
    apiGet(path, {persona_id}) {
      if (path === 'detail') return {success:true, summary:persona_id, references:getDetail(persona_id), primary_reference_limit:1};
      return {success:true, mime_type:'image/png', base64_data:'AAAA'};
    },
    apiPost(path, body) { calls.push([path, JSON.parse(JSON.stringify(body))]); return post(path, body); },
  }};
  runInNewContext(`${source}\nbindControls();`, {document, window, URL, setTimeout(){}}, {filename});
  const ui = window.__imagoWebui;
  ui.state.view = 'personas';
  const load = id => { ui.state.current = id; return ui.loadPersonaDetail(); };
  const pin = () => {
    const target = {dataset:{refPin:reference.name}, checked:true, closest:() => target};
    return el('#gallery').listeners.change({target});
  };
  return {...ui, el, load, pin, calls};
}

test('同名素材：迟到的必传回执不贴到另一角色，重复点击不重发', async () => {
  const pending = deferred();
  const ui = boot(() => pending.promise);
  await ui.load('A');
  const first = ui.pin();
  await ui.pin();
  assert.deepEqual(ui.calls, [['references/update', {persona_id:'A', filename:'shared.png', pinned:true}]]);
  await ui.load('B');
  ui.el('#persona-summary').value = 'B 的草稿';
  const before = ui.el('#gallery').innerHTML;
  pending.resolve({success:true, reference:{...reference, pinned:true, tags:['A 的标签']}});
  await first;
  assert.equal(ui.el('#gallery').innerHTML, before);
  assert.equal(ui.el('#persona-summary').value, 'B 的草稿');
  assert.equal(ui.state.galleryPersona, 'B');
});

test('打标中 A→B→A：等写回后再读取 A，不能恢复旧元数据', async () => {
  const pending = deferred();
  let tags = [];
  const ui = boot(() => pending.promise, id => [{...reference, tags:id === 'A' ? tags : []}]);
  await ui.load('A');
  const batch = ui.el('#ref-tag-all').listeners.click();
  await ui.load('B');
  const back = ui.load('A');
  await new Promise(setImmediate);
  tags = ['婚纱'];
  pending.resolve({success:true, updated:[{...reference,tags}], skipped:0, failed:0, remaining:0});
  await Promise.all([batch, back]);
  assert.deepEqual(ui.calls, [['references/auto-tag', {persona_id:'A'}]]);
  assert.match(ui.el('#gallery').innerHTML, /婚纱/);
});

test('部分打标失败可继续；保留草稿、手工备注和选集', async () => {
  const ui = boot(() => ({success:true, updated:[], skipped:1, failed:1, remaining:2}),
    () => [reference, {...reference, name:'manual.png', note:'<手工备注>'}]);
  await ui.load('A');
  ui.el('#persona-summary').value = '草稿';
  ui.state.selectedReferences.add('manual.png');
  await ui.el('#ref-tag-all').listeners.click();
  assert.match(ui.el('#ref-tag-status').textContent, /跳过 1 张.*失败 1 张.*剩余 2 张/);
  assert.equal(ui.el('#ref-tag-all').disabled, false);
  assert.equal(ui.el('#persona-summary').value, '草稿');
  assert.ok(ui.state.selectedReferences.has('manual.png'));
  assert.match(ui.el('#gallery').innerHTML, /&lt;手工备注&gt;/);
});

test('视觉回退：预览区区分必传与动态选中，转义所有回执文本；修改输入后清除', async () => {
  const ui = boot(() => ({success:true, final_prompt:'x', layers:[],
    reference_stats:{count:2, raw_kb:1, estimated_kb:1, compress_enabled:true},
    reference_buckets:[{kind:'identity',character:'<角色>',first:1,last:1},{kind:'outfit',first:2,last:2}],
    reference_decision:{mode:'tags', status:'selected', fallback:true, skipped:3, truncated:1,
      scene:{manual:false,applied:true,has_image:false,name:'<布景>'},
      pinned:[{name:'<a>', tags:['肖像'], reason:'固定'}], selected:[{name:'b', tags:['<婚纱>'], reason:'<理由>'}]},
  }));
  ui.state.bridgeReady = true;
  ui.state.pg.prompt = '婚纱';
  await ui.runPlayground(false);
  const panel = ui.el('#pg-reference-decision');
  assert.match(panel.innerHTML, /视觉.*回退/);
  assert.match(panel.innerHTML, /data-decision="pinned"/);
  assert.match(panel.innerHTML, /data-decision="selected"/);
  for (const text of ['&lt;a&gt;', '&lt;婚纱&gt;', '&lt;理由&gt;', '跳过候选 3 项', '截断 1 张',
    '&lt;角色&gt;', '&lt;布景&gt;', '仅文字', '未注入关系声明', '服装参考']) assert.ok(panel.innerHTML.includes(text));
  await ui.el('#pg-prompt').listeners.input({target:{value:'别的场景'}});
  assert.equal(panel.innerHTML, '');
});
