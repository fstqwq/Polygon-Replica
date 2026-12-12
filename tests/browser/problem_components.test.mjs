import assert from 'node:assert/strict';
import test from 'node:test';
import { browserFixture } from './browser_fixture.mjs';

class FormData extends Map {
  constructor(form) {
    super(form.children.filter(field => field.name).map(field => [field.name, field.value]));
  }
}

async function sourceEditor(solution) {
  const { document, body, add, window, requests, flush, load } = browserFixture();
  const form = solution
    ? add(body, 'form', 'solution-save-form')
    : add(body, 'form', '', '', { componentSourceSaveForm: '1' });
  form.action = '/save-source';
  const textarea = add(form, 'textarea', '', '', { codeEditor: '1' });
  textarea.name = 'content';
  const button = add(form, 'button', solution ? 'solution-save-submit' : '');
  button.setAttribute('type', 'submit');
  const message = add(form, 'div', '', '', { componentEditorError: '1' });
  message.hidden = true;
  const redirects = [];
  window.location.assign = url => redirects.push(url);
  await load(['core.js', 'problem_components.js'], { FormData, HTMLButtonElement: button.constructor });

  const save = () => form.dispatchEvent({ type: 'submit', submitter: button });
  const canLeave = () => window.dispatchEvent({ type: 'beforeunload' });
  const succeed = async request => {
    request.resolve({ ok: true, json: async () => ({ ok: true, redirect: '/saved' }) });
    await flush();
  };
  return { textarea, document, redirects, message, button, requests, save, canLeave, succeed, flush };
}

test('a late save preserves subsequent CodeMirror edits until their own save succeeds', async () => {
  const f = await sourceEditor(true);
  let value = '';
  let changed;
  f.textarea.__polygonCodeMirror = {
    on(type, fn) { if (type === 'change') changed = fn; },
    save() { f.textarea.value = value; },
  };
  f.document.dispatchEvent({ type: 'polygonlike:code-editor-ready', detail: { textarea: f.textarea } });
  value = 'first'; changed();
  f.save();
  assert.equal(f.requests[0].body.get('content'), 'first');
  value = 'second'; changed();
  assert.equal(f.canLeave(), false);
  await f.succeed(f.requests[0]);
  assert.deepEqual(f.redirects, []);
  assert.equal(f.canLeave(), false);
  assert.equal(f.message.hidden, false);
  assert.equal(f.button.disabled, false);
  f.save();
  assert.equal(f.requests[1].body.get('content'), 'second');
  await f.succeed(f.requests[1]);
  assert.equal(f.canLeave(), true);
  assert.deepEqual(f.redirects, ['/saved']);
});

test('a failed component save retains the latest textarea draft and supports retry', async () => {
  const f = await sourceEditor(false);
  f.textarea.value = 'draft';
  f.textarea.dispatchEvent({ type: 'input', bubbles: true });
  f.save();
  f.textarea.value = 'updated';
  f.textarea.dispatchEvent({ type: 'input', bubbles: true });
  f.requests[0].reject(new Error('offline'));
  await f.flush();
  assert.equal(f.canLeave(), false);
  f.save();
  assert.equal(f.requests[1].body.get('response_mode'), 'json');
  assert.equal(f.requests[1].body.get('content'), 'updated');
  await f.succeed(f.requests[1]);
  assert.deepEqual(f.redirects, ['/saved']);
});
