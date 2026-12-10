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
