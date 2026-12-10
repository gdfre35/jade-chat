import { webcrypto } from 'node:crypto';
const cryptoApi = globalThis.crypto || webcrypto;

function b64ToBytes(b64) { return new Uint8Array(Buffer.from(String(b64).replace(/\s+/g, ''), 'base64')); }
function bytesToB64(bytes) { return Buffer.from(bytes).toString('base64'); }
function pemToDer(pem) { return b64ToBytes(pem.replace(/-----[^-]+-----/g, '').replace(/\s+/g, '')); }
function concat(...parts) { const len = parts.reduce((n,p)=>n+p.length,0); const out = new Uint8Array(len); let o=0; for(const p of parts){out.set(p,o); o+=p.length;} return out; }
function derLen(n){ if(n<128) return Uint8Array.of(n); const bytes=[]; let v=n; while(v>0){bytes.unshift(v&255); v>>=8;} return Uint8Array.of(0x80|bytes.length,...bytes); }
function derSeq(...parts){ let len=0; for(const p of parts) len+=p.length; return concat(Uint8Array.of(0x30), derLen(len), ...parts); }
function derInt0(){ return Uint8Array.of(0x02,0x01,0x00); }
function derNull(){ return Uint8Array.of(0x05,0x00); }
function derOidRsaEncryption(){ return Uint8Array.of(0x06,0x09,0x2a,0x86,0x48,0x86,0xf7,0x0d,0x01,0x01,0x01); }
function derOctetString(inner){ return concat(Uint8Array.of(0x04), derLen(inner.length), inner); }
function pkcs1PemToPkcs8Der(pem){ const der=pemToDer(pem); const algId=derSeq(derOidRsaEncryption(), derNull()); return derSeq(derInt0(), algId, derOctetString(der)); }

export async function importPrivateKey(pem) {
  pem = String(pem).trim();
  let der;
  if (pem.includes('BEGIN RSA PRIVATE KEY')) der = pkcs1PemToPkcs8Der(pem);
  else if (pem.includes('BEGIN PRIVATE KEY')) der = pemToDer(pem);
  else der = b64ToBytes(pem);
  return await cryptoApi.subtle.importKey('pkcs8', der, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign']);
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
