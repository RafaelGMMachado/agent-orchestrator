"""Operações git usadas pelo orquestrador. Nunca faz push nem reset."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} falhou: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def is_repo(repo: Path) -> bool:
    if not repo or not Path(repo).is_dir():
        return False
    return _git(repo, "rev-parse", "--is-inside-work-tree", check=False).returncode == 0


def current_branch(repo: Path) -> str | None:
    proc = _git(repo, "symbolic-ref", "--short", "HEAD", check=False)
    return proc.stdout.strip() or None


def head(repo: Path) -> str | None:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    return proc.stdout.strip() or None


def branch_exists(repo: Path, name: str) -> bool:
    return _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False).returncode == 0


def status(repo: Path) -> list[tuple[str, str]]:
    """Lista (código, caminho) das alterações não commitadas, incluindo não rastreados."""
    out = _git(repo, "status", "--porcelain", "-uall").stdout
    result = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        result.append((code, path.strip('"')))
    return result


def is_dirty(repo: Path) -> bool:
    return bool(status(repo))


def create_branch(repo: Path, name: str) -> None:
    _git(repo, "checkout", "-b", name)


def checkout(repo: Path, name: str) -> None:
    _git(repo, "checkout", name)


def commit_all(repo: Path, message: str) -> bool:
    """Commita tudo. Retorna False se não havia nada para commitar."""
    _git(repo, "add", "-A")
    if _git(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    _git(repo, "commit", "-m", message)
    return True


def commit_count(repo: Path, base: str | None) -> int:
    """Quantos commits a HEAD tem além de base (todos, se base for None)."""
    rng = f"{base}..HEAD" if base else "HEAD"
    out = _git(repo, "rev-list", "--count", rng, check=False).stdout.strip()
    return int(out) if out.isdigit() else 0


def diff(repo: Path, base: str | None, max_chars: int = 0) -> str:
    text = _git(repo, "diff", base or EMPTY_TREE, check=False).stdout
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + f"\n[... diff truncado: {len(text) - max_chars} caracteres omitidos ...]\n"
    return text


def diff_stat(repo: Path, base: str | None) -> str:
    return _git(repo, "diff", "--stat", base or EMPTY_TREE, check=False).stdout


def worktree_add(repo: Path, path: Path, branch: str, base: str) -> None:
    """Cria uma cópia de trabalho separada (git worktree) com uma branch nova a partir de base."""
    _git(repo, "worktree", "add", "-b", branch, str(path), base)


def worktree_paths(repo: Path) -> list[Path]:
    """Cópias de trabalho registradas no repositório (inclui o próprio repositório)."""
    out = _git(repo, "worktree", "list", "--porcelain", check=False).stdout
    return [Path(line[9:].strip()) for line in out.splitlines() if line.startswith("worktree ")]


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def worktree_remove(repo: Path, path: Path, attempts: int = 4, delay: float = 3.0) -> tuple[bool, str]:
    """Remove a cópia de trabalho (a branch continua existindo). No Windows, arquivos ainda abertos
    (Unity, o agente que acabou de sair) fazem a remoção falhar por alguns segundos: tenta de novo e
    confere o resultado. Devolve (removida, último erro)."""
    err = ""
    for i in range(attempts):
        proc = _git(repo, "worktree", "remove", "--force", str(path), check=False)
        err = (proc.stderr or proc.stdout).strip()
        _git(repo, "worktree", "prune", check=False)
        registered = any(_same_path(w, path) for w in worktree_paths(repo))
        if not registered and Path(path).exists():
            shutil.rmtree(path, ignore_errors=True)  # sobra de pasta já desregistrada
        if not registered and not Path(path).exists():
            return True, ""
        if i + 1 < attempts:
            time.sleep(delay)
    return False, err or "pasta ainda existe"


def is_merged(repo: Path, branch: str, into: str) -> bool:
    """A branch está inteiramente contida em `into`?"""
    if not branch_exists(repo, branch):
        return False
    return _git(repo, "merge-base", "--is-ancestor", branch, into, check=False).returncode == 0


def branch_delete(repo: Path, branch: str) -> tuple[bool, str]:
    """Apaga a branch com `git branch -d` (o git recusa se ela não estiver integrada)."""
    proc = _git(repo, "branch", "-d", branch, check=False)
    return proc.returncode == 0, (proc.stderr or proc.stdout).strip()


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """True se `ancestor` já está contido em `descendant` (git merge-base --is-ancestor)."""
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def merge(repo: Path, branch: str, message: str) -> tuple[bool, str]:
    proc = _git(repo, "merge", "--no-ff", "-m", message, branch, check=False)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def merge_abort(repo: Path) -> None:
    _git(repo, "merge", "--abort", check=False)
