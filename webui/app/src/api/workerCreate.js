// 批量创建计划与失败重试状态：单条带 hostname 走 POST /workers，其余走 POST /workers/batch。

export function planWorkerCreate({ count, macs = [], hostname = '' }) {
  const cleanHostname = String(hostname || '').trim();
  const cleanMacs = macs.map((m) => String(m || '').trim()).filter(Boolean);
  if (count === 1 && cleanHostname) {
    const body = { hostname: cleanHostname };
    if (cleanMacs[0]) body.mac = cleanMacs[0];
    return { kind: 'single', body };
  }
  const body = { count };
  if (cleanMacs.length > 0) body.macs = cleanMacs;
  return { kind: 'batch', body };
}

export function chunkCounts(total, size = 100) {
  const out = [];
  let left = Math.max(0, Number(total) || 0);
  while (left > 0) {
    const n = Math.min(size, left);
    out.push(n);
    left -= n;
  }
  return out;
}

export function retryFormFromFailures(result, original = { count: 1, hostname: '' }) {
  const failed = result?.failed || [];
  if (failed.length === 0) return { count: '1', hostname: '', macs: '' };
  const remainingMacs = failed.map((f) => f.mac).filter(Boolean);
  return {
    count: String(failed.length),
    hostname: Number(original.count) === 1 ? String(original.hostname || '') : '',
    macs: remainingMacs.join('\n'),
  };
}
