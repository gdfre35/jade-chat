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
