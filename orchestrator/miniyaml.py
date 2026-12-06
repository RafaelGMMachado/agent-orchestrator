"""Leitor YAML mínimo, sem dependências, para os arquivos do orquestrador.

Suporta o subconjunto usado em config.yaml, project.yaml e workflows/*.yaml:
mapas e listas por indentação, "- chave: valor", blocos "|" e "|-",
listas inline [a, "b"] (inclusive em várias linhas), strings com aspas
simples/duplas, números, true/false, null e comentários "#".
Documentos JSON também são aceitos. Se o PyYAML estiver instalado, ele é
usado no lugar deste módulo (veja config.load_yaml).
"""

from __future__ import annotations

import json
import re

_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(\d+\.\d*|\.\d+)([eE][-+]?\d+)?$")


class YamlError(ValueError):
    pass


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _strip_comment(text: str) -> str:
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
    return text.rstrip()


def _split_key(content: str) -> tuple[str, str] | None:
    quote = None
    for i, ch in enumerate(content):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == ":" and (i + 1 == len(content) or content[i + 1] in " \t"):
            return _scalar(content[:i].strip()), content[i + 1 :].strip()
    return None


def _unquote(s: str) -> str:
    if s[0] == "'":
        return s[1:-1].replace("''", "'")
    try:
        return json.loads(s)
    except ValueError:
        return s[1:-1]


def _scalar(s: str):
    s = s.strip()
    if not s:
        return None
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        return _unquote(s)
    low = s.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT.match(s):
        return int(s)
    if _FLOAT.match(s):
        return float(s)
    return s


def _split_flow(inner: str) -> list[str]:
    items, buf, quote, depth = [], [], None, 0
    for ch in inner:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            items.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        items.append("".join(buf))
    return items


def _flow(text: str):
    try:
        return json.loads(text)
    except ValueError:
        pass
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        return [_flow(x) if x.strip()[:1] and x.strip()[0] in "[{" else _scalar(x) for x in _split_flow(text[1:-1])]
    if text.startswith("{") and text.endswith("}"):
        out = {}
        for part in _split_flow(text[1:-1]):
            kv = _split_key(part.strip())
            if kv:
                out[kv[0]] = _flow(kv[1]) if kv[1][:1] and kv[1][0] in "[{" else _scalar(kv[1])
        return out
    raise YamlError(f"coleção inline inválida: {text[:60]}")


class _Parser:
    def __init__(self, text: str):
        self.lines = text.replace("\t", "    ").splitlines()
        self.i = 0

    def _skip(self) -> None:
        while self.i < len(self.lines):
            s = self.lines[self.i].strip()
            if s and not s.startswith("#") and s != "---":
                return
            self.i += 1

    def _is_item(self, line: str) -> bool:
        s = line.strip()
        return s == "-" or s.startswith("- ")

    def node(self, indent: int):
        self._skip()
        if self.i >= len(self.lines):
            return None
        line = self.lines[self.i]
        return self.seq(_indent(line)) if self._is_item(line) else self.mapping(_indent(line))

    def mapping(self, indent: int) -> dict:
        out: dict = {}
        while True:
            self._skip()
            if self.i >= len(self.lines):
                return out
            line = self.lines[self.i]
            cur = _indent(line)
            if cur < indent or (cur == indent and self._is_item(line)):
                return out
            if cur > indent:
                raise YamlError(f"linha {self.i + 1}: indentação inesperada")
            kv = _split_key(_strip_comment(line.strip()))
            if kv is None:
                raise YamlError(f"linha {self.i + 1}: esperado 'chave: valor'")
            self.i += 1
            out[kv[0]] = self.value(kv[1], cur)

    def seq(self, indent: int) -> list:
        out: list = []
        while True:
            self._skip()
            if self.i >= len(self.lines):
                return out
            line = self.lines[self.i]
            if _indent(line) != indent or not self._is_item(line):
                return out
            item = _strip_comment(line.strip()[1:].strip())
            if not item:
                self.i += 1
                out.append(self.value("", indent))
            elif _split_key(item) and item[0] not in "'\"[{":
                col = indent + (len(line.strip()) - len(line.strip()[1:].lstrip()))
                self.lines[self.i] = " " * col + line.strip()[1:].lstrip()
                out.append(self.mapping(col))
            else:
                self.i += 1
                out.append(self.value(item, indent))

    def value(self, rest: str, parent_indent: int):
        rest = _strip_comment(rest)
        if rest in ("|", "|-", "|+", ">", ">-"):
            return self.block(parent_indent, rest)
        if rest[:1] and rest[0] in "[{":
            text = rest
            while self._unbalanced(text) and self.i < len(self.lines):
                text += " " + _strip_comment(self.lines[self.i].strip())
                self.i += 1
            return _flow(text)
        if rest:
            return _scalar(rest)
        self._skip()
        if self.i < len(self.lines):
            nxt = self.lines[self.i]
            ni = _indent(nxt)
            if ni > parent_indent or (ni == parent_indent and self._is_item(nxt)):
                return self.node(ni)
        return None

    @staticmethod
    def _unbalanced(text: str) -> bool:
        depth, quote = 0, None
        for ch in text:
            if quote:
                if ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
        return depth > 0

    def block(self, parent_indent: int, indicator: str) -> str:
        raw: list[str] = []
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if line.strip() and _indent(line) <= parent_indent:
                break
            raw.append(line)
            self.i += 1
        content = [l for l in raw if l.strip()]
        if not content:
            return ""
        base = min(_indent(l) for l in content)
        lines = [l[base:] if l.strip() else "" for l in raw]
        while lines and not lines[-1]:
            lines.pop()
        if indicator.startswith(">"):
            text = re.sub(r"(?<!\n)\n(?!\n)", " ", "\n".join(lines))
        else:
            text = "\n".join(lines)
        return text if indicator.endswith("-") else text + "\n"


def loads(text: str):
    stripped = text.lstrip()
    if stripped[:1] in "[{":
        try:
            return json.loads(text)
        except ValueError:
            pass
    return _Parser(text).node(0)
