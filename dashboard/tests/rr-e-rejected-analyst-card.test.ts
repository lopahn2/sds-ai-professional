import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {registerHooks} from 'node:module';
import {test} from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';
import type {Narrative} from '../src/api.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {deriveStageBrief} from '../src/stageBrief.ts';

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
const {BriefPanel} = await import('../src/StageBriefView.tsx');
hook.deregister();

const rejected = [
  {ref: 'E2_pods', quote: 'invented first excerpt', why: '인용한 원문을 찾지 못했습니다.'},
  {ref: 'E99_uncollected', quote: 'invented retry excerpt', why: '수집되지 않은 근거'},
];

test('SIMPLE investigation card renders both rejected excerpts and their corresponding reasons', () => {
  const flow: Narrative['flow'] = process.argv[2] ? JSON.parse(readFileSync(process.argv[2], 'utf8')) : {
    nodes: [{id: 'analyst:2', type: 'agent', role: 'signal_analyst', status: 'done', label: '분석', depth: 0, lane: 0,
      card: {kind: 'agent', candidates: [], quotes: [], counter_evidence: [], claims: {
        verdict: null, unknown_refs: ['E99_uncollected'], verified_quote_count: 0, forged: rejected,
        rows: rejected.map((quote, index) => ({index, call_id: `call-${index}`, cause_raw: 'OOMKilled',
          verdict: 'unconfirmed', verdict_ko: '미확인', accepted: false, quotes: [], failed_quotes: [quote]})),
      }}}], edges: [],
  } as unknown as Narrative['flow'];
  const {nodes, edges} = semanticFlow(flow);
  const node = nodes.find(n => n.semantic.kind === 'investigation' && n.semantic.members.some(m => m.card?.kind === 'agent' && m.card.claims));
  assert.ok(node);
  const data = {incident: {id: 1}, flow, raw: [], headline: {impact: ''}} as unknown as Narrative;
  const brief = deriveStageBrief({node, nodes, edges, core: {data, preparing: false}});
  const markup = renderToStaticMarkup(createElement(BriefPanel, {brief}));
  assert.doesNotMatch(markup, /<small> 수락<\/small>/);
  const rows = [...markup.matchAll(/<li>(?:(?!<\/li>).)*<\/li>/gs)].map(([row]) => row);
  for (const quote of rejected) {
    const row = rows.find(item => item.includes(`<code>${quote.quote}</code>`));
    assert.ok(row?.includes(quote.ref) && row.includes(quote.why));
    assert.equal(markup.split(`<code>${quote.quote}</code>`).length, 2);
  }
});
