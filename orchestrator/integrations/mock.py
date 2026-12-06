"""Backend simulado para --dry-run e testes. Não chama IA nenhuma."""

from __future__ import annotations

import json
import re

from .base import Backend, RunRequest

_SCHEMA_RE = re.compile(r"orq:schema=(?P<schema>[\w./-]+)(?:\s+mode=(?P<mode>\w+))?")
_ADDR_RE = re.compile(r"orq:function=(?P<name>[\w.$@-]+)@(?P<start>0x[0-9a-fA-F]+)")


def mock_function_analysis(prompt: str, mode: str) -> str:
    """Análise simulada no formato estruturado pedido pelos workflows ps2_function_*."""
    m = _ADDR_RE.search(prompt)
    name, start = (m["name"], m["start"]) if m else ("FUN_desconhecida", "0x0")
    data = {
        "schema": "ps2_function_analysis/1",
        "functions": [{"name": name, "start": start}],
        "summary": f"(simulado) {name} prepara a pilha e retorna.",
        "facts": [{"statement": "A função ajusta o ponteiro de pilha no prólogo.",
                   "evidence": [f"{start}: addiu sp,sp,-0x20 (simulado)"]}],
        "hypotheses": [{"statement": f"{name} é uma rotina de inicialização.", "confidence": "baixa",
                        "evidence": ["chamada logo após o boot (simulado)"],
                        "how_to_verify": "conferir os chamadores no Ghidra"}],
        "questions": ["Quais são os chamadores? (simulado)"],
        "confidence": "baixa",
        "proposals": [],
    }
    if mode == "propose":
        data["proposals"] = [{"kind": "comment", "target": name, "text": "Inicializa o estado (hipótese)."}]
    return ("# Análise (simulada)\n\nNenhuma IA foi chamada.\n\n```json\n"
            + json.dumps(data, ensure_ascii=False, indent=2) + "\n```\n")


class MockBackend(Backend):
    def run(self, req: RunRequest) -> str:
        role = self.role
        schema = _SCHEMA_RE.search(req.prompt or "")
        if schema and role in ("analyst", "planner"):
            return mock_function_analysis(req.prompt, schema["mode"] or "read_only")
        if role == "planner":
            return (
                "# Plano (simulado)\n\n## Contexto\nExecução de teste do orquestrador.\n\n"
                "## Tarefas\n1. Implementar a mudança.\n2. Criar testes.\n\n"
                "## Critérios de aceitação\n- Testes passando.\n"
            )
        if role == "developer":
            if req.mode == "write" and self.cfg.get("write_files"):
                target = req.cwd / self.cfg.get("write_target", "MOCK_CHANGE.md")
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(f"alteração simulada pela etapa {req.step_id}\n")
            return "# Implementação (simulada)\n\nArquivos alterados: nenhum relevante.\n\nARQUITETURA_ALTERADA: NAO\n"
        if role == "reviewer":
            verdicts = self.cfg.get("verdicts")
            verdict = verdicts.pop(0) if isinstance(verdicts, list) and verdicts else self.cfg.get("verdict", "APROVADO")
            return f"# Revisão (simulada)\n\nTudo conferido.\n\nVEREDITO: {verdict}\n"
        return "# Análise local (simulada)\n\nNenhum problema encontrado.\n"
