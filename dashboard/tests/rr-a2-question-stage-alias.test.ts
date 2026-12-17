import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

test('sends and retries a planned-step draft with its original question after the step alias changes', async () => {
  const source = readFileSync(new URL('../src/IncidentRoom.tsx', import.meta.url), 'utf8');
  const slice = (from: string, to: string) => source.slice(source.indexOf(from), source.indexOf(to));
  const code = [
    slice('  function bindDraft(', '  async function send('),
    slice('  async function sendStep(', '  async function ctl('),
    slice('  const aliasesFor =', '  for (const [nid, xs]'),
    'function render() {',
    slice('  const entries:', '  // 운영자 결정이 없으면'),
    'return entries[0].el; }',
    'render',
  ].join('\n');
  const { outputText } = ts.transpileModule(code, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React },
  });

  let seq = 0;
  const sends: { body: string; client_message_id: string; question_id: number; target_node: string }[] = [];
  const planned = { id: 'plan:42:safety_verifier', type: 'verify' };
  const context = {
    id: 1803,
    steps: [planned],
    drafts: {},
    messageDrafts: { current: {} },
    unacknowledgedMessages: { current: {} },
    openQuestion: { id: 19 },
    newRequestId: () => `message-${++seq}`,
    data: { flow: { nodes: [] } },
    incident: { status: 'analyzing' },
    snapshot: false,
    coreLocked: false,
    acceptsInstructions: () => true,
    resolveStepId: (id, nodes) => nodes.find(n => n.id === id || n.aliases?.includes(id))?.id,
    React: { createElement: (_component, props) => props },
    StepCard: () => null,
    setDrafts: update => { context.drafts = update(context.drafts); },
    stepTargetRole: () => null,
    request: async (_path, options) => {
      sends.push(JSON.parse(options.body));
      if (sends.length === 1) throw new Error('response lost');
      return { message_id: 81 };
    },
    responseScroll: { current: null },
    timed: false, talk: [], flash: null, openDetail: null, handoffView: null, events: [],
    stepExecution: () => null, streamState: 'polling', streamError: null, execution: {},
    threadFor: () => [], local: {}, open: true, done: false, name: '', choose: () => {},
    setLocal: () => {}, reload: () => {},
  };
  const render = runInNewContext(outputText, context);
  render().onDraft('Deployment를');
  const firstId = context.messageDrafts.current[planned.id].client_message_id;
  context.steps = [{ id: 'agent:818', type: 'verify', aliases: [planned.id] }];
  context.openQuestion = { id: 20 };

  assert.equal(render().draft, 'Deployment를');
  const body = 'Deployment를 다시 확인해 주세요';
  render().onDraft(body);
  const editedId = context.messageDrafts.current[planned.id].client_message_id;
  assert.notEqual(editedId, firstId);
  await assert.rejects(render().onSend(body), /response lost/);
  assert.equal(render().draft, body);
  await render().onSend(body);
  render().onDraft('');
  assert.equal(render().draft, '');
  assert.deepEqual(sends, Array(2).fill({
    body, client_message_id: editedId, question_id: 19, target_node: 'agent:818',
  }));
});
