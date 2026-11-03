import json
import os
import urllib.error
import urllib.parse
import urllib.request

from . import PlainHost, mr_body, mr_title

STATE_MAP = {"opened": "aberto", "locked": "aberto", "merged": "mergeado", "closed": "fechado"}


class GitLabHost(PlainHost):
    name = "gitlab"
    default_via = "push_options"

    def _hcfg(self):
        return self.cfg["hosts"].get("gitlab") or {}

    def _token(self):
        hcfg = self._hcfg()
        return os.environ.get(hcfg.get("token_env") or "GITLAB_TOKEN") or hcfg.get("token")

    def mr_instruction(self, tasks, branch):
        base = self.p["base"]
        title = mr_title(tasks)
        if self.via == "push_options":
            return (
                "Publique e abra o MR em um unico comando (push options; nao precisa de token):\n"
                f'`git push -u origin {branch} -o merge_request.create '
                f'-o merge_request.target={base} -o "merge_request.title={title}"`\n'
                "Push option nao aceita quebra de linha. O remote imprime a URL do MR criado: "
                "use-a como mr_url no JSON final.")
        if self.via == "glab":
            return (f"Publique com `git push -u origin {branch}` e abra o MR com "
                    f'`glab mr create --source-branch {branch} --target-branch {base} '
                    f'--title "{title}" --description "{mr_body(tasks)}" --yes`. '
                    "Use a URL retornada como mr_url.")
        return super().mr_instruction(tasks, branch)

    def mr_status(self, branch, known_url=None):
        token, url = self._token(), (self._hcfg().get("url") or "").rstrip("/")
        if not (token and url and self.p.get("remote_project")):
            return super().mr_status(branch, known_url)
        proj = urllib.parse.quote(self.p["remote_project"], safe="")
        query = urllib.parse.urlencode({"source_branch": branch, "order_by": "updated_at",
                                        "per_page": "5"})
        req = urllib.request.Request(
            f"{url}/api/v4/projects/{proj}/merge_requests?{query}",
            headers={"PRIVATE-TOKEN": token, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                mrs = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError):
            return super().mr_status(branch, known_url)
        if not mrs:
            return {"state": "inexistente", "url": known_url}
        mr = mrs[0]
        return {"state": STATE_MAP.get(mr["state"], "aberto"), "url": mr.get("web_url")}
