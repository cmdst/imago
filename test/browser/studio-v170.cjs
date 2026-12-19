'use strict';

const { join } = require('node:path');

// Only the task lifecycle is scripted. Configuration reads, persistence and disk
// rollback use the real plugin with the fixture's disposable config and SDK.
function galleryResponses(prefix) {
  const legacy = { task_id: 'legacy-record', state: 'failed', error_code: 'legacy_error', elapsed_ms: 1080 };
  const runs = { full: 0, live: 0, details: 0, params: [], phase: 'reviewing' };
  const current = () => ({
    task_id: 'live-001', state: runs.phase === 'finished' ? 'succeeded' : 'running',
    live: runs.phase !== 'finished', stage: runs.phase, review_warning: runs.phase === 'finished',
    elapsed_seconds: runs.phase === 'reviewing' ? 4.2 : runs.phase === 'redrawing' ? 9.8 : 14,
    reference_count: 1, input_count: 1, final_prompt: '傍晚，窗边的白猫', node_id: 'fixture-node', model: 'fixture-model',
  });
  const detail = item => {
    const first = { round: 1, trigger: 'initial', node: item.node_id, model: item.model, reference_count: 1,
      prompt: '傍晚，窗边的白猫 <safe-text>', status: 'running', elapsed_seconds: 4.2, reviews: [] };
    const task = { ...item, timeline: [first], fallback_reason: '首选节点不可用，已改用备用节点。', outbound_prompt: first.prompt };
    if (item.stage === 'reviewing') return task;
    first.status = 'rejected';
    first.reviews = [{ index: 1, status: 'rejected', reason: '请修正尾巴的位置', action: 'redraw', network_retries:['请求超时','审查服务限流'], dimensions: {
      safety: {severity: 0, threshold: 1, reason: ''}, defects: {severity: 2, threshold: 2, reason: '尾巴重复'},
      semantics: {severity: 0, threshold: 3, reason: ''},
    }}];
    task.timeline.push({ round: 2, trigger: 'review_redraw', node: item.node_id, model: item.model,
      reference_count: 1, prompt: '白猫只有一条尾巴', feedback: '尾巴重复', elapsed_seconds: item.live ? 5.6 : 9.8,
      status: item.live ? 'running' : 'succeeded', reviews: item.live ? [] : [{ index: 2, status: 'rejected', action: 'warn',
        reason: '窗外色调偏亮 <safe-text>', dimensions: { semantics: {severity: 3, threshold: 3, reason: '时段不符'} } }],
    });
    if (!item.live) task.outbound_prompt = '更新后的提示词';
    return task;
  };
  const respond = (method, path, request) => {
    if (method !== 'GET') return;
    const params = new URL(request.url()).searchParams;
    const response = data => ({ status: 'ok', data: { success: true, ...data } });
    if (path === prefix + 'tasks') {
      const live = params.get('live') === '1';
      runs.params.push(params.toString());
      runs[live ? 'live' : 'full']++;
      const item = current();
      return response({ active_count: Number(item.live), tasks: live ? (item.live ? [item, item] : []) : [item, legacy] });
    }
    if (path === prefix + 'tasks/detail') {
      runs.details++;
      return response({task: params.get('task_id') === legacy.task_id ? {...legacy, error_message: '旧记录，没有时间线'} : detail(current())});
    }
  };
  return { runs, respond };
}

function studioV170({verify, openTab, has, studioLayout, desktop, android, prefix, configObservation}, width, rollback = false) {
  const touch = width !== 1280;
  const { runs, respond } = galleryResponses(prefix);
  const scenario = async ui => {
    const { page, el, waitCount } = ui;
    const activate = locator => touch ? locator.tap() : locator.click();
    const go = view => openTab(ui, view, touch);
    const room = studioLayout(ui, width);
    const shot = async name => {
      await room('v170-layout-' + name);
      verify(await el('body').evaluate(() => {
        const root = document.querySelector('#modal-backdrop.open #modal-box') || document.querySelector('.view.active');
        return [...root.querySelectorAll('.segmented,.review-rule,.task-card,.task-timeline,.btn,.input,.switch')].every(node => {
          const box = node.getBoundingClientRect();
          return box.left >= -1 && box.right <= innerWidth + 1 && node.scrollWidth <= node.clientWidth + 1;
        });
      }), 'v170-controls-' + name);
      if (process.env.IMAGO_SCREENSHOTS) await page.screenshot({scale: 'css', animations: 'disabled',
        path: join(process.env.IMAGO_SCREENSHOTS, `${width}-${name}.png`)});
    };
    const saves = [];
    page.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === prefix + 'settings/save') saves.push(request.postDataJSON());
    });
    await go('review');
    const input = (kind, name) => el(`#review-panel [data-cfg-${kind}="image_review_config.${name}"]`);
    const choice = (key, value) => el(`[data-review-choice="${key}"][data-val="${value}"]`);
    const provider = el('#set-review-provider .cselect-trigger');
    const enable = input('bool', 'enable'), timeout = input('num', 'timeout_seconds'), redraws = input('num', 'max_redraws');
    const retries = input('num', 'network_retries');
    await has(provider, '复用参考图决策模型');
    verify(await retries.inputValue() === '1', 'v171-network-default');
    verify(!await enable.isChecked() && await timeout.inputValue() === '15' && await redraws.inputValue() === '1', 'v170-defaults');
    for (const key of ['safety','defects','semantics']) {
      verify(await input('bool', key).isChecked() && await choice(key+'_level','standard').getAttribute('aria-pressed') === 'true', 'v170-default-'+key);
    }
    await has(el('#review-panel'), '安全审查未通过或不可用都不发送');
    verify(await choice('final_policy','block').getAttribute('aria-pressed') === 'true', 'v170-default-block');
    await shot('review-light');
    await activate(el('#theme-toggle'));
    await el('html[data-theme=dark]').waitFor();
    await shot('review-dark');
    await activate(provider);
    if (!rollback) await el('#set-review-provider [data-val="fixture-decision"]').waitFor();
    await activate(el('#set-review-provider [data-val="fixture-aux"]'));
    await timeout.fill('30');
    await activate(choice('safety_level','strict'));
    await activate(choice('semantics_level','lenient'));
    await activate(choice('final_policy','warn'));
    await redraws.fill('0');
    await retries.fill('2');
    await activate(enable.locator('..'));
    await waitCount('POST', 'settings/save', rollback ? 500 : 200);
    await enable.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
    verify(await enable.isChecked() === !rollback && JSON.stringify(saves) === JSON.stringify([{settings:{image_review_config:{enable:true}}}]), 'v170-enable-only');
    verify(await timeout.inputValue() === '30' && await redraws.inputValue() === '0' && await choice('final_policy','warn').getAttribute('aria-pressed') === 'true', 'v170-keeps-draft');
    await has(provider, 'fixture-aux');
    verify(await retries.inputValue() === '2', 'v171-network-draft');
    await el('#save-bar.show').waitFor();
    if (rollback) {
      await configObservation(ui, [], 2, 'v170-rollback');
      await activate(el('#btn-discard-all'));
      await activate(el('#modal-confirm'));
      await el('#save-bar.show').waitFor({state:'hidden'});
      verify(!await enable.isChecked() && await timeout.inputValue() === '15', 'v170-discard-after-rollback');
      return;
    }
    const defects = input('bool','defects');
    await activate(defects.locator('..'));
    await waitCount('POST','settings/save',200,2);
    await defects.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
    verify(JSON.stringify(saves[1]) === JSON.stringify({settings:{image_review_config:{defects:false}}}), 'v170-second-switch-isolated');
    await retries.fill('3');
    await activate(el('#btn-save-all'));
    await has(el('#toast-wrap'), '0 到 2');
    verify(saves.length === 2, 'v171-retry-range-no-write');
    await retries.fill('2');
    await timeout.fill('61');
    await activate(el('#btn-save-all'));
    await has(el('#toast-wrap'), '3 到 60');
    verify(saves.length === 2, 'v170-invalid-timeout-no-write');
    await timeout.fill('30');
    await activate(el('#btn-save-all'));
    await waitCount('POST','settings/save',200,3);
    await el('#save-bar.show').waitFor({state:'hidden'});
    verify(JSON.stringify(saves[2]) === JSON.stringify({settings:{image_review_config:{provider_id:'fixture-aux',timeout_seconds:30,
      safety_level:'strict',semantics_level:'lenient',final_policy:'warn',max_redraws:0,network_retries:2}}}), 'v170-save-only-drafts');
    await page.reload({waitUntil:'domcontentloaded'});
    await go('review');
    await has(provider,'fixture-aux');
    verify(await retries.inputValue() === '2', 'v171-network-reload');
    verify(await enable.isChecked() && !await defects.isChecked() && await timeout.inputValue() === '30' && await redraws.inputValue() === '0'
      && await choice('safety_level','strict').getAttribute('aria-pressed') === 'true' && await choice('semantics_level','lenient').getAttribute('aria-pressed') === 'true'
      && await choice('final_policy','warn').getAttribute('aria-pressed') === 'true', 'v170-reload');
    if (touch) await activate(el('#theme-toggle'));
    await redraws.scrollIntoViewIfNeeded();
    await shot('review-policy');
    verify(runs.full === 0 && runs.live === 0, 'v170-inactive-gallery');
    await go('tasks');
    const card = el('[data-task-id="live-001"]');
    await has(card, '审查成图');
    await has(card, '4.2 秒');
    await el('body').evaluate(() => window.scrollTo(0,0));
    await shot('gallery');
    await card.evaluate(node => {window.originalCard = node;});
    await activate(card.locator('[data-task-detail]'));
    await has(el('[data-detail-state]'), '审查成图');
    await has(el('#modal-content'), '首选节点不可用');
    await activate(el('.task-timeline summary').first());
    await has(el('.task-timeline pre').first(), '<safe-text>');
    runs.phase = 'redrawing';
    await has(el('[data-detail-state]'), '重新绘制');
    await has(el('.task-timeline'), '审查重绘');
    await has(el('.round-review').first(), '审查网络重试 2 次：请求超时、审查服务限流');
    await has(el('.round-review').first(), '严重度 2 · 阈值 2 · 未通过');
    verify(await el('.task-timeline details[open]').count() === 1 && await card.evaluate(node => node === window.originalCard), 'v170-preserves-card-and-prompt');
    await activate(el('.task-timeline summary').first());
    await el('#modal-box').evaluate(box => {box.scrollTop = 0;});
    await shot('timeline');
    const hide = hidden => el('body').evaluate((_, hidden) => {
      if (hidden) Object.defineProperty(document, 'hidden', {configurable:true, value:true});
      else delete document.hidden;
      document.dispatchEvent(new Event('visibilitychange'));
    },hidden);
    const stopped = async label => {
      const before = [runs.full,runs.live,runs.details];
      await page.waitForTimeout(2850); // longer than one actual polling interval
      verify(before.join() === [runs.full,runs.live,runs.details].join(), 'v170-no-poll-'+label);
    };
    await hide(true);
    await stopped('hidden');
    verify(runs.full === 1, 'v170-only-live-until-disappearance');
    await hide(false);
    await waitCount('GET','tasks',200,runs.live + 2);
    await activate(el('#modal-cancel'));
    await go('review');
    await stopped('left');
    await go('tasks');
    await waitCount('GET','tasks',200,runs.live + 3);
    await activate(card.locator('[data-task-detail]'));
    await has(el('[data-detail-state]'), '重新绘制');
    runs.phase = 'finished';
    await has(el('[data-detail-state]'), '成功');
    await has(el('.round-review').last(), '警告后发送');
    await has(el('#task-outbound-prompt'), '更新后的提示词');
    verify(await el('#modal-box safe-text').count() === 0 && await card.evaluate(node => node === window.originalCard), 'v170-escaped-terminal');
    verify(runs.full === 4 && runs.params.every(p => p === 'limit=30' || p === 'live=1') && runs.params.slice(-2).join() === 'live=1,limit=30', 'v170-one-full-refresh');
    await shot('warning');
    await activate(el('#modal-cancel'));
    await has(card, '审查警告');
    verify(await el('.task-card').count() === 2, 'v170-no-duplicate');
    await activate(el('[data-task-id="legacy-record"] [data-task-detail]'));
    await has(el('#modal-content'), '旧记录，没有时间线');
    verify(!await el('.task-timeline').count(), 'v170-legacy-detail');
    await stopped('idle');
  };
  return [rollback ? 'settings-fail' : 'v161', touch ? android(width) : desktop, scenario, respond];
}

module.exports = {studioV170};
