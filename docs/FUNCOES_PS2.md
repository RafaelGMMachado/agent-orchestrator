# Análise de funções PS2 (decomp/recomp) e lotes paralelos

Extensão **opcional** do orquestrador para documentar e revisar funções de um executável de PS2
(MIPS R5900) com IA, e validar reconstruções com ferramentas determinísticas. Nada do que já existia
mudou de comportamento: projetos sem as opções novas continuam seriais, e os workflows antigos
(inclusive `reverse_engineering`, que segue sendo o de investigação de formatos) estão intactos.

## Arquitetura da extensão

| Peça | Arquivo | O que faz |
|---|---|---|
| Workflow de análise | `workflows/ps2_function_analysis.yaml` | `access: read_only`: analista → JSON validado → revisor independente → verificadores que só leem → relatório |
| Workflow de aplicação | `workflows/ps2_function_apply.yaml` | analista → **sua aprovação** → worktree → executor → montar/linkar/comparar → revisão → relatório → **sua aprovação** do merge (bloqueado sem validação aprovada) |
| Etapas novas | `orchestrator/function_analysis.py` | `extract_json`, `verify`, `analysis_report`; guarda de somente leitura; comparador de bytes (`compare_bytes`) |
| Papel `analyst` | `orchestrator/agents/analyst.py` | read-only; regras de fato × hipótese e de R5900 |
| Importação | `orchestrator/function_import.py` | lê TSV/CSV/JSON, valida, recorta o contexto de cada função, cria tarefas e o manifesto do lote |
| Lotes e paralelismo | `orchestrator/batch.py` | serial (padrão) ou paralelo, com regras de isolamento e travas |
| Limite por backend | `orchestrator/concurrency.py` | semáforos por backend; trava por repositório para `worktree add` e `merge` |

Pontos de extensão usados (todos aditivos): `config.STEP_TYPES`/`ROLES`, `Engine.handlers`, campos
opcionais de `Task` (`params`, `validation`, `batch`) e de `Project` (`vars`, `verification`,
`parallel`, `read_only_paths`, `context`), e um arquivo de controle por tarefa (`.control`) lido
entre etapas para pausar/cancelar.

## Configurar o projeto PS2

O projeto pronto é `projects/JLH-PS2-Recomp/` (o `JLH-DE` não foi alterado). Campos novos do
`project.yaml`, todos opcionais:

```yaml
worktrees_dir: "E:/JusticeLeagueHeroesRecomp-worktrees"   # FORA do repo: permite paralelizar escrita
read_only_paths: ["local-data/target/**", "E:/RetroAchievements/PS2_Justice_League_Heroes/*.csv"]
vars:                       # usados como {{project.vars.nome}}; nenhum caminho fica no código
  reference_elf: "E:/JusticeLeagueHeroesRecomp/local-data/target/SLUS_213.04"
parallel:
  max_tasks: 3              # 1 (padrão) = uma tarefa por vez no projeto
context:
  max_chars: 24000          # contexto por tarefa
  forbidden_suffixes: [".p2s"]   # além de .iso/.bin/.elf/... (nunca vão para prompts)
verification:
  required: false           # true: sem verificador configurado a tarefa pausa
  commands:
    - name: build_ee_entry
      kind: build           # export | assemble | link | build | compare | other (só rótulo)
      command: "powershell -NoProfile -ExecutionPolicy Bypass -File tools/build_ee_entry.ps1"
      writes: repo          # repo (padrão p/ comandos) | task | none
      timeout: 900
    - name: compare_function
      kind: compare
      builtin: compare_bytes
      reference: "{{project.vars.reference_elf}}"
      candidate: "{{workdir}}/local-data/build/ee-entry/entry.elf"
      ranges: functions     # faixas da tarefa | all | [[0x..., 0x...]]
      missing: skip         # função fora do candidato = "ignorado" (padrão: fail)
```

- `writes: repo` só roda no `ps2_function_apply` (dentro da worktree). No `ps2_function_analysis`
  fica registrado como **ignorado**. `writes: task` roda na pasta da tarefa; `writes: none` roda no
  repositório, mas a foto de somente leitura confere que nada mudou.
- Variáveis nos comandos: `{{project.vars.*}}`, `{{workdir}}` (worktree ou repo), `{{task.dir}}`,
  `{{task.params.function.entry}}` etc. Ambiente: `ORQ_TASK_DIR`, `ORQ_MAIN_REPO`,
  `ORQ_FUNCTION_RANGES` (`0x...-0x...,...`).
- `compare_bytes` lê ELF32 little-endian (pelos segmentos `PT_LOAD`) ou binário cru
  (`reference_base`/`candidate_base` = endereço do primeiro byte) e lista as primeiras palavras
  divergentes. Só lê arquivos; nunca executa nem altera a ISO ou o ELF.
- Agentes por projeto: seção `config: agents: analyst/reviewer` e
  `config: engine: max_concurrent_per_backend: {claude: 2, codex: 1}`.

## Formato da lista de funções

Endereços são **sempre hexadecimais** (com ou sem `0x`; `ram:` é aceito). Internamente, o fim de
cada faixa é **exclusivo**. Qualquer erro impede a importação inteira (nada fica pela metade), e a
mensagem lista todos os problemas com o número da linha.

1. **TSV/CSV sem cabeçalho** (scripts do projeto JLH): `entrada, nome, início, fim_inclusivo[, tamanho]`.
   Várias linhas com a mesma entrada = função com mais de uma faixa. Listas que gravaram o texto
   literal `\t` como separador também são aceitas. `--fim-exclusivo` muda a 4ª coluna para exclusiva.
2. **TSV/CSV com cabeçalho** (ex.: janela *Functions* do Ghidra exportada): colunas reconhecidas
   `name`, `start`/`address`/`location`/`entry`, `end` (exclusivo; `--fim-inclusivo` inverte),
   `end_inclusive`, `size`/`function size` (decimal, ou hex com `0x`), `signature`, `source_file`,
   `calls`, `data_refs`, `notes`, `disassembly_file`, `pseudocode_file`.
3. **JSON**: lista de objetos ou `{"functions": [...]}` com as mesmas chaves; `ranges` aceita
   `[["0x00100000", "0x00100040"]]`; `disassembly`/`pseudocode` aceitam o texto.

Validações: nome obrigatório, faixa não vazia, alinhamento de 4 bytes, sem sobreposição entre
funções, nome repetido com outra entrada, tamanho coerente com a faixa.

### Contexto de cada tarefa (só o necessário)

`function_context.md` traz, por função: tabela (entrada, faixas, tamanho, assinatura), disassembly,
pseudocódigo, chamadas e referências de dados. Origem do disassembly, nesta ordem: texto no JSON →
`disassembly_file` → `--contexto-dir` (`<nome>.s|.asm|.dis|.txt`, `<nome>.c`) → recorte de
`--listagem` (objdump ou Ghidra) **apenas pelas faixas da função**. Chamadas (`jal`) e referências
`lui`+offset são derivadas quando não informadas e marcadas como heurística; `--simbolos mapa.csv`
anota endereços com rótulos externos (RetroAchievements) **como hipótese**. Arquivos binários e
extensões proibidas são recusados.

## Rodar

```powershell
cd E:\Orquestrador_IA
venv\Scripts\python main.py projeto JLH-PS2-Recomp

# 1) Validar a lista (não cria nada)
venv\Scripts\python main.py funcoes importar E:\JusticeLeagueHeroesRecomp\local-data\function-ranges-31c1.txt --check

# 2) Criar o lote (1 função por tarefa; --grupo 3 = até 3 funções independentes por tarefa)
venv\Scripts\python main.py funcoes importar E:\JusticeLeagueHeroesRecomp\local-data\function-ranges-31c1.txt `
    --listagem E:\JusticeLeagueHeroesRecomp\local-data\SLUS_213.04.text.disasm.txt `
    --simbolos E:\RetroAchievements\PS2_Justice_League_Heroes\mapa.csv `
    --analista claude:opus --revisor codex

# 3a) Lote serial (padrão: uma tarefa por vez, com o console normal e as perguntas de sempre)
venv\Scripts\python main.py lote run last

# 3b) Lote paralelo (limitado por parallel.max_tasks do projeto; nunca pergunta: pausa)
venv\Scripts\python main.py lote run last --paralelo 3 --auto-approve

venv\Scripts\python main.py lote status last      # IA (revisão) x validação x bytes, por tarefa
venv\Scripts\python main.py pause <ID>            # pausa ao fim da etapa atual
venv\Scripts\python main.py cancel <ID>           # cancela ao fim da etapa atual (branch/worktree ficam)
venv\Scripts\python main.py resume <ID>           # retoma do ponto em que parou
```

Uma função avulsa: `main.py funcoes adicionar FUN_0031c208 --inicio 0x0031c208 --fim 0x0031c24c
--listagem ... [--executar]`. O fluxo manual continua igual: `main.py run -w ps2_function_analysis
"descrição livre"`. Modo de propostas: `--modo propose` (o analista sugere comentários/nomes/código
em `proposals`; nada é aplicado). Para aplicar, use `-w ps2_function_apply`.
Teste sem gastar nada: `--dry-run` na importação.

Artefatos por tarefa (`projects/<P>/tasks/<id>/`): `function_context.md`, `function.json`,
`analysis.md` + `analysis.json` (IA), `review.md` (IA), `verification.md` + `verification.json` e
`verification/*.log` (determinístico), `report.md` e `summary.json` (separa os dois).
Manifesto do lote: `projects/<P>/batches/<lote>.json`.

## Limites, isolamento e aprovação

- **Serial é o padrão.** `--paralelo N` só vale até `parallel.max_tasks` do projeto (padrão 1).
  A interface web segue a mesma regra (sem `parallel`, uma tarefa por projeto, como antes).
- **Isolamento:** workflow `read_only` → cada tarefa só escreve na própria pasta; agentes rodam em
  modo leitura (Claude sem Edit/Write, Codex com sandbox read-only, Ollama só texto) e o repositório
  é fotografado (git status sem locks + `read_only_paths`) antes/depois de cada etapa. Qualquer
  alteração **pausa** a tarefa como violação e lista os arquivos (nada é desfeito automaticamente).
  Workflow que escreve → paralelo só com `worktrees_dir` fora do repo; sem isso, roda sozinho.
- **Travas:** tarefas com a mesma função (`fn:`), o mesmo arquivo-fonte (`src:`) ou a trava do
  workflow (`resource_locks`; no `ps2_function_apply`, os arquivos de integração) nunca rodam juntas.
  `git worktree add` e `merge` são serializados por repositório.
- **Chamadas simultâneas:** `engine.max_concurrent_per_backend` (ex.: `claude: 2`, `codex: 1`).
- **Aprovação humana:** no paralelo, toda aprovação crítica **pausa** a tarefa (nunca é aprovada
  sozinha, salvo `--approve-critical`, que só deve ser usado depois de revisar). Não há merge
  automático: o `merge` do `ps2_function_apply` pede sua aprovação e é bloqueado se a validação
  determinística não passou. Handoff manual no paralelo pausa a tarefa (responda e use `resume`).
- **Pausar/cancelar/retomar** atua só na tarefa indicada, entre etapas: a etapa em andamento termina,
  o estado é gravado e as outras tarefas não são afetadas.

## Análise de IA × validação byte a byte

| | Análise de IA | Validação determinística |
|---|---|---|
| Quem produz | analista e revisor (Claude, Codex, Ollama, manual) | comandos do projeto + `compare_bytes` |
| Onde fica | `analysis.*`, `review.md` | `verification.*`, `task.validation` |
| O que significa | documentação, hipóteses, confiança | montou/linkou? bytes idênticos? |
| Prova correspondência? | **nunca** (`is_proof_of_match: false`) | sim, se `status: passed` e `byte_match: true` |

Se os bytes divergem, a tarefa termina como **falha de validação** (status `failed`, relatório com
"FALHA DE VALIDAÇÃO", diagnóstico anexado), mesmo que o revisor tenha aprovado a análise.

## Limitações conhecidas (JLH)

- O repositório `E:\JusticeLeagueHeroesRecomp` ainda não tem commits: `git worktree` (e portanto o
  `ps2_function_apply`) só funciona depois do commit inicial. O `ps2_function_analysis` funciona já.
- `tools/build_ee_entry.ps1` acha o ELF de referência e as fontes relativos à própria pasta; numa
  worktree, `local-data/` (ignorada pelo git) não existe e o build falha. Ajuste sugerido no projeto
  JLH (não feito aqui): aceitar o caminho do ELF por parâmetro ou por `ORQ_MAIN_REPO`.
- O build atual monta um bloco fixo de fontes (`startup_*.s`) e compara só a faixa do `entry`;
  funções fora de `entry.elf` aparecem como "ignorado" (`missing: skip`).
- Referências `$gp`-relativas não são resolvidas na heurística de dados (falta o valor de `$gp`).
- A pausa é cooperativa: uma chamada de agente em andamento não é interrompida.

## Fase de assembly: trechos em paralelo (Codex, sem planejador nem revisor)

Objetivo: cobrir em assembly o código antes do entry point (`0x00100000–0x0031BFB7`) e outras
faixas, sempre com o byte gate como critério. Três passos:

1. **Exportar as faixas do Ghidra, uma única vez e em série** (o Ghidra trava o projeto):
   `ExportFunctionsInRange.java 100000 31bfb8 local-data/function-ranges-pre-entry.txt`, com
   `-noanalysis -readOnly`.
2. **Trechos em paralelo** (`workflows/ps2_asm_chunk.yaml`): `funcoes trechos` divide a faixa só em
   pontos fora de qualquer função (inclusive corpos não contíguos). Cada tarefa roda numa worktree
   própria, e o Codex gera e corrige **somente** `src/asm/ee/pre_entry/text_<início>_<fim>.s` com
   `projects/JLH-PS2-Recomp/tools/gen_asm_chunk.py`, que tem a mesma lógica do `extend_assembly.py`,
   mas emite em ordem de endereço para o trecho linkar sozinho. O orquestrador valida com
   `check_asm_chunk.ps1` (monta, linka no endereço original, confere o SHA-256 do ELF, o tamanho e
   cada palavra) e com o `compare_bytes`. Divergência volta ao Codex; o merge só acontece com
   validação aprovada **e** com a sua aprovação. Como cada trecho só cria o próprio arquivo, os
   merges não conflitam.
3. **Integração, em série** (`workflows/ps2_asm_integrate.yaml`): uma única tarefa inclui os
   trechos no `entry.ld` e no `build_ee_entry.ps1`, faz o build ler o ELF de `ORQ_MAIN_REPO` dentro
   da worktree e estende o byte gate de forma contígua.

```powershell
venv\Scripts\python main.py funcoes trechos E:\JusticeLeagueHeroesRecomp\local-data\function-ranges-pre-entry.txt `
    -p JLH-PS2-Recomp --inicio 0x00100000 --fim 0x0031BFB8 --tamanho 0x20000 --check   # só mostra a divisão
venv\Scripts\python main.py funcoes trechos ... (mesmo comando sem --check)              # cria o lote
venv\Scripts\python main.py lote run last --paralelo 3                                  # Codex em paralelo
venv\Scripts\python main.py lote status last
venv\Scripts\python main.py resume <ID>      # aprovar o merge de cada trecho validado
venv\Scripts\python main.py run -w ps2_asm_integrate "Integrar os trechos pre_entry no build principal"
```

Use sempre `-p JLH-PS2-Recomp` (ou selecione o projeto) nos comandos `lote`: sem ele vale o projeto atual.

**Dividir o lote entre executores.** `--backends codex:3,claude:2` reparte as tarefas: cada uma, ao
começar, vai para o backend com vaga (no máximo N simultâneas em cada) e a escolha fica gravada na
tarefa (`params.agents.developer.backend`), então um `resume` ou uma volta ao executor usa o mesmo.
O paralelismo padrão vira a soma, limitado por `parallel.max_tasks` (5 no JLH). `--papel` muda o papel
que recebe a divisão (padrão `developer`). O byte gate é o mesmo para todos.

```powershell
venv\Scripts\python main.py lote run last -p JLH-PS2-Recomp --backends codex:3,claude:2
```

Cada tarefa é relida do disco antes de começar: tarefas já concluídas ou em execução por outro processo
(outro lote, a interface, um `resume`) são puladas, então dá para relançar um lote ou rodar dois sobre
as mesmas tarefas sem executar nenhuma duas vezes.

`--fim` é exclusivo. Funções cujo corpo cruza a borda da região viram `.word`, como lacunas. Linhas
de 5 colunas cuja faixa não bate com o tamanho (extensão de função não contígua) são conferidas contra
as faixas reais; no modo trechos, sem faixas reais, a extensão inteira é usada de forma conservadora.

## Fase de dados: seções carregadas do ELF em paralelo

Depois do `.text`, o restante do segmento carregado (no JLH: `.vutext`, `.data`, `.rodata`,
`.gcc_except_table`, `.sdata`, de `0x0039FFD8` a `0x003FA827`) segue o mesmo padrão, com o workflow
`ps2_data_chunk` e o gerador `projects/JLH-PS2-Recomp/tools/gen_data_chunk.py`:

```powershell
venv\Scripts\python main.py funcoes dados -p JLH-PS2-Recomp --inicio 0x0039FFD8 --fim 0x003FA828 --tamanho 0x10000 --check
venv\Scripts\python main.py funcoes dados -p JLH-PS2-Recomp --inicio 0x0039FFD8 --fim 0x003FA828 --tamanho 0x10000
venv\Scripts\python main.py lote run last -p JLH-PS2-Recomp --paralelo 4
```

- As seções vêm dos cabeçalhos do ELF de referência (`--elf`, padrão `vars.reference_elf`); só a
  tabela de seções é lida. Há corte obrigatório no início de cada seção; pedaços pequenos (padding,
  seção de poucos bytes) juntam ao trecho seguinte; seções grandes viram partes alinhadas a 16 bytes.
- Cada pedaço vira uma seção de entrada com o nome da seção de origem e o endereço
  (`.rodata.d_003c8200`), para a integração final recolocá-los nas seções certas. Padding entre seções
  fica com a seção seguinte. Strings C legíveis e alinhadas viram `.asciz`; o resto, `.word`.
- Arquivos em `src/asm/ee/data/data_<início>_<fim>.s`. O byte gate é o mesmo `check_asm_chunk.ps1`
  (o script de link aceita `.text*`, `.vutext*`, `.data*`, `.rodata*`, `.gcc_except_table*`, `.sdata*`).
- Próximo passo depois dos merges: incluir os dados no build principal e reproduzir o ELF inteiro
  (cabeçalhos, overlays DVP, `.reginfo`, `.shstrtab` e tabela de seções) até o SHA-256 bater.
