#!/usr/bin/env python3
"""Roda a suíte de testes em shards com workers em paralelo (somente stdlib).

Uso (de scripts/): python3 run_tests_parallel.py [--workers N] [--list]
                   [--durations dur.json] [--write-durations out.json] [alvos...]

Semântica: a MESMA suíte do `unittest discover` — cada shard é um subprocesso
`python -m unittest <alvos>` com cwd=scripts/, para que o fail-safe de
tests/__init__.py valha por processo. Módulos são shards inteiros, exceto os de
SPLIT_BY_CLASS, fatiados por classe TestCase (test_sk_unit é o gargalo).
Os shards são submetidos do maior para o menor (LPT): peso = duração de uma
rodada anterior (--durations) ou, sem ela, a contagem de testes do shard.
"""

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SPLIT_BY_CLASS = {"tests.test_sk_unit"}


@dataclass
class Shard:
    name: str
    targets: list
    test_ids: list = field(default_factory=list)
    weight: float = 0.0


@dataclass
class ShardResult:
    shard: Shard
    returncode: int
    elapsed: float
    ran: int
    output_path: str
    problems: list = field(default_factory=list)

    @property
    def ok(self):
        return self.returncode == 0 and not self.problems


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def discover_ids():
    """IDs de todos os testes, via TestLoader (nunca AST/regex sobre o fonte)."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=str(SCRIPTS / "tests"), pattern="test_*.py", top_level_dir=str(SCRIPTS)
    )
    return sorted(test.id() for test in flatten(suite))


def module_of(test_id):
    parts = test_id.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else test_id


def class_of(test_id):
    parts = test_id.split(".")
    return ".".join(parts[:3]) if len(parts) >= 3 else test_id


def build_shards(test_ids, durations=None):
    durations = durations or {}
    groups = {}
    for tid in test_ids:
        mod = module_of(tid)
        key = class_of(tid) if mod in SPLIT_BY_CLASS else mod
        groups.setdefault(key, []).append(tid)
    shards = []
    for key in sorted(groups):
        ids = sorted(groups[key])
        shards.append(
            Shard(
                name=key,
                targets=[key],
                test_ids=ids,
                weight=float(durations.get(key, len(ids))),
            )
        )
    shards.sort(key=lambda s: (-s.weight, s.name))
    return shards


def select_ids(all_ids, targets):
    if not targets:
        return list(all_ids)
    wanted = []
    for target in targets:
        matches = [
            tid
            for tid in all_ids
            if tid == target or tid.startswith(target + ".")
        ]
        if not matches:
            raise SystemExit(f"alvo sem testes no discover: {target}")
        wanted.extend(matches)
    return sorted(set(wanted))


_RAN_RE = re.compile(r"^Ran (\d+) tests?", re.M)


def parse_ran(output):
    match = _RAN_RE.search(output)
    return int(match.group(1)) if match else None


def run_shard(shard, tmpdir):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    out_path = Path(tmpdir) / (shard.name.replace(".", "_") + ".log")
    start = time.time()
    with open(out_path, "w", encoding="utf-8") as handle:
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", *shard.targets],
            cwd=str(SCRIPTS),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
    elapsed = time.time() - start
    output = out_path.read_text(encoding="utf-8", errors="replace")
    problems = []
    ran = parse_ran(output)
    if ran is None:
        problems.append("sem linha 'Ran N tests' na saída")
        ran = -1
    elif ran == 0:
        problems.append("shard executou 0 testes")
    elif ran != len(shard.test_ids):
        problems.append(f"contagem diverge: ran={ran} esperado={len(shard.test_ids)}")
    return ShardResult(shard, proc.returncode, elapsed, ran, str(out_path), problems)


def load_durations(path):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {str(k): float(v) for k, v in data.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--list", action="store_true", help="lista shards e sai")
    parser.add_argument("--durations", help="JSON {shard: segundos} de rodada anterior")
    parser.add_argument("--write-durations", help="grava {shard: segundos} ao final")
    parser.add_argument("targets", nargs="*", help="módulos/classes inteiros ou parciais")
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers deve ser >= 1")

    test_ids = select_ids(discover_ids(), args.targets)
    shards = build_shards(test_ids, load_durations(args.durations))

    print(f"shards={len(shards)} testes={len(test_ids)} workers={args.workers}")
    if args.list:
        for shard in shards:
            print(f"{len(shard.test_ids):4d}  {shard.name}")
        return 0

    start = time.time()
    results = []
    with tempfile.TemporaryDirectory(prefix="skipper-test-shards-") as tmpdir:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(run_shard, shard, tmpdir): shard for shard in shards}
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                results.append(result)
                status = "OK" if result.ok else "FALHA"
                print(
                    f"[{status}] {result.shard.name} {result.elapsed:.1f}s "
                    f"ran={result.ran} rc={result.returncode}",
                    flush=True,
                )
        failed = [r for r in results if not r.ok]
        for result in failed:
            print(f"\n===== {result.shard.name} =====")
            for problem in result.problems:
                print(f"problema: {problem}")
            print(Path(result.output_path).read_text(encoding="utf-8", errors="replace")[-4000:])

    total_ran = sum(r.ran for r in results if r.ran > 0)
    print(
        f"\nTOTAL {time.time() - start:.1f}s shards={len(results)} "
        f"ran={total_ran} falhas={len(failed)}"
    )
    if total_ran != len(test_ids):
        print(f"ERRO: ran={total_ran} diverge do discover ({len(test_ids)})")
        failed.append(None)

    if args.write_durations:
        data = {r.shard.name: round(r.elapsed, 3) for r in results}
        Path(args.write_durations).write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"durações gravadas em {args.write_durations}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
