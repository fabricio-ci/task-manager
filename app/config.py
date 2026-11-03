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
    "modo_padrao": "manual",          # auto | manual
    "poll_op_min": 10,
    "poll_merge_min": 5,
    "worktree_root": "{repo_parent}",
    "branch_pattern": "feat/{id}-{slug}",
    "porta": 8765,
    "status": {
        "em_andamento": "Em andamento",
        "desenvolvido": "Desenvolvido",
        # status do OP (alem dos fechados) que contam como dependencia cumprida
        # para tasks que nao estao no Task Manager
        "liberam_dependentes": [],
    },
    "projetos": {},
    "hosts": {"gitlab": {"url": "", "token_env": "GITLAB_TOKEN"}},
}

PROJECT_DEFAULTS = {
    "path": "",
    "base": "main",
    "host": "plain",                  # gitlab | github | plain
    "remote_project": "",
    "mr_via": "",                     # vazio = padrao do host
    "prompt": "",                     # vazio = prompts/implementar.md
    "permission_mode": "acceptEdits",
    "allowed_tools": ["Read", "Grep", "Glob", "Edit", "Write", "Bash"],
}

_lock = threading.Lock()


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
