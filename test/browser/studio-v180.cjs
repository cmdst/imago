'use strict';

const { join } = require('node:path');
const { isDeepStrictEqual } = require('node:util');

// No route interception here. The sandboxed iframe talks to PageAPI for both reads and writes.
async function studioV180(ui, width, {verify, openTab, has, studioLayout, configObservation, loadedImage, equalInput, prefix}) {
  const {page, el, count, waitCount, observations} = ui;
  const touch = width !== 1280;
  const activate = locator => touch ? locator.tap() : locator.click();
  const go = view => openTab(ui, view, touch);
  const reload = async view => {
    await page.reload({waitUntil: 'domcontentloaded'});
    await go(view);
  };
  const room = studioLayout(ui, width);
  async function shot(name) {
    await room(`v180-layout-${name}`);
    const issue = await el('body').evaluate(() => {
      const root = document.querySelector('#modal-backdrop.open #modal-box') || document.querySelector('.view.active');
      const controls = root.querySelectorAll('button, .switch, input:not([type=checkbox]), select, textarea, .card, .task-card, .task-timeline, [data-prompt-field], [data-finished-id], [data-parameters]');
      for (const node of controls) {
        if (!node.getClientRects().length || getComputedStyle(node).visibility !== 'visible') continue;
        const box = node.getBoundingClientRect();
        if (box.left < -1 || box.right > innerWidth + 1 || (!node.matches('input,textarea') && node.scrollWidth > node.clientWidth + 1)) {
          return node.id || node.className || node.tagName;
        }
      }
      return '';
    });
    verify(!issue, `v180-overflow-${name}-${issue}`);
    if (process.env.IMAGO_SCREENSHOTS) await page.screenshot({scale: 'css', animations: 'disabled',
      path: join(process.env.IMAGO_SCREENSHOTS, `${width}-v180-${name}.png`)});
  }
  async function post(button, endpoint) {
    const started = await count('POST', endpoint, 0);
    await activate(button);
    await waitCount('POST', endpoint, 200, started + 1);
    verify(await count('POST', endpoint, 0) === started + 1, `v180-single-post-${endpoint}`);
  }
  const saves = [], changed = new Set();
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === prefix + 'settings/save') {
      saves.push(request.postDataJSON());
    }
  });
  async function save(button, group, patch) {
    await post(button, 'settings/save');
    verify(isDeepStrictEqual(saves.at(-1), {settings: {[group]: patch}}), `v180-patch-${group}`);
    for (const field of Object.keys(patch)) changed.add(`${group}/${field}`);
    await configObservation(ui, changed, saves.length, `v180-disk-${group}`);
  }

  async function probe(role, visual) {
    const button = el(`[data-model-test="${role}"]`);
    await has(button, '测试模型');
    await post(button, 'models/test');
    const result = el(`[data-model-result="${role}"]`);
    await has(result, /在线.*\d+\s*ms/);
    await has(result, visual ? '视觉验证通过' : '未验证视觉');
  }
  async function choose(id, value) {
    await activate(el(`#${id} .cselect-trigger`));
    await activate(el(`#${id} [data-val="${value}"]`));
  }
  await go('settings');
  await has(el('#set-opt-prov .cselect-trigger'), 'fixture-aux');
  verify(await el('html').evaluate((_, mobile) => (navigator.maxTouchPoints > 0) === mobile, touch), 'v180-touch-context');
  await el('html[data-theme=light]').waitFor();
  await shot('optimizer-light');
  await activate(el('#theme-toggle'));
  await el('html[data-theme=dark]').waitFor();
  await probe('optimizer', false);
  await probe('vision', true);
  await shot('probes-dark');

  // Test the current draft, not a stored fallback. A cleared vision model must
  // invalidate its previous green result and cannot dispatch another image.
  await choose('set-vis-prov', '');
  const visionResult = el('[data-model-result="vision"]');
  verify(!await visionResult.textContent(), 'v180-probe-stale-result');
  await post(el('[data-model-test="vision"]'), 'models/test');
  await has(visionResult, /离线.*请先指定识图模型/);
  await choose('set-vis-prov', 'fixture-aux');
  await activate(el('[data-sub=reference]'));
  await choose('set-decision-provider', 'fixture-aux');
  await probe('decision', false);
  await choose('set-decision-mode', 'vision');
  await probe('decision', true);
  await go('review');
  await has(el('#set-review-provider .cselect-trigger'), '复用参考图决策模型');
  await probe('review', true);
  const probes = await configObservation(ui, [], 0, 'v180-model-test-read-only');
  verify(probes.textProbes === 2 && probes.visionProbes === 3 && !probes.generationRequests, 'v180-model-text-and-image');
  await activate(el('#btn-discard-all'));
  await activate(el('#modal-confirm'));
  await el('#save-bar.show').waitFor({state: 'hidden'});
  await go('settings');
  await activate(el('[data-sub=optimizer]'));
  const smart = el('[data-cfg-bool="optimizer_config.smart_parameters"]');
  const saveAll = el('#btn-save-all');
  const clean = () => el('#save-bar.show').waitFor({state: 'hidden'});
  async function enable(control, group, key) {
    verify(!await control.isChecked(), `v180-default-${key}`);
    await save(control.locator('..'), group, {[key]: true});
    await control.and(el('[aria-busy="false"]')).waitFor({state: 'attached'});
    verify(await control.isChecked(), `v180-enabled-${key}`);
  }
  await enable(smart, 'optimizer_config', 'smart_parameters');

  // Hold a compression draft across a prompt-only save. Neither editor may commit the other.
  const presets = name => el(`[data-compression="${name}"]`);
  const summary = el('#compression-summary');
  const advanced = el('#compression-advanced summary');
  const target = el('[data-cfg-num="reference_compress_config.target_mb"]');
  const minimum = el('[data-cfg-num="reference_compress_config.min_mb"]');
  await activate(el('[data-sub=reference]'));
  await has(summary, /均衡推荐.*1536 px.*85%.*128 KB.*32 KB/);
  await activate(presets('fast'));
  await has(summary, /极速省流.*1024 px.*75%.*64 KB.*16 KB/);
  await activate(presets('balanced'));
  await clean();
  await activate(presets('quality'));
  await has(summary, /高清保真.*2560 px.*95%.*512 KB.*128 KB/);
  await el('#save-bar.show').waitFor();
  await summary.scrollIntoViewIfNeeded();
  await shot('compression-dark');

  await go('prompts');
  await waitCount('GET', 'prompts');
  const field = el('[data-prompt-field="prompt_config.decision"]');
  const editor = field.locator('textarea');
  const promptSave = el('#prompts-save');
  const token = '{{prompt}}';
  const customized = `需求：${token}。只选择匹配项。`;
  await equalInput(editor, '', 'v180-empty-default');
  verify(await el('#save-bar.show').count() === 0 && await promptSave.isDisabled(), 'v180-prompts-local-bar');
  await editor.fill('需求：。只选择匹配项。');
  await editor.evaluate(input => input.setSelectionRange(3, 3));
  await activate(field.locator('[data-prompt-help]'));
  await has(el('#modal-content'), '动态上下文');
  const builtin = await el('#modal-content pre.pi-final').textContent();
  verify(Boolean(builtin.trim()), 'v180-prompt-help-default');
  await shot('prompt-help-dark');
  await activate(el(`[data-prompt-token="${token}"]`));
  await el('#modal-backdrop.open').waitFor({state: 'hidden'});
  await equalInput(editor, customized, 'v180-insert-at-caret');
  verify(await editor.evaluate((input, pos) => input === document.activeElement &&
    input.selectionStart === pos && input.selectionEnd === pos, 3 + token.length), 'v180-insertion-focus');
  await activate(field.locator('[data-prompt-fill]'));
  await equalInput(editor, builtin, 'v180-fill-displayed-default');
  await activate(field.locator('[data-prompt-reset]'));
  await equalInput(editor, '', 'v180-clear-to-follow-default');
  verify(await promptSave.isDisabled(), 'v180-reset-clears-dirty');
  await editor.fill(customized);
  await has(el('#prompts-status'), '1 项草稿');
  await shot('prompts-dark');
  await save(promptSave, 'prompt_config', {decision: customized});
  await has(el('#toast-wrap'), '提示词已保存');
  verify(await promptSave.isDisabled(), 'v180-prompt-saved');
  await go('settings');
  await activate(el('[data-sub=reference]'));
  await has(summary, '高清保真');
  await save(saveAll, 'reference_compress_config', {max_edge: 2560, jpeg_quality: 95, target_mb: 0.5, min_mb: 0.125});
  await clean();

  await reload('prompts');
  await equalInput(editor, customized, 'v180-prompt-reloaded');
  await equalInput(el('[data-prompt-field="prompt_config.reuse"] textarea'), '', 'v180-unmodified-template');
  await activate(field.locator('[data-prompt-reset]'));
  await has(field.locator('[data-prompt-status]'), '草稿 · 跟随内置默认');
  await activate(el('#prompts-discard'));
  await activate(el('#modal-confirm'));
  await el('#modal-backdrop.open').waitFor({state: 'hidden'});
  await equalInput(editor, customized, 'v180-discard-restores-saved-template');
  await go('settings');
  verify(await smart.isChecked(), 'v180-smart-reloaded');
  await activate(el('[data-sub=reference]'));
  verify(await presets('quality').getAttribute('aria-pressed') === 'true', 'v180-preset-reloaded');
  await activate(advanced);
  await equalInput(target, '0.5', 'v180-preset-target');
  await equalInput(minimum, '0.125', 'v180-preset-min');
  await target.fill('1.5');
  await minimum.fill('0.0625');
  await has(summary, /自定义.*2560 px.*95%.*1.5 MB.*64 KB/);
  await has(el('#rv-target-mb'), '1.5 MB');
  await has(el('#rv-min-mb'), '64 KB');
  await target.scrollIntoViewIfNeeded();
  await shot('compression-advanced-light');
  await save(saveAll, 'reference_compress_config', {target_mb: 1.5, min_mb: 0.0625});
  await clean();
  await reload('settings');
  await activate(el('[data-sub=reference]'));
  await has(summary, /自定义.*2560 px.*95%.*1.5 MB.*64 KB/);
  await activate(advanced);
  await equalInput(target, '1.5', 'v180-custom-target-reloaded');
  await equalInput(minimum, '0.0625', 'v180-custom-min-reloaded');

  // The same optimizer suggests a wide canvas and medium thinking even for the
  // second preview. Explicit controls must win, including on the adapter wire.
  await go('playground');
  const prompt = '黄昏海岸的小船';
  const size = el('#pg-size'), thinking = el('#pg-thinking');
  const preview = el('#pg-dry-run');
  const decision = el('#pg-parameter-decision [data-parameters]');
  async function parameters(receipt, automatic = false) {
    const origin = automatic ? '副脑决策' : '手动指定';
    await has(receipt, '自动决策已开启');
    await has(receipt, `尺寸 · ${origin}`);
    await has(receipt, automatic ? '1536x1024' : '1024x1536');
    await has(receipt, `思考强度 · ${origin}`);
    await has(receipt, automatic ? 'medium · complexity=medium' : 'high · complexity=high');
  }
  async function dryRun() {
    await post(preview, 'playground/preview-prompt');
    await has(el('#pg-status-pill'), '提示词已预览');
  }
  await el('#pg-prompt').fill(prompt);
  await size.fill('1024x0');
  await activate(preview);
  await has(el('#pg-status-pill'), '请检查输入');
  await has(el('#pg-stage-meta'), '请指定尺寸');
  verify(!await count('POST', 'playground/preview-prompt', 0), 'v180-reject-invalid-size');
  await size.fill('');
  await dryRun();
  await parameters(decision, true);
  await has(el('#pg-final-prompt'), 'wide sunset');
  await size.fill('auto');
  await activate(el('[data-ratio="1:1"]'));
  await equalInput(size, '', 'v180-ratio-clears-size');
  await size.fill('1024x1536');
  await el('[data-ratio=""][aria-pressed=true]').waitFor();
  await thinking.selectOption('high');
  await decision.waitFor({state: 'detached'});
  await shot('parameters-light');
  await dryRun();
  await parameters(decision);
  await decision.scrollIntoViewIfNeeded();
  await shot('preview-light');
  verify(!(await observations()).generationRequests, 'v180-preview-without-generation');
  await post(el('#pg-run-btn'), 'playground/generate');
  await has(el('#pg-status-pill'), '出图完成');
  await loadedImage(el('#pg-result-img'), 480);
  await parameters(decision);
  const outbound = await el('#pg-final-prompt').textContent();
  verify(outbound === 'wide sunset' && (await observations()).generationRequests === 1, 'v180-one-generation');

  await go('tasks');
  const task = el('#task-list [data-task-id]');
  await task.locator('[data-task-state="succeeded"]').waitFor();
  await loadedImage(task.locator('img'), 360);
  await shot('gallery-light');
  await activate(task.locator('[data-task-detail]'));
  await waitCount('GET', 'tasks/detail');
  const round = el('#modal-content .task-timeline [data-round]');
  await has(round, '第 1 轮 · 首次绘制');
  await has(round.locator('[data-status=succeeded]'), '成功');
  await parameters(round.locator('[data-parameters]'));
  verify(await el('#task-outbound-prompt').textContent() === outbound, 'v180-timeline-outbound');
  await shot('timeline-light');
  await activate(el('#modal-cancel'));
  await post(task.locator('[data-finished-add]'), 'finished/add');
  await has(el('#toast-wrap'), '已收入成图素材库 · 无角色');
  await go('finished');
  const card = el('#finished-list [data-finished-id]');
  const ai = card.locator('[data-finished-tag]');
  const toggle = card.locator('[data-finished-toggle]');
  const status = el('#finished-status');
  const policy = el('#finished-enable'), cooldown = el('#finished-cooldown');
  await waitCount('GET', 'finished');
  await card.scrollIntoViewIfNeeded();
  await loadedImage(card.locator('img'), 280);
  await waitCount('GET', 'finished/thumbnail');
  await has(card, '未标注');
  verify(await toggle.isChecked() && await ai.isEnabled(), 'v180-new-library-item');
  await activate(card.locator('[data-finished-edit]'));
  await el('#finished-tags').fill('帆船，落日');
  await el('#finished-note').fill('西岸的港口');
  await shot('annotation-light');
  await post(el('#modal-confirm'), 'finished/update');
  await has(status, '标签和备注已保存');
  await post(toggle.locator('..'), 'finished/update');
  await has(status, '成图已停用');
  const refresh = el('#finished-refresh');
  await activate(refresh);
  await waitCount('GET', 'finished', 200, 2);
  await el('#finished-refresh:enabled').waitFor();
  await has(card.locator('.ref-note'), '西岸的港口');
  verify(!await toggle.isChecked() && await ai.isDisabled() &&
    isDeepStrictEqual(await card.locator('.ref-tags .pill').allTextContents(), ['帆船', '落日']), 'v180-disabled-annotated');
  await post(toggle.locator('..'), 'finished/update');
  await has(status, '成图已启用');
  await activate(card.locator('[data-finished-edit]'));
  await equalInput(el('#finished-tags'), '帆船，落日', 'v180-tags-in-editor');
  await equalInput(el('#finished-note'), '西岸的港口', 'v180-note-in-editor');
  await el('#finished-tags').fill('');
  await el('#finished-note').fill('');
  await post(el('#modal-confirm'), 'finished/update');
  await has(card, '未标注');
  await post(ai, 'finished/auto-tag');
  await has(status, '已完成 AI 视觉打标');
  await has(card.locator('.ref-note'), '岸边薄暮');
  verify(await ai.isDisabled(), 'v180-ai-does-not-overwrite');
  await equalInput(cooldown, '3600', 'v180-cooldown-default');
  await cooldown.fill('604801');
  await activate(saveAll);
  await has(el('#toast-wrap'), '0 到 604800');
  await configObservation(ui, changed, saves.length, 'v180-invalid-cooldown');
  await cooldown.fill('900');
  await enable(policy, 'finished_library_config', 'enable');
  await equalInput(cooldown, '900', 'v180-independent-cooldown-draft');
  await save(saveAll, 'finished_library_config', {cooldown_seconds: 900});
  await clean();

  await reload('finished');
  await activate(el('#theme-toggle'));
  await el('html[data-theme=dark]').waitFor();
  await policy.and(el(':enabled')).waitFor({state: 'attached'});
  await equalInput(cooldown, '900', 'v180-cooldown-reloaded');
  await card.scrollIntoViewIfNeeded();
  await loadedImage(card.locator('img'), 280);
  await has(card.locator('.ref-note'), '岸边薄暮');
  verify(await policy.isChecked() && await toggle.isChecked() && await ai.isDisabled() &&
    isDeepStrictEqual(await card.locator('.ref-tags .pill').allTextContents(), ['海湾', '余晖']), 'v180-enabled-ai-tags-reloaded');
  await shot('library-dark');

  // Exercise both direct gallery actions. Start from a fresh page and ensure a
  // subsequent text-only replay actually drops the original, not just hides it.
  for (const image of [true, false]) {
    await go('tasks');
    await loadedImage(task.locator('img'), 360);
    const images = await count('GET', 'task-image');
    await activate(task.locator(image ? '[data-remix-image]' : '[data-remix]'));
    await has(el('#pg-restore-notice'), '未发起生成请求');
    await equalInput(el('#pg-prompt'), prompt, 'v180-remix-original-prompt');
    await equalInput(size, '1024x1536', 'v180-remix-size');
    await equalInput(thinking, 'high', 'v180-remix-thinking');
    await el(`[data-mode=${image ? 'i2i' : 't2i'}][aria-pressed=true]`).waitFor();
    verify(await count('GET', 'task-image') === images + Number(image) &&
      !await count('POST', 'playground/generate', 0), 'v180-remix-no-implicit-generation');
    const inputs = el('#pg-i2i-thumbs img');
    if (image) {
      await has(el('#pg-restore-notice'), '唯一外部参考');
      await loadedImage(inputs, 480);
      await inputs.scrollIntoViewIfNeeded();
      await shot('remix-image-dark');
      await activate(el('#pg-use-opt').locator('..'));
      await dryRun();
      await has(el('#pg-payload-stats'), '附带参考图：1 张');
      await has(el('#pg-reference-decision [data-bucket=external]'), '外部参考');
      await parameters(decision);
    } else {
      verify(await inputs.count() === 0 && await el('#pg-use-opt').isChecked(), 'v180-remix-clears-external');
      await shot('remix-dark');
      await dryRun();
      await has(el('#pg-payload-stats'), '附带参考图：0 张');
      verify(await el('#pg-reference-decision [data-bucket=external]').count() === 0, 'v180-remix-no-stale-reference');
      await parameters(decision);
    }
  }
  const end = await configObservation(ui, changed, saves.length, 'v180-remix-no-side-effects');
  verify(end.generationRequests === 1, 'v180-single-generation');
}

module.exports = {studioV180};
