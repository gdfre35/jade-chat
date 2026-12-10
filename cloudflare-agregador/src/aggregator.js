import { mqttCollect, mqttPublish } from './mqtt.js';
import { importPrivateKey, importPublicKeySpkiBase64, signPayload, verifyPayload, b64DecodeBytes } from './crypto.js';
import { MergedStore, computeExalted, computeBosses, computePvp, textKey } from './logic.js';

const DEFAULT_TOPIC = 'jade/chat/f68d2b5dfe9b91346a90cf29/state';
const DEFAULT_BROKERS = [
  'wss://broker.hivemq.com:8884/mqtt',
  'wss://broker.emqx.io:8084/mqtt',
];
const MAX_CONTRIB_BYTES = 4 * 1024 * 1024;
const MAX_CONTRIB_MESSAGES = 40000;
const MAX_MESSAGES = 300;
const MAX_HISTORY_MESSAGES = 10000;
const MAX_HISTORY_BYTES = 850000;
const DEDUPE_MS = 15000;
const OFFLINE_MS = 150000;
const COLLECT_MS = 4000;
const ALARM_MS = 30000;
const MIN_PUBLISH_MS = 1500;
const HEARTBEAT_MS = 60000;
const HISTORY_PUBLISH_MS = 60000;

function nowMs() { return Date.now(); }

function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj, null, 2), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
  });
}

function unauthorized() { return jsonResponse({ ok: false, error: 'unauthorized' }, 401); }

function normalizePubKey(s) {
  return String(s || '').replace(/\s+/g, '');
}

function isValidId(id) {
  return /^[A-Za-z0-9._-]{1,64}$/.test(id);
}

function splitSigned(payloadBytes) {
  // split at first \n (sig base64 is first line)
  let cut = -1;
  for (let i = 0; i < payloadBytes.length && i < 4096; i++) {
    if (payloadBytes[i] === 10) { cut = i; break; }
  }
  if (cut <= 0) return null;
  const sigB64 = new TextDecoder().decode(payloadBytes.slice(0, cut)).trim();
  const data = payloadBytes.slice(cut + 1);
  return { sigB64, data };
}

async function gunzip(bytes) {
  const ds = new DecompressionStream('gzip');
  const stream = new Blob([bytes]).stream().pipeThrough(ds);
  const ab = await new Response(stream).arrayBuffer();
  return new Uint8Array(ab);
}

async function gzip(bytes) {
  const cs = new CompressionStream('gzip');
  const stream = new Blob([bytes]).stream().pipeThrough(cs);
  const ab = await new Response(stream).arrayBuffer();
  return new Uint8Array(ab);
}

function decodePayload(data) {
  // may be gzip
  if (data.length >= 2 && data[0] === 0x1f && data[1] === 0x8b) return gunzip(data);
  return Promise.resolve(data);
}

export class AggregatorDO {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this._initSql();
  }

  _initSql() {
    this.ctx.storage.sql.exec(`
      CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        t INTEGER NOT NULL,
        s INTEGER NOT NULL DEFAULT 0,
        type TEXT,
        player TEXT,
        text TEXT
      );
      CREATE INDEX IF NOT EXISTS idx_messages_t ON messages(t);
      CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS contributors (
        id TEXT PRIMARY KEY,
        pubkey TEXT NOT NULL,
        seen_ms INTEGER,
        fresh INTEGER DEFAULT 0,
        player TEXT
      );
    `);
  }

  _metaGet(key, fallback = null) {
    const row = this.ctx.storage.sql.exec('SELECT value FROM meta WHERE key = ?', key).toArray()[0];
    return row ? row.value : fallback;
  }
  _metaSet(key, value) {
    this.ctx.storage.sql.exec('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', key, String(value));
  }

  _loadMessages() {
    return this.ctx.storage.sql.exec('SELECT t,s,type,player,text FROM messages ORDER BY t ASC, id ASC').toArray().map((r) => {
      if (r.type === 'session') return { t: Number(r.t), s: 0, type: 'session', player: r.player || '' };
      return { t: Number(r.t), s: Number(r.s || 0), text: r.text || '' };
    });
  }

  _storeMessages(items, addedTotal) {
    // replace all (simple and safe for 10k)
    this.ctx.storage.sql.exec('DELETE FROM messages');
    for (const m of items) {
      if (m.type === 'session') {
        this.ctx.storage.sql.exec('INSERT INTO messages(t,s,type,player,text) VALUES(?,?,?,?,?)', m.t, 0, 'session', m.player || '', null);
      } else {
        this.ctx.storage.sql.exec('INSERT INTO messages(t,s,type,player,text) VALUES(?,?,?,?,?)', m.t, m.s || 0, null, null, m.text || '');
      }
    }
    this._metaSet('added_total', String(addedTotal));
  }

  _getContributors() {
    return this.ctx.storage.sql.exec('SELECT id,pubkey,seen_ms,fresh,player FROM contributors').toArray();
  }

  _getContributor(id) {
    return this.ctx.storage.sql.exec('SELECT id,pubkey,seen_ms,fresh,player FROM contributors WHERE id=?', id).toArray()[0] || null;
  }

  _upsertContributor(id, pubkey) {
    this.ctx.storage.sql.exec('INSERT INTO contributors(id,pubkey) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET pubkey=excluded.pubkey', id, pubkey);
  }

  _markContributorSeen(id, fresh, player) {
    this.ctx.storage.sql.exec('UPDATE contributors SET seen_ms=?, fresh=?, player=? WHERE id=?', nowMs(), fresh ? 1 : 0, player || '', id);
  }

  _deleteContributor(id) {
    this.ctx.storage.sql.exec('DELETE FROM contributors WHERE id=?', id);
  }

  _config() {
    return {
      outTopic: (this.env.AGG_TOPIC || DEFAULT_TOPIC).trim().replace(/\/+$/, ''),
      contribPrefix: (this.env.AGG_CONTRIB_PREFIX || '').trim().replace(/\/+$/, '') || ((this.env.AGG_TOPIC || DEFAULT_TOPIC).trim().replace(/\/+$/, '').replace(/\/state$/, '') + '/contrib'),
      brokers: (this.env.AGG_BROKERS ? this.env.AGG_BROKERS.split(',').map(s=>s.trim()).filter(Boolean) : DEFAULT_BROKERS),
    };
  }

  async _getPrivateKey() {
    const pem = this.env.AGGREGATOR_PRIVATE_KEY;
    if (!pem) throw new Error('AGGREGATOR_PRIVATE_KEY secret não configurado');
    return await importPrivateKey(pem);
  }

  async fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method.toUpperCase();
    const admin = this._isAdmin(request);

    try {
      // Garante que o ciclo periódico seja agendado.
      await this._ensureAlarm().catch(() => {});
      if (method === 'GET' && path === '/status') return jsonResponse(await this._status());
      if (method === 'GET' && path === '/public-key') return await this._publicKeyResponse();
      if (method === 'GET' && path === '/keys') {
        if (!admin) return unauthorized();
        return jsonResponse({ ok: true, contributors: this._getContributors().map(c => ({ id: c.id, pubkey: c.pubkey, seen_ms: c.seen_ms, fresh: !!c.fresh, player: c.player || '' })) });
      }
      if (path.startsWith('/keys/')) {
        if (!admin) return unauthorized();
        const id = decodeURIComponent(path.slice('/keys/'.length));
        if (!isValidId(id)) return jsonResponse({ ok: false, error: 'id invalido' }, 400);
        if (method === 'PUT' || method === 'POST') {
          const body = await request.text();
          const pubkey = normalizePubKey(body);
          if (!pubkey) return jsonResponse({ ok: false, error: 'chave vazia' }, 400);
          // validate base64
          b64DecodeBytes(pubkey);
          this._upsertContributor(id, pubkey);
          return jsonResponse({ ok: true, id, pubkey_prefix: pubkey.slice(0, 24) + '...' });
        }
        if (method === 'DELETE') {
          this._deleteContributor(id);
          return jsonResponse({ ok: true, deleted: id });
        }
      }
      if (method === 'POST' && path === '/run') {
        if (!admin) return unauthorized();
        const result = await this._runCycle('manual');
        return jsonResponse({ ok: true, ...result });
      }
      if (method === 'POST' && path === '/bootstrap') {
        if (!admin) return unauthorized();
        // Force an immediate cycle and ensure alarm is scheduled.
        const result = await this._runCycle('bootstrap');
        await this._ensureAlarm();
        return jsonResponse({ ok: true, ...result });
      }
      if (method === 'GET' && path === '/') {
        await this._ensureAlarm();
        return jsonResponse({ ok: true, service: 'jade-chat-agregador', ...await this._status() });
      }
      const resp404 = jsonResponse({ ok: false, error: 'not found' }, 404);
      return resp404;
    } catch (err) {
      return jsonResponse({ ok: false, error: String(err?.message || err) }, 500);
    }
  }

  _isAdmin(request) {
    const token = this.env.ADMIN_TOKEN;
    if (!token) return false;
    const auth = request.headers.get('authorization') || '';
    if (auth === `Bearer ${token}`) return true;
    const x = request.headers.get('x-admin-token') || '';
    return x === token;
  }

  async _status() {
    const cfg = this._config();
    const addedTotal = Number(this._metaGet('added_total', '0')) || 0;
    const lastTs = Number(this._metaGet('last_ts', '0')) || 0;
    const lastRun = Number(this._metaGet('last_run_ms', '0')) || 0;
    const lastPublish = Number(this._metaGet('last_publish_ms', '0')) || 0;
    const msgCountRow = this.ctx.storage.sql.exec('SELECT COUNT(*) AS n FROM messages').toArray()[0];
    const contributors = this._getContributors();
    const now = nowMs();
    return {
      outTopic: cfg.outTopic,
      contribPrefix: cfg.contribPrefix,
      brokers: cfg.brokers,
      messages: Number(msgCountRow?.n || 0),
      addedTotal,
      lastTs,
      lastRunMs: lastRun,
      lastPublishMs: lastPublish,
      contributors: contributors.map(c => ({ id: c.id, fresh: !!c.fresh && (now - Number(c.seen_ms||0) <= OFFLINE_MS), seen_ms: c.seen_ms, player: c.player || '' })),
    };
  }

  async _publicKeyResponse() {
    // cannot derive from non-extractable imported key; return configured public key if present
    const pub = this.env.AGGREGATOR_PUBLIC_KEY || '';
    if (!pub) return jsonResponse({ ok: false, error: 'AGGREGATOR_PUBLIC_KEY não configurado (use openssl para derivar)' }, 404);
    return jsonResponse({ ok: true, publicKey: normalizePubKey(pub) });
  }

  async alarm() {
    try {
      await this._runCycle('alarm');
    } catch (err) {
      this._metaSet('last_error', String(err?.message || err));
    }
    await this._ensureAlarm();
  }

  async _ensureAlarm() {
    const current = await this.ctx.storage.getAlarm();
    if (current == null) {
      await this.ctx.storage.setAlarm(Date.now() + ALARM_MS);
    }
  }

  async _runCycle(reason) {
    const cfg = this._config();
    const t0 = nowMs();
    this._metaSet('last_run_ms', String(t0));
    this._metaSet('last_reason', reason);

    // 1) load state
    const items = this._loadMessages();
    const store = MergedStore.fromJSON({ items, addedTotal: Number(this._metaGet('added_total', items.length)) || items.length }, MAX_HISTORY_MESSAGES, DEDUPE_MS);
    const before = store.addedTotal;

    // 2) collect from brokers
    const contributors = this._getContributors();
    const keyCache = new Map(); // id -> CryptoKey
    for (const c of contributors) {
      try { keyCache.set(c.id, await importPublicKeySpkiBase64(c.pubkey)); } catch { /* ignore bad key */ }
    }

    const topics = [`${cfg.contribPrefix}/+`, `${cfg.contribPrefix}/+/history`];
    const collected = [];
    const brokerErrors = [];
    await Promise.all(cfg.brokers.map(async (brokerUrl, i) => {
      try {
        const res = await mqttCollect({
          url: brokerUrl,
          clientId: 'jade-agg-' + Math.random().toString(16).slice(2, 10),
          topics,
          collectMs: COLLECT_MS,
          timeoutMs: 10000,
        });
        for (const m of res.messages) collected.push(m);
      } catch (err) {
        brokerErrors.push(String(err?.message || err));
      }
    }));

    // 3) process collected messages
    let ignored = 0;
    const pending = [];
    for (const msg of collected) {
      try {
        const res = await this._parseIncoming(cfg, msg.topic, msg.payload, keyCache);
        if (res.msgs) pending.push(...res.msgs);
        ignored += res.ignored || 0;
      } catch {
        ignored++;
      }
    }
    const acceptedContribMsgs = pending.length > 0 ? store.ingestMany(pending).length : 0;

    const changed = store.addedTotal !== before;
    if (changed) {
      this._storeMessages(store.items, store.addedTotal);
    }

    // 4) publish snapshot/history if needed
    const lastPublish = Number(this._metaGet('last_publish_ms', '0')) || 0;
    const lastHistory = Number(this._metaGet('history_ts', '0')) || 0;
    const historyPublishedTotal = Number(this._metaGet('history_published_total', '0')) || 0;
    const age = t0 - lastPublish;
    const historyAge = t0 - lastHistory;
    const shouldPublish = changed || age >= HEARTBEAT_MS || reason === 'manual' || reason === 'bootstrap';
    const shouldPublishHistory = changed || historyAge >= (HEARTBEAT_MS * 5) || (store.addedTotal > historyPublishedTotal && historyAge >= HISTORY_PUBLISH_MS) || reason === 'manual' || reason === 'bootstrap';

    let published = false;
    let publishedHistory = false;
    let publishError = null;

    if (shouldPublish || shouldPublishHistory) {
      try {
        const privateKey = await this._getPrivateKey();
        const publishes = [];
        let snapshotTs = 0;
        let historyCount = 0;
        let historySize = 0;

        if (shouldPublishHistory) {
          const hist = await this._buildHistoryPayload(privateKey, store);
          publishes.push({ topic: cfg.outTopic + '/history', payload: hist.bytes, retain: true });
          historyCount = hist.count;
          historySize = hist.size;
          snapshotTs = hist.ts;
        }

        if (shouldPublish) {
          const histMeta = {
            ts: shouldPublishHistory ? (snapshotTs || nowMs()) : (Number(this._metaGet('history_ts', '0')) || 0),
            count: shouldPublishHistory ? historyCount : (Number(this._metaGet('history_count', '0')) || store.items.length),
            size: shouldPublishHistory ? historySize : (Number(this._metaGet('history_size', '0')) || 0),
          };
          const snap = await this._buildSnapshotPayload(privateKey, store, cfg, histMeta);
          publishes.push({ topic: cfg.outTopic, payload: snap.bytes, retain: true });
          snapshotTs = snap.ts;
        }

        // publish to all brokers (best effort)
        const pubResults = [];
        await Promise.all(cfg.brokers.map(async (brokerUrl) => {
          try {
            await mqttPublish({
              url: brokerUrl,
              clientId: 'jade-aggp-' + Math.random().toString(16).slice(2, 10),
              publishes,
              timeoutMs: 10000,
            });
            pubResults.push({ broker: brokerUrl, ok: true });
          } catch (err) {
            pubResults.push({ broker: brokerUrl, ok: false, error: String(err?.message || err) });
          }
        }));

        published = pubResults.some(r => r.ok);
        publishedHistory = published && shouldPublishHistory;
        if (published) {
          this._metaSet('last_publish_ms', String(nowMs()));
          this._metaSet('last_ts', String(snapshotTs || nowMs()));
          if (publishedHistory) {
            this._metaSet('history_ts', String(snapshotTs || nowMs()));
            this._metaSet('history_count', String(historyCount));
            this._metaSet('history_size', String(historySize));
            this._metaSet('history_published_total', String(store.addedTotal));
          }
        }
        this._metaSet('last_publish_result', JSON.stringify(pubResults));
      } catch (err) {
        publishError = String(err?.message || err);
        this._metaSet('last_error', publishError);
      }
    }

    return {
      reason,
      collected: collected.length,
      accepted: acceptedContribMsgs,
      ignored,
      changed,
      store: store.items.length,
      addedTotal: store.addedTotal,
      published,
      publishedHistory,
      brokerErrors,
      publishError,
    };
  }

  async _parseIncoming(cfg, topic, payloadBytes, keyCache) {
    if (!topic.startsWith(cfg.contribPrefix + '/')) return { ignored: 1 };
    const rest = topic.slice(cfg.contribPrefix.length + 1);
    let contribId = rest;
    if (rest.endsWith('/history')) { contribId = rest.slice(0, -'/history'.length); }
    if (!isValidId(contribId) || contribId.includes('/')) return { ignored: 1 };

    const contributor = this._getContributor(contribId);
    if (!contributor) return { ignored: 1 };

    if (payloadBytes.length > MAX_CONTRIB_BYTES) return { ignored: 1 };
    const signed = splitSigned(payloadBytes);
    if (!signed) return { ignored: 1 };

    let pubKey = keyCache.get(contribId);
    if (!pubKey) {
      pubKey = await importPublicKeySpkiBase64(contributor.pubkey);
      keyCache.set(contribId, pubKey);
    }
    const ok = await verifyPayload(pubKey, signed.sigB64, signed.data);
    if (!ok) return { ignored: 1 };

    let data = signed.data;
    data = await decodePayload(data);
    let obj;
    try { obj = JSON.parse(new TextDecoder().decode(data)); } catch { return { ignored: 1 }; }
    if (!obj || obj.v !== 1 || !Array.isArray(obj.msgs)) return { ignored: 1 };

    const msgs = obj.msgs.slice(0, MAX_CONTRIB_MESSAGES);

    // update contributor presence
    let fresh = !!(obj.status && obj.status.fresh);
    const ts = Number(obj.ts);
    if (Number.isFinite(ts) && ts > 0) {
      const age = nowMs() - ts;
      if (age > OFFLINE_MS) fresh = false;
    }
    const player = (obj.status && typeof obj.status.player === 'string') ? obj.status.player.slice(0, 64) : '';
    this._markContributorSeen(contribId, fresh, player);

    return { msgs, ignored: 0 };
  }

  _statusPayload(store, now, cfg) {
    const contributors = this._getContributors();
    const online = contributors.filter(c => !!c.fresh && (now - Number(c.seen_ms || 0) <= OFFLINE_MS));
    const names = [];
    for (const c of online) { if (c.player && !names.includes(c.player)) names.push(c.player); }
    let player = '';
    if (names.length > 0) {
      player = names.slice(0, 3).join(', ');
      if (names.length > 3) player += ` +${names.length - 3}`;
      this._metaSet('last_player', player);
    } else {
      player = this._metaGet('last_player', '') || '';
    }
    return { ok: true, fresh: online.length > 0, updated: now, player, probe: 'agregador-cf', contributors: online.length, msgs: store.items.length };
  }

  async _buildSnapshotPayload(privateKey, store, cfg, histMeta) {
    const now = nowMs();
    const lastTs = Number(this._metaGet('last_ts', '0')) || 0;
    const ts = Math.max(now, lastTs + 1);
    const status = this._statusPayload(store, ts, cfg);
    const obj = {
      v: 1,
      ts,
      status,
      exalted: computeExalted(store.items, 40),
      bosses: computeBosses(store.items, 80, 20),
      pvp: computePvp(store.items, 100, 30),
      history: { ts: Number(histMeta.ts || 0), count: Number(histMeta.count || 0), size: Number(histMeta.size || 0), max: MAX_HISTORY_MESSAGES },
      msgs: store.snapshot(MAX_MESSAGES),
    };
    const payload = new TextEncoder().encode(JSON.stringify(obj));
    const sig = await signPayload(privateKey, payload);
    const bytes = new TextEncoder().encode(sig + '\n');
    const full = new Uint8Array(bytes.length + payload.length);
    full.set(bytes, 0);
    full.set(payload, bytes.length);
    return { bytes: full, ts };
  }

  async _buildHistoryPayload(privateKey, store) {
    let msgs = store.items.map(m => ({ ...m }));
    let packed, count, ts;
    while (true) {
      ts = nowMs();
      const obj = { v: 1, kind: 'history', ts, msgs };
      const raw = new TextEncoder().encode(JSON.stringify(obj));
      packed = await gzip(raw);
      count = msgs.length;
      if (packed.length <= MAX_HISTORY_BYTES || msgs.length <= 1) break;
      msgs = msgs.slice(Math.max(1, Math.floor(msgs.length / 10)));
    }
    const sig = await signPayload(privateKey, packed);
    const prefix = new TextEncoder().encode(sig + '\n');
    const full = new Uint8Array(prefix.length + packed.length);
    full.set(prefix, 0);
    full.set(packed, prefix.length);
    return { bytes: full, ts, count, size: packed.length };
  }
}
