# Arquitetura

## Camadas

| Camada | Arquivo | Responsabilidade |
|---|---|---|
| CLI | `orchestrator/main.py` | Comandos, seleção de projeto/workflow |
| Motor | `orchestrator/workflow.py` | Executa etapas, resolve saltos, pausa/retoma, barreiras de segurança |
| Estado | `orchestrator/state.py` | `state.json` (máquina) + `log.md` e artefatos `.md` (humano) |
| Agentes | `orchestrator/agents/` | Papel e regras obrigatórias de cada agente; montagem do prompt |
| Integrações | `orchestrator/integrations/` | Como cada IA é chamada (CLI, HTTP, manual, mock) |

Agentes e integrações são independentes: trocar o planejador do Claude para
o Codex é uma linha no `config.yaml`, sem mexer em workflow nenhum.

## Ciclo de uma etapa

1. O motor lê `task.current_step` e verifica o limite de rodadas.
2. O handler do tipo da etapa recebe o **contexto** (solicitação, artefatos,
   feedback humano, última falha, diff) e devolve `StepResult(status, jump)`.
3. `ok` segue para `next` ou para a próxima etapa da lista. `fail` vai para `on_fail`.
   `pause` grava o estado e encerra o processo, que pode ser retomado depois. `abort` cancela a tarefa.
4. O estado é salvo a cada transição: fechar o terminal não perde nada.

`last_failure` carrega a falha (saída de teste, revisão ou diagnóstico do
Qwen) até o executor consumi-la. `feedback[etapa]` carrega o motivo de uma
rejeição humana até a etapa-alvo rodar de novo.

## Extensão: análise de funções, lotes e paralelismo

Aditiva; detalhes em [FUNCOES_PS2.md](FUNCOES_PS2.md).

| Camada | Arquivo | Responsabilidade |
|---|---|---|
| Etapas novas | `orchestrator/function_analysis.py` | `extract_json`, `verify`, `analysis_report`; guarda de somente leitura; `compare_bytes` |
| Importação | `orchestrator/function_import.py` | Listas do Ghidra → tarefas com contexto mínimo + manifesto do lote |
| Lotes | `orchestrator/batch.py` | Execução serial (padrão) ou paralela; isolamento (`read_only`/`worktree`/`exclusive`) e travas |
| Concorrência | `orchestrator/concurrency.py` | Limite de chamadas por backend; trava por repositório (`worktree add`, `merge`) |

O `Engine` só ganhou registros: os novos tipos entram em `handlers`, workflows `access: read_only`
envolvem `agent`/`command`/`verify` com a foto do repositório, `params.agents` da tarefa sobrepõe os
agentes, e o laço confere `.control` (pausa/cancelamento) entre etapas. Os campos novos de `Task`
(`params`, `validation`, `batch`) e de `Project` (`vars`, `verification`, `parallel`,
`read_only_paths`, `context`) são opcionais: estados e projetos antigos carregam com os padrões.
Cada tarefa paralela tem seu próprio `Engine`, `Task` e console; o que é compartilhado (semáforos de
backend, travas de repositório) fica em `concurrency.py`. A validação determinística é gravada em
`task.validation`, nunca derivada do veredito de uma IA.

## Caminho para o LangGraph (nível 3)

O motor foi desenhado com as mesmas peças de um `StateGraph`:

| Aqui | LangGraph |
|---|---|
| `Task` (dataclass serializável) | `State` (TypedDict) |
| handler `_step_*` | nó (`graph.add_node`) |
| `next` / `on_fail` / `on_reject` | arestas condicionais (`add_conditional_edges`) |
| `pause` + `resume` | `interrupt()` + checkpointer |
| `state.json` | `SqliteSaver` / checkpointer |

A migração consiste em gerar o grafo a partir do mesmo YAML, registrando
cada handler como nó. Agentes, integrações, regras e workflows continuam
iguais. Vale a pena quando surgir necessidade de paralelismo (ex.: o Qwen
analisando logs enquanto o Codex implementa outra tarefa) ou de agentes que
decidem a próxima etapa sozinhos.
