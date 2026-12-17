import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';

test('renders reconciliation and rollback receipts on their individual plan steps', () => {
  const source = readFileSync(new URL('../src/PlanCards.tsx', import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const moduleExports: Record<string, unknown> = {};
  const require = createRequire(import.meta.url);
  runInNewContext(outputText, {
    exports: moduleExports,
    require: (id: string) => id.startsWith('.') ? {} : require(id),
  });
  const markup = renderToStaticMarkup(createElement(moduleExports.PlanSteps as React.ComponentType<{ plan: object }>, {
    plan: {
      status: 'interrupted',
      kubernetes: { plan: { operations: ['lost-response', 'inverse-failed', 'inverse-succeeded', 'untouched'].map(name =>
        ({ op: 'patch', kind: 'ConfigMap', namespace: 'dev', name })) } },
      dependency_steps: [{ service: 'observed-db', type: 'sql_config' }, { service: 'unidentified-db', type: 'hba_rule' }],
      result: {
        execution: { kubernetes: { inflight: 0, operations: [1, 2, 3].map(op_index => ({ op_index, verified: true })) } },
        rollback: { ok: false, kubernetes: { operations: [{ op_index: 2, ok: true }],
          failure: { op_index: 1, code: 'skipped_after_deadline' } } },
        reconciliation: { kubernetes: [{ op_index: 0, status: 'unknown' }],
          dependency: [
            { index: 0, observation: { observed: true, evidence: { state: { pending_restart: true } } } },
            { index: 1, observation: { observed: false, code: 'dependency_target_unverified' } },
          ] },
      },
    },
  }));
  const rows = [...markup.matchAll(/<li>([\s\S]*?)<\/li>/g)].map(match => match[1]);
  const [lost, failed, restored, untouched, observed, unobservable] = rows;
  assert.equal(rows.length, 6);
  assert.match(lost, /lost-response.*실제 변경 결과 확인 필요/);
  assert.doesNotMatch(lost, /실행 결과 확인 중|되돌리기/);
  assert.match(failed, /inverse-failed.*되돌리기 확인 필요 \(skipped_after_deadline\)/);
  assert.doesNotMatch(failed, /되돌리기 확인<\/span>|실제 변경 결과 확인 필요/);
  assert.match(restored, /inverse-succeeded.*되돌리기 확인<\/span>/);
  assert.doesNotMatch(restored, /되돌리기 확인 필요|skipped_after_deadline|실제 변경 결과 확인 필요/);
  assert.match(untouched, /untouched.*실행 확인/);
  assert.doesNotMatch(untouched, /되돌리기|실제 변경 결과 확인 필요/);
  assert.match(observed, /observed-db.*읽기 전용 관측 완료.*pending_restart/);
  assert.match(unobservable, /unidentified-db.*읽기 전용 관측 불가 \(dependency_target_unverified\)/);
  assert.doesNotMatch(unobservable, /pending_restart/);
});
