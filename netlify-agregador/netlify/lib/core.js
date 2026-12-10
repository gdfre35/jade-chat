import { gzipSync, gunzipSync } from 'node:zlib';
import { mqttCollect, mqttPublish } from './mqtt.js';
import { importPrivateKey, importPublicKeySpkiBase64, signPayload, verifyPayload, b64DecodeBytes } from './crypto.js';
import { MergedStore, computeExalted, computeBosses, computePvp } from './logic.js';
import { getStore } from '@netlify/blobs';

const DEFAULT_TOPIC = 'jade/chat/f68d2b5dfe9b91346a90cf29/state';
const DEFAULT_BROKERS = [
  { host: 'broker.hivemq.com', port: 8883 },
  { host: 'broker.emqx.io', port: 8883 },
];
const MAX_CONTRIB_BYTES = 4 * 1024 * 1024;
const MAX_CONTRIB_MESSAGES = 40000;
const MAX_MESSAGES = 300;
const MAX_HISTORY_MESSAGES = 10000;
const MAX_HISTORY_BYTES = 850000;
const DEDUPE_MS = 15000;
const OFFLINE_MS = 150000;
const COLLECT_MS = 4000;
const HEARTBEAT_MS = 60000;
const HISTORY_PUBLISH_MS = 60000;

function nowMs() { return Date.now(); }
function normalizePubKey(s) { return String(s || '').replace(/\s+/g, ''); }
function isValidId(id) { return /^[A-Za-z0-9._-]{1,64}$/.test(id); }

function parseBrokers(env) {
  const raw = (env.AGG_BROKERS || '').trim();
  if (!raw) return DEFAULT_BROKERS;
  return raw.split(',').map(s => s.trim()).filter(Boolean).map((s) => {
    const m = s.match(/^(?:mqtts?:\/\/)?([^:/]+)(?::(\d+))?$/);
    if (!m) return null;
    return { host: m[1], port: Number(m[2] || 8883) };
  }).filter(Boolean);
}

function cfgFromEnv(env) {
  const outTopic = String(env.AGG_TOPIC || DEFAULT_TOPIC).trim().replace(/\/+$/, '');
  const base = outTopic.endsWith('/state') ? outTopic.slice(0, -'/state'.length) : outTopic;
  const contribPrefix = String(env.AGG_CONTRIB_PREFIX || (base + '/contrib')).trim().replace(/\/+$/, '');
  return { outTopic, contribPrefix, brokers: parseBrokers(env) };
}

function splitSigned(payloadBytes) {
  const buf = Buffer.from(payloadBytes);
  let cut = -1;
  for (let i = 0; i < buf.length && i < 4096; i++) { if (buf[i] === 10) { cut = i; break; } }
  if (cut <= 0) return null;
  return { sigB64: buf.slice(0, cut).toString('utf8').trim(), data: buf.slice(cut + 1) };
}

function decodePayload(data) {
  const buf = Buffer.from(data);
  if (buf.length >= 2 && buf[0] === 0x1f && buf[1] === 0x8b) return gunzipSync(buf);
  return buf;
}

async function loadState(store) {
  const [state, contributors] = await Promise.all([
    store.get('state', { type: 'json' }),
    store.get('contributors', { type: 'json' }),
  ]);
  return {
    state: state && typeof state === 'object' ? state : { items: [], addedTotal: 0, lastTs: 0, historyTs: 0, historyCount: 0, historySize: 0, historyPublishedTotal: 0, lastPlayer: '', lastPublishMs: 0 },
    contributors: contributors && typeof contributors === 'object' ? contributors : {},
  };
}

async function saveState(store, state, contributors) {
  await Promise.all([
    store.setJSON('state', state),
    store.setJSON('contributors', contributors),
  ]);
}

function statusPayload(stateObj, contributors, now) {
  const online = Object.entries(contributors).filter(([, c]) => c && c.fresh && (now - Number(c.seenMs || 0) <= OFFLINE_MS));
  const names = [];
  for (const [, c] of online) { const p = String(c.player || ''); if (p && !names.includes(p)) names.push(p); }
  let player = '';
  if (names.length > 0) {
    player = names.slice(0, 3).join(', ');
    if (names.length > 3) player += ` +${names.length - 3}`;
    stateObj.lastPlayer = player;
  } else {
    player = stateObj.lastPlayer || '';
  }
  return { ok: true, fresh: online.length > 0, updated: now, player, probe: 'agregador-netlify', contributors: online.length, msgs: (stateObj.items || []).length };
}

async function buildSnapshot(privateKey, storeObj, contributors, cfg) {
  const now = nowMs();
  const lastTs = Number(storeObj.lastTs || 0);
  const ts = Math.max(now, lastTs + 1);
  const obj = {
    v: 1,
    ts,
    status: statusPayload(storeObj, contributors, ts),
    exalted: computeExalted(storeObj.items || [], 40),
    bosses: computeBosses(storeObj.items || [], 80, 20),
    pvp: computePvp(storeObj.items || [], 100, 30),
    history: { ts: Number(storeObj.historyTs || 0), count: Number(storeObj.historyCount || 0), size: Number(storeObj.historySize || 0), max: MAX_HISTORY_MESSAGES },
    msgs: (storeObj.items || []).slice(-MAX_MESSAGES).map(m => ({ ...m })),
  };
  const payload = Buffer.from(JSON.stringify(obj));
  const sig = await signPayload(privateKey, payload);
  return { bytes: Buffer.concat([Buffer.from(sig + '\n'), payload]), ts };
}

async function buildHistory(privateKey, storeObj) {
  let msgs = (storeObj.items || []).map(m => ({ ...m }));
  let packed, count, ts;
  while (true) {
    ts = nowMs();
    const raw = Buffer.from(JSON.stringify({ v: 1, kind: 'history', ts, msgs }));
    packed = gzipSync(raw);
    count = msgs.length;
    if (packed.length <= MAX_HISTORY_BYTES || msgs.length <= 1) break;
    msgs = msgs.slice(Math.max(1, Math.floor(msgs.length / 10)));
  }
  const sig = await signPayload(privateKey, packed);
  return { bytes: Buffer.concat([Buffer.from(sig + '\n'), packed]), ts, count, size: packed.length };
}

export async function runAggregator(env = process.env, opts = {}) {
  const cfg = cfgFromEnv(env);
  const blobStore = getStore({ name: 'jade-agregador', consistency: 'strong' });
  const { state, contributors } = await loadState(blobStore);

  const store = MergedStore.fromJSON({ items: state.items || [], addedTotal: Number(state.addedTotal || (state.items || []).length) }, MAX_HISTORY_MESSAGES, DEDUPE_MS);
  const before = store.addedTotal;

  // resolve keys
  const keyCache = new Map();
  for (const [id, c] of Object.entries(contributors)) {
    if (!c || !c.pubkey) continue;
    try { keyCache.set(id, await importPublicKeySpkiBase64(c.pubkey)); } catch {}
  }

  const topics = [`${cfg.contribPrefix}/+`, `${cfg.contribPrefix}/+/history`];
  const collected = [];
  const brokerErrors = [];
  await Promise.all(cfg.brokers.map(async (broker) => {
    try {
      const res = await mqttCollect({
        host: broker.host, port: broker.port,
        clientId: 'jade-agg-' + Math.random().toString(16).slice(2, 10),
        topics, collectMs: COLLECT_MS, timeoutMs: 10000,
      });
      for (const m of res.messages) collected.push(m);
    } catch (err) {
      brokerErrors.push(String(err?.message || err));
    }
  }));

  let ignored = 0;
  const pending = [];
  for (const msg of collected) {
    try {
      const res = await parseIncoming(cfg, msg.topic, msg.payload, keyCache, contributors);
      if (res.msgs) pending.push(...res.msgs);
      ignored += res.ignored || 0;
    } catch { ignored++; }
  }
  const accepted = pending.length > 0 ? store.ingestMany(pending).length : 0;
  const changed = store.addedTotal !== before;

  // Update state object
  state.items = store.items;
  state.addedTotal = store.addedTotal;

  const t0 = nowMs();
  const lastPublish = Number(state.lastPublishMs || 0);
  const lastHistory = Number(state.historyTs || 0);
  const historyPublishedTotal = Number(state.historyPublishedTotal || 0);
  const age = t0 - lastPublish;
  const historyAge = t0 - lastHistory;
  const reason = opts.reason || 'scheduled';
  const shouldPublish = changed || age >= HEARTBEAT_MS || reason === 'manual' || reason === 'bootstrap';
  const shouldPublishHistory = changed || historyAge >= (HEARTBEAT_MS * 5) || (store.addedTotal > historyPublishedTotal && historyAge >= HISTORY_PUBLISH_MS) || reason === 'manual' || reason === 'bootstrap';

  let published = false;
  let publishedHistory = false;
  let publishError = null;

  if (shouldPublish || shouldPublishHistory) {
    try {
      const privateKey = await importPrivateKey(env.AGGREGATOR_PRIVATE_KEY || '');
      const publishes = [];
      let historyMeta = null;

      if (shouldPublishHistory) {
        const hist = await buildHistory(privateKey, state);
        publishes.push({ topic: cfg.outTopic + '/history', payload: hist.bytes, retain: true });
        historyMeta = hist;
      }
      if (shouldPublish) {
        if (historyMeta) {
          state.historyTs = historyMeta.ts;
          state.historyCount = historyMeta.count;
          state.historySize = historyMeta.size;
        }
        const snap = await buildSnapshot(privateKey, state, contributors, cfg);
        publishes.push({ topic: cfg.outTopic, payload: snap.bytes, retain: true });
        state.lastTs = snap.ts;
      }

      const pubResults = [];
      await Promise.all(cfg.brokers.map(async (broker) => {
        try {
          await mqttPublish({ host: broker.host, port: broker.port, clientId: 'jade-aggp-' + Math.random().toString(16).slice(2, 10), publishes, timeoutMs: 10000 });
          pubResults.push({ broker: broker.host, ok: true });
        } catch (err) {
          pubResults.push({ broker: broker.host, ok: false, error: String(err?.message || err) });
        }
      }));
      published = pubResults.some(r => r.ok);
      publishedHistory = published && shouldPublishHistory;
      if (published) {
        state.lastPublishMs = nowMs();
        if (publishedHistory) state.historyPublishedTotal = store.addedTotal;
      }
      state.lastPublishResult = pubResults;
    } catch (err) {
      publishError = String(err?.message || err);
      state.lastError = publishError;
    }
  }

  state.lastRunMs = t0;
  state.lastReason = reason;
  await saveState(blobStore, state, contributors);

  return {
    ok: true, reason, collected: collected.length, accepted, ignored, changed,
    messages: store.items.length, addedTotal: store.addedTotal,
    published, publishedHistory, brokerErrors, publishError,
    contributors: Object.entries(contributors).map(([id, c]) => ({ id, fresh: !!c?.fresh && (nowMs() - Number(c.seenMs||0) <= OFFLINE_MS), seenMs: c?.seenMs || 0, player: c?.player || '' })),
  };
}

async function parseIncoming(cfg, topic, payloadBytes, keyCache, contributors) {
  if (!topic.startsWith(cfg.contribPrefix + '/')) return { ignored: 1 };
  const rest = topic.slice(cfg.contribPrefix.length + 1);
  let contribId = rest;
  if (rest.endsWith('/history')) contribId = rest.slice(0, -'/history'.length);
  if (!isValidId(contribId) || contribId.includes('/')) return { ignored: 1 };
  const contributor = contributors[contribId];
  if (!contributor || !contributor.pubkey) return { ignored: 1 };
  const buf = Buffer.from(payloadBytes);
  if (buf.length > MAX_CONTRIB_BYTES) return { ignored: 1 };
  const signed = splitSigned(buf);
  if (!signed) return { ignored: 1 };
  let pubKey = keyCache.get(contribId);
  if (!pubKey) { pubKey = await importPublicKeySpkiBase64(contributor.pubkey); keyCache.set(contribId, pubKey); }
  const ok = await verifyPayload(pubKey, signed.sigB64, signed.data);
  if (!ok) return { ignored: 1 };
  let data = decodePayload(signed.data);
  let obj;
  try { obj = JSON.parse(Buffer.from(data).toString('utf8')); } catch { return { ignored: 1 }; }
  if (!obj || obj.v !== 1 || !Array.isArray(obj.msgs)) return { ignored: 1 };
  const msgs = obj.msgs.slice(0, MAX_CONTRIB_MESSAGES);
  let fresh = !!(obj.status && obj.status.fresh);
  const ts = Number(obj.ts);
  if (Number.isFinite(ts) && ts > 0) { if (nowMs() - ts > OFFLINE_MS) fresh = false; }
  const player = (obj.status && typeof obj.status.player === 'string') ? obj.status.player.slice(0, 64) : '';
  contributors[contribId] = { ...contributor, seenMs: nowMs(), fresh, player };
  return { msgs, ignored: 0 };
}

export async function getStatus(env = process.env) {
  const blobStore = getStore({ name: 'jade-agregador', consistency: 'strong' });
  const { state, contributors } = await loadState(blobStore);
  const cfg = cfgFromEnv(env);
  const now = nowMs();
  return {
    ok: true,
    outTopic: cfg.outTopic,
    contribPrefix: cfg.contribPrefix,
    brokers: cfg.brokers,
    messages: (state.items || []).length,
    addedTotal: Number(state.addedTotal || 0),
    lastTs: Number(state.lastTs || 0),
    lastRunMs: Number(state.lastRunMs || 0),
    lastPublishMs: Number(state.lastPublishMs || 0),
    lastReason: state.lastReason || null,
    lastError: state.lastError || null,
    contributors: Object.entries(contributors).map(([id, c]) => ({ id, fresh: !!c?.fresh && (now - Number(c.seenMs||0) <= OFFLINE_MS), seenMs: c?.seenMs || 0, player: c?.player || '', pubkeyPrefix: (c?.pubkey || '').slice(0, 24) + '...' })),
  };
}

export async function addContributorKey(env = process.env, id, pubkey) {
  if (!isValidId(id)) throw new Error('id invalido');
  pubkey = normalizePubKey(pubkey);
  if (!pubkey) throw new Error('chave vazia');
  b64DecodeBytes(pubkey); // valida base64
  const blobStore = getStore({ name: 'jade-agregador', consistency: 'strong' });
  const { state, contributors } = await loadState(blobStore);
  contributors[id] = { ...(contributors[id] || {}), pubkey };
  await saveState(blobStore, state, contributors);
  return { ok: true, id, pubkeyPrefix: pubkey.slice(0, 24) + '...' };
}

export async function removeContributorKey(env = process.env, id) {
  if (!isValidId(id)) throw new Error('id invalido');
  const blobStore = getStore({ name: 'jade-agregador', consistency: 'strong' });
  const { state, contributors } = await loadState(blobStore);
  delete contributors[id];
  await saveState(blobStore, state, contributors);
  return { ok: true, deleted: id };
}

export async function listContributorKeys(env = process.env) {
  const blobStore = getStore({ name: 'jade-agregador', consistency: 'strong' });
  const { contributors } = await loadState(blobStore);
  return { ok: true, contributors: Object.entries(contributors).map(([id, c]) => ({ id, pubkey: c?.pubkey || '', seenMs: c?.seenMs || 0, fresh: !!c?.fresh, player: c?.player || '' })) };
}
