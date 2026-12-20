#!/usr/bin/env python3
"""Espera por evento do orquestrador do Skipper (referência state-e-retomada.md § Espera por evento).

Bloqueia até o primeiro dos alvos terminar — processo local (`--pid`, ex.: runner em segundo plano ou
comando longo do adaptador) ou agente do Paseo (`--paseo-agent`) — e devolve qual terminou. Substitui esperar o
próximo heartbeat/cron/watchdog (até 30 min ociosos por etapa); esses mecanismos ficam só como rede
de segurança para queda da sessão.

Somente leitura: não grava estado, log nem faz beat (o orquestrador faz `beat` antes de esperar).

Saída JSON no stdout e código:
  0  = ao menos um alvo terminou (`finished`), os demais seguem em `running`
  3  = teto da chamada (`--timeout`) sem término; chame de novo
  20 = o run deixou de estar `running` (waiting_user/error, concluído, abandonado): pare de esperar
  2  = erro de uso/ambiente (alvo ausente, `paseo` indisponível)
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

EXIT_FINISHED, EXIT_TIMEOUT, EXIT_STOPPED, EXIT_USAGE = 0, 3, 20, 2
# Status do Paseo que encerram a espera; qualquer outro (inclusive novo/desconhecido) segue aguardando.
PASEO_DONE = {"idle", "error", "closed", "stopped", "archived", "completed", "failed"}
PASEO_CALL_TIMEOUT = 30
PASEO_MAX_ERRORS = 3


def _pid_zombie_fallback(pid: int):
    """Estado zumbi sem `ps` (sandbox pode negar execução do binário): /proc ou libproc."""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            data = proc_stat.read_text(encoding="utf-8", errors="replace")
            close = data.rfind(")")
            state = data[close + 2 : close + 3] if close >= 0 else ""
            return state == "Z"
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            import ctypes

            lib = ctypes.CDLL("/usr/lib/libproc.dylib")
            lib.proc_pidinfo.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_ulonglong,
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            lib.proc_pidinfo.restype = ctypes.c_int
            buf = ctypes.create_string_buffer(1024)
            # PROC_PIDTBSDINFO=3; pbi_status (SRUN=2, SSLEEP=3, SSTOP=4, SZOMB=5) é o 2º u32.
            size = lib.proc_pidinfo(pid, 3, 0, buf, 1024)
            if size <= 0:
                return True
            status = int.from_bytes(buf.raw[4:8], sys.byteorder)
            return status == 5
        except (OSError, AttributeError):
            return None
    return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # Processo já encerrado e ainda não colhido pelo pai (zumbi) conta como terminado.
    try:
        stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    except OSError:
        zombie = _pid_zombie_fallback(pid)
        return True if zombie is None else not zombie
    state = stat.stdout.strip()
    if not state:
        zombie = _pid_zombie_fallback(pid)
        if zombie is not None:
            return not zombie
    return bool(state) and not state.startswith("Z")


def paseo_running(agent: str, paseo_bin: str) -> bool:
    try:
        result = subprocess.run([paseo_bin, "inspect", agent, "--json"], capture_output=True, text=True,
                                timeout=PASEO_CALL_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"paseo inspect {agent} passou de {PASEO_CALL_TIMEOUT}s") from exc
    if result.returncode != 0:
        raise RuntimeError(f"paseo inspect {agent} falhou: {(result.stderr or result.stdout).strip()[-300:]}")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"paseo inspect {agent} devolveu JSON inválido: {exc}") from exc
    status = str(data.get("Status") or data.get("status") or "").lower()
    return status not in PASEO_DONE


def run_status(run_dir: Path):
    try:
        return json.loads((run_dir / "state.json").read_text(encoding="utf-8")).get("status")
    except (OSError, json.JSONDecodeError):
        return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", required=True, help="RUN_DIR do run (lê só state.json.status)")
    parser.add_argument("--pid", type=int, action="append", default=[], help="processo local a aguardar")
    parser.add_argument("--paseo-agent", action="append", default=[], help="agente Paseo a aguardar")
    parser.add_argument("--timeout", type=float, default=540.0,
                        help="teto desta chamada em segundos (default 540, abaixo do limite de 10 min das ferramentas)")
    parser.add_argument("--interval", type=float, default=5.0, help="intervalo entre conferências")
    parser.add_argument("--paseo-bin", default=os.environ.get("SKIPPER_PASEO_BIN") or os.environ.get("ACHEI_PASEO_BIN") or "paseo")
    args = parser.parse_args(argv)

    run_dir = Path(args.run).expanduser()
    out = lambda payload: print(json.dumps(payload, ensure_ascii=False))
    if not args.pid and not args.paseo_agent:
        out({"error": "informe ao menos um --pid ou --paseo-agent"})
        return EXIT_USAGE
    if not (run_dir / "state.json").is_file():
        out({"error": f"state.json ausente em {run_dir}"})
        return EXIT_USAGE
    if args.paseo_agent and not shutil.which(args.paseo_bin):
        out({"error": f"{args.paseo_bin} indisponível para --paseo-agent"})
        return EXIT_USAGE

    if any(p <= 0 for p in args.pid):
        out({"error": "--pid exige inteiro positivo"})
        return EXIT_USAGE
    targets = [("pid", str(p)) for p in args.pid] + [("paseo", a) for a in args.paseo_agent]
    errors = {}
    start = time.monotonic()
    while True:
        status = run_status(run_dir)
        if status != "running":
            out({"stopped": True, "run_status": status, "waited_s": round(time.monotonic() - start, 1)})
            return EXIT_STOPPED
        finished, running = [], []
        for kind, ident in targets:
            try:
                alive = pid_alive(int(ident)) if kind == "pid" else paseo_running(ident, args.paseo_bin)
                errors.pop(ident, None)
            except RuntimeError as exc:
                # Falha transitória do Paseo: tolera algumas conferências antes de desistir.
                errors[ident] = errors.get(ident, 0) + 1
                if errors[ident] >= PASEO_MAX_ERRORS:
                    out({"error": str(exc), "finished": finished})
                    return EXIT_USAGE
                alive = True
            (running if alive else finished).append({kind: ident})
        waited = round(time.monotonic() - start, 1)
        if finished:
            out({"finished": finished, "running": running, "waited_s": waited})
            return EXIT_FINISHED
        if time.monotonic() - start >= args.timeout:
            out({"timeout": True, "running": running, "waited_s": waited})
            return EXIT_TIMEOUT
        time.sleep(max(0.05, min(args.interval, args.timeout - (time.monotonic() - start))))


if __name__ == "__main__":
    sys.exit(main())
