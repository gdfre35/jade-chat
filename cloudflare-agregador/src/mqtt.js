/**
 * Cliente MQTT 3.1.1 mínimo sobre WebSocket (para Cloudflare Workers/DO).
 */

const encoder = new TextEncoder();
const decoder = new TextDecoder();

function encodeVarint(n) {
  const out = [];
  do {
    let b = n % 128;
    n = Math.floor(n / 128);
    if (n > 0) b |= 128;
    out.push(b);
  } while (n > 0);
  return Uint8Array.from(out);
}

function encodeStr(s) {
  const bytes = encoder.encode(s);
  const out = new Uint8Array(2 + bytes.length);
  out[0] = (bytes.length >> 8) & 0xff;
  out[1] = bytes.length & 0xff;
  out.set(bytes, 2);
  return out;
}

function concat(...parts) {
  let len = 0;
  for (const p of parts) len += p.length;
  const out = new Uint8Array(len);
  let off = 0;
  for (const p of parts) { out.set(p, off); off += p.length; }
  return out;
}

function decodeVarint(buf, start) {
  let mult = 1;
  let value = 0;
  let i = start;
  while (i < buf.length) {
    const b = buf[i++];
    value += (b & 127) * mult;
    mult *= 128;
    if ((b & 128) === 0) return { value, next: i };
    if (i - start > 4) throw new Error('MQTT varint invalido');
  }
  return null;
}

function parsePackets(buffer) {
  const packets = [];
  let off = 0;
  while (off + 2 <= buffer.length) {
    const header = buffer[off];
    const lenInfo = decodeVarint(buffer, off + 1);
    if (!lenInfo) break;
    const total = lenInfo.next + lenInfo.value;
    if (buffer.length < total) break;
    packets.push({ type: header >> 4, flags: header & 0x0f, body: buffer.slice(lenInfo.next, total) });
    off = total;
  }
  return { packets, rest: buffer.slice(off) };
}

function buildConnect(clientId, keepalive = 120) {
  const vh = concat(encodeStr('MQTT'), Uint8Array.of(4, 0x02, (keepalive >> 8) & 0xff, keepalive & 0xff));
  const body = concat(vh, encodeStr(clientId));
  return concat(Uint8Array.of(0x10), encodeVarint(body.length), body);
}

function buildSubscribe(packetId, topics) {
  const parts = [Uint8Array.of((packetId >> 8) & 0xff, packetId & 0xff)];
  for (const t of topics) parts.push(encodeStr(t), Uint8Array.of(0x00));
  const body = concat(...parts);
  return concat(Uint8Array.of(0x82), encodeVarint(body.length), body);
}

function buildPublish(topic, payload, retain = true) {
  const topicBytes = encodeStr(topic);
  const body = concat(topicBytes, payload instanceof Uint8Array ? payload : encoder.encode(payload));
  return concat(Uint8Array.of(0x30 | (retain ? 1 : 0)), encodeVarint(body.length), body);
}

function buildDisconnect() { return Uint8Array.of(0xe0, 0x00); }

function parsePublish(flags, body) {
  if (body.length < 2) return null;
  const topicLen = (body[0] << 8) | body[1];
  if (body.length < 2 + topicLen) return null;
  const topic = decoder.decode(body.slice(2, 2 + topicLen));
  let pos = 2 + topicLen;
  const qos = (flags >> 1) & 3;
  let packetId = null;
  if (qos > 0) {
    if (body.length < pos + 2) return null;
    packetId = (body[pos] << 8) | body[pos + 1];
    pos += 2;
  }
  return { topic, payload: body.slice(pos), qos, packetId };
}

function openMqtt(url, clientId, timeoutMs) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url, ['mqtt']);
    ws.binaryType = 'arraybuffer';
    let buf = new Uint8Array(0);
    let settled = false;
    const timer = setTimeout(() => { if (!settled) { settled = true; try { ws.close(); } catch {} reject(new Error('mqtt timeout')); } }, timeoutMs);

    const api = {
      ws,
      send(bytes) { if (ws.readyState === WebSocket.OPEN) ws.send(bytes); },
      close() { clearTimeout(timer); try { if (ws.readyState === WebSocket.OPEN) this.send(buildDisconnect()); } catch {} try { ws.close(); } catch {} },
      onPacket: null,
    };

    ws.addEventListener('open', () => api.send(buildConnect(clientId, 120)));
    ws.addEventListener('message', (ev) => {
      const chunk = new Uint8Array(ev.data instanceof ArrayBuffer ? ev.data : new Uint8Array(ev.data));
      buf = concat(buf, chunk);
      const parsed = parsePackets(buf);
      buf = parsed.rest;
      for (const pkt of parsed.packets) {
        if (pkt.type === 2) {
          const rc = pkt.body.length > 1 ? pkt.body[1] : 255;
          clearTimeout(timer);
          if (rc !== 0) { settled = true; try { ws.close(); } catch {} reject(new Error('connack:' + rc)); return; }
          settled = true;
          resolve(api);
          return;
        }
        if (api.onPacket) api.onPacket(pkt);
      }
    });
    ws.addEventListener('error', () => { if (!settled) { settled = true; clearTimeout(timer); reject(new Error('ws error')); } });
    ws.addEventListener('close', () => { if (!settled) { settled = true; clearTimeout(timer); reject(new Error('ws closed')); } });
  });
}

export async function mqttCollect({ url, clientId, topics, collectMs = 4000, timeoutMs = 10000 }) {
  const messages = [];
  const api = await openMqtt(url, clientId, timeoutMs);
  return await new Promise((resolve) => {
    let done = false;
    const finish = (reason) => {
      if (done) return;
      done = true;
      api.close();
      resolve({ ok: true, reason, messages });
    };
    const hard = setTimeout(() => finish('timeout'), timeoutMs);
    api.onPacket = (pkt) => {
      if (pkt.type === 9) { // SUBACK
        setTimeout(() => { clearTimeout(hard); finish('collect'); }, collectMs);
      } else if (pkt.type === 3) {
        const msg = parsePublish(pkt.flags, pkt.body);
        if (msg) {
          messages.push({ topic: msg.topic, payload: msg.payload });
          if (msg.qos === 1 && msg.packetId != null) {
            api.send(Uint8Array.of(0x40, 0x02, (msg.packetId >> 8) & 0xff, msg.packetId & 0xff));
          }
        }
      }
    };
    if (topics.length > 0) api.send(buildSubscribe(1, topics));
    else { clearTimeout(hard); finish('no-topics'); }
  });
}

export async function mqttPublish({ url, clientId, publishes, timeoutMs = 10000 }) {
  const api = await openMqtt(url, clientId, timeoutMs);
  for (const p of publishes) api.send(buildPublish(p.topic, p.payload, p.retain !== false));
  // give the socket a moment to flush
  await new Promise((r) => setTimeout(r, 500));
  api.close();
  return { ok: true, count: publishes.length };
}
