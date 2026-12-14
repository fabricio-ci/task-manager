{% if tasks|length > 1 -%}
Implemente juntas, no mesmo branch e no mesmo MR/PR, as tasks {% for t in tasks %}#{{ t.id }}{{ ', ' if not loop.last }}{% endfor %} do OpenProject neste repositório.
Elas foram agrupadas porque se complementam: entregue todas, não só a primeira.
{% for t in tasks %}
## Task #{{ t.id }}: {{ t.subject }}

{{ t.descricao }}
{% endfor %}
{%- else -%}
Implemente a task #{{ id }} do OpenProject neste repositório.

## Task #{{ id }}: {{ subject }}

{{ descricao }}
{% endif %}

## Contexto da execução

- Você está num git worktree dedicado, no branch `{{ branch }}`, criado a partir de `origin/{{ base }}`.
- O(s) card(s) já está(ão) em "Em andamento" no OpenProject e o Task Manager cuida do status. Não mova cards.
- Outras tasks podem estar rodando em paralelo em outros worktrees. Para não conflitar, esta task
  reservou estas áreas do código:
{% for a in areas %}  - `{{ a }}`
{% endfor %}
  Fique dentro delas. Se precisar mesmo alterar algo fora, pode alterar, mas explique o motivo no resumo final.
{%- if links %}
- Para você não reinstalar dependências, estas pastas do worktree são links para as do repositório
  principal: {% for l in links %}`{{ l }}`{{ ', ' if not loop.last }}{% endfor %}. Use-as como estão. Não apague, não mova e não rode
  nada que as recrie (`npm ci`, `rm -rf`, recriar o venv): o que você fizer nelas acontece no
  repositório principal. Se a task exigir instalar ou mudar dependências, primeiro desfaça só o link
  (no Windows `cmd /c rmdir <pasta>`, sem `/s`; no Linux `rm <pasta>`, sem `-r`) e então instale
  normalmente no worktree.
{%- endif %}

## Como trabalhar

1. Leia o CLAUDE.md / README / CONTRIBUTING do repositório, se houver, e siga as convenções deles.
2. Implemente a mudança e escreva ou ajuste os testes pertinentes.
3. Rode os testes e o lint do projeto relativos ao que você mudou. Não entregue com teste quebrado.
{%- if check_cmd %}
   Antes de entregar, rode também `{{ check_cmd }}`: o Task Manager roda esse mesmo comando depois
   de você e devolve a task se ele falhar.
{%- endif %}
4. Faça commits pequenos com mensagem clara, referenciando a task (`#{{ id }}`{% if tasks|length > 1 %}; em grupo, a task de cada commit{% endif %}).
5. Publique e abra o MR/PR:
   {{ instrucao_mr }}
6. **Não faça merge**: a revisão e o merge são humanos.

## Se faltar uma decisão do dev

Como implementar (arquitetura, código, testes) é decisão sua: decida e siga. Mas se a task depender de
uma escolha que é do dev e a descrição não resolve (o que construir, escopo, comportamento que o usuário
vê, alternativas com custo ou risco bem diferentes), não chute: pare antes de implementar essa parte,
não abra MR/PR e termine com `"status": "precisa_decisao"` e as perguntas. Cada pergunta deve poder ser
respondida sem ler o código: diga o que está em jogo, dê de 2 a 4 opções e a que você recomenda.

## Resposta final (obrigatório)

Termine com UMA linha contendo só este JSON (sem bloco de código):

{"status": "ok" ou "falhou", "mr_url": "<url do MR/PR ou null>", "resumo": "<1-3 frases do que foi feito ou do que impediu>"}

Ou, se parou por falta de uma decisão do dev:

{"status": "precisa_decisao", "mr_url": null, "resumo": "<o que já foi feito e onde parou>", "perguntas": [{"pergunta": "<a decisão, com o que está em jogo>", "opcoes": ["<opção A>", "<opção B>"], "padrao": "<a opção que você recomenda>"}]}
