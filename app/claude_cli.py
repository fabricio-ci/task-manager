"""Helpers para rodar o Claude Code headless e ler o que ele devolve."""
import json
import os
import re
import shutil


def binary():
    return os.environ.get("CLAUDE_BIN") or shutil.which("claude") or "claude"


def model_args(kind):
    """`--model` do tipo de execucao (areas | implementar | pedido | console | revisor), se configurado."""
    from . import config
    model = str(config.load()["modelos"].get(kind) or "").strip()
    return ["--model", model] if model else []


def extract_json(text):
    """Ultimo objeto JSON valido no texto (bloco ```json``` ou linha solta)."""
    if not text:
        return None
    candidates = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates += [l.strip() for l in text.splitlines() if l.strip().startswith("{")]
    for raw in reversed(candidates):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def structured(result_event):
    """Saida estruturada de um evento `result` (--json-schema), com fallback no texto."""
    data = result_event.get("structured_output")
    if isinstance(data, dict):
        return data
    return extract_json(result_event.get("result") or "")


MR_URL = re.compile(r"https?://\S+?/(?:-/merge_requests|pull)/\d+")


def find_mr_url(text):
    found = MR_URL.findall(text or "")
    return found[-1] if found else None
