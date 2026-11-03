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

## Como trabalhar

1. Leia o CLAUDE.md / README / CONTRIBUTING do repositório, se houver, e siga as convenções deles.
2. Implemente a mudança e escreva ou ajuste os testes pertinentes.
3. Rode os testes e o lint do projeto relativos ao que você mudou. Não entregue com teste quebrado.
4. Faça commits pequenos com mensagem clara, referenciando a task (`#{{ id }}`{% if tasks|length > 1 %}; em grupo, a task de cada commit{% endif %}).
5. Publique e abra o MR/PR:
   {{ instrucao_mr }}
6. **Não faça merge**: a revisão e o merge são humanos.

## Resposta final (obrigatório)

Termine com UMA linha contendo só este JSON (sem bloco de código):

{"status": "ok" ou "falhou", "mr_url": "<url do MR/PR ou null>", "resumo": "<1-3 frases do que foi feito ou do que impediu>"}
