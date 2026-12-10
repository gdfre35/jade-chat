import { runAggregator } from '../lib/core.js';

export default async () => {
  try {
    const result = await runAggregator(process.env, { reason: 'scheduled' });
    console.log('[agregador-netlify]', JSON.stringify(result));
    return new Response(JSON.stringify(result), { status: 200, headers: { 'content-type': 'application/json' } });
  } catch (err) {
    console.error('[agregador-netlify] erro', err);
    return new Response(JSON.stringify({ ok: false, error: String(err?.message || err) }), { status: 500, headers: { 'content-type': 'application/json' } });
  }
};

export const config = {
  schedule: '* * * * *',
};
