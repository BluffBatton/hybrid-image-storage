"""Local transaction timings and receipt-gas sweeps."""
import json
from time import perf_counter_ns

from hexbytes import HexBytes
from web3 import Web3

from .common import DEPLOYMENT, ROOT, local_chain, utc

PRICE_WEI = 10**12
POLL_SECONDS = 0.05


def submit(chain, run, experiment, name, call, sender, value=0, **extra):
    submitted_utc = utc()
    start = perf_counter_ns()
    try:
        tx_hash = call.transact({"from": sender, "value": value, "gas": 10_000_000})
        acknowledged = perf_counter_ns()
        receipt = chain.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=20, poll_latency=POLL_SECONDS)
    except Exception as error:
        run.add(experiment, operation=name, submit_utc=submitted_utc, elapsed_ms=(perf_counter_ns()-start)/1e6,
                status="error", error_kind=type(error).__name__, **extra)
        raise
    end = perf_counter_ns()
    run.add(experiment, operation=name, submit_utc=submitted_utc, receipt_utc=utc(),
            submit_to_rpc_ack_ms=(acknowledged-start)/1e6, ack_to_receipt_ms=(end-acknowledged)/1e6,
            elapsed_ms=(end-start)/1e6, tx_hash=Web3.to_hex(tx_hash), block=receipt.blockNumber,
            block_hash=Web3.to_hex(receipt.blockHash), gas_used=receipt.gasUsed, confirmations_observed=1,
            poll_interval_ms=POLL_SECONDS*1000, receipt_status=receipt.status,
            status="ok" if receipt.status == 1 else "error",
            error_kind="" if receipt.status == 1 else "transaction_reverted", **extra)
    if receipt.status != 1:
        raise RuntimeError("Unexpected reverted transaction")
    return receipt


def register(chain, run, experiment, cid, digest, **fields):
    receipt = submit(chain, run, experiment, "registerImage", chain.image_registry.functions.registerImage(cid, digest),
                     chain.accounts["owner"], **fields)
    return int(chain.image_registry.events.ImageRegistered().process_receipt(receipt)[0]["args"]["imageId"]), receipt


def latency(run, args):
    chain = local_chain()
    owner, buyer = (chain.accounts[role] for role in ("owner", "buyer"))
    access = chain.access_payment.functions
    rounds = 2 if args.series == "pilot" else 35
    sale_images = []
    for _ in range(rounds):
        next_id = chain.image_registry.functions.totalImages().call() + 1
        image, _ = register(chain, run, "E01", "synthetic-chain-sample",
                            Web3.keccak(text=f"E01/sale/{next_id}"), phase="setup")
        submit(chain, run, "E01", "setSale", access.setSale(image, PRICE_WEI, True), owner, phase="setup")
        sale_images.append(image)
    recipient = chain.w3.eth.accounts[6]
    for sale_image in sale_images:
        next_id = chain.image_registry.functions.totalImages().call() + 1
        image, _ = register(chain, run, "E01", "synthetic-chain-sample",
                            Web3.keccak(text=f"E01/sample/{next_id}"), phase="sample")
        submit(chain, run, "E01", "grantAccess", access.grantAccess(image, recipient), owner, phase="sample")
        deadline = chain.w3.eth.get_block("latest").timestamp + 3600
        submit(chain, run, "E01", "buyAccess", access.buyAccess(sale_image, deadline), buyer, PRICE_WEI, phase="sample")

def _new_contract(chain, name):
    manifest = json.loads(DEPLOYMENT.read_text(encoding="utf-8"))
    artifact = json.loads((ROOT / manifest["contracts"][name]["artifact"]).read_text(encoding="utf-8"))
    instance = chain.w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
    sender = chain.accounts["deployer"]
    roles = [chain.accounts["admin"], chain.accounts["pauser"]]
    if name == "CacheAuditRegistry":
        roles.append(chain.accounts["oracle"])
    tx = instance.constructor(*roles).transact({"from": sender})
    receipt = chain.w3.eth.wait_for_transaction_receipt(tx, timeout=20, poll_latency=POLL_SECONDS)
    if not receipt.status or not receipt.contractAddress:
        raise RuntimeError("Gas fixture deployment failed")
    return chain.w3.eth.contract(address=receipt.contractAddress, abi=artifact["abi"])


def gas(run, args):
    chain = local_chain()
    owner, oracle = (chain.accounts[role] for role in ("owner", "oracle"))
    now = chain.w3.eth.get_block("latest").timestamp
    model_version = Web3.keccak(text="fixed Lab 4 E03 model version")
    for name in ("ImageRegistry", "CacheAuditRegistry"):
        is_registry = name == "ImageRegistry"
        fixed_length = 59 if is_registry else 66
        lengths = [31, 33] if args.series == "pilot" else list(dict.fromkeys(
            [16, 31, 32, 33, fixed_length, 96, 128] + ([] if is_registry else [256])))
        counts = [1, 3] if args.series == "pilot" else [1, 10, 100, 1000]
        for axis, targets in (("input_bytes", lengths), ("existing_records", counts)):
            contract = _new_contract(chain, name)
            sender = owner if is_registry else oracle
            total = 0
            for point in targets:
                preexisting = 1 if axis == "input_bytes" else point
                if axis == "input_bytes" and total > 1:
                    contract = _new_contract(chain, name)
                    total = 0
                length = point if axis == "input_bytes" else fixed_length

                def operation(sequence, byte_length):
                    text = "x" * byte_length
                    digest = Web3.keccak(text=f"E03/{sequence}")
                    if is_registry:
                        return contract.functions.registerImage(text, digest)
                    return contract.functions.publishAudit((1, model_version, digest, digest, now, now+86400, 100, False, text))

                while total < preexisting:
                    tx = operation(total + 1, fixed_length).transact({"from": sender})
                    receipt = chain.w3.eth.wait_for_transaction_receipt(tx, timeout=20, poll_latency=POLL_SECONDS)
                    if receipt.status != 1:
                        raise RuntimeError("Gas fixture preparation failed")
                    total += 1
                call = operation(total + 1, length)
                submit(chain, run, "E03", "registerImage" if is_registry else "publishAudit", call, sender,
                       axis=axis, contract=name, input_bytes=length, preexisting_records=total,
                       calldata_bytes=len(HexBytes(call._encode_transaction_data())), first_version=False)
                total += 1
