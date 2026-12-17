import test from 'node:test';
import assert from 'node:assert/strict';
import { canAttest, mergeObserved, releaseKey, type CodeActionDetail } from '../src/unified.ts';

const now = 1000000;
const fields = { release_id: 'tested', artifact_sha256: 'a'.repeat(64), plan_sha256: 'b'.repeat(64),
  image: `local/order@sha256:${'c'.repeat(64)}` };
const detail = (): CodeActionDetail => ({
  summary: {} as CodeActionDetail['summary'],
  application: { id: 'action', state: 'awaiting_prd_approval', data: {
    merge_review: { ...fields, human_merge_observed: true, expires_at: now / 1000 + 60 },
  } } as CodeActionDetail['application'],
  release: { incident_id: 'action', state: 'awaiting_prd_approval', release: {
    ...fields, artifact: { image: fields.image }, valid: true, protocol: 'dev-qa-prd/v3',
    stage_results: { dev: { verified: true } },
    qa: { ...fields, observed_image: fields.image, accepted: true, outcome: 'passed', receipt_id: 'd'.repeat(64) },
    risk: { assessment: 'complete', approval_blocked: false, destructive: false }, risk_sha256: 'e'.repeat(64),
  } },
  events: [],
});
const pr = { state: 'published', pr_number: 7, url: 'https://github.com/owner/order/pull/7', head_commit: 'a'.repeat(40) };

test('a system release cannot fall back to a human merge with a malformed or merged PR', () => {
  for (const change of [{ head_commit: 'bad' }, { state: 'merged' }]) {
    const d = detail();
    d.release.release!.pull_request = { ...pr, ...change };
    assert.equal(canAttest(d, 'review-merge', now), false);
    assert.equal(canAttest(d, 'approve-prd', now), false);
    assert.equal(mergeObserved(d, now), false);
  }
});

test('a legacy human proof still works and a change to the approved PR clears the confirmation key', () => {
  const d = detail();
  assert.equal(canAttest(d, 'approve-prd', now), true);
  d.release.release!.pull_request = pr;
  const baseline = releaseKey(d);
  assert.equal(canAttest(d, 'approve-prd', now), true);
  for (const change of [{ head_commit: 'f'.repeat(40) }, { pr_number: 8 }, { state: 'merged' }]) {
    d.release.release!.pull_request = { ...pr, ...change };
    assert.notEqual(releaseKey(d), baseline);
  }
});
