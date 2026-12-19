import { test } from 'node:test';
import assert from 'node:assert/strict';
import { planWorkerCreate, chunkCounts, retryFormFromFailures } from './workerCreate.js';

test('single hostname 走单条创建；其余走批量创建', () => {
  assert.deepEqual(planWorkerCreate({ count: 1, hostname: 'node-01', macs: ['aa:bb:cc:dd:ee:01'] }), {
    kind: 'single', body: { hostname: 'node-01', mac: 'aa:bb:cc:dd:ee:01' },
  });
  assert.deepEqual(planWorkerCreate({ count: 3, hostname: 'ignored', macs: ['aa', 'bb'] }), {
    kind: 'batch', body: { count: 3, macs: ['aa', 'bb'] },
  });
  assert.deepEqual(planWorkerCreate({ count: 1, hostname: '', macs: [] }), {
    kind: 'batch', body: { count: 1 },
  });
});

test('chunkCounts 每批不超过 100', () => {
  assert.deepEqual(chunkCounts(0), []);
  assert.deepEqual(chunkCounts(100), [100]);
  assert.deepEqual(chunkCounts(250), [100, 100, 50]);
});

test('retryFormFromFailures 只保留失败项', () => {
  const form = retryFormFromFailures({
    succeeded: [{ worker_id: 'a' }],
    failed: [{ mac: 'aa:bb:cc:dd:ee:02' }, { mac: 'aa:bb:cc:dd:ee:03' }],
  }, { count: '3', hostname: 'ignored', macs: 'x' });
  assert.deepEqual(form, { count: '2', hostname: '', macs: 'aa:bb:cc:dd:ee:02\naa:bb:cc:dd:ee:03' });
  assert.deepEqual(retryFormFromFailures({ succeeded: [{ worker_id: 'a' }], failed: [] }, { count: '2' }),
    { count: '1', hostname: '', macs: '' });
});
