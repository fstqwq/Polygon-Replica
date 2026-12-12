import assert from 'node:assert/strict';
import test from 'node:test';
import { browserFixture } from './browser_fixture.mjs';

async function fixture() {
  const { document, body, add, window, requests, timers, flush, load } = browserFixture();
  const background = add(body, 'main');
  const alreadyInert = add(body, 'aside'); alreadyInert.inert = true;
  const table = add(background, 'table', '', 'verification-detail-table', { runDetailsFragment: '/details', verificationId: 'ver-123' });
  const nested = add(body, 'section');
  const sibling = add(nested, 'p');
  const overlay = add(nested, 'div', 'run-test-detail-popup', 'ui-popup-overlay', { popupOverlay: '1' }); overlay.hidden = true;
  const close = add(overlay, 'button', '', '', { popupClose: '1' });
  const title = add(overlay, 'h2', 'run-test-detail-popup-title');
  const content = add(overlay, 'div', 'run-test-detail-popup-content');
  const last = add(overlay, 'button');
  const second = add(body, 'div', 'second-popup', 'ui-popup-overlay', { popupOverlay: '1' }); second.hidden = true;
  add(second, 'button', '', '', { popupClose: '1' });
  const confirm = add(body, 'div', 'ui-confirm-overlay'); confirm.hidden = true;
  add(confirm, 'p', 'ui-confirm-message');
  const cancel = add(confirm, 'button', '', 'ui-confirm-cancel');
  add(confirm, 'button', '', 'ui-confirm-ok');
  await load(['core.js', 'run.js']);
  const testRows = new Map();
  const opener = (name, program = 'solution-0', target = overlay.id) => {
    if (!testRows.has(name)) {
      testRows.set(name, add(table, 'tr', '', '', { testName: name, testSourceKind: 'manual', testCommand: '' }));
    }
    return add(testRows.get(name), 'button', '', '', { popupOpen: target, programId: program });
  };
  const finish = async (index, html, ok = true) => { requests[index].resolve({ ok, text: async () => html }); await flush(); };
  const focus = () => { while (timers.length) timers.shift()(); };
  const key = (value, shiftKey = false) => document.dispatchEvent({ type: 'keydown', key: value, shiftKey });
  return { document, window, body, table, background, alreadyInert, sibling, overlay, second, close, last, content, title, cancel, confirm, opener, requests, finish, flush, focus, key };
}

test('dynamic openers coalesce only pending fetches; reopening obtains late diagnostics', async () => {
  const f = await fixture();
  const a = f.opener('001.in');
  a.click(); f.focus(); f.last.focus(); a.click(); f.focus();
  assert.equal(f.requests.length, 1);
  assert.equal(f.document.activeElement, f.last);
  assert.equal(f.background.inert, true);
  await f.finish(0, 'first');
  f.close.click(); a.click();
  assert.equal(f.requests.length, 2);
  await f.finish(1, 'late diagnostics');
  assert.equal(f.content.innerHTML, 'late diagnostics');
});

test('closing aborts and clears; a late response cannot repopulate a closed dialog', async () => {
  const f = await fixture(); f.opener('001.in').click();
  f.close.click();
  assert.equal(f.requests[0].signal.aborted, true);
  assert.equal(f.content.textContent, '');
  assert.equal(f.title.textContent, '');
  await f.finish(0, 'stale');
  assert.equal(f.content.innerHTML, '');
});

test('A to B to A uses request identity even when abort is ignored', async () => {
  const f = await fixture(); const a = f.opener('001.in'); const b = f.opener('002.in');
  a.click(); b.click();
  assert.equal(f.requests[0].signal.aborted, true);
  await f.finish(0, 'old A');
  assert.equal(f.content.textContent, 'Loading details...');
  a.click();
  assert.equal(f.requests[1].signal.aborted, true);
  await f.finish(2, 'new A'); await f.finish(1, 'old B');
  assert.equal(f.content.innerHTML, 'new A');
  // A separate race leaves the first A unresolved until the second A finishes.
  a.click(); b.click(); a.click();
  await f.finish(5, 'newest A'); await f.finish(3, 'older A');
  assert.equal(f.content.innerHTML, 'newest A');
});

test('HTTP errors can retry and whole-test/program keys remain distinct', async () => {
  const f = await fixture(); const all = f.opener('001.in', ''); const one = f.opener('001.in');
  all.click(); one.click();
  assert.equal(f.requests.length, 2);
  assert.equal(new URL(f.requests[0].url, 'https://test').searchParams.has('program_id'), false);
  assert.equal(new URL(f.requests[1].url, 'https://test').searchParams.get('program_id'), 'solution-0');
  await f.finish(1, '', false);
  one.click(); assert.equal(f.requests.length, 3);
  await f.finish(2, 'recovered'); assert.equal(f.content.innerHTML, 'recovered');
  f.requests[0].reject(new Error('late failure')); await f.flush();
  assert.equal(f.content.innerHTML, 'recovered');
});

test('nested DOM focus trap, Escape, inert restoration and single-modal switching', async () => {
  const f = await fixture(); const a = f.opener('001.in'); a.click(); f.focus();
  assert.equal(f.document.activeElement, f.close);
  assert.equal(f.sibling.inert, true); assert.equal(f.background.inert, true);
  f.key('Tab', true); assert.equal(f.document.activeElement, f.last);
  f.key('Tab'); assert.equal(f.document.activeElement, f.close);
  const confirmation = f.window.PolygonUI.showConfirmDialog('continue?', a);
  f.focus();
  assert.equal(f.overlay.hidden, true); assert.equal(f.requests[0].signal.aborted, true);
  assert.equal(f.document.activeElement, f.cancel);
  assert.equal(f.body.classList.contains('confirm-open'), true);
  f.opener('001.in', '', 'second-popup').click(); f.focus();
  assert.equal(await confirmation, false);
  assert.equal(f.confirm.hidden, true); assert.equal(f.second.hidden, false);
  assert.equal(f.body.classList.contains('popup-open'), true);
  f.key('Escape');
  assert.equal(f.second.hidden, true); assert.equal(f.background.inert, false);
  assert.equal(f.sibling.inert, false); assert.equal(f.alreadyInert.inert, true);
  a.click(); f.key('Escape'); f.focus();
  assert.equal(f.document.activeElement, a);
  assert.equal(f.overlay.hidden, true);
});
