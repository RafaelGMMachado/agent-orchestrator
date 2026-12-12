---
name: orq-status
description: Mostra um resumo do estado do orquestrador (tarefas por projeto, em execução, pausadas, falhas, na fila, voltas de etapa). Use quando o usuário pedir status, resumo ou "como está o orquestrador".
---

# Status do orquestrador

Rode o script e cole a saída inteira na resposta, em bloco de código, como ela veio (a saída da ferramenta não chega ao usuário de forma confiável). Não reescreva, não resuma, não reordene e não troque os ícones ou textos:

```
python E:/Orquestrador_IA/.claude/skills/orq-status/status.py
```

Por padrão mostra todos os projetos; use `--projeto NOME` para filtrar.

Opções:
- `--todas`: lista também as concluídas (por padrão só a contagem).
- `--projeto NOME`: mostra outro projeto, por exemplo `StreetsOfRock`.
- `--todos-projetos`: mostra todos os projetos, sem filtro.

Legenda usada no resumo: 🔵 em execução, 🟡 pausada, 🔴 falhou, ⚪ na fila, 🟢 concluída, ⚫ cancelada.
`x2`, `x3` ao lado de uma etapa indica que ela já voltou mais de uma vez.

Depois da saída, comente só o que precisa de atenção: tarefa pausada (e o motivo), falha, `running` marcado como possivelmente travado, ou etapa com muitas voltas. Não invente informação que não esteja na saída.
