import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

test('binds drafts started during re-investigation to the visible question through edits and retries', () => {
  const source = readFileSync(new URL('../src/IncidentRoom.tsx', import.meta.url), 'utf8');
  const draftBinding = source.slice(source.indexOf('  function bindDraft('), source.indexOf('  async function send('));
  const { outputText } = ts.transpileModule(draftBinding, { compilerOptions: { target: ts.ScriptTarget.ES2022 } });
  let seq = 0;
  const context = {
    messageDrafts: { current: {} },
    unacknowledgedMessages: { current: {} },
    openQuestion: { id: 19, status: 'reinvestigating' },
    newRequestId: () => String(++seq),
  };
  const bindDraft = runInNewContext(`${outputText}\nbindDraft`, context);
  for (const key of ['composer', 'analysis-step']) {
    context.openQuestion = { id: 19, status: 'reinvestigating' };
    const started = bindDraft(key, 'Deployment를');
    assert.equal(started.question_id, 19);
    context.openQuestion = { id: 20, status: 'open' };
    const edited = bindDraft(key, 'Deployment를 재시작해 주세요');
    assert.equal(edited.question_id, 19);
    assert.equal(bindDraft(key, 'Deployment를 재시작해 주세요').client_message_id, edited.client_message_id);
    bindDraft(key, '');
    assert.equal(bindDraft(key, '추가 상태를 기록합니다').question_id, 20);
  }
});
