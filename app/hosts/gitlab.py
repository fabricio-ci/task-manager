import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .. import gitutil
from . import PlainHost, clean_log, mr_body, mr_title

STATE_MAP = {"opened": "aberto", "locked": "aberto", "merged": "mergeado", "closed": "fechado"}
PIPELINE_MAP = {"failed": "falhou", "success": "passou", "canceled": "cancelado",
                "canceling": "cancelado", "skipped": "pulado", "manual": "manual",
                **dict.fromkeys(("created", "waiting_for_resource", "preparing", "pending",
                                 "running", "scheduled"), "rodando")}


class GitLabHost(PlainHost):
    name = "gitlab"
    default_via = "push_options"

    def _hcfg(self):
        return self.cfg["hosts"].get("gitlab") or {}

    def _token(self):
        from .. import users        # o token do usuario em nome de quem a consulta roda
        hcfg = self._hcfg()
        return users.git_token() or os.environ.get(hcfg.get("token_env") or "GITLAB_TOKEN") \
            or hcfg.get("token")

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

    def _url_from_mr_refs(self, branch):
        """URL do MR sem token: o GitLab publica `refs/merge-requests/<iid>/head`
        apontando para o tip do branch de origem; casa o sha e monta a URL."""
        url = (self._hcfg().get("url") or "").rstrip("/")
        proj = self.p.get("remote_project")
        if not (url and proj):
            return None
        repo = self.p["path"]
        tip = gitutil.git(repo, "rev-parse", "--verify", "--quiet",
                          f"refs/remotes/origin/{branch}", check=False) \
            or gitutil.git(repo, "rev-parse", "--verify", "--quiet",
                           f"refs/heads/{branch}", check=False)
        if not tip:
            return None
        out = gitutil.git(repo, "ls-remote", "origin", "refs/merge-requests/*/head",
                          check=False, timeout=60)
        iids = []
        for line in out.splitlines():
            sha, _, ref = line.partition("\t")
            parts = ref.split("/")
            if sha == tip and len(parts) == 4 and parts[2].isdigit():
                iids.append(int(parts[2]))
        return f"{url}/{proj}/-/merge_requests/{max(iids)}" if iids else None

    def _fallback(self, branch, known_url):
        return super().mr_status(branch, known_url or self._url_from_mr_refs(branch))

    def _api(self, path, raw=False):
        """GET na API do projeto. None sem token/URL ou se a chamada falhar."""
        hcfg = self._hcfg()
        token, url = self._token(), (hcfg.get("url") or "").rstrip("/")
        name = self.p.get("remote_project")
        if not (url and name):
            return None
        if not token:
            self.api_error = (f"sem token do GitLab (variavel {hcfg.get('token_env') or 'GITLAB_TOKEN'}"
                              ", escopo read_api)")
            return None
        proj = urllib.parse.quote(name, safe="")
        req = urllib.request.Request(
            f"{url}/api/v4/projects/{proj}/{path}",
            headers={"PRIVATE-TOKEN": token, "Accept": "*/*" if raw else "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            return body if raw else json.loads(body)
        except urllib.error.HTTPError as exc:
            self.api_error = f"GitLab respondeu HTTP {exc.code} para {name}" + (
                ": o token nao tem acesso a esse projeto" if exc.code in (401, 403, 404) else "")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            self.api_error = f"GitLab nao respondeu: {exc}"
        return None

    def mr_status(self, branch, known_url=None):
        # o MR mais novo do branch e o que vale: por updated_at, um MR antigo comentado
        # depois passaria na frente do atual
        query = urllib.parse.urlencode({"source_branch": branch, "order_by": "created_at",
                                        "sort": "desc", "per_page": "5"})
        self.api_error = None
        mrs = self._api(f"merge_requests?{query}")
        if mrs is None:
            return self._fallback(branch, known_url)
        if not mrs:
            return {"state": "inexistente", "url": known_url}
        mr = mrs[0]
        state = STATE_MAP.get(mr["state"], "aberto")
        return {"state": state, "url": mr.get("web_url"),
                "pipeline": self._pipeline(mr["iid"]) if state == "aberto" else None}

    def _pipeline(self, iid):
        """Pipeline do head do MR; a listagem de MRs nao traz, so o MR individual."""
        mr = self._api(f"merge_requests/{iid}")
        head = (mr or {}).get("head_pipeline")
        if not head:
            return None
        pipe = {"id": head.get("id"), "status": PIPELINE_MAP.get(head.get("status"),
                                                                 head.get("status") or "?"),
                "url": head.get("web_url"), "jobs": []}
        if pipe["status"] == "falhou":
            jobs = self._api(f"pipelines/{head['id']}/jobs?scope[]=failed&per_page=30") or []
            blocking = [j for j in jobs if not j.get("allow_failure")] or jobs
            pipe["jobs"] = [{"id": j.get("id"), "name": j.get("name"), "stage": j.get("stage"),
                             "url": j.get("web_url")} for j in blocking]
        return pipe

    def job_log(self, job, max_chars=6000):
        if not job.get("id"):
            return ""
        return clean_log(self._api(f"jobs/{job['id']}/trace", raw=True) or "", max_chars)
