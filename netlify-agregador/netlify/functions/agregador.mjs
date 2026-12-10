// ===== crypto.js =====
import { webcrypto, createPrivateKey } from 'node:crypto';
const cryptoApi = globalThis.crypto || webcrypto;

function b64ToBytes(b64) { return new Uint8Array(Buffer.from(String(b64).replace(/\s+/g, ''), 'base64')); }
function bytesToB64(bytes) { return Buffer.from(bytes).toString('base64'); }
function pemToDer(pem) { return b64ToBytes(pem.replace(/-----[^-]+-----/g, '').replace(/\s+/g, '')); }

export async function importPrivateKey(pem) {
  pem = String(pem).trim();
  // Use Node crypto to parse PKCS1 or PKCS8 reliably, then export PKCS8 DER for WebCrypto.
  const keyObj = createPrivateKey(pem.includes('BEGIN') ? pem : Buffer.from(b64ToBytes(pem)));
  const pkcs8Der = keyObj.export({ type: 'pkcs8', format: 'der' });
  return await cryptoApi.subtle.importKey('pkcs8', pkcs8Der, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign']);
}
export async function importPublicKeySpkiBase64(b64) {
  const der = b64ToBytes(b64);
  return await cryptoApi.subtle.importKey('spki', der, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']);
}
export async function signPayload(privateKey, dataBytes) {
  const sig = await cryptoApi.subtle.sign('RSASSA-PKCS1-v1_5', privateKey, dataBytes);
  return bytesToB64(new Uint8Array(sig));
}
export async function verifyPayload(publicKey, sigB64, dataBytes) {
  try { const sig = b64ToBytes(sigB64); return await cryptoApi.subtle.verify('RSASSA-PKCS1-v1_5', publicKey, sig, dataBytes); }
  catch { return false; }
}
export function b64DecodeBytes(b64) { return b64ToBytes(b64); }

// ===== logic.js =====
const TAG_RE = /<[^>]+>/g;
const WS_RE = /\s+/g;

export const HIDDEN_SYSTEM_MESSAGES = new Set([
  "You got 1 Online Point",
  "It's raiiiining gifts!",
  "Help me, my child",
  "For this year... YOU are the gift",
  "Skill target is out of range.",
  "Returned to the spawn point.",
  "You cannot use /stuck while in combat, dead, or changing scenes.",
  "You need a Gift Key in your inventory.",
  "This gift reward belongs to its opener.",
]);

const HIDDEN_SYSTEM_MESSAGES_NORM = new Set([...HIDDEN_SYSTEM_MESSAGES].map(normalizeLoose));

function normalizeLoose(s) {
  return String(s || '').replace(/\u00a0/g, ' ').replace(/\u2019/g, "'").replace(WS_RE, ' ').trim();
}

export function stripTags(text) {
  return String(text || '').replace(TAG_RE, '');
}

export function textKey(text) {
  return normalizeLoose(stripTags(text));
}

export function isHiddenSystemMessage(text) {
  const key = normalizeLoose(stripTags(text));
  if (HIDDEN_SYSTEM_MESSAGES_NORM.has(key)) return true;
  const m = key.match(/^You got (\d+) Online Points?$/i);
  return !!m;
}

function stripChannel(text) {
  return text.replace(/^\[(?:Global|Party|Guild|Whisper|Local|Trade|System|Combat|Event|Area|World)\]\s*/i, '');
}

function isPlayerMessage(raw) {
  // "Nick: message" (but not system announcements)
  return /^[^:]{1,40}:\s+\S/.test(raw);
}

const EXALTED_RE = /^(.+?)\s+got\s+the\s+(?:(?:Jadeforged|Corrupted)\s+)?(Exalted\s+.+)$/i;
const BOSS_RE = /^(.+?)\s+(?:has been|was)\s+defeated\s+by\s+(.+)$/i;
const PVP_RE = /^(.+?)\s+defeated\s+(.+)$/i;

function cleanName(s) {
  s = normalizeLoose(s);
  s = s.replace(/^[\s:.-]+|[\s:.-]+$/g, '');
  return s.slice(0, 64);
}

export function parseExalted(text) {
  const raw = normalizeLoose(stripTags(text));
  if (!raw || isPlayerMessage(stripChannel(raw))) return null;
  const m = raw.match(EXALTED_RE);
  if (!m) return null;
  const nick = cleanName(m[1]);
  const item = cleanName(m[2]).replace(/^Exalted\s+/i, 'Exalted ');
  if (!nick || !item) return null;
  return { nick, item };
}

export function parseBoss(text) {
  const raw = normalizeLoose(stripTags(text));
  if (!raw || isPlayerMessage(stripChannel(raw))) return null;
  const m = raw.match(BOSS_RE);
  if (!m) return null;
  const boss = cleanName(m[1]);
  const killer = cleanName(m[2]);
  if (!boss || !killer) return null;
  return { boss, killer };
}

export function parsePvp(text) {
  const raw = normalizeLoose(stripTags(text));
  if (!raw || isPlayerMessage(stripChannel(raw))) return null;
  if (BOSS_RE.test(raw)) return null;
  const m = raw.match(PVP_RE);
  if (!m) return null;
  const killer = cleanName(m[1]);
  const victim = cleanName(m[2]);
  if (!killer || !victim || killer.toLowerCase() === victim.toLowerCase()) return null;
  return { killer, victim };
}

export class MergedStore {
  constructor(limit = 10000, dedupeMs = 15000) {
    this.limit = limit;
    this.dedupeMs = dedupeMs;
    this.items = [];
    this.addedTotal = 0;
    this._textIndex = new Map(); // key -> sorted array of timestamps
    this._sessionSeen = new Set();
  }

  static fromJSON(data, limit = 10000, dedupeMs = 15000) {
    const store = new MergedStore(limit, dedupeMs);
    const items = Array.isArray(data?.items) ? data.items : [];
    // rebuild from items in order
    for (const obj of items) store._insertCanonical(obj, false);
    store.addedTotal = Number(data?.addedTotal || store.items.length) || store.items.length;
    store._trim();
    return store;
  }

  toJSON() {
    return { items: this.items, addedTotal: this.addedTotal };
  }

  _isDuplicate(key, when) {
    const arr = this._textIndex.get(key);
    if (!arr || arr.length === 0) return false;
    // binary search for nearest
    let lo = 0, hi = arr.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] < when - this.dedupeMs) lo = mid + 1; else hi = mid; }
    return lo < arr.length && arr[lo] <= when + this.dedupeMs;
  }

  _indexAdd(key, when) {
    let arr = this._textIndex.get(key);
    if (!arr) { arr = []; this._textIndex.set(key, arr); }
    // insert sorted
    let lo = 0, hi = arr.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] < when) lo = mid + 1; else hi = mid; }
    arr.splice(lo, 0, when);
  }

  _canonical(obj) {
    const when = Number.isFinite(Number(obj?.t)) ? Math.trunc(Number(obj.t)) : 0;
    if (obj?.type === 'session') {
      const player = typeof obj.player === 'string' ? obj.player.trim().slice(0, 128) : '';
      if (!player) return null;
      const ident = `${player}\0${when}`;
      if (this._sessionSeen.has(ident)) return null;
      this._sessionSeen.add(ident);
      return { t: when, s: 0, type: 'session', player };
    }
    let text = typeof obj?.text === 'string' ? obj.text : null;
    if (!text) return null;
    if (isHiddenSystemMessage(text)) return null;
    if (text.length > 1200) text = text.slice(0, 1199) + '\u2026';
    const key = textKey(text);
    if (!key || this._isDuplicate(key, when)) return null;
    this._indexAdd(key, when);
    const s = Number.isFinite(Number(obj?.s)) && Number(obj.s) >= 0 ? Math.trunc(Number(obj.s)) : 0;
    return { t: when, s, text };
  }

  _insertCanonical(obj, countAsAdded = true) {
    const msg = this._canonical(obj);
    if (!msg) return null;
    // insert sorted by t
    let lo = 0, hi = this.items.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (this.items[mid].t <= msg.t) lo = mid + 1; else hi = mid; }
    this.items.splice(lo, 0, msg);
    if (countAsAdded) this.addedTotal++;
    return msg;
  }

  ingestMany(objects) {
    const accepted = [];
    if (!Array.isArray(objects)) return accepted;
    for (const obj of objects) {
      if (!obj || typeof obj !== 'object') continue;
      const msg = this._canonical(obj);
      if (msg) accepted.push(msg);
    }
    if (accepted.length === 0) return accepted;
    accepted.sort((a, b) => a.t - b.t);
    // merge sorted
    if (this.items.length === 0 || accepted[0].t >= this.items[this.items.length - 1].t) {
      this.items.push(...accepted);
    } else {
      const merged = [];
      let i = 0, j = 0;
      while (i < this.items.length && j < accepted.length) {
        if (this.items[i].t <= accepted[j].t) merged.push(this.items[i++]);
        else merged.push(accepted[j++]);
      }
      while (i < this.items.length) merged.push(this.items[i++]);
      while (j < accepted.length) merged.push(accepted[j++]);
      this.items = merged;
    }
    this.addedTotal += accepted.length;
    this._trim();
    return accepted;
  }

  _trim() {
    const overflow = this.items.length - this.limit;
    if (overflow <= 0) return;
    const removed = this.items.splice(0, overflow);
    // rebuild index fully (simple/safe; overflow is rare)
    this._textIndex.clear();
    this._sessionSeen.clear();
    for (const msg of this.items) {
      if (msg.type === 'session') this._sessionSeen.add(`${msg.player}\0${msg.t}`);
      else this._indexAdd(textKey(msg.text), msg.t);
    }
  }

  snapshot(count) {
    if (count <= 0) return [];
    return this.items.slice(-count).map((m) => ({ ...m }));
  }
}

export function computeExalted(items, limit = 40) {
  const out = [];
  let count = 0;
  for (const msg of items) {
    if (msg.type === 'session') continue;
    const e = parseExalted(msg.text);
    if (!e) continue;
    count++;
    out.push({ t: msg.t, nick: e.nick, item: e.item });
  }
  // Mais recentes (o site mostra a lista; manter compatível e útil).
  return { count, items: out.slice(-limit) };
}

export function computeBosses(items, maxBosses = 80, maxKillers = 20) {
  const bosses = new Map();
  let total = 0;
  for (const msg of items) {
    if (msg.type === 'session') continue;
    const e = parseBoss(msg.text);
    if (!e) continue;
    total++;
    const key = e.boss.toLowerCase();
    let rec = bosses.get(key);
    if (!rec) {
      rec = { name: e.boss, kills: 0, last: 0, lastKiller: '', killers: new Map() };
      bosses.set(key, rec);
    }
    rec.kills++;
    rec.last = msg.t;
    rec.lastKiller = e.killer;
    rec.killers.set(e.killer, (rec.killers.get(e.killer) || 0) + 1);
  }
  const list = [...bosses.values()].map((r) => {
    const killers = [...r.killers.entries()]
      .map(([nick, kills]) => ({ nick, kills }))
      .sort((a, b) => b.kills - a.kills || a.nick.localeCompare(b.nick))
      .slice(0, maxKillers);
    return { name: r.name, kills: r.kills, last: r.last, lastKiller: r.lastKiller, killers };
  }).sort((a, b) => b.kills - a.kills || b.last - a.last || a.name.localeCompare(b.name));
  return { kills: total, bosses: list.slice(0, maxBosses) };
}

export function computePvp(items, maxPlayers = 100, maxVictims = 30) {
  const players = new Map();
  let total = 0;
  for (const msg of items) {
    if (msg.type === 'session') continue;
    const e = parsePvp(msg.text);
    if (!e) continue;
    total++;
    const key = e.killer.toLowerCase();
    let rec = players.get(key);
    if (!rec) {
      rec = { name: e.killer, kills: 0, last: 0, lastVictim: '', victims: new Map() };
      players.set(key, rec);
    }
    rec.kills++;
    rec.last = msg.t;
    rec.lastVictim = e.victim;
    rec.victims.set(e.victim, (rec.victims.get(e.victim) || 0) + 1);
  }
  const list = [...players.values()].map((r) => {
    const victims = [...r.victims.entries()]
      .map(([nick, kills]) => ({ nick, kills }))
      .sort((a, b) => b.kills - a.kills || a.nick.localeCompare(b.nick))
      .slice(0, maxVictims);
    return { name: r.name, kills: r.kills, last: r.last, lastVictim: r.lastVictim, victims };
  }).sort((a, b) => b.kills - a.kills || b.last - a.last || a.name.localeCompare(b.name));
  return { kills: total, players: list.slice(0, maxPlayers) };
}

// ===== mqtt.js =====
import tls from 'node:tls';

function encodeVarint(n) {
  const out = [];
  do { let b = n % 128; n = Math.floor(n / 128); if (n > 0) b |= 128; out.push(b); } while (n > 0);
  return Buffer.from(out);
}
function encodeStr(s) {
  const b = Buffer.from(String(s), 'utf8');
  const out = Buffer.alloc(2 + b.length);
  out.writeUInt16BE(b.length, 0);
  b.copy(out, 2);
  return out;
}
function bbconcat(...parts) { return Buffer.bconcat(parts.map((p) => Buffer.from(p))); }
function parsePackets(buffer) {
  const packets = [];
  let off = 0;
  while (off + 2 <= buffer.length) {
    let mult = 1, value = 0, i = off + 1, lenDone = false;
    while (i < buffer.length) {
      const b = buffer[i++]; value += (b & 127) * mult; mult *= 128;
      if ((b & 128) === 0) { lenDone = true; break; }
      if (i - (off + 1) > 4) throw new Error('mqtt varint');
    }
    if (!lenDone) break;
    const total = i + value;
    if (total > buffer.length) break;
    packets.push({ type: buffer[off] >> 4, flags: buffer[off] & 0x0f, body: buffer.slice(i, total) });
    off = total;
  }
  return { packets, rest: buffer.slice(off) };
}
function buildConnect(clientId, keepalive = 120) {
  const vh = bconcat(encodeStr('MQTT'), Buffer.from([4, 0x02, (keepalive >> 8) & 0xff, keepalive & 0xff]));
  const body = bconcat(vh, encodeStr(clientId));
  return bconcat(Buffer.from([0x10]), encodeVarint(body.length), body);
}
function buildSubscribe(packetId, topics) {
  const parts = [Buffer.from([(packetId >> 8) & 0xff, packetId & 0xff])];
  for (const t of topics) parts.push(encodeStr(t), Buffer.from([0x00]));
  const body = bconcat(...parts);
  return bconcat(Buffer.from([0x82]), encodeVarint(body.length), body);
}
function buildPublish(topic, payload, retain = true) {
  const topicBytes = encodeStr(topic);
  const body = bconcat(topicBytes, Buffer.from(payload));
  return bconcat(Buffer.from([0x30 | (retain ? 1 : 0)]), encodeVarint(body.length), body);
}
function buildDisconnect() { return Buffer.from([0xe0, 0x00]); }
function parsePublish(flags, body) {
  if (body.length < 2) return null;
  const topicLen = body.readUInt16BE(0);
  if (body.length < 2 + topicLen) return null;
  const topic = body.slice(2, 2 + topicLen).toString('utf8');
  let pos = 2 + topicLen;
  const qos = (flags >> 1) & 3;
  let packetId = null;
  if (qos > 0) {
    if (body.length < pos + 2) return null;
    packetId = body.readUInt16BE(pos); pos += 2;
  }
  return { topic, payload: body.slice(pos), qos, packetId };
}

function connectTls(host, port, timeoutMs) {
  return new Promise((resolve, reject) => {
    const socket = tls.connect({ host, port, servername: host, rejectUnauthorized: true });
    const timer = setTimeout(() => { socket.destroy(); reject(new Error('mqtt connect timeout')); }, timeoutMs);
    socket.once('secureConnect', () => { clearTimeout(timer); resolve(socket); });
    socket.once('error', (err) => { clearTimeout(timer); reject(err); });
  });
}

async function mqttCollect({ host, port = 8883, clientId, topics, collectMs = 4000, timeoutMs = 10000 }) {
  const socket = await connectTls(host, port, timeoutMs);
  const messages = [];
  return await new Promise((resolve) => {
    let buf = Buffer.alloc(0);
    let done = false;
    let collectTimer = null;
    const finish = (reason) => {
      if (done) return; done = true;
      clearTimeout(hard); if (collectTimer) clearTimeout(collectTimer);
      try { socket.write(buildDisconnect()); } catch {}
      try { socket.destroy(); } catch {}
      resolve({ ok: true, reason, messages });
    };
    const hard = setTimeout(() => finish('timeout'), timeoutMs);
    socket.on('data', (chunk) => {
      buf = Buffer.bconcat([buf, chunk]);
      const parsed = parsePackets(buf); buf = parsed.rest;
      for (const pkt of parsed.packets) {
        if (pkt.type === 2) { // CONNACK
          const rc = pkt.body.length > 1 ? pkt.body[1] : 255;
          if (rc !== 0) { finish('connack:' + rc); return; }
          if (topics.length > 0) socket.write(buildSubscribe(1, topics));
          else finish('no-topics');
        } else if (pkt.type === 9) { // SUBACK
          collectTimer = setTimeout(() => finish('collect'), collectMs);
        } else if (pkt.type === 3) {
          const msg = parsePublish(pkt.flags, pkt.body);
          if (msg) {
            messages.push({ topic: msg.topic, payload: Buffer.from(msg.payload) });
            if (msg.qos === 1 && msg.packetId != null) {
              socket.write(Buffer.from([0x40, 0x02, (msg.packetId >> 8) & 0xff, msg.packetId & 0xff]));
            }
          }
        }
      }
    });
    socket.on('error', () => finish('error'));
    socket.on('close', () => finish('close'));
    socket.write(buildConnect(clientId, 120));
  });
}

async function mqttPublish({ host, port = 8883, clientId, publishes, timeoutMs = 10000 }) {
  const socket = await connectTls(host, port, timeoutMs);
  return await new Promise((resolve, reject) => {
    let buf = Buffer.alloc(0);
    let done = false;
    const finish = (ok, err) => {
      if (done) return; done = true; clearTimeout(hard);
      try { socket.write(buildDisconnect()); } catch {}
      try { socket.destroy(); } catch {}
      if (ok) resolve({ ok: true, count: publishes.length }); else resolve({ ok: false, error: err });
    };
    const hard = setTimeout(() => finish(false, 'timeout'), timeoutMs);
    socket.on('data', (chunk) => {
      buf = Buffer.bconcat([buf, chunk]);
      const parsed = parsePackets(buf); buf = parsed.rest;
      for (const pkt of parsed.packets) {
        if (pkt.type === 2) {
          const rc = pkt.body.length > 1 ? pkt.body[1] : 255;
          if (rc !== 0) { finish(false, 'connack:' + rc); return; }
          for (const p of publishes) socket.write(buildPublish(p.topic, Buffer.from(p.payload), p.retain !== false));
          setTimeout(() => finish(true), 500);
        }
      }
    });
    socket.on('error', (err) => finish(false, String(err?.message || err)));
    socket.on('close', () => { if (!done) finish(false, 'closed'); });
    socket.write(buildConnect(clientId, 120));
  });
}

export { mqttCollect, mqttPublish };

// ===== core.js =====
import { gzipSync, gunzipSync } from 'node:zlib';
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
function adminDebug() {
  const t = process.env.ADMIN_TOKEN || '';
  return { adminTokenConfigured: !!t, adminTokenLength: t.length };
}

export default async (request) => {
  const url = new URL(request.url);
  const raw = url.pathname;
  const path = (raw.replace(/^\/.netlify\/functions\/agregador/, '').replace(/^\/agregador/, '') || '/');
  const method = request.method.toUpperCase();
  try {
    if (method === 'GET' && (path === '/' || path === '/status')) return json(await getStatus(process.env));
    if (method === 'POST' && (path === '/run' || path === '/bootstrap')) {
      if (!isAdmin(request)) return json({ ok: false, error: 'unauthorized', ...adminDebug() }, 401);
      return json(await runAggregator(process.env, { reason: path === '/bootstrap' ? 'bootstrap' : 'manual' }));
    }
    if (path === '/keys' && method === 'GET') {
      if (!isAdmin(request)) return json({ ok: false, error: 'unauthorized', ...adminDebug() }, 401);
      return json(await listContributorKeys(process.env));
    }
    if (path.startsWith('/keys/')) {
      if (!isAdmin(request)) return json({ ok: false, error: 'unauthorized', ...adminDebug() }, 401);
      const id = decodeURIComponent(path.slice('/keys/'.length));
      if (method === 'PUT' || method === 'POST') return json(await addContributorKey(process.env, id, await request.text()));
      if (method === 'DELETE') return json(await removeContributorKey(process.env, id));
    }
    return json({ ok: false, error: 'not found' }, 404);
  } catch (err) {
    return json({ ok: false, error: String(err?.message || err) }, 500);
  }
};

export const config = {
  path: ['/agregador', '/agregador/*'],
};
