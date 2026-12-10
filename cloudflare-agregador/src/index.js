import { AggregatorDO } from './aggregator.js';

export { AggregatorDO };

function getStub(env) {
  const id = env.AGGREGATOR.idFromName('singleton');
  return env.AGGREGATOR.get(id);
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    // Encaminha tudo para o Durable Object singleton.
    const stub = getStub(env);
    return await stub.fetch(request);
  },

  async scheduled(event, env, ctx) {
    // Cron de backup: garante que o DO rode mesmo se o alarm falhar.
    const stub = getStub(env);
    const req = new Request('https://agregador.internal/run', {
      method: 'POST',
      headers: { 'x-admin-token': env.ADMIN_TOKEN || '' },
    });
    ctx.waitUntil(stub.fetch(req));
  },
};
