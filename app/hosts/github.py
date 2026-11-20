import json
import shutil

from .. import gitutil
from . import PlainHost, mr_body, mr_title

STATE_MAP = {"OPEN": "aberto", "MERGED": "mergeado", "CLOSED": "fechado"}
FAILED = ("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED")


class GitHubHost(PlainHost):
    name = "github"
    default_via = "gh"

    def mr_instruction(self, tasks, branch):
        if self.via != "gh":
            return super().mr_instruction(tasks, branch)
        title = mr_title(tasks)
        return (f"Publique com `git push -u origin {branch}` e abra o PR com "
                f'`gh pr create --base {self.p["base"]} --head {branch} --title "{title}" '
                f'--body "{mr_body(tasks)}"`. '
                "Use a URL impressa pelo gh como mr_url no JSON final.")

    def mr_status(self, branch, known_url=None):
        if not shutil.which("gh"):
            return super().mr_status(branch, known_url)
        cmd = ["gh", "pr", "view", branch, "--json", "state,url,statusCheckRollup"]
        if self.p.get("remote_project"):
            cmd += ["--repo", self.p["remote_project"]]
        try:
            out = gitutil.run(cmd, cwd=self.p["path"], timeout=60, check=False)
            data = json.loads(out) if out.startswith("{") else None
        except (gitutil.GitError, ValueError, OSError):
            data = None
        if not data:
            return {"state": "inexistente", "url": known_url}
        state = STATE_MAP.get(data["state"], "aberto")
        return {"state": state, "url": data.get("url"),
                "pipeline": checks_pipeline(data.get("statusCheckRollup"), data.get("url"))
                if state == "aberto" else None}


def checks_pipeline(checks, pr_url):
    """Resume os checks do PR (CheckRun e StatusContext) no formato de `pipeline`."""
    if not checks:
        return None
    jobs, running = [], False
    for c in checks:
        result = (c.get("conclusion") or c.get("state") or "").upper()
        if result in FAILED:
            jobs.append({"id": None, "name": c.get("name") or c.get("context") or "?",
                         "stage": c.get("workflowName") or "",
                         "url": c.get("detailsUrl") or c.get("targetUrl")})
        elif result in ("", "PENDING", "EXPECTED"):
            running = True
    return {"id": None, "status": "falhou" if jobs else "rodando" if running else "passou",
            "url": f"{pr_url}/checks" if pr_url else None, "jobs": jobs}
