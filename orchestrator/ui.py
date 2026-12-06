"""Interação com o terminal: mensagens, aprovações e entrada de texto."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

if os.name == "nt":  # habilita cores ANSI no terminal do Windows
    os.system("")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    CYAN = "\033[36m"


@dataclass
class Decision:
    action: str  # approve | reject | pause
    feedback: str = ""


class Console:
    def __init__(self, interactive: bool = True, auto_approve: bool = False, color: bool = True, quiet_stream: bool = False,
                 approve_critical: bool = False):
        self.interactive = interactive
        self.auto_approve = auto_approve
        # Aprova também as decisões críticas (incorporação, exclusões, revisão reprovada) sem perguntar.
        # Só para quem já revisou a tarefa e quer retomá-la em modo não interativo.
        self.approve_critical = approve_critical
        self.color = color and sys.stdout.isatty()
        self.quiet_stream = quiet_stream

    # ------------------------------------------------------------ saída
    def _c(self, code: str, text: str) -> str:
        return f"{code}{text}{C.RESET}" if self.color else text

    def header(self, text: str) -> None:
        print("\n" + self._c(C.BOLD + C.CYAN, f"=== {text} ==="))

    def step(self, step: dict, visit: int) -> None:
        label = step.get("title") or step["id"]
        extra = f" (rodada {visit})" if visit > 1 else ""
        print("\n" + self._c(C.BOLD + C.BLUE, f">> [{step['type']}] {label}{extra}"))

    def info(self, text: str) -> None:
        print(f"   {text}")

    def success(self, text: str) -> None:
        print(self._c(C.GREEN, f"   OK  {text}"))

    def warn(self, text: str) -> None:
        print(self._c(C.YELLOW, f"   !!  {text}"))

    def error(self, text: str) -> None:
        print(self._c(C.RED, f"   XX  {text}"), file=sys.stderr)

    def stream(self, line: str) -> None:
        if not self.quiet_stream:
            print(self._c(C.DIM, "   | " + line.rstrip("\n")))

    # ----------------------------------------------------------- entrada
    def ask(self, prompt: str, default: str = "") -> str:
        try:
            value = input(f"{prompt} ").strip()
        except EOFError:
            self.stdin_closed = True  # sem teclado (ex.: rodado com '!' ou por pipe)
            return default
        return value or default

    def ask_multiline(self, prompt: str) -> str:
        print(prompt + self._c(C.DIM, "  (termine com uma linha vazia)"))
        lines = []
        while True:
            try:
                line = input()
            except EOFError:
                break
            if not line.strip():
                if lines:
                    break
                continue
            lines.append(line)
        return "\n".join(lines)

    def choose(self, title: str, options: list[str]) -> int:
        print(self._c(C.BOLD, title))
        for i, opt in enumerate(options, 1):
            print(f"  {i}. {opt}")
        while True:
            raw = self.ask(">")
            if raw.isdigit() and 1 <= int(raw) <= len(options):
                return int(raw) - 1
            if raw in options:
                return options.index(raw)
            print("  Opção inválida.")

    def ask_approval(self, message: str, critical: bool = False, files: list[Path] | None = None,
                     allow_close: bool = False, labels: dict | None = None) -> Decision:
        """Pede uma decisão. Ações: approve | reject (pedir ajustes, com texto) | pause | close.

        allow_close habilita "encerrar sem aplicar" (ex.: encerrar a tarefa sem incorporar).
        labels personaliza os nomes mostrados: {"approve": ..., "reject": ..., "close": ...}.
        """
        labels = {"approve": "aprovar", "reject": "pedir ajustes", "close": "encerrar", **(labels or {})}
        files = [f for f in (files or []) if f and Path(f).exists()]
        tag = "APROVAÇÃO HUMANA OBRIGATÓRIA" if critical else "APROVAÇÃO"
        print("\n" + self._c(C.BOLD + C.YELLOW, f"[{tag}]"))
        for line in message.strip().splitlines():
            print("   " + line)
        for f in files:
            print("   arquivo: " + str(f))

        if self.auto_approve and not critical:
            self.info("auto-aprovado (--auto-approve)")
            return Decision("approve")
        if self.approve_critical:
            self.info("aprovado (--approve-critical)")
            return Decision("approve")
        if not self.interactive or self.auto_approve:
            return Decision("pause", "aguardando decisão humana")

        menu = f"[a] {labels['approve']}  [r] {labels['reject']}"
        if allow_close:
            menu += f"  [e] {labels['close']}"
        menu += "  [v]er  [o]abrir no VS Code  [p]ausar >"
        while True:
            choice = self.ask(menu).lower()
            if not choice and getattr(self, "stdin_closed", False):
                # Sem entrada disponível: pausar em vez de repetir o menu para sempre.
                return Decision("pause", "sem entrada interativa: aprove com --approve-critical ou num terminal")
            if choice in ("a", "aprovar", "s", "sim", "y"):
                return Decision("approve")
            if choice in ("r", "rejeitar", "ajustes"):
                fb = self.ask_multiline("O que precisa mudar?")
                return Decision("reject", fb)
            if allow_close and choice in ("e", "encerrar"):
                return Decision("close")
            if choice in ("p", "pausar"):
                return Decision("pause", "pausado pelo usuário")
            if choice in ("v", "ver"):
                for f in files:
                    print(self._c(C.DIM, f"----- {f.name} -----"))
                    print(Path(f).read_text(encoding="utf-8", errors="replace"))
                if not files:
                    print("   (nenhum arquivo associado)")
            elif choice in ("o", "abrir"):
                open_in_vscode(files, self)


def open_in_vscode(files: list[Path], console: Console | None = None) -> bool:
    code = shutil.which("code")
    if not code or not files:
        if console:
            console.warn("Comando 'code' não encontrado no PATH" if not code else "Nenhum arquivo para abrir")
        return False
    subprocess.Popen([code, *[str(f) for f in files]])
    return True
