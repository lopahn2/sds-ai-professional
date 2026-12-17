import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

const source = readFileSync(new URL('../src/IncidentRoom.tsx', import.meta.url), 'utf8');
const code = source.slice(source.indexOf('  function bindDraft('), source.indexOf('  async function ctl('));
const { outputText } = ts.transpileModule(code, { compilerOptions: { target: ts.ScriptTarget.ES2022 } });

for (const key of ['composer', 'agent:81']) {
  test(`keeps the original ${key} message ID when an unacknowledged body is edited and restored`, async () => {
    type Payload = { client_message_id: string; question_id: number; body: string };
    const requests: Payload[] = [];
    const persisted = new Map<string, Payload>();
    let seq = 0;
    const context = {
      id: 1803,
      text: '',
      busy: false,
      snapshot: false,
      coreLocked: false,
      data: { flow: { nodes: [] } },
      incident: { status: 'awaiting_operator' },
      openQuestion: { id: 19 },
      messageDrafts: { current: {} },
      unacknowledgedMessages: { current: {} },
      newRequestId: () => `message-${++seq}`,
      scrollNext: { current: false },
      responseScroll: { current: null },
      acceptsInstructions: () => true,
      stepTargetRole: () => null,
      setBusy: value => { context.busy = value; },
      setText: value => { context.text = value; },
      setError: () => {},
      setSent: () => {},
      setLocal: () => {},
      reload: () => {},
      request: async (_path, options) => {
        const payload = JSON.parse(options.body);
        requests.push(payload);
        if (!persisted.has(payload.client_message_id)) persisted.set(payload.client_message_id, payload);
        if (requests.length <= 2) throw new Error('response lost after storing the message');
        return { message_id: [...persisted.keys()].indexOf(payload.client_message_id) + 1 };
      },
    };
    const { bindDraft, send, sendStep } = runInNewContext(`${outputText}\n({ bindDraft, send, sendStep })`, context);
    async function submit(body: string, lost = false) {
      context.text = body;
      bindDraft(key, body);
      if (key === 'composer') {
        await send({ preventDefault: () => {} });
        assert.equal(context.text, lost ? body : '');
      } else {
        const posting = sendStep({ id: key }, key, body);
        if (lost) await assert.rejects(posting, /response lost/);
        else {
          await posting;
          bindDraft(key, '');
        }
      }
    }

    const original = 'Restore the previous replica count.';
    const revised = 'Keep the current replica count.';
    await submit(original, true);
    context.openQuestion = { id: 20 };
    await submit(revised, true);
    bindDraft(key, '');
    await submit(`  ${original}  `);

    assert.equal(requests[0].client_message_id, requests[2].client_message_id);
    assert.notEqual(requests[0].client_message_id, requests[1].client_message_id);
    assert.deepEqual([...persisted.values()].map(({ body, question_id }) => [body, question_id]),
      [[original, 19], [revised, 19]]);

    await submit(revised);
    assert.equal(requests[1].client_message_id, requests[3].client_message_id);
    assert.equal(persisted.size, 2);
    await submit(original);
    assert.notEqual(requests[0].client_message_id, requests[4].client_message_id);
    assert.equal(requests[4].question_id, 20);
    assert.equal(persisted.size, 3);
  });
}
