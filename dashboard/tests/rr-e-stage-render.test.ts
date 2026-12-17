import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {registerHooks} from 'node:module';
import {test} from 'node:test';
import {inflateSync} from 'node:zlib';
import * as react from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';
import {applicationFlow} from '../src/applicationFlow.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {deriveStageBrief} from '../src/stageBrief.ts';

type HookRun = {index: number; state: unknown[]; effects: (() => (() => void) | undefined)[]};
let hooks: HookRun | null = null;
// Server rendering uses real React. The screenshot test runs its client effects under a small
// hook harness so the same card can be tested on hosts without a Chromium process or sockets.
const ReactHooks = {
  useState(initial: unknown) {
    if (!hooks) return react.useState(initial);
    const session = hooks;
    const i = session.index++;
    if (!(i in session.state)) session.state[i] = initial;
    return [session.state[i], (next: unknown) => { session.state[i] = next; }];
  },
  useEffect(effect: () => (() => void) | undefined) {
    if (!hooks) return react.useEffect(effect);
    hooks.effects.push(effect);
  },
};
(globalThis as typeof globalThis & {rrEReact?: unknown}).rrEReact = ReactHooks;
const viewUrl = new URL('../src/StageBriefView.tsx', import.meta.url).href;
const hook = registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL === viewUrl) {
      if (specifier === 'react') {
        return {url: 'data:text/javascript,export const {useEffect,useState}=globalThis.rrEReact;export {useId} from ' +
          JSON.stringify(import.meta.resolve('react')), shortCircuit: true};
      }
      if (specifier === './readingText') return next('./readingText.ts', context);
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (url !== viewUrl) return next(url, context);
    const code = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
      compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX},
    }).outputText;
    return {format: 'module', source: code, shortCircuit: true};
  },
});
const {BriefPanel} = await import('../src/StageBriefView.tsx');
hook.deregister();

function renderBrief(doc: Parameters<typeof applicationFlow>[1], kind: string,
  events: NonNullable<Parameters<typeof applicationFlow>[0]>['events'] = []) {
  assert.ok(doc);
  const activity = events.length ? {state: doc.state, stages: [], events} : null;
  const {nodes, edges} = semanticFlow(applicationFlow(activity, doc));
  const node = nodes.find(n => n.semantic.kind === kind);
  assert.ok(node);
  const brief = deriveStageBrief({node, nodes, edges,
    app: {doc, saved: doc.data, events, roundEvents: events, observations: [], summary: {}}});
  return renderToStaticMarkup(react.createElement(BriefPanel, {brief}));
}

test('Application verification card renders both rejected attempts, reasons and unmatched source quotes', () => {
  const rows = [
    {call_id: 'first', index: 0, cause_ko: '주문 입력 오류', verdict: 'supported', accepted: false,
      reasons: ['citation_not_grounded'], quotes: [{ref: 'E1-order', quote: 'invented first quote', verified: false}]},
    {call_id: 'last', index: 0, cause_ko: '주문 입력 오류', verdict: 'unconfirmed', accepted: false,
      reasons: ['citation_not_grounded'], quotes: [{ref: 'E99', quote: 'invented final quote', verified: false, unknown_ref: true}]},
  ];
  const events = rows.map((row, i) => ({id: i + 1, at: 101 + i, event: 'role_completed',
    data: {role: 'verifier', call_id: row.call_id, status: 'failed', accepted: false}}));
  const markup = renderBrief({id: 'rr-e', state: 'handed_off', service: 'order', environment: 'dev',
    created_at: 100, data: {claim_checks: rows}}, 'verification', events);
  assert.match(markup, /class="claim-reason">citation_not_grounded/);
  assert.match(markup, /<code>invented first quote<\/code>/);
  assert.match(markup, /<code>invented final quote<\/code>/);
  assert.match(markup, /수집되지 않은 근거/);
  assert.match(markup, /class="step-lead">원인 근거 반려/);
  assert.doesNotMatch(markup, /<small> 수락<\/small>|원인 근거 수락/);
});

const sha256 = (data: Buffer) => createHash('sha256').update(data).digest('hex');
const localPng = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aV1sAAAAASUVORK5CYII=', 'base64');
const stepsOf = (fixture: {paths: string[]; pngs: string[]}) =>
  fixture.paths.map((path, i) => ({path, bytes: Buffer.from(fixture.pngs[i], 'base64')}));

function decodePng(bytes: Buffer) {
  assert.equal(bytes.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
  let offset = 8, width = 0, height = 0, end = false;
  const compressed: Buffer[] = [];
  while (offset < bytes.length) {
    const size = bytes.readUInt32BE(offset), kind = bytes.toString('ascii', offset + 4, offset + 8);
    const body = bytes.subarray(offset + 8, offset + 8 + size);
    offset += 12 + size;
    if (kind === 'IHDR') { width = body.readUInt32BE(0); height = body.readUInt32BE(4); }
    if (kind === 'IDAT') compressed.push(body);
    if (kind === 'IEND') { end = true; break; }
  }
  assert.ok(end && offset === bytes.length);
  assert.equal(width, 1);
  assert.equal(height, 1);
  const pixels = inflateSync(Buffer.concat(compressed));
  assert.ok(pixels.length >= 2 && pixels[0] <= 4);
}

test('dev validation card fetches and renders all 14 PNGs with the gateway client header', async t => {
  // The Python server test supplies the real stage document and authenticated artifact responses here.
  const fixture = process.argv[2] ? JSON.parse(readFileSync(process.argv[2], 'utf8')) : null;
  const hash = sha256(localPng), path = '/api/application/v1/incidents/rr-e/qa-artifacts/' + hash;
  const steps = Array.from({length: 14}, (_, i) => ({
    id: `${i < 9 ? 'first' : 'second'}/step_${i}`,
    status: i === 13 ? 'failed' : 'passed',
    screenshot_sha256: hash,
  }));
  const doc = fixture?.doc ?? {id: 'rr-e', state: 'qa_failed', service: 'order', environment: 'dev',
    created_at: 100, data: {release: {qa: {accepted: true, outcome: 'failed', receipt_id: 'r',
      steps, screenshot_steps_kept: steps.map(s => s.id)}}}};
  const expected = fixture ? stepsOf(fixture) : steps.map(() => ({path, bytes: localPng}));
  assert.equal(expected.length, 14);
  const fetches: string[] = [];
  const urls = new Map<string, Blob>();
  const released: string[] = [];
  t.mock.method(globalThis, 'fetch', async (requested: string, options: RequestInit) => {
    fetches.push(requested);
    const image = expected.find(step => step.path === requested);
    const authenticated = new Headers(options.headers).get('X-LiveProbe-Client') === 'dashboard';
    if (!authenticated || options.credentials !== 'same-origin' || !image) return new Response(null, {status: 403});
    return new Response(new Uint8Array(image.bytes), {headers: {'Content-Type': 'image/png'}});
  });
  t.mock.method(URL, 'createObjectURL', (blob: Blob) => {
    const url = `blob:rr-e/${urls.size}`;
    urls.set(url, blob);
    return url;
  });
  t.mock.method(URL, 'revokeObjectURL', (url: string) => released.push(url));
  const session: HookRun = {index: 0, state: [], effects: []};
  hooks = session;
  try {
    assert.doesNotMatch(renderBrief(doc, 'dev_validation'), /<img /);
    const cleanups = session.effects.map(effect => effect());
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(fetches, expected.map(s => s.path));
    session.index = 0;
    const markup = renderBrief(doc, 'dev_validation');
    assert.match(markup, /class="step-lead">[^<]*자동 QA 실패/);
    const rendered = [...markup.matchAll(/<li class="(is-done|is-failed)">(?:(?!<\/li>).)*?<a class="step-shot" href="([^"]+)"[^>]*><img src="([^"]+)"/gs)];
    assert.equal(rendered.length, 14);
    for (const [index, [, status, href, src]] of rendered.entries()) {
      assert.equal(status, index === 13 ? 'is-failed' : 'is-done');
      assert.equal(href, src);
      const blob = urls.get(src);
      assert.ok(blob);
      const bytes = Buffer.from(await blob.arrayBuffer());
      decodePng(bytes);
      assert.ok(expected[index].path.endsWith(sha256(bytes)));
    }
    cleanups.forEach(cleanup => cleanup?.());
    assert.deepEqual(released, rendered.map(([, , href]) => href));
  } finally {
    hooks = null;
  }
});
