import { runAggregator, getStatus, addContributorKey, removeContributorKey, listContributorKeys } from '../lib/core.js';

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj, null, 2), { status, headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' } });
}

function isAdmin(request) {
  const token = process.env.ADMIN_TOKEN || '';
  if (!token) return false;
  const auth = request.headers.get('authorization') || '';
  if (auth === `Bearer ${token}`) return true;
  return (request.headers.get('x-admin-token') || '') === token;
}

export default async (request) => {
  const url = new URL(request.url);
  // function path is /.netlify/functions/agregador/*
  const path = url.pathname.replace(/^\/.netlify\/functions\/agregador/, '') || '/';
  const method = request.method.toUpperCase();

  try {
    if (method === 'GET' && (path === '/' || path === '/status')) {
      return json(await getStatus(process.env));
    }
    if (method === 'POST' && (path === '/run' || path === '/bootstrap')) {
      if (!isAdmin(request)) return json({ ok: false, error: 'unauthorized' }, 401);
      return json(await runAggregator(process.env, { reason: path === '/bootstrap' ? 'bootstrap' : 'manual' }));
    }
    if (path === '/keys' && method === 'GET') {
      if (!isAdmin(request)) return json({ ok: false, error: 'unauthorized' }, 401);
      return json(await listContributorKeys(process.env));
    }
    if (path.startsWith('/keys/')) {
      if (!isAdmin(request)) return json({ ok: false, error: 'unauthorized' }, 401);
      const id = decodeURIComponent(path.slice('/keys/'.length));
      if (method === 'PUT' || method === 'POST') {
        const body = await request.text();
        return json(await addContributorKey(process.env, id, body));
      }
      if (method === 'DELETE') {
        return json(await removeContributorKey(process.env, id));
      }
    }
    return json({ ok: false, error: 'not found' }, 404);
  } catch (err) {
    return json({ ok: false, error: String(err?.message || err) }, 500);
  }
};

export const config = {
  path: ['/agregador', '/agregador/*'],
};
