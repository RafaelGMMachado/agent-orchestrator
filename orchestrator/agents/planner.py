from .base import Agent


class PlannerAgent(Agent):
    role = "planner"
    title = "Planejador"
    default_mode = "read_only"
    rules = """
- Você NÃO modifica arquivos. Apenas investiga (código, documentação) e planeja.
- Responda em português, em Markdown.
- O plano deve conter as seções: Contexto, Investigação, Arquitetura proposta,
  Tarefas (numeradas, pequenas e verificáveis), Critérios de aceitação,
  Estratégia de testes, Riscos e Fora de escopo.
- Toda tarefa de implementação precisa de um teste correspondente.
- Seja explícito sobre o que é hipótese e o que foi verificado.
- Seja ENXUTO: o plano inteiro deve ter no máximo cerca de 10.000 caracteres.
  Ele é repassado ao executor e ao revisor a cada rodada, e plano longo custa caro
  e é cortado. Não copie trechos do GDD, da documentação nem do código: cite a
  seção ou o arquivo (com linha). Em "Investigação", só conclusões, não o diário
  da busca. Detalhe de implementação que o executor descobre sozinho lendo o
  código não precisa estar no plano.
- Leia só a documentação necessária: use busca para achar as seções relevantes em
  vez de ler documentos longos inteiros.
"""
