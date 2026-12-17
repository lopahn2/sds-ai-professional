import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

const source = (name: string) => readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8');
const compile = (code: string) => ts.transpileModule(code, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React },
}).outputText;
const generator = source('requestId.ts').replace('export ', '');
const validId = /^[a-zA-Z0-9_-]{1,96}$/;

function httpCrypto() {
  let sequence = 0;
  return { getRandomValues: (bytes: Uint8Array) => bytes.fill(++sequence) };
}

test('chat sends over HTTP without randomUUID and reuses the message ID after a lost response', async () => {
  const room = source('IncidentRoom.tsx');
  const functions = room.slice(room.indexOf('  function bindDraft('), room.indexOf('  async function ctl('));
  const requests: { client_message_id: string; question_id: number; body: string }[] = [];
  const context = {
    text: '현재 복제본을 유지해 주세요', busy: false, snapshot: false, coreLocked: false, id: 1803,
    data: {}, incident: { status: 'awaiting_operator' }, openQuestion: { id: 19 },
    messageDrafts: { current: {} }, unacknowledgedMessages: { current: {} }, scrollNext: { current: false },
    crypto: httpCrypto(), acceptsInstructions: () => true,
    setBusy: value => { context.busy = value; },
    setText: value => { context.text = value; },
    setError: () => {}, setSent: () => {}, reload: () => {},
    request: async (path, options) => {
      assert.equal(path, '/incidents/1803/messages');
      assert.equal(options.method, 'POST');
      requests.push(JSON.parse(options.body));
      if (requests.length === 1) throw new Error('response lost');
      return { message_id: 1 };
    },
  };
  const { bindDraft, send } = runInNewContext(compile(`${generator}\n${functions}\n({ bindDraft, send })`), context);
  const submit = () => send({ preventDefault: () => {} });
  const original = context.text;
  bindDraft('composer', original);
  await submit();
  assert.equal(context.text, original);
  context.openQuestion = { id: 20 };
  await submit();
  assert.equal(context.text, '');
  assert.equal(requests[0].client_message_id, '01'.repeat(16));
  assert.equal(requests[0].question_id, 19);
  assert.deepEqual(requests[1], requests[0]);
  context.text = original;
  await submit();
  assert.equal(requests[2].client_message_id, '02'.repeat(16));
  assert.equal(requests[2].question_id, 20);
});

test('re-investigation sends over HTTP without randomUUID and reuses the request ID until acknowledged', async () => {
  const cards = source('PlanCards.tsx');
  const component = cards.slice(cards.indexOf('export function QuestionCardView')).replace('export ', '');
  const actions: (() => void)[] = [];
  const requests: { question_id: number; request_id: string }[] = [];
  let refresh = Promise.withResolvers<void>();
  const render = runInNewContext(compile(`${generator}\n${component}\nQuestionCardView`), {
    useState: value => [value, () => {}], useRef: value => ({ current: value }),
    React: { createElement: (type, props, ...children) => {
      if (type === 'button' && children.includes('다시 조사')) actions.push(props.onClick);
    } },
    crypto: httpCrypto(), ErrorBox: () => null,
    request: async (path, options) => {
      assert.equal(path, '/incidents/1803/reinvestigate');
      assert.equal(options.method, 'POST');
      requests.push(JSON.parse(options.body));
      if (requests.length === 1) throw new Error('response lost');
    },
  });
  render({ question: { id: 19, incident_id: 1803, status: 'open', can_reinvestigate: true,
    known_ko: [], missing_ko: [] }, onChange: () => refresh.resolve() });
  assert.equal(actions.length, 1);
  for (let i = 0; i < 3; i++) {
    actions[0]();
    assert.equal(requests.length, i + 1);
    await refresh.promise;
    refresh = Promise.withResolvers<void>();
  }
  assert.deepEqual(requests, [
    { question_id: 19, request_id: '01'.repeat(16) },
    { question_id: 19, request_id: '01'.repeat(16) },
    { question_id: 19, request_id: '02'.repeat(16) },
  ]);
});

test('request IDs remain valid and distinct within one millisecond without Web Crypto', () => {
  const date = { now: () => 1803 };
  const math = { random: () => .5 };
  const newRequestId = runInNewContext(compile(`${generator}\nnewRequestId`), { Date: date, Math: math });
  const first = newRequestId();
  const second = newRequestId();
  assert.match(first, validId);
  assert.match(second, validId);
  assert.notEqual(first, second);
  assert.ok(first.startsWith(date.now().toString(36)));
});
