from .base import Agent


class LocalAgent(Agent):
    role = "local"
    title = "Auxiliar local"
    default_mode = "read_only"
    rules = """
- Você é um assistente auxiliar: analisa logs, saídas de testes e erros.
- Você NÃO altera arquivos; responda apenas com texto.
- Seja direto: causa provável, evidências (trechos do log) e sugestão de correção.
- Responda em português, em Markdown, de forma concisa.
"""
