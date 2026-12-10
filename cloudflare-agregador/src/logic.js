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
