"""Detecta texto com acentuação corrompida (mojibake) nos arquivos alterados pelo executor.

No Windows, o Codex executa comandos no Windows PowerShell 5.1. Ali, `Get-Content` lê UTF-8 sem BOM
como ANSI (o agente "vê" "DecisÃ£o") e gravações pelo PowerShell podem trocar acentos por "?" ou "�".
Esta checagem pega o resultado nos arquivos antes da revisão e devolve a rodada ao executor.
"""
from __future__ import annotations

import re
from pathlib import Path

TEXT_SUFFIXES = {".cs", ".md", ".json", ".txt", ".yaml", ".yml", ".py", ".html", ".csproj", ".props", ".asmdef"}

# UTF-8 lido como Windows-1252/Latin-1 ("Ã£", "Ã§", "Ã©", "Â "...), caractere de substituição e
# letras raras que surgem de dupla conversão (ex.: "Nǜo" no lugar de "Não").
_MOJIBAKE = re.compile(r"Ã[\u0080-¿ŒœŠšŸŽžƒˆ˜–-›€™]"
                       r"|Â[ -¿]|�|[ǜǘǚǖ]")
# Acento trocado por "?" no meio de uma palavra ("Atualiza??o", "f?sica").
_QUESTION_IN_WORD = re.compile(r"[A-Za-zÀ-ÿ]\?{1,2}[a-zà-ÿ]")
# Em C#, só comentários e textos entre aspas (evita confundir com operadores como a?b).
_CS_COMMENT = re.compile(r"//.*$")
_CS_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')

# URLs e código entre crases têm "?" legítimo ("advisories?ecosystem=pip"): ficam fora da busca do "?".
_URL_OR_CODE = re.compile(r"[a-z][a-z0-9+.-]*://\S+|`[^`]*`", re.IGNORECASE)


def _suspicious_segments(path: Path, line: str) -> list[str]:
    if path.suffix == ".cs":
        segments = _CS_COMMENT.findall(line) + _CS_STRING.findall(line)
    else:
        segments = [line]
    return [_URL_OR_CODE.sub(" ", segment) for segment in segments]


def find_mojibake(repo: Path, paths: list[str], limit: int = 20) -> list[str]:
    """Devolve até `limit` ocorrências no formato "caminho:linha: trecho"."""
    found: list[str] = []
    for rel in paths:
        file = repo / rel
        if file.suffix.lower() not in TEXT_SUFFIXES or not file.is_file():
            continue
        try:
            text = file.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            bad = _MOJIBAKE.search(line)
            if not bad:
                for segment in _suspicious_segments(file, line):
                    bad = _QUESTION_IN_WORD.search(segment)
                    if bad:
                        break
            if bad:
                found.append(f"{rel}:{number}: {line.strip()[:120]}")
                if len(found) >= limit:
                    return found
    return found
