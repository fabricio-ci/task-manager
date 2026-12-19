# Task Manager

Painel para gerenciar a fila de tasks do OpenProject executadas por agentes (Claude Code). Roda
no PC do dev (modo local) ou num servidor via Docker para o time todo (modo servidor, abaixo),
com login pela conta do OpenProject.
As tasks continuam no OpenProject. O Task Manager:

1. importa as tasks abertas dos projetos configurados;
2. mantém uma **fila ordenada** (arrastar e soltar);
3. só **libera** uma task quando as dependências (relações do OpenProject) foram mergeadas e
   nenhuma área de código dela está ocupada por outra task em andamento no mesmo repo;
4. dispara o agente **manual** (botão) ou **automático** (até `max_paralelo` tarefas ao mesmo tempo);
5. acompanha execução → MR/PR aberto → merge, movendo o card no OpenProject.

Serve para qualquer projeto: repo, branch base, host git, forma de abrir MR/PR, nomes de status e
prompt do agente são configurados por projeto.

## Requisitos

- Python 3.11+, git e o [Claude Code](https://claude.com/claude-code) (`claude`) no PATH.
- `~/.claude/scripts/openproject_task.py` + `~/.claude/openproject.json` (kit `openproject-devtools`):
  o Task Manager reusa esse cliente e esse token (token de serviço do sync). Sem o script, usa a cópia
  em `app/vendor/`; sem o JSON, `OPENPROJECT_URL` e `OPENPROJECT_API_KEY`.
- Opcional: `gh` autenticado (projetos GitHub) e `GITLAB_TOKEN` com `read_api` (projetos GitLab).
  Sem token, o merge é detectado via git, mas **squash merge** só é visto via API.

## Rodar

```powershell
.\start.ps1            # cria o venv na 1a vez e sobe em http://localhost:8765
.\start.ps1 -Porta 9000 -Reinstalar
```

Na primeira vez, abra **Configuração** e adicione os projetos (ou use "Descobrir repositórios" numa
pasta raiz: casa o identifier do projeto no OpenProject com o nome da pasta git). Host, projeto no
host e branch base são detectados do `git remote`. Confira a **branch base** (ex.: `development`).

O login pelo OpenProject vale também no modo local: registre o app OAuth (abaixo) com a redirect URI
`http://localhost:8765/auth/callback` e defina `OP_OAUTH_CLIENT_ID`/`OP_OAUTH_CLIENT_SECRET` antes do
`start.ps1`. No modo local as execuções usam o login do Claude Code e as credenciais do git da sua
máquina; o perfil é opcional.

## Servidor (Docker)

No servidor as tasks rodam no container, não no PC de quem disparou: dá para fechar o navegador e
desligar o computador que a execução segue até o MR.

1. **App OAuth no OpenProject** (admin do OP, uma vez): *Administração › Autenticação › Aplicativos
   OAuth › + Aplicativo*. Nome `Task Manager`, **confidencial**, escopo `api_v3`, redirect URI
   `<TM_BASE_URL>/auth/callback`. Guarde o *client ID* e o *client secret*.
2. **Token de serviço do OpenProject**: a API key de um usuário que enxerga os projetos (pode ser só
   leitura). É com ela que o sync de fundo importa as tasks.
3. `cp .env.example .env`, preencha (`TM_SECRET_KEY`, `TM_BASE_URL`, `OPENPROJECT_URL`,
   `OPENPROJECT_API_KEY`, `OP_OAUTH_CLIENT_ID`, `OP_OAUTH_CLIENT_SECRET`) e suba:
   `docker compose up -d --build`. Ponha um proxy com HTTPS na frente e `TM_COOKIE_SEGURO=1`.
4. Entre com a conta do OpenProject. **Admin** do Task Manager = admin do OpenProject (ou login
   listado em `TM_ADMINS`). O admin adiciona os projetos em **Configuração** pela **URL de clone**
   (HTTPS): o servidor clona em `/data/repos/<projeto>` com o token do Git do perfil dele.
5. Cada dev entra e preenche o **Perfil**: a credencial do Claude (`claude setup-token` da
   assinatura, ou uma API key do Console) e um token do GitLab/GitHub. A tela explica como criar cada
   um. Sem os dois, o dev não dispara tasks.

Como funciona com vários usuários:

- **Quadro**: cada um vê as tasks em que é o responsável no OpenProject e as que estão sem
  responsável. O admin vê todas. A fila e as áreas continuam valendo para todos (conflito de área é
  por repositório), e o reordenar de um dev mexe só nas tasks que ele vê.
- **Execução em nome de quem disparou**: o agente usa o Claude, o git (commit, push e MR) e o
  OpenProject de quem clicou em executar, que vira o **dono** da execução. Task sem responsável é
  atribuída a ele no OpenProject quando entra em andamento. Cancelar, pedir ao agente, responder e
  devolver para a fila ficam com o dono (ou um admin), e retomam com as credenciais do dono. As
  sessões do Claude ficam separadas por usuário (`/data/users/<id>/claude`).
- **Disparo automático**: só dispara tasks cujo responsável no OpenProject já entrou no Task
  Manager com o perfil completo, até `max_paralelo_usuario` por pessoa (e `max_paralelo` no total).
  Task sem responsável fica para o disparo manual.
- **Console e custos**: cada um vê só as próprias conversas e o custo das próprias execuções; o admin
  vê o custo de todos, com a quebra por usuário.
- **Tokens**: ficam cifrados no SQLite com uma chave derivada de `TM_SECRET_KEY`. Trocar a chave
  desloga todos e torna os tokens guardados ilegíveis. Se o OpenProject não renovar o acesso de
  alguém (refresh revogado), aparece um aviso para entrar de novo.
- **Sem terminal**: no servidor não há "Preparar para o terminal". **Redeploy interrompe execuções**:
  as tasks que estavam rodando vão para "Falhou" com "execução interrompida". Dá para devolvê-las
  para a fila.
- O `check_cmd` roda em `/bin/sh` no container. Ele precisa das ferramentas do projeto (Node, Java,
  etc.): estenda a imagem (`FROM task-manager`) com o que os projetos usam.

## Fluxo

| Coluna | O que significa |
|---|---|
| Backlog | importada do OpenProject, fora da fila |
| Fila | ordenada; entra logo após a última task de prioridade igual ou maior (prioridade do OpenProject; grupo vale a maior), e depois você reordena arrastando; cada card diz **liberada** ou o motivo do bloqueio (`aguarda #312`, `conflito em auth/ com #315`, `aguardando areas`) |
| Executando | agente rodando, ou worktree preparado para você rodar no terminal |
| Aguardando você | o agente parou numa decisão que é sua; responda no card para ele retomar. Não ocupa vaga de execução, mas as áreas continuam reservadas |
| MR aberto | agente terminou e abriu o MR/PR; as áreas continuam reservadas até o merge |
| Falhou | agente não concluiu, foi cancelado ou o MR foi fechado sem merge |
| Mergeada | merge detectado; dependentes e áreas liberados |

- **Áreas de código**: ao entrar na fila, o Claude (somente leitura) estima as pastas/arquivos que a task
  vai tocar. Você pode adicionar ou remover áreas na tela da task. Durante a execução, o diff real é
  conferido a cada minuto: arquivo fora das áreas vira área `diff`; se invadir a área de outra task
  ativa, aparece um alerta e o disparo automático daquele projeto pausa até você clicar em "Ciente".
- **Trava de áreas** (`trava_areas`, ligada por padrão): antes de cada edição, o agente é barrado se
  o arquivo está na área de outra task em andamento, ou no repositório principal em vez do worktree.
  Ele recebe o motivo e segue com o resto; o bloqueio entra na linha do tempo da task, sem pausar o
  projeto (nada chegou a ser invadido). Arquivo fora das áreas previstas e que não é de ninguém passa,
  e a área é reservada na hora. A trava é um hook do Claude Code (`app/area_hook.py`) e só enxerga as
  ferramentas de edição: escrita por shell continua sendo pega pela conferência do diff, acima. Não
  vale para tasks rodadas no seu terminal.
- **Dependências**: "Só depois de #N" na tela da task cria a relação *follows* no OpenProject.
- **Grupos (várias tasks, um MR)**: marque as tasks no quadro (caixa no canto do card, em backlog, fila
  ou falhou) e clique em **Agrupar selecionadas**; ou use "Implementar junto com #N" na tela da task. As
  tasks precisam ser do mesmo projeto e não precisam ter relação no OpenProject: o grupo vive só aqui.
  Para corrigir, o "×" ao lado de um membro no card tira só ele; "Desfazer grupo" separa todas. O grupo é uma unidade só: o líder (a #N) aparece na fila com os membros dentro do
  card, as áreas e dependências são a soma das de cada task (dependência entre tasks do próprio grupo não
  bloqueia), e uma única execução usa o branch do líder, recebe todas as tasks no prompt e abre **um** MR
  (`#1 #2 assunto`). Os cards de todas andam juntos no OpenProject. O grupo só pode ser montado ou desfeito
  enquanto está em backlog, fila ou falhou.
- **Agente**: `claude -p` headless no worktree `wt-<id>-<slug>` (branch `feat/<id>-<slug>` a partir de
  `origin/<base>`), com o prompt `prompts/implementar.md` (ou o template do projeto). O log aparece ao vivo
  na tela da task, e a sessão pode ser retomada com `claude --resume <id>`.
- **Verificação**: com um `check_cmd` no projeto (ex.: `python -m pytest -q`), o "ok" do agente só vale
  depois de o Task Manager rodar esse comando no worktree e ele sair com 0. Se falhar, a saída volta ao
  agente, na mesma sessão, até `check_tentativas` vezes (padrão 2); se continuar falhando, a task vai
  para "Falhou" e o card do OpenProject não vai para "Desenvolvido". O resultado fica na tela da task
  com o commit em que rodou e o fim da saída. Vale também para os pedidos ao agente que alteram código.
  O comando roda pelo shell do sistema (`cmd` no Windows), com limite de `check_timeout_min` (padrão 15).
- **Revisor independente** (opcional, por projeto): depois de o agente entregar e de a verificação
  passar, outro agente, somente leitura, confere o diff contra a descrição da task: requisito ausente,
  defeito no que mudou, teste afrouxado, escopo extra. Achado grave (com evidência) volta ao agente
  `revisor_rodadas` vezes (padrão 1) e a entrega é revisada de novo. O revisor nunca segura a task:
  o que sobrar aparece no card ("revisão independente pede mudanças") e na tela da task, para quem
  revisa o MR. É o mesmo modelo com outro briefing: pega incoerência e requisito esquecido, não
  substitui a revisão humana. Custa uma ou duas execuções a mais por task; pedidos do dev ao agente
  não passam por ele. O modelo é o `revisor` de `[modelos]`.
- **Decisão do dev**: se a task depende de uma escolha que é sua e a descrição não resolve, o agente
  para e devolve as perguntas, com opções e a que ele recomenda. A task vai para "Aguardando você"
  (o card mostra a pergunta e há quanto tempo espera); a resposta retoma a mesma sessão do ponto em que
  parou. "Desistir" manda a task para "Falhou".
- **Custos**: o card mostra o custo somado das execuções da task, e a aba **Custos** traz o total dos
  últimos 7 e 30 dias, por projeto, por tipo de execução, por semana e as tasks mais caras. O valor é
  o que o Claude Code informa ao fim de cada execução (estimativa a preço de API; num plano por
  assinatura não é o valor cobrado). Execuções no seu terminal não entram.
- **Reaproveitar pastas no worktree**: `worktree_links` no projeto (ex.: `node_modules, .env`) lista
  caminhos ignorados pelo git que o worktree novo pega do repositório principal, para o agente não
  reinstalar dependências a cada task. Pasta vira link (junction no Windows), arquivo é copiado.
  Atenção a dois efeitos do link: o que o agente fizer dentro da pasta acontece no repositório
  principal (o prompt manda não apagar nem reinstalar), e **`git worktree remove` segue o link e apaga
  a pasta original**. Remova o worktree sempre pelo botão do Task Manager, que desfaz o link antes;
  se for remover na mão, desfaça o link primeiro (`cmd /c rmdir <pasta>`, sem `/s`). Não ligue um
  `.venv` com o projeto instalado em modo editável: os testes importariam o código do repositório
  principal, não o do worktree.
- **Limites por execução**: cada execução do agente (implementação ou pedido) tem tempo máximo
  (`timeout_min`, padrão 90) e custo máximo (`max_custo_usd`, padrão 20, repassado ao Claude Code como
  `--max-budget-usd`). Quem passa do limite é encerrado e a task vai para "Falhou" (ou volta para "MR
  aberto", se era um pedido) com o motivo no card. `0` desliga o limite. Ajuste em **Configuração › Geral**.
  O agente que fica `silencio_min` (padrão 20) sem emitir nenhum evento também é encerrado, como travado;
  um comando longo (testes, build) não emite eventos enquanto roda, então deixe folga.
- **Modelo por tipo de execução**: `[modelos]` escolhe o modelo do Claude para `implementar`, `pedido`
  (pedido ao agente e correção de pipeline), `areas` (estimativa), `console` e `revisor`. Aceita alias (`opus`,
  `sonnet`, `haiku`) ou o id completo; vazio usa o padrão do Claude Code. As duas últimas são somente
  leitura e costumam caber num modelo mais barato.
- **Execução interrompida**: se o Task Manager for encerrado com um agente rodando, na próxima subida a
  task sai de "Executando" com o motivo "execução interrompida" e não é disparada de novo sozinha. Tasks
  preparadas para o terminal continuam como estavam.
- **Terminal**: "Preparar para o terminal" move o card, cria o worktree e mostra o comando PowerShell.
  Quando o MR aparece, a task vai sozinha para "MR aberto".
- **Merge que não dá para confirmar**: squash merge com o branch de origem apagado só é visto pela API do
  host. Sem ela (token ausente ou sem acesso), o card em "MR aberto" mostra o motivo e a task ganha o
  botão "Marcar como mergeada". Erro ao consultar o MR de uma task também aparece no card dela, sem
  impedir a conferência das outras.

## Pipeline do MR e pedidos ao agente

Enquanto a task está em **MR aberto**, o Task Manager consulta também o pipeline do MR (a cada
`poll_merge_min`, ou no botão "Verificar MR e pipeline agora"). O card mostra `pipeline rodando`,
`passou` ou `falhou`; quando falha, o card fica destacado, lista os jobs que quebraram e a falha
entra na atividade recente.

- **Conflito com a base**: a cada verificação do MR o Task Manager testa, com `git merge-tree` (git
  2.38+, sem tocar em nenhum worktree), se o branch ainda mergeia na branch base. Se não, o card fica
  destacado com os arquivos em conflito e o botão **Corrigir** manda o agente trazer a base por
  merge e resolver. Vale para qualquer host, inclusive sem token.
- **Correção automática do pipeline** (opcional, por projeto): com `pipeline_auto`, quando o pipeline
  do MR falha o Task Manager aciona o "Corrigir" sozinho, respeitando o limite de tasks em paralelo.
  Ele para e chama você em dois casos: depois de `pipeline_tentativas` correções (padrão 2), ou quando
  a falha de agora é a mesma da tentativa anterior (mesmos jobs e mesmo fim de log, ignorando números),
  sinal de que o agente não está progredindo. O card mostra em que tentativa está ou por que parou; o
  contador zera quando o pipeline passa. Conflito com a base não é corrigido sozinho.
- **Corrigir** (no card) ou **Pedir ao agente da task** (na tela da task): retoma a sessão do Claude
  que implementou a task (`--resume`), no mesmo worktree e branch, com o seu pedido e, se o pipeline
  falhou, os jobs e o fim do log de cada um. A task fica em "Executando" durante o pedido e volta
  para "MR aberto"; o que o agente alterar vai para o mesmo MR. Serve também para pedir ajustes de
  revisão ou só fazer uma pergunta (a resposta aparece em "Execução do agente").
- Se a sessão original não existir mais nesta máquina, um agente novo recebe o pedido original da
  task e o que já está no branch.
- GitLab: precisa de um token com `read_api` **que enxergue o projeto** (token pessoal, ou de grupo;
  um *project access token* só vale para o projeto dele). GitHub: `gh` autenticado. Sem acesso, o
  card avisa "pipeline não monitorado", e você ainda pode colar o erro no pedido ao agente.

## Console

A aba **Console** é uma conversa com um agente (`claude -p`, somente leitura: Read/Grep/Glob nos
repositórios) sobre as tasks. A cada mensagem ele recebe o estado atual das tasks abertas do escopo
(todos os projetos ou um só): estado, fila, grupos, áreas, dependências e, na primeira mensagem, as
descrições. Exemplos: "quais tasks do backlog podem ser implementadas juntas?", "o que na fila roda
em paralelo sem conflito?", "reordene a fila pelo que destrava mais coisas".

O agente não altera nada sozinho. Quando o pedido pede mudança, a resposta traz **ações propostas**
(agrupar, desagrupar, fila, backlog, dependência no OpenProject, reordenar a fila), cada uma com um
botão **Aplicar** (ou **Aplicar todas**). As regras são as mesmas do quadro: uma ação inválida (ex.:
agrupar task já mergeada) mostra o erro na própria ação. A conversa continua na mesma sessão do Claude
(`--resume`); o log de cada turno fica em `data/logs/chat-<conversa>-<mensagem>.jsonl`.

## Configuração

`task-manager.toml` (gerado do `task-manager.example.toml`, editável pela tela, só por admin). Variáveis de ambiente:
`TASK_MANAGER_CONFIG`, `TASK_MANAGER_DB`, `CLAUDE_BIN`, `OPENPROJECT_SCRIPTS` (sem ele e sem
`~/.claude/scripts`, vale a cópia em `app/vendor/`), `TM_MODO` (`servidor`), `TM_SECRET_KEY`,
`TM_BASE_URL`, `TM_COOKIE_SEGURO`, `TM_ADMINS`, `OP_OAUTH_CLIENT_ID`, `OP_OAUTH_CLIENT_SECRET`,
`OPENPROJECT_URL`, `OPENPROJECT_API_KEY`.

Toda tela exige login pela conta do OpenProject. A configuração guarda comandos que rodam no
servidor (check_cmd, prompt, permissões do agente), então só admin a edita, e o painel recusa POST vindo
de outro site (cabeçalho `Origin`/`Referer` diferente do endereço do painel; o cookie de sessão é `SameSite=Lax`).
No modo local, o `start.ps1` continua escutando só em `127.0.0.1`.

Template do prompt: Jinja com `id`, `subject`, `descricao` (da task, ou do líder num grupo), `tasks`
(lista com `id`, `subject`, `descricao` de cada task do grupo), `areas`, `base`, `branch`, `projeto`,
`instrucao_mr`, `check_cmd`. Template próprio que não usa `tasks` só mostra o líder ao agente. Ele precisa pedir a linha final `{"status": "ok"|"falhou", "mr_url": ..., "resumo": ...}`; para o agente poder perguntar, peça também `"status": "precisa_decisao"` com `"perguntas": [{"pergunta", "opcoes", "padrao"}]` (veja `prompts/implementar.md`).

## Testes

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```
