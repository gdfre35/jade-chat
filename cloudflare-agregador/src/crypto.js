const encoder = new TextEncoder();

function b64ToBytes(b64) {
  const bin = atob(b64.replace(/\s+/g, ''));
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function bytesToB64(bytes) {
  let s = '';
  for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
  return btoa(s);
}

function pemToDer(pem) {
  const b64 = pem.replace(/-----[^-]+-----/g, '').replace(/\s+/g, '');
  return b64ToBytes(b64);
}

function derToPem(der, label) {
  const b64 = bytesToB64(der);
  const lines = b64.match(/.{1,64}/g) || [b64];
  return `-----BEGIN ${label}-----\n${lines.join('\n')}\n-----END ${label}-----\n`;
}

// ASN.1 DER helpers for wrapping PKCS1 -> PKCS8
function derLen(n) {
  if (n < 128) return Uint8Array.of(n);
  const bytes = [];
  let v = n;
  while (v > 0) { bytes.unshift(v & 0xff); v >>= 8; }
  return Uint8Array.of(0x80 | bytes.length, ...bytes);
}
function derSeq(...parts) {
  let len = 0; for (const p of parts) len += p.length;
  return concat(Uint8Array.of(0x30), derLen(len), ...parts);
}
function derInt0() { return Uint8Array.of(0x02, 0x01, 0x00); }
function derNull() { return Uint8Array.of(0x05, 0x00); }
function derOidRsaEncryption() { return Uint8Array.of(0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01); }
function derOctetString(inner) { return concat(Uint8Array.of(0x04), derLen(inner.length), inner); }
function concat(...parts) {
  let len = 0; for (const p of parts) len += p.length;
  const out = new Uint8Array(len); let off = 0;
  for (const p of parts) { out.set(p, off); off += p.length; }
  return out;
}

function pkcs1PemToPkcs8Der(pem) {
  const der = pemToDer(pem);
  // wrap RSAPrivateKey (PKCS1) into PrivateKeyInfo (PKCS8)
  const algId = derSeq(derOidRsaEncryption(), derNull());
  return derSeq(derInt0(), algId, derOctetString(der));
}

export async function importPrivateKey(pem) {
  pem = pem.trim();
  let der;
  let format;
  if (pem.includes('BEGIN RSA PRIVATE KEY')) {
    der = pkcs1PemToPkcs8Der(pem);
    format = 'pkcs8';
  } else if (pem.includes('BEGIN PRIVATE KEY')) {
    der = pemToDer(pem);
    format = 'pkcs8';
  } else {
    // assume raw base64 PKCS8 DER
    der = b64ToBytes(pem);
    format = 'pkcs8';
  }
  return await crypto.subtle.importKey(
    format,
    der,
    { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' },
    false,
    ['sign']
  );
}

export async function importPublicKeySpkiBase64(b64) {
  const der = b64ToBytes(b64);
  return await crypto.subtle.importKey(
    'spki',
    der,
    { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' },
    false,
    ['verify']
  );
}

export async function signPayload(privateKey, dataBytes) {
  const sig = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', privateKey, dataBytes);
  return bytesToB64(new Uint8Array(sig));
}

export async function verifyPayload(publicKey, sigB64, dataBytes) {
  try {
    const sig = b64ToBytes(sigB64);
    return await crypto.subtle.verify('RSASSA-PKCS1-v1_5', publicKey, sig, dataBytes);
  } catch {
    return false;
  }
}

export function b64EncodeBytes(bytes) { return bytesToB64(bytes); }
export function b64DecodeBytes(b64) { return b64ToBytes(b64); }
