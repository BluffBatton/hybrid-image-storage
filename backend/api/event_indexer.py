"""Minimal read-only Event Indexer for OPT-5 contract-event notifications (LAB3-09D).

Design (docs/lab3/specification.md §8, OPT-5):
- Reads logs of the three existing contracts through web3.py ``eth_getLogs`` in bounded block
  ranges, decodes them strictly by the real Solidity ABI and stores one notification per recipient
  in the existing ``notifications`` table. It never signs or sends transactions.
- Contract addresses, ABI and scan boundaries come ONLY from the validated deployment scope and
  manifest (never from an HTTP request). Scanning starts at the manifest deployment block, not genesis.
- Notifications of one block range and the ``chain_sync_state`` checkpoint are written in ONE SQL
  transaction: the checkpoint can never move past events whose notifications were not stored. An RPC
  error aborts before any write. Re-scanning is safe thanks to the UNIQUE constraint of ``notifications``.
- Concurrent cycles are serialized by a process-local lock plus a PostgreSQL session advisory lock.
- Recipients (resolved at indexing time with the CURRENT roles):
  AccessPurchased -> buyer + owner; AccessGranted / AccessRevoked -> user; ImageStatusChanged -> actor
  (only the image owner can change status); FundsWithdrawn -> owner; AuditPublished,
  ModelVersionRegistered, OracleReplaced, Paused, Unpaused -> operators = OPERATOR_ADDRESSES allowlist
  + CacheAuditRegistry.activeOracle() + all accounts holding DEFAULT_ADMIN_ROLE on-chain.
- Limitation: reorg safety is only a confirmation depth on public chains (none on local Hardhat).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import anyio
from web3 import Web3
from web3._utils.events import event_abi_to_log_topic

from backend.api.auth import DEFAULT_ADMIN_ROLE_BYTES32
from backend.api.config import ApiConfig
from backend.blockchain_client import LOCAL_CHAIN_ID
from backend.db import (
    get_chain_sync_state,
    get_connection,
    insert_notification,
    upsert_chain_sync_state,
)

LOGGER = logging.getLogger("hybrid_storage.api.indexer")

MAX_BLOCK_RANGE = 2000
MAX_CHUNKS_PER_CYCLE = 50
PUBLIC_CHAIN_CONFIRMATIONS = 12
_IMAGE_STATUS_NAMES = {0: "Unregistered", 1: "Active", 2: "Suspended"}


class EventIndexerError(RuntimeError):
    """Raised when the indexer configuration or manifest is unusable."""


@dataclass(frozen=True)
class _Source:
    attr: str
    contract_name: str
    events: tuple[str, ...]


SOURCES: tuple[_Source, ...] = (
    _Source("image_registry", "ImageRegistry", ("ImageStatusChanged", "Paused", "Unpaused")),
    _Source(
        "access_payment",
        "AccessPayment",
        ("AccessPurchased", "AccessGranted", "AccessRevoked", "FundsWithdrawn", "SaleChanged", "Paused", "Unpaused"),
    ),
    _Source(
        "cache_audit_registry",
        "CacheAuditRegistry",
        ("AuditPublished", "ModelVersionRegistered", "OracleReplaced", "Paused", "Unpaused"),
    ),
)
OPERATOR_EVENTS = frozenset(
    {"AuditPublished", "ModelVersionRegistered", "OracleReplaced", "Paused", "Unpaused"}
)


def _json_value(value: Any) -> Any:
    """Convert decoded ABI values to JSON-safe values (uint -> decimal string, bytes -> 0x hex)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if hasattr(value, "hex") and callable(value.hex):
        return "0x" + value.hex().removeprefix("0x")
    return str(value)


def serialize_event_args(event_name: str, args: dict[str, Any]) -> dict[str, Any]:
    out = {key: _json_value(val) for key, val in args.items()}
    if event_name == "ImageStatusChanged":
        for key in ("previousStatus", "newStatus"):
            out[key] = _IMAGE_STATUS_NAMES.get(int(args[key]), str(args[key]))
    return out


def resolve_recipients(
    event_name: str,
    args: dict[str, Any],
    operators_fn: Callable[[], set[str]],
) -> list[str]:
    """Return unique lowercase recipient addresses for one decoded event."""
    if event_name == "AccessPurchased":
        found = {args["buyer"], args["owner"]}
    elif event_name in {"AccessGranted", "AccessRevoked"}:
        found = {args["user"]}
    elif event_name == "ImageStatusChanged":
        found = {args["actor"]}
    elif event_name == "FundsWithdrawn":
        found = {args["owner"]}
    elif event_name in OPERATOR_EVENTS:
        return sorted(operators_fn())
    else:
        return []
    return sorted({str(addr).lower() for addr in found})


class EventIndexer:
    """Bounded, restart-safe, read-only contract event indexer for one deployment scope."""

    def __init__(self, *, config: ApiConfig, scope: Any, deployment_ctx: Any) -> None:
        self._config = config
        self._scope = scope
        self._ctx = deployment_ctx
        self._lock = threading.Lock()
        self._deployment_blocks = self._read_deployment_blocks()
        self._next_admin_block = self._deployment_blocks["CacheAuditRegistry"]
        admin = deployment_ctx.accounts.get("admin")
        self._admin_candidates = {Web3.to_checksum_address(admin)} if admin else set()
        self._topics: dict[str, dict[str, str]] = {}
        for source in SOURCES:
            contract = getattr(deployment_ctx, source.attr)
            self._topics[source.contract_name] = {
                "0x" + event_abi_to_log_topic(contract.events[name].abi).hex(): name
                for name in source.events
            }
        digest = hashlib.sha256(f"{scope.chain_id}|{scope.deployment_id}".encode()).digest()
        self._advisory_key = int.from_bytes(digest[:8], "big", signed=True)

    def _read_deployment_blocks(self) -> dict[str, int]:
        try:
            manifest = json.loads(self._config.deployment_manifest_path.read_text(encoding="utf-8"))
            contracts = manifest["contracts"]
        except Exception as exc:
            raise EventIndexerError("Deployment manifest is unreadable for the Event Indexer") from exc
        blocks: dict[str, int] = {}
        for source in SOURCES:
            raw = contracts.get(source.contract_name, {}).get("blockNumber")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                blocks[source.contract_name] = raw
            elif int(self._scope.chain_id) == LOCAL_CHAIN_ID:
                blocks[source.contract_name] = 0
            else:
                raise EventIndexerError(f"Manifest lacks a deployment block for {source.contract_name}")
        return blocks

    def _confirmations(self) -> int:
        return 0 if int(self._scope.chain_id) == LOCAL_CHAIN_ID else PUBLIC_CHAIN_CONFIRMATIONS

    def _operators(self, safe_head: int) -> set[str]:
        registry = self._ctx.cache_audit_registry
        granted = registry.events.RoleGranted()
        topic = "0x" + event_abi_to_log_topic(granted.abi).hex()
        role = "0x" + DEFAULT_ADMIN_ROLE_BYTES32.hex()
        for _ in range(MAX_CHUNKS_PER_CYCLE):
            if self._next_admin_block > safe_head:
                break
            end = min(self._next_admin_block + MAX_BLOCK_RANGE - 1, safe_head)
            logs = self._ctx.w3.eth.get_logs(
                {
                    "fromBlock": self._next_admin_block,
                    "toBlock": end,
                    "address": registry.address,
                    "topics": [[topic], role],
                }
            )
            for log in logs:
                if str(log["address"]).lower() != registry.address.lower() or log.get("removed"):
                    continue
                args = granted.process_log(log)["args"]
                if args["role"] == DEFAULT_ADMIN_ROLE_BYTES32:
                    self._admin_candidates.add(Web3.to_checksum_address(args["account"]))
            self._next_admin_block = end + 1
        if self._next_admin_block <= safe_head:
            raise EventIndexerError("Administrator scan will resume next cycle")
        operators = set(self._config.operator_addresses)
        operators.add(str(registry.functions.activeOracle().call(block_identifier=safe_head)).lower())
        operators.update(
            admin.lower()
            for admin in self._admin_candidates
            if registry.functions.hasRole(DEFAULT_ADMIN_ROLE_BYTES32, admin).call(block_identifier=safe_head)
        )
        return operators

    def _collect_rows(
        self, source: _Source, from_block: int, to_block: int, operators: Callable[[], set[str]]
    ) -> list[dict[str, Any]]:
        """Fetch + decode logs of one contract for [from_block, to_block] (read-only RPC; may raise)."""
        contract = getattr(self._ctx, source.attr)
        topics = self._topics[source.contract_name]
        raw_logs = self._ctx.w3.eth.get_logs(
            {
                "fromBlock": from_block,
                "toBlock": to_block,
                "address": contract.address,
                "topics": [list(topics)],
            }
        )
        valid: list[Any] = []
        for log in raw_logs:
            if str(log["address"]).lower() != contract.address.lower() or log.get("removed"):
                continue
            if "0x" + bytes(log["topics"][0]).hex() not in topics:
                continue
            valid.append(log)
        valid.sort(key=lambda lg: (int(lg["blockNumber"]), int(lg["transactionIndex"]), int(lg["logIndex"])))

        rows: list[dict[str, Any]] = []
        sale_owners: dict[int, str] = {}
        for log in valid:
            event_name = topics["0x" + bytes(log["topics"][0]).hex()]
            decoded = contract.events[event_name]().process_log(log)
            args = dict(decoded["args"])
            payload = {"args": serialize_event_args(event_name, args)}
            image_raw = args.get("imageId")
            audit_raw = args.get("auditId")
            if event_name == "SaleChanged":
                image_id = int(args["imageId"])
                if image_id not in sale_owners:
                    # Ownership is fixed at registration in the deployed ImageRegistry.
                    owner = self._ctx.image_registry.functions.ownerOf(image_id).call()
                    sale_owners[image_id] = Web3.to_checksum_address(owner).lower()
                recipients = [sale_owners[image_id]]
            else:
                recipients = resolve_recipients(event_name, args, operators)
            for recipient in recipients:
                rows.append(
                    {
                        "recipient_address": recipient,
                        "event_name": event_name,
                        "contract_name": source.contract_name,
                        "contract_address": contract.address.lower(),
                        "tx_hash": "0x" + bytes(log["transactionHash"]).hex(),
                        "block_number": int(log["blockNumber"]),
                        "log_index": int(log["logIndex"]),
                        "payload": payload,
                        "image_id": int(image_raw) if image_raw is not None else None,
                        "audit_id": int(audit_raw) if audit_raw is not None else None,
                    }
                )
        return rows

    def _persist_chunk(self, conn: Any, source: _Source, rows: list[dict[str, Any]], to_block: int) -> int:
        """Store notifications and advance the checkpoint in ONE transaction (all-or-nothing)."""
        contract_address = getattr(self._ctx, source.attr).address.lower()
        created = 0
        try:
            for row in rows:
                result = insert_notification(
                    conn,
                    chain_id=self._scope.chain_id,
                    deployment_id=self._scope.deployment_id,
                    **row,
                )
                created += 1 if result["created"] else 0
            upsert_chain_sync_state(
                conn,
                chain_id=self._scope.chain_id,
                deployment_id=self._scope.deployment_id,
                contract_address=contract_address,
                last_synced_block=to_block,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return created

    def sync_once(self) -> dict[str, Any]:
        """Run one bounded indexing cycle. Raises on RPC/DB failure without advancing checkpoints."""
        if not self._lock.acquire(blocking=False):
            return {"status": "busy", "created": 0}
        try:
            return self._sync_locked()
        finally:
            self._lock.release()

    def _sync_locked(self) -> dict[str, Any]:
        head = int(self._ctx.w3.eth.block_number)
        safe_head = head - self._confirmations()
        summary: dict[str, Any] = {"status": "ok", "head": head, "created": 0, "checkpoints": {}}
        operators_cache: set[str] | None = None

        def operators() -> set[str]:
            nonlocal operators_cache
            if operators_cache is None:
                operators_cache = self._operators(safe_head)
            return operators_cache

        with get_connection(self._config.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s) AS locked", (self._advisory_key,))
                locked = bool(cur.fetchone()["locked"])
            conn.commit()
            if not locked:
                return {"status": "busy", "created": 0}
            try:
                for source in SOURCES:
                    contract_address = getattr(self._ctx, source.attr).address.lower()
                    state = get_chain_sync_state(
                        conn,
                        chain_id=self._scope.chain_id,
                        deployment_id=self._scope.deployment_id,
                        contract_address=contract_address,
                    )
                    conn.commit()
                    start = (
                        int(state["last_synced_block"]) + 1
                        if state is not None
                        else self._deployment_blocks[source.contract_name]
                    )
                    chunks = 0
                    while start <= safe_head and chunks < MAX_CHUNKS_PER_CYCLE:
                        end = min(start + MAX_BLOCK_RANGE - 1, safe_head)
                        rows = self._collect_rows(source, start, end, operators)
                        summary["created"] += self._persist_chunk(conn, source, rows, end)
                        start = end + 1
                        chunks += 1
                    summary["checkpoints"][source.contract_name] = start - 1
            finally:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (self._advisory_key,))
                    conn.commit()
                except Exception:
                    conn.rollback()
        return summary


async def run_indexer_loop(indexer: EventIndexer, interval_seconds: float, stop: asyncio.Event) -> None:
    """Poll until ``stop`` is set; blocking RPC/SQL runs in a worker thread, errors never kill the loop."""
    while not stop.is_set():
        try:
            await anyio.to_thread.run_sync(indexer.sync_once)
        except Exception as exc:
            LOGGER.warning("Event indexer cycle failed (will retry): %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass
