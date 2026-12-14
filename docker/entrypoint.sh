#!/bin/sh
# Prepara o volume de dados na primeira subida e entrega o processo ao CMD.
set -e
mkdir -p /data/repos /data/worktrees /data/users /data/logs
if [ ! -f "$TASK_MANAGER_CONFIG" ]; then
    cp /app/docker/task-manager.toml "$TASK_MANAGER_CONFIG"
    echo "Criado $TASK_MANAGER_CONFIG: configure os projetos em /config (admin)."
fi
if [ -z "$TM_SECRET_KEY" ]; then
    echo "AVISO: TM_SECRET_KEY vazio; usando uma chave gerada em /data/secret.key." >&2
fi
if [ -z "$OP_OAUTH_CLIENT_ID" ]; then
    echo "AVISO: OP_OAUTH_CLIENT_ID vazio; ninguem consegue entrar ate configurar o app OAuth." >&2
fi
exec "$@"
