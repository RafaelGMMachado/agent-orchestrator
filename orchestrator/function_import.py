"""Importa listas de funções (TSV/CSV/JSON exportados do Ghidra) e cria tarefas por função ou grupo.

Formatos aceitos (detalhes em docs/FUNCOES_PS2.md):

* TSV/CSV SEM cabeçalho, como o exportado pelos scripts do projeto JLH:
      entrada<TAB>nome<TAB>início<TAB>fim_inclusivo[<TAB>tamanho]
  Várias linhas com a mesma entrada = função com mais de uma faixa (corpo não contíguo).
* TSV/CSV COM cabeçalho (separador tab, ";" ou ","). Colunas reconhecidas (sem diferenciar
  maiúsculas/acentos): name/nome/function, start/address/location/entry, end (exclusivo),
  end_inclusive/last, size/function size, signature, source_file, calls, data_refs, notes,
  disassembly_file, pseudocode_file.
* JSON: lista de objetos, ou {"functions": [...]}, com as mesmas chaves; "ranges" aceita
  [[início, fim_exclusivo], ...]; "disassembly"/"pseudocode" aceitam o texto direto.

Endereços são sempre hexadecimais (com ou sem 0x; "ram:" é aceito). Internamente o fim de cada
faixa é EXCLUSIVO. Nada é criado se houver qualquer erro na lista.
"""

from __future__ import annotations

import bisect
import csv
import io
import json
import re
import struct
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import ConfigError, Project
from .state import Task, slugify

DEFAULT_FORBIDDEN_SUFFIXES = {".iso", ".bin", ".elf", ".chd", ".cso", ".img", ".raw", ".dump", ".p2s", ".pbp",
                              ".irx", ".rom", ".mdf", ".nrg"}
MAX_GROUP = 10
DEFAULT_MAX_CONTEXT_CHARS = 24000
MAX_CONTEXT_FILE = 64 * 1024 * 1024

ALIASES = {
    "name": {"name", "nome", "function", "function name", "funcao", "label", "symbol"},
    "entry": {"entry", "entry point", "entrada"},
    "start": {"start", "address", "location", "inicio", "endereco", "start address", "range_start", "addr"},
    "end": {"end", "fim", "end address", "range_end_exclusive"},
    "end_inclusive": {"end_inclusive", "last", "fim_inclusivo", "range_end", "end (inclusive)"},
    "size": {"size", "function size", "tamanho", "length", "len"},
    "signature": {"signature", "function signature", "assinatura", "prototype"},
    "source_file": {"source_file", "source", "arquivo", "asm_file", "file"},
    "calls": {"calls", "callees", "chamadas"},
    "data_refs": {"data_refs", "data references", "referencias", "refs"},
    "notes": {"notes", "observacoes", "notas", "comment", "comments"},
    "disassembly_file": {"disassembly_file", "disasm_file", "asm"},
    "pseudocode_file": {"pseudocode_file", "decomp_file", "c_file"},
}


class FunctionListError(ConfigError):
    """Lista de funções inválida (mensagem lista todos os problemas encontrados)."""


@dataclass
class FunctionRecord:
    name: str
    entry: int
    ranges: list = field(default_factory=list)  # [(início, fim_exclusivo)]
    signature: str = ""
    source_file: str = ""
    calls: list = field(default_factory=list)
    data_refs: list = field(default_factory=list)
    notes: str = ""
    disassembly: str = ""
    pseudocode: str = ""
    disassembly_file: str = ""
    pseudocode_file: str = ""
    origin: str = ""  # "linha N" / "item N"

    @property
    def size(self) -> int:
        return sum(b - a for a, b in self.ranges)

    def to_params(self) -> dict:
        return {
            "name": self.name, "entry": hx(self.entry),
            "ranges": [[hx(a), hx(b)] for a, b in self.ranges], "size": self.size,
            # extensão total (fim exclusivo): útil em templates para funções de faixa única
            "start": hx(min(a for a, _ in self.ranges)), "end": hx(max(b for _, b in self.ranges)),
            "signature": self.signature, "source_file": self.source_file,
            "calls": list(self.calls), "data_refs": list(self.data_refs), "notes": self.notes,
        }


def hx(v: int) -> str:
    return f"0x{v:08x}"


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text.strip().lower().replace("﻿", ""))


def parse_address(value, what: str = "endereço") -> int:
    text = str(value).strip().lower()
    if not text:
        raise ValueError(f"{what} vazio")
    if ":" in text:
        text = text.split(":", 1)[1]
    text = text.removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{1,8}", text):
        raise ValueError(f"{what} inválido {value!r} (use hexadecimal, ex.: 0x00102d40)")
    return int(text, 16)


def parse_size(value) -> int:
    text = str(value).strip().lower()
    if not text:
        raise ValueError("tamanho vazio")
    try:
        return int(text, 16) if text.startswith("0x") else int(text, 10)
    except ValueError:
        raise ValueError(f"tamanho inválido {value!r} (decimal, ou hexadecimal com 0x)") from None


def _split_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in re.split(r"[|;,\s]+", str(value or "")) if x.strip()]


# ===================================================================== leitura
def load_function_list(path: Path, end_inclusive: bool | None = None, strict: bool = True) -> list[FunctionRecord]:
    path = Path(path)
    if not path.is_file():
        raise FunctionListError(f"lista de funções não encontrada: {path}")
    raw = path.read_bytes()
    if b"\x00" in raw[:8192]:
        raise FunctionListError(f"{path.name}: parece binário; exporte a lista como texto (TSV/CSV/JSON)")
    text = raw.decode("utf-8-sig", errors="replace")
    fmt = "json" if path.suffix.lower() == ".json" or text.lstrip()[:1] in ("[", "{") else "table"
    return parse_function_list(text, fmt, path.name, end_inclusive, strict)


def parse_function_list(text: str, fmt: str = "table", source: str = "lista",
                        end_inclusive: bool | None = None, strict: bool = True) -> list[FunctionRecord]:
    if not (text or "").strip():
        raise FunctionListError(f"{source}: arquivo vazio, nenhuma função para importar")
    errors: list[str] = []
    rows = _rows_json(text, source, errors) if fmt == "json" else _rows_table(text, source, errors, end_inclusive)
    records = _group_rows(rows, errors, strict)
    if not records and not errors:
        errors.append("nenhuma função encontrada (só cabeçalho ou comentários?)")
    if not errors and strict:
        _check_overlaps(records, errors)
    if errors:
        shown = errors[:40] + ([f"... e mais {len(errors) - 40} problema(s)"] if len(errors) > 40 else [])
        raise FunctionListError(f"{source}: {len(errors)} problema(s); nada foi importado:\n"
                                + "\n".join(f"  - {e}" for e in shown))
    return records


def _rows_table(text: str, source: str, errors: list, end_inclusive: bool | None) -> list[dict]:
    lines = [(n, l) for n, l in enumerate(text.splitlines(), 1) if l.strip() and not l.lstrip().startswith("#")]
    if not lines:
        return []
    first = lines[0][1]
    if "\t" not in first and "\\t" in first:
        # Export que gravou a sequência literal "\t" em vez do caractere TAB (visto nas listas do JLH).
        lines = [(n, l.replace("\\t", "\t")) for n, l in lines]
        first = lines[0][1]
    delim = "\t" if "\t" in first else (";" if ";" in first else ",")
    parsed = [(n, next(csv.reader(io.StringIO(l), delimiter=delim))) for n, l in lines]
    header_cells = [_norm(c) for c in parsed[0][1]]
    columns = {}
    for i, cell in enumerate(header_cells):
        for key, names in ALIASES.items():
            if cell in names and key not in columns:
                columns[key] = i
    rows = []
    if "name" in columns or "start" in columns or "entry" in columns:
        if "name" not in columns or not ({"start", "entry"} & set(columns)):
            errors.append(f"cabeçalho precisa de uma coluna de nome e uma de endereço (achei: {parsed[0][1]})")
            return []
        if not ({"end", "end_inclusive", "size"} & set(columns)) and "ranges" not in columns:
            errors.append("cabeçalho precisa de 'end' (exclusivo), 'end_inclusive' ou 'size'")
            return []
        for n, cells in parsed[1:]:
            row = {k: (cells[i].strip() if i < len(cells) else "") for k, i in columns.items()}
            row["_origin"] = f"linha {n}"
            if end_inclusive and row.get("end"):
                row["end_inclusive"] = row.pop("end")
            rows.append(row)
        return rows
    # Sem cabeçalho: formato dos scripts do projeto (entrada, nome, início, fim inclusivo[, tamanho]).
    for n, cells in parsed:
        cells = [c.strip() for c in cells]
        if len(cells) not in (4, 5):
            errors.append(f"linha {n}: esperado 4 ou 5 colunas (entrada, nome, início, fim_inclusivo[, tamanho]) "
                          f"sem cabeçalho, ou um cabeçalho com nomes de coluna; achei {len(cells)}")
            continue
        row = {"entry": cells[0], "name": cells[1], "start": cells[2], "_origin": f"linha {n}"}
        if end_inclusive is False:
            row["end"] = cells[3]
        else:
            row["end_inclusive"] = cells[3]
        if len(cells) == 5:
            row["range_size"] = cells[4]
        rows.append(row)
    return rows


def _rows_json(text: str, source: str, errors: list) -> list[dict]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        errors.append(f"JSON inválido: {exc}")
        return []
    if isinstance(data, dict):
        data = data.get("functions")
    if not isinstance(data, list):
        errors.append('JSON deve ser uma lista de funções ou {"functions": [...]}')
        return []
    rows = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            errors.append(f"item {i}: precisa ser um objeto")
            continue
        row = {}
        for key, value in item.items():
            k = _norm(key)
            target = next((canon for canon, names in ALIASES.items() if k in names or k == canon), None)
            row[target or key] = value
        row["_origin"] = f"item {i}"
        rows.append(row)
    return rows


def _group_rows(rows: list[dict], errors: list, strict: bool = True) -> list[FunctionRecord]:
    by_key: dict[tuple, FunctionRecord] = {}
    names: dict[str, int] = {}
    # Linhas de 5 colunas cuja faixa não bate com o tamanho: são a EXTENSÃO (menor..maior endereço) de uma
    # função não contígua, com o tamanho total do corpo; as faixas reais vêm de outras linhas/arquivos.
    span_rows: dict[tuple, tuple] = {}
    for row in rows:
        where = row.get("_origin", "?")
        name = str(row.get("name") or "").strip()
        if not name or "\n" in name:
            errors.append(f"{where}: nome da função ausente")
            continue
        try:
            ranges = []
            if row.get("ranges"):
                for pair in row["ranges"]:
                    a, b = (pair.get("start"), pair.get("end")) if isinstance(pair, dict) else pair
                    ranges.append((parse_address(a, "início"), parse_address(b, "fim")))
            else:
                start = parse_address(row.get("start") or row.get("entry"), "início")
                if str(row.get("end") or "").strip():
                    end = parse_address(row["end"], "fim")
                elif str(row.get("end_inclusive") or "").strip():
                    end = parse_address(row["end_inclusive"], "fim inclusivo") + 1
                elif str(row.get("size") or "").strip():
                    end = start + parse_size(row["size"])
                else:
                    raise ValueError("informe end (exclusivo), end_inclusive ou size")
                if str(row.get("range_size") or "").strip() and parse_size(row["range_size"]) != end - start:
                    span_rows[(None, str(row.get("name") or "").strip(), row.get("entry"))] = (
                        (start, end), parse_size(row["range_size"]), where)
                else:
                    ranges.append((start, end))
            if not ranges and not str(row.get("entry") or "").strip():
                continue
            entry = parse_address(row["entry"], "entrada") if str(row.get("entry") or "").strip() else ranges[0][0]
            for a, b in ranges:
                if b <= a:
                    raise ValueError(f"faixa vazia ou invertida {hx(a)}–{hx(b)}")
                if a % 4 or b % 4:
                    raise ValueError(f"faixa {hx(a)}–{hx(b)} não alinhada a 4 bytes (instruções MIPS)")
                if b > 0x1_0000_0000:
                    raise ValueError("endereço acima de 32 bits")
        except (ValueError, TypeError, AttributeError) as exc:
            errors.append(f"{where} ({name}): {exc}")
            continue
        if strict and name in names and names[name] != entry:
            errors.append(f"{where}: nome '{name}' repetido com outra entrada ({hx(names[name])} e {hx(entry)})")
            continue
        names[name] = entry
        rec = by_key.get((entry, name))
        if rec is None:
            rec = FunctionRecord(name=name, entry=entry, origin=where)
            by_key[(entry, name)] = rec
            rec.signature = str(row.get("signature") or "").strip()
            rec.source_file = str(row.get("source_file") or "").strip()
            rec.calls = _split_list(row.get("calls"))
            rec.data_refs = _split_list(row.get("data_refs"))
            rec.notes = str(row.get("notes") or "").strip()
            rec.disassembly = str(row.get("disassembly") or "")
            rec.pseudocode = str(row.get("pseudocode") or "")
            rec.disassembly_file = str(row.get("disassembly_file") or "").strip()
            rec.pseudocode_file = str(row.get("pseudocode_file") or "").strip()
        for r in ranges:
            if r not in rec.ranges:
                rec.ranges.append(r)
    for (_, name, raw_entry), (span, size, where) in span_rows.items():
        entry = parse_address(raw_entry, "entrada")
        rec = by_key.get((entry, name))
        if rec is not None and rec.ranges:
            total = sum(b - a for a, b in rec.ranges)
            if total != size:
                errors.append(f"{where} ({name}): tamanho {size} ≠ soma das faixas reais ({total} bytes)")
            continue
        if strict:
            errors.append(f"{where} ({name}): {hx(span[0])}–{hx(span[1])} tem {span[1] - span[0]} bytes mas o "
                          f"tamanho é {size}: função não contígua sem as faixas reais (exporte com "
                          "ExportFunctionsInRange.java, 4 colunas por faixa)")
            by_key.pop((entry, name), None)
        elif rec is not None:
            rec.ranges = [span]  # planejamento de trechos: a extensão inteira é conservadora
            rec.notes = (rec.notes + " extensão de função não contígua (faixas reais ausentes)").strip()
    for rec in list(by_key.values()):
        if not rec.ranges:
            by_key.pop((rec.entry, rec.name), None)
        rec.ranges.sort()
    return sorted(by_key.values(), key=lambda r: r.entry)


def _check_overlaps(records: list[FunctionRecord], errors: list) -> None:
    spans = sorted((a, b, r.name) for r in records for a, b in r.ranges)
    for (a1, b1, n1), (a2, b2, n2) in zip(spans, spans[1:]):
        if a2 < b1:
            errors.append(f"faixas sobrepostas: {n1} {hx(a1)}–{hx(b1)} e {n2} {hx(a2)}–{hx(b2)}")


# ================================================================ contexto
def check_context_file(path: Path, project: Project | None) -> Path:
    """Só texto entra nos prompts: nada de ISO, ELF ou outros binários do jogo."""
    path = Path(path)
    forbidden = set(DEFAULT_FORBIDDEN_SUFFIXES)
    if project is not None:
        forbidden |= {s.lower() for s in (project.context or {}).get("forbidden_suffixes", [])}
    if path.suffix.lower() in forbidden:
        raise FunctionListError(f"{path}: extensão {path.suffix} não pode ir para prompts (binário/ISO)")
    if not path.is_file():
        raise FunctionListError(f"arquivo de contexto não encontrado: {path}")
    if path.stat().st_size > MAX_CONTEXT_FILE:
        raise FunctionListError(f"{path}: grande demais para contexto ({path.stat().st_size} bytes)")
    with open(path, "rb") as fh:
        if b"\x00" in fh.read(8192):
            raise FunctionListError(f"{path}: arquivo binário não pode ir para prompts")
    return path


_LISTING_ADDR = re.compile(r"^\s*(?:[a-z]+:)?([0-9a-fA-F]{5,8}):?\s")


def slice_listing(listing: Path, records: list[FunctionRecord], max_lines: int = 4000) -> dict[str, list[str]]:
    """Recorta, de uma listagem de disassembly (objdump ou Ghidra), só as linhas das faixas pedidas."""
    spans = sorted((a, b, r.name) for r in records for a, b in r.ranges)
    starts = [s[0] for s in spans]
    out: dict[str, list[str]] = {r.name: [] for r in records}
    with open(listing, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = _LISTING_ADDR.match(line)
            if not m:
                continue
            addr = int(m.group(1), 16)
            i = bisect.bisect_right(starts, addr) - 1
            if i >= 0 and addr < spans[i][1]:
                bucket = out[spans[i][2]]
                if len(bucket) < max_lines:
                    bucket.append(line.rstrip("\n"))
    return out


def load_symbols(path: Path) -> dict[int, str]:
    """Mapa externo endereço -> rótulo (ex.: mapa.csv do RetroAchievements: endereço;rótulo;descrição)."""
    text = check_context_file(path, None).read_text(encoding="utf-8-sig", errors="replace")
    symbols = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        delim = "\t" if "\t" in line else (";" if ";" in line else ",")
        cells = next(csv.reader(io.StringIO(line), delimiter=delim))
        try:
            addr = parse_address(cells[0])
        except (ValueError, IndexError):
            continue  # cabeçalho ou linha sem endereço
        label = " — ".join(c.strip() for c in cells[1:3] if c.strip())
        symbols[addr] = label[:160]
    return symbols


_JAL = re.compile(r"\bjal\s+(?:0x)?([0-9a-fA-F]{5,8})\b|\bjal\s+([A-Za-z_][\w@$.:]*)")
_LUI = re.compile(r"\blui\s+(\w+)\s*,\s*(0x[0-9a-fA-F]+|\d+)")
_USE = re.compile(r"\b(?:addiu|ori|l[bhwdq]u?|s[bhwdq]|lwc1|swc1|lqc2|sqc2)\s+(\w+)\s*,\s*(?:(\w+)\s*,\s*)?"
                  r"(-?0x[0-9a-fA-F]+|-?\d+)(?:\((\w+)\))?")


def derive_calls(disasm: str, by_addr: dict[int, str]) -> list[str]:
    calls = []
    for m in _JAL.finditer(disasm):
        if m.group(1):
            addr = int(m.group(1), 16)
            label = f"{by_addr[addr]} ({hx(addr)})" if addr in by_addr else hx(addr)
        else:
            label = m.group(2)
        if label not in calls:
            calls.append(label)
    return calls[:60]


def derive_data_refs(disasm: str) -> list[int]:
    """Heurística: lui rX,HI seguido de addiu/load/store com offset sobre rX. Só candidatos."""
    hi: dict[str, int] = {}
    refs: list[int] = []
    for line in disasm.splitlines():
        m = _LUI.search(line)
        if m:
            hi[m.group(1)] = int(m.group(2), 0) & 0xFFFF
            continue
        m = _USE.search(line)
        if not m:
            continue
        base = m.group(4) or m.group(2)
        if base in hi:
            imm = int(m.group(3), 0)
            if imm >= 0x8000:
                imm -= 0x10000
            if re.search(r"\bori\b", line):
                addr = (hi[base] << 16) | (imm & 0xFFFF)
            else:
                addr = ((hi[base] << 16) + imm) & 0xFFFFFFFF
            if addr not in refs:
                refs.append(addr)
    return refs[:60]


def build_context(recs: list[FunctionRecord], *, listing_slices: dict | None, context_dir: Path | None,
                  list_dir: Path, symbols: dict, by_addr: dict, project: Project | None,
                  max_chars: int) -> str:
    budget = max(2000, max_chars // max(1, len(recs)))
    parts = []
    for r in recs:
        disasm, dsrc = r.disassembly, "lista importada" if r.disassembly else ""
        pseudo, psrc = r.pseudocode, "lista importada" if r.pseudocode else ""
        if not disasm and r.disassembly_file:
            f = check_context_file((list_dir / r.disassembly_file), project)
            disasm, dsrc = f.read_text(encoding="utf-8", errors="replace"), f.name
        if not pseudo and r.pseudocode_file:
            f = check_context_file((list_dir / r.pseudocode_file), project)
            pseudo, psrc = f.read_text(encoding="utf-8", errors="replace"), f.name
        if context_dir:
            for cand in (r.name, hx(r.entry), f"{r.entry:08x}"):
                if not disasm:
                    for ext in (".s", ".asm", ".dis", ".txt"):
                        f = Path(context_dir) / f"{cand}{ext}"
                        if f.is_file():
                            disasm, dsrc = check_context_file(f, project).read_text(encoding="utf-8", errors="replace"), f.name
                            break
                if not pseudo and (Path(context_dir) / f"{cand}.c").is_file():
                    f = check_context_file(Path(context_dir) / f"{cand}.c", project)
                    pseudo, psrc = f.read_text(encoding="utf-8", errors="replace"), f.name
        if not disasm and listing_slices is not None and listing_slices.get(r.name):
            disasm, dsrc = "\n".join(listing_slices[r.name]), "recorte da listagem por faixa de endereço"
        calls = r.calls or derive_calls(disasm, by_addr)
        refs = r.data_refs or [hx(a) for a in derive_data_refs(disasm)]
        if not r.calls and calls:
            r.calls = calls
        if not r.data_refs and refs:
            r.data_refs = refs
        ranges = ", ".join(f"{hx(a)}–{hx(b)}" for a, b in r.ranges)
        block = [
            f"<!-- orq:function={r.name}@{hx(r.entry)} -->",
            f"## Função {r.name}", "",
            "| Campo | Valor |", "|---|---|",
            f"| Nome atual | {r.name} |", f"| Entrada | {hx(r.entry)} |",
            f"| Faixas (fim exclusivo) | {ranges} |", f"| Tamanho | {r.size} bytes ({r.size // 4} instruções) |",
        ]
        if r.signature:
            block.append(f"| Assinatura (Ghidra; hipótese) | `{r.signature}` |")
        if r.source_file:
            block.append(f"| Arquivo-fonte | {r.source_file} |")
        half = budget // 2
        block += ["", f"### Disassembly ({dsrc or 'não fornecido'})", ""]
        block += [f"```asm\n{_cut(disasm, half)}\n```" if disasm else "(sem disassembly: peça na seção questions)"]
        block += ["", f"### Pseudocódigo do Ghidra ({psrc or 'não fornecido'})", ""]
        block += [f"```c\n{_cut(pseudo, half // 2)}\n```" if pseudo else "(não fornecido)"]
        block += ["", "### Chamadas" + ("" if r.calls and not calls else " (derivadas do disassembly)"), ""]
        block += [f"- {c}" for c in calls] or ["(nenhuma encontrada)"]
        block += ["", "### Referências de dados" + (" (informadas)" if r.data_refs and not refs else
                                                     " (candidatas: heurística lui+offset; confirmar)"), ""]
        for ref in refs:
            try:
                label = symbols.get(parse_address(ref))
            except ValueError:
                label = None
            block.append(f"- {ref}" + (f" — mapa externo (HIPÓTESE, confirmar): {label}" if label else ""))
        if not refs:
            block.append("(nenhuma encontrada)")
        if r.notes:
            block += ["", "### Observações", "", r.notes]
        parts.append("\n".join(block))
    return "# Contexto da tarefa (somente o necessário para estes endereços)\n\n" + "\n\n".join(parts) + "\n"


def _cut(text: str, limit: int) -> str:
    text = text.strip("\n")
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} caracteres omitidos; peça o restante em questions]"


# ================================================================== tarefas
def batches_dir(project: Project) -> Path:
    return project.dir / "batches"


def make_agents_param(analyst: str | None, reviewer: str | None, account: str | None = None) -> dict:
    from .integrations import BACKENDS

    agents = {}
    for role, spec in (("analyst", analyst), ("reviewer", reviewer)):
        if not spec:
            continue
        backend, _, model = spec.partition(":")
        if backend not in BACKENDS:
            raise ConfigError(f"backend '{backend}' desconhecido para {role} (opções: {', '.join(BACKENDS)})")
        agents[role] = {"backend": backend, **({"model": model} if model else {})}
    if account:
        # Conta Claude da tarefa: vale para os papéis informados acima (analista e/ou revisor). Se nenhum
        # foi informado, vale para o analista padrão.
        for role in [r for r in ("analyst", "reviewer") if r in agents] or ["analyst"]:
            agents.setdefault(role, {})["account"] = account
    return agents


def create_function_tasks(project: Project, records: list[FunctionRecord], *, workflow: str,
                          group_size: int = 1, mode: str = "read_only", agents: dict | None = None,
                          listing: Path | None = None, context_dir: Path | None = None,
                          symbols_file: Path | None = None, list_dir: Path = Path("."),
                          max_chars: int | None = None, dry_run: bool = False, source: str = "",
                          make_batch: bool = True, extra_locks: list | None = None) -> tuple[str, list[Task]]:
    """Cria uma tarefa por função (ou por grupo de até MAX_GROUP) e o manifesto do lote."""
    if mode not in ("read_only", "propose"):
        raise ConfigError("modo deve ser read_only ou propose")
    if not 1 <= group_size <= MAX_GROUP:
        raise ConfigError(f"tamanho do grupo deve ficar entre 1 e {MAX_GROUP} (lotes pequenos, contexto pequeno)")
    if not records:
        raise FunctionListError("nenhuma função selecionada")
    max_chars = int(max_chars or (project.context or {}).get("max_chars", DEFAULT_MAX_CONTEXT_CHARS))
    slices = slice_listing(check_context_file(listing, project), records) if listing else None
    symbols = load_symbols(symbols_file) if symbols_file else {}
    by_addr = {r.entry: r.name for r in records}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    batch_id = f"{stamp}-lote-{slugify(source or 'funcoes', 24)}" if make_batch else ""
    groups = [records[i:i + group_size] for i in range(0, len(records), group_size)]
    # Monta todos os contextos ANTES de criar qualquer tarefa: um erro não deixa lote pela metade.
    contexts = [build_context(g, listing_slices=slices, context_dir=context_dir, list_dir=list_dir,
                              symbols=symbols, by_addr=by_addr, project=project, max_chars=max_chars)
                for g in groups]
    tasks = []
    for n, (group, context) in enumerate(zip(groups, contexts), 1):
        first = group[0]
        if len(group) == 1:
            request = (f"Analisar a função {first.name} ({hx(first.entry)}, {first.size} bytes) — "
                       f"modo {'propostas' if mode == 'propose' else 'somente leitura'}.")
        else:
            request = (f"Analisar {len(group)} funções independentes: " + ", ".join(r.name for r in group)
                       + f" — modo {'propostas' if mode == 'propose' else 'somente leitura'}.")
        locks = [f"fn:{hx(r.entry)}" for r in group] + [f"src:{r.source_file}" for r in group if r.source_file]
        params = {
            "kind": "ps2_function", "analysis_mode": mode,
            "functions": [r.to_params() for r in group], "function": first.to_params(),
            "locks": sorted(set(locks + list(extra_locks or []))),
        }
        if agents:
            params["agents"] = agents
        task_id = f"{stamp}-{n:03d}-{slugify(first.name, 30)}"
        while (project.tasks_dir / task_id).exists():
            task_id += "x"
        task = Task.create(project.tasks_dir, project.name, workflow, request, dry_run=dry_run,
                           task_id=task_id, params=params, batch=batch_id)
        task.write_artifact("function_context", "function_context.md", context)
        task.write_artifact("function_data", "function.json",
                            json.dumps({"functions": params["functions"]}, ensure_ascii=False, indent=2) + "\n")
        tasks.append(task)
    if make_batch:
        bdir = batches_dir(project)
        bdir.mkdir(exist_ok=True)
        manifest = {"id": batch_id, "project": project.name, "workflow": workflow,
                    "created_at": datetime.now().isoformat(timespec="seconds"), "source": source,
                    "options": {"group_size": group_size, "mode": mode, "agents": agents or {},
                                "listing": str(listing or ""), "context_dir": str(context_dir or ""),
                                "symbols": str(symbols_file or ""), "dry_run": dry_run},
                    "tasks": [t.id for t in tasks]}
        (bdir / f"{batch_id}.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return batch_id, tasks


# ================================================================ trechos de assembly
CHUNK_DIR = "decomp/asm/ee/pre_entry"


def plan_chunks(records: list[FunctionRecord], start: int, end: int, count: int = 0,
                size: int = 0) -> list[tuple[int, int, int]]:
    """Divide [start, end) em trechos contíguos SEM cortar nenhuma função (nem corpos não contíguos).

    Retorna [(início, fim_exclusivo, nº de funções inteiramente dentro)]. Os cortes só caem entre os
    intervalos ocupados por funções; lacunas sem função ficam no trecho em que caírem."""
    if start % 4 or end % 4 or end <= start:
        raise ConfigError("início/fim do trecho precisam ser alinhados a 4 e fim > início")
    total = end - start
    if count and count > 0:
        target = max(4, total // count)
    elif size and size > 0:
        target = size
    else:
        raise ConfigError("informe a quantidade de trechos ou o tamanho-alvo")
    spans = sorted((min(a for a, _ in r.ranges), max(b for _, b in r.ranges)) for r in records)
    blocked: list[list[int]] = []
    for a, b in spans:
        if b <= start or a >= end:
            continue
        if blocked and a < blocked[-1][1]:
            blocked[-1][1] = max(blocked[-1][1], b)
        else:
            blocked.append([a, b])
    # Pontos de corte possíveis: fronteiras entre intervalos ocupados (dentro da região).
    cuts = sorted({x for a, b in blocked for x in (a, b) if start < x < end
                   and not any(p < x < q for p, q in blocked)})
    bounds = [start]
    for i, c in enumerate(cuts):
        if c - bounds[-1] >= target:
            prev = cuts[i - 1] if i and cuts[i - 1] > bounds[-1] else None
            pick = prev if prev is not None and abs((prev - bounds[-1]) - target) < abs((c - bounds[-1]) - target) else c
            bounds.append(pick)
    if end - bounds[-1] < target // 4 and len(bounds) > 1:
        bounds.pop()  # último pedaço pequeno demais: junta ao anterior
    bounds.append(end)
    out = []
    for s, e in zip(bounds, bounds[1:]):
        n = sum(1 for r in records if all(s <= a and b <= e for a, b in r.ranges))
        out.append((s, e, n))
    return out


DATA_DIR = "decomp/asm/ee/data"
SHF_ALLOC = 0x2
SHT_PROGBITS = 0x1


def elf_sections(path: Path) -> list[dict]:
    """Tabela de seções de um ELF32 little-endian (lê só os cabeçalhos, nunca o conteúdo)."""
    with open(path, "rb") as f:
        head = f.read(52)
        if head[:4] != b"\x7fELF" or head[4] != 1 or head[5] != 1:
            raise ConfigError(f"{path}: não é um ELF32 little-endian")
        shoff, = struct.unpack_from("<I", head, 32)
        shentsize, shnum, shstrndx = struct.unpack_from("<HHH", head, 46)
        f.seek(shoff)
        raw = f.read(shentsize * shnum)
        rows = [struct.unpack_from("<10I", raw, i * shentsize) for i in range(shnum)]
        if not rows or shstrndx >= len(rows):
            return []
        f.seek(rows[shstrndx][4])
        names = f.read(rows[shstrndx][5])
    out = []
    for r in rows:
        name = names[r[0]:names.index(b"\0", r[0])].decode("ascii", "replace") if r[0] < len(names) else ""
        out.append({"name": name, "type": r[1], "flags": r[2], "addr": r[3], "offset": r[4], "size": r[5]})
    return out


def loaded_sections(sections: list[dict], start: int, end: int) -> list[dict]:
    """Seções com conteúdo no arquivo e carregadas na memória (PROGBITS + ALLOC) dentro de [start, end)."""
    keep = [x for x in sections if x["flags"] & SHF_ALLOC and x["type"] == SHT_PROGBITS and x["size"] > 0
            and x["addr"] < end and x["addr"] + x["size"] > start]
    return sorted(keep, key=lambda x: x["addr"])


def plan_data_chunks(start: int, end: int, size: int, cuts: list[int] | tuple = ()) -> list[tuple[int, int, int]]:
    """Divide [start, end) em trechos de dados: corta OBRIGATORIAMENTE em cada ponto de `cuts` (início das
    seções) e divide os pedaços maiores que `size` em partes iguais alinhadas a 16 bytes. Pedaços muito
    pequenos (padding, seção de poucos bytes) ficam junto do trecho seguinte."""
    if start % 4 or end % 4 or end <= start:
        raise ConfigError("início/fim do trecho precisam ser alinhados a 4 e fim > início")
    if size <= 0:
        raise ConfigError("informe o tamanho-alvo dos trechos de dados (--tamanho)")
    minimum = max(256, size // 16)  # pedaço menor que isso (padding, seção minúscula) junta ao seguinte
    points = []
    for c in sorted({c for c in cuts if start < c < end and c % 4 == 0}):
        if c - (points[-1] if points else start) >= minimum and end - c >= minimum:
            points.append(c)
    out = []
    for s, e in zip([start] + points, points + [end]):
        length = e - s
        n = max(1, -(-length // size)) if length > size + size // 4 else 1
        bounds = [s] + [((s + length * k // n) // 16) * 16 for k in range(1, n)] + [e]
        bounds = sorted(set(b for b in bounds if s <= b <= e))
        out += [(a, b, 0) for a, b in zip(bounds, bounds[1:]) if b > a]
    return out


def create_chunk_tasks(project: Project, records: list[FunctionRecord], *, start: int, end: int,
                       workflow: str = "ps2_asm_chunk", count: int = 0, size: int = 0, dry_run: bool = False,
                       source: str = "", chunk_dir: str = CHUNK_DIR, plan: list | None = None,
                       kind: str = "ps2_asm_chunk", sections: list[dict] | None = None) -> tuple[str, list[Task]]:
    """Cria uma tarefa por trecho (cada uma gera e valida SÓ o próprio arquivo) e o manifesto do lote.
    kind="ps2_data_chunk": trechos de dados (plan pronto, arquivos data_*.s, seções do ELF no contexto)."""
    data = kind == "ps2_data_chunk"
    plan = plan if plan is not None else plan_chunks(records, start, end, count=count, size=size)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    batch_id = f"{stamp}-{'dados' if data else 'trechos'}-{start:08x}-{end:08x}"
    tasks = []
    for n, (s, e, nfun) in enumerate(plan, 1):
        fname = f"{'data' if data else 'text'}_{s:08x}_{e:08x}.s"
        inside = [r for r in records if all(s <= a and b <= e for a, b in r.ranges)]
        secs = [{"name": x["name"], "start": hx(max(s, x["addr"])), "end": hx(min(e, x["addr"] + x["size"]))}
                for x in (sections or []) if x["addr"] < e and x["addr"] + x["size"] > s]
        pseudo = {"name": f"trecho_{s:08x}", "entry": hx(s), "ranges": [[hx(s), hx(e)]], "size": e - s,
                  "signature": "", "source_file": f"{chunk_dir}/{fname}", "calls": [], "data_refs": [], "notes": ""}
        params = {
            "kind": kind,
            "chunk": {"start": hx(s), "end": hx(e), "end_inclusive": hx(e - 1), "bytes": e - s,
                      "functions": nfun, "file": fname, "path": f"{chunk_dir}/{fname}", "index": n,
                      "of": len(plan), "sections": secs},
            "functions": [pseudo], "function": pseudo,
            "locks": [f"chunk:{hx(s)}", f"src:{chunk_dir}/{fname}"],
        }
        if data:
            names = ", ".join(x["name"] for x in secs) or "padding"
            request = (f"Dados do trecho {n}/{len(plan)}: {hx(s)}–{hx(e - 1)} ({e - s} bytes; {names}) em "
                       f"{chunk_dir}/{fname}, byte a byte com o ELF.")
            lines = [f"# Trecho de dados {n}/{len(plan)}: {hx(s)}–{hx(e)} (fim exclusivo)", "",
                     f"- Arquivo a criar: `{chunk_dir}/{fname}`", f"- Tamanho: {e - s} bytes", "",
                     "| Seção do ELF | Início | Fim (exclusivo) |", "|---|---|---|"]
            lines += [f"| {x['name']} | {x['start']} | {x['end']} |" for x in secs]
            lines += ["", "Bytes fora dessas faixas são padding de alinhamento da seção seguinte."]
        else:
            request = (f"Assembly do trecho {n}/{len(plan)}: {hx(s)}–{hx(e - 1)} ({e - s} bytes, {nfun} funções do "
                       f"Ghidra) em {chunk_dir}/{fname}, byte a byte com o ELF.")
            lines = [f"# Trecho {n}/{len(plan)}: {hx(s)}–{hx(e)} (fim exclusivo)", "",
                     f"- Arquivo a criar: `{chunk_dir}/{fname}`", f"- Tamanho: {e - s} bytes",
                     f"- Funções inteiramente dentro: {nfun}", "",
                     "| Função | Faixas (fim exclusivo) |", "|---|---|"]
            for r in inside[:40]:
                lines.append(f"| {r.name} | {', '.join(f'{hx(a)}–{hx(b)}' for a, b in r.ranges)} |")
            if len(inside) > 40:
                lines.append(f"| ... | mais {len(inside) - 40} função(ões) (veja as faixas do Ghidra) |")
        task_id = f"{stamp}-{n:03d}-{'dados' if data else 'trecho'}-{s:08x}"
        task = Task.create(project.tasks_dir, project.name, workflow, request, dry_run=dry_run,
                           task_id=task_id, params=params, batch=batch_id)
        task.write_artifact("function_context", "function_context.md", "\n".join(lines) + "\n")
        tasks.append(task)
    bdir = batches_dir(project)
    bdir.mkdir(exist_ok=True)
    manifest = {"id": batch_id, "project": project.name, "workflow": workflow,
                "created_at": datetime.now().isoformat(timespec="seconds"), "source": source,
                "options": {"start": hx(start), "end": hx(end), "count": count, "size": size, "dry_run": dry_run,
                            "kind": kind,
                            "chunks": [[hx(s), hx(e), nfun] for s, e, nfun in plan]},
                "tasks": [t.id for t in tasks]}
    (bdir / f"{batch_id}.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return batch_id, tasks
