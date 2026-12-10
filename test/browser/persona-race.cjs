'use strict';

// Withhold actual requests, then let them reach the real PageAPI. The two
// personas deliberately share a filename; only A also has a distinct file.
function requestGate(predicate) {
  let entered, release;
  const seen = new Promise(resolve => { entered = resolve; });
  const pending = new Promise(resolve => { release = resolve; });
  return {
    seen,
    release,
    wait: async (method, endpoint, query) => {
      if (!predicate(method, endpoint, query)) return;
      entered();
      await pending;
    },
  };
}

async function personaRace({ fixture, check, verify }) {
  const a = 'persona-a';
  const b = 'persona-b';
  const shared = 'shared.png';
  const prefix = '/api/v1/plugins/extensions/imago_fusion/';
  const writes = [];
  const uploads = [];
  const originalPreviews = [];
  const detail = requestGate((method, endpoint, query) =>
    method === 'GET' && endpoint === 'detail' && query.get('persona_id') === b);
  const thumb = requestGate((method, endpoint, query) =>
    method === 'GET' && endpoint === 'preview' && query.get('persona_id') === b &&
    query.get('filename') === shared && query.get('size') === 'thumb');
  let deferA = false;
  const lateDetail = requestGate((method, endpoint, query) =>
    deferA && method === 'GET' && endpoint === 'detail' && query.get('persona_id') === a);

  function see(gate) {
    let timeout;
    return Promise.race([
      gate.seen,
      new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error('request gate not reached')), 4000); }),
    ]).finally(() => clearTimeout(timeout));
  }

  const respond = async (method, path, request) => {
    if (!path.startsWith(prefix)) return;
    const endpoint = path.slice(prefix.length);
    const query = new URL(request.url()).searchParams;
    if (method === 'POST' && ['delete', 'summary', 'rebuild'].includes(endpoint)) {
      writes.push({ endpoint, body: request.postDataJSON() });
    }
    if (method === 'POST' && endpoint === 'upload') {
      const { persona_id, images } = request.postDataJSON();
      uploads.push({ persona_id, count: images.length });
    }
    if (method === 'GET' && endpoint === 'preview' && query.get('size') === 'original') {
      originalPreviews.push(query.get('persona_id'));
    }
    await detail.wait(method, endpoint, query);
    await thumb.wait(method, endpoint, query);
    await lateDetail.wait(method, endpoint, query);
  };

  await fixture('persona-race', { viewport: { width: 1440, height: 900 } }, async ({ el, waitCount }) => {
    const card = id => el(`#persona-cards [data-pid="${id}"]`);
    const aOnly = el('#gallery [data-delete="a-only.png"]');
    const checkbox = el(`#gallery [data-reference="${shared}"]`);
    const remove = el(`#gallery [data-delete="${shared}"]`);
    const preview = el(`#gallery [data-preview-reference="${shared}"]`);
    const title = id => el('#persona-title').filter({ hasText: id }).waitFor();
    const summary = el('#persona-summary');
    const toast = (text, action) => el('#toast-wrap .toast')
      .filter({ hasText: `${text}，本次${action}已取消` }).waitFor();
    try {
      await check('persona-a-ready', async () => {
        await el('[data-view="personas"]').click();
        await title(a);
        await aOnly.waitFor();
        await checkbox.check();
        verify(await summary.inputValue() === 'persona-a-summary', 'persona-a-initial-summary');
      });

      await check('persona-b-detail-pending', async () => {
        await card(b).click();
        await see(detail);
        await title(a);
        await summary.fill('fixture-stale-a-draft');
        await el('#save-summary').click();
        await toast('正在读取 Persona 详情', '保存外观摘要');
        await remove.click();
        await toast('正在读取 Persona 详情', '移除参考图');
        verify(writes.length === 0, 'pending-detail-dispatched-no-write');
      });

      await check('persona-b-gallery-pending', async () => {
        detail.release();
        await see(thumb);
        await title(b);
        verify(await summary.inputValue() === 'persona-b-summary', 'new-detail-landed-before-gallery');
        verify(await aOnly.isVisible(), 'old-gallery-still-rendered');
        verify(await checkbox.isChecked(), 'old-gallery-selection-still-rendered');

        await remove.click();
        await toast('图库还在刷新', '移除参考图');
        await checkbox.click();
        await toast('图库还在刷新', '选择参考图');
        verify(await checkbox.isChecked(), 'old-gallery-selection-restored');
        await el('#rebuild').click();
        await toast('图库还在刷新', '重建外观摘要');
        await preview.click();
        await toast('图库还在刷新', '查看参考图');
        verify(writes.length === 0, 'pending-gallery-dispatched-no-write');
        verify(originalPreviews.length === 0, 'pending-gallery-requested-no-original');
        verify(await el('#modal-backdrop.open').count() === 0, 'stale-remove-opened-no-modal');
      });

      await check('persona-b-gallery-rebuild-resumes', async () => {
        thumb.release();
        await aOnly.waitFor({ state: 'detached' });
        await checkbox.waitFor();
        verify(!(await checkbox.isChecked()), 'same-filename-not-selected-in-b');
        await checkbox.check();
        await el('#rebuild').click();
        await waitCount('POST', 'rebuild');
        await el('#summary-mode').filter({ hasText: '自动摘要' }).waitFor();
        verify(await summary.inputValue() === 'fixture-automatic-summary', 'persona-b-applied-rebuild');
        verify(writes.length === 1 && writes[0].endpoint === 'rebuild' && writes[0].body.persona_id === b &&
          JSON.stringify(writes[0].body.reference_names) === JSON.stringify([shared]), 'persona-b-only-rebuilt-own-selection');
      });

      await check('persona-b-removal-does-not-touch-persona-a', async () => {
        await remove.click();
        await el('#modal-desc').filter({ hasText: `移除「${b}」的参考图「${shared}」？` }).waitFor();
        await el('#modal-confirm').click();
        await waitCount('POST', 'delete');
        await remove.waitFor({ state: 'detached' });
        verify(writes.length === 2 && writes[1].endpoint === 'delete' && writes[1].body.persona_id === b &&
          writes[1].body.filename === shared, 'persona-b-only-removed-own-shared-file');

        await card(a).click();
        await title(a);
        await aOnly.waitFor();
        await remove.waitFor();
        verify(await summary.inputValue() === 'persona-a-summary', 'persona-a-summary-not-overwritten');
      });

      await check('persona-upload-binds-at-click', async () => {
        const files = el('#reference-files');
        // Stall only this browser read; the real FileReader still produces the upload bytes.
        await files.evaluate(() => {
          const read = FileReader.prototype.readAsDataURL;
          FileReader.prototype.readAsDataURL = function (file) {
            FileReader.prototype.readAsDataURL = read;
            window.releaseFixtureImageRead = () => read.call(this, file);
            document.documentElement.dataset.fixtureReading = 'yes';
          };
        });
        const buffer = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP4z8DAAMJgAgAZ9AL+q0FWvAAAAABJRU5ErkJggg==', 'base64');
        await files.setInputFiles({ name: 'fixture-upload.png', mimeType: 'image/png', buffer });
        await el('#upload').click();
        await el('html[data-fixture-reading="yes"]').waitFor();
        await card(b).click();
        await title(b);
        await aOnly.waitFor({ state: 'detached' });
        await files.setInputFiles({ name: 'fixture-b-draft.png', mimeType: 'image/png', buffer });
        await files.evaluate(() => window.releaseFixtureImageRead());
        await waitCount('POST', 'upload');
        await el('#toast-wrap .toast').filter({ hasText: `已绑定 Persona：${a}` }).waitFor();
        verify(uploads.length === 1 && uploads[0].persona_id === a && uploads[0].count === 1,
          'pending-upload-posted-only-to-persona-a');
        verify(await files.evaluate(input => input.files[0]?.name) === 'fixture-b-draft.png',
          'old-upload-kept-new-file-selection');
        verify(await el('#gallery .ref-card').count() === 0, 'old-upload-kept-persona-b-gallery');
        await card(a).click();
        await title(a);
        // A now owns its original two references plus the newly uploaded image.
        await el('#p-ref-count').filter({ hasText: '3 张' }).waitFor();
      });

      await check('persona-late-detail-cannot-replace-current-persona', async () => {
        // Wait for the stale response to reach the iframe, not just HTTP. The
        // current SDK handles it before the observer sees the bridge message.
        await el('html').evaluate((root, stalePersona) => {
          function markStaleResponse(event) {
            if (event.source !== window.parent || event.data?.kind !== 'response' ||
                event.data.data?.persona_id !== stalePersona) return;
            root.dataset.fixtureStaleDetail = 'received';
            window.removeEventListener('message', markStaleResponse);
          }
          window.addEventListener('message', markStaleResponse);
        }, a);
        deferA = true;
        await card(a).click();
        await see(lateDetail);
        await card(b).click();
        await title(b);
        await aOnly.waitFor({ state: 'detached' });
        lateDetail.release();
        await el('html[data-fixture-stale-detail="received"]').waitFor();
        verify(await el('#persona-title').textContent() === b, 'late-detail-kept-persona-b-title');
        verify(await summary.inputValue() === 'fixture-automatic-summary', 'late-detail-kept-persona-b-summary');
        verify(await el('#gallery .ref-card').count() === 0, 'late-detail-kept-persona-b-gallery');
      });
    } finally {
      detail.release();
      thumb.release();
      lateDetail.release();
    }
  }, respond);
}

module.exports = { personaRace };
