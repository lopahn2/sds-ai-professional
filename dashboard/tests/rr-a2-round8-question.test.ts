import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

function questionCard(onButton: (label: string, onClick: () => void) => void,
                      request: (path: string, options: { method: string; body: string }) => Promise<unknown>) {
  const source = readFileSync(new URL('../src/PlanCards.tsx', import.meta.url), 'utf8');
  const code = source.slice(source.indexOf('export function QuestionCardView')).replace('export ', '');
  const { outputText } = ts.transpileModule(`${code}\nQuestionCardView`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React },
  });
  return runInNewContext(outputText, {
    useState: value => [value, () => {}],
    useRef: value => ({ current: value }),
    React: { createElement: (type, props, ...children) => {
      if (type === 'button' && typeof children[0] === 'string') onButton(children[0], props.onClick);
    } },
    ErrorBox: () => null,
    newRequestId: () => 'reinvestigation-request',
    request,
  });
}

test('the failure analysis card submits its original question ID when the server offers re-investigation', async () => {
  const actions: (() => void)[] = [];
  const requests: { path: string; method: string; body: object }[] = [];
  const refresh = Promise.withResolvers<void>();
  const render = questionCard((label, onClick) => {
    if (label === '다시 조사') actions.push(onClick);
  }, async (path, options) => requests.push({ path, method: options.method, body: JSON.parse(options.body) }));
  const question = {
    id: 19, incident_id: 1803, status: 'open', reason_code: 'failure_analysis_unavailable',
    question_ko: '다시 조사할 수 있습니다.', known_ko: [], missing_ko: [],
  };
  render({ question: { ...question, can_reinvestigate: false } });
  assert.equal(actions.length, 0);
  render({ question: { ...question, can_reinvestigate: true }, onChange: refresh.resolve });
  assert.equal(actions.length, 1);
  actions[0]();
  await refresh.promise;
  assert.deepEqual(requests, [{
    path: '/incidents/1803/reinvestigate', method: 'POST',
    body: { question_id: 19, request_id: 'reinvestigation-request' },
  }]);
});

test('the code defect card sends either explicit answer to the original question', async () => {
  const actions = new Map<string, () => void>();
  const requests: { path: string; method: string; body: object }[] = [];
  let refresh = Promise.withResolvers<void>();
  const render = questionCard((label, onClick) => actions.set(label, onClick), async (path, options) => {
    requests.push({ path, method: options.method, body: JSON.parse(options.body) });
  });
  const options = ['완화 조치 계속', '코드 수정 필요'];
  render({ question: {
    id: 21, incident_id: 1803, status: 'open', reason_code: 'suspected_code_defect',
    question_ko: '완화 조치를 계속할까요?', known_ko: [], missing_ko: [],
    can_supplement: true, answer_options_ko: options,
  }, onChange: () => refresh.resolve() });

  for (const option of options) {
    assert.ok(actions.has(option));
    actions.get(option)!();
    await refresh.promise;
    refresh = Promise.withResolvers<void>();
  }
  assert.deepEqual(requests, options.map(answer => ({
    path: '/incidents/1803/questions/21/answer', method: 'POST', body: { answer },
  })));
});
