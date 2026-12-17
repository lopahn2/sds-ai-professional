import {spawn} from 'node:child_process';
import {createHash, createHmac} from 'node:crypto';
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import {createServer, request} from 'node:http';
import {fileURLToPath} from 'node:url';
import {expect, test} from '@playwright/test';
import {mock} from './p15-helpers.mjs';

test.skip(!mock, 'Uses the isolated dashboard preview and a loopback gateway');

// Produced by test_two_flows_keep_every_executed_step_through_receipt_upload_server_and_card.
const {qa, pngs} = JSON.parse(readFileSync(new URL('./fixtures/rr-e-qa-artifacts.json', import.meta.url)));
const native = '/api/application/v1/incidents/rr-e-qa';
const operatorKey = 'synthetic-rr-e-browser-test-operator-key';
const readKey = 'synthetic-rr-e-browser-test-read-key';
const gatewayScript = fileURLToPath(new URL('../../scripts/liveprobe-local-gateway.py', import.meta.url));

function authorized(req) {
  if (req.headers['x-liveprobe-client'] !== 'dashboard') return false;
  const [stamp, signature] = (req.headers['x-liveprobe-operator-proof'] ?? '').split('.');
  const nonce = (req.headers.cookie ?? '').match(/(?:^|;\s*)lp_operator_csrf=([^;]+)/)?.[1];
  if (!nonce || !signature) return false;
  const fields = ['request', stamp, req.method, req.url, req.headers.host.toLowerCase(), nonce];
  return createHmac('sha256', operatorKey).update(fields.join('\0')).digest('hex') === signature;
}

async function listen(server, port = 0) {
  server.listen(port, '127.0.0.1');
  await once(server, 'listening');
  return server.address().port;
}

async function close(server) {
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}

function mockUpstream(preview, served) {
  const state = 'qa_failed';
  const created_at = 1900000000;
  const stages = ['detected', 'collecting', 'analyzing', 'dev_verified', 'qa_queued', state]
    .map((name, i) => ({state: name, occurred_at: created_at + i, round: 1}));
  const summary = {id: 'rr-e-qa', state, created_at, service: 'order', environment: 'dev',
    system: 'samsung-trade', reason_ko: 'dev 업무 시험 중 실패했습니다.', protocol: 'dev-qa-prd/v3'};
  const doc = {...summary, stages, data: {round: 1, release: {protocol: summary.protocol, valid: true, qa,
    stage_results: {dev: {verified: true}}}}};
  return createServer((req, res) => {
    const path = new URL(req.url, preview).pathname;
    if (path.startsWith(native + '/qa-artifacts/')) {
      const hash = path.split('/').at(-1);
      if (!authorized(req) || !Object.hasOwn(pngs, hash)) {
        res.writeHead(403).end();
        return;
      }
      served.add(hash);
      res.writeHead(200, {'Content-Type': 'image/png', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'", 'Cache-Control': 'no-store'});
      res.end(Buffer.from(pngs[hash], 'base64'));
      return;
    }
    const json = path === native + '/summary' ? summary
      : path === native + '/activity' ? {id: summary.id, state, stages, events: [], cursor: 0, has_more: false, active_jobs: []}
      : path === native ? doc : null;
    if (json) {
      res.writeHead(authorized(req) ? 200 : 403, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'});
      res.end(JSON.stringify(authorized(req) ? json : {}));
      return;
    }
    const forwarded = request(new URL(req.url, preview), {headers: {accept: req.headers.accept ?? '*/*'}}, upstream => {
      const headers = {...upstream.headers};
      // The production gateway issues its own signed operator nonce.
      delete headers['set-cookie'];
      res.writeHead(upstream.statusCode, headers);
      upstream.pipe(res);
    });
    forwarded.on('error', () => res.writeHead(502).end());
    forwarded.end();
  });
}

test('gateway-authenticated QA thumbnails decode and match all 14 receipt hashes in Chromium', async ({page, baseURL}) => {
  test.setTimeout(60_000);
  const served = new Set();
  const upstream = mockUpstream(baseURL, served);
  let gateway;
  try {
    const upstreamPort = await listen(upstream);
    const reservation = createServer();
    const port = await listen(reservation, Number(process.env.LIVEPROBE_RR_E_GATEWAY_PORT || 0));
    await close(reservation);
    const origin = 'http://127.0.0.1:' + port;
    const python = [
      'import runpy, sys',
      "gateway = runpy.run_path(sys.argv[1])['server']",
      'server = gateway(sys.argv[2], sys.argv[3], int(sys.argv[4]), operator_key=sys.argv[5])',
      "print('ready', flush=True)",
      'server.serve_forever()',
    ].join('\n');
    gateway = spawn(process.env.LIVEPROBE_RR_E_PYTHON || 'python3',
      ['-c', python, gatewayScript, 'http://127.0.0.1:' + upstreamPort, readKey, String(port), operatorKey],
      {stdio: ['ignore', 'pipe', 'inherit']});
    await Promise.race([
      once(gateway.stdout, 'data').then(([chunk]) => expect(chunk.toString().trim()).toBe('ready')),
      once(gateway, 'exit').then(([status]) => { throw new Error('Gateway exited before startup (' + status + ')'); }),
    ]);

    const firstPath = native + '/qa-artifacts/' + qa.steps[0].screenshot_sha256;
    await page.goto(origin + '/incidents/application/rr-e-qa');
    expect((await page.request.get(origin + firstPath)).status()).toBe(403);
    const stage = page.locator('.semantic-stage');
    const full = page.getByRole('button', {name: '전체 흐름', exact: true});
    await full.click();
    const node = page.locator('.react-flow__node[data-id="stage:dev_validation"] button').first();
    await expect(node).toBeVisible();
    await node.focus();
    await page.keyboard.press('Enter');
    await expect(stage).toHaveAttribute('data-selected-step', 'stage:dev_validation');
    await expect(stage.locator('.step-lead')).toContainText('자동 QA 실패');
    const images = stage.locator('.stage-steps > li img');
    expect(qa.steps).toHaveLength(14);
    expect(qa.steps[12].id).toBe('second/network');
    expect(qa.steps[13]).toMatchObject({id: 'second/search_dom', status: 'failed'});
    await expect(images).toHaveCount(qa.steps.length);
    for (const [i, step] of qa.steps.entries()) {
      const image = images.nth(i);
      await image.scrollIntoViewIfNeeded();
      await expect.poll(() => image.evaluate(el => el.naturalWidth)).toBeGreaterThan(0);
      await expect(image.locator('..')).toHaveAttribute('href', await image.getAttribute('src'));
      await expect(image.locator('xpath=ancestor::li[1]')).toHaveClass(step.status === 'failed' ? 'is-failed' : 'is-done');
      const hash = await image.evaluate(async el => {
        const body = await (await fetch(el.src)).arrayBuffer();
        const digest = await crypto.subtle.digest('SHA-256', body);
        return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
      });
      expect(hash).toBe(step.screenshot_sha256);
      expect(createHash('sha256').update(Buffer.from(pngs[hash], 'base64')).digest('hex')).toBe(hash);
    }
    expect([...served].sort()).toEqual(qa.steps.map(step => step.screenshot_sha256).sort());
  } finally {
    if (gateway?.pid && gateway.exitCode === null && gateway.signalCode === null) {
      const exited = once(gateway, 'exit');
      gateway.kill();
      await exited;
    }
    await close(upstream);
  }
});
