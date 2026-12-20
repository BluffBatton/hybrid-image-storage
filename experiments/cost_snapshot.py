"""Read-only Ethereum and OP Mainnet pricing snapshots from local transaction fixtures."""
import argparse
import csv
import json
from decimal import Decimal
from pathlib import Path
from statistics import median_low

from eth_abi import encode
import httpx
import rlp
from web3 import Web3

from .common import local_chain, read_samples, utc

NETWORKS = (("Ethereum Mainnet", 1, "https://ethereum-rpc.publicnode.com"),
            ("OP Mainnet", 10, "https://mainnet.optimism.io"))
SPOT = "https://api.coinbase.com/v2/prices/ETH-EUR/spot"
ORACLE = "0x420000000000000000000000000000000000000F"
OPERATIONS = ("registerImage", "setSale", "grantAccess", "buyAccess", "withdraw", "publishAudit", "revokeAccess")
RPC_READS = {"eth_chainId", "eth_getBlockByNumber", "eth_feeHistory", "eth_call"}


def rpc(client, url, method, params):
    if method not in RPC_READS:
        raise ValueError("This tool only issues read-only RPC calls")
    reply = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    reply.raise_for_status()
    payload = reply.json()
    if "error" in payload:
        raise RuntimeError(f"{method} returned an RPC error")
    return payload["result"]


def op_fee(client, url, block, signature, abi_type, value):
    selector = Web3.keccak(text=signature)[:4]
    data = Web3.to_hex(selector + encode([abi_type], [value]))
    return int(rpc(client, url, "eth_call", [{"to": ORACLE, "data": data}, block]), 16)


def fixture_transactions(paths):
    expanded = list(paths)
    for path in paths:
        link = path / "quote-supplement.json"
        if link.is_file():
            name = json.loads(link.read_text(encoding="utf-8"))["run_id"]
            if not isinstance(name, str) or not name.startswith("e15-fixture-") or Path(name).name != name or "\\" in name:
                raise ValueError("Invalid sibling quote fixture")
            expanded.append(path.with_name(name))
    chain = local_chain()
    samples = [row for path in expanded for row in read_samples(path)
               if row["status"] == "ok" and row.get("operation") in OPERATIONS and row.get("tx_hash")]
    selected = {row["operation"]: row["tx_hash"] for row in samples}
    if set(selected) != set(OPERATIONS):
        raise ValueError("Supply successful fixtures for all seven on-chain operations")
    fixtures = {}
    for operation, tx_hash in selected.items():
        tx = chain.w3.eth.get_transaction(tx_hash)
        receipt = chain.w3.eth.get_transaction_receipt(tx_hash)
        if int(tx["type"]) != 2 or receipt.status != 1 or int(tx["chainId"]) != 31337:
            raise RuntimeError("The quote needs a verified successful local EIP-1559 fixture")
        unsigned_op = b"\x02" + rlp.encode([
            10, tx["nonce"], tx["maxPriorityFeePerGas"], tx["maxFeePerGas"], tx["gas"],
            bytes.fromhex(tx["to"][2:]), tx["value"], bytes(tx["input"]), [],
        ])
        if tx.get("accessList"):
            raise ValueError("Support is limited to the Lab 4 fixtures without access lists")
        fixtures[operation] = (tx_hash, receipt.gasUsed, unsigned_op)
    return fixtures


def capture(paths, output):
    if output.exists():
        raise FileExistsError("Keep the existing source snapshot")
    fixtures = fixture_transactions(paths)
    quotes = []
    with httpx.Client(timeout=12, trust_env=False) as client:
        spot = client.get(SPOT)
        spot.raise_for_status()
        value = spot.json()["data"]
        if value["currency"] != "EUR" or not Decimal(value["amount"]).is_finite() or Decimal(value["amount"]) <= 0:
            raise RuntimeError("The public price response is invalid")
        at = utc()
        for name, chain_id, url in NETWORKS:
            if int(rpc(client, url, "eth_chainId", []), 16) != chain_id:
                raise RuntimeError("Public pricing endpoint chain ID mismatch")
            head = rpc(client, url, "eth_getBlockByNumber", ["latest", False])
            block = head["number"]
            base_fee = int(head["baseFeePerGas"], 16)
            history = rpc(client, url, "eth_feeHistory", ["0x5", block, [50]])
            priority = median_low([int(reward[0], 16) for reward in history["reward"]])
            for operation, entry in (*fixtures.items(), ("download", ("", 0, b""))):
                tx_hash, gas, unsigned = entry
                l1_data = operator = 0
                if name == "OP Mainnet" and gas:
                    l1_data = op_fee(client, url, block, "getL1Fee(bytes)", "bytes", unsigned)
                    operator = op_fee(client, url, block, "getOperatorFee(uint256)", "uint256", gas)
                quotes.append(dict(chain=name, utc=at, block=int(block, 16), block_hash=head["hash"],
                                   operation=operation, gas_used=gas, gas_source="local_hardhat_fixture",
                                   local_tx_hash=tx_hash, base_fee_wei=base_fee, priority_fee_wei=priority,
                                   l1_data_fee_wei=l1_data, operator_fee_wei=operator,
                                   eth_eur=value["amount"], source_url=url, rate_source_url=SPOT))
    with output.open("x", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(quotes[0]))
        writer.writeheader()
        writer.writerows(quotes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("local_evidence", type=Path, nargs="+")
    args = parser.parse_args()
    capture(args.local_evidence, args.output)
