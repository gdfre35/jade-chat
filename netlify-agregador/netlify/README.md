# Agregador no Netlify (Functions + Blobs)

Esta versão roda o agregador no próprio site Netlify:

- `netlify/functions/agregador-scheduled.mjs`: roda a cada 1 minuto.
- `netlify/functions/agregador.mjs`: endpoint admin/status (`/agregador/*`).
- Estado salvo no **Netlify Blobs** (`jade-agregador`).

## Variáveis de ambiente (Netlify site settings)

- `AGGREGATOR_PRIVATE_KEY` = conteúdo do `~/.jade-chat/relay-key.pem` (mesma chave do site; NÃO compartilhar)
- `ADMIN_TOKEN` = token longo para proteger endpoints admin
- `AGG_TOPIC` = `jade/chat/f68d2b5dfe9b91346a90cf29/state` (opcional; já tem padrão)
- `AGG_CONTRIB_PREFIX` = `jade/chat/f68d2b5dfe9b91346a90cf29/contrib` (opcional)

## Deploy

O deploy por zip manual (API) **não** empacota Functions. Use Netlify CLI ou deploy ligado ao Git:

```bash
npm install
npx netlify login
npx netlify link   # selecione o site projectjadechat
npx netlify env:set AGGREGATOR_PRIVATE_KEY "$(cat ~/.jade-chat/relay-key.pem)"
npx netlify env:set ADMIN_TOKEN "SEU_TOKEN_LONGO"
npx netlify deploy --prod --dir=. --functions=netlify/functions
```

## Uso

```bash
# status
curl https://projectjadechat.netlify.app/agregador/status

# cadastrar contribuidor (chave pública do PC amigo)
curl -X PUT https://projectjadechat.netlify.app/agregador/keys/casa \
  -H "Authorization: Bearer SEU_TOKEN_LONGO" \
  --data-binary 'CHAVE_PUBLICA_BASE64'

# forçar ciclo
curl -X POST https://projectjadechat.netlify.app/agregador/run \
  -H "Authorization: Bearer SEU_TOKEN_LONGO"
```

Latência: até ~1 minuto (scheduled function).
