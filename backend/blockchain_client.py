"""Minimal web3.py client for ImageRegistry, AccessPayment, and CacheAuditRegistry."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from web3 import Web3
from web3.contract import Contract
from web3.logs import DISCARD

LOCAL_CHAIN_ID = 31337
SEPOLIA_CHAIN_ID = 11155111
ALLOWED_NETWORKS = {
    "localhost": LOCAL_CHAIN_ID,
    "sepolia": SEPOLIA_CHAIN_ID,
}

# Publicly known Hardhat default accounts #0-#5 (forbidden on Sepolia).
HARDHAT_DEFAULT_ADDRESSES = frozenset(
    {
        "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266",
        "0x70997970c51812dc3a010c7d01b50e0d17dc79c8",
        "0x3c44cdddb6a900fa2b585dd299e03d12fa4293bc",
        "0x90f79bf6eb2c4f870365e785982e1f101e93b906",
        "0x15d34aaf54267db7d7c367839aaf71a00a2c6a65",
        "0x9965507d1a55bcc2695c58ba16fb37d819b0a4dc",
    }
)

# Role -> primary private key environment variable name for Sepolia signing.
ROLE_PRIVATE_KEY_ENV: dict[str, str] = {
    "deployer": "SEPOLIA_PRIVATE_KEY",
    "admin": "SEPOLIA_PRIVATE_KEY",
    "pauser": "PAUSER_PRIVATE_KEY",
    "owner": "OWNER_PRIVATE_KEY",
    "buyer": "BUYER_PRIVATE_KEY",
    "oracle": "ORACLE_PRIVATE_KEY",
}

DEFAULT_RECEIPT_TIMEOUT_SECONDS = 180
DEFAULT_PRIORITY_FEE_WEI = 1_000_000_000  # 1 gwei fallback if RPC omits max_priority_fee


class BlockchainError(RuntimeError):
    """Raised on RPC connectivity, deployment verification, signing, or transaction failures."""

    def __init__(self, message: str, error_name: str | None = None) -> None:
        super().__init__(message)
        self.error_name = error_name


@dataclass(frozen=True)
class DeploymentContext:
    """Connected Web3 provider and contract instances loaded from Hardhat deployment output."""

    w3: Web3
    chain_id: int
    image_registry: Contract
    access_payment: Contract
    cache_audit_registry: Contract
    accounts: dict[str, str]
    network_name: str = "localhost"
    explorer_base_url: str | None = None
    signer_keys: dict[str, str] = field(default_factory=dict, repr=False)


def load_env_file(env_path: Path) -> None:
    """Load KEY=VALUE pairs from a local .env file without overriding exported env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def get_manifest_path(repo_root: Path, network_name: str) -> Path:
    """Return the deployment manifest path for an allowed network (localhost or sepolia)."""
    normalized = network_name.strip().lower()
    if normalized == "localhost":
        return repo_root / "runtime" / "local-deployment.json"
    if normalized == "sepolia":
        return repo_root / "contracts" / "deployments" / "sepolia.json"
    raise BlockchainError(
        f"Unsupported network '{network_name}'. Allowed networks: localhost, sepolia."
    )


def resolve_rpc_url(
    config: Mapping[str, Any],
    rpc_url: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve RPC URL from explicit override, manifest rpcUrl, or manifest rpcUrlEnv."""
    if rpc_url:
        return rpc_url.strip()
    env_source = os.environ if env is None else env
    if config.get("rpcUrl"):
        return str(config["rpcUrl"]).strip()
    rpc_env_name = config.get("rpcUrlEnv")
    if rpc_env_name:
        env_val = env_source.get(str(rpc_env_name), "").strip()
        if env_val:
            return env_val
        raise BlockchainError(
            f"Missing RPC URL: set environment variable {rpc_env_name} in local .env or shell."
        )
    raise BlockchainError("Deployment manifest contains neither rpcUrl nor rpcUrlEnv")


def resolve_signer_keys(
    accounts: Mapping[str, str],
    chain_id: int,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load private keys from env vars, validate derived addresses, and block Hardhat keys on Sepolia.

    Never includes raw private keys in error messages or logs.
    """
    env_source = os.environ if env is None else env
    signer_keys: dict[str, str] = {}
    helper_w3 = Web3()

    for role, env_name in ROLE_PRIVATE_KEY_ENV.items():
        raw_key = env_source.get(env_name, "").strip()
        if not raw_key:
            continue
        try:
            derived_address = Web3.to_checksum_address(
                helper_w3.eth.account.from_key(raw_key).address
            )
        except Exception as exc:
            raise BlockchainError(
                f"Invalid private key format in environment variable {env_name}"
            ) from exc

        if chain_id == SEPOLIA_CHAIN_ID and derived_address.lower() in HARDHAT_DEFAULT_ADDRESSES:
            raise BlockchainError(
                f"Refusing well-known Hardhat default key from {env_name} on Sepolia (chainId={SEPOLIA_CHAIN_ID})"
            )

        expected = accounts.get(role)
        if expected is not None and expected.lower() != derived_address.lower():
            # SEPOLIA_PRIVATE_KEY is shared for deployer/admin; only fail when a role explicitly
            # configured with its own env var (or deployer itself) mismatches the manifest.
            if role != "admin" or env_name != "SEPOLIA_PRIVATE_KEY":
                raise BlockchainError(
                    f"Address derived from {env_name} ({derived_address}) does not match "
                    f"manifest account '{role}' ({expected})"
                )

        signer_keys[derived_address.lower()] = raw_key

    return signer_keys


def _load_abi(repo_root: Path, artifact_rel_path: str) -> list[dict[str, Any]]:
    artifact_path = (repo_root / artifact_rel_path).resolve()
    if not artifact_path.is_file():
        raise BlockchainError(f"Hardhat artifact not found: {artifact_path}")
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    return artifact["abi"]


def load_deployment(
    deployment_path: Path,
    repo_root: Path,
    rpc_url: str | None = None,
    timeout: float = 10.0,
    signer_keys: Mapping[str, str] | None = None,
    load_env_signers: bool | None = None,
) -> DeploymentContext:
    """Connect to Ethereum RPC, verify chainId and bytecode, and load contracts from artifacts."""
    if not deployment_path.is_file():
        raise BlockchainError(f"Deployment config not found: {deployment_path}")
    config = json.loads(deployment_path.read_text(encoding="utf-8"))

    expected_chain_id = int(config["chainId"])
    if expected_chain_id not in ALLOWED_NETWORKS.values():
        raise BlockchainError(
            f"Unsupported chainId={expected_chain_id} in deployment manifest. "
            f"Allowed: {LOCAL_CHAIN_ID} (localhost), {SEPOLIA_CHAIN_ID} (sepolia)."
        )

    target_rpc = resolve_rpc_url(config, rpc_url=rpc_url)
    w3 = Web3(Web3.HTTPProvider(target_rpc, request_kwargs={"timeout": timeout}))
    if not w3.is_connected():
        raise BlockchainError("Unable to connect to Ethereum RPC endpoint")

    actual_chain_id = int(w3.eth.chain_id)
    if actual_chain_id != expected_chain_id:
        raise BlockchainError(
            f"Chain ID mismatch: expected {expected_chain_id}, connected to {actual_chain_id}"
        )

    contracts: dict[str, Contract] = {}
    for name in ("ImageRegistry", "AccessPayment", "CacheAuditRegistry"):
        entry = config["contracts"][name]
        address = Web3.to_checksum_address(entry["address"])
        code = w3.eth.get_code(address)
        if not code:
            raise BlockchainError(f"No bytecode deployed for {name} at {address}")
        abi = _load_abi(repo_root, entry["artifact"])
        contracts[name] = w3.eth.contract(address=address, abi=abi)

    accounts = {
        role: Web3.to_checksum_address(addr)
        for role, addr in config.get("accounts", {}).items()
    }

    network_name = str(
        config.get("network") or ("sepolia" if actual_chain_id == SEPOLIA_CHAIN_ID else "localhost")
    )
    explorer_base_url = config.get("explorerBaseUrl")
    if explorer_base_url is not None:
        explorer_base_url = str(explorer_base_url).rstrip("/")

    should_load_env = (
        actual_chain_id == SEPOLIA_CHAIN_ID if load_env_signers is None else load_env_signers
    )
    resolved_keys: dict[str, str] = {}
    if should_load_env:
        resolved_keys.update(resolve_signer_keys(accounts, actual_chain_id))
    if signer_keys:
        for addr, pk in signer_keys.items():
            resolved_keys[addr.lower()] = pk

    return DeploymentContext(
        w3=w3,
        chain_id=actual_chain_id,
        image_registry=contracts["ImageRegistry"],
        access_payment=contracts["AccessPayment"],
        cache_audit_registry=contracts["CacheAuditRegistry"],
        accounts=accounts,
        network_name=network_name,
        explorer_base_url=explorer_base_url,
        signer_keys=resolved_keys,
    )


def explorer_tx_url(ctx: DeploymentContext, tx_hash: str) -> str | None:
    """Return an Etherscan transaction URL when explorer_base_url is configured."""
    if not ctx.explorer_base_url:
        return None
    normalized = tx_hash if tx_hash.startswith("0x") else f"0x{tx_hash}"
    return f"{ctx.explorer_base_url}/tx/{normalized}"


def explorer_address_url(ctx: DeploymentContext, address: str) -> str | None:
    """Return an Etherscan address URL when explorer_base_url is configured."""
    if not ctx.explorer_base_url:
        return None
    return f"{ctx.explorer_base_url}/address/{Web3.to_checksum_address(address)}"


def _format_tx_hash(receipt: Mapping[str, Any]) -> str:
    raw = receipt["transactionHash"]
    hex_str = raw.hex() if hasattr(raw, "hex") else str(raw)
    return "0x" + hex_str.removeprefix("0x")


def _decode_custom_error_name(abi: list[dict[str, Any]] | None, exc: Exception) -> str | None:
    """Identify the Solidity custom error name from a web3.py revert exception and ABI."""
    if not abi:
        return None
    parts = [str(exc)]
    raw_data = getattr(exc, "data", None)
    if raw_data is not None:
        parts.append(str(raw_data))
    combined = " ".join(parts)
    combined_lower = combined.lower()

    for item in abi:
        if item.get("type") != "error":
            continue
        name = str(item.get("name", ""))
        if not name:
            continue
        if f"'{name}(" in combined or f'"{name}(' in combined or f"{name}(" in combined:
            return name
        input_types = ",".join(str(inp["type"]) for inp in item.get("inputs", []))
        selector = "0x" + Web3.keccak(text=f"{name}({input_types})")[:4].hex()
        if selector in combined_lower:
            return name
    return None


def _compute_eip1559_fees(w3: Web3) -> tuple[int, int]:
    """Compute (maxPriorityFeePerGas, maxFeePerGas) from latest block baseFeePerGas."""
    latest_block = w3.eth.get_block("latest")
    base_fee = int(latest_block.get("baseFeePerGas", 0))
    try:
        priority_fee = int(w3.eth.max_priority_fee)
    except Exception:
        priority_fee = DEFAULT_PRIORITY_FEE_WEI
    if priority_fee <= 0:
        priority_fee = DEFAULT_PRIORITY_FEE_WEI
    max_fee = max(base_fee * 2 + priority_fee, priority_fee)
    return priority_fee, max_fee


def _send_and_confirm(
    w3: Web3,
    tx_func: Any,
    sender: str,
    value_wei: int = 0,
    abi: list[dict[str, Any]] | None = None,
    *,
    private_key: str | None = None,
    chain_id: int | None = None,
    receipt_timeout: int = DEFAULT_RECEIPT_TIMEOUT_SECONDS,
) -> Any:
    """Submit a transaction (local EIP-1559 signing when key is set, else unlocked local account).

    Never retries blindly after broadcast and always enforces receipt.status == 1.
    """
    checksum_sender = Web3.to_checksum_address(sender)
    target_chain_id = chain_id if chain_id is not None else int(w3.eth.chain_id)

    if private_key is not None:
        try:
            derived = Web3.to_checksum_address(w3.eth.account.from_key(private_key).address)
        except Exception as exc:
            raise BlockchainError(
                f"Invalid private key supplied for sender {checksum_sender}"
            ) from exc
        if derived.lower() != checksum_sender.lower():
            raise BlockchainError(
                f"Signer key mismatch: derived {derived}, expected sender {checksum_sender}"
            )
        if target_chain_id == SEPOLIA_CHAIN_ID and derived.lower() in HARDHAT_DEFAULT_ADDRESSES:
            raise BlockchainError("Refusing to sign Sepolia transaction with Hardhat default key")
    elif target_chain_id == SEPOLIA_CHAIN_ID:
        raise BlockchainError(
            f"Local private key is required to sign transactions for {checksum_sender} on Sepolia"
        )

    try:
        if private_key is not None:
            nonce = w3.eth.get_transaction_count(checksum_sender, "pending")
            estimated_gas = int(
                tx_func.estimate_gas({"from": checksum_sender, "value": value_wei})
            )
            gas_limit = (estimated_gas * 12) // 10 + 10_000
            priority_fee, max_fee = _compute_eip1559_fees(w3)
            tx = tx_func.build_transaction(
                {
                    "from": checksum_sender,
                    "value": value_wei,
                    "nonce": nonce,
                    "gas": gas_limit,
                    "maxPriorityFeePerGas": priority_fee,
                    "maxFeePerGas": max_fee,
                    "chainId": target_chain_id,
                    "type": 2,
                }
            )
            signed = w3.eth.account.sign_transaction(tx, private_key=private_key)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        else:
            tx_hash = tx_func.transact({"from": checksum_sender, "value": value_wei})
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=receipt_timeout)
    except BlockchainError:
        raise
    except Exception as exc:
        error_name = _decode_custom_error_name(abi, exc)
        suffix = f" [custom error: {error_name}]" if error_name else ""
        raise BlockchainError(
            f"Transaction execution failed{suffix}: {exc}", error_name=error_name
        ) from exc

    if int(receipt["status"]) != 1:
        raise BlockchainError(f"Transaction reverted with status={receipt['status']}")

    # On public load-balanced testnets (Sepolia), wait for two subsequent blocks so
    # immediately following read calls and estimate_gas do not hit a lagging RPC replica.
    if target_chain_id == SEPOLIA_CHAIN_ID:
        target_block = int(receipt["blockNumber"]) + 2
        deadline_ts = time.monotonic() + 45.0
        while time.monotonic() < deadline_ts:
            try:
                if int(w3.eth.block_number) >= target_block:
                    break
            except Exception:
                pass
            time.sleep(2.0)
    return receipt


def _call_read(ctx: DeploymentContext, call_fn: Any) -> Any:
    """Execute a read-only eth_call with short retry on Sepolia for load-balanced RPC lag."""
    attempts = 4 if ctx.chain_id == SEPOLIA_CHAIN_ID else 1
    last_exc: Exception | None = None
    for idx in range(attempts):
        try:
            return call_fn.call()
        except Exception as exc:
            last_exc = exc
            if idx + 1 < attempts:
                time.sleep(2.0)
    assert last_exc is not None
    raise last_exc


def _send_ctx(
    ctx: DeploymentContext,
    tx_func: Any,
    sender: str,
    value_wei: int = 0,
    abi: list[dict[str, Any]] | None = None,
) -> Any:
    checksum_sender = Web3.to_checksum_address(sender)
    private_key = ctx.signer_keys.get(checksum_sender.lower())
    return _send_and_confirm(
        ctx.w3,
        tx_func,
        sender=checksum_sender,
        value_wei=value_wei,
        abi=abi,
        private_key=private_key,
        chain_id=ctx.chain_id,
    )


def get_tx_gas_used(ctx: DeploymentContext, tx_hash: str) -> int:
    """Return gasUsed from a confirmed transaction receipt."""
    try:
        receipt = ctx.w3.eth.get_transaction_receipt(tx_hash)
        return int(receipt["gasUsed"])
    except Exception as exc:
        raise BlockchainError(f"Failed to read transaction receipt {tx_hash}: {exc}") from exc


def register_image_on_chain(
    ctx: DeploymentContext,
    owner: str,
    cid: str,
    original_hash: bytes,
) -> tuple[int, str]:
    """Call ImageRegistry.registerImage, confirm status == 1, and extract imageId from event."""
    if len(original_hash) != 32:
        raise ValueError("original_hash must be 32 bytes")

    receipt = _send_ctx(
        ctx,
        ctx.image_registry.functions.registerImage(cid, original_hash),
        sender=owner,
        abi=ctx.image_registry.abi,
    )
    events = ctx.image_registry.events.ImageRegistered().process_receipt(receipt, errors=DISCARD)
    if not events:
        raise BlockchainError("ImageRegistered event missing from confirmed receipt")
    image_id = int(events[0]["args"]["imageId"])
    return image_id, _format_tx_hash(receipt)


def get_image_record(ctx: DeploymentContext, image_id: int) -> dict[str, Any]:
    """Read stored metadata from ImageRegistry.getImage(imageId)."""
    try:
        owner, registered_at, status, original_hash, cid = _call_read(
            ctx, ctx.image_registry.functions.getImage(image_id)
        )
    except Exception as exc:
        raise BlockchainError(f"Failed to read image {image_id}: {exc}") from exc
    return {
        "image_id": image_id,
        "owner": Web3.to_checksum_address(owner),
        "registered_at": int(registered_at),
        "status": int(status),
        "original_hash": bytes(original_hash),
        "cid": str(cid),
    }


def check_access(ctx: DeploymentContext, image_id: int, user: str) -> bool:
    """Query AccessPayment.hasAccess(imageId, user); fails closed on RPC error."""
    try:
        return bool(
            _call_read(
                ctx,
                ctx.access_payment.functions.hasAccess(image_id, Web3.to_checksum_address(user)),
            )
        )
    except Exception as exc:
        raise BlockchainError(f"Unable to verify access for user {user}: {exc}") from exc


def get_sale_terms(ctx: DeploymentContext, image_id: int) -> tuple[int, bool]:
    """Read (priceWei, enabled) from AccessPayment.getSale(imageId)."""
    try:
        price_wei, enabled = _call_read(ctx, ctx.access_payment.functions.getSale(image_id))
        return int(price_wei), bool(enabled)
    except Exception as exc:
        raise BlockchainError(f"Failed to read sale terms for image {image_id}: {exc}") from exc


def set_sale(
    ctx: DeploymentContext, owner: str, image_id: int, price_wei: int, enabled: bool
) -> str:
    receipt = _send_ctx(
        ctx,
        ctx.access_payment.functions.setSale(image_id, price_wei, enabled),
        sender=owner,
        abi=ctx.access_payment.abi,
    )
    return _format_tx_hash(receipt)


def buy_access(
    ctx: DeploymentContext, buyer: str, image_id: int, price_wei: int, deadline: int
) -> str:
    receipt = _send_ctx(
        ctx,
        ctx.access_payment.functions.buyAccess(image_id, deadline),
        sender=buyer,
        value_wei=price_wei,
        abi=ctx.access_payment.abi,
    )
    return _format_tx_hash(receipt)


def revoke_access(ctx: DeploymentContext, owner: str, image_id: int, user: str) -> str:
    receipt = _send_ctx(
        ctx,
        ctx.access_payment.functions.revokeAccess(image_id, Web3.to_checksum_address(user)),
        sender=owner,
        abi=ctx.access_payment.abi,
    )
    return _format_tx_hash(receipt)


def get_payment_balance(ctx: DeploymentContext, account: str) -> int:
    """Read withdrawable balance in wei from AccessPayment.balanceOf(account)."""
    try:
        return int(
            _call_read(
                ctx, ctx.access_payment.functions.balanceOf(Web3.to_checksum_address(account))
            )
        )
    except Exception as exc:
        raise BlockchainError(f"Failed to read balance for {account}: {exc}") from exc


def withdraw_funds(ctx: DeploymentContext, owner: str, amount_wei: int) -> str:
    """Call AccessPayment.withdraw(amountWei), confirm status == 1, and return txHash."""
    receipt = _send_ctx(
        ctx,
        ctx.access_payment.functions.withdraw(amount_wei),
        sender=owner,
        abi=ctx.access_payment.abi,
    )
    return _format_tx_hash(receipt)


def suspend_image(ctx: DeploymentContext, owner: str, image_id: int) -> str:
    receipt = _send_ctx(
        ctx,
        ctx.image_registry.functions.suspendImage(image_id),
        sender=owner,
        abi=ctx.image_registry.abi,
    )
    return _format_tx_hash(receipt)


def activate_image(ctx: DeploymentContext, owner: str, image_id: int) -> str:
    receipt = _send_ctx(
        ctx,
        ctx.image_registry.functions.activateImage(image_id),
        sender=owner,
        abi=ctx.image_registry.abi,
    )
    return _format_tx_hash(receipt)


def set_contract_paused(
    ctx: DeploymentContext, contract: Contract, pauser: str, paused: bool
) -> str:
    fn = contract.functions.pause() if paused else contract.functions.unpause()
    receipt = _send_ctx(ctx, fn, sender=pauser, abi=contract.abi)
    return _format_tx_hash(receipt)


def image_exists(ctx: DeploymentContext, image_id: int) -> bool:
    """Check whether imageId is registered in ImageRegistry."""
    try:
        return bool(_call_read(ctx, ctx.image_registry.functions.exists(image_id)))
    except Exception as exc:
        raise BlockchainError(f"Failed to check existence of image {image_id}: {exc}") from exc


def get_active_oracle(ctx: DeploymentContext) -> str:
    """Return the sole active oracle address from CacheAuditRegistry."""
    try:
        return Web3.to_checksum_address(
            _call_read(ctx, ctx.cache_audit_registry.functions.activeOracle())
        )
    except Exception as exc:
        raise BlockchainError(f"Failed to read activeOracle: {exc}") from exc


def has_oracle_role(ctx: DeploymentContext, account: str) -> bool:
    """Check whether account holds ORACLE_ROLE in CacheAuditRegistry."""
    try:
        oracle_role = _call_read(ctx, ctx.cache_audit_registry.functions.ORACLE_ROLE())
        return bool(
            _call_read(
                ctx,
                ctx.cache_audit_registry.functions.hasRole(
                    oracle_role, Web3.to_checksum_address(account)
                ),
            )
        )
    except Exception as exc:
        raise BlockchainError(f"Failed to check ORACLE_ROLE for {account}: {exc}") from exc


def publish_audit_on_chain(
    ctx: DeploymentContext,
    oracle_sender: str,
    audit_input: dict[str, Any],
) -> tuple[int, str]:
    """Call CacheAuditRegistry.publishAudit, require status == 1, and extract auditId."""
    payload = (
        int(audit_input["imageId"]),
        bytes(audit_input["modelVersion"]),
        bytes(audit_input["inputDataHash"]),
        bytes(audit_input["reportHash"]),
        int(audit_input["periodStart"]),
        int(audit_input["periodEnd"]),
        int(audit_input["predictedRequestsScaled"]),
        bool(audit_input["shouldCache"]),
        str(audit_input["reportURI"]),
    )
    receipt = _send_ctx(
        ctx,
        ctx.cache_audit_registry.functions.publishAudit(payload),
        sender=oracle_sender,
        abi=ctx.cache_audit_registry.abi,
    )
    events = ctx.cache_audit_registry.events.AuditPublished().process_receipt(
        receipt, errors=DISCARD
    )
    if not events:
        raise BlockchainError("AuditPublished event missing from confirmed receipt")
    audit_id = int(events[0]["args"]["auditId"])
    return audit_id, _format_tx_hash(receipt)


def get_audit_record(ctx: DeploymentContext, audit_id: int) -> dict[str, Any]:
    """Read all 11 fields of AuditRecord from CacheAuditRegistry.getAudit(auditId)."""
    try:
        (
            image_id,
            model_version,
            input_data_hash,
            report_hash,
            period_start,
            period_end,
            predicted_requests_scaled,
            should_cache,
            oracle,
            published_at,
            report_uri,
        ) = _call_read(ctx, ctx.cache_audit_registry.functions.getAudit(audit_id))
    except Exception as exc:
        raise BlockchainError(f"Failed to read audit record {audit_id}: {exc}") from exc
    return {
        "audit_id": audit_id,
        "image_id": int(image_id),
        "model_version": bytes(model_version),
        "input_data_hash": bytes(input_data_hash),
        "report_hash": bytes(report_hash),
        "period_start": int(period_start),
        "period_end": int(period_end),
        "predicted_requests_scaled": int(predicted_requests_scaled),
        "should_cache": bool(should_cache),
        "oracle": Web3.to_checksum_address(oracle),
        "published_at": int(published_at),
        "report_uri": str(report_uri),
    }


def replace_oracle_on_chain(ctx: DeploymentContext, admin_sender: str, new_oracle: str) -> str:
    """Atomically replace the active oracle in CacheAuditRegistry via DEFAULT_ADMIN_ROLE."""
    receipt = _send_ctx(
        ctx,
        ctx.cache_audit_registry.functions.replaceOracle(Web3.to_checksum_address(new_oracle)),
        sender=admin_sender,
        abi=ctx.cache_audit_registry.abi,
    )
    return _format_tx_hash(receipt)
