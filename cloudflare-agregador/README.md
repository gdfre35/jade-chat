# Agregador no Cloudflare (Worker + Durable Object)

Esta versão roda o agregador no Cloudflare, sem VPS. Ela faz o mesmo papel do
`agregador.py`: recebe snapshots dos contribuidores (`/contrib/<id>`), confere a
assinatura de cada um, deduplica mensagens, recalcula Exalted/bosses/PvP e
publica um snapshot único assinado no tópico do site (`/state`).

> O site não precisa mudar (mesmo tópico e mesma chave pública), desde que você
> use a mesma chave privada do relay/agregador atual.

## Como funciona

- Um **Durable Object** (SQLite) guarda o estado (mensagens deduplicadas,
  contribuidores cadastrados, metadados).
- A cada ~30 s (alarm do DO) ele conecta nos brokers por **MQTT sobre
  WebSocket** (`wss://broker.hivemq.com:8884/mqtt` e
  `wss://broker.emqx.io:8084/mqtt`), assina `.../contrib/+` e
  `.../contrib/+/history`, coleta os snapshots retidos/novos por alguns
  segundos, ingere e publica o estado agregado.
- Um cron (a cada 5 min) é só backup para garantir que o DO esteja acordado.

Latência típica: até ~30 s (aceitável para este chat). O `agregador.py` (VPS) é
mais “tempo real”, mas este não precisa de máquina sempre ligada.

## Pré-requisitos

- Conta Cloudflare.
- Node.js + `npm` instalados.
- `wrangler` (CLI da Cloudflare).

Instalar/login (na sua máquina):

```bash
npm install -g wrangler
wrangler login
```

O `wrangler login` abre o navegador para você autorizar (OAuth) — não precisa
colar senha no terminal.

## Configurar

1. Entre na pasta:

```bash
cd cloudflare-agregador
```

2. Confira o tópico em `wrangler.toml` (`AGG_TOPIC`). Ele já está com o tópico
   atual do site.

3. Defina os segredos (NÃO commite estes valores):

```bash
# Chave privada que assina o tópico do site (a MESMA do relay atual).
# Aceita PEM PKCS1 ("BEGIN RSA PRIVATE KEY") ou PKCS8 ("BEGIN PRIVATE KEY").
wrangler secret put AGGREGATOR_PRIVATE_KEY
# (cole o conteúdo do ~/.jade-chat/relay-key.pem e finalize com Ctrl+D)

# Chave pública do agregador (base64 SPKI DER) — opcional, só para o endpoint /public-key.
wrangler secret put AGGREGATOR_PUBLIC_KEY
# (cole a saída de: python3 ../relay.py --print-key)

# Token de admin (protege /keys, /run, /bootstrap)
wrangler secret put ADMIN_TOKEN
# (invente um token longo e guarde)
```

> Para manter o site funcionando sem trocar `RELAY.pub`, use a chave privada do
> relay atual (`~/.jade-chat/relay-key.pem`). **Nunca compartilhe essa chave.**

## Deploy

```bash
wrangler deploy
```

Anote a URL do worker (ex.: `https://jade-chat-agregador.<sua-conta>.workers.dev`).

## Ativar o ciclo

Depois do deploy, faça um bootstrap (agenda o alarm do DO):

```bash
curl -X POST https://SEU-WORKER.workers.dev/bootstrap \
  -H "Authorization: Bearer SEU_ADMIN_TOKEN"
```

## Cadastrar contribuidores

Para cada PC amigo, pegue a chave pública com `./contribuir.sh key` (no PC
dele) e cadastre:

```bash
curl -X PUT https://SEU-WORKER.workers.dev/keys/casa \
  -H "Authorization: Bearer SEU_ADMIN_TOKEN" \
  --data-binary 'CHAVE_PUBLICA_BASE64_DO_CONTRIBUIDOR'
```

Listar:

```bash
curl https://SEU-WORKER.workers.dev/keys \
  -H "Authorization: Bearer SEU_ADMIN_TOKEN"
```

Remover:

```bash
curl -X DELETE https://SEU-WORKER.workers.dev/keys/casa \
  -H "Authorization: Bearer SEU_ADMIN_TOKEN"
```

## Ver status / forçar ciclo

```bash
curl https://SEU-WORKER.workers.dev/status
curl -X POST https://SEU-WORKER.workers.dev/run -H "Authorization: Bearer SEU_ADMIN_TOKEN"
```

## Migração (PC principal -> Cloudflare)

1. Faça o deploy e configure os segredos (usando a chave do relay atual).
2. Cadastre a chave do PC principal como contribuidor.
3. No PC principal: `./contribuir.sh start` (ele passa a publicar em
   `/contrib/<id>`).
4. Chame `/bootstrap`.
5. Confira o site e `/status`.

Rollback: `./contribuir.sh uninstall && ./relay.sh start` no PC.

## Observações

- O estado fica no Durable Object (SQLite). Não há banco externo.
- O agregador só aceita contribuidores cadastrados e com assinatura válida.
- O tópico MQTT continua público; a segurança é a assinatura RSA (igual ao
  sistema atual).
- Se quiser usar chave nova em vez da do relay atual, gere uma, publique a
  pública no `index.html` (`RELAY.pub`) e coloque a privada no secret.
