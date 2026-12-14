"""Helpers de git usados pelo runner, pela descoberta de repos e pelos hosts."""
import os
import re
import shutil
import stat
import subprocess
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class GitError(Exception):
    pass


def run(cmd, cwd=None, timeout=120, check=True, input=None, strip=True):
    """Roda com as credenciais do usuario corrente (modo servidor; ver app/users.py)."""
    from . import users
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          input=input, creationflags=NO_WINDOW, env=users.subprocess_env())
    if check and proc.returncode != 0:
        raise GitError(f"{' '.join(cmd[:4])}...: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip() if strip else proc.stdout


def git(repo, *args, check=True, timeout=120, strip=True):
    return run(["git", *args], cwd=repo, timeout=timeout, check=check, strip=strip)


def is_repo(path):
    return (Path(path) / ".git").exists()


def slugify(text, max_len=30):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:max_len].rstrip("-") or "task"


def remote_url(repo):
    return git(repo, "remote", "get-url", "origin", check=False)


def default_base(repo):
    ref = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return ref.split("/", 1)[1] if "/" in ref else "main"


def remote_path(url):
    """'grupo/repo' a partir de https://host/grupo/repo.git ou git@host:grupo/repo.git."""
    if url.startswith("git@"):
        path = url.split(":", 1)[1]
    else:
        path = urlparse(url).path
    return path.strip("/").removesuffix(".git")


def remote_host(url):
    if url.startswith("git@"):
        return url[4:].split(":", 1)[0]
    return urlparse(url).hostname or ""


def detect(repo, hosts_cfg):
    """Pre-preenche host, remote_project e base de um repo local."""
    url = remote_url(repo)
    host = "plain"
    rhost = remote_host(url) if url else ""
    gitlab_url = (hosts_cfg.get("gitlab") or {}).get("url", "")
    if rhost == "github.com":
        host = "github"
    elif rhost and (rhost == urlparse(gitlab_url).hostname or "gitlab" in rhost):
        host = "gitlab"
    return {
        "path": str(Path(repo)).replace("\\", "/"),
        "base": default_base(repo),
        "host": host,
        "remote_project": remote_path(url) if url else "",
    }


def clone(url, dest, timeout=900):
    """Clona `url` em `dest` (modo servidor: repo do projeto no volume de dados)."""
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", "--quiet", url, str(dest)], timeout=timeout)


def changed_files(worktree, base):
    """Arquivos alterados no worktree vs origin/<base>: commits + nao commitados."""
    files = set()
    diff = git(worktree, "diff", "--name-only", f"origin/{base}...HEAD", check=False)
    files.update(l for l in diff.splitlines() if l)
    # sem strip: o primeiro caractere do porcelain e significativo (" M arq")
    status = git(worktree, "status", "--porcelain", "-uall", check=False, strip=False)
    for line in status.splitlines():
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.add(path.strip('"'))
    return sorted(files)


# --- pastas do repo principal reaproveitadas no worktree -----------------------
# ATENCAO: `git worktree remove` segue a junction e apaga o conteudo da pasta ORIGINAL
# (visto no Git for Windows 2.49). Por isso todo link e desfeito antes de remover.

def is_link(path):
    """Symlink ou junction (no Windows, qualquer reparse point)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _safe_rel(rel):
    rel = str(rel).strip().replace("\\", "/").strip("/")
    parts = rel.split("/")
    if not rel or ":" in rel or any(part in ("", ".", "..", ".git") for part in parts):
        return None
    return rel


def link_shared(repo, worktree, rels):
    """Para cada caminho relativo que existe no repo e nao existe no worktree: pasta vira
    link (junction no Windows, symlink fora dele) e arquivo e copiado. Devolve
    (pastas ligadas, arquivos copiados, erros)."""
    linked, copied, errors = [], [], []
    for raw in rels or []:
        rel = _safe_rel(raw)
        if not rel:
            errors.append(f"{raw}: caminho invalido")
            continue
        src, dst = Path(repo) / rel, Path(worktree) / rel
        if not src.exists() or os.path.lexists(dst):
            continue                # nada a reaproveitar, ou o git ja trouxe (versionado)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                if sys.platform == "win32":
                    import _winapi
                    _winapi.CreateJunction(str(src.resolve()), str(dst))
                else:
                    os.symlink(src.resolve(), dst, target_is_directory=True)
                linked.append(rel)
            else:
                shutil.copy2(src, dst)
                copied.append(rel)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    return linked, copied, errors


def unlink_shared(worktree, rels):
    """Desfaz os links (so o link; a pasta original fica intacta). GitError se algum
    continuar la: o worktree nao pode ser removido assim."""
    for raw in rels or []:
        rel = _safe_rel(raw)
        if not rel:
            continue
        path = Path(worktree) / rel
        if not is_link(path):
            continue
        try:
            os.unlink(path)
        except OSError:
            try:
                os.rmdir(path)      # junction: rmdir remove so o link
            except OSError:
                pass
        if is_link(path):
            raise GitError(f"nao consegui desfazer o link {path}: remova so o link "
                           "(rmdir, sem /s) antes de remover o worktree")


def merge_conflicts(repo, base, branch):
    """Arquivos que conflitam ao mergear origin/<branch> em origin/<base>, sem tocar em
    nenhum worktree (`git merge-tree`, git >= 2.38). [] = sem conflito; None = nao deu
    para saber (branch nao publicado, git antigo)."""
    from . import users
    git(repo, "fetch", "origin", base, branch, "--quiet", check=False, timeout=180)
    proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--name-only", "--no-messages",
         f"origin/{base}", f"origin/{branch}"], cwd=repo, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120, creationflags=NO_WINDOW,
        env=users.subprocess_env())
    if proc.returncode == 0:
        return []
    if proc.returncode != 1:
        return None
    return [line.strip() for line in proc.stdout.splitlines()[1:] if line.strip()]
