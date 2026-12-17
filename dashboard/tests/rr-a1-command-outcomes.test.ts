import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';

const source = readFileSync(new URL('../src/PlanCards.tsx', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const exports: Record<string, unknown> = {};
const require = createRequire(import.meta.url);
runInNewContext(outputText, { exports, require: (id: string) => id.startsWith('.') ? {} : require(id) });
const PlanSteps = exports.PlanSteps as React.ComponentType<{ plan: object }>;

function renderRows(status: string, result: object) {
  const markup = renderToStaticMarkup(createElement(PlanSteps, {
    plan: {
      status,
      kubernetes: { plan: { operations: ['unchanged', 'lost-response'].map(name =>
        ({ op: 'patch', kind: 'ConfigMap', namespace: 'dev', name })) } },
      dependency_steps: [],
      result,
    },
  }));
  return [...markup.matchAll(/<li>([\s\S]*?)<\/li>/g)].map(match => match[1]);
}

test('shows an execution response loss on its step when no reconciliation was run', () => {
  const [untouched, affected] = renderRows('question', {
    execution: { kubernetes: { status: 'failed', operations: [], inflight: 1,
      failure: { op_index: 1, step: 'patch', code: 'operator_error:TimeoutError' } } },
    rollback: { ok: false, kubernetes: { status: 'unknown', inflight: 1 }, dependency: [] },
    question_code: 'rollback_incomplete',
  });
  assert.match(affected, /lost-response.*실제 변경 결과 확인 필요/);
  assert.doesNotMatch(affected, /실행 결과 확인 중|되돌리기/);
  assert.doesNotMatch(untouched, /실제 변경 결과 확인 필요|실행 결과 확인 중/);
});

test('keeps restart reconciliation and active execution receipts distinct', () => {
  const [, interrupted] = renderRows('interrupted', {
    execution: { kubernetes: { status: 'failed', operations: [], inflight: 1 } },
    reconciliation: { kubernetes: [{ op_index: 1, phase: 'execution', status: 'unknown', observed: true }] },
    question_code: 'rollback_incomplete',
  });
  const [, active] = renderRows('executing', {
    execution: { kubernetes: { status: 'executing', operations: [], inflight: 1 } },
  });
  assert.match(interrupted, /lost-response.*실제 변경 결과 확인 필요/);
  assert.doesNotMatch(interrupted, /실행 결과 확인 중/);
  assert.match(active, /lost-response.*실행 결과 확인 중/);
  assert.doesNotMatch(active, /실제 변경 결과 확인 필요/);
});
