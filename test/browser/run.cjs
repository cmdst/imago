const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { existsSync, readFileSync } = require('node:fs');
const { homedir } = require('node:os');
const { dirname, join } = require('node:path');
const { createInterface } = require('node:readline');
const { personaRace } = require('./persona-race.cjs');
const { studioV170 } = require('./studio-v170.cjs');
const { studioV180 } = require('./studio-v180.cjs');

const use = (name, fallback) => process.env[name] || (existsSync(fallback) ? fallback : undefined);
const sdk = process.env.ASTRBOT_PAGE_SDK;
const dashboardFrame = process.env.ASTRBOT_PLUGIN_VIEW_FRAME || (sdk && join(
  dirname(sdk), '../../dashboard/src/components/plugins/PluginViewFrame.vue',
));
const python = process.env.IMAGO_BROWSER_PYTHON || 'python3';
const chromiumPath = use('IMAGO_BROWSER_CHROMIUM', join(homedir(), '.cache/ms-playwright/chromium-1228/chrome-linux64/chrome'));
const pwPath = use('IMAGO_BROWSER_PLAYWRIGHT', '/opt/pw-mcp/node_modules/playwright-core') || 'playwright-core';

class CheckFailure extends Error {}
function verify(ok, label = 'assertion') {
  if (!ok) throw new CheckFailure(label);
}
async function check(label, action) {
  try { return await action(); } catch (error) {
    if (error instanceof CheckFailure) throw error;
    throw new CheckFailure(label, {cause: error});
  }
}

async function fixture(scenario, options, test, respond = () => undefined) {
  const env = {
    // Keep bytecode off the external checkout, but reuse heavy host imports between scenarios.
    PATH: process.env.PATH, LANG: 'C.UTF-8', PYTHONPYCACHEPREFIX: join(process.env.TMPDIR || homedir(), 'imago-pycache'),
    HOME: process.env.HOME, TMPDIR: process.env.TMPDIR, ASTRBOT_ROOT: process.env.ASTRBOT_ROOT,
  };
  const server = spawn(python, [join(__dirname, 'loopback.py'), sdk, scenario, dashboardFrame], {
    env, stdio: ['ignore', 'pipe', 'ignore'],
  });
  const exit = new Promise(resolve => {
    server.once('exit', resolve);
    server.once('error', resolve);
  });
  const lines = createInterface({input: server.stdout});
  let browser;
  try {
    const [port] = await Promise.race([
      once(lines, 'line'), exit.then(() => []), timeout(45000).then(() => []),
    ]);
    verify(/^\d+$/.test(port || ''), 'loopback-start');
    const url = `http://127.0.0.1:${port}/`;
    const { chromium } = require(pwPath);
    browser = await chromium.launch({
      executablePath: chromiumPath, timeout: 10000,
      args: ['--disable-background-networking', '--disable-sync', '--no-first-run'],
    });
    const context = await browser.newContext({...options, acceptDownloads: false, serviceWorkers: 'block'});
    context.setDefaultTimeout(5000);
    await context.route('**/*', async route => {
      const request = route.request();
      const destination = request.url();
      if (!destination.startsWith(url)) return route.abort();
      const injected = await respond(request.method(), new URL(destination).pathname, request);
      return injected === undefined ? route.continue() : route.fulfill({status: 200, json: injected});
    });
    const page = await context.newPage();
    let errors = 0;
    let dialogs = 0;
    page.on('pageerror', () => errors++);
    page.on('dialog', dialog => { dialogs++; void dialog.dismiss(); });
    const [, sdkResponse] = await Promise.all([
      page.goto(url, {waitUntil: 'domcontentloaded', timeout: 10000}),
      page.waitForResponse(response => response.url() === `${url}api/plugin/page/bridge-sdk.js`, {timeout: 5000}),
    ]);
    verify(sdkResponse.ok() && (await sdkResponse.body()).equals(readFileSync(sdk)), 'iframe-uses-unmodified-sdk-bytes');
    verify(await page.locator('iframe').getAttribute('sandbox') === 'allow-scripts allow-forms allow-downloads', 'host-sandbox');
    verify(await page.locator('iframe').getAttribute('referrerpolicy') === 'no-referrer', 'host-referrer-policy');
    verify(await page.locator('iframe').getAttribute('title') === 'IMAGO·FUSION 管理台', 'host-frame-title');
    await check('opaque-frame-handshake', () => page.waitForFunction(() => window.fixtureOpaque?.(), null, {timeout: 5000}));
    const frame = page.frameLocator('iframe');
    const el = selector => frame.locator(selector);
    const observations = () => page.evaluate(async () => (await fetch('/fixture-observations')).json());
    const count = (method, endpoint, status = 200) => page.evaluate(([m, e, s]) => window.fixtureCount(m, e, s), [method, endpoint, status]);
    const waitCount = (method, endpoint, status = 200, minimum = 1) => page.waitForFunction(
      ([m, e, s, n]) => window.fixtureCount(m, e, s) >= n, [method, endpoint, status, minimum], {timeout: 5000},
    );
    await test({page, el, observations, count, waitCount});
    verify(errors === 0 && dialogs === 0);
  } finally {
    try {
      await browser?.close();
    } finally {
      lines.close();
      server.kill('SIGTERM');
      await exit;
    }
  }
}

// Both the runner and the HTTP fixture deliberately output no request/response data.
function timeout(ms) {
  return new Promise(resolve => setTimeout(resolve, ms).unref());
}

async function providersGet({el, waitCount}) {
  await check('providers-tab', () => openTab({el}, 'providers'));
  await check('providers-http-200', () => waitCount('GET', 'providers'));
  await check('providers-populated', () => el('#provider-list').getByText('fixture-node', {exact: true}).waitFor());
  await openTab({el}, 'settings');
  await has(el('#settings-panel'), '副脑提示词优化');
  await el('[data-sub=reference]').click();
  await has(el('#settings-panel'), '参考图压缩');
}

const tab = ({el}, name) => el(`[data-view="${name}"]`);
async function openTab(ui, name, touch = false) {
  const activate = locator => touch ? locator.tap() : locator.click();
  // Parent DOMContentLoaded may precede the iframe stylesheet and event bindings.
  // Wait for the child handshake before checking the responsive menu (also after reload).
  await ui.el('#bridge-status-pill.good').waitFor({state: 'attached'});
  const menu = ui.el('#menu-btn');
  if (await menu.isVisible() && !(await ui.el('#sidebar').evaluate(el => el.classList.contains('open')))) await activate(menu);
  await activate(tab(ui, name));
}
const has = (locator, text) => locator.filter({hasText: text}).waitFor({state: 'visible'});
const node = ({el}, id) => el('.provider-node').filter({has: el('.provider-title-line strong').getByText(id, {exact: true})});
const expand = async row => {
  if (!(await row.getAttribute('class')).split(' ').includes('expanded')) await row.locator('[data-expand]').click();
};
const nodeExists = (ui, id) => node(ui, id).waitFor({state: 'visible'});
const nodeAbsent = (ui, id) => node(ui, id).waitFor({state: 'detached'});
const notice = (ui, text) => has(ui.el('#toast-wrap'), text);

async function providersEmpty(ui) {
  await openTab(ui, 'providers');
  await ui.waitCount('GET', 'providers');
  await has(ui.el('#provider-list'), '尚未添加图片生成节点');
  verify(await ui.el('#add-provider').isEnabled(), 'empty-allows-creation');
  verify(await ui.el('#provider-load-status').isHidden(), 'empty-is-not-error');
}

async function providersError(ui) {
  await openTab(ui, 'providers');
  await ui.waitCount('GET', 'providers', 500);
  await has(ui.el('#provider-load-status'), '读取节点配置失败，请重试。');
  verify(await ui.el('#add-provider').isDisabled(), 'error-blocks-creation');
  verify(!(await ui.el('#provider-list').textContent()).includes('尚未添加图片生成节点'), 'error-is-not-empty');
}

const API_PATH = '/api/v1/plugins/extensions/imago_fusion/';
const invalidResponseMessage = '管理台收到无效的接口响应，请刷新后重试。';
const businessRejection = 'fixture-business-rejection';
const providerEnvelope = missing => ({
  status: 'ok',
  data: {
    providers: [], chat_providers: [], catalog: {api_types: []},
    ...(missing ? {} : {success: false, message: businessRejection}),
  },
});
const syntheticProviderReply = (method, endpoint, missing) => (actualMethod, path) =>
  actualMethod === method && path === `${API_PATH}${endpoint}` ? providerEnvelope(missing) : undefined;

async function providersInvalidGet(ui, message) {
  await openTab(ui, 'providers');
  await ui.waitCount('GET', 'providers');
  await has(ui.el('#provider-load-status'), message);
  verify(await ui.el('#add-provider').isDisabled(), 'invalid-envelope-blocks-creation');
  verify(!(await ui.el('#provider-list').textContent()).includes('尚未添加图片生成节点'), 'invalid-envelope-is-not-empty');
}

async function providersInvalidSave(ui, message) {
  await openTab(ui, 'providers');
  const existing = node(ui, 'fixture-http');
  await expand(existing);
  const model = existing.locator('[data-field="model"]');
  await model.fill('fixture-draft');
  await ui.el('#btn-save-all').click();
  await ui.waitCount('POST', 'providers/save');
  await notice(ui, message);
  verify(await ui.el('#btn-save-all').isEnabled(), 'invalid-envelope-keeps-dirty');
  verify(await model.inputValue() === 'fixture-draft', 'invalid-envelope-keeps-draft');
}

async function providersWrite(ui) {
  const {el, count, waitCount} = ui;
  await openTab(ui, 'providers');
  await nodeExists(ui, 'fixture-http');
  const http = node(ui, 'fixture-http');
  await expand(http);
  await http.locator('[data-field="base_url"]').fill('');
  await http.locator('[data-field="api_keys"]').fill('synthetic-fixture-only');
  await el('#btn-save-all').click();
  await waitCount('POST', 'providers/save', 400);
  await notice(ui, '不会发往新域');
  verify(await el('#btn-save-all').isEnabled(), 'save-rejection-keeps-draft');
  verify(await count('POST', 'providers/save') === 0, 'save-rejection-no-success');
  await http.locator('[data-field="base_url"]').fill('https://fixture.invalid/v1');
  await http.locator('[data-field="model"]').fill('fixture-model-updated');
  await el('#btn-save-all').click();
  await waitCount('POST', 'providers/save');
  await notice(ui, '节点配置已保存');
  await has(el('#provider-warnings'), '凭据绑定已登记');
  verify(await el('#btn-save-all').isDisabled(), 'save-clears-dirty');
  await expand(http);
  verify(await http.locator('[data-field="model"]').inputValue() === 'fixture-model-updated', 'save-returns-snapshot');
  verify(await http.locator('[data-field="api_keys"]').inputValue() === '', 'save-never-refills-credential');

  const rename = async id => {
    await http.locator('[data-provider-rename]').click();
    await el('#modal-input').fill(id);
    await el('#modal-confirm').click();
  };
  await rename('fixture-reserved');
  await waitCount('POST', 'providers/rename', 409);
  await notice(ui, '既有凭据归属冲突或不可核验');
  await nodeExists(ui, 'fixture-http');
  await nodeAbsent(ui, 'fixture-reserved');
  await rename('fixture-renamed');
  await waitCount('POST', 'providers/rename');
  await nodeExists(ui, 'fixture-renamed');
  await nodeAbsent(ui, 'fixture-http');
  await has(el('#provider-warnings'), '凭据绑定已随节点改名迁移');
  await has(el('#provider-summary'), '当前主节点：「fixture-renamed」');
  verify(await count('POST', 'providers/save') === 1, 'rename-does-not-save-other-fields');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await openTab(ui, 'providers');
  await nodeExists(ui, 'fixture-renamed');
  const renamed = node(ui, 'fixture-renamed');
  await expand(renamed);
  verify(await renamed.locator('[data-field="model"]').inputValue() === 'fixture-model-updated', 'saved-model-after-reload');
  // A successful rename must migrate the binding so that a later deletion can forget it.
  await confirm(ui, renamed.locator('[data-provider-delete]'), '标记为删除', 'accept', 'POST', 'providers/save');
  await nodeAbsent(ui, 'fixture-renamed');
  await el('#btn-save-all').click();
  await waitCount('POST', 'providers/save');
  await has(el('#provider-warnings'), '凭据绑定已清除：fixture-renamed');
  await has(el('#provider-summary'), '当前主节点：「fixture-node」');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await openTab(ui, 'providers');
  await nodeAbsent(ui, 'fixture-renamed');
  await has(el('#provider-summary'), '当前主节点：「fixture-node」');
  await createProviderDraft(ui, 'fixture-renamed');
  const fresh = el('.provider-node').filter({has: el('[data-field="id"]:not([readonly])')});
  await fresh.locator('[data-field="base_url"]').fill('https://fresh.invalid/v1');
  await fresh.locator('[data-field="api_keys"]').fill('synthetic-new-fixture');
  await el('#btn-save-all').click();
  await waitCount('POST', 'providers/save');
  await notice(ui, '节点配置已保存');
  await has(el('#provider-warnings'), '凭据绑定已登记');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await openTab(ui, 'providers');
  await nodeExists(ui, 'fixture-renamed');
  await has(el('#provider-summary'), '当前主节点：「fixture-node」');
  const recreated = node(ui, 'fixture-renamed');
  await expand(recreated);
  await recreated.locator('[data-field="base_url"]').fill('https://other.invalid/v1');
  const priorSaves = await count('POST', 'providers/save', 0);
  await el('#btn-save-all').click();
  await notice(ui, '目标主机已变更');
  verify(await count('POST', 'providers/save', 0) === priorSaves, 'recreated-node-host-change-is-blocked');
}

async function configObservation(ui, paths, writes, label) {
  const result = await ui.observations();
  verify(result.diskMatchesMemory && !result.bindingsChanged, `${label}-memory-and-bindings`);
  verify(result.writes === writes &&
    JSON.stringify(result.changedConfigPaths) === JSON.stringify([...paths].sort()), `${label}-persisted-fields`);
  return result;
}

const providerField = (row, field) => row.locator(`[data-field="${field}"]`);
const setting = (ui, kind, path) => ui.el(`[data-cfg-${kind}="${path}"]`);
const probeStatus = (row, state) => row.locator(`[data-probe-status][data-state="${state}"]`);
const providerSave = ui => ui.el('#btn-save-all');
const equalInput = async (input, expected, label) => verify(await input.inputValue() === expected, label);
const saveButtonSettled = ui => ui.el('#btn-save-all:disabled').waitFor();

async function openProviders(ui, id, touch = false) {
  const activate = locator => touch ? locator.tap() : locator.click();
  await openTab(ui, 'providers', touch);
  const row = node(ui, id);
  await row.waitFor();
  await activate(row.locator('[data-expand]'));
  return row;
}

async function modelProbe(ui, width, touch) {
  const activate = locator => touch ? locator.tap() : locator.click();
  const row = await openProviders(ui, 'fixture-http', touch);
  const probe = row.locator('[data-provider-test]');
  await activate(probe);
  await check('probe-success', () => probeStatus(row, 'success').waitFor());
  await ui.waitCount('POST', 'providers/test');
  const initial = await configObservation(ui, [], 0, 'probe-is-read-only');
  verify(initial.probeResolves === 1 && initial.probeRequests === 1 && initial.validProbeRequests === 1,
    'one-model-list-get-with-saved-key');
  verify(/^\d+ ms$/.test(await row.locator('[data-probe-elapsed]').textContent()), 'probe-elapsed');
  verify(await row.locator('[data-probe-model]').count() === 3, 'model-list-deduplicated');
  verify(await row.evaluate((_, expected) => (
    innerWidth === expected.width &&
    (navigator.maxTouchPoints > 0) === expected.touch &&
    document.documentElement.scrollWidth <= innerWidth
  ), {width, touch}), 'probe-viewport-no-horizontal-overflow');
  verify(await providerSave(ui).isDisabled(), 'probe-does-not-dirty-form');

  const filter = row.locator('[data-probe-filter]');
  await filter.fill('nothing-matching');
  await check('probe-filter-no-match', () => has(row.locator('[data-probe-result]'), '没有匹配的模型'));
  verify(await row.locator('[data-probe-model]:visible').count() === 0, 'probe-filter-hides-all');
  await filter.fill('AURORA');
  await row.locator('[data-probe-model="nebula-v1"]').waitFor({state: 'hidden'});
  verify(await row.locator('[data-probe-model]:visible').count() === 2, 'probe-search-filters-case-insensitively');
  verify(await filter.evaluate(input => input === document.activeElement), 'probe-filter-stable-focus');
  await activate(row.locator('[data-probe-use="aurora-v2"]'));
  await activate(row.locator('[data-probe-add="aurora-v1"]'));
  await equalInput(providerField(row, 'model'), 'aurora-v2', 'probe-selects-primary-model');
  await equalInput(providerField(row, 'available_models'), 'aurora-v1', 'probe-appends-fallback-model');
  verify(await row.locator('[data-probe-add="aurora-v1"]').getAttribute('aria-disabled') === 'true',
    'probe-prevents-duplicate-fallback');
  verify(await ui.count('POST', 'providers/save', 0) === 0 && await ui.count('POST', 'providers/toggle', 0) === 0,
    'model-picks-are-drafts');
  await configObservation(ui, [], 0, 'draft-models');

  verify(await providerSave(ui).evaluate(button => Boolean(
    document.querySelector('#provider-list').compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING,
  )), 'bottom-save-follows-node-editor');
  await activate(providerSave(ui));
  await ui.waitCount('POST', 'providers/save');
  await notice(ui, '节点配置已保存');
  await saveButtonSettled(ui);
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  const saved = await openProviders(ui, 'fixture-http', touch);
  await equalInput(providerField(saved, 'model'), 'aurora-v2', 'saved-primary-model-after-reload');
  await equalInput(providerField(saved, 'available_models'), 'aurora-v1', 'saved-fallback-model-after-reload');
}

async function probeFailure(ui) {
  const row = await openProviders(ui, 'fixture-http');
  await row.locator('[data-provider-test]').click();
  await check('auth-failure-inline', () => has(probeStatus(row, 'error'), '上游拒绝鉴权'));
  await ui.waitCount('POST', 'providers/test');
  verify(await row.locator('[data-probe-model]').count() === 0, 'failed-probe-has-no-candidates');
  const result = await configObservation(ui, [], 0, 'failed-probe');
  verify(result.probeResolves === 1 && result.probeRequests === 1 && result.validProbeRequests === 1,
    'failed-probe-no-retry');
}

async function probeUnsupportedAndChangedOrigin(ui) {
  const native = await openProviders(ui, 'fixture-node');
  await native.locator('[data-provider-test]').click();
  await check('unsupported-inline', () => has(probeStatus(native, 'unsupported'), '手动填写模型'));
  const afterUnsupported = await configObservation(ui, [], 0, 'unsupported-probe');
  verify(await ui.count('POST', 'providers/test') === 1 && afterUnsupported.probeResolves === 0 &&
    afterUnsupported.probeRequests === 0, 'unsupported-reaches-page-api-only');

  const row = node(ui, 'fixture-http');
  await expand(row);
  const changedOrigin = 'https://changed.invalid/v1';
  await providerField(row, 'base_url').fill(changedOrigin);
  await equalInput(providerField(row, 'api_keys'), '', 'stored-key-never-refilled');
  await row.locator('[data-provider-test]').click();
  await check('changed-origin-inline', () => has(probeStatus(row, 'error'), '请重新填写 API Key'));
  verify(await ui.count('POST', 'providers/test', 0) === 1, 'changed-origin-ui-never-posts');
  // Also exercise defense in depth by invoking the immutable SDK directly from
  // this same opaque iframe; hit PageAPI without the UI preflight.
  const refused = await row.evaluate(async (_, baseUrl) => {
    const result = await window.AstrBotPluginPage.apiPost('providers/test', {
      id: 'fixture-http', api_type: 'openai_image', base_url: baseUrl, enable_proxy: false,
    });
    return result.success === false && result.code === 'cross_host_requires_keys' && result.models.length === 0;
  }, changedOrigin);
  verify(refused, 'real-page-api-refuses-cross-origin-saved-key');
  verify(await ui.count('POST', 'providers/test') === 2, 'direct-sdk-request-reaches-page-api');
  const result = await configObservation(ui, [], 0, 'blocked-probes');
  verify(result.probeResolves === 0 && result.probeRequests === 0, 'blocked-probes-never-leave-backend');
}

// The visible switch is the label; its 0x0 native input stays keyboard-focusable.
async function flipSwitch(input) {
  await input.focus();
  await input.press('Space');
}

async function createProviderDraft(ui, id) {
  await ui.el('#add-provider').click();
  await ui.el('#modal-input').fill(id);
  await ui.el('#modal-confirm').click();
  await nodeExists(ui, id);
}

async function toggle(ui, control, value, requestIndex, paths) {
  const focus = await control.elementHandle();
  try {
    verify(await control.isChecked() !== value, 'switch-changes-actual-value');
    await flipSwitch(control);
    await ui.waitCount('POST', 'providers/toggle', 200, requestIndex);
    await notice(ui, '开关已保存');
    await control.and(ui.el('[aria-busy="false"]')).waitFor({state: 'attached'});
    verify(await control.isChecked() === value, 'switch-reflects-persisted-value');
    verify(await focus.evaluate(input => input.isConnected && input === document.activeElement), 'switch-retains-focus');
    verify(await ui.count('POST', 'providers/toggle', 0) === requestIndex, 'one-toggle-post-per-change');
    verify(await ui.count('POST', 'providers/save', 0) === 0, 'switch-never-posts-form-save');
    await configObservation(ui, paths, requestIndex, 'switch-only-updates-requested-field');
  } finally {
    await focus.dispose();
  }
}

async function immediateToggles(ui) {
  const native = await openProviders(ui, 'fixture-node');
  const http = node(ui, 'fixture-http');
  await expand(http);
  const model = providerField(http, 'model');
  const paths = [];
  await model.fill('draft-http-model');
  await configObservation(ui, [], 0, 'draft-model');
  await toggle(ui, providerField(native, 'enabled'), false, 1, paths.concat('providers/0/enabled'));
  paths.push('providers/0/enabled');
  await toggle(ui, providerField(native, 'stream'), true, 2, paths.concat('providers/0/stream'));
  paths.push('providers/0/stream');
  await toggle(ui, providerField(http, 'enable_proxy'), true, 3, paths.concat('providers/1/enable_proxy'));
  paths.push('providers/1/enable_proxy');
  await equalInput(model, 'draft-http-model', 'provider-draft-survives-toggles');
  verify(await providerSave(ui).isEnabled(), 'toggle-does-not-clear-form-dirty');

  await ui.page.reload({waitUntil: 'domcontentloaded'});
  const reloaded = await openProviders(ui, 'fixture-node');
  await expand(http);
  verify(!(await providerField(reloaded, 'enabled').isChecked()) && await providerField(reloaded, 'stream').isChecked() &&
    await providerField(http, 'enable_proxy').isChecked(), 'three-switch-states-survive-reload');
  await equalInput(model, 'saved-http-model', 'provider-draft-never-persisted');
  verify(await providerSave(ui).isDisabled(), 'no-dirty-form-on-reload');

  await createProviderDraft(ui, 'fixture-local-draft');
  const fresh = ui.el('.provider-node').filter({has: ui.el('[data-field="id"]:not([readonly])')});
  const enabled = providerField(fresh, 'enabled');
  await flipSwitch(enabled);
  const proxy = providerField(fresh, 'enable_proxy');
  await flipSwitch(proxy);
  verify(await ui.count('POST', 'providers/toggle', 0) === 0 && await ui.count('POST', 'providers/save', 0) === 0,
    'new-node-switches-are-draft-only');
  await configObservation(ui, paths, 3, 'new-node-no-backend-write');
}

async function toggleRollback(ui) {
  const row = await openProviders(ui, 'fixture-http');
  const model = providerField(row, 'model');
  const proxy = providerField(row, 'enable_proxy');
  await model.fill('draft-after-failure');
  verify(!(await proxy.isChecked()), 'rollback-starts-off');
  await flipSwitch(proxy);
  await ui.waitCount('POST', 'providers/toggle', 500);
  await notice(ui, '已恢复原状态');
  await proxy.and(ui.el('[aria-busy="false"]')).waitFor({state: 'attached'});
  verify(!(await proxy.isChecked()) && await proxy.getAttribute('aria-checked') === 'false', 'switch-ui-rolled-back');
  await equalInput(model, 'draft-after-failure', 'failed-toggle-keeps-draft');
  verify(await providerSave(ui).isEnabled(), 'failed-toggle-keeps-form-dirty');
  await configObservation(ui, [], 2, 'toggle-failure-disk-rollback');
  const focus = await proxy.elementHandle();
  try {
    verify(await focus.evaluate(input => input === document.activeElement), 'rollback-keeps-switch-focus');
  } finally {
    await focus.dispose();
  }
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  const saved = await openProviders(ui, 'fixture-http');
  verify(!(await providerField(saved, 'enable_proxy').isChecked()), 'failed-switch-remains-off-after-reload');
  await equalInput(providerField(saved, 'model'), 'saved-http-model', 'rollback-draft-not-persisted');
}

async function confirm(ui, button, text, choice, method, endpoint, before = 0) {
  const dialog = ui.el('#modal-backdrop');
  await button.click();
  await has(dialog, text);
  verify(await dialog.evaluate(element => element.querySelector('[role=dialog][aria-modal=true]') !== null), 'real-in-document-modal');
  verify(await ui.count(method, endpoint, 0) === before, 'no-request-before-confirmation');
  await dialog.locator(choice === 'accept' ? '#modal-confirm' : '#modal-cancel').click();
  await dialog.waitFor({state: 'hidden'});
}

async function confirmations(ui) {
  const {el, count, waitCount} = ui;
  await openTab(ui, 'providers');
  await nodeExists(ui, 'fixture-node');
  const existing = node(ui, 'fixture-node');
  await expand(existing);
  const clear = existing.locator('[data-field="clear_api_keys"]');
  await clear.check();
  await confirm(ui, el('#btn-save-all'), '休眠的 HTTP API Key', 'cancel', 'POST', 'providers/save');
  await notice(ui, '已取消清空密钥');
  verify(!(await clear.isChecked()), 'cancel-resets-clear-flag');
  verify(await count('POST', 'providers/save', 0) === 0, 'cancel-clear-no-write');
  await clear.check();
  await confirm(ui, el('#btn-save-all'), '休眠的 HTTP API Key', 'accept', 'POST', 'providers/save');
  await waitCount('POST', 'providers/save');
  await notice(ui, '节点配置已保存');
  await clear.waitFor({state: 'detached'});
  verify(await existing.locator('[data-field="enabled"]').isChecked(), 'native-clear-keeps-enabled');
  await expand(existing);
  const deleteNode = existing.locator('[data-provider-delete]');
  await confirm(ui, deleteNode, '标记为删除', 'cancel', 'POST', 'providers/save', 1);
  await nodeExists(ui, 'fixture-node');
  await confirm(ui, deleteNode, '标记为删除', 'accept', 'POST', 'providers/save', 1);
  await nodeAbsent(ui, 'fixture-node');
  verify(await count('POST', 'providers/save', 0) === 1, 'node-delete-staged');
  await el('#btn-save-all').click();
  await waitCount('POST', 'providers/save', 200, 2);
  await notice(ui, '节点配置已保存');

  await openTab(ui, 'quotas');
  await waitCount('GET', 'quotas');
  const quotaDelete = el('#quota-list [data-qdel="fixture-user"]');
  await confirm(ui, quotaDelete, '额度记录标记为删除', 'cancel', 'POST', 'quotas/save');
  await quotaDelete.waitFor();
  await confirm(ui, quotaDelete, '额度记录标记为删除', 'accept', 'POST', 'quotas/save');
  await quotaDelete.waitFor({state: 'detached'});
  verify(await count('POST', 'quotas/save', 0) === 0, 'quota-delete-staged');
  await el('#btn-save-all').click();
  await waitCount('POST', 'quotas/save');
  await has(el('#quota-list'), '没有匹配的用户额度记录');
  await saveButtonSettled(ui);
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await openTab(ui, 'quotas');
  await has(el('#quota-list'), '没有匹配的用户额度记录');
  await openTab(ui, 'providers');
  await has(el('#provider-list'), '尚未添加图片生成节点');
}

async function loadedImage(locator, expectedWidth) {
  await locator.waitFor({state: 'visible'});
  verify(await locator.evaluate(async (image, width) => {
    await image.decode();
    return image.naturalWidth === width && image.naturalHeight === width / 2;
  }, expectedWidth), 'image-dimensions');
}

async function personasAndMedia(ui) {
  const {el, waitCount, count} = ui;
  await openTab(ui, 'personas');
  await has(el('#persona-title'), 'fixture-astrbot');
  await check('astrbot-persona-not-deletable', () => el('#delete-persona').waitFor({state: 'hidden'}));
  await el('#btn-open-create-persona').click();
  await el('#modal-input').fill('fixture-local');
  await el('#modal-confirm').click();
  await waitCount('POST', 'personas/create');
  await has(el('#persona-title'), 'fixture-local');
  await el('#reference-files').evaluate(async input => {
    const canvas = document.createElement('canvas');
    canvas.width = 480;
    canvas.height = 240;
    const context = canvas.getContext('2d');
    context.fillStyle = '#235a78';
    context.fillRect(0, 0, canvas.width, canvas.height);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
    const transfer = new DataTransfer();
    transfer.items.add(new File([blob], 'synthetic.png', {type: 'image/png'}));
    input.files = transfer.files;
    input.dispatchEvent(new Event('change', {bubbles: true}));
  });
  await el('#upload').click();
  await waitCount('POST', 'upload');
  await loadedImage(el('#gallery img'), 360);
  await waitCount('GET', 'preview');
  await el('#gallery [data-preview-reference]').click();
  await loadedImage(el('#lightbox-image'), 480);
  await waitCount('GET', 'preview', 200, 2);
  await el('#lightbox-close').click();

  const summary = el('#persona-summary');
  await summary.fill('fixture-manual-summary');
  await el('#save-summary').click();
  await check('manual-summary-http', () => waitCount('POST', 'summary'));
  await check('manual-summary-mode', () => has(el('#summary-mode'), '手工'));
  verify(await summary.inputValue() === 'fixture-manual-summary', 'manual-summary-reloaded');
  await el('#gallery [data-reference]').check();
  await el('#rebuild').click();
  await check('rebuild-summary-http', () => waitCount('POST', 'rebuild'));
  await check('rebuild-summary-receipt', () => notice(ui, '已重建'));
  await check('rebuild-summary-mode', () => has(el('#summary-mode'), '自动摘要'));
  verify(await summary.inputValue() === 'fixture-automatic-summary', 'automatic-summary-reloaded');

  await confirm(ui, el('#gallery [data-delete]'), '移除', 'accept', 'POST', 'delete');
  await waitCount('POST', 'delete');
  await has(el('#gallery'), '尚无参考图');
  await confirm(ui, el('#delete-persona'), '删除本地角色', 'cancel', 'POST', 'personas/delete');
  await has(el('#persona-title'), 'fixture-local');
  verify(await count('POST', 'personas/delete', 0) === 0, 'cancel-persona-no-write');
  await confirm(ui, el('#delete-persona'), '删除本地角色', 'accept', 'POST', 'personas/delete');
  await waitCount('POST', 'personas/delete');
  await has(el('#persona-title'), 'fixture-astrbot');
  verify(await el('#persona-cards').getByText('fixture-local', {exact: true}).count() === 0, 'deleted-persona-leaves-sidebar');

  await openTab(ui, 'tasks');
  await waitCount('GET', 'tasks');
  await has(el('#task-status'), '共 1 条任务');
  await has(el('#task-list'), '成功');
  await loadedImage(el('#task-list img'), 360);
  await waitCount('GET', 'task-image');
  const first = await el('#task-list img').getAttribute('src');
  await el('#task-list [data-task-step="1"]').click();
  await has(el('#task-list [data-task-position]'), '2 / 2');
  await waitCount('GET', 'task-image', 200, 2);
  await loadedImage(el('#task-list img'), 360);
  verify(first !== await el('#task-list img').getAttribute('src'), 'other-delivered-thumbnail');
  await el('#task-list [data-task-preview]').click();
  await loadedImage(el('#lightbox-image'), 480);
  await waitCount('GET', 'task-image', 200, 3);
  await el('#lightbox-close').click();
}

async function changeFocused(locator, fill, touch) {
  if (touch) await locator.tap();
  else await locator.focus();
  const original = await locator.elementHandle();
  try {
    await locator.selectOption(fill);
    verify(await original.evaluate(element => element.isConnected && document.activeElement === element), 'stable-select-node-and-focus');
    verify(await locator.inputValue() === fill, 'native-select-change-applied');
  } finally {
    await original.dispose();
  }
}

async function changeCustomSelect(row, field, value, touch) {
  const select = row.locator(`[data-node-select="${field}"]`);
  const activate = locator => touch ? locator.tap() : locator.click();
  await activate(select.locator('.cselect-trigger'));
  await activate(select.locator(`[data-val="${value}"]`));
  verify(await select.locator(`[data-val="${value}"]`).evaluate(option => option.classList.contains('selected')),
    'custom-select-change-applied');
  verify(await select.locator('.cselect-trigger').evaluate(el => el === document.activeElement),
    'custom-select-restores-focus');
}

async function responsive(ui, touch) {
  const {el} = ui;
  verify(await el('.app').evaluate((element, expected) => (
    (navigator.maxTouchPoints > 0) === expected &&
    (innerWidth <= 430) === expected &&
    document.documentElement.scrollWidth <= innerWidth
  ), touch), 'viewport-touch-and-no-overflow');
  const activate = locator => touch ? locator.tap() : locator.click();
  if (touch) verify(await el('#menu-btn').evaluate(button => button.getBoundingClientRect().left > innerWidth / 2), 'right-hand-drawer');
  const currentTheme = await el('html').getAttribute('data-theme');
  await activate(el('#theme-toggle'));
  verify(await el('html').getAttribute('data-theme') !== currentTheme, 'theme-switch');
  await openTab(ui, 'personas', touch);
  verify(await el('#persona-search').isVisible(), 'persona-search');
  verify(await el('#btn-open-create-persona').isVisible(), 'persona-create');
  await openTab(ui, 'providers', touch);
  await nodeExists(ui, 'fixture-node');
  const row = node(ui, 'fixture-node');
  await activate(row.locator('[data-expand]'));
  await changeFocused(row.locator('[data-field="astrbot_provider_id"]'), 'fixture-aux', touch);
  await changeCustomSelect(row, 'api_type', 'openai_image', touch);
  await row.locator('[data-field="base_url"]').waitFor();
  const sizeHelp = row.locator('[id$="-default_size-help"]');
  verify((await sizeHelp.textContent()).includes('换算为预设像素'), 'openai-size-help');
  await changeCustomSelect(row, 'api_type', 'astrbot_native', touch);
  await row.locator('[data-field="astrbot_provider_id"]').waitFor();
  verify(!(await sizeHelp.textContent()).includes('换算为预设像素'), 'native-size-help');
  await openTab(ui, 'settings', touch);
  await activate(el('[data-sub=reference]'));
  await activate(el('#compression-advanced summary'));
  verify(await el('[data-cfg-range="reference_compress_config.max_edge"]').isVisible(), 'compression-sliders');
}

// Prompt templates now have an independent editor. Keep a normal optimizer setting dirty
// while exercising the settings panel's immediate save and rollback paths.
async function optimizerDraft(ui) {
  const trigger = ui.el('#set-opt-prov .cselect-trigger');
  await has(trigger, '跟随当前会话默认 LLM');
  await trigger.click();
  await ui.el('#set-opt-prov [data-val="fixture-aux"]').click();
  await has(trigger, 'fixture-aux');
  return trigger;
}

async function settingsSave(ui) {
  await openTab(ui, 'settings');
  await ui.waitCount('GET', 'settings');
  const optimizer = setting(ui, 'bool', 'optimizer_config.enable_optimizer');
  const before = await optimizer.isChecked();
  const provider = await optimizerDraft(ui);
  await flipSwitch(optimizer);
  await ui.waitCount('POST', 'settings/save');
  await notice(ui, '开关已保存');
  await has(provider, 'fixture-aux');
  await configObservation(ui, ['optimizer_config/enable_optimizer'], 1, 'single-switch-commit');
  await ui.el('[data-sub="baidu"]').click();
  const apiKey = setting(ui, 'str', 'baidu_config.api_key');
  const secret = setting(ui, 'str', 'baidu_config.secret_key');
  await equalInput(apiKey, '', 'api-key-not-refilled');
  await equalInput(secret, '', 'secret-key-not-refilled');
  verify((await apiKey.getAttribute('placeholder')).includes('********'), 'key-mask');
  await ui.el('#btn-save-all').click();
  await ui.waitCount('POST', 'settings/save', 200, 2);
  await saveButtonSettled(ui);
  verify(await ui.count('POST', 'providers/save', 0) === 0, 'settings-do-not-write-providers');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await openTab(ui, 'settings');
  await has(provider, 'fixture-aux');
  await configObservation(ui, ['optimizer_config/enable_optimizer', 'optimizer_config/optimizer_provider_id'], 2, 'draft-after-explicit-save');
  verify(await optimizer.isChecked() === !before, 'settings-switch-survives-reload');
}

async function settingsRollback(ui) {
  await openTab(ui, 'settings');
  const field = setting(ui, 'bool', 'optimizer_config.enable_optimizer');
  const before = await field.isChecked();
  const provider = await optimizerDraft(ui);
  await flipSwitch(field);
  await ui.waitCount('POST', 'settings/save', 500);
  await field.and(ui.el('[aria-busy="false"]')).waitFor({state: 'attached'});
  verify(await field.isChecked() === before, 'failed-settings-switch-restored');
  await has(provider, 'fixture-aux');
  verify(await ui.el('#btn-save-all').isEnabled(), 'failed-settings-switch-keeps-draft');
  await configObservation(ui, [], 2, 'failed-settings-switch-restores-disk');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await openTab(ui, 'settings');
  await has(provider, '跟随当前会话默认 LLM');
  verify(await field.isChecked() === before, 'failed-settings-switch-survives-reload');
}

async function playgroundFlow(ui) {
  const {el} = ui;
  await openTab(ui, 'playground');
  await el('#pg-prompt').fill('fixture-scene <not-a-tag>');
  if (await el('#pg-use-opt').isChecked()) await flipSwitch(el('#pg-use-opt'));
  await el('#pg-dry-run').click();
  await ui.waitCount('POST', 'playground/preview-prompt');
  await has(el('#pg-final-prompt'), 'fixture-outbound: fixture-scene <not-a-tag>');
  await has(el('#pg-prompt-layers'), '用户描述');
  await has(el('#pg-payload-stats'), '0 张');
  verify(await el('#pg-prompt-layers not-a-tag').count() === 0, 'preview-layers-escape-text');
  verify(await el('#pg-result-img').isHidden() && (await ui.observations()).generationRequests === 0,
    'preview-does-not-generate');
  await el('#pg-run-btn').click();
  await ui.waitCount('POST', 'playground/generate');
  await loadedImage(el('#pg-result-img'), 480);
  await has(el('#pg-stage-meta'), 'fixture-node');
  await openTab(ui, 'tasks');
  await has(el('#task-list'), 'fixture-node');
  await loadedImage(el('#task-list img'), 360);
  verify((await ui.observations()).generationRequests === 1, 'generate-writes-one-history-item');
}

function studioLayout({el}, width) {
  return label => check(label, async () => verify(await el('html').evaluate((root, cssWidth) => {
    const dialog = document.querySelector('#modal-backdrop.open .modal-box');
    const box = dialog?.getBoundingClientRect();
    return innerWidth === cssWidth && document.documentElement.scrollWidth <= innerWidth &&
      (!dialog || (box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight && dialog.scrollWidth <= dialog.clientWidth));
  }, width), label));
}

async function studioV155(ui, width, touch) {
  const {el} = ui;
  const activate = locator => touch ? locator.tap() : locator.click();
  const room = studioLayout(ui, width);
  const choose = async (selector, option) => {
    await activate(el(`${selector} .cselect-trigger`));
    await activate(el(`${selector} .cselect-opt`).getByText(option, {exact: true}));
  };
  if (touch) await activate(el('#theme-toggle'));
  await room('v155-initial-layout');

  const row = await openProviders(ui, 'fixture-http', touch);
  await activate(row.locator('details summary'));
  for (const [field, value, message] of [
    ['reference_image_limit', '-1', '参考图上限必须'], ['reference_image_limit', '1.5', '参考图上限必须'],
    ['timeout', '9', '单次超时必须'], ['timeout', '', '单次超时必须'], ['timeout', '1e2', '单次超时必须'],
  ]) {
    const input = providerField(row, field);
    await input.fill(value);
    await activate(providerSave(ui));
    await notice(ui, message);
    verify(await input.inputValue() === value && await input.getAttribute('aria-invalid') === 'true', `v155-${field}-keeps-invalid`);
    verify(await input.evaluate(element => element === document.activeElement), `v155-${field}-focuses-invalid`);
    verify(await ui.count('POST', 'providers/save', 0) === 0, 'v155-invalid-parameters-never-save');
    await input.fill(field === 'timeout' ? '10' : '0');
  }
  await providerField(row, 'default_size').fill('custom-vendor-size');
  await room('v155-provider-layout');
  await activate(providerSave(ui));
  await ui.waitCount('POST', 'providers/save');
  await saveButtonSettled(ui);
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  const saved = await openProviders(ui, 'fixture-http', touch);
  await activate(saved.locator('details summary'));
  await equalInput(providerField(saved, 'default_size'), 'custom-vendor-size', 'v155-provider-custom-size-persists');
  await equalInput(providerField(saved, 'reference_image_limit'), '0', 'v155-provider-zero-reference-cap');
  await equalInput(providerField(saved, 'timeout'), '10', 'v155-provider-minimum-timeout');
  await providerField(saved, 'default_size').fill('');
  await activate(providerSave(ui));
  await saveButtonSettled(ui);
  await expand(saved);
  if (!await providerField(saved, 'default_size').isVisible()) await activate(saved.locator('details summary'));
  await equalInput(providerField(saved, 'default_size'), '', 'v155-provider-blank-size-persists');

  await openTab(ui, 'settings', touch);
  await activate(el('[data-sub=baidu]'));
  for (const [i, field] of ['enable_color_enhance', 'enable_contrast_enhance', 'enable_dehaze'].entries()) {
    const input = setting(ui, 'bool', `baidu_config.${field}`);
    verify(!await input.isChecked(), 'v155-baidu-switch-default-off');
    if(touch) await activate(input.locator('..')); else await flipSwitch(input);
    await ui.waitCount('POST', 'providers/toggle', 200, i + 1);
    await input.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
    verify(await input.isChecked(), 'v155-baidu-switch-enabled');
  }
  verify(await providerSave(ui).isDisabled() && await ui.count('POST', 'settings/save', 0) === 0, 'v155-baidu-is-immediate-toggle');
  await room('v155-baidu-layout');

  await openTab(ui, 'playground', touch);
  await ui.waitCount('GET', 'playground/presets');
  await activate(el('[data-mode="persona"]'));
  await el('[data-main-p="persona-a"]').waitFor();
  await el('#pg-prompt').fill('fixture portrait');
  await activate(el('#pg-preset-save'));
  await el('#modal-input').fill('');
  await activate(el('#modal-confirm'));
  await has(el('#modal-error'), '请填写名称');
  verify(await ui.count('POST', 'playground/presets/save', 0) === 0, 'v155-preset-name-validation');
  await el('#modal-input').fill('合照现场');
  await el('#preset-ratio').fill('5:4');
  await choose('#preset-main', 'persona-a');
  await activate(el('[data-preset-companion="persona-b"]'));
  await choose('#preset-style', 'realistic（真人实拍）');
  await room('v155-editor-layout');
  await activate(el('#modal-confirm'));
  await ui.waitCount('POST', 'playground/presets/save');
  await el('#modal-backdrop').waitFor({state: 'hidden'});
  await activate(el('#pg-preset-load'));
  verify(await el('[data-main-p="persona-a"]').getAttribute('aria-pressed') === 'true' &&
    await el('[data-comp-p="persona-b"]').getAttribute('aria-pressed') === 'true', 'v155-preset-carried-roles');
  await has(el('#pg-ratio-extra'), '5:4');
  await has(el('#pg-style-select .cselect-trigger'), '真人实拍');
  await activate(el('#pg-preset-edit'));
  await el('#modal-input').fill('合照修订');
  await el('#preset-prompt').fill('fixture portrait <safe-text>');
  await activate(el('#modal-confirm'));
  await ui.waitCount('POST', 'playground/presets/save', 200, 2);
  await el('#modal-backdrop').waitFor({state: 'hidden'});
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  if(touch) await activate(el('#theme-toggle'));
  await el('#pg-preset-select .cselect-trigger:not([disabled])').waitFor();
  await choose('#pg-preset-select', '合照修订');
  await activate(el('#pg-preset-load'));
  await equalInput(el('#pg-prompt'), 'fixture portrait <safe-text>', 'v155-preset-edit-persists');
  await activate(el('#pg-preset-delete'));
  await activate(el('#modal-cancel'));
  verify(await ui.count('POST', 'playground/presets/delete', 0) === 0, 'v155-preset-delete-cancel');
  await activate(el('#pg-preset-delete'));
  await activate(el('#modal-confirm'));
  await ui.waitCount('POST', 'playground/presets/delete');
  await has(el('#pg-preset-status'), '还没有预设');
  await equalInput(el('#pg-prompt'), 'fixture portrait <safe-text>', 'v155-delete-keeps-playground-draft');

  await el('#pg-dropzone').evaluate(zone => {
    const canvas = document.createElement('canvas'); canvas.width=128; canvas.height=64;
    const data = canvas.toDataURL().split(',')[1];
    const file=new File([Uint8Array.from(atob(data), byte => byte.charCodeAt(0))], 'fixture-external.png', {type:'image/png'});
    const transfer=new DataTransfer(); transfer.items.add(file);
    zone.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:transfer}));
  });
  await has(el('#pg-i2i-thumbs'), 'fixture-external.png');
  if(await el('#pg-use-opt').isChecked()) await flipSwitch(el('#pg-use-opt'));
  await activate(el('#pg-dry-run'));
  await ui.waitCount('POST', 'playground/preview-prompt');
  const relation=el('#pg-prompt-layers [data-layer="reference_relation"]');
  await has(relation, '参考图声明');
  verify(Boolean((await relation.locator('span').last().textContent()).trim()), 'v155-relation-text-visible');
  await has(el('#pg-payload-stats'), '附带参考图');
  await activate(el('#pg-run-btn'));
  try { await ui.waitCount('POST', 'playground/generate'); }
  catch (error) {
    if(process.env.IMAGO_BROWSER_DEBUG) console.error('v155 generate:', await el('#pg-stage-meta').textContent());
    throw error;
  }
  await loadedImage(el('#pg-result-img'), 480);
  await has(el('#pg-payload-stats'), '附带参考图');
  await openTab(ui, 'tasks', touch);

  const failed=el('.task-card').filter({hasText:'fixture_failed'});
  await has(failed, '引用 2 张');
  await activate(failed.locator('[data-task-detail]'));
  await ui.waitCount('GET', 'tasks/detail');
  await has(el('#modal-content'), 'fixture failure reason');
  await activate(el('#modal-confirm'));
  await equalInput(el('#pg-prompt'), 'fixture legacy prompt', 'v155-legacy-replays-known-prompt');
  await has(el('#pg-restore-notice'), '按需补图');
  verify(await ui.count('POST', 'playground/generate', 0) === 1, 'v155-legacy-no-automatic-generation');

  await openTab(ui, 'tasks', touch);
  const generated=el('.task-card').filter({has:el('[data-task-state="succeeded"]')});
  await activate(generated.locator('[data-task-detail]'));
  await ui.waitCount('GET', 'tasks/detail', 200, 2);
  await has(el('#task-outbound-prompt'), 'fixture portrait <safe-text>');
  await activate(el('#task-copy-prompt'));
  await notice(ui, /已复制最终出站提示词|请手动复制/);
  verify(await el('#task-outbound-prompt').evaluate(text => window.getSelection()?.toString() === text.textContent), 'v155-selects-entire-outbound-prompt');
  const external=el('[data-task-reference]').filter({hasText:'外部参考'}).first();
  await loadedImage(external.locator('img'), 128);
  await el('[data-task-reference]').filter({hasText:'角色素材'}).first().waitFor();
  await room('v155-detail-layout');
  await activate(external);
  await loadedImage(el('#lightbox-image'), 128);
  await activate(el('#lightbox-close'));
  verify(await external.evaluate(button => button === document.activeElement), 'v155-lightbox-returns-focus-to-thumbnail');
  await activate(el('#modal-confirm'));
  await equalInput(el('#pg-prompt'), 'fixture portrait <safe-text>', 'v155-replay-uses-raw-input');
  await has(el('#pg-restore-notice'), '低分辨率外部参考缩略图');
  await has(el('#pg-restore-notice'), '角色缩略图仅供查看');
  verify(await el('#pg-i2i-thumbs img').count() === 1 &&
    await el('[data-main-p="persona-a"]').getAttribute('aria-pressed') === 'true', 'v155-restore-only-external-thumb-and-original-roles');
  verify(await ui.count('POST', 'playground/generate', 0) === 1, 'v155-replay-no-automatic-generation');
  await activate(el('#pg-dry-run'));
  await ui.waitCount('POST', 'playground/preview-prompt', 200, 2);
  await has(el('#pg-payload-stats'), '附带参考图');
  await room('v155-replay-layout');
}

async function studioV160(ui, width, touch) {
  const {el, page, waitCount} = ui;
  const room = studioLayout(ui, width);
  const activate = locator => touch ? locator.tap() : locator.click();
  const flip = input => touch ? activate(input.locator('..')) : flipSwitch(input);
  const choose = async (selector, value) => {
    await activate(el(`${selector} .cselect-trigger`));
    await activate(el(`${selector} [data-val="${value}"]`));
  };
  const saves = [];
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname.endsWith('/settings/save')) saves.push(request.postDataJSON());
  });
  if (touch) await activate(el('#theme-toggle'));
  await openTab(ui, 'personas', touch);
  await has(el('#persona-title'), 'persona-a');
  const cards = el('#gallery .ref-card');
  const first = cards.first(), second = cards.nth(1);
  await second.waitFor();
  verify(await cards.count() === 2, 'v160-initial-references');
  const summary = el('#persona-summary');
  await summary.fill('保留这份摘要草稿');
  await activate(first.locator('[data-reference]'));
  const pin = async (card, checked, index) => {
    const input = card.locator('[data-ref-pin]');
    await flip(input);
    await waitCount('POST', 'references/update', 200, index);
    await input.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
    verify(await input.isChecked() === checked && await card.locator('.ref-badge').isVisible() === checked, 'v160-pin-receipt');
  };
  await pin(first, true, 1);
  verify(await el('#ref-limit-warning').isHidden(), 'v160-limit-inclusive');
  await pin(second, true, 2);
  await has(el('#ref-limit-warning'), '主节点上限 1 张');
  await room('v160-pin-layout');
  await pin(first, false, 3);
  await el('#ref-limit-warning').waitFor({state:'hidden'});
  await pin(second, false, 4);
  await has(el('#ref-tag-hint'), '可能计费');
  await activate(first.locator('[data-ref-tag]'));
  await waitCount('POST', 'references/auto-tag');
  await has(first.locator('.ref-tags'), '婚纱');
  verify(await first.locator('[data-ref-tag]').isDisabled(), 'v160-tagged-image-protected');
  const edit = first.locator('[data-ref-edit]');
  await activate(edit);
  await el('#ref-tags').waitFor();
  verify((await el('#ref-tags').inputValue()).includes('婚纱'), 'v160-editor-prefilled');
  await el('#ref-tags').fill('甲'.repeat(25));
  await activate(el('#modal-confirm'));
  await has(el('#modal-error'), '24');
  await el('#ref-tags').fill('婚纱，夜景');
  await el('#ref-note').fill('人工备注 <safe-text>');
  await room('v160-editor-layout');
  await activate(el('#modal-confirm'));
  await waitCount('POST', 'references/update', 200, 5);
  await el('#modal-backdrop').waitFor({state:'hidden'});
  verify(await edit.evaluate(button => document.activeElement === button), 'v160-editor-returns-focus');
  await has(first.locator('.ref-tags'), '夜景');
  await activate(el('#ref-tag-all'));
  await waitCount('POST', 'references/auto-tag', 200, 2);
  await has(second.locator('.ref-tags'), '婚纱');
  await has(el('#ref-tag-status'), '已打标 1 张');
  await has(first.locator('.ref-note'), '人工备注 <safe-text>');
  verify(!await first.locator('safe-text').count() && await el('#ref-tag-all').isDisabled(), 'v160-preserves-manual-annotation');
  await equalInput(summary, '保留这份摘要草稿', 'v160-metadata-keeps-summary-draft');
  verify(await first.locator('[data-reference]').isChecked(), 'v160-metadata-keeps-summary-selection');
  await room('v160-tag-layout');

  await openTab(ui, 'settings', touch);
  await activate(el('[data-sub=reference]'));
  const enable = setting(ui, 'bool', 'reference_decision_config.enable');
  const max = setting(ui, 'num', 'reference_decision_config.max_dynamic');
  await choose('#set-decision-mode', 'vision');
  await has(el('#set-decision-mode .cselect-trigger'), '视觉直选');
  await choose('#set-decision-mode', 'tags');
  await choose('#set-decision-provider', 'fixture-decision');
  await max.fill('1');
  verify(!await enable.isChecked(), 'v160-default-off');
  await flip(enable);
  await waitCount('POST', 'settings/save');
  await enable.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
  verify(await enable.isChecked() && JSON.stringify(saves) === JSON.stringify([{settings:{reference_decision_config:{enable:true}}}]), 'v160-only-enable-committed');
  await equalInput(max, '1', 'v160-switch-keeps-limit-draft');
  await has(el('#set-decision-provider .cselect-trigger'), 'fixture-decision');
  await room('v160-settings-layout');
  await activate(providerSave(ui));
  await waitCount('POST', 'settings/save', 200, 2);
  await el('#save-bar.show').waitFor({state:'hidden'});
  await page.reload({waitUntil:'domcontentloaded'});
  if (touch) await activate(el('#theme-toggle'));
  await openTab(ui, 'settings', touch);
  await activate(el('[data-sub=reference]'));
  await has(el('#set-decision-provider .cselect-trigger'), 'fixture-decision');
  await has(el('#set-decision-mode .cselect-trigger'), '标签极速决策');
  await equalInput(max, '1', 'v160-limit-persisted');
  verify(await enable.isChecked(), 'v160-enable-persisted');
  await openTab(ui, 'personas', touch);
  await has(el('#gallery'), '人工备注 <safe-text>');
  await activate(el('#btn-send-persona-pg'));
  await el('#pg-prompt').fill('婚纱');
  if (await el('#pg-use-opt').isChecked()) await flip(el('#pg-use-opt'));
  await has(el('#pg-dry-hint'), '可能');
  const inspect = async root => {
    await has(root, '标签');
    await has(root, '跳过');
    await has(root, '截断');
    const selected = root.locator('[data-decision="selected"]').first();
    await has(selected, '婚纱');
    verify(Boolean((await selected.locator('.decision-reason').textContent()).trim()), 'v160-decision-reason');
  };
  await activate(el('#pg-dry-run'));
  await waitCount('POST', 'playground/preview-prompt');
  await inspect(el('#pg-reference-decision'));
  verify(await ui.count('POST', 'playground/generate', 0) === 0, 'v160-preview-only');
  await room('v160-preview-layout');
  await activate(el('#pg-run-btn'));
  await waitCount('POST', 'playground/generate');
  await el('#pg-result-img').waitFor();
  await inspect(el('#pg-reference-decision'));
  const taskId = (await el('#pg-stage-meta .pill').last().textContent()).replace(/^任务：/, '');
  await openTab(ui, 'tasks', touch);
  await el('#task-search').fill(taskId);
  await activate(el('.task-card [data-task-detail]'));
  await waitCount('GET', 'tasks/detail');
  await inspect(el('#modal-content .reference-decision'));
  await room('v160-task-layout');
  await activate(el('#modal-cancel'));
}

async function uploadSolid(el, selector, color) {
  await el(selector).evaluate((input, fill) => {
    const c = document.createElement('canvas'); c.width = 320; c.height = 160;
    const ctx = c.getContext('2d'); ctx.fillStyle = fill; ctx.fillRect(0,0,320,160);
    const raw = Uint8Array.from(atob(c.toDataURL().split(',')[1]), ch => ch.charCodeAt(0));
    const transfer = new DataTransfer();
    transfer.items.add(new File([raw], 'a'.repeat(64)+'.png', {type:'image/png'}));
    input.files = transfer.files; input.dispatchEvent(new Event('change', {bubbles:true}));
  }, color);
}

async function studioV171(ui, width) {
  const {el, page, waitCount} = ui;
  const touch = width !== 1280;
  const activate = locator => touch ? locator.tap() : locator.click();
  const room = studioLayout(ui, width);
  await openTab(ui, 'settings', touch);
  await activate(el('[data-sub=task]'));
  const limit = setting(ui, 'num', 'persona_config.max_companions');
  await equalInput(limit, '3', 'v171-default-limit');
  await limit.fill('6');
  await activate(el('#btn-save-all'));
  await has(el('#toast-wrap'), '1 到 5');
  verify(!(await ui.observations()).changedConfigPaths.length, 'v171-invalid-limit');
  await limit.fill('5');
  await activate(el('#btn-save-all'));
  await waitCount('POST', 'settings/save');
  await el('#save-bar.show').waitFor({state:'hidden'});
  const saved = await ui.observations();
  verify(saved.diskMatchesMemory && saved.changedConfigPaths.join() === 'persona_config/max_companions', 'v171-limit-only');
  await page.reload({waitUntil:'domcontentloaded'});
  await openTab(ui, 'playground', touch);
  await activate(el('[data-mode=persona]'));
  await activate(el('[data-main-p="persona-a"]'));
  for (const letter of 'bcdef') await activate(el(`[data-comp-p="persona-${letter}"]`));
  await has(el('#pg-companion-limit'), '已选 5 / 上限 5 名');
  await el('#pg-prompt').fill('六人海边合照，persona-b 穿蓝裙撑伞');
  await room('v171-cast');
  await activate(el('#pg-dry-run'));
  await waitCount('POST','playground/preview-prompt');
  await has(el('#pg-status-pill'), '提示词已预览');
  const receipt = async selector => {
    const cast = el(`${selector} [data-collage]`);
    await has(cast, '副脑已按角色拆解');
    const rows = await cast.locator('li').allTextContents();
    verify(rows.length === 6 && rows.every((text, i) => text.includes('参考图 1 张') &&
      text.includes(i === 1 ? '指定换装' : '保留常服')), 'v171-roles');
    verify(await el(`${selector} [data-bucket=identity]`).count() === 6, 'v171-all-six-buckets');
    await cast.scrollIntoViewIfNeeded();
    await room('v171-receipt');
  };
  await receipt('#pg-reference-decision');
  const prompt = await el('#pg-final-prompt').textContent();
  verify(prompt.includes('"persona-b": holds the umbrella; outfit: blue dress') &&
    prompt.split('Ignore default clothing').length === 2, 'v171-only-b-changes');
  verify((await ui.observations()).generationRequests === 0, 'v171-dry-run');
  if (process.env.IMAGO_SCREENSHOTS) await page.screenshot({scale:'css', animations:'disabled',
    path:join(process.env.IMAGO_SCREENSHOTS, `${width}-collage.png`)});
  await activate(el('#pg-run-btn'));
  await waitCount('POST','playground/generate');
  await loadedImage(el('#pg-result-img'), 480);
  await openTab(ui, 'tasks', touch);
  await activate(el('[data-task-detail]').first());
  await receipt('#modal-content');
  verify(await el('#task-outbound-prompt').textContent() === prompt, 'v171-outbound');
}

async function studioV162(ui, width, touch, fail = false) {
  const {el, page, waitCount} = ui;
  const activate = locator => touch ? locator.tap() : locator.click();
  const room = studioLayout(ui, width);
  const summary = setting(ui, 'bool', 'task_config.inject_identity_summary');
  const settings = async () => {
    await openTab(ui, 'settings', touch);
    await activate(el('[data-sub=task]'));
    await summary.waitFor({state:'attached'});
  };
  await settings();
  verify(await summary.isChecked(), 'v162-old-default');
  await activate(summary.locator('..'));
  await waitCount('POST', 'settings/save', fail ? 500 : 200);
  await summary.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
  verify(await summary.isChecked() === fail, 'v162-saved-state');
  await room('v162-settings');
  const observed = await ui.observations();
  verify(observed.diskMatchesMemory && !observed.bindingsChanged, 'v162-persisted');
  verify(observed.changedConfigPaths.join() === (fail ? '' : 'task_config/inject_identity_summary'), 'v162-single-key');
  await page.reload({waitUntil:'domcontentloaded'});
  await settings();
  verify(await summary.isChecked() === fail, 'v162-reload');
  if (fail) return;
  await openTab(ui,'playground',touch);
  await activate(el('[data-mode=persona]'));
  await activate(el('[data-main-p="persona-a"]'));
  await has(el('#pg-identity-status'), '外观摘要已关闭');
  await el('#pg-prompt').fill('只借前一张的裙子和后一张的光线');
  await uploadSolid(el, '#pg-file-input', '#8395a0');
  await el('#pg-i2i-thumbs img').first().waitFor();
  await uploadSolid(el, '#pg-file-input', '#aa803d');
  await el('#pg-i2i-thumbs img').nth(1).waitFor();
  await activate(el('#pg-dry-run'));
  await waitCount('POST','playground/preview-prompt');
  await has(el('#pg-status-pill'), '提示词已预览');
  const receipt = async selector => {
    const rows = el(`${selector} [data-bucket=external]`);
    await has(rows.nth(0), 'Use the dress only');
    await has(rows.nth(1), 'Take only the light');
    verify((await rows.locator('b').allTextContents()).join() === '图 1,图 2', 'v162-uses-order');
    verify(await rows.locator('wearer').count() === 0 && (await rows.first().innerText()).includes('<wearer>'), 'v162-escaped');
    verify(await el(`${selector} [data-bucket=identity] b`).innerText() === '图 3', 'v162-identity-position');
  };
  await receipt('#pg-reference-decision');
  const prompt = await el('#pg-final-prompt').textContent();
  verify(prompt.startsWith('Sunset walk') && !/stable|persona-a-summary|external_uses/.test(prompt), 'v162-identity-off');
  verify((await ui.observations()).generationRequests === 0, 'v162-dry-run');
  await room('v162-preview');
  await activate(el('#pg-run-btn'));
  await waitCount('POST','playground/generate');
  await loadedImage(el('#pg-result-img'), 480);
  await receipt('#pg-reference-decision');
  await openTab(ui, 'tasks', touch);
  await activate(el('[data-task-detail]').first());
  await receipt('#modal-content');
  verify(await el('#task-outbound-prompt').textContent() === prompt, 'v162-outbound');
  await room('v162-receipt');
}

async function studioV161(ui, width, touch) {
  const { el, page, waitCount } = ui;
  const activate = locator => touch ? locator.tap() : locator.click();
  const room = async label => {
    await studioLayout(ui, width)(label);
    const issue = await el('body').evaluate(() => {
      const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
      const root = document.querySelector('#modal-backdrop.open #modal-box') || document.querySelector('.view.active');
      const buttons = [...root.querySelectorAll('button, .switch, .ref-select-btn')].filter(visible);
      for (const [index, node] of buttons.entries()) {
        const a = node.getBoundingClientRect();
        if (a.left < -1 || a.right > innerWidth + 1 || node.scrollWidth > node.clientWidth + 1) return `overflow-${node.id}-${node.className}-${a.left}-${a.right}-${node.scrollWidth}-${node.clientWidth}`;
        for (const other of buttons.slice(index+1)) {
          const b = other.getBoundingClientRect();
          if (Math.min(a.right,b.right) - Math.max(a.left,b.left) > 1 &&
              Math.min(a.bottom,b.bottom) - Math.max(a.top,b.top) > 1) return `overlap-${node.className}-${other.className}`;
        }
      }
      return '';
    });
    verify(!issue, `${label}-controls-${issue}`);
  };
  await waitCount('GET','playground/presets');
  if (touch) {
    const menu = await el('#menu-btn').boundingBox();
    verify(menu.x > width-75 && menu.y < 32 && menu.height >= 44, 'v161-top-right-menu');
    await activate(el('#menu-btn'));
    await tab(ui, 'playground').waitFor();
    await activate(tab(ui, 'playground'));
    await el('#sidebar').waitFor({state:'hidden'});
  }
  await room('v161-light');
  await activate(el('#theme-toggle'));
  await el('html[data-theme=dark]').waitFor();
  await activate(el('#pg-preset-save'));
  await el('#modal-input').fill('海边落日 <safe-text>'+'x'.repeat(60));
  await activate(el('#modal-confirm'));
  await has(el('#modal-error'), '提示词或添加场景图');
  await el('#preset-prompt').fill('海边暖光');
  await uploadSolid(el, '#preset-file', '#ba7966');
  await loadedImage(el('#preset-preview'), 320);
  verify(!await el('#preset-candidate').isChecked(), 'v161-scene-default-private');
  await activate(el('#preset-candidate').locator('..'));
  await room('v161-editor');
  await activate(el('#modal-confirm'));
  await waitCount('POST','playground/presets/save');
  await waitCount('GET','playground/presets/thumbnail');
  await loadedImage(el('.scene-tile img'), 280);
  verify(await el('safe-text').count() === 0, 'v161-escaped-name');
  await room('v161-management');
  await activate(el('#pg-preset-tag'));
  await waitCount('POST','playground/presets/auto-tag');
  await has(el('#pg-scene-info .ref-tags'), '海边');
  verify(await el('#pg-preset-tag').isHidden(), 'v161-never-overwrite');
  await page.reload({waitUntil:'domcontentloaded'});
  await activate(el('.scene-tile'));
  await equalInput(el('#pg-prompt'), '海边暖光', 'v161-tile-load');
  await has(el('#pg-scene-active'), '海边落日');
  if (await el('#pg-use-opt').isChecked()) await activate(el('#pg-use-opt').locator('..'));
  const preview = async (n, roles) => {
    await activate(el('#pg-dry-run'));
    await waitCount('POST','playground/preview-prompt',200,n);
    await has(el('#pg-status-pill'), '提示词已预览');
    const actual = await el('#pg-reference-decision [data-bucket]').evaluateAll(items => items.map(i=>i.dataset.bucket));
    verify(actual.join(',')===roles, `v161-roles-${n}`);
  };
  await preview(1, 'scene');
  await has(el('[data-decision=scene]'), '手动场景');
  await activate(el('#pg-scene-release'));
  await el('#pg-prompt').fill('婚纱');
  await preview(2, 'scene');
  await has(el('[data-decision=scene]'), '决策场景');
  await activate(el('[data-mode=persona]'));
  await activate(el('[data-main-p="persona-a"]'));
  await preview(3, 'identity,outfit,scene');
  await uploadSolid(el, '#pg-file-input', '#8395a0');
  await el('#pg-i2i-thumbs img').waitFor();
  verify(!(await el('#pg-i2i-thumbs').textContent()).includes('a'.repeat(24)), 'v161-short-hash');
  await preview(4, 'external,identity');
  await has(el('#pg-reference-decision'), '跳过决策');
  await activate(el('#pg-preset-apply'));
  await equalInput(el('#pg-prompt'), '婚纱', 'v161-image-only-keeps-input');
  await preview(5, 'external,identity,scene');
  await activate(el('#pg-scene-release'));
  await openTab(ui,'settings',touch);
  await activate(el('[data-sub=reference]'));
  const skip = setting(ui,'bool','reference_decision_config.skip_with_external');
  verify(await skip.isChecked(), 'v161-old-config');
  await activate(skip.locator('..'));
  await waitCount('POST','settings/save');
  await skip.and(el('[aria-busy="false"]')).waitFor({state:'attached'});
  verify(!await skip.isChecked(), 'v161-allow-opt-in');
  verify(await el('#toast-wrap .toast:visible').count() <= 1, 'v161-notice-stack');
  await room('v161-decision-settings');
  await openTab(ui,'playground',touch);
  await preview(6, 'external,identity,outfit,scene');
  const relation = await el('#pg-prompt-layers [data-layer=reference_relation] span').last().textContent();
  verify(relation.includes('Ignore default clothing') && relation.includes('Image(s) 4 (1): scene only'), 'v161-relation');
  await room('v161-preview');
  await activate(el('#pg-run-btn'));
  await waitCount('POST','playground/generate');
  await loadedImage(el('#pg-result-img'), 480);
  await openTab(ui,'tasks',touch);
  await activate(el('[data-task-detail]').first());
  await has(el('#modal-content .assignment pre'), relation);
  verify(await el('#modal-content [data-bucket]').count()===4 && await el('[data-task-reference]').count()===4, 'v161-gallery-roles');
  await has(el('[data-task-reference]').last(), '场景参考 4');
  await room('v161-receipt');
  await activate(el('#modal-confirm'));
  await has(el('#pg-restore-notice'), '场景未自动复用');
  verify(await el('#pg-i2i-thumbs img').count()===1, 'v161-no-scene-as-upload');
  await openTab(ui, 'personas',touch);
  await el('#gallery .ref-card').nth(1).waitFor();
  await room('v161-gallery');
  verify(!/[a-f0-9]{32}/i.test(await el('#gallery').innerText()), 'v161-gallery-hashes');
}

const desktop = {viewport: {width: 1280, height: 900}};
const android = width => ({
  viewport: {width, height: 873}, deviceScaleFactor: 2.75, isMobile: true, hasTouch: true,
  userAgent: 'Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 Chrome/130.0.0.0 Mobile Safari/537.36',
});

const v170 = (width, rollback) => studioV170({verify, openTab, has, studioLayout, desktop, android, configObservation, prefix: API_PATH}, width, rollback);
const v180 = width => ['v180', width === 1280 ? desktop : android(width), ui => studioV180(ui, width, {
  verify, openTab, has, studioLayout, configObservation, loadedImage, equalInput, prefix: API_PATH,
})];
const cases = {
  'v180-desktop': v180(1280),
  'v180-touch-360': v180(360),
  'v180-touch-393': v180(393),
  'v171-desktop': ['v171', desktop, ui => studioV171(ui, 1280)],
  ...Object.fromEntries([360,393].map(width=>[`v171-touch-${width}`, ['v171',android(width),ui=>studioV171(ui,width)]])),
  'v170-desktop': v170(1280),
  'v170-rollback': v170(1280, true),
  ...Object.fromEntries([360,393].map(width=>[`v170-touch-${width}`, v170(width)])),
  'providers-get': ['normal', {}, providersGet],
  'providers-empty': ['empty', {}, providersEmpty],
  'providers-error': ['error', {}, providersError],
  'providers-get-business-rejected': [
    'normal', {}, ui => providersInvalidGet(ui, businessRejection), syntheticProviderReply('GET', 'providers', false),
  ],
  'providers-get-missing-success': [
    'normal', {}, ui => providersInvalidGet(ui, invalidResponseMessage), syntheticProviderReply('GET', 'providers', true),
  ],
  'providers-save-business-rejected': [
    'writes', {}, ui => providersInvalidSave(ui, businessRejection), syntheticProviderReply('POST', 'providers/save', false),
  ],
  'providers-save-missing-success': [
    'writes', {}, ui => providersInvalidSave(ui, invalidResponseMessage), syntheticProviderReply('POST', 'providers/save', true),
  ],
  'providers-writes': ['writes', {}, providersWrite],
  confirmations: ['confirmations', {}, confirmations],
  'personas-and-media': ['media', {}, personasAndMedia],
  'desktop-controls': ['normal', desktop, ui => responsive(ui, false)],
  'android-touch-controls': ['normal', android(393), ui => responsive(ui, true)],
  'providers-probe-desktop': ['probe', desktop, ui => modelProbe(ui, 1280, false)],
  'providers-probe-touch-360': ['probe', android(360), ui => modelProbe(ui, 360, true)],
  'providers-probe-touch-393': ['probe', android(393), ui => modelProbe(ui, 393, true)],
  'providers-probe-auth-failure': ['probe-rejected', desktop, probeFailure],
  'providers-probe-unsupported-and-cross-origin': ['probe', desktop, probeUnsupportedAndChangedOrigin],
  'providers-immediate-toggles-and-drafts': ['toggle', desktop, immediateToggles],
  'providers-toggle-rollback': ['toggle-fail', desktop, toggleRollback],
  'settings-save-and-switch': ['settings', desktop, settingsSave],
  'settings-switch-rollback': ['settings-fail', desktop, settingsRollback],
  'playground-dry-run-and-history': ['normal', desktop, playgroundFlow],
  'studio-v155-desktop': ['v155', desktop, ui => studioV155(ui, 1280, false)],
  'studio-v155-touch-375': ['v155', android(375), ui => studioV155(ui, 375, true)],
  'v160-desktop': ['v160', desktop, ui => studioV160(ui, 1280, false)],
  'v160-touch-375': ['v160', android(375), ui => studioV160(ui, 375, true)],
  'v161-desktop': ['v161', desktop, ui => studioV161(ui, 1280, false)],
  ...Object.fromEntries([360,375,393].map(width=>[`v161-touch-${width}`, ['v161',android(width),ui=>studioV161(ui,width,true)]])),
  'v162-desktop': ['v161', desktop, ui => studioV162(ui,1280,false)],
  'v162-rollback': ['settings-fail', desktop, ui => studioV162(ui,1280,false,true)],
  ...Object.fromEntries([360,393].map(width=>[`v162-touch-${width}`, ['v161',android(width),ui=>studioV162(ui,width,true)]])),
  'persona-race': () => personaRace({fixture, check, verify}),
};

async function run() {
  const requested = process.argv.slice(2);
  if (!sdk || !existsSync(sdk) || !dashboardFrame || !existsSync(dashboardFrame) ||
      requested.some(name => !Object.hasOwn(cases, name))) {
    console.error('FAIL fixture-configuration');
    process.exitCode = 1;
    return;
  }
  for (const name of requested.length ? requested : Object.keys(cases)) {
    try {
      const scenario = cases[name];
      await check('browser-scenario', () => typeof scenario === 'function' ? scenario() : fixture(...scenario));
      console.log(`PASS ${name}`);
    } catch (error) {
      console.error(`FAIL ${name}${error instanceof CheckFailure ? ` ${error.message}` : ''}`);
      if (process.env.IMAGO_BROWSER_DEBUG === '1') {
        console.error((error.cause?.stack || error.stack).split('\n').filter(line => /\bat .*test\/browser\//.test(line)).join('\n'));
      }
      process.exitCode = 1;
    }
  }
}

void run();
