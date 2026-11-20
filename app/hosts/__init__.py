"""Adaptadores de host git.

Cada host sabe duas coisas:
  - mr_instruction(): como o agente publica o branch e abre o MR/PR (vai no prompt);
  - mr_status(): em que pe esta o MR/PR do branch -> aberto|mergeado|fechado|inexistente.
    Quando o host sabe do CI, vem tambem `pipeline` (None = MR sem pipeline):
    {"id", "status": falhou|rodando|passou|..., "url", "jobs": [{"id", "name", "stage", "url"}]}
    com os jobs que falharam. Sem a chave `pipeline` = host nao sabe (sem token/CLI).

`PlainHost` resolve so com git e e o fallback dos outros quando nao ha
token/CLI disponivel.
"""
import re

from .. import gitutil


def clean_title(text):
    """Push option e argumento de CLI: sem quebra de linha nem aspas."""
    return " ".join(text.replace('"', "'").split())[:200]


def mr_title(tasks):
    """`#1 #2 assunto do lider`: o MR de um grupo cita todas as tasks."""
    return clean_title(" ".join(f"#{t['op_id']}" for t in tasks) + " " + tasks[0]["subject"])


def mr_body(tasks):
    label = "Task" if len(tasks) == 1 else "Tasks"
    return f"{label} OpenProject " + ", ".join(f"#{t['op_id']}" for t in tasks)


def clean_log(text, max_chars=6000):
    """Fim do log de um job de CI, sem cores ANSI nem marcadores de secao."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"section_(start|end):\d+:\S+\n?", "", text)
    # GitLab com timestamps no log: "2026-11-19T20:58:39.879197Z 00O texto"
    text = re.sub(r"(?m)^\d{4}-\d\d-\d\dT[\d:.]+Z \d\d[OE][ +]?", "", text)
    return text[-max_chars:].strip()


class PlainHost:
    name = "plain"
    default_via = "nenhum"
    api_error = None    # apos mr_status(): por que o host nao informou o pipeline

    def job_log(self, job, max_chars=6000):
        """Fim do log de um job que falhou (`job` vem de mr_status()['pipeline']['jobs'])."""
        return ""

    def __init__(self, pcfg, cfg):
        self.p = pcfg
        self.cfg = cfg
        self.via = pcfg.get("mr_via") or self.default_via

    def mr_instruction(self, tasks, branch):
        return (f"Publique o branch com `git push -u origin {branch}`. "
                "Nao abra MR/PR: a revisao e feita fora deste fluxo. "
                "No JSON final use mr_url = null.")

    def mr_status(self, branch, known_url=None):
        repo, base = self.p["path"], self.p["base"]
        gitutil.git(repo, "fetch", "origin", "--prune", "--quiet", check=False, timeout=180)
        remote = gitutil.git(repo, "rev-parse", "--verify", "--quiet",
                             f"refs/remotes/origin/{branch}", check=False)
        local = gitutil.git(repo, "rev-parse", "--verify", "--quiet",
                            f"refs/heads/{branch}", check=False)
        tip = remote or local
        if not tip:
            return {"state": "inexistente", "url": known_url}
        own = gitutil.git(repo, "rev-list", "--count", f"origin/{base}..{tip}", check=False)
        if own == "0" and (remote or known_url):
            # sem commits fora da base: merge/ff/rebase. Squash so e visto via API.
            return {"state": "mergeado", "url": known_url}
        cherry = gitutil.git(repo, "cherry", f"origin/{base}", tip, check=False).splitlines()
        if cherry and all(l.startswith("-") for l in cherry):
            return {"state": "mergeado", "url": known_url}
        return {"state": "aberto" if remote else "inexistente", "url": known_url}


def for_project(pcfg, cfg):
    from .github import GitHubHost
    from .gitlab import GitLabHost
    cls = {"gitlab": GitLabHost, "github": GitHubHost}.get(pcfg.get("host"), PlainHost)
    return cls(pcfg, cfg)
