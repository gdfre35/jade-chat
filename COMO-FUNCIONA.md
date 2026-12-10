# Como funciona a sonda e o envio para o site

Este documento explica o fluxo real usado pelo projeto: captura do chat no cliente do Project Jade, publicação pelo relay e exibição no site.

## Visão geral

```text
Project Jade (Wine)
  -> sonda jade_chat_probe.so (LD_PRELOAD, somente leitura)
    -> ~/.jade-chat/messages.jsonl  (mensagens novas, NDJSON)
    -> ~/.jade-chat/status.json     (estado da sonda/personagem)

relay.py (no PC)
  -> lê messages.jsonl + status.json
  -> calcula Exalted / Bosses / PvP
  -> monta snapshot JSON
  -> assina com RSA-SHA256 (chave privada local)
  -> publica por MQTT/TLS no broker público (retained)

Site (Netlify)
  -> conecta por WebSocket MQTT (WSS) no broker
  -> recebe o snapshot retido
  -> verifica a assinatura RSA com a chave pública embutida
  -> renderiza chat + Exalted + Bosses + PvP
  -> (sob demanda) baixa histórico completo comprimido
```

Com vários PCs, entra o agregador no meio (o site continua igual):

```text
PC A (sonda + relay contribuidor) ─┐
PC B (sonda + relay contribuidor) ─┼─ broker MQTT ─→ agregador.py (VPS) ─→ tópico do site
PC C ...                           ─┘                    │
                                              verifica assinaturas
                                              deduplica + recalcula ranks
                                              assina com a chave do site
```

Nada é enviado ao servidor do jogo. A sonda só lê dados que o próprio cliente já recebeu.

## 1) Sonda (`sonda/jade_chat_probe.c`)

### Como entra no jogo
- O launcher abre o jogo com `LD_PRELOAD` apontando para `jade_chat_probe.so`.
- O script `sonda/jogar-com-chat.sh` copia a sonda para um caminho seguro (`~/.jade-chat/jade_chat_probe.so`) e exporta as variáveis de ambiente.
- Também existe modo `--attach` (injeção em processo já aberto), quando usado manualmente.

### O que ela lê
A sonda usa a API IL2CPP do Unity para encontrar objetos do jogo em memória:
- jogador local (`NetworkClient.localPlayer` / `SimpleMove` / `NetworkIdentity`);
- componente `PlayerChat` do jogador;
- histórico do chat (`PlayerChat.history`, fila de strings) e campos auxiliares (`HistoryText`/`Version` como fallback).

Ela não altera estado do jogo: apenas lê campos.

### Como detecta mensagens novas
- A cada ciclo (poll), lê o snapshot atual do histórico.
- Compara com o snapshot anterior.
- Descobre o sufixo novo (linhas que entraram no fim da fila) e emite só o que é novo.
- Quando detecta troca de sessão/personagem, grava um marcador de sessão.

### O que grava em disco
Em `~/.jade-chat/` (ou caminhos configurados por env):

- `messages.jsonl` (NDJSON, 1 JSON por linha):
  - sessão: `{"t":..., "s":..., "type":"session", "player":"..."}`
  - mensagem: `{"t":..., "s":..., "h":..., "text":"..."}`
  - `t` = timestamp ms, `s` = id de sessão, `h` = hash da linha.

- `status.json`:
  - `ok/fresh` (sonda viu jogador/chat)
  - `updated` (timestamp ms)
  - `player` (nome do personagem)
  - `lines`/`version`

O relay usa `status.json` para mostrar “Sonda online / Jogo fechado”.

## 2) Relay (`relay.py`)

### O que ele faz
O relay roda no PC e transforma os arquivos locais em um feed público assinado.

- Lê `messages.jsonl` de forma incremental (não relê tudo sempre).
- Lê `status.json`.
- Reconstrói/atualiza contadores persistentes:
  - `exalted.json` (drops Exalted)
  - `bosses.json` (mortes de boss)
  - `pvp.json` (kills PvP)
- Publica snapshots no MQTT.

### Detecção por chat
O relay detecta eventos pelo texto do chat (após remover tags/canais):

- **Exalted**: `nick got the Exalted ...`
- **Boss**: `Boss has been defeated by Nick` / `was defeated by`
- **PvP**: `Jogador defeated Jogador`

Regras de segurança básicas:
- ignora linhas que parecem digitadas por jogador (`nick: ...`) para evitar forjar anúncio;
- deduplica eventos (chave com tempo + nomes/texto) para não contar duas vezes ao reiniciar.

### Assinatura
- Na primeira execução, gera `~/.jade-chat/relay-key.pem` (RSA, chave privada local).
- O snapshot é JSON canônico (compacto) assinado com **RSA-SHA256**.
- O payload MQTT enviado é:
  - `assinatura_base64 + "\n" + payload`
- A chave pública (base64 DER) é embutida no site (`RELAY.pub`). A privada nunca vai para o site.

### MQTT / tópicos
Broker(s) públicos configurados (TLS 8883 no relay; WSS no site):
- `broker.hivemq.com`
- `broker.emqx.io`

Tópicos (retained):
- estado ao vivo: `jade/chat/.../state`
- histórico completo: `jade/chat/.../state/history`

O tópico é “público” (obscuro, não secreto). A proteção do site é a assinatura.

### Snapshot ao vivo
JSON assinado (exemplo de campos):
- `v`, `ts`
- `status` (fresh/age/player)
- `msgs` (últimas mensagens; limite)
- `exalted` (total + itens recentes)
- `bosses` (totais + ranking)
- `pvp` (totais + ranking)
- `history` (metadados do histórico publicado)

Publicação:
- quando muda chat/status/rank (com limite de frequência)
- heartbeat periódico
- retained (broker guarda o último)

### Histórico completo
Para não estourar o limite do broker:
- o relay monta um histórico grande (até 10k mensagens, configurável)
- comprime com `gzip`
- assina o pacote comprimido
- publica no tópico `.../history` (retained)

Se o pacote comprimido passar do teto (`JADE_CHAT_HISTORY_BYTES`), o relay remove as mensagens mais antigas até caber.

## 3) Site (`index.html` no Netlify)

### Conexão
- O site abre WebSocket MQTT (WSS) direto no broker.
- Assina o tópico do estado (`.../state`).
- Quando recebe o histórico, assina também `.../history` sob demanda.

### Validação
Antes de mostrar qualquer payload:
1. separa `assinatura` e `payload`;
2. verifica RSA-SHA256 com a chave pública embutida;
3. só então faz `JSON.parse` (ou descompacta gzip no caso do histórico).

Payload inválido/assinatura inválida é ignorado.

### Renderização
- Chat: mostra mensagens, horário, sessão e estado online/offline.
- Exalted/Bosses/PvP: renderiza os contadores/ranks do snapshot.
- Histórico:
  - carrega o snapshot ao vivo (rápido);
  - baixa histórico completo quando necessário;
  - junta, remove duplicados e pagina (“carregar mais antigas”).

## 4) Agregador (vários PCs)

O relay normal publica direto no tópico do site. Isso funciona para um único PC,
mas dois PCs publicando no mesmo tópico sobrescrevem o snapshot um do outro e
duplicam mensagens/ranks.

O `agregador.py` resolve isso:

- cada PC roda o relay em **modo contribuidor** (`./contribuir.sh start`);
- o contribuidor publica em `<base>/contrib/<id>` e `<base>/contrib/<id>/history`,
  assinando com a **própria chave** (`~/.jade-chat/contrib-key.pem`);
- o `contribuir.sh` grava `~/.jade-chat/relay.env` (tópico + chave). O
  `relay.sh`/keeper/autostart carregam esse arquivo, então o modo contribuidor
  persiste;
- o agregador assina `<base>/contrib/+` e `<base>/contrib/+/history` nos dois
  brokers, confere a assinatura de cada contribuidor contra
  `~/.jade-chat/agregador/contributors.json` e ignora quem não estiver
  cadastrado ou tiver assinatura inválida;
- junta as mensagens por texto normalizado + janela de tempo
  (`JADE_AGG_DEDUPE_MS`, padrão 15 s), mantendo o horário canônico da primeira
  sonda que viu o evento (o site usa `t|s|text` como chave);
- recalcula Exalted/Bosses/PvP a partir das mensagens únicas (não soma ranks
  prontos, para não contar a mesma morte duas vezes);
- publica `<base>/state` e `<base>/state/history` assinados com a chave do site
  (a mesma de `RELAY.pub` no `index.html`).

Para o site, o payload final tem o mesmo formato de antes. Ver
[AGREGADOR.md](AGREGADOR.md) para deploy (VPS/systemd), cadastro de chaves e
migração segura.

## 5) Keeper (opcional, local)

`manter-jogo-aberto.sh` + `keeper_input.py` são automações locais:
- reinicia o jogo se fechar;
- roda `jade update` antes de reabrir;
- tenta login automático (X11/XWayland) quando a sonda não está fresca por muito tempo;
- se a janela estiver minimizada, restaura/foca antes do login, seleciona o
  personagem e, depois que a sonda confirma a sessão, minimiza novamente
  (`JADE_LOGIN_MINIMIZE=auto|always|never`).

Isso não muda o protocolo do site; só ajuda a manter o jogo/sonda ativos.

## Segurança e limites (resumo)

- **Autenticidade**: boa (assinatura RSA no site).
- **Privacidade**: limitada no modo atual (tópico MQTT público = quem achar pode ler).
- **Disponibilidade**: depende de broker público e do seu PC/jogo estarem ligados.
- **Integridade do jogo**: sonda é leitura de memória; ainda assim pode conflitar com ToS do jogo.
- **Segredos locais**: `relay-key.pem`, `contrib-key.pem`, chave do agregador e credenciais do keeper não devem ser publicados.
