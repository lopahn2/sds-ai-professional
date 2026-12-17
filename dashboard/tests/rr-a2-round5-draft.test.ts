import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

const source = readFileSync(new URL('../src/IncidentRoom.tsx', import.meta.url), 'utf8');
const draftCode = source.slice(source.indexOf('  function bindDraft('), source.indexOf('  async function ctl('));
const { outputText } = ts.transpileModule(draftCode, { compilerOptions: { target: ts.ScriptTarget.ES2022 } });

for (const key of ['composer', 'agent:81']) {
  test(`reuses an unchanged ${key} resend after response loss and sends an edited body as a new message`, async () => {
    type Draft = { body: string; client_message_id: string; question_id: number };
    const attempts: Draft[] = [];
    const persisted = new Map<string, Draft>();
    let seq = 0;
    const context = {
      id: 1803,
      text: '',
      busy: false,
      data: { flow: { nodes: [] } },
      incident: { status: 'awaiting_operator' },
      snapshot: false,
      coreLocked: false,
      openQuestion: { id: 19 },
      messageDrafts: { current: {} },
      unacknowledgedMessages: { current: {} },
      newRequestId: () => `message-${++seq}`,
      scrollNext: { current: false },
      responseScroll: { current: null },
      acceptsInstructions: () => true,
      setBusy: value => { context.busy = value; },
      setText: value => { context.text = value; },
      setError: () => {},
      setLocal: () => {},
      setSent: () => {},
      stepTargetRole: () => null,
      reload: () => {},
      request: async (_path, options) => {
        const payload = JSON.parse(options.body);
        attempts.push(payload);
        if (!persisted.has(payload.client_message_id)) persisted.set(payload.client_message_id, payload);
        if (attempts.length <= 2) throw new Error('response lost');
        return { message_id: persisted.size };
      },
    };
    const { bindDraft, send, sendStep } = runInNewContext(`${outputText}\n({ bindDraft, send, sendStep })`, context);
    async function submit(body: string, lost: boolean) {
      if (key === 'composer') {
        await send({ preventDefault: () => {} });
        assert.equal(context.text, lost ? body : '');
      } else {
        const posting = sendStep({ id: key }, key, body);
        if (lost) await assert.rejects(posting, /response lost/);
        else await posting;
      }
    }
    function edit(body: string) {
      context.text = body;
      bindDraft(key, body);
    }

    const original = 'Readiness failed before the rollout.';
    const revised = 'Readiness failed after the rollout.';
    edit(original);
    await submit(original, true);
    context.openQuestion = { id: 20 };
    await submit(original, true);
    edit(revised);
    await submit(revised, false);

    assert.equal(attempts[0].client_message_id, attempts[1].client_message_id);
    assert.notEqual(attempts[0].client_message_id, attempts[2].client_message_id);
    assert.deepEqual([...persisted.values()].map(({ body, question_id }) => [body, question_id]),
      [[original, 19], [revised, 19]]);
  });
}
