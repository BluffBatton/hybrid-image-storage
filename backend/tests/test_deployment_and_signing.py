"""Unit and live-local tests for network manifests, Sepolia safety guards, and EIP-1559 signing."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from web3 import Web3

from backend import blockchain_client as chain
from backend.blockchain_client import (
    SEPOLIA_CHAIN_ID,
    BlockchainError,
    _send_and_confirm,
    explorer_address_url,
    explorer_tx_url,
    get_image_record,
    get_manifest_path,
    load_deployment,
    load_env_file,
    register_image_on_chain,
    resolve_rpc_url,
    resolve_signer_keys,
)
from backend.crypto_storage import sha256_bytes
from scripts.seed_demo import check_seed_guard

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
LOCAL_DEPLOYMENT_PATH = REPO_ROOT / "runtime" / "local-deployment.json"

# Publicly known Hardhat default private key #0 (strictly for testing Sepolia rejection).
HARDHAT_ACCOUNT_0_KEY = (
    "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
)


def test_get_manifest_path_allowed_and_rejected(tmp_path: Path) -> None:
    assert get_manifest_path(tmp_path, "localhost") == tmp_path / "runtime" / "local-deployment.json"
    assert (
        get_manifest_path(tmp_path, "sepolia")
        == tmp_path / "contracts" / "deployments" / "sepolia.json"
    )
    with pytest.raises(BlockchainError, match="Unsupported network"):
        get_manifest_path(tmp_path, "mainnet")


def test_load_env_file_respects_existing_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "TEST_LAB2_A=from_file\n"
        'TEST_LAB2_B="quoted value"\n'
        "TEST_LAB2_EXPORTED=should_not_override\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TEST_LAB2_A", raising=False)
    monkeypatch.delenv("TEST_LAB2_B", raising=False)
    monkeypatch.setenv("TEST_LAB2_EXPORTED", "already_set")

    load_env_file(env_file)

    assert os.environ["TEST_LAB2_A"] == "from_file"
    assert os.environ["TEST_LAB2_B"] == "quoted value"
    assert os.environ["TEST_LAB2_EXPORTED"] == "already_set"


def test_resolve_rpc_url_supports_env_indirection_without_secret_in_manifest() -> None:
    sepolia_manifest = {"rpcUrlEnv": "SEPOLIA_RPC_URL"}
    resolved = resolve_rpc_url(
        sepolia_manifest,
        env={"SEPOLIA_RPC_URL": "https://sepolia.example.invalid/v2/demo"},
    )
    assert resolved == "https://sepolia.example.invalid/v2/demo"

    with pytest.raises(BlockchainError, match="SEPOLIA_RPC_URL"):
        resolve_rpc_url(sepolia_manifest, env={})


def test_resolve_signer_keys_blocks_hardhat_default_key_on_sepolia() -> None:
    with pytest.raises(BlockchainError, match="Hardhat default key") as exc_info:
        resolve_signer_keys(
            accounts={},
            chain_id=SEPOLIA_CHAIN_ID,
            env={"SEPOLIA_PRIVATE_KEY": HARDHAT_ACCOUNT_0_KEY},
        )
    assert HARDHAT_ACCOUNT_0_KEY not in str(exc_info.value)


def test_resolve_signer_keys_rejects_mismatch_without_leaking_key() -> None:
    w3 = Web3()
    acct_a = w3.eth.account.create()
    acct_b = w3.eth.account.create()
    raw_key = acct_a.key.hex()

    with pytest.raises(BlockchainError, match="does not match manifest account 'oracle'") as exc_info:
        resolve_signer_keys(
            accounts={"oracle": acct_b.address},
            chain_id=SEPOLIA_CHAIN_ID,
            env={"ORACLE_PRIVATE_KEY": raw_key},
        )
    assert raw_key not in str(exc_info.value)


def test_sepolia_unsigned_transaction_fails_closed() -> None:
    dummy_addr = Web3().eth.account.create().address
    with pytest.raises(BlockchainError, match="Local private key is required"):
        _send_and_confirm(
            Web3(),
            tx_func=None,
            sender=dummy_addr,
            private_key=None,
            chain_id=SEPOLIA_CHAIN_ID,
        )


def test_explorer_urls_and_seed_duplicate_guard(tmp_path: Path) -> None:
    class _DummyCtx:
        explorer_base_url = "https://sepolia.etherscan.io"

    tx_url = explorer_tx_url(_DummyCtx(), "0xabc123")  # type: ignore[arg-type]
    assert tx_url == "https://sepolia.etherscan.io/tx/0xabc123"
    addr = Web3().eth.account.create().address
    assert explorer_address_url(_DummyCtx(), addr) == f"https://sepolia.etherscan.io/address/{addr}"

    seed_path = tmp_path / "seed-sepolia.json"
    seed_path.write_text(
        json.dumps(
            {
                "chainId": SEPOLIA_CHAIN_ID,
                "contracts": {"ImageRegistry": addr},
                "images": [{"imageId": 1}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Seed data already exists"):
        check_seed_guard(seed_path, addr, SEPOLIA_CHAIN_ID, force=False)

    # Allowed when --force is set or against a new ImageRegistry deployment.
    check_seed_guard(seed_path, addr, SEPOLIA_CHAIN_ID, force=True)
    other_addr = Web3().eth.account.create().address
    check_seed_guard(seed_path, other_addr, SEPOLIA_CHAIN_ID, force=False)


def test_live_local_eip1559_signed_transaction() -> None:
    """Verify real local EIP-1559 signing via send_raw_transaction on local Hardhat node."""
    if not LOCAL_DEPLOYMENT_PATH.is_file():
        pytest.skip("Local deployment manifest missing")
    try:
        ctx = load_deployment(LOCAL_DEPLOYMENT_PATH, REPO_ROOT)
    except BlockchainError as exc:
        pytest.skip(f"Local Hardhat node unavailable: {exc}")

    # Generate an ephemeral random test wallet (neither Hardhat default nor real Sepolia key).
    ephemeral = ctx.w3.eth.account.create()
    deployer = ctx.accounts["deployer"]
    fund_tx = ctx.w3.eth.send_transaction(
        {
            "from": deployer,
            "to": ephemeral.address,
            "value": ctx.w3.to_wei("0.05", "ether"),
        }
    )
    fund_receipt = ctx.w3.eth.wait_for_transaction_receipt(fund_tx)
    assert int(fund_receipt["status"]) == 1

    signed_ctx = replace(ctx, signer_keys={ephemeral.address.lower(): ephemeral.key.hex()})
    original_hash = sha256_bytes(b"eip1559-signed-test-payload")
    cid = "bafybeieip1559signedlocaltxverificationdemo0000000000000001"

    image_id, tx_hash = register_image_on_chain(
        signed_ctx,
        owner=ephemeral.address,
        cid=cid,
        original_hash=original_hash,
    )

    tx_data: Any = ctx.w3.eth.get_transaction(tx_hash)
    assert int(tx_data["type"]) == 2
    assert Web3.to_checksum_address(tx_data["from"]) == ephemeral.address

    record = get_image_record(ctx, image_id)
    assert record["owner"] == ephemeral.address
    assert record["cid"] == cid
    assert record["original_hash"] == original_hash


@pytest.mark.parametrize("failure", [TimeoutError("lost reply"), {"status": 0}])
def test_no_second_broadcast_on_uncertain_or_reverted_receipt(failure: Any) -> None:
    w3, fn = Mock(), Mock()
    sender = "0x" + "ab" * 20
    wait = w3.eth.wait_for_transaction_receipt
    wait.side_effect = [failure]
    with pytest.raises(BlockchainError, match="lost reply|status=0"):
        _send_and_confirm(w3, fn, sender, value_wei=17, chain_id=31337, receipt_timeout=8)
    fn.transact.assert_called_once_with({"from": Web3.to_checksum_address(sender), "value": 17})
    wait.assert_called_once_with(fn.transact.return_value, timeout=8)


def test_bound_contract_custom_error_and_full_width_id() -> None:
    abi = [
        {"type": "function", "name": "suspendImage", "inputs": [{"type": "uint256", "name": "id"}],
         "outputs": [], "stateMutability": "nonpayable"},
        {"type": "error", "name": "ImageNotFound", "inputs": [{"type": "uint256", "name": "id"}]},
    ]
    ctx = Mock(chain_id=31337, signer_keys={})
    ctx.image_registry.abi = abi
    fn = Web3().eth.contract(abi=abi).functions.suspendImage(2**256 - 1)
    ctx.image_registry.functions.suspendImage.return_value = fn
    error = ValueError("execution reverted")
    error.data = "0x" + Web3.keccak(text="ImageNotFound(uint256)")[:4].hex().upper()
    fn.transact = Mock(side_effect=error)
    with pytest.raises(BlockchainError) as caught:
        chain.suspend_image(ctx, "0x" + "ab" * 20, 2**256 - 1)
    assert caught.value.error_name == "ImageNotFound" and caught.value.__cause__ is error
    fn.transact.assert_called_once()


@pytest.mark.parametrize("network, attempts", [(31337, 1), (SEPOLIA_CHAIN_ID, 4)])
def test_read_retry_preserves_last_error(monkeypatch, network: int, attempts: int) -> None:
    sleep = Mock()
    monkeypatch.setattr(chain.time, "sleep", sleep)
    ctx = Mock(chain_id=network)
    fn = ctx.access_payment.functions.getSale.return_value
    errors = [TimeoutError(str(i)) for i in range(attempts)]
    fn.call.side_effect = errors
    with pytest.raises(BlockchainError) as caught:
        chain.get_sale_terms(ctx, 2**256 - 1)
    assert caught.value.__cause__ is errors[-1]
    assert fn.call.call_count == attempts and sleep.call_count == attempts - 1
    assert all(args == (2.0,) for args, _ in sleep.call_args_list)
