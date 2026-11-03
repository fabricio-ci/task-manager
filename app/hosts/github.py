import json
import shutil

from .. import gitutil
from . import PlainHost, mr_body, mr_title

STATE_MAP = {"OPEN": "aberto", "MERGED": "mergeado", "CLOSED": "fechado"}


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
        cmd = ["gh", "pr", "view", branch, "--json", "state,url"]
        if self.p.get("remote_project"):
            cmd += ["--repo", self.p["remote_project"]]
        try:
            out = gitutil.run(cmd, cwd=self.p["path"], timeout=60, check=False)
            data = json.loads(out) if out.startswith("{") else None
        except (gitutil.GitError, ValueError, OSError):
            data = None
        if not data:
            return {"state": "inexistente", "url": known_url}
        return {"state": STATE_MAP.get(data["state"], "aberto"), "url": data.get("url")}
