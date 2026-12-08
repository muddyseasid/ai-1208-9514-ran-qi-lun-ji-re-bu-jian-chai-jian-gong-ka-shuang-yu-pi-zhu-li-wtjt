"""CLI entrypoint supporting demo, bench, fuzz, and serve subcommands."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from turbine_taskcard_nlp.coordinator import TaskcardCoordinator, run_ephemeral_coordinator
from turbine_taskcard_nlp.http_api import create_http_server


def default_data_dir() -> str:
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return env_dir
    return os.path.join(tempfile.gettempdir(), "turbine_taskcard_nlp")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="turbine-taskcard-nlp",
        description="Gas turbine hot-section bilingual taskcard streaming parser and verifier",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run realistic bilingual turbine overhaul demo workflow")
    p_demo.add_argument("--data-dir", default=None, help="Optional persistent data directory")

    p_bench = sub.add_parser("bench", help="Benchmark streaming throughput, P95 latency, and peak memory")
    p_bench.add_argument("--items", type=int, default=600, help="Number of taskcard steps to benchmark")
    p_bench.add_argument("--data-dir", default=None, help="Optional persistent data directory")

    p_fuzz = sub.add_parser("fuzz", help="Run randomized arbitrary-split and adversarial fault fuzz suite")
    p_fuzz.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed")
    p_fuzz.add_argument("--iterations", type=int, default=40, help="Number of fuzz iterations")
    p_fuzz.add_argument("--data-dir", default=None, help="Optional persistent data directory")

    p_serve = sub.add_parser("serve", help="Start standard-library ThreadingHTTPServer API")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")
    p_serve.add_argument("--data-dir", default=None, help="Persistent SQLite WAL data directory")
    return parser


def _run_with_optional_dir(action: str, data_dir: Optional[str], **kwargs: object) -> dict[str, object]:
    if data_dir is None:
        return run_ephemeral_coordinator(action, **kwargs)
    coord = TaskcardCoordinator(Path(data_dir))
    try:
        if action == "demo":
            return coord.run_demo_workflow()
        if action == "bench":
            return coord.run_benchmark(items=int(kwargs.get("items", 600)))
        if action == "fuzz":
            return coord.run_fuzz_suite(
                seed=int(kwargs.get("seed", 42)),
                iterations=int(kwargs.get("iterations", 40)),
            )
        raise ValueError(f"Unsupported command {action}")
    finally:
        coord.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        result = _run_with_optional_dir("demo", args.data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "bench":
        result = _run_with_optional_dir("bench", args.data_dir, items=args.items)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "fuzz":
        result = _run_with_optional_dir(
            "fuzz",
            args.data_dir,
            seed=args.seed,
            iterations=args.iterations,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "serve":
        target_dir = args.data_dir or default_data_dir()
        coord = TaskcardCoordinator(target_dir)
        server = create_http_server(coord, host=args.host, port=args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            coord.close()
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
