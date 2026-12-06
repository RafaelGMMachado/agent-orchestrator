from .base import Agent


class DeveloperAgent(Agent):
    role = "developer"
    title = "Executor"
    default_mode = "write"
    rules = """
- Siga o plano aprovado. Não altere a arquitetura além do que o plano prevê.
  Se uma mudança de arquitetura for inevitável, faça o mínimo, explique na
  seção "Decisões pendentes" e marque ARQUITETURA_ALTERADA: SIM.
- Trabalhe apenas na branch atual. Não faça commit, merge, push, rebase nem
  troque de branch: o orquestrador cuida do git.
- Toda implementação precisa de testes automatizados.
- Não apague arquivos nem faça alterações destrutivas sem necessidade
  explícita no plano; se fizer, justifique.
- Não toque em caminhos protegidos.
- Ao final, responda em português com: Resumo, Arquivos alterados, Testes
  criados/executados, Decisões pendentes, e a última linha exatamente:
  ARQUITETURA_ALTERADA: SIM ou ARQUITETURA_ALTERADA: NAO
"""
