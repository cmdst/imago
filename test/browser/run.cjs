const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { existsSync, readFileSync } = require('node:fs');
const { homedir } = require('node:os');
const { dirname, join } = require('node:path');
const { createInterface } = require('node:readline');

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
    throw new CheckFailure(label);
  }
}

async function fixture(scenario, options, test, respond = () => undefined) {
  const env = {
    PATH: process.env.PATH, LANG: 'C.UTF-8', PYTHONDONTWRITEBYTECODE: '1',
    HOME: process.env.HOME, TMPDIR: process.env.TMPDIR, ASTRBOT_ROOT: process.env.ASTRBOT_ROOT,
  };
  const server = spawn(python, ['-B', join(__dirname, 'loopback.py'), sdk, scenario, dashboardFrame], {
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
      once(lines, 'line'), exit.then(() => []), timeout(10000).then(() => []),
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
      const injected = respond(request.method(), new URL(destination).pathname);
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
  await check('providers-http-200', () => waitCount('GET', 'providers'));
  await check('providers-tab', () => el('[data-tab="providers"]').click());
  await check('providers-populated', () => el('#provider-list').getByText('fixture-node', {exact: true}).waitFor());
  verify((await el('#config-groups').textContent()).includes('参考图压缩'));
  verify(await el('#optimizer-provider option[value="fixture-provider"]').count() === 1);
  verify(await el('#vision-provider option[value="fixture-provider"]').count() === 1);
}

const tab = ({el}, name) => el(`[data-tab="${name}"]`);
const has = (locator, text) => locator.filter({hasText: text}).waitFor({state: 'visible'});
const node = ({el}, id) => el('.provider-node').filter({has: el('.provider-title-line strong').getByText(id, {exact: true})});
const expand = async row => {
  if (!(await row.getAttribute('class')).split(' ').includes('expanded')) await row.locator('[data-expand]').click();
};
const nodeExists = (ui, id) => node(ui, id).waitFor({state: 'visible'});
const nodeAbsent = (ui, id) => node(ui, id).waitFor({state: 'detached'});
const notice = (ui, text) => has(ui.el('#notice'), text);

async function providersEmpty(ui) {
  await tab(ui, 'providers').click();
  await ui.waitCount('GET', 'providers');
  await has(ui.el('#provider-list'), '尚未添加图片生成节点');
  await has(ui.el('#config-groups'), '参考图压缩');
  verify(await ui.el('#add-provider').isEnabled(), 'empty-allows-creation');
  verify(await ui.el('#provider-load-status').isHidden(), 'empty-is-not-error');
}

async function providersError(ui) {
  await tab(ui, 'providers').click();
  await ui.waitCount('GET', 'providers', 500);
  await has(ui.el('#provider-load-status'), '读取节点配置失败，请重试。');
  verify(await ui.el('#add-provider').isDisabled(), 'error-blocks-creation');
  verify(!(await ui.el('#provider-list').textContent()).includes('尚未添加图片生成节点'), 'error-is-not-empty');
  verify(await ui.el('#config-groups [data-group]').count() === 0, 'no-invalid-catalog');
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
  await tab(ui, 'providers').click();
  await ui.waitCount('GET', 'providers');
  await has(ui.el('#provider-load-status'), message);
  verify(await ui.el('#add-provider').isDisabled(), 'invalid-envelope-blocks-creation');
  verify(!(await ui.el('#provider-list').textContent()).includes('尚未添加图片生成节点'), 'invalid-envelope-is-not-empty');
}

async function providersInvalidSave(ui, message) {
  await tab(ui, 'providers').click();
  const existing = node(ui, 'fixture-http');
  await expand(existing);
  const model = existing.locator('[data-field="model"]');
  await model.fill('fixture-draft');
  await ui.el('#save-config').click();
  await ui.waitCount('POST', 'providers/save');
  await notice(ui, message);
  verify(await ui.el('#save-config').isEnabled(), 'invalid-envelope-keeps-dirty');
  verify(await model.inputValue() === 'fixture-draft', 'invalid-envelope-keeps-draft');
}

async function providersWrite(ui) {
  const {el, count, waitCount} = ui;
  await tab(ui, 'providers').click();
  await nodeExists(ui, 'fixture-http');
  const http = node(ui, 'fixture-http');
  await expand(http);
  await http.locator('[data-field="base_url"]').fill('');
  await http.locator('[data-field="api_keys"]').fill('synthetic-fixture-only');
  await el('#save-config').click();
  await waitCount('POST', 'providers/save', 400);
  await notice(ui, '不会发往新域');
  verify(await el('#save-config').isEnabled(), 'save-rejection-keeps-draft');
  verify(await count('POST', 'providers/save') === 0, 'save-rejection-no-success');
  await http.locator('[data-field="base_url"]').fill('https://fixture.invalid/v1');
  await http.locator('[data-field="model"]').fill('fixture-model-updated');
  await el('[data-payload="baidu"] [data-group-field="enable_enhance"]').check();
  await el('#save-config').click();
  await waitCount('POST', 'providers/save');
  await notice(ui, '节点配置已保存');
  await has(el('#provider-warnings'), '未成对齐全');
  await has(el('#provider-warnings'), '凭据绑定已登记');
  verify(await el('#save-config').isDisabled(), 'save-clears-dirty');
  await expand(http);
  verify(await http.locator('[data-field="model"]').inputValue() === 'fixture-model-updated', 'save-returns-snapshot');
  verify(await http.locator('[data-field="api_keys"]').inputValue() === '', 'save-never-refills-credential');

  const renameForm = http.locator('form[data-provider-rename]');
  await renameForm.locator('input[name="new_id"]').fill('fixture-reserved');
  await renameForm.getByRole('button', {name: '仅改名'}).click();
  await waitCount('POST', 'providers/rename', 409);
  await notice(ui, '既有凭据归属冲突或不可核验');
  await nodeExists(ui, 'fixture-http');
  await nodeAbsent(ui, 'fixture-reserved');
  await renameForm.locator('input[name="new_id"]').fill('fixture-renamed');
  await renameForm.getByRole('button', {name: '仅改名'}).click();
  await waitCount('POST', 'providers/rename');
  await nodeExists(ui, 'fixture-renamed');
  await nodeAbsent(ui, 'fixture-http');
  await has(el('#provider-warnings'), '凭据绑定已随节点改名迁移');
  await has(el('#provider-summary'), '当前主节点：「fixture-renamed」');
  verify(await count('POST', 'providers/save') === 1, 'rename-does-not-save-other-fields');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await tab(ui, 'providers').click();
  await nodeExists(ui, 'fixture-renamed');
  const renamed = node(ui, 'fixture-renamed');
  await expand(renamed);
  verify(await renamed.locator('[data-field="model"]').inputValue() === 'fixture-model-updated', 'saved-model-after-reload');
  // A successful rename must migrate the binding so that a later deletion can forget it.
  await confirm(ui, renamed.locator('[data-provider-delete]'), '标记为删除', 'accept', 'POST', 'providers/save');
  await nodeAbsent(ui, 'fixture-renamed');
  await el('#save-config').click();
  await waitCount('POST', 'providers/save');
  await has(el('#provider-warnings'), '凭据绑定已清除：fixture-renamed');
  await has(el('#provider-summary'), '当前主节点：「fixture-node」');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await tab(ui, 'providers').click();
  await nodeAbsent(ui, 'fixture-renamed');
  await has(el('#provider-summary'), '当前主节点：「fixture-node」');
  await el('#add-provider').click();
  const fresh = el('.provider-node').filter({has: el('[data-field="id"]:not([readonly])')});
  await fresh.locator('[data-field="id"]').fill('fixture-renamed');
  await fresh.locator('[data-field="base_url"]').fill('https://fresh.invalid/v1');
  await fresh.locator('[data-field="api_keys"]').fill('synthetic-new-fixture');
  await el('#save-config').click();
  await waitCount('POST', 'providers/save');
  await notice(ui, '节点配置已保存');
  await has(el('#provider-warnings'), '凭据绑定已登记');
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await tab(ui, 'providers').click();
  await nodeExists(ui, 'fixture-renamed');
  await has(el('#provider-summary'), '当前主节点：「fixture-node」');
  const recreated = node(ui, 'fixture-renamed');
  await expand(recreated);
  await recreated.locator('[data-field="base_url"]').fill('https://other.invalid/v1');
  const priorSaves = await count('POST', 'providers/save', 0);
  await el('#save-config').click();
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
const groupField = (ui, group, field) => ui.el(`[data-payload="${group}"] [data-group-field="${field}"]`);
const probeStatus = (row, state) => row.locator(`[data-probe-status][data-state="${state}"]`);
const providerSave = ui => ui.el('[data-provider-save]');
const equalInput = async (input, expected, label) => verify(await input.inputValue() === expected, label);
const saveButtonSettled = ui => ui.el('[data-provider-save]:disabled').waitFor();

async function openProviders(ui, id, touch = false) {
  const activate = locator => touch ? locator.tap() : locator.click();
  await activate(tab(ui, 'providers'));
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
  verify(await row.locator('[data-probe-model]').count() === 0, 'probe-filter-no-match');
  await filter.fill('AURORA');
  verify(await row.locator('[data-probe-model]').count() === 2, 'probe-search-filters-case-insensitively');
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
    document.querySelector('#config-groups').compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING,
  )), 'bottom-save-follows-config-groups');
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

async function toggle(ui, control, value, requestIndex, paths) {
  const focus = await control.elementHandle();
  try {
    verify(await control.isChecked() !== value, 'switch-changes-actual-value');
    await control.click();
    await ui.waitCount('POST', 'providers/toggle', 200, requestIndex);
    await notice(ui, '开关已保存');
    await control.locator(':scope[aria-busy="false"]').waitFor();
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
  const compressSize = groupField(ui, 'reference_compress', 'max_edge');
  const debug = groupField(ui, 'task', 'debug_mode');
  const paths = [];
  // Unrelated unsaved controls must not hitchhike on any of the immediate writes.
  await model.fill('draft-http-model');
  await compressSize.fill('2048');
  await configObservation(ui, [], 0, 'draft-fields');
  await toggle(ui, providerField(native, 'enabled'), false, 1, paths.concat('providers/0/enabled'));
  paths.push('providers/0/enabled');
  await toggle(ui, providerField(native, 'stream'), true, 2, paths.concat('providers/0/stream'));
  paths.push('providers/0/stream');
  await toggle(ui, providerField(http, 'enable_proxy'), true, 3, paths.concat('providers/1/enable_proxy'));
  paths.push('providers/1/enable_proxy');
  await toggle(ui, groupField(ui, 'reference_compress', 'enable'), false, 4, paths.concat('reference_compress_config/enable'));
  paths.push('reference_compress_config/enable');
  await toggle(ui, debug, true, 5, paths.concat('task_config/debug_mode'));
  await equalInput(model, 'draft-http-model', 'provider-draft-survives-toggles');
  await equalInput(compressSize, '2048', 'config-group-draft-survives-toggles');
  verify(await providerSave(ui).isEnabled(), 'toggle-does-not-clear-form-dirty');

  await ui.page.reload({waitUntil: 'domcontentloaded'});
  const reloaded = await openProviders(ui, 'fixture-node');
  await expand(http);
  verify(!(await providerField(reloaded, 'enabled').isChecked()) && await providerField(reloaded, 'stream').isChecked() &&
    await providerField(http, 'enable_proxy').isChecked() && await debug.isChecked() &&
    !(await groupField(ui, 'reference_compress', 'enable').isChecked()), 'five-switch-states-survive-reload');
  await equalInput(model, 'saved-http-model', 'provider-draft-never-persisted');
  await equalInput(compressSize, '1536', 'group-draft-never-persisted');
  verify(await providerSave(ui).isDisabled(), 'no-dirty-form-on-reload');

  await ui.el('#add-provider').click();
  const fresh = ui.el('.provider-node').filter({has: ui.el('[data-field="id"]:not([readonly])')});
  await providerField(fresh, 'id').fill('fixture-local-draft');
  const enabled = providerField(fresh, 'enabled');
  await enabled.setChecked(!(await enabled.isChecked()));
  const proxy = providerField(fresh, 'enable_proxy');
  await proxy.setChecked(!(await proxy.isChecked()));
  verify(await ui.count('POST', 'providers/toggle', 0) === 0 && await ui.count('POST', 'providers/save', 0) === 0,
    'new-node-switches-are-draft-only');
  await configObservation(ui, paths.concat('task_config/debug_mode'), 5, 'new-node-no-backend-write');
}

async function toggleRollback(ui) {
  const row = await openProviders(ui, 'fixture-http');
  const model = providerField(row, 'model');
  const proxy = providerField(row, 'enable_proxy');
  await model.fill('draft-after-failure');
  verify(!(await proxy.isChecked()), 'rollback-starts-off');
  await proxy.click();
  await ui.waitCount('POST', 'providers/toggle', 500);
  await notice(ui, '已恢复原状态');
  await proxy.locator(':scope[aria-busy="false"]').waitFor();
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
  const dialog = ui.el('#confirm-dialog');
  await button.click();
  await has(dialog, text);
  verify(await dialog.evaluate(element => element.matches(':modal')), 'real-in-document-modal');
  verify(await ui.count(method, endpoint, 0) === before, 'no-request-before-confirmation');
  await dialog.locator(`#confirm-${choice}`).click();
  await dialog.waitFor({state: 'hidden'});
}

async function confirmations(ui) {
  const {el, count, waitCount} = ui;
  await tab(ui, 'providers').click();
  await nodeExists(ui, 'fixture-node');
  const existing = node(ui, 'fixture-node');
  await expand(existing);
  const clear = existing.locator('[data-field="clear_api_keys"]');
  await clear.check();
  await confirm(ui, el('#save-config'), '休眠的 HTTP API Key', 'cancel', 'POST', 'providers/save');
  await notice(ui, '已取消清空密钥');
  verify(!(await clear.isChecked()), 'cancel-resets-clear-flag');
  verify(await count('POST', 'providers/save', 0) === 0, 'cancel-clear-no-write');
  await clear.check();
  await confirm(ui, el('#save-config'), '休眠的 HTTP API Key', 'accept', 'POST', 'providers/save');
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
  await el('#save-config').click();
  await waitCount('POST', 'providers/save', 200, 2);
  await notice(ui, '节点配置已保存');

  await tab(ui, 'quotas').click();
  await waitCount('GET', 'quotas');
  const quotaDelete = el('#quota-list').getByRole('button', {name: '删除 fixture-user'});
  await confirm(ui, quotaDelete, '额度记录标记为删除', 'cancel', 'POST', 'quotas/save');
  await quotaDelete.waitFor();
  await confirm(ui, quotaDelete, '额度记录标记为删除', 'accept', 'POST', 'quotas/save');
  await quotaDelete.waitFor({state: 'detached'});
  verify(await count('POST', 'quotas/save', 0) === 0, 'quota-delete-staged');
  await el('#save-quotas').click();
  await waitCount('POST', 'quotas/save');
  await has(el('#quota-count'), '0 条记录');
  await el('#save-quotas').locator(':scope:disabled').waitFor({state: 'attached'});
  await ui.page.reload({waitUntil: 'domcontentloaded'});
  await tab(ui, 'quotas').click();
  await has(el('#quota-list'), '暂无额度记录');
  await tab(ui, 'providers').click();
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
  await has(el('.persona-list h2'), '人设与本地角色');
  await has(el('#persona-title'), 'fixture-astrbot');
  verify(await el('#delete-persona').isHidden(), 'astrbot-persona-not-deletable');
  await el('#local-persona-name').fill('fixture-local');
  await el('#create-persona').getByRole('button', {name: '创建本地角色'}).click();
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
  await el('#close-lightbox').click();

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

  await el('#gallery [data-delete]').click();
  await waitCount('POST', 'delete');
  await has(el('#gallery'), '尚无参考图');
  await confirm(ui, el('#delete-persona'), '删除本地角色', 'cancel', 'POST', 'personas/delete');
  await has(el('#persona-title'), 'fixture-local');
  verify(await count('POST', 'personas/delete', 0) === 0, 'cancel-persona-no-write');
  await confirm(ui, el('#delete-persona'), '删除本地角色', 'accept', 'POST', 'personas/delete');
  await waitCount('POST', 'personas/delete');
  await has(el('#persona-title'), 'fixture-astrbot');
  verify(await el('#persona-select option[value="fixture-local"]').count() === 0, 'deleted-persona-leaves-sidebar');

  await tab(ui, 'tasks').click();
  await waitCount('GET', 'tasks');
  await has(el('#task-status'), '共 1 条任务');
  await has(el('#task-list'), '成功');
  await loadedImage(el('#task-list img'), 360);
  await waitCount('GET', 'task-image');
  await el('#task-list [data-task-preview]').click();
  await loadedImage(el('#lightbox-image'), 480);
  await waitCount('GET', 'task-image', 200, 2);
  await el('#close-lightbox').click();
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

async function responsive(ui, touch) {
  const {el} = ui;
  verify(await el('.shell').evaluate((element, expected) => (
    (navigator.maxTouchPoints > 0) === expected &&
    (innerWidth <= 430) === expected &&
    document.documentElement.scrollWidth <= innerWidth
  ), touch), 'viewport-touch-and-no-overflow');
  await has(el('.persona-list h2'), '人设与本地角色');
  verify(await el('.persona-list').getByLabel('搜索 Persona').isVisible(), 'sidebar-search');
  verify(await el('.persona-list').getByLabel('本地角色名称').isVisible(), 'sidebar-create');
  const activate = locator => touch ? locator.tap() : locator.click();
  await activate(tab(ui, 'providers'));
  await nodeExists(ui, 'fixture-node');
  const row = node(ui, 'fixture-node');
  await activate(row.locator('[data-expand]'));
  await changeFocused(row.locator('[data-field="astrbot_provider_id"]'), 'fixture-aux', touch);
  await changeFocused(row.locator('[data-field="api_type"]'), 'openai_image', touch);
  await row.locator('[data-field="base_url"]').waitFor();
  await changeFocused(row.locator('[data-field="api_type"]'), 'astrbot_native', touch);
  await row.locator('[data-field="astrbot_provider_id"]').waitFor();
  await changeFocused(el('[data-fallback-vision]'), 'fixture-provider', touch);
  await activate(tab(ui, 'personas'));
  verify(await el('#vision-provider').inputValue() === 'fixture-provider', 'vision-selects-stay-linked');
  await changeFocused(el('#vision-provider'), 'fixture-aux', touch);
  await activate(tab(ui, 'providers'));
  verify(await el('[data-fallback-vision]').inputValue() === 'fixture-aux', 'vision-reverse-sync');
}

const desktop = {viewport: {width: 1280, height: 900}};
const android = width => ({
  viewport: {width, height: 873}, deviceScaleFactor: 2.75, isMobile: true, hasTouch: true,
  userAgent: 'Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 Chrome/130.0.0.0 Mobile Safari/537.36',
});

const cases = {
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
      await check('browser-scenario', () => fixture(...cases[name]));
      console.log(`PASS ${name}`);
    } catch (error) {
      console.error(`FAIL ${name}${error instanceof CheckFailure ? ` ${error.message}` : ''}`);
      process.exitCode = 1;
    }
  }
}

void run();
