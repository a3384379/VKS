"""Measure one exported VKS library through the installed MCP SDK.

Run the same query file and sample against two connector source roots. Output
contains timing, size/counts and a result fingerprint, with no source text.
"""

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packages/vks-connect/src")]

from vks_connect.library import read_envelope


def timing(samples):
    points = sorted(samples)
    return {
        "p50_ms": round(statistics.median(points) * 1000, 1),
        "p95_ms": round(points[(95 * len(points) + 99) // 100 - 1] * 1000, 1),
        "samples": len(points),
    }


async def measure(source, profile, file, queries, cache_mode):
    _, raw, _, payload, _ = read_envelope(file)
    fingerprint = sha256(raw).hexdigest()
    file_bytes = len(raw)
    del raw
    (profile / "default.library.json").write_text(json.dumps({"path": str(file)}), encoding="utf-8")
    env = {
        **os.environ, "PYTHONPATH": os.pathsep.join((str(source), str(ROOT))),
        "VKS_CONNECT_CONFIG_DIR": str(profile), "PYTHONHASHSEED": "0",
    }
    launcher = ["-c", "from vks_connect.cli import main; raise SystemExit(main())"]
    if cache_mode == "disabled":
        env["VKS_CONNECT_LIBRARY_CACHE"] = "off"
    elif cache_mode in {"cold", "warm"}:
        env["VKS_CONNECT_LIBRARY_CACHE"] = "on"
    cache_root = profile / "library-cache"
    syntax_cache = cache_root / "reference-syntax.json"
    if cache_mode == "warm":
        process = await asyncio.create_subprocess_exec(
            sys.executable, *launcher, "library", "status", env=env, cwd=source,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        await process.communicate()
        if process.returncode or not (any(cache_root.glob("*.terms")) or syntax_cache.is_file()):
            raise RuntimeError("Warm-cache benchmark requires a source and library that create a cache entry")
    launch = [*launcher, "mcp", "--codex-library"]
    sdk = StdioServerParameters(command=sys.executable, args=launch, cwd=source, env=env)
    cold, first, cold_result = [], [], []
    durations, fingerprints = [[] for _ in queries], {}
    for _ in range(5):
        if cache_mode == "cold":
            for entry in [*cache_root.glob("*.terms"), *cache_root.glob("query/*.query")]:
                entry.unlink()
            syntax_cache.unlink(missing_ok=True)
        boot_started = perf_counter()
        async with (
            stdio_client(sdk) as (read, write),
            ClientSession(read, write, read_timeout_seconds=timedelta(seconds=60)) as client,
        ):
            await client.initialize()
            context = await client.call_tool("get_vks_library_context", {})
            cold.append(perf_counter() - boot_started)
            if context.isError:
                raise RuntimeError("Cannot read sample library")
            for index, args in enumerate(queries):
                args = {**args, "library_ref": fingerprint}
                for repeat in range(8):
                    query_started = perf_counter()
                    result = await client.call_tool("search_vks_library", args)
                    finished = perf_counter()
                    elapsed = finished - query_started
                    if result.isError:
                        raise RuntimeError(f"Query {index + 1} failed")
                    if index == repeat == 0:
                        first.append(elapsed)
                        cold_result.append(finished - boot_started)
                    actual = result.structuredContent["data"]
                    identities = [(row.get("section_id"), row.get("quote_start"), row.get("match"),
                                   row.get("excerpt")) for row in actual]
                    digest = sha256(json.dumps(identities, ensure_ascii=False).encode()).hexdigest()
                    if index in fingerprints and fingerprints[index] != digest:
                        raise RuntimeError(f"Query {index + 1} returned inconsistent results")
                    fingerprints[index] = digest
                    if repeat >= 3:
                        durations[index].append(elapsed)
    return {
        "platform": platform.platform(), "machine": platform.machine(),
        "file_bytes": file_bytes, "ref": fingerprint,
        "documents": len(payload["documents"]),
        "sections": sum(len(row["sections"]) for row in payload["documents"]),
        "graphs": len(payload.get("business_graphs", [])),
        "scenarios": sum(len(row["scenarios"]) for row in payload.get("business_graphs", [])),
        "cache_mode": cache_mode,
        "cache_bytes": sum(entry.stat().st_size for entry in cache_root.glob("*.terms")),
        "query_projection_bytes": sum(entry.stat().st_size for entry in cache_root.glob("query/*.query")),
        "reference_syntax_cache": syntax_cache.is_file(),
        "cold_context": timing(cold),
        "first_search": timing(first),
        "cold_first_result": timing(cold_result),
        "hot": [{**timing(elapsed), "mode": args.get("retrieval_mode", "auto")}
                for args, elapsed in zip(queries, durations, strict=True)],
        "result_fingerprint": sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("queries", type=Path, help="JSON array of search_vks_library arguments")
    parser.add_argument("--source", type=Path, default=ROOT / "packages/vks-connect/src")
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--cache", choices=("default", "cold", "warm", "disabled"), default="default")
    args = parser.parse_args()
    queries = json.loads(args.queries.read_text(encoding="utf-8"))
    if not isinstance(queries, list) or not queries or not all(isinstance(query, dict) for query in queries):
        parser.error("queries must be a non-empty array of search argument objects")
    with TemporaryDirectory(prefix="vks-library-benchmark-", dir=args.scratch) as profile:
        result = asyncio.run(measure(args.source.resolve(), Path(profile), args.library.resolve(), queries, args.cache))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
