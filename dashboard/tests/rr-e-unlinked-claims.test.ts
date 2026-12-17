import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {registerHooks} from 'node:module';
import {test} from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';
import type {ClaimTable} from '../src/api.ts';

const view = new URL('../src/StageBriefView.tsx', import.meta.url).href;
const hook = registerHooks({
  resolve(specifier, context, next) {
    return context.parentURL === view && specifier === './readingText' ? next('./readingText.ts', context) : next(specifier, context);
  },
  load(url, context, next) {
    if (url !== view) return next(url, context);
    const {outputText} = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
      compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX},
    });
    return {format: 'module', source: outputText, shortCircuit: true};
  },
});
const {ClaimDetails} = await import('../src/StageBriefView.tsx');
hook.deregister();

test('verification details show the rejected unlinked quote with its call reason and ref', () => {
  const failed = {ref: 'E99_uncollected', quote: 'invented excerpt with no linked cause', why: '수집되지 않은 근거'};
  const claims: ClaimTable = process.argv[2] ? JSON.parse(readFileSync(process.argv[2], 'utf8')) : {
    verdict: 'supported', unknown_refs: [failed.ref], verified_quote_count: 0, forged: [failed],
    rows: [Object.assign({index: 0, cause_ko: '후보에 연결되지 않은 인용', cause_raw: null,
      confidence: null, verdict: 'unconfirmed' as const, verdict_ko: '미확인', reason_raw: '1 quote(s) not found',
      reason_ko: null, evidence_refs: [], accepted: false, quotes: []}, {failed_quotes: [failed]})],
  };
  const markup = renderToStaticMarkup(createElement(ClaimDetails, {claims}));
  const rejected = [...markup.matchAll(/<li>(?:(?!<\/li>).)*<\/li>/gs)]
    .find(([row]) => row.includes(failed.quote));
  assert.ok(rejected);
  assert.match(rejected[0], /후보에 연결되지 않은 인용/);
  assert.match(rejected[0], /not found/);
  assert.match(rejected[0], /E99_uncollected/);
  assert.match(rejected[0], /수집되지 않은 근거/);
  assert.equal(markup.split(failed.quote).length, 2);
});
