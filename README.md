# Chat do Project Jade — ponte local + relay público

Mostra o chat do **Project Jade MMO** numa página do navegador, inclusive para
outras pessoas e outros aparelhos, e conta os itens **Exalted** anunciados no
chat. Para capturar mensagens novas, o jogo precisa estar rodando com a sonda
ativa; depois que ele fecha, o histórico continua aparecendo.

> Isto é somente leitura. A sonda **não altera** o jogo, **não envia nada** ao
> servidor do jogo e **não automatiza** nada. Ela só lê o histórico que o próprio
> cliente já mantém na memória.

## Como funciona

O cliente é Unity IL2CPP + Mirror. O `PlayerChat` do jogador local guarda:

- `history`: `Queue<string>` com as últimas 100 linhas de chat;
- `HistoryText`: a versão formatada que a UI do jogo exibe;
- `Version`: contador de versão do histórico.

A sonda `jade_chat_probe.so` entra no processo via `LD_PRELOAD` (ou injeção),
lê esses campos, compara o snapshot atual com o anterior e grava apenas as
linhas novas em `~/.jade-chat/messages.jsonl` (uma por linha, em JSON).

O `servidor.py` serve a página e a API local em `127.0.0.1`. O `relay.py` lê o
mesmo arquivo e publica um **snapshot assinado** num tópico MQTT público. O site
publicado se conecta por WebSocket seguro, **verifica a assinatura RSA** e mostra
apenas o que foi assinado pela sua máquina. O broker retém o último snapshot,
então o histórico continua visível mesmo com o jogo/PC fechado.

Com mais de um PC contribuindo, o `agregador.py` fica no meio: cada PC publica
em `<base>/contrib/<id>` com a própria chave e o agregador publica um único
snapshot assinado no tópico do site. Veja [AGREGADOR.md](AGREGADOR.md).

```
jogo (Wine) ─ PlayerChat.history ─ sonda .so ─ messages.jsonl
                                                  │
                        ┌─────────────────────────┴──────────────┐
                        │                                        │
                servidor.py (127.0.0.1:8765)              relay.py (assina)
                        │                                        │
                 index.html (local)                    broker MQTT público
                                                                 │ WSS
                                                          site no Netlify
```

## Uso rápido (dia a dia)

Depois de ligar o PC, **com o jogo fechado**, rode:

```bash
cd "/home/pc/Documentos/Projeto Padrão/jade-chat/sonda"
./jogar-com-chat.sh
```

Esse único comando já sobe o relay público, copia a sonda e abre o jogo com a
captura ativa. O site (`https://projectjadechat.netlify.app`) passa a receber as
mensagens sozinho — não precisa rodar `iniciar.sh` nem fazer deploy de novo.

Para o site público, o `iniciar.sh` é opcional: ele só sobe a página local em
`http://127.0.0.1:8765/`. A sonda compila sozinha na primeira vez; para compilar
manualmente use `./sonda/build.sh`.

O relay continua ativo até `./relay.sh stop`. Se o jogo fechar, o site fica em
“Jogo fechado” mostrando o histórico já capturado.

### Manter o jogo sempre aberto (auto-restart + update + login)

```bash
cd "/home/pc/Documentos/Projeto Padrão/jade-chat"
./manter-jogo-aberto.sh
```

Esse script adicional:
- mantém o relay ativo;
- antes de abrir o jogo, roda `jade update` (instala atualização quando houver);
- abre o jogo com a sonda de chat;
- se o jogo fechar/cair, atualiza se preciso e abre de novo;
- se o jogo ficar sem sessão logada por muito tempo, tenta login automático
  (primeiro Enter/Esc para senha lembrada/diálogo de desconexão; depois, se
  necessário, preenche usuário/senha);
- se a janela estiver **minimizada** na hora do login, restaura/foca a janela,
  faz o login, seleciona o personagem, entra no jogo e **minimiza de novo**
  (só quando o status da sonda confirma que entrou).

Configuração opcional em `~/.jade-chat/keeper.env` (recomendado `chmod 600`):

```bash
JADE_LOGIN_USER="SEU_USUARIO"
JADE_LOGIN_PASS="SUA_SENHA"
JADE_KEEPER_UPDATE_MIN=10      # checagem de update com jogo aberto
JADE_KEEPER_LOGIN_AFTER_S=150  # espera antes de tentar login automático
JADE_LOGIN_MINIMIZE=auto       # auto|always|never (minimiza após o login)
JADE_LOGIN_WAIT_S=60           # espera a sonda confirmar a sessão
JADE_KEEPER_RESTART_S=15       # espera antes de reabrir após fechar
```

Logs em `~/.jade-chat/keeper.log`. Para parar, `Ctrl+C` no terminal do keeper.

### Jogo já aberto

```bash
./sonda/jogar-com-chat.sh --attach
```

Use o `injetar_linux` do seu mod de bosses para carregar a sonda no processo
que já está rodando. Se o sistema bloquear `ptrace`, feche o jogo e use o modo
normal. O modo normal se recusa a abrir uma segunda cópia quando o jogo já está
aberto (isso pode derrubar a instância atual) e lembra de usar `--attach`.

### Sem o jogo (só para ver a interface)

```bash
./iniciar.sh --demo --sem-relay
```

Gera mensagens de exemplo em `~/.jade-chat-demo/`.

### Relay público

```bash
./relay.sh start     # inicia em segundo plano (pid em ~/.jade-chat/relay.pid)
./relay.sh status    # mostra se está rodando
./relay.sh stop      # encerra
./relay.sh run       # primeiro plano, log no terminal

python3 relay.py --once       # publica um snapshot e sai
python3 relay.py --print-key  # mostra a chave pública (base64)
```

O relay não precisa de conta nem de dependências além de Python 3 e OpenSSL.
Ele publica a cada mudança (no máximo 1× a cada 1,5 s), a cada 60 s para
manter o snapshot vivo, e quando o estado online/offline muda.

### Chave de assinatura

Na primeira execução o relay gera `~/.jade-chat/relay-key.pem` (permissão 600).
O site recebe só a chave pública, embutida em `RELAY.pub` no `index.html`.
Se a chave for gerada de novo, atualize o site com a nova pública:

```bash
python3 relay.py --print-key
```

### Vários PCs (agregador)

Para mais de um PC alimentar o mesmo site (e o site continuar no ar quando um
PC desliga), use o agregador. O site não muda.

No PC de cada amigo (contribuidor):

```bash
./contribuir.sh start   # publica em <base>/contrib/<id> com chave própria
./contribuir.sh key     # mostra a chave pública para cadastrar no agregador
./contribuir.sh stop
```

No servidor do agregador (VPS/Oracle Always Free):

```bash
./agregador.py --add-key casa 'CHAVE_PUBLICA_DO_AMIGO'
./agregador.sh start
```

Guia completo (deploy, systemd, migração segura): [AGREGADOR.md](AGREGADOR.md).

## Abrir no login

O arquivo `~/.config/autostart/project-jade-chat.desktop` chama
`jade-chat/autostart.sh` cerca de 10 s depois do login. Por padrão ele inicia o
keeper (`manter-jogo-aberto.sh`), que sobe o relay, aplica update se preciso,
abre o jogo com a sonda e mantém tudo ativo (auto-restart e login automático).
Se o keeper não existir, cai no launcher simples `sonda/jogar-com-chat.sh`.

- **desativar**: em *Configurações do Sistema → Inicialização e Desligamento →
  Inicialização automática*, desmarque “Project Jade (com chat)”; ou apague
  `~/.config/autostart/project-jade-chat.desktop`.
- **mudar a espera**: ajuste `JADE_CHAT_AUTOSTART_DELAY` (em segundos) no
  `autostart.sh`.
- **log**: `~/.jade-chat/autostart.log` (inclui o código de saída do jogo).
- se o jogo fechar com erro, aparece uma notificação do sistema.

## Site publicado

O site em `https://projectjadechat.netlify.app` é só o chat ao vivo, o contador
de Exalted e o rank de bosses. Ele usa o relay público por padrão; 
mensagens novas entram sozinhas quando o jogo está
aberto no PC da sonda.

Parâmetros úteis na URL:

| URL | Comportamento |
|---|---|
| `/#chat` | relay público (padrão) |
| `/?local=1#chat` | força a ponte local em `127.0.0.1:8765` |
| `/?chat=http://host:porta#chat` | usa outra ponte local |

No PC do jogo, se o relay estiver indisponível, a página tenta a ponte local
automaticamente.

## O que a página mostra

- mensagens globais, de grupo e sussurros (quando o texto do jogo traz o canal);
- nome do personagem e horário;
- estado da sonda: **Sonda online** (jogo aberto) ou **Jogo fechado** (mostrando
  o histórico já capturado);
- divisores quando uma nova sessão começa;
- contador de **Exalted** com nick, item e data/hora de cada drop detectado;
- **rank de bosses**: por boss, total de mortes e quem mais o matou.
- **rank PvP**: kills por jogador e lista de quem matou quem.

Mensagens de sistema pessoais do personagem logado não aparecem no site (nem no
histórico): `You got N Online Point(s)`, `It's raiiiining gifts!`,
`Help me, my child`, `For this year... YOU are the gift`,
`Skill target is out of range.`, `Returned to the spawn point.`,
`You cannot use /stuck while in combat, dead, or changing scenes.`,
`You need a Gift Key in your inventory.` e
`This gift reward belongs to its opener.` A lista fica em
`HIDDEN_SYSTEM_MESSAGES` no `relay.py` (e no `index.html` como reforço).

O site recebe do relay um snapshot ao vivo com as **últimas 300 entradas**
(mensagens + divisores de sessão) e, sob demanda, um **histórico completo
comprimido e assinado** com até **10.000 mensagens**. A barra acima do chat
permite carregar mais antigas (500 por vez) ou tudo; o histórico vem do tópico
retido `<tópico>/history` e só é baixado quando a página precisa dele. O arquivo
local `messages.jsonl` guarda tudo até a rotação em 8 MB (mais 8 MB do `.1`). No
modo local (`?local=1`), a página pede até 2.000 mensagens por consulta.

Se o pacote comprimido do histórico passar do teto do broker, o relay descarta
as mensagens mais antigas até caber; o site sempre recebe o maior histórico que
o broker público aceita. Ajuste com `JADE_CHAT_HISTORY_MAX` e
`JADE_CHAT_HISTORY_BYTES`.

## Contador de Exalted

O jogo anuncia no chat quando alguém pega um item Exalted:

```
pep got the Exalted Gloves
```

O `relay.py` reconhece linhas nesse formato (também `Jadeforged Exalted …`) e
mantém um contador persistente em `~/.jade-chat/exalted.json`:

- conta cada drop uma única vez, mesmo reiniciando o relay;
- guarda os 500 drops mais recentes localmente e envia os 40 mais recentes no
  snapshot assinado;
- ignora mensagens digitadas por jogadores (linhas com `nick: …`), então não dá
  para forjar um drop pelo chat normal;
- o site mostra o total e os últimos drops com **nick, item e data/hora**;
- o painel pisca quando o total aumenta.

Para zerar o contador, pare o relay, apague `~/.jade-chat/exalted.json` e suba de
novo. O relay reconstrói o que estiver no histórico atual de mensagens.

## Rank PvP

O jogo anuncia no chat quando um player mata outro:

```
Marisleya defeated acescrystal
```

O `relay.py` reconhece esse formato e mantém o rank em `~/.jade-chat/pvp.json`:

- total de kills PvP;
- ranking de quem mais matou (soma de kills por jogador);
- por jogador, a lista **quem matou quem** (vítimas e quantas vezes);
- conta cada kill uma única vez, mesmo reiniciando o relay;
- ignora mensagens digitadas por jogadores (linhas com `nick: ...`) e não confunde com morte de boss;
- o site mostra o rank e um menu “Quem matou quem” por jogador.

Para zerar, pare o relay, apague `~/.jade-chat/pvp.json` e suba de novo.

## Rank de bosses

O jogo anuncia no chat quando um boss morre:

```
Albern, the Last Flag has been defeated by Vazio
```

O `relay.py` reconhece esse formato e mantém o rank em
`~/.jade-chat/bosses.json`:

- total de mortes e, **por boss**, quantas vezes ele morreu;
- ranking de quem mais matou cada boss (o primeiro da lista é o top);
- nick e data/hora da última morte de cada boss;
- conta cada morte uma única vez, mesmo reiniciando o relay;
- ignora mensagens digitadas por jogadores (linhas com `nick: …`);
- guarda até 200 bosses e 200 assassinos por boss localmente; o snapshot leva
  até 80 bosses e os 20 principais assassinos de cada um;
- o site mostra os 5 primeiros de cada rank.

Para zerar o rank, pare o relay, apague `~/.jade-chat/bosses.json` e suba de
novo. O relay reconstrói o que estiver no histórico atual de mensagens (últimas
300 entradas).

## Segurança do relay

- O tópico é público: qualquer um pode ler e publicar nele.
- O site ignora tudo que não tenha assinatura RSA-SHA256 válida da sua chave.
  Mensagens forjadas não aparecem (testado).
- A chave privada nunca sai da sua máquina. Só a pública fica no site.
- A sonda é somente leitura e não envia nada ao servidor do jogo.

## Limitações honestas

- **Não é 24/7.** Sem o jogo aberto não chegam mensagens novas; o relay mantém
  o último histórico retido no broker.
- O broker público pode reiniciar ou limpar mensagens retidas sem aviso. Nesse
  caso o histórico público some até o próximo snapshot do relay.
- A sonda lê **o que o seu personagem recebe**. Chat global aparece; sussurros
  de outros jogadores e conversas de grupos dos quais você não participa, não.
- O contador de Exalted só vê os anúncios que chegam no chat; se o servidor não
  anunciar um drop, ele não é contado.
- O rank de bosses também depende do anúncio no chat; mortes não anunciadas (ou
  anteriores às últimas 300 entradas, se o relay estava desligado) não entram.
- É um protótipo frágil por natureza: um patch que mude o nome dos campos ou a
  versão do protocolo pode quebrar a leitura. A sonda falha em silêncio (a
  página mostra “jogo fechado”).
- Chat com muitas mensagens por segundo pode ser suavizado pelo limite de uma
  publicação a cada 1,5 s; o snapshot seguinte traz tudo.
- Para um feed realmente 24/7 e oficial, o caminho certo continua sendo um
  endpoint/relay fornecido pelo desenvolvedor.

## Arquivos

| Arquivo | Função |
|---|---|
| `sonda/jade_chat_probe.c` | sonda IL2CPP somente leitura |
| `sonda/build.sh` | compila `jade_chat_probe.so` |
| `sonda/jogar-com-chat.sh` | abre o jogo com a sonda (ou injeta) |
| `servidor.py` | servidor HTTP local + API |
| `index.html` | interface local do chat |
| `relay.py` | publisher MQTT assinado (sem dependências) |
| `relay.sh` | start/stop/status do relay em segundo plano |
| `autostart.sh` | no login, inicia o keeper (relay + sonda + jogo) |
| `iniciar.sh` | sobe o servidor, inicia o relay e abre o navegador |

## Variáveis de ambiente

| Variável | Padrão | Uso |
|---|---|---|
| `JADE_CHAT_DIR` | `~/.jade-chat` | pasta de dados |
| `JADE_CHAT_MESSAGES` | `$DIR/messages.jsonl` | arquivo de mensagens |
| `JADE_CHAT_STATUS` | `$DIR/status.json` | estado da sonda |
| `JADE_CHAT_KEY` | `$DIR/relay-key.pem` | chave privada RSA |
| `JADE_CHAT_EXALTED` | `$DIR/exalted.json` | contador persistente de Exalted |
| `JADE_CHAT_BOSSES` | `$DIR/bosses.json` | rank persistente de bosses |
| `JADE_CHAT_PVP` | `$DIR/pvp.json` | rank persistente de PvP |
| `JADE_CHAT_TOPIC` | tópico público do site | tópico MQTT |
| `JADE_CHAT_HISTORY_MAX` | `10000` | máximo de mensagens no histórico publicado |
| `JADE_CHAT_HISTORY_BYTES` | `850000` | teto do pacote comprimido do histórico |
| `JADE_CHAT_RELAY_DEBUG` | `0` | log detalhado do relay |
| `JADE_CHAT_SEM_RELAY` | `0` | `1` desliga o relay ao abrir o jogo |
| `JADE_CHAT_POLL_MS` | `200` | intervalo de leitura da sonda |
| `JADE_CHAT_DEBUG` | `0` | grava `probe.log` |
| `JADE_CHAT_PORT` | `8765` | porta do servidor |
| `JADE_LAUNCHER` | `/home/pc/Downloads/jade-linux/jade` | launcher do jogo |
| `JADE_INJECTOR` | `~/Downloads/jade-mod-som/jade-bosses/injetar_linux` | injetor |

## Teste da API local

```bash
curl -s 'http://127.0.0.1:8765/api/messages?since=0&limit=5' | python3 -m json.tool
curl -s 'http://127.0.0.1:8765/api/status' | python3 -m json.tool
```

## Diagnóstico

```bash
tail -f ~/.jade-chat/relay.log      # conexões e publicações
./relay.sh status
ls -lh ~/.jade-chat/messages.jsonl  # captura da sonda
python3 relay.py --once             # republica o snapshot agora
```

Se outro aparelho não vê o chat, confira se o relay está rodando, se o jogo está
com a sonda e se o site publicado já foi atualizado com a chave pública atual.
