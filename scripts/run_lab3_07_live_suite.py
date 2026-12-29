"""Portable reproducible live-integration runner for PostgreSQL + Real ML Oracle Service.

Safety guarantees:
- Uses pathlib, sys.executable, and relative paths from the repository root (zero personal paths).
- Reads ORACLE_PRIVATE_KEY strictly from environment or local .env (no hardcoded keys).
- Fails closed if an external local IPFS Kubo or Hardhat node is already running on 127.0.0.1,
  refusing to run deploy:local or seed_demo.py --force against a foreign stand unless the user
  explicitly passes --allow-existing-services.
- Never restarts, kills, or modifies foreign running services or working PostgreSQL data;
  only terminates ephemeral subprocesses spawned by this invocation.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent


def _is_http_up(url: str, *, post: bool = False) -> bool:
    try:
        req = urllib.request.Request(url, method="POST" if post else "GET")
        with urllib.request.urlopen(req, timeout=1.5):
            return True
    except Exception:
        return False


def _is_hardhat_up(rpc_url: str = "http://127.0.0.1:8545") -> bool:
    try:
        req = urllib.request.Request(
            rpc_url,
            data=b'{"jsonrpc":"2.0","method":"eth_chainId","params":[],"id":1}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def check_external_services_guard(
    *,
    ipfs_running: bool,
    hardhat_running: bool,
    allow_existing_services: bool,
) -> None:
    """Fail closed before mutating an already-running external local stand without explicit consent."""
    if allow_existing_services:
        return
    detected: list[str] = []
    if ipfs_running:
        detected.append("IPFS Kubo (127.0.0.1:5001)")
    if hardhat_running:
        detected.append("Hardhat Network (127.0.0.1:8545)")
    if detected:
        joined = ", ".join(detected)
        raise RuntimeError(
            f"Refusing to run deploy:local and seed_demo.py --force against already-running "
            f"local service(s): {joined}. Stop those services to use an isolated ephemeral stand, "
            "or explicitly pass --allow-existing-services if you intend to target them."
        )


def _wait_until(check_fn, label: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check_fn():
            return
        time.sleep(0.5)
    raise RuntimeError(f"Service '{label}' did not become ready within {timeout:.0f}s")


def _load_env_if_present(path: Path, env: dict[str, str]) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in env:
            env[key] = val


def _npm_cmd(args: list[str]) -> list[str]:
    if os.name == "nt":
        return ["cmd", "/c", " ".join(["npm", *args])]
    return ["npm", *args]


def _npx_cmd(args: list[str]) -> list[str]:
    if os.name == "nt":
        return ["cmd", "/c", " ".join(["npx", *args])]
    return ["npx", *args]


def _resolve_ipfs_binary(repo_root: Path) -> str:
    local_kubo = repo_root / "runtime" / "tools" / "kubo" / ("ipfs.exe" if os.name == "nt" else "ipfs")
    if local_kubo.is_file():
        return str(local_kubo)
    found = shutil.which("ipfs")
    if found:
        return found
    raise FileNotFoundError(f"IPFS Kubo binary not found at {local_kubo} or on PATH")


def _terminate_owned_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def _run_step(cmd: list[str], *, cwd: Path, env: dict[str, str], label: str) -> subprocess.CompletedProcess:
    print(f"=== {label} ===", flush=True)
    res = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)
    if res.stdout:
        print(res.stdout, flush=True)
    if res.stderr:
        print(res.stderr, file=sys.stderr, flush=True)
    if res.returncode != 0:
        raise RuntimeError(f"Step '{label}' failed with exit code {res.returncode}")
    return res


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Portable live E2E & regression runner for PostgreSQL + Real ML Oracle Service."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=DEFAULT_REPO_ROOT,
        help="Repository root directory (defaults to parent of scripts/)",
    )
    parser.add_argument(
        "--evidence-out",
        type=Path,
        default=None,
        help="Path for live evidence JSON (default: runtime/oracle/lab3_07r_live_evidence.json)",
    )
    parser.add_argument(
        "--allow-existing-services",
        action="store_true",
        help="Explicitly allow targeting an already-running local IPFS/Hardhat stand",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    python_exe = sys.executable
    evidence_path = (
        args.evidence_out.resolve()
        if args.evidence_out is not None
        else (repo_root / "runtime" / "oracle" / "lab3_07r_live_evidence.json")
    )

    env = os.environ.copy()
    _load_env_if_present(repo_root / "runtime" / "pg_local.env", env)
    _load_env_if_present(repo_root / ".env", env)
    env.setdefault("IPFS_PATH", str(repo_root / "runtime" / "ipfs"))

    if not env.get("ORACLE_PRIVATE_KEY"):
        raise RuntimeError(
            "ORACLE_PRIVATE_KEY must be provided via environment or local .env (never hardcoded)."
        )

    ipfs_already_up = _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True)
    hardhat_already_up = _is_hardhat_up("http://127.0.0.1:8545")
    check_external_services_guard(
        ipfs_running=ipfs_already_up,
        hardhat_running=hardhat_already_up,
        allow_existing_services=bool(args.allow_existing_services),
    )

    ipfs_proc: subprocess.Popen | None = None
    hh_proc: subprocess.Popen | None = None
    try:
        if not ipfs_already_up:
            ipfs_bin = _resolve_ipfs_binary(repo_root)
            ipfs_proc = subprocess.Popen(
                [ipfs_bin, "daemon"],
                cwd=str(repo_root),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_until(lambda: _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True), "IPFS Kubo")
        else:
            print("Using explicitly allowed local IPFS Kubo on 127.0.0.1:5001 (will not stop).", flush=True)

        if not hardhat_already_up:
            hh_proc = subprocess.Popen(
                _npx_cmd(["hardhat", "node", "--hostname", "127.0.0.1", "--port", "8545"]),
                cwd=str(repo_root / "contracts"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_until(lambda: _is_hardhat_up("http://127.0.0.1:8545"), "Hardhat Network")
        else:
            print("Using explicitly allowed local Hardhat node on 127.0.0.1:8545 (will not stop).", flush=True)

        # 1) Deploy local contracts & seed demo images #1 and #2
        _run_step(_npm_cmd(["run", "deploy:local"]), cwd=repo_root / "contracts", env=env, label="deploy:local")
        _run_step(
            [python_exe, str(Path("scripts") / "seed_demo.py"), "--network", "localhost", "--force"],
            cwd=repo_root,
            env=env,
            label="seed_demo",
        )

        # 2) Run reproducible CLI demo TWICE (publish + idempotent repeat)
        cli_cmd = [
            python_exe,
            "-m",
            "oracle.service",
            "--image-id",
            "1",
            "--mode",
            "synthetic_demo",
            "--dataset-image-id",
            "783",
            "--forecast-date",
            "2026-10-05",
            "--should-cache",
            "true",
            "--decision-source",
            "operator_demo",
        ]
        demo1 = _run_step(cli_cmd, cwd=repo_root, env=env, label="CLI Demo Run #1 (Publish)")
        demo2 = _run_step(cli_cmd, cwd=repo_root, env=env, label="CLI Demo Run #2 (Idempotency)")

        s1 = json.loads(demo1.stdout)
        s2 = json.loads(demo2.stdout)
        assert s1["job_created"] is True
        assert s1["reused_existing_audit"] is False
        assert s1["is_model_registered"] is True
        assert s1["integrity_verification"]["verified"] is True
        assert s2["job_created"] is False
        assert s2["reused_existing_audit"] is True
        assert s2["audit_id"] == s1["audit_id"]
        assert s2["tx_hash"] == s1["tx_hash"]

        # Read exact saved input JSON, report JSON, image catalog entry, and on-chain receipt
        sys.path.insert(0, str(repo_root))
        from backend.blockchain_client import get_manifest_path, load_deployment
        from backend.db import get_connection, get_image

        ctx = load_deployment(get_manifest_path(repo_root, "localhost"), repo_root, load_env_signers=False)
        rcpt = ctx.w3.eth.get_transaction_receipt(s1["tx_hash"])
        stem = s1["idempotency_key"][:24]
        scoped_dir = repo_root / "runtime" / "oracle" / str(s1["chain_id"]) / s1["deployment_id"]
        input_json = json.loads((scoped_dir / f"input_{stem}.json").read_text(encoding="utf-8"))
        report_json = json.loads((scoped_dir / f"report_{stem}.json").read_text(encoding="utf-8"))
        with get_connection(env["DATABASE_URL"]) as conn:
            img_row = get_image(
                conn,
                chain_id=ctx.chain_id,
                deployment_id=s1["deployment_id"],
                registry_address=ctx.image_registry.address,
                image_id=1,
            )

        evidence = {
            "run1_summary": s1,
            "run2_summary": s2,
            "catalog_image_1": {
                "size_bytes": img_row["size_bytes"],
                "encrypted_size_bytes": img_row["encrypted_size_bytes"],
                "cold_path": img_row["cold_path"],
                "cid": img_row["cid"],
            }
            if img_row
            else None,
            "receipt": {
                "transactionHash": s1["tx_hash"],
                "blockNumber": int(rcpt["blockNumber"]),
                "status": int(rcpt["status"]),
                "gasUsed": int(rcpt["gasUsed"]),
                "from": str(rcpt["from"]),
                "to": str(rcpt["to"]),
            },
            "input_json": input_json,
            "report_json": report_json,
        }
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_path.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Saved live evidence to {evidence_path}", flush=True)

        # 3) Run ALL Oracle Service tests
        _run_step(
            [python_exe, "-m", "pytest", "oracle/tests/test_oracle_service.py", "-v"],
            cwd=repo_root,
            env=env,
            label="pytest oracle/tests/test_oracle_service.py",
        )

        # 4) Run ALL PostgreSQL DB tests
        _run_step(
            [python_exe, "-m", "pytest", "backend/tests/test_db_layer.py", "-v"],
            cwd=repo_root,
            env=env,
            label="pytest backend/tests/test_db_layer.py",
        )

        # 5) Run ALL 32 Lab 2 Python regression tests
        _run_step(
            [
                python_exe,
                "-m",
                "pytest",
                "backend/tests/test_storage_unit.py",
                "backend/tests/test_deployment_and_signing.py",
                "backend/tests/test_storage_integration.py",
                "backend/tests/test_e2e_integration.py",
                "oracle/tests/test_mock_oracle.py",
                "-v",
            ],
            cwd=repo_root,
            env=env,
            label="pytest 32 Lab 2 tests",
        )
        return 0
    finally:
        _terminate_owned_proc(hh_proc)
        _terminate_owned_proc(ipfs_proc)


if __name__ == "__main__":
    raise SystemExit(main())
