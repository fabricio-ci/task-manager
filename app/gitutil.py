"""Helpers de git usados pelo runner, pela descoberta de repos e pelos hosts."""
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class GitError(Exception):
    pass


def run(cmd, cwd=None, timeout=120, check=True, input=None, strip=True):
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          input=input, creationflags=NO_WINDOW)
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
