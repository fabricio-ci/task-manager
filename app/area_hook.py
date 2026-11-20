"""Hook PreToolUse do agente de uma task: barra a escrita ANTES de ela acontecer.

O Claude Code chama este script (via `--settings`, ver runner.hook_settings) antes de cada
Edit/Write/MultiEdit/NotebookEdit, com o pedido em JSON no stdin. Sair com 2 nega a
ferramenta e o stderr vai para o agente como motivo.

Nega duas coisas:
  - arquivo dentro da area de OUTRA task ativa do mesmo projeto;
  - arquivo do repositorio principal, fora do worktree da task.
Arquivo fora das areas previstas e que nao e de ninguem passa, e a area e reservada na
hora (o `runner.guard` so veria no proximo ciclo).

So enxerga as ferramentas de edicao: escrita por shell (Bash/PowerShell) nao passa aqui,
entao o `runner.guard` continua conferindo o diff. Qualquer erro deixa passar.

Uso: python area_hook.py <op_id> <banco> <config>
"""
import json
import os
import sys


def _real(path):
    return os.path.realpath(str(path))


def _relative(target, root):
    """`target` relativo a `root` com '/', ou None se esta fora. Compara sem diferenciar
    maiusculas no Windows, mas devolve o caminho com a grafia real (as areas diferenciam)."""
    target, root = _real(target), _real(root)
    if os.path.normcase(target) == os.path.normcase(root):
        return ""
    if os.path.normcase(target).startswith(os.path.normcase(root).rstrip("\\/") + os.sep):
        return target[len(root.rstrip("\\/")) + 1:].replace("\\", "/")
    return None


def decide(op_id, payload):
    """Motivo para negar a ferramenta, ou None (deixa passar)."""
    from . import areas, config, db
    tool_input = payload.get("tool_input") or {}
    raw = tool_input.get("file_path") or tool_input.get("notebook_path")
    task = db.get_task(op_id)
    if not raw or not task or not task["worktree_path"]:
        return None
    path = str(raw)
    if not os.path.isabs(path):
        path = os.path.join(payload.get("cwd") or task["worktree_path"], path)
    rel = _relative(path, task["worktree_path"])
    if rel is None:
        pcfg = config.project(config.load(), task["project"])
        inside = _relative(path, pcfg["path"]) if pcfg and pcfg["path"] else None
        if inside is None:
            return None             # fora do projeto (temporarios, notas): nao e daqui
        with db.tx() as conn:
            _note(conn, op_id, f"bloqueado: tentou alterar {inside} no repositorio principal, "
                               "fora do worktree")
        return (f"Bloqueado pelo Task Manager: esse caminho fica no repositorio principal, e "
                f"esta task trabalha so no worktree {task['worktree_path']}. Altere o mesmo "
                f"arquivo dentro do worktree ({inside}).")
    if not rel or rel == ".git" or rel.startswith(".git/"):
        return None
    with db.tx() as conn:
        mine = db.group_ids(conn, op_id)
        if areas.covered(rel, _areas(conn, mine)):
            return None
        marks = ",".join("?" * len(mine))
        for other in conn.execute(
                f"SELECT op_id, subject FROM task WHERE project = ? AND grupo_de IS NULL "
                f"AND op_id NOT IN ({marks}) AND state IN {db.ACTIVE_STATES} ORDER BY op_id",
                (task["project"], *mine)).fetchall():
            theirs = _areas(conn, db.group_ids(conn, other["op_id"]))
            if any(areas.overlap(rel, a) for a in theirs):
                _note(conn, op_id, f"bloqueado: tentou alterar {rel}, reservado pela "
                                   f"#{other['op_id']}")
                return (
                    f"Bloqueado pelo Task Manager: {rel} esta reservado pela task "
                    f"#{other['op_id']} ({other['subject']}), em andamento em outro worktree. "
                    "Nao altere esse arquivo nem tente por outro caminho (shell, copia). Faca o "
                    "resto da task; se ela nao puder ser concluida sem essa mudanca, termine com "
                    f"status \"falhou\" e diga no resumo que depende da #{other['op_id']}.")
        added = conn.execute("INSERT OR IGNORE INTO area (task_id, path, origem, nota) "
                             "VALUES (?, ?, 'diff', 'alterado fora das areas previstas')",
                             (op_id, rel)).rowcount
        if added:
            db.log_event(conn, op_id, "alerta", f"alterou fora das areas previstas: {rel}")
    return None


def _areas(conn, ids):
    from . import db
    out = []
    for tid in ids:
        out += [a for a in db.areas_of(conn, tid) if a not in out]
    return out


def _note(conn, op_id, msg):
    """Uma linha por motivo: o agente costuma tentar a mesma escrita mais de uma vez."""
    from . import db
    seen = conn.execute("SELECT 1 FROM event WHERE task_id = ? AND msg = ? LIMIT 1",
                        (op_id, msg)).fetchone()
    if not seen:
        db.log_event(conn, op_id, "alerta", msg)


def main(argv):
    try:
        op_id, db_path, config_path = int(argv[1]), argv[2], argv[3]
        os.environ["TASK_MANAGER_DB"] = db_path
        os.environ["TASK_MANAGER_CONFIG"] = config_path
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import app.area_hook as hook        # com o pacote, os imports relativos funcionam
        reason = hook.decide(op_id, json.load(sys.stdin))
    except Exception:  # noqa: BLE001 - hook quebrado nao pode travar o agente; o guard confere
        return 0
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
