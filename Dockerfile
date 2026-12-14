# Task Manager em modo servidor: web + loops + agentes num container so.
# Dados (banco, repos clonados, worktrees, sessoes do Claude por usuario, logs) no volume /data.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

# git (worktrees), Node + Claude Code (agente), gh (PRs no GitHub). glab e opcional: o MR do
# GitLab sai por push options por padrao; passe --build-arg GLAB_VERSION=1.x.y para instala-lo.
ARG NODE_MAJOR=22
ARG GLAB_VERSION=""
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl gnupg \
 && curl -fsSL https://deb.nodesource.com/setup_${NODE_MAJOR}.x | bash - \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends nodejs gh \
 && if [ -n "$GLAB_VERSION" ]; then \
      curl -fsSL -o /tmp/glab.deb "https://gitlab.com/gitlab-org/cli/-/releases/v${GLAB_VERSION}/downloads/glab_${GLAB_VERSION}_linux_$(dpkg --print-architecture).deb" \
      && apt-get install -y /tmp/glab.deb && rm /tmp/glab.deb; \
    fi \
 && npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x /app/app/git_askpass.sh /app/docker/entrypoint.sh \
 && useradd --create-home --uid 1000 tm \
 && mkdir -p /data && chown tm:tm /data

# o agente nao roda como root (o Claude Code recusa alguns modos de permissao como root)
USER tm
ENV TM_MODO=servidor \
    TASK_MANAGER_DB=/data/task-manager.db \
    TASK_MANAGER_CONFIG=/data/task-manager.toml \
    GIT_TERMINAL_PROMPT=0
VOLUME /data
EXPOSE 8765

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765", "--proxy-headers", "--forwarded-allow-ips", "*"]
