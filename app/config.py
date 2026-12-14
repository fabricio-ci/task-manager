"""Configuracao do Task Manager (task-manager.toml).

Tudo que e especifico de um projeto (repo, branch base, host git, forma de
abrir MR/PR, prompt) mora aqui; o codigo nao conhece nenhum projeto.
"""
import copy
import os
import threading
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("TASK_MANAGER_CONFIG", ROOT / "task-manager.toml"))
DEFAULT_PROMPT = ROOT / "prompts" / "implementar.md"

DEFAULTS = {
    "max_paralelo": 2,
    "max_paralelo_usuario": 2,        # execucoes simultaneas de um mesmo usuario
    "modo_padrao": "manual",          # auto | manual
    "poll_op_min": 10,
    "poll_merge_min": 5,
    # limites de cada execucao do agente (0 = sem limite)
    "timeout_min": 90,
    "max_custo_usd": 20,
    # o agente e barrado ao tentar editar arquivo da area de outra task ativa (hook)
    "trava_areas": True,
    "silencio_min": 20,               # sem nenhum evento do agente por esse tempo: travou
    # modelo do Claude por tipo de execucao (alias ou id; vazio = padrao do Claude Code)
    "modelos": {"areas": "", "implementar": "", "pedido": "", "console": "", "revisor": ""},
    "worktree_root": "{repo_parent}",
    "branch_pattern": "feat/{id}-{slug}",
    "porta": 8765,
    "status": {
        "em_andamento": "Em andamento",
        "desenvolvido": "Desenvolvido",
        # status do OP (alem dos fechados) que contam como dependencia cumprida
        # para tasks que nao estao no Task Manager
        "liberam_dependentes": [],
        # status do OP (abertos) que nao entram no backlog: o trabalho ja saiu
        # das maos do dev; a task volta se o card retornar a outro status
        "fora_backlog": ["Desenvolvido", "Em testes", "Testado", "Fechado"],
    },
    "projetos": {},
    "hosts": {"gitlab": {"url": "", "token_env": "GITLAB_TOKEN"}},
}

PROJECT_DEFAULTS = {
    "path": "",
    "clone_url": "",                  # modo servidor: o repo e clonado daqui em <dados>/repos/<chave>
    "base": "main",
    "host": "plain",                  # gitlab | github | plain
    "remote_project": "",
    "mr_via": "",                     # vazio = padrao do host
    "prompt": "",                     # vazio = prompts/implementar.md
    "permission_mode": "acceptEdits",
    # PowerShell: no Windows o Claude roda comandos por ela, nao pelo Bash
    "allowed_tools": ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "PowerShell"],
    # comando de verificacao (testes, lint) que o Task Manager roda no worktree depois do
    # agente dizer que terminou; exit != 0 devolve a saida ao agente. Vazio = nao verifica
    "check_cmd": "",
    "check_timeout_min": 15,
    "check_tentativas": 2,            # correcoes automaticas antes de desistir
    # pipeline do MR falhou: retoma o agente sozinho, ate `pipeline_tentativas` vezes, e
    # para antes se a mesma falha voltar depois de uma correcao
    "pipeline_auto": False,
    "pipeline_tentativas": 2,
    # revisor independente: agente somente leitura que confere a entrega contra o pedido
    # antes de a task ir para "MR aberto"; achado grave volta ao agente `revisor_rodadas` vezes
    "revisor": False,
    "revisor_rodadas": 1,
    "revisor_timeout_min": 15,
    # caminhos ignorados pelo git que o worktree reaproveita do repo principal, para o
    # agente nao reinstalar dependencias: pasta vira link (junction), arquivo e copiado
    "worktree_links": [],
}

_lock = threading.Lock()


def server_mode():
    """TM_MODO=servidor: roda num servidor (Docker) para varios usuarios. Cada execucao usa as
    credenciais de quem a disparou, os repos sao clonados num volume e nao ha modo terminal."""
    return os.environ.get("TM_MODO", "").strip().lower() == "servidor"


def _merge(base, over):
    out = copy.deepcopy(base)
    for key, val in over.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], val)
        else:
            out[key] = val
    return out


def load():
    with _lock:
        data = {}
        if CONFIG_PATH.exists():
            # utf-8-sig: editores e o PowerShell 5.1 gravam BOM no Windows
            data = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    return _merge(DEFAULTS, data)


def save(cfg):
    with _lock:
        CONFIG_PATH.write_text(dump_toml(cfg), encoding="utf-8")


def project(cfg, key):
    """Config de um projeto com os defaults preenchidos (None se nao mapeado)."""
    raw = cfg["projetos"].get(key)
    if raw is None:
        return None
    out = _merge(PROJECT_DEFAULTS, raw)
    out["key"] = key
    return out


# --- serializacao TOML minima (escalares, listas e tabelas aninhadas) -------

def _toml_value(val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(v) for v in val) + "]"
    text = str(val).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _toml_key(key):
    return key if key.replace("-", "").replace("_", "").isalnum() else _toml_value(key)


def dump_toml(data, prefix=""):
    lines = []
    tables = []
    for key, val in data.items():
        if isinstance(val, dict):
            tables.append((key, val))
        else:
            lines.append(f"{_toml_key(key)} = {_toml_value(val)}")
    out = "\n".join(lines)
    for key, val in tables:
        name = f"{prefix}.{_toml_key(key)}" if prefix else _toml_key(key)
        body = dump_toml(val, name)
        has_scalars = any(not isinstance(v, dict) for v in val.values())
        block = (f"[{name}]\n" if has_scalars or not val else "") + body
        out += ("\n\n" if out else "") + block.strip("\n")
    return out + ("\n" if not prefix else "")
