"""Run metadata, raw samples and local-only service selection."""
from contextlib import contextmanager
import csv
import hashlib
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import re
from time import perf_counter_ns

from backend.blockchain_client import load_deployment

ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "ml/artifacts"
DEPLOYMENT = Path("/deployment/local-deployment.json")
PROJECT = "hybrid-lab4-experiments"
API = "http://api:8000"
RPC = "http://hardhat:8545"
IPFS = "http://ipfs:5001/api/v0"
CENTRAL = "http://centralized:8000"


def utc():
    return datetime.now(timezone.utc).isoformat()


def local_chain():
    manifest = json.loads(DEPLOYMENT.read_text(encoding="utf-8"))
    if manifest.get("experimentProject") != PROJECT or manifest["chainInstance"] != Path("/deployment/chain-instance").read_text():
        raise RuntimeError("Run only against the dedicated Lab 4 deployment")
    chain = load_deployment(DEPLOYMENT, ROOT, rpc_url=RPC, timeout=8, load_env_signers=False)
    if chain.chain_id != 31337:
        raise RuntimeError("Local chain 31337 required")
    for item in manifest["contracts"].values():
        receipt = chain.w3.eth.get_transaction_receipt(item["txHash"])
        if receipt.status != 1 or receipt.blockHash.hex().removeprefix("0x") != item["blockHash"].removeprefix("0x"):
            raise RuntimeError("Experimental deployment receipt is stale")
    return chain


class Run:
    def __init__(self, args):
        self.args = args
        self.series = args.series
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}", args.run_id) or args.repeat < 1:
            raise ValueError("Invalid run ID or repeat")
        self.directory = Path("/results") / args.series / args.run_id
        self.directory.mkdir(parents=True, exist_ok=False)
        self.count = 0

    def add(self, experiment, **data):
        self.count += 1
        row = dict(experiment=experiment, run_id=self.args.run_id, series=self.series,
                   repeat=self.args.repeat, seed=self.args.seed, timestamp_utc=utc(),
                   sample_id=self.count, status="ok", error_kind="")
        row.update(data)
        with (self.directory / "samples.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")

    @contextmanager
    def phase(self, experiment, phase, **fields):
        started = perf_counter_ns()
        try:
            yield
        except Exception as error:
            self.add(experiment, phase=phase, started_monotonic_ns=started, elapsed_ms=(perf_counter_ns()-started)/1e6,
                     status="error", error_kind=type(error).__name__, **fields)
            raise
        else:
            self.add(experiment, phase=phase, started_monotonic_ns=started, elapsed_ms=(perf_counter_ns()-started)/1e6, **fields)

    def save(self, filename, data):
        with (self.directory / filename).open("x", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")

    def execute(self, function):
        packages = {}
        for package in ("web3", "httpx", "numpy", "pandas", "scikit-learn", "lightgbm", "fastapi", "psycopg"):
            try:
                packages[package] = version(package)
            except PackageNotFoundError:
                continue
        source_hashes = {}
        for file in sorted((ROOT/"experiments").rglob("*")):
            if file.suffix in {".py", ".mjs", ".ts", ".yml", ".ps1", ".sql"}:
                source_hashes[file.relative_to(ROOT).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
        metadata = dict(parameters=vars(self.args), started_at_utc=utc(),
                        experiment_source_sha256=source_hashes,
                        source_git_sha=os.environ["LAB4_BASE_SHA"], tool_versions=packages,
                        python=platform.python_version(), os=platform.platform(),
                        cpuset=os.getenv("LAB4_CPUSET"), effective_affinity=sorted(os.sched_getaffinity(0)),
                        cgroup_memory_max=Path("/sys/fs/cgroup/memory.max").read_text().strip(),
                        units={"elapsed_ms": "ms", "gas_used": "gas", "byte_count": "bytes"})
        self.save("manifest.json", metadata)
        try:
            function(self, self.args)
        except Exception as error:
            self.add(self.args.command, status="error", error_kind=type(error).__name__)
            self.save("outcome.json", {"status": "error", "rows": self.count})
            raise
        else:
            self.save("outcome.json", {"status": "ok", "rows": self.count})
        finally:
            rows = read_samples(self.directory)
            keys = list(dict.fromkeys(key for row in rows for key in row))
            if keys:
                with (self.directory / "samples.csv").open("x", newline="", encoding="utf-8") as file:
                    writer = csv.DictWriter(file, fieldnames=keys)
                    writer.writeheader()
                    writer.writerows(rows)
        print(self.directory)


def read_samples(directory):
    path = directory / "samples.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
