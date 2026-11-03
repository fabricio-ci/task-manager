# Task Manager

Painel local para gerenciar a fila de tasks do OpenProject executadas por agentes (Claude Code).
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
  o Task Manager reusa esse cliente e esse token.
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

## Fluxo

| Coluna | O que significa |
|---|---|
| Backlog | importada do OpenProject, fora da fila |
| Fila | ordenada; entra logo após a última task de prioridade igual ou maior (prioridade do OpenProject; grupo vale a maior), e depois você reordena arrastando; cada card diz **liberada** ou o motivo do bloqueio (`aguarda #312`, `conflito em auth/ com #315`, `aguardando areas`) |
| Executando | agente rodando, ou worktree preparado para você rodar no terminal |
| MR aberto | agente terminou e abriu o MR/PR; as áreas continuam reservadas até o merge |
| Falhou | agente não concluiu, foi cancelado ou o MR foi fechado sem merge |
| Mergeada | merge detectado; dependentes e áreas liberados |

- **Áreas de código**: ao entrar na fila, o Claude (somente leitura) estima as pastas/arquivos que a task
  vai tocar. Você pode adicionar ou remover áreas na tela da task. Durante a execução, o diff real é
  conferido a cada minuto: arquivo fora das áreas vira área `diff`; se invadir a área de outra task
  ativa, aparece um alerta e o disparo automático daquele projeto pausa até você clicar em "Ciente".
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
- **Terminal**: "Preparar para o terminal" move o card, cria o worktree e mostra o comando PowerShell.
  Quando o MR aparece, a task vai sozinha para "MR aberto".

## Configuração

`task-manager.toml` (gerado do `task-manager.example.toml`, editável pela tela). Variáveis de ambiente:
`TASK_MANAGER_CONFIG`, `TASK_MANAGER_DB`, `CLAUDE_BIN`, `OPENPROJECT_SCRIPTS`.

Template do prompt: Jinja com `id`, `subject`, `descricao` (da task, ou do líder num grupo), `tasks`
(lista com `id`, `subject`, `descricao` de cada task do grupo), `areas`, `base`, `branch`, `projeto`,
`instrucao_mr`. Template próprio que não usa `tasks` só mostra o líder ao agente. Ele precisa pedir a linha final `{"status": "ok"|"falhou", "mr_url": ..., "resumo": ...}`.

## Testes

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```
