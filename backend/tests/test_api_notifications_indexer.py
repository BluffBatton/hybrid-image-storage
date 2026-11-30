"""Automated tests for LAB3-09D: Event Indexer + Notifications API (OPT-5).

- PostgreSQL: real isolated ``image_storage_test`` database and dedicated ``image_app_test`` role.
- Chain: a deterministic in-memory ``eth_getLogs`` source returning logs that are ABI-encoded
  byte-for-byte like the real Solidity events (topics/data built from the compiled ABI). Real Hardhat
  logs are verified separately by scripts/run_lab3_09d_live_e2e.py.
- API: FastAPI TestClient with real EIP-191 wallet sign-in and real lifespan.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from eth_abi import encode
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient
from hexbytes import HexBytes
from web3 import Web3
from web3._utils.events import event_abi_to_log_topic

import backend.api.event_indexer as indexer_module
from backend.api import ApiConfig, ApiConfigError, DeploymentScope, create_app
from backend.api.event_indexer import MAX_BLOCK_RANGE, EventIndexer
from backend.blockchain_client import LOCAL_CHAIN_ID, load_env_file
from backend.db import (
    assert_test_database_url,
    get_chain_sync_state,
    get_connection,
    init_test_schema,
    list_notifications,
    truncate_test_tables,
)
from ml.config import REPO_ROOT
from oracle.preparation import load_verified_oracle_forecaster

TEST_AUTH_SECRET = "TestOnlyHighEntropySessionSecret_9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c"
ADDRS = {
    "ImageRegistry": "0x5FbDB2315678afecb367f032d93F642f64180aa3",
    "AccessPayment": "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512",
    "CacheAuditRegistry": "0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0",
}
DEP_A = "lab3-09d-test-dep-a"
DEP_B = "lab3-09d-test-dep-b"
HUGE_WEI = 10**30 + 12345  # far above 2**53: must survive as an exact decimal string


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set; start local PostgreSQL 18 first.")
    params = assert_test_database_url(url)
    with get_connection(url) as conn:
        init_test_schema(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return test_db_url


@pytest.fixture(scope="session")
def verified_forecaster():
    return load_verified_oracle_forecaster()


def _abi(name: str) -> list[dict[str, Any]]:
    path = REPO_ROOT / "contracts" / "artifacts" / "contracts" / f"{name}.sol" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))["abi"]


def _write_manifest(tmp_path: Path, deployment_block: int | None) -> Path:
    contracts: dict[str, Any] = {}
    for name, address in ADDRS.items():
        entry: dict[str, Any] = {"address": address, "artifact": f"contracts/artifacts/contracts/{name}.sol/{name}.json"}
        if deployment_block is not None:
            entry["blockNumber"] = deployment_block
        contracts[name] = entry
    path = tmp_path / "local-deployment.json"
    path.write_text(json.dumps({"network": "localhost", "chainId": LOCAL_CHAIN_ID, "contracts": contracts}))
    return path


def _make_config(db_url: str, manifest: Path, deployment_id: str = DEP_A, poll: float = 0.2) -> ApiConfig:
    return ApiConfig(
        host="127.0.0.1",
        port=8000,
        workers=1,
        network="localhost",
        expected_chain_id=LOCAL_CHAIN_ID,
        deployment_id=deployment_id,
        deployment_manifest_path=manifest,
        expected_image_registry=ADDRS["ImageRegistry"].lower(),
        expected_access_payment=ADDRS["AccessPayment"].lower(),
        expected_audit_registry=ADDRS["CacheAuditRegistry"].lower(),
        database_url=db_url,
        ethereum_rpc_url="http://127.0.0.1:8545",
        ipfs_api_url="http://127.0.0.1:5001/api/v0",
        cache_capacity_bytes=1024 * 1024,
        cold_storage_dir=manifest.parent / "cold",
        file_keys_dir=manifest.parent / "keys",
        oracle_artifacts_dir=manifest.parent / "oracle",
        artifacts_dir=REPO_ROOT / "ml" / "artifacts",
        trusted_manifest_path=REPO_ROOT / "ml" / "trusted_artifacts.json",
        auth_secret=TEST_AUTH_SECRET,
        indexer_poll_interval_seconds=poll,
    )


def _scope(deployment_id: str = DEP_A) -> DeploymentScope:
    return DeploymentScope(
        network="localhost",
        chain_id=LOCAL_CHAIN_ID,
        deployment_id=deployment_id,
        image_registry_address=ADDRS["ImageRegistry"].lower(),
        access_payment_address=ADDRS["AccessPayment"].lower(),
        audit_registry_address=ADDRS["CacheAuditRegistry"].lower(),
    )


class _Call:
    def __init__(self, value: Any) -> None:
        self._value = value

    def call(self, *, block_identifier: int | None = None) -> Any:
        return self._value


class _AuditFunctions:
    def __init__(self, active_oracle: str, admin: str) -> None:
        self._oracle = active_oracle
        self.admins = {admin.lower()}

    def activeOracle(self) -> _Call:
        return _Call(self._oracle)

    def ORACLE_ROLE(self) -> _Call:
        return _Call(b"\x11" * 32)

    def hasRole(self, role: bytes, account: str) -> _Call:
        if role == b"\x00" * 32:
            return _Call(account.lower() in self.admins)
        return _Call(account.lower() == self._oracle.lower())


class FakeChain:
    """In-memory eth namespace: deterministic ``get_logs`` + controllable failures and latency."""

    def __init__(self) -> None:
        self.logs: list[dict[str, Any]] = []
        self.foreign_logs: list[dict[str, Any]] = []
        self.owners: dict[int, str] = {}
        self.block_number = 0
        self.fail_next_get_logs = 0
        self.latency = 0.0
        self.calls: list[tuple[str, int, int]] = []
        self._guard = threading.Lock()
        self.eth = self

    def get_logs(self, flt: dict[str, Any]) -> list[dict[str, Any]]:
        if self.latency:
            time.sleep(self.latency)
        with self._guard:
            if self.fail_next_get_logs > 0:
                self.fail_next_get_logs -= 1
                raise ConnectionError("simulated RPC outage http://secret-rpc.invalid/key")
            self.calls.append((str(flt["address"]).lower(), int(flt["fromBlock"]), int(flt["toBlock"])))
        wanted = set(flt["topics"][0])
        matching = [
            lg
            for lg in self.logs
            if lg["address"].lower() == str(flt["address"]).lower()
            and flt["fromBlock"] <= lg["blockNumber"] <= flt["toBlock"]
            and "0x" + bytes(lg["topics"][0]).hex() in wanted
        ]
        return matching + list(self.foreign_logs)


def _contract(name: str, functions: Any = None) -> SimpleNamespace:
    real = Web3().eth.contract(address=ADDRS[name], abi=_abi(name))
    return SimpleNamespace(address=real.address, events=real.events, functions=functions)


def _make_ctx(chain: FakeChain, active_oracle: str, admin: str) -> SimpleNamespace:
    return SimpleNamespace(
        w3=chain,
        chain_id=LOCAL_CHAIN_ID,
        image_registry=_contract("ImageRegistry", SimpleNamespace(ownerOf=lambda image_id: _Call(chain.owners[image_id]))),
        access_payment=_contract("AccessPayment"),
        cache_audit_registry=_contract("CacheAuditRegistry", _AuditFunctions(active_oracle, admin)),
        accounts={"admin": admin},
    )


def _topic_word(typ: str, value: Any) -> bytes:
    if typ == "address":
        return bytes(12) + bytes.fromhex(value[2:])
    if typ.startswith("uint"):
        return int(value).to_bytes(32, "big")
    if typ == "bytes32":
        return bytes(value)
    raise AssertionError(f"unsupported indexed type {typ}")


_TX_COUNTER = iter(range(1, 10**9))


def make_log(contract_name: str, event: str, args: dict[str, Any], *, block: int, log_index: int = 0, tx_index: int = 0) -> dict[str, Any]:
    contract = _contract(contract_name)
    abi = contract.events[event].abi
    topics = [HexBytes(event_abi_to_log_topic(abi))]
    data_types: list[str] = []
    data_values: list[Any] = []
    for item in abi["inputs"]:
        value = args[item["name"]]
        if item["indexed"]:
            topics.append(HexBytes(_topic_word(item["type"], value)))
        else:
            data_types.append(item["type"])
            data_values.append(value)
    return {
        "address": contract.address,
        "topics": topics,
        "data": HexBytes(encode(data_types, data_values)),
        "blockNumber": block,
        "transactionIndex": tx_index,
        "logIndex": log_index,
        "transactionHash": HexBytes(Web3.keccak(text=f"tx-{next(_TX_COUNTER)}")),
        "blockHash": HexBytes(Web3.keccak(text=f"blk-{block}")),
        "removed": False,
    }


def _wallets() -> SimpleNamespace:
    return SimpleNamespace(**{n: Account.create() for n in ("owner", "buyer", "user", "admin", "oracle", "stranger")})


def _fixture_world(db_url: str, tmp_path: Path, *, deployment_block: int | None = None, deployment_id: str = DEP_A):
    wallets = _wallets()
    chain = FakeChain()
    ctx = _make_ctx(chain, wallets.oracle.address, wallets.admin.address)
    manifest = _write_manifest(tmp_path, deployment_block)
    config = _make_config(db_url, manifest, deployment_id)
    indexer = EventIndexer(config=config, scope=_scope(deployment_id), deployment_ctx=ctx)
    return wallets, chain, ctx, config, indexer


def _all_notifications(db_url: str, wallet: str, deployment_id: str = DEP_A) -> list[dict[str, Any]]:
    with get_connection(db_url) as conn:
        return list_notifications(
            conn, chain_id=LOCAL_CHAIN_ID, deployment_id=deployment_id, recipient_address=wallet.lower(), limit=200
        )


def test_sale_notification_uses_registry_owner_and_preserves_checkpoints(clean_db: str, tmp_path: Path) -> None:
    wallets, chain, ctx, config, indexer = _fixture_world(clean_db, tmp_path)
    chain.owners[77] = wallets.owner.address
    chain.block_number = 2
    indexer.sync_once()
    older = make_log("AccessPayment", "SaleChanged", {"imageId": 77, "priceWei": 0, "enabled": False}, block=1)
    sale = make_log("AccessPayment", "SaleChanged", {"imageId": 77, "priceWei": 10**18, "enabled": True}, block=3)
    chain.logs.extend([older, sale, sale])
    chain.block_number = 3
    restarted = EventIndexer(config=config, scope=_scope(DEP_A), deployment_ctx=ctx)
    assert restarted.sync_once()["created"] == 1
    [event] = _all_notifications(clean_db, wallets.owner.address)
    assert event["event_name"] == "SaleChanged" and event["payload_json"]["args"]["priceWei"] == str(10**18)
    assert event["block_number"] == 3
    assert not _all_notifications(clean_db, wallets.buyer.address)
    assert not _all_notifications(clean_db, wallets.owner.address, DEP_B)
    assert indexer.sync_once()["created"] == 0


def _count_rows(db_url: str) -> int:
    with get_connection(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM notifications")
            return int(cur.fetchone()["n"])


def _checkpoint(db_url: str, name: str, deployment_id: str = DEP_A) -> int | None:
    with get_connection(db_url) as conn:
        row = get_chain_sync_state(
            conn, chain_id=LOCAL_CHAIN_ID, deployment_id=deployment_id, contract_address=ADDRS[name].lower()
        )
    return int(row["last_synced_block"]) if row else None


def _all_ten_event_logs(w: SimpleNamespace, block: int = 3) -> list[dict[str, Any]]:
    h32 = b"\xab" * 32
    logs = [
        make_log("ImageRegistry", "ImageStatusChanged", {"imageId": 7, "previousStatus": 1, "newStatus": 2, "actor": w.owner.address}, block=block, log_index=0),
        make_log("ImageRegistry", "Paused", {"account": w.admin.address}, block=block, log_index=1),
        make_log("ImageRegistry", "Unpaused", {"account": w.admin.address}, block=block, log_index=2),
        make_log("AccessPayment", "AccessPurchased", {"imageId": 7, "buyer": w.buyer.address, "owner": w.owner.address, "priceWei": HUGE_WEI}, block=block, log_index=3),
        make_log("AccessPayment", "AccessGranted", {"imageId": 7, "user": w.user.address}, block=block, log_index=4),
        make_log("AccessPayment", "AccessRevoked", {"imageId": 7, "user": w.user.address}, block=block, log_index=5),
        make_log("AccessPayment", "FundsWithdrawn", {"owner": w.owner.address, "amountWei": HUGE_WEI}, block=block, log_index=6),
        make_log("AccessPayment", "Paused", {"account": w.admin.address}, block=block, log_index=7),
        make_log("AccessPayment", "Unpaused", {"account": w.admin.address}, block=block, log_index=8),
        make_log("CacheAuditRegistry", "ModelVersionRegistered", {"modelVersion": h32}, block=block, log_index=9),
        make_log(
            "CacheAuditRegistry",
            "AuditPublished",
            {"auditId": 1, "imageId": 7, "modelVersion": h32, "inputDataHash": b"\x01" * 32, "reportHash": b"\x02" * 32, "predictedRequestsScaled": 1234, "shouldCache": True, "oracle": w.oracle.address},
            block=block,
            log_index=10,
        ),
        make_log("CacheAuditRegistry", "OracleReplaced", {"previousOracle": w.oracle.address, "newOracle": w.stranger.address, "admin": w.admin.address}, block=block, log_index=11),
        make_log("CacheAuditRegistry", "Paused", {"account": w.admin.address}, block=block, log_index=12),
        make_log("CacheAuditRegistry", "Unpaused", {"account": w.admin.address}, block=block, log_index=13),
    ]
    return logs


# ---------------------------------------------------------------------------
# Event Indexer
# ---------------------------------------------------------------------------


def test_indexer_decodes_all_events_resolves_recipients_and_serializes_uint256(clean_db: str, tmp_path: Path) -> None:
    w, chain, _ctx, config, indexer = _fixture_world(clean_db, tmp_path)
    chain.block_number = 5
    chain.logs = _all_ten_event_logs(w)
    # A log from a foreign contract address returned by a misbehaving node must be ignored.
    foreign = make_log("AccessPayment", "AccessGranted", {"imageId": 9, "user": w.stranger.address}, block=3, log_index=20)
    foreign["address"] = Web3.to_checksum_address("0x" + "11" * 20)
    chain.foreign_logs = [foreign]

    summary = indexer.sync_once()
    assert summary["status"] == "ok" and summary["head"] == 5

    # Purchase notifies buyer + owner; operator events go to activeOracle + manifest admin (DEFAULT_ADMIN_ROLE).
    operators = {w.oracle.address.lower(), w.admin.address.lower()}
    assert len(operators) == 2
    per_event: dict[str, set[str]] = {}
    with get_connection(clean_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT event_name, recipient_address, payload_json, image_id, audit_id FROM notifications")
            rows = cur.fetchall()
    for row in rows:
        per_event.setdefault(row["event_name"], set()).add(row["recipient_address"])

    assert set(per_event) == {
        "AccessPurchased", "AccessGranted", "AccessRevoked", "ImageStatusChanged", "FundsWithdrawn",
        "AuditPublished", "ModelVersionRegistered", "OracleReplaced", "Paused", "Unpaused",
    }
    assert per_event["AccessPurchased"] == {w.buyer.address.lower(), w.owner.address.lower()}
    assert per_event["AccessGranted"] == {w.user.address.lower()}
    assert per_event["AccessRevoked"] == {w.user.address.lower()}
    assert per_event["ImageStatusChanged"] == {w.owner.address.lower()}
    assert per_event["FundsWithdrawn"] == {w.owner.address.lower()}
    for event in ("AuditPublished", "ModelVersionRegistered", "OracleReplaced", "Paused", "Unpaused"):
        assert per_event[event] == operators
    assert w.stranger.address.lower() not in {r["recipient_address"] for r in rows}

    purchased = next(r for r in rows if r["event_name"] == "AccessPurchased")
    assert purchased["payload_json"]["args"]["priceWei"] == str(HUGE_WEI)
    assert purchased["image_id"] == 7
    status = next(r for r in rows if r["event_name"] == "ImageStatusChanged")
    assert status["payload_json"]["args"]["previousStatus"] == "Active"
    assert status["payload_json"]["args"]["newStatus"] == "Suspended"
    audit = next(r for r in rows if r["event_name"] == "AuditPublished")
    assert audit["audit_id"] == 1 and audit["payload_json"]["args"]["modelVersion"] == "0x" + "ab" * 32
    assert audit["payload_json"]["args"]["shouldCache"] is True
    # Allowlisted operator address is honoured as well.
    extra = Account.create().address.lower()
    cfg2 = dataclasses.replace(config, operator_addresses=frozenset({extra}), deployment_id=DEP_B)
    other = EventIndexer(config=cfg2, scope=_scope(DEP_B), deployment_ctx=indexer._ctx)
    other.sync_once()
    assert _all_notifications(clean_db, extra, DEP_B)


def test_indexer_notifies_added_admin_and_excludes_revoked_admin(clean_db: str, tmp_path: Path) -> None:
    w, chain, ctx, _config, indexer = _fixture_world(clean_db, tmp_path)
    registry = "CacheAuditRegistry"
    role = bytes(32)
    chain.block_number = 5
    chain.logs = [
        make_log(registry, "Paused", {"account": w.admin.address}, block=5),
    ]
    indexer.sync_once()
    assert [row["event_name"] for row in _all_notifications(clean_db, w.admin.address)] == ["Paused"]
    assert _all_notifications(clean_db, w.user.address) == []

    chain.block_number = 8
    ctx.cache_audit_registry.functions.admins = {w.user.address.lower()}
    chain.logs.extend([
        make_log(registry, "RoleGranted", {"role": role, "account": w.user.address, "sender": w.admin.address}, block=6),
        make_log(registry, "RoleRevoked", {"role": role, "account": w.admin.address, "sender": w.user.address}, block=7),
        make_log(registry, "Unpaused", {"account": w.user.address}, block=8),
    ])
    indexer.sync_once()
    assert [row["event_name"] for row in _all_notifications(clean_db, w.admin.address)] == ["Paused"]
    assert [row["event_name"] for row in _all_notifications(clean_db, w.user.address)] == ["Unpaused"]
    assert {row["event_name"] for row in _all_notifications(clean_db, w.oracle.address)} == {"Paused", "Unpaused"}


def test_rescan_is_duplicate_free_and_restart_resumes_from_checkpoint(clean_db: str, tmp_path: Path) -> None:
    w, chain, ctx, config, indexer = _fixture_world(clean_db, tmp_path)
    chain.block_number = 5
    chain.logs = _all_ten_event_logs(w)
    indexer.sync_once()
    first_count = _count_rows(clean_db)
    assert first_count > 0
    assert {_checkpoint(clean_db, n) for n in ADDRS} == {5}

    # Forced re-scan of the SAME blocks (checkpoint removed) creates no duplicates.
    with get_connection(clean_db) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM chain_sync_state")
    indexer.sync_once()
    assert _count_rows(clean_db) == first_count

    # "Restart": a brand-new indexer instance continues strictly AFTER the saved checkpoint.
    chain.calls.clear()
    chain.block_number = 9
    chain.logs.append(
        make_log("AccessPayment", "AccessGranted", {"imageId": 8, "user": w.stranger.address}, block=8, log_index=0)
    )
    restarted = EventIndexer(config=config, scope=_scope(), deployment_ctx=ctx)
    restarted.sync_once()
    assert chain.calls and all(frm == 6 for _addr, frm, _to in chain.calls)
    assert _count_rows(clean_db) == first_count + 1
    assert [r["event_name"] for r in _all_notifications(clean_db, w.stranger.address.lower())] == ["AccessGranted"]
    assert {_checkpoint(clean_db, n) for n in ADDRS} == {9}


def test_rpc_failure_never_advances_checkpoint_or_loses_events(clean_db: str, tmp_path: Path) -> None:
    w, chain, _ctx, _config, indexer = _fixture_world(clean_db, tmp_path)
    chain.block_number = 5
    chain.logs = _all_ten_event_logs(w)
    chain.fail_next_get_logs = 1
    with pytest.raises(ConnectionError):
        indexer.sync_once()
    assert _count_rows(clean_db) == 0
    assert all(_checkpoint(clean_db, n) is None for n in ADDRS)

    summary = indexer.sync_once()  # RPC recovered: nothing was skipped
    assert summary["status"] == "ok"
    assert _count_rows(clean_db) > 0
    assert {_checkpoint(clean_db, n) for n in ADDRS} == {5}
    assert _all_notifications(clean_db, w.buyer.address.lower())[0]["event_name"] == "AccessPurchased"


def test_db_failure_rolls_back_notifications_and_checkpoint_together(
    clean_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w, chain, _ctx, _config, indexer = _fixture_world(clean_db, tmp_path)
    chain.block_number = 5
    chain.logs = _all_ten_event_logs(w)
    real_upsert = indexer_module.upsert_chain_sync_state
    state = {"fail": True}

    def flaky_upsert(*args: Any, **kwargs: Any) -> Any:
        if state["fail"]:
            raise RuntimeError("simulated PostgreSQL failure while saving the checkpoint")
        return real_upsert(*args, **kwargs)

    monkeypatch.setattr(indexer_module, "upsert_chain_sync_state", flaky_upsert)
    with pytest.raises(RuntimeError):
        indexer.sync_once()
    # Notifications inserted just before the failing checkpoint write were rolled back as well.
    assert _count_rows(clean_db) == 0
    assert all(_checkpoint(clean_db, n) is None for n in ADDRS)

    state["fail"] = False
    indexer.sync_once()
    count = _count_rows(clean_db)
    assert count > 0 and {_checkpoint(clean_db, n) for n in ADDRS} == {5}
    indexer.sync_once()
    assert _count_rows(clean_db) == count


def test_scan_starts_at_deployment_block_in_bounded_ranges(clean_db: str, tmp_path: Path) -> None:
    w, chain, _ctx, _config, indexer = _fixture_world(clean_db, tmp_path, deployment_block=5000)
    head = 5000 + 2 * MAX_BLOCK_RANGE + 10
    chain.block_number = head
    chain.logs = [
        make_log("AccessPayment", "AccessGranted", {"imageId": 1, "user": w.user.address}, block=5001, log_index=0),
        make_log("AccessPayment", "AccessGranted", {"imageId": 2, "user": w.user.address}, block=head, log_index=0),
        make_log("AccessPayment", "AccessGranted", {"imageId": 3, "user": w.user.address}, block=4999, log_index=0),
    ]
    indexer.sync_once()
    assert min(frm for _a, frm, _t in chain.calls) == 5000  # never scans from genesis
    assert all(to - frm + 1 <= MAX_BLOCK_RANGE for _a, frm, to in chain.calls)
    assert len({(a, frm) for a, frm, _t in chain.calls}) == len(chain.calls)
    images = sorted(r["image_id"] for r in _all_notifications(clean_db, w.user.address))
    assert images == [1, 2]  # the log before the deployment block is never read
    assert {_checkpoint(clean_db, n) for n in ADDRS} == {head}


def test_deployments_are_isolated_in_notifications_and_checkpoints(clean_db: str, tmp_path: Path) -> None:
    w, chain, ctx, config, indexer_a = _fixture_world(clean_db, tmp_path, deployment_id=DEP_A)
    chain.block_number = 5
    chain.logs = _all_ten_event_logs(w)
    indexer_a.sync_once()

    # Same chainId and contract addresses after a "Hardhat reset" but a NEW deployment id.
    chain_b = FakeChain()
    chain_b.block_number = 2
    chain_b.logs = [make_log("AccessPayment", "AccessGranted", {"imageId": 1, "user": w.user.address}, block=1, log_index=0)]
    ctx_b = _make_ctx(chain_b, w.oracle.address, w.admin.address)
    cfg_b = dataclasses.replace(config, deployment_id=DEP_B)
    EventIndexer(config=cfg_b, scope=_scope(DEP_B), deployment_ctx=ctx_b).sync_once()

    assert len(_all_notifications(clean_db, w.user.address, DEP_A)) == 2  # grant + revoke
    assert len(_all_notifications(clean_db, w.user.address, DEP_B)) == 1
    assert {_checkpoint(clean_db, n, DEP_A) for n in ADDRS} == {5}
    assert {_checkpoint(clean_db, n, DEP_B) for n in ADDRS} == {2}


def test_concurrent_indexers_neither_lose_nor_duplicate_events(clean_db: str, tmp_path: Path) -> None:
    w, chain, ctx, config, first = _fixture_world(clean_db, tmp_path)
    chain.block_number = 5
    chain.logs = _all_ten_event_logs(w)
    chain.latency = 0.05
    second = EventIndexer(config=config, scope=_scope(), deployment_ctx=ctx)  # separate process-local lock
    barrier = threading.Barrier(4)
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def worker(idx: EventIndexer) -> None:
        try:
            barrier.wait(timeout=10)
            results.append(idx.sync_once())
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in (first, first, second, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors and len(results) == 4
    assert any(r["status"] == "ok" for r in results)

    chain.latency = 0.0
    first.sync_once()  # any cycle skipped as "busy" is completed here
    count = _count_rows(clean_db)
    with get_connection(clean_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n, count(DISTINCT (tx_hash, log_index, recipient_address)) AS d FROM notifications"
            )
            row = cur.fetchone()
    assert row["n"] == row["d"] == count
    assert {_checkpoint(clean_db, n) for n in ADDRS} == {5}


# ---------------------------------------------------------------------------
# Notifications API
# ---------------------------------------------------------------------------


def _sign_in(client: TestClient, account: Any) -> dict[str, str]:
    nonce = client.get("/api/auth/nonce", params={"address": account.address}).json()
    sig = account.sign_message(encode_defunct(text=nonce["message"])).signature.hex()
    sig = sig if sig.startswith("0x") else "0x" + sig
    resp = client.post("/api/auth/verify", json={"address": account.address, "signature": sig, "nonce": nonce["nonce"]})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _api_app(config: ApiConfig, ctx: Any, forecaster: Any, *, indexer: bool = False):
    return create_app(
        config,
        forecaster=forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
        enable_event_indexer=indexer,
    )


def test_notifications_api_own_scope_unread_pagination_and_mark_read(
    clean_db: str, tmp_path: Path, verified_forecaster
) -> None:
    w, chain, ctx, config, indexer = _fixture_world(clean_db, tmp_path)
    chain.block_number = 20
    chain.logs = [
        make_log("AccessPayment", "AccessPurchased", {"imageId": 7, "buyer": w.buyer.address, "owner": w.owner.address, "priceWei": HUGE_WEI}, block=2, log_index=0),
        *[
            make_log("AccessPayment", "AccessGranted", {"imageId": i, "user": w.buyer.address}, block=3 + i, log_index=0)
            for i in range(1, 5)
        ],
    ]
    indexer.sync_once()

    with TestClient(_api_app(config, ctx, verified_forecaster)) as client:
        owner_h = _sign_in(client, w.owner)
        buyer_h = _sign_in(client, w.buyer)

        owner_feed = client.get("/api/notifications", headers=owner_h).json()
        assert owner_feed["total_returned"] == 1 and owner_feed["unread_count"] == 1
        item = owner_feed["items"][0]
        assert item["event_name"] == "AccessPurchased" and item["payload"]["args"]["priceWei"] == str(HUGE_WEI)
        assert item["image_id"] == "7" and item["is_read"] is False
        assert item["tx_hash"].startswith("0x") and item["block_number"] == 2

        buyer_feed = client.get("/api/notifications", headers=buyer_h).json()
        assert buyer_feed["unread_count"] == 5  # purchase + 4 grants; owner items never leak
        assert {i["notification_id"] for i in buyer_feed["items"]}.isdisjoint({item["notification_id"]})

        # Pagination is bounded and stable; unread count is NOT limited to the page.
        page1 = client.get("/api/notifications", headers=buyer_h, params={"limit": 2, "offset": 0}).json()
        page2 = client.get("/api/notifications", headers=buyer_h, params={"limit": 2, "offset": 2}).json()
        page3 = client.get("/api/notifications", headers=buyer_h, params={"limit": 2, "offset": 4}).json()
        ids = [i["notification_id"] for p in (page1, page2, page3) for i in p["items"]]
        assert [len(p["items"]) for p in (page1, page2, page3)] == [2, 2, 1]
        assert len(set(ids)) == 5 and page1["unread_count"] == 5
        assert client.get("/api/notifications", headers=buyer_h, params={"limit": 0}).status_code == 422
        assert client.get("/api/notifications", headers=buyer_h, params={"limit": 201}).status_code == 422

        # Mark one as read: idempotent; foreign notification -> 404 (anti-IDOR) and stays unread.
        target = ids[0]
        first = client.post(f"/api/notifications/{target}/read", headers=buyer_h)
        again = client.post(f"/api/notifications/{target}/read", headers=buyer_h)
        assert first.status_code == again.status_code == 200 and again.json()["is_read"] is True
        assert client.get("/api/notifications", headers=buyer_h).json()["unread_count"] == 4
        foreign = client.post(f"/api/notifications/{item['notification_id']}/read", headers=buyer_h)
        assert foreign.status_code == 404 and foreign.json()["code"] == "notification_not_found"
        assert client.post("/api/notifications/999999/read", headers=buyer_h).status_code == 404
        assert client.get("/api/notifications", headers=owner_h).json()["unread_count"] == 1
        unread_only = client.get("/api/notifications", headers=buyer_h, params={"unread_only": True}).json()
        assert unread_only["total_returned"] == 4 and all(not i["is_read"] for i in unread_only["items"])

        # read-all affects only the caller and keeps history.
        done = client.post("/api/notifications/read-all", headers=buyer_h).json()
        assert done == {"marked_read": 4, "unread_count": 0}
        assert client.post("/api/notifications/read-all", headers=buyer_h).json()["marked_read"] == 0
        assert client.get("/api/notifications", headers=buyer_h).json()["total_returned"] == 5
        assert client.get("/api/notifications", headers=owner_h).json()["unread_count"] == 1

        raw = client.get("/api/notifications", headers=owner_h).text
        assert TEST_AUTH_SECRET not in raw and "postgresql://" not in raw and str(REPO_ROOT) not in raw


def test_notifications_api_requires_auth_and_is_deployment_scoped(
    clean_db: str, tmp_path: Path, verified_forecaster
) -> None:
    w, chain, ctx, config, _indexer = _fixture_world(clean_db, tmp_path, deployment_id=DEP_A)
    # The same wallet has a notification in ANOTHER deployment: it must be invisible and immutable here.
    chain.block_number = 3
    chain.logs = [make_log("AccessPayment", "AccessGranted", {"imageId": 1, "user": w.user.address}, block=1, log_index=0)]
    cfg_b = dataclasses.replace(config, deployment_id=DEP_B)
    EventIndexer(config=cfg_b, scope=_scope(DEP_B), deployment_ctx=ctx).sync_once()
    foreign_id = _all_notifications(clean_db, w.user.address, DEP_B)[0]["notification_id"]

    with TestClient(_api_app(config, ctx, verified_forecaster)) as client:
        for method, path in (
            ("get", "/api/notifications"),
            ("post", "/api/notifications/1/read"),
            ("post", "/api/notifications/read-all"),
        ):
            assert getattr(client, method)(path).status_code == 401
            bad = getattr(client, method)(path, headers={"Authorization": "Bearer not.a.token"})
            assert bad.status_code == 401
        headers = _sign_in(client, w.user)
        assert client.get("/api/notifications", headers=headers).json()["total_returned"] == 0
        assert client.post(f"/api/notifications/{foreign_id}/read", headers=headers).status_code == 404
        assert client.post("/api/notifications/read-all", headers=headers).json()["marked_read"] == 0
    assert _all_notifications(clean_db, w.user.address, DEP_B)[0]["is_read"] is False


def test_background_poller_indexes_automatically_and_stops_cleanly(
    clean_db: str, tmp_path: Path, verified_forecaster
) -> None:
    w, chain, ctx, config, _indexer = _fixture_world(clean_db, tmp_path)
    chain.block_number = 5
    chain.logs = [make_log("AccessPayment", "AccessGranted", {"imageId": 1, "user": w.user.address}, block=2, log_index=0)]

    with TestClient(_api_app(config, ctx, verified_forecaster, indexer=True)) as client:
        assert client.app.state.hybrid.event_indexer is not None
        headers = _sign_in(client, w.user)
        deadline = time.monotonic() + 15
        feed: dict[str, Any] = {}
        while time.monotonic() < deadline:
            feed = client.get("/api/notifications", headers=headers).json()
            if feed["total_returned"] == 1:
                break
            time.sleep(0.2)
        assert feed["total_returned"] == 1 and feed["items"][0]["event_name"] == "AccessGranted"

        # A transient RPC outage is survived and later events still arrive without manual calls.
        chain.fail_next_get_logs = 3
        chain.block_number = 8
        chain.logs.append(make_log("AccessPayment", "AccessRevoked", {"imageId": 1, "user": w.user.address}, block=7, log_index=0))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            feed = client.get("/api/notifications", headers=headers).json()
            if feed["total_returned"] == 2:
                break
            time.sleep(0.2)
        assert feed["total_returned"] == 2

    calls_at_shutdown = len(chain.calls)
    time.sleep(0.8)
    assert len(chain.calls) == calls_at_shutdown  # poller task fully stopped with the application


def test_openapi_lists_25_routes_with_bearer_notifications_and_bounded_config(
    clean_db: str, tmp_path: Path, verified_forecaster
) -> None:
    w, _chain, ctx, config, _indexer = _fixture_world(clean_db, tmp_path)
    with TestClient(_api_app(config, ctx, verified_forecaster)) as client:
        spec = client.get("/openapi.json").json()
    operations = [(m, p) for p, item in spec["paths"].items() for m in item if m in {"get", "post", "put", "delete"}]
    assert len(operations) == 25
    for method, path in (
        ("get", "/api/notifications"),
        ("post", "/api/notifications/{notification_id}/read"),
        ("post", "/api/notifications/read-all"),
    ):
        assert spec["paths"][path][method]["tags"] == ["Notifications"]
        assert "401" in spec["paths"][path][method]["responses"]

    env = {
        "DATABASE_URL": clean_db,
        "DEPLOYMENT_MANIFEST_PATH": str(config.deployment_manifest_path),
        "DEPLOYMENT_ID": DEP_A,
        "API_AUTH_SECRET": TEST_AUTH_SECRET,
        "API_NETWORK": "localhost",
    }
    assert ApiConfig.from_env({**env, "INDEXER_POLL_INTERVAL_SECONDS": "5"}, load_dotenv=False).indexer_poll_interval_seconds == 5.0
    assert ApiConfig.from_env({**env, "EVENT_INDEXER_ENABLED": "false"}, load_dotenv=False).event_indexer_enabled is False
    for bad in ("0", "61", "abc"):
        with pytest.raises(ApiConfigError, match="INDEXER_POLL_INTERVAL_SECONDS"):
            ApiConfig.from_env({**env, "INDEXER_POLL_INTERVAL_SECONDS": bad}, load_dotenv=False)
