# Agregador de sondas

O agregador permite que **vários PCs** capturem o chat ao mesmo tempo e que o
site continue recebendo mensagens **mesmo quando o PC principal desliga**.

Cada PC roda a sonda + um relay em *modo contribuidor*. O agregador fica em uma
máquina sempre ligada (VPS barata ou Oracle Always Free), assina os tópicos dos
contribuidores, confere as assinaturas, remove duplicatas e publica **um único
snapshot assinado** no tópico que o site já usa.

O site publicado **não precisa de nenhuma alteração**.

```
PC A (jogo + sonda + relay) ─┐
PC B (jogo + sonda + relay) ─┼─→ broker MQTT ─→ AGREGADOR ─→ tópico do site
PC C ...                     ─┘   (contrib)      (VPS)         │
                                                               └─→ site no Netlify
```

## Por que precisa do agregador

O site assina **um** tópico e confia em **uma** chave. Se três PCs publicassem
direto no mesmo tópico:

- o último snapshot sobrescreveria os outros;
- o mesmo chat global apareceria duplicado (cada sonda captura a mesma linha);
- o histórico e os ranks divergiriam;
- qualquer um com a chave conseguiria publicar no lugar do site.

O agregador resolve isso ficando como o **único publicador** do tópico do site.

## Como funciona

1. Cada contribuidor publica com a **própria chave** em
   `<base>/contrib/<id>` (snapshot) e `<base>/contrib/<id>/history`
   (histórico comprimido).
2. O agregador assina os dois tópicos nos dois brokers públicos
   (`broker.hivemq.com` e `broker.emqx.io`).
3. Para cada pacote, ele confere a assinatura RSA-SHA256 com a chave pública
   cadastrada em `contributors.json`. Contribuidor sem chave ou com assinatura
   inválida é ignorado.
4. As mensagens são unificadas por texto normalizado (sem tags de cor, espaços
   repetidos etc.) e por uma janela de tempo (`JADE_AGG_DEDUPE_MS`, padrão 15 s).
   A mesma linha vista por duas sondas entra **uma vez só**.
5. O horário canônico é o da primeira sonda que viu a mensagem e **nunca muda**.
   É isso que faz o site reconhecer a mesma mensagem ao mesclar snapshot e
   histórico.
6. Os ranks de **Exalted**, **bosses** e **PvP** são recalculados a partir das
   mensagens únicas — não somando os ranks individuais de cada PC (o que
   contaria a mesma morte várias vezes).
7. O agregador publica `<base>/state` e `<base>/state/history` assinados com a
   chave do site, exatamente no formato que o `index.html` já valida.

## Requisitos

- Python 3.10+ e OpenSSL (`python3`, `openssl`) na máquina do agregador.
- Uma máquina sempre ligada com acesso à internet. **Não precisa de GPU, jogo
  nem tela.** 1 vCPU e 512 MB bastam.
- Os arquivos `agregador.py`, `agregador.sh` e `relay.py` do projeto.
- As chaves públicas dos contribuidores.

> **Opção Cloudflare (sem VPS):** existe uma versão Worker + Durable Object em
> `cloudflare-agregador/` (veja o README dela). Ela usa MQTT por WebSocket e
> alarm do DO (latência ~30 s), sem precisar de máquina sempre ligada.
>
> **Opção Netlify (mesmo site):** existe uma versão em `netlify-agregador/` (e
> os mesmos arquivos foram preparados em `/home/pc/Downloads/jade-site/`) usando
> Netlify Scheduled Function + Blobs (latência ~1 min). Precisa deploy via
> Netlify CLI/Git (o deploy por zip manual não empacota Functions).

## Passo a passo

### 1. Preparar a máquina do agregador

Exemplos de onde rodar:

- **Oracle Cloud Always Free** (VM ARM ou AMD micro);
- uma VPS de US$ 4–6/mês;
- qualquer máquina que fique ligada 24/7.

No Debian/Ubuntu:

```bash
sudo apt update
sudo apt install -y python3 openssl
```

Copie para a máquina (ou clone o repositório) e entre na pasta:

```bash
git clone https://github.com/gdfre35/jade-chat.git
cd jade-chat
chmod +x agregador.py agregador.sh relay.py
```

### 2. Usar a mesma chave do site (recomendado)

O site valida a assinatura com a chave pública que está em `RELAY.pub` no
`index.html`. Para **não precisar alterar o site**, copie a chave privada que
o relay já usa no PC principal:

```bash
# no PC principal
scp ~/.jade-chat/relay-key.pem usuario@vps:~/.jade-chat/agregador/agregador-key.pem
```

Na VPS:

```bash
mkdir -p ~/.jade-chat/agregador
chmod 700 ~/.jade-chat/agregador
chmod 600 ~/.jade-chat/agregador/agregador-key.pem
```

Se preferir gerar uma chave nova no agregador:

```bash
./agregador.py --print-key
```

…e troque `RELAY.pub` no `index.html` pela chave mostrada, republicando o site.

> A chave privada fica **somente** no agregador. Nunca a envie para os
> contribuidores.

### 3. Cadastrar os contribuidores

Em cada PC que vai contribuir, rode:

```bash
./contribuir.sh key
```

Ele mostra o id do contribuidor e a chave pública. Envie a chave para quem
administra o agregador. Na VPS:

```bash
./agregador.py --add-key casa 'MIIBIjANBgkqhkiG9w0BAQEF...'
./agregador.py --add-key amigo 'MIIBIjANBgkqhkiG9w0BAQEF...'
./agregador.py --list-keys
```

O arquivo fica em `~/.jade-chat/agregador/contributors.json`. O agregador
recarrega o arquivo sozinho quando ele muda (não precisa reiniciar).

### 4. Subir o agregador

Teste rápido em primeiro plano:

```bash
./agregador.sh run
```

Se aparecer `agregador conectado`, os contribuidores cadastrados e o histórico,
pare com `Ctrl+C` e suba em segundo plano:

```bash
./agregador.sh start
./agregador.sh status
tail -f ~/.jade-chat/agregador/agregador.log
```

### 5. Ligar cada PC como contribuidor

No PC do jogo:

```bash
./contribuir.sh start
```

Isso grava `~/.jade-chat/relay.env` com o tópico e a chave do contribuidor e
inicia o relay. O keeper, o autostart e o `jogar-com-chat.sh` passam a usar esse
mesmo modo automaticamente.

Conferir:

```bash
./contribuir.sh status
tail -f ~/.jade-chat/relay.log
```

Para voltar a publicar direto no site (sem agregador):

```bash
./contribuir.sh uninstall
./relay.sh start
```

> Enquanto o agregador não estiver no ar, o site fica sem mensagens novas dos
> PCs em modo contribuidor. O histórico publicado continua retido no broker.

### 6. Deixar o agregador sempre rodando (systemd)

Crie `/etc/systemd/system/jade-agregador.service`:

```ini
[Unit]
Description=Agregador do chat do Project Jade
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=jade
WorkingDirectory=/home/jade/jade-chat
ExecStart=/usr/bin/python3 /home/jade/jade-chat/agregador.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jade-agregador
sudo systemctl status jade-agregador
journalctl -u jade-agregador -f
```

## Migração do relay único para o agregador

Ordem segura, sem derrubar o site por muito tempo:

1. Cadastre a chave do PC principal no agregador (`--add-key`).
2. Suba o agregador na VPS.
3. No PC principal, rode `./contribuir.sh start` (o relay direto para e o
   contribuidor começa).
4. Em poucos segundos o agregador recebe o snapshot retido, junta o histórico e
   publica no tópico do site.
5. Confira o site: “Sonda online”, mensagens novas, Exalted/bosses/PvP.
6. Repita o passo 3 nos PCs dos amigos.

Se algo der errado, `./contribuir.sh uninstall && ./relay.sh start` volta ao
modelo antigo imediatamente.

## Comandos úteis

```bash
./agregador.py --print-key           # chave pública do agregador
./agregador.py --add-key ID CHAVE    # cadastra/atualiza um contribuidor
./agregador.py --list-keys           # lista ids cadastrados
./agregador.py --once --seconds 8    # processa o retido, publica e sai
./agregador.sh start|stop|status|run
```

## Variáveis de ambiente

| Variável | Padrão | Uso |
|---|---|---|
| `JADE_AGG_DIR` | `~/.jade-chat/agregador` | pasta de dados do agregador |
| `JADE_AGG_TOPIC` | tópico público do site | tópico de saída (o que o site assina) |
| `JADE_AGG_CONTRIB_PREFIX` | `<base>/contrib` | prefixo dos tópicos dos contribuidores |
| `JADE_AGG_KEY` | `$DIR/agregador-key.pem` | chave privada que assina o site |
| `JADE_AGG_CONTRIBUTORS` | `$DIR/contributors.json` | chaves públicas autorizadas |
| `JADE_AGG_DEDUPE_MS` | `15000` | janela para juntar a mesma mensagem |
| `JADE_AGG_OFFLINE_MS` | `150000` | tempo sem sinal para considerar offline |
| `JADE_AGG_HISTORY_MAX` | `10000` | máximo de mensagens no histórico |
| `JADE_AGG_HISTORY_BYTES` | `850000` | teto do pacote comprimido |
| `JADE_AGG_DEBUG` | `0` | log detalhado |

No PC contribuidor, o `contribuir.sh` usa:

| Variável | Padrão | Uso |
|---|---|---|
| `JADE_RELAY_ENV` | `~/.jade-chat/relay.env` | arquivo que ativa o modo contribuidor |
| `JADE_SITE_TOPIC` | tópico público do site | base para montar `<base>/contrib/<id>` |
| `JADE_CONTRIB_ID` | hostname | id do contribuidor |
| `JADE_CHAT_KEY` | `~/.jade-chat/contrib-key.pem` | chave privada do contribuidor |

## Segurança e privacidade

- **O broker é público.** Qualquer um pode ler os tópicos. A assinatura RSA
  garante que o site só aceita o que foi assinado pela chave do agregador.
- **Não distribua a chave privada do agregador.** Ela é o que impede alguém de
  forjar o chat no site.
- Cada contribuidor tem a **própria chave**. Se um PC for comprometido, remova
  a chave dele do `contributors.json` (o agregador recarrega sozinho).
- A sonda lê **o que o personagem vê** — inclusive sussurros e conversas de
  grupo. Se isso for um problema, combine com os contribuidores de só publicar
  quando estiverem em área pública ou adapte o relay para filtrar canais.
- Distribuir a injeção da sonda pode violar os termos do jogo. Cada participante
  decide se quer assumir esse risco.
- O `contributors.json` contém apenas chaves públicas; pode ficar no servidor
  sem segredo. O `agregador-key.pem` deve ficar com permissão `600`.

## Limitações

- O agregador é um ponto único: se a VPS cair, o site para de receber mensagens
  novas (o histórico retido continua).
- Relógios muito diferentes entre os PCs podem duplicar mensagens. Mantenha o
  NTP ativo; se precisar, aumente `JADE_AGG_DEDUPE_MS`.
- O histórico publicado continua limitado a 10.000 mensagens e ao teto do
  broker (o agregador descarta as mais antigas para caber).
- O site não soma ranks de servidores diferentes: mensagens com o mesmo texto
  vindas de shards diferentes são tratadas como o mesmo evento.
- Contribuidores precisam estar com a **mesma versão do jogo/sonda**; um patch
  pode quebrar a leitura em um PC e não no outro.

## Diagnóstico

```bash
tail -f ~/.jade-chat/agregador/agregador.log
./agregador.sh status
./agregador.py --list-keys
```

- **“contribuidor X sem chave cadastrada”**: rode `--add-key` com a chave que o
  `./contribuir.sh key` mostrou.
- **“assinatura invalida”**: a chave cadastrada não corresponde à chave com que
  o PC está publicando. Gere/cadastre de novo.
- **Site sem mensagens novas**: confira se o agregador está rodando, se os
  contribuidores estão publicando (`./contribuir.sh status`) e se o tópico em
  `JADE_AGG_TOPIC` é o mesmo do `index.html`.
- **“Jogo fechado” mesmo com alguém online**: o contribuidor só publica
  heartbeat a cada 60 s; aguarde ou confira o `status.json` da sonda.
