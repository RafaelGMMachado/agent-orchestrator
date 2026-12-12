# AI Development Orchestrator

Orquestrador local, em Python, que coordena agentes de IA em etapas com
aprovação humana. Você dá **uma** instrução; o planejador planeja, você
aprova, o executor implementa numa branch própria, os testes rodam, o
auxiliar local diagnostica falhas, um revisor independente revisa e você
decide se incorpora.

```
Você ──► Planejador (Claude) ──► [você aprova] ──► branch feature/<tarefa>
                                                       │
         ┌──────── revisão pede ajustes ◄──────────┐   ▼
         ▼                                         │  Executor (Codex)
     Executor ◄── diagnóstico (Qwen/Ollama) ◄── testes falham
         │                                         │
         └──► testes passam ──► Revisor (Claude) ──┘──► relatório ──► [você aprova o merge]
```

Sem dependências obrigatórias: só Python 3.10+ e git. (Se o PyYAML estiver
instalado, ele é usado; senão, um leitor YAML embutido resolve.)

## Começando

```powershell
cd CAMINHO\DO\Orquestrador_IA
python main.py doctor                       # o que está disponível?
python main.py new-project MeuJogo --repo CAMINHO\DO\MeuJogo --test "python -m pytest -q"
python main.py                              # modo interativo
```

Ou direto:

```powershell
python main.py run -p MeuJogo -w reverse_engineering "Investigar e implementar um sistema de extração de texturas da ISO original."
```

Para conhecer o fluxo sem gastar nada: `--dry-run` (agentes simulados, sem
git e sem testes).

## Projetos

Cada projeto fica em `projects/<Projeto>/`: `project.yaml` (repositório, comando de testes, caminhos
protegidos), `INSTRUCTIONS.md` (regras que todos os agentes recebem) e `tasks/` (as tarefas dele).
Projetos não compartilham tarefas, instruções nem branches.

```powershell
venv\Scripts\python main.py projeto              # mostra o projeto atual e os disponíveis
venv\Scripts\python main.py projeto MeuJogo      # troca o projeto atual
venv\Scripts\python main.py projeto --nenhum     # sem projeto atual (vê todos)
```

O projeto atual vale para a interface (seletor no topo da lateral) e para os comandos: `run` dispensa
`-p`, `list` mostra só as tarefas dele (`--todos` para todas), e `resume last` retoma a última dele.
Tarefas de projetos diferentes podem rodar ao mesmo tempo na interface; do mesmo projeto, uma por vez
(é o mesmo repositório git), a menos que o projeto habilite `parallel.max_tasks` (veja
[Análise de funções PS2 e lotes](#análise-de-funções-ps2-e-lotes-paralelos)).

A seção opcional `config:` do `project.yaml` sobrescreve a configuração global só naquele projeto (por
exemplo, `agents.developer.reasoning_effort` ou `engine.max_visits_per_step`); veja `projects/_template`.

## Interface web

```powershell
venv\Scripts\python main.py ui          # abre http://127.0.0.1:8765
```

Mostra as tarefas e o progresso das etapas, os documentos renderizados (plano, implementação, testes, revisão,
relatório), o diff da branch e o log ao vivo. As aprovações viram botões, e a revisão manual ganha um botão
"Copiar prompt" e um campo para colar a resposta. Para abrir dentro do VS Code: `Ctrl+Shift+P` →
**Simple Browser: Show** → cole o endereço.

Em toda aprovação dá para **Pedir ajustes…** com um texto livre. No plano, o planejador refaz a partir da
versão anterior. Numa alteração sensível (arquitetura, apagamentos, caminhos protegidos), o executor ajusta a
partir do código que já fez. Na incorporação, a tarefa volta ao executor e passa de novo por testes e revisão
antes de pedir o merge outra vez, e ali também há **Encerrar sem incorporar**, que preserva a branch. Os
pedidos se acumulam durante a tarefa: executor e revisor recebem todos, e o revisor confere se foram atendidos.

Uma tarefa só pode rodar num processo por vez: se estiver aberta no terminal, a interface mostra
"em execução no terminal" e não a retoma (e vice-versa). A interface escuta apenas em `127.0.0.1`.

## Comandos

| Comando | O que faz |
|---|---|
| `python main.py` | Modo interativo: retoma tarefa pausada ou cria nova |
| `python main.py run [-p PROJ] [-w WORKFLOW] "tarefa"` | Cria e executa (`-f arquivo.md` lê a tarefa de um arquivo) |
| `python main.py resume [ID\|last] [--from-step ETAPA]` | Retoma uma tarefa pausada |
| `python main.py list [-p PROJ \| --todos]` / `status [ID\|last]` | Acompanha as tarefas (do projeto atual) |
| `python main.py projeto [NOME \| --nenhum]` | Mostra ou troca o projeto atual |
| `python main.py ui [--port 8765]` | Abre a interface web local |
| `python main.py ui --remoto` | Interface acessível pelo celular (rede local ou Tailscale), protegida por chave; o link com `?key=` aparece no terminal |
| `python main.py doctor` | Verifica CLIs, Ollama e projetos |
| `python main.py new-project NOME --repo CAMINHO --test "cmd"` | Cria projeto a partir de `projects/_template` |
| `python main.py funcoes importar LISTA [--listagem F] [--grupo N] [--check]` | Importa funções (TSV/CSV/JSON do Ghidra) e cria um lote de tarefas |
| `python main.py funcoes adicionar NOME --inicio 0x.. --fim 0x..` | Cria a tarefa de uma função |
| `python main.py funcoes trechos FAIXAS --inicio 0x.. --fim 0x.. --tamanho 0x..` | Divide uma faixa em trechos de assembly paralelos (workflow `ps2_asm_chunk`) |
| `python main.py lote run [ID\|last] [--paralelo N]` / `lote status` / `lote list` | Executa (serial por padrão) e acompanha lotes |
| `python main.py pause ID` / `cancel ID` | Pausa ou cancela uma tarefa ao fim da etapa atual |
| `python main.py limpar [-p PROJ \| --todos] [--detalhes] [--confirmar]` | Apaga tarefas concluídas/canceladas, suas worktrees limpas e branches já integradas; sem `--confirmar` só lista. `--antes-de AAAA-MM-DD`, `--manter-branches` |

Depois de um merge aprovado, a worktree da tarefa é removida e a branch, se já integrada, é apagada
(`git branch -d`; desligue com `delete_merged_branches: false` no `project.yaml`). Se a remoção falhar
por arquivo travado, o orquestrador avisa e o `limpar` tenta de novo depois. Tarefas novas, pausadas ou
em execução nunca são limpas.

Opções: `--auto-approve` aprova etapas **não críticas** (as críticas pausam a
tarefa), `--non-interactive` nunca pergunta e pausa quando precisa de você.

## Agentes e integrações

Configurados em [config.yaml](config.yaml). Cada papel tem um backend e um *fallback*:

| Papel | Padrão | Como é acionado | Permissão |
|---|---|---|---|
| planner | Claude Code | `claude -p` (prompt via stdin) | somente leitura |
| developer | Codex | `codex exec --sandbox workspace-write -` | escreve no repo |
| reviewer | Claude Code | `claude -p` | somente leitura |
| local | Ollama + Qwen | `POST /api/chat` | só texto |
| analyst | Claude Code | `claude -p` | somente leitura (workflows `ps2_function_*`) |

Se a CLI não estiver no PATH (ou o Ollama estiver desligado), entra o
**fallback `manual`**: o prompt é salvo em `tasks/<id>/handoff/<etapa>_prompt.md`
e aberto no VS Code; você cola no agente (Claude web, Codex no VS Code...), salva a
resposta em `<etapa>_response.md` e o fluxo continua. Nada de
copiar e colar entre agentes: só entre o orquestrador e o agente da etapa.

Para automatizar de verdade, instale e autentique as CLIs
(`npm i -g @anthropic-ai/claude-code`, `npm i -g @openai/codex`) e o
[Ollama](https://ollama.com) (`ollama pull qwen2.5-coder:7b`). Cada uma usa a
sua própria assinatura e os seus próprios limites. O orquestrador não usa APIs pagas.

No Claude, cada papel pode ter `model` (ex.: `opus`, `sonnet`) e `reasoning_effort` (vira `--effort`).
Planejador e revisor podem rodar `git status/diff/log/show`, mas não editam. Se a rodada esbarrar no
limite de uso da conta e a liberação vier em até `limit_max_wait_minutes`, o orquestrador espera e
continua a mesma sessão (`--resume`), sem refazer o trabalho; limites mais longos pausam a tarefa com o
horário de liberação. Falhas de rede têm `network_retries` novas tentativas, também na mesma sessão.

## Regras de segurança (aplicadas pelo código)

- **Arquitetura só muda com aprovação:** o plano passa por aprovação. Se o executor declarar
  `ARQUITETURA_ALTERADA: SIM`, o fluxo para e pede sua autorização.
- **O executor trabalha em branch própria** (`feature/<tarefa>`). Cada rodada é commitada nela; a branch base não é tocada até você aprovar o merge. O orquestrador nunca faz push.
- **O Qwen não modifica arquivos:** o agente local só recebe e devolve texto.
- **Toda implementação precisa de testes:** a etapa de testes é obrigatória. Sem `test_command`, só segue com sua autorização explícita.
- **O revisor não aprova o próprio trabalho:** reviewer e developer precisam de backends diferentes (validado no `config.yaml`).
- **Alterações destrutivas exigem você:** arquivos apagados ou alterações em `protected_paths` (ex.: a ISO original) param o fluxo antes do commit.
- **Loops têm limite:** `max_visits_per_step` (padrão 3) evita ciclos infinitos de implementar, testar e revisar.
- **Dados sensíveis:** prompts com padrões configurados (ex.: CPF) são bloqueados antes de chegar a um agente externo.

## Estrutura

```
config.yaml                 agentes, backends, limites, segurança
main.py                     ponto de entrada
orchestrator/
  main.py                   CLI
  workflow.py               motor: etapas, saltos, pausas, barreiras de segurança
  state.py                  estado da tarefa (state.json + log.md)
  agents/                   papéis e suas regras (planner, developer, reviewer, local_agent)
  integrations/             claude, codex, ollama, manual, mock
  gitutils.py  templating.py  miniyaml.py  ui.py
  function_analysis.py      etapas extract_json / verify / analysis_report, guarda de somente leitura
  function_import.py        importação de listas de funções e contexto por tarefa
  batch.py  concurrency.py  lotes, paralelismo, isolamento e limites por backend
workflows/                  feature_development, bug_fix, code_review, reverse_engineering,
                            ps2_function_analysis, ps2_function_apply, ps2_asm_chunk, ps2_asm_integrate
projects/<Projeto>/
  project.yaml              repo, test_command, protected_paths, docs
  INSTRUCTIONS.md           anexado ao prompt de todos os agentes do projeto
  tasks/<id>/               plan.md, implementation.md, test_results.md,
                            review.md, report.md, log.md, state.json, handoff/
tests/                      python -m unittest discover -s tests -v
```

## Análise de funções PS2 e lotes paralelos

Para decomp/recomp de jogos de PS2 há um fluxo **opcional** (o resto não muda): importe a lista de
funções do Ghidra, cada função (ou grupo pequeno) vira uma tarefa com só o contexto dela, um analista
documenta separando fatos de hipóteses, um revisor independente confere e os verificadores
determinísticos do projeto (montar, linkar, comparar bytes) dão a palavra final sobre correspondência
binária. Lotes rodam em série por padrão ou em paralelo com isolamento.

```powershell
venv\Scripts\python main.py funcoes importar lista.tsv -p MeuProjetoPS2 --listagem disasm.txt
venv\Scripts\python main.py lote run last --paralelo 3
```

Guia completo (configuração, formato da lista, limites, IA × validação byte a byte):
[docs/FUNCOES_PS2.md](docs/FUNCOES_PS2.md).

## Criando workflows

Copie um YAML de [workflows/](workflows/). Tipos de etapa: `agent`, `approval`,
`command`, `git_branch`, `report`, `merge` (e, para análise de funções, `extract_json`, `verify`,
`analysis_report`). `access: read_only` no topo do workflow proíbe etapas de escrita e confere o
repositório antes/depois de cada agente. O fluxo segue a ordem da lista; `next`, `on_fail` e
`on_reject` desviam; `only_on_failure: true` marca etapas que só rodam por
desvio; `skip_unless_file: <caminho>` (relativo à cópia de trabalho) pula a etapa quando o arquivo
não existe ou está vazio. Nos prompts, use `{{task.request}}`, `{{artifacts.plan}}`,
`{{last_failure}}`, `{{feedback}}`, `{{git.diff}}`, `{{project.test_command}}`,
com valor padrão opcional: `{{feedback | (nenhum)}}`.

Veja [docs/ARQUITETURA.md](docs/ARQUITETURA.md) para o desenho interno e o caminho até o LangGraph.
