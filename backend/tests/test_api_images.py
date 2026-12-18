"""Comprehensive automated tests for LAB3-09B: Images, Upload (prepare/confirm), Download, Integrity.

Uses:
- Real isolated PostgreSQL 18 test database (TEST_DATABASE_URL / image_storage_test).
- Real Pillow JPEG/PNG/WebP generation and validation (bounded reads, pixel caps, MIME checks).
- Real AES-256-GCM encryption/decryption, SHA-256 verification, and single-process RAMCache.
- Real FastAPI TestClient over real routes, middleware (CORS expose_headers), and Bearer JWT auth.
"""

from __future__ import annotations

import io
import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from PIL import Image
from web3 import Web3
from web3.exceptions import TransactionNotFound

import backend.api.images as images_mod
from backend.api import (
    ApiConfig,
    ImageApiError,
    confirm_upload_service,
    create_app,
    create_session_token,
    get_scoped_cold_dir,
    get_scoped_keys_dir,
    get_staging_keys_dir,
    reconcile_expired_pending_uploads,
)
from backend.blockchain_client import BlockchainError, LOCAL_CHAIN_ID, load_env_file
from backend.crypto_storage import sha256_bytes
from backend.db import (
    assert_test_database_url,
    get_connection,
    get_pending_upload,
    init_test_schema,
    truncate_test_tables,
)
from backend.ipfs_client import IpfsError
from ml.config import REPO_ROOT
from oracle.preparation import load_verified_oracle_forecaster

TEST_AUTH_SECRET = "TestSecret_LAB3_09B_HighEntropy_9876543210_ZyXwVu"
REG_IMG_ADDR = "0x5fbdb2315678afecb367f032d93f642f64180aa3"
REG_ACCESS_ADDR = "0xe7f1725e7734ce288f8367e1bb143e90bb3f0512"
REG_AUDIT_ADDR = "0x9fe46736679d2d9a65f0992f2272de9f3c7fa6e0"
FAKE_OTHER_CONTRACT = "0x1111111111111111111111111111111111111111"
DEP_MAIN = "localhost-lab309b-main"
DEP_OTHER = "localhost-lab309b-other"


# ---------------------------------------------------------------------------
# Helpers: real Pillow images & deterministic in-memory IPFS + EVM harness
# ---------------------------------------------------------------------------


def _make_pillow_image_bytes(fmt: str, *, width: int = 16, height: int = 16, color: tuple[int, int, int] = (30, 120, 210)) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


class _InMemoryIpfs:
    """Deterministic local IPFS store that preserves real encrypted bytes without needing a daemon in unit tests."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.fail_add = False
        self.fail_cat = False
        self.fail_pin_ls = False
        self.cat_calls = 0

    def add_and_pin(self, encrypted_bytes: bytes, **_kw: Any) -> str:
        if self.fail_add:
            raise IpfsError("Simulated IPFS add failure")
        digest = sha256_bytes(encrypted_bytes).hex()
        cid = f"bafkrei{digest[:52]}"
        self.store[cid] = bytes(encrypted_bytes)
        return cid

    def cat(self, cid: str, **_kw: Any) -> bytes:
        self.cat_calls += 1
        if self.fail_cat:
            raise IpfsError("Simulated IPFS cat outage")
        if cid not in self.store:
            raise IpfsError(f"CID {cid} not found")
        return self.store[cid]

    def is_pinned(self, cid: str, **_kw: Any) -> bool:
        if self.fail_pin_ls:
            raise IpfsError("Simulated IPFS pin/ls outage")
        return cid in self.store


class _FakeCall:
    def __init__(self, fn):
        self._fn = fn

    def call(self) -> Any:
        return self._fn()


class _FakeImageRegisteredEvent:
    def __init__(self, state: _FakeChainState) -> None:
        self._state = state

    def process_log(self, log: dict[str, Any]) -> dict[str, Any]:
        if log.get("_event_name") != "ImageRegistered":
            raise ValueError("Not ImageRegistered log")
        return {
            "address": log["address"],
            "args": dict(log["args"]),
            "transactionHash": log["transactionHash"],
        }

    def get_logs(self, *, from_block: int = 0, to_block: Any = "latest", argument_filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if self._state.fail_rpc:
            raise RuntimeError("Simulated RPC get_logs failure")
        filters = argument_filters or {}
        want_owner = str(filters.get("owner", "")).lower() if filters.get("owner") else None
        want_hash = bytes(filters["originalHash"]) if filters.get("originalHash") is not None else None
        results = []
        for ev in self._state.emitted_events:
            if ev["address"].lower() != self._state.image_registry_address.lower():
                continue
            args = ev["args"]
            if want_owner and str(args["owner"]).lower() != want_owner:
                continue
            if want_hash is not None and bytes(args["originalHash"]) != want_hash:
                continue
            results.append(ev)
        return results


class _FakeChainState:
    """In-memory EVM harness mirroring ImageRegistry + AccessPayment + CacheAuditRegistry exact semantics."""

    def __init__(self, *, chain_id: int = LOCAL_CHAIN_ID, image_registry_address: str = REG_IMG_ADDR) -> None:
        self.chain_id = chain_id
        self.image_registry_address = Web3.to_checksum_address(image_registry_address)
        self.fail_rpc = False
        self.next_image_id = 1
        self.images: dict[int, dict[str, Any]] = {}
        self.sales: dict[int, tuple[int, bool]] = {}
        self.grants: set[tuple[int, str]] = set()
        self.txs: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.emitted_events: list[dict[str, Any]] = []
        self.active_oracle = Web3.to_checksum_address(Account.create().address)

    def register_tx(
        self,
        *,
        sender: str,
        cid: str,
        original_hash_bytes: bytes,
        to_address: str | None = None,
        receipt_status: int = 1,
        event_contract_address: str | None = None,
        event_owner: str | None = None,
        event_cid: str | None = None,
        event_hash_bytes: bytes | None = None,
        record_status: int = 1,
        emit_event: bool = True,
        store_onchain_record: bool = True,
    ) -> tuple[int, str]:
        tx_hash = "0x" + secrets.token_hex(32)
        target_to = Web3.to_checksum_address(to_address or self.image_registry_address)
        sender_cs = Web3.to_checksum_address(sender)
        ev_addr = Web3.to_checksum_address(event_contract_address or target_to)
        image_id = self.next_image_id
        self.next_image_id += 1
        now_ts = int(datetime.now(timezone.utc).timestamp())

        logs: list[dict[str, Any]] = []
        if receipt_status == 1 and emit_event:
            ev = {
                "_event_name": "ImageRegistered",
                "address": ev_addr,
                "transactionHash": bytes.fromhex(tx_hash.removeprefix("0x")),
                "args": {
                    "imageId": image_id,
                    "owner": Web3.to_checksum_address(event_owner or sender_cs),
                    "originalHash": event_hash_bytes if event_hash_bytes is not None else original_hash_bytes,
                    "cid": event_cid if event_cid is not None else cid,
                },
            }
            logs.append(ev)
            self.emitted_events.append(ev)

        if receipt_status == 1 and store_onchain_record:
            self.images[image_id] = {
                "owner": Web3.to_checksum_address(event_owner or sender_cs),
                "registered_at": now_ts,
                "status": record_status,
                "original_hash": event_hash_bytes if event_hash_bytes is not None else original_hash_bytes,
                "cid": event_cid if event_cid is not None else cid,
            }
            self.sales.setdefault(image_id, (0, False))

        self.txs[tx_hash] = {"from": sender_cs, "to": target_to, "hash": tx_hash}
        self.receipts[tx_hash] = {
            "transactionHash": bytes.fromhex(tx_hash.removeprefix("0x")),
            "status": receipt_status,
            "from": sender_cs,
            "to": target_to,
            "logs": logs,
        }
        return image_id, tx_hash

    def has_access(self, image_id: int, user: str) -> bool:
        if self.fail_rpc:
            raise RuntimeError("Simulated RPC outage on hasAccess")
        rec = self.images.get(image_id)
        if rec is None or rec["status"] != 1:
            return False
        u = user.lower()
        if rec["owner"].lower() == u:
            return True
        return (image_id, u) in self.grants


class _FakeEth:
    def __init__(self, state: _FakeChainState) -> None:
        self._state = state

    @property
    def chain_id(self) -> int:
        if self._state.fail_rpc:
            raise RuntimeError("Simulated RPC outage on chain_id")
        return self._state.chain_id

    @property
    def block_number(self) -> int:
        if self._state.fail_rpc:
            raise RuntimeError("Simulated RPC outage")
        return 10

    def get_code(self, _addr: str) -> bytes:
        return b"\x60\x80"

    def get_transaction_receipt(self, tx_hash: str) -> dict[str, Any]:
        if self._state.fail_rpc:
            raise RuntimeError("Simulated RPC outage on get_transaction_receipt")
        norm = tx_hash.lower()
        if norm not in self._state.receipts:
            raise TransactionNotFound(f"Tx {norm} not found")
        return self._state.receipts[norm]

    def get_transaction(self, tx_hash: str) -> dict[str, Any]:
        if self._state.fail_rpc:
            raise RuntimeError("Simulated RPC outage on get_transaction")
        norm = tx_hash.lower()
        if norm not in self._state.txs:
            raise TransactionNotFound(f"Tx {norm} not found")
        return self._state.txs[norm]


class _FakeW3:
    def __init__(self, state: _FakeChainState) -> None:
        self.eth = _FakeEth(state)


class _FakeImageRegistryFunctions:
    def __init__(self, state: _FakeChainState) -> None:
        self._state = state

    def getImage(self, image_id: int) -> _FakeCall:
        def _call() -> tuple[str, int, int, bytes, str]:
            if self._state.fail_rpc:
                raise RuntimeError("Simulated RPC outage on getImage")
            rec = self._state.images.get(image_id)
            if rec is None:
                raise RuntimeError(f"ImageNotFound({image_id})")
            return (
                rec["owner"],
                rec["registered_at"],
                rec["status"],
                rec["original_hash"],
                rec["cid"],
            )
        return _FakeCall(_call)


class _FakeImageRegistryEvents:
    def __init__(self, state: _FakeChainState) -> None:
        self._ev = _FakeImageRegisteredEvent(state)

    @property
    def ImageRegistered(self) -> Any:
        # Supports BOTH .ImageRegistered().process_log(...) AND .ImageRegistered.get_logs(...)
        class _CallableEvent:
            def __init__(self, ev: _FakeImageRegisteredEvent) -> None:
                self._ev = ev

            def __call__(self) -> _FakeImageRegisteredEvent:
                return self._ev

            def get_logs(self, **kw: Any) -> list[dict[str, Any]]:
                return self._ev.get_logs(**kw)

        return _CallableEvent(self._ev)


class _FakeAccessPaymentFunctions:
    def __init__(self, state: _FakeChainState) -> None:
        self._state = state

    def hasAccess(self, image_id: int, user: str) -> _FakeCall:
        return _FakeCall(lambda: self._state.has_access(image_id, user))

    def getSale(self, image_id: int) -> _FakeCall:
        def _call() -> tuple[int, bool]:
            if self._state.fail_rpc:
                raise RuntimeError("Simulated RPC outage on getSale")
            return self._state.sales.get(image_id, (0, False))
        return _FakeCall(_call)


class _FakeAuditRegistryFunctions:
    def __init__(self, state: _FakeChainState) -> None:
        self._state = state

    def activeOracle(self) -> _FakeCall:
        return _FakeCall(lambda: self._state.active_oracle)

    def ORACLE_ROLE(self) -> _FakeCall:
        return _FakeCall(lambda: b"\x11" * 32)

    def hasRole(self, _role: bytes, _addr: str) -> _FakeCall:
        return _FakeCall(lambda: False)

    def paused(self) -> _FakeCall:
        return _FakeCall(lambda: False)


class _FakeContract:
    def __init__(self, address: str, functions: Any, events: Any = None) -> None:
        self.address = Web3.to_checksum_address(address)
        self.functions = functions
        self.events = events


class _FakeDeploymentCtx:
    def __init__(self, state: _FakeChainState) -> None:
        self.state = state
        self.w3 = _FakeW3(state)
        self.chain_id = state.chain_id
        self.image_registry = _FakeContract(
            state.image_registry_address,
            _FakeImageRegistryFunctions(state),
            _FakeImageRegistryEvents(state),
        )
        self.access_payment = _FakeContract(REG_ACCESS_ADDR, _FakeAccessPaymentFunctions(state))
        self.cache_audit_registry = _FakeContract(REG_AUDIT_ADDR, _FakeAuditRegistryFunctions(state))
        self.accounts: dict[str, str] = {}
        self.network_name = "localhost"
        self.explorer_base_url = None
        self.signer_keys: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Fixtures (isolated PostgreSQL image_storage_test + isolated tmp storage dirs)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.fail("TEST_DATABASE_URL is not configured in environment or local .env")
    params = assert_test_database_url(raw_url)
    with get_connection(raw_url) as conn:
        init_test_schema(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return raw_url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    yield test_db_url
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])


@pytest.fixture(scope="module")
def verified_forecaster():
    return load_verified_oracle_forecaster()


@pytest.fixture()
def manifest_file(tmp_path: Path) -> Path:
    path = tmp_path / "local-deployment.json"
    path.write_text(
        json.dumps(
            {
                "network": "localhost",
                "chainId": LOCAL_CHAIN_ID,
                "contracts": {
                    "ImageRegistry": {"address": Web3.to_checksum_address(REG_IMG_ADDR), "artifact": "x"},
                    "AccessPayment": {"address": Web3.to_checksum_address(REG_ACCESS_ADDR), "artifact": "x"},
                    "CacheAuditRegistry": {"address": Web3.to_checksum_address(REG_AUDIT_ADDR), "artifact": "x"},
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _make_config(
    *,
    db_url: str,
    manifest_file: Path,
    tmp_path: Path,
    deployment_id: str = DEP_MAIN,
    cache_capacity_bytes: int = 8 * 1024 * 1024,
) -> ApiConfig:
    env = {
        "API_HOST": "127.0.0.1",
        "API_PORT": "8000",
        "API_WORKERS": "1",
        "API_NETWORK": "localhost",
        "DEPLOYMENT_MANIFEST_PATH": str(manifest_file),
        "DEPLOYMENT_ID": deployment_id,
        "DATABASE_URL": db_url,
        "ETHEREUM_RPC_URL": "http://127.0.0.1:8545",
        "IPFS_API_URL": "http://127.0.0.1:5001/api/v0",
        "API_AUTH_SECRET": TEST_AUTH_SECRET,
        "COLD_STORAGE_DIR": str(tmp_path / "cold"),
        "FILE_KEYS_DIR": str(tmp_path / "keys"),
        "CACHE_CAPACITY_BYTES": str(cache_capacity_bytes),
    }
    return ApiConfig.from_env(env=env, load_dotenv=False)


def _auth_header(wallet_address: str, config: ApiConfig) -> dict[str, str]:
    tok, _ = create_session_token(wallet_address=wallet_address, config=config)
    return {"Authorization": f"Bearer {tok}"}


def _build_test_app(
    cfg: ApiConfig,
    forecaster: Any,
    chain_state: _FakeChainState | None,
    ipfs: _InMemoryIpfs,
):
    ctx = _FakeDeploymentCtx(chain_state) if chain_state is not None else None
    return create_app(
        cfg,
        forecaster=forecaster,
        deployment_ctx=ctx,  # type: ignore[arg-type]
        oracle_service=None,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        ipfs_add_fn=ipfs.add_and_pin,
        ipfs_cat_fn=ipfs.cat,
        ipfs_is_pinned_fn=ipfs.is_pinned,
        skip_schema_init=True,
    )


def _upload_and_confirm_helper(
    client: TestClient,
    *,
    owner_acct: Any,
    cfg: ApiConfig,
    chain_state: _FakeChainState,
    raw_bytes: bytes,
    filename: str = "sample.png",
    content_type: str = "image/png",
    title: str = "Sample Image",
) -> dict[str, Any]:
    headers = _auth_header(owner_acct.address, cfg)
    prep = client.post(
        "/api/images/prepare",
        headers=headers,
        files={"file": (filename, raw_bytes, content_type)},
        data={"title": title},
    )
    assert prep.status_code == 201, prep.text
    pdata = prep.json()
    image_id, tx_hash = chain_state.register_tx(
        sender=owner_acct.address,
        cid=pdata["cid"],
        original_hash_bytes=bytes.fromhex(pdata["original_hash"].removeprefix("0x")),
    )
    conf = client.post(
        "/api/images/confirm",
        headers=headers,
        json={"upload_id": pdata["upload_id"], "tx_hash": tx_hash},
    )
    assert conf.status_code == 200, conf.text
    return {"prepare": pdata, "confirm": conf.json(), "image_id": image_id, "tx_hash": tx_hash}


# ---------------------------------------------------------------------------
# 1. Prepare Validation: JPEG/PNG/WebP, Unsupported, Spoofed MIME, Corrupted, Size, Pixels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pil_fmt", "ext", "mime"),
    [
        ("JPEG", "photo.jpg", "image/jpeg"),
        ("PNG", "pic.png", "image/png"),
        ("WEBP", "art.webp", "image/webp"),
    ],
)
def test_prepare_accepts_valid_jpeg_png_webp_and_never_leaks_key_or_paths(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster, pil_fmt: str, ext: str, mime: str
) -> None:
    user = Account.create()  # Brand new user with NO prior images can upload!
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path)
    chain = _FakeChainState()
    ipfs = _InMemoryIpfs()
    app = _build_test_app(cfg, verified_forecaster, chain, ipfs)
    raw = _make_pillow_image_bytes(pil_fmt, width=20, height=12)

    with TestClient(app) as client:
        resp = client.post(
            "/api/images/prepare",
            headers=_auth_header(user.address, cfg),
            files={"file": (ext, raw, mime)},
            data={"title": f"Valid {pil_fmt}"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["mime_type"] == mime
        assert data["size_bytes"] == len(raw)
        assert data["encrypted_size_bytes"] > len(raw)
        assert data["width"] == 20 and data["height"] == 12
        assert data["original_hash"] == "0x" + sha256_bytes(raw).hex()
        assert data["status"] == "pending"
        assert data["cid"] in ipfs.store

        # Staging key exists strictly inside scoped staging dir, NEVER in HTTP response!
        staging_key = get_staging_keys_dir(cfg) / f"{data['upload_id']}.key"
        assert staging_key.is_file() and len(staging_key.read_bytes()) == 32
        cold_file = get_scoped_cold_dir(cfg) / f"{data['cid']}.enc"
        assert cold_file.is_file() and cold_file.read_bytes() == ipfs.store[data["cid"]]

        raw_text = resp.text
        assert staging_key.read_bytes().hex() not in raw_text
        assert str(tmp_path) not in raw_text
        assert "staging_key_path" not in raw_text
        assert "cold_path" not in raw_text


def test_prepare_rejects_unsupported_spoofed_mime_corrupted_oversize_and_pixel_bomb(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path)
    chain = _FakeChainState()
    ipfs = _InMemoryIpfs()
    app = _build_test_app(cfg, verified_forecaster, chain, ipfs)
    headers = _auth_header(user.address, cfg)

    valid_png = _make_pillow_image_bytes("PNG", width=16, height=16)
    gif_bytes = _make_pillow_image_bytes("GIF", width=8, height=8)
    truncated_png = valid_png[:24]  # Valid PNG signature, truncated body

    with TestClient(app) as client:
        # 0) Unauthenticated prepare -> 401
        r_unauth = client.post("/api/images/prepare", files={"file": ("a.png", valid_png, "image/png")})
        assert r_unauth.status_code == 401

        # 1) Plain text disguised as image/png (spoofed extension & MIME!) -> 415
        r_txt = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("evil.png", b"<html><script>alert(1)</script></html>", "image/png")},
        )
        assert r_txt.status_code == 415 and r_txt.json()["code"] == "unsupported_image_format"

        # 2) Unsupported real image format (GIF) -> 415
        r_gif = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("anim.gif", gif_bytes, "image/gif")},
        )
        assert r_gif.status_code == 415 and r_gif.json()["code"] == "unsupported_image_format"

        # 3) Valid PNG bytes with spoofed/mismatched MIME type (claims image/jpeg) -> 400
        r_spoof = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("fake.jpg", valid_png, "image/jpeg")},
        )
        assert r_spoof.status_code == 400 and r_spoof.json()["code"] == "mime_type_mismatch"

        # 4) Corrupted/truncated PNG -> 400
        r_corrupt = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("broken.png", truncated_png, "image/png")},
        )
        assert r_corrupt.status_code == 400 and r_corrupt.json()["code"] == "corrupted_image"

        # 5) Oversize file (> MAX_UPLOAD_BYTES) rejected cleanly via ASGI limiter & bounded chunked reader -> 413
        monkeypatch.setattr(images_mod, "MAX_UPLOAD_BYTES", 1024)
        monkeypatch.setattr(images_mod, "MAX_MULTIPART_OVERHEAD_BYTES", 512)
        big_payload = valid_png + (b"\x00" * 2048)
        r_big = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("huge.png", big_payload, "image/png")},
        )
        assert r_big.status_code == 413 and r_big.json()["code"] == "file_too_large"
        # Oversized Content-Length header is rejected immediately by ASGI middleware BEFORE body parsing!
        r_cl = client.post(
            "/api/images/prepare",
            headers={**headers, "Content-Length": str(50 * 1024 * 1024)},
            content=b"small",
        )
        assert r_cl.status_code == 413 and r_cl.json()["code"] == "file_too_large"
        # Oversized chunked stream (no Content-Length) is rejected mid-stream by ASGI middleware -> 413!
        def _chunked_oversize():
            for _ in range(10):
                yield b"x" * 512

        r_chunked = client.post(
            "/api/images/prepare",
            headers={**headers, "Content-Type": "multipart/form-data; boundary=testbound"},
            content=_chunked_oversize(),
        )
        assert r_chunked.status_code == 413 and r_chunked.json()["code"] == "file_too_large"
        monkeypatch.setattr(images_mod, "MAX_UPLOAD_BYTES", 10 * 1024 * 1024)
        monkeypatch.setattr(images_mod, "MAX_MULTIPART_OVERHEAD_BYTES", 256 * 1024)

        # 6) Excessive pixels / decompression-bomb guard -> 400
        monkeypatch.setattr(images_mod, "MAX_IMAGE_PIXELS", 100)
        too_many_px = _make_pillow_image_bytes("PNG", width=20, height=20)  # 400 px > 100
        r_bomb = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("bomb.png", too_many_px, "image/png")},
        )
        assert r_bomb.status_code == 400 and r_bomb.json()["code"] == "image_too_many_pixels"

        # Nothing leaked into IPFS on any rejected upload!
        assert len(ipfs.store) == 0


# ---------------------------------------------------------------------------
# 2. Confirm Security Matrix: Owner, tx.from, tx.to, status=0, CID/Hash, Fake Event, Replay, Concurrency
# ---------------------------------------------------------------------------


def test_confirm_security_rejects_wrong_owner_tx_fields_mismatches_fake_events_and_tx_reuse(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster
) -> None:
    owner = Account.create()
    attacker = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path)
    chain = _FakeChainState()
    ipfs = _InMemoryIpfs()
    app = _build_test_app(cfg, verified_forecaster, chain, ipfs)
    raw = _make_pillow_image_bytes("PNG", width=10, height=10)
    raw_hash = sha256_bytes(raw)

    with TestClient(app) as client:
        prep = client.post(
            "/api/images/prepare",
            headers=_auth_header(owner.address, cfg),
            files={"file": ("asset.png", raw, "image/png")},
            data={"title": "Asset #1"},
        )
        assert prep.status_code == 201
        pdata = prep.json()
        upload_id = pdata["upload_id"]
        cid = pdata["cid"]

        # 1) Another user cannot confirm owner's upload -> 403
        _, valid_tx = chain.register_tx(sender=owner.address, cid=cid, original_hash_bytes=raw_hash)
        r_other = client.post(
            "/api/images/confirm",
            headers=_auth_header(attacker.address, cfg),
            json={"upload_id": upload_id, "tx_hash": valid_tx},
        )
        assert r_other.status_code == 403 and r_other.json()["code"] == "upload_owner_mismatch"

        # 2) Wrong tx.from (attacker sent the tx) -> 403
        _, tx_wrong_from = chain.register_tx(sender=attacker.address, cid=cid, original_hash_bytes=raw_hash)
        r_from = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_wrong_from},
        )
        assert r_from.status_code == 403 and r_from.json()["code"] == "tx_sender_mismatch"

        # 3) Wrong tx.to (sent to a different contract) -> 400
        _, tx_wrong_to = chain.register_tx(
            sender=owner.address, cid=cid, original_hash_bytes=raw_hash, to_address=FAKE_OTHER_CONTRACT
        )
        r_to = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_wrong_to},
        )
        assert r_to.status_code == 400 and r_to.json()["code"] == "tx_target_mismatch"

        # 4) Reverted tx (status=0) -> 400
        _, tx_reverted = chain.register_tx(
            sender=owner.address, cid=cid, original_hash_bytes=raw_hash, receipt_status=0
        )
        r_rev = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_reverted},
        )
        assert r_rev.status_code == 400 and r_rev.json()["code"] == "tx_reverted"

        # 5) Mismatched CID in ImageRegistered event -> 400
        _, tx_bad_cid = chain.register_tx(
            sender=owner.address, cid=cid, original_hash_bytes=raw_hash, event_cid="bafkreidifferentcid000000000000"
        )
        r_cid = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_bad_cid},
        )
        assert r_cid.status_code == 400 and r_cid.json()["code"] == "event_metadata_mismatch"

        # 6) Mismatched SHA-256 originalHash in event -> 400
        _, tx_bad_hash = chain.register_tx(
            sender=owner.address, cid=cid, original_hash_bytes=raw_hash, event_hash_bytes=b"\x99" * 32
        )
        r_hash = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_bad_hash},
        )
        assert r_hash.status_code == 400 and r_hash.json()["code"] == "event_metadata_mismatch"

        # 7) Spoofed ImageRegistered event emitted by ANOTHER contract address inside tx -> 400
        _, tx_spoof_event = chain.register_tx(
            sender=owner.address,
            cid=cid,
            original_hash_bytes=raw_hash,
            to_address=REG_IMG_ADDR,
            event_contract_address=FAKE_OTHER_CONTRACT,
        )
        r_spoof = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_spoof_event},
        )
        assert r_spoof.status_code == 400 and r_spoof.json()["code"] == "event_missing"

        # 8) Confirm with the legitimate transaction succeeds!
        r_ok = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": valid_tx},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["idempotent"] is False

        # 9a) Reusing valid_tx for a second prepare (new random AES key -> different CID) is rejected -> 400
        prep2 = client.post(
            "/api/images/prepare",
            headers=_auth_header(owner.address, cfg),
            files={"file": ("asset2.png", raw, "image/png")},
        )
        assert prep2.status_code == 201
        upload2_id = prep2.json()["upload_id"]
        r_reuse_diff_cid = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload2_id, "tx_hash": valid_tx},
        )
        assert r_reuse_diff_cid.status_code == 400 and r_reuse_diff_cid.json()["code"] == "event_metadata_mismatch"

        # 9b) Even if a second pending_upload shares identical CID/hash/key, DB UNIQUE(confirmed_tx_hash) rejects -> 409!
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_uploads SET cid = %s WHERE upload_id = %s",
                    (cid, upload2_id),
                )
        final_key_bytes = (get_scoped_keys_dir(cfg) / f"image_{r_ok.json()['image']['image_id']}.key").read_bytes()
        (get_staging_keys_dir(cfg) / f"{upload2_id}.key").write_bytes(final_key_bytes)
        r_reuse_same_cid = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload2_id, "tx_hash": valid_tx},
        )
        assert r_reuse_same_cid.status_code == 409 and r_reuse_same_cid.json()["code"] == "tx_already_confirmed"

        # 10) Conflicting tx_hash against already-confirmed upload_id -> 409
        _, tx_other = chain.register_tx(sender=owner.address, cid=cid, original_hash_bytes=raw_hash)
        r_conflict = client.post(
            "/api/images/confirm",
            headers=_auth_header(owner.address, cfg),
            json={"upload_id": upload_id, "tx_hash": tx_other},
        )
        assert r_conflict.status_code == 409 and r_conflict.json()["code"] == "tx_hash_conflict"

        # A different wallet must not learn whether a confirmed upload matches the supplied transaction.
        for tx_hash in (valid_tx, tx_other):
            foreign = client.post(
                "/api/images/confirm",
                headers=_auth_header(attacker.address, cfg),
                json={"upload_id": upload_id, "tx_hash": tx_hash},
            )
            assert foreign.status_code == 403 and foreign.json()["code"] == "upload_owner_mismatch"


# ---------------------------------------------------------------------------
# 3. Idempotent & Concurrent Confirm, Two-Phase Crash Recovery, TTL Recovery & Safe Cleanup
# ---------------------------------------------------------------------------


def test_concurrent_confirm_crash_recovery_and_ttl_recovery_without_key_loss(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster
) -> None:
    owner = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path)
    chain = _FakeChainState()
    ipfs = _InMemoryIpfs()
    app = _build_test_app(cfg, verified_forecaster, chain, ipfs)
    headers = _auth_header(owner.address, cfg)

    with TestClient(app) as client:
        # --- Scenario A: 6 concurrent confirms of the same (upload_id, tx_hash) ---
        raw_a = _make_pillow_image_bytes("PNG", width=12, height=12, color=(10, 20, 30))
        prep_a = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("conc.png", raw_a, "image/png")},
        ).json()
        img_id_a, tx_a = chain.register_tx(
            sender=owner.address,
            cid=prep_a["cid"],
            original_hash_bytes=bytes.fromhex(prep_a["original_hash"].removeprefix("0x")),
        )

        def _do_confirm(_i: int):
            return client.post(
                "/api/images/confirm",
                headers=headers,
                json={"upload_id": prep_a["upload_id"], "tx_hash": tx_a},
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            resps = list(pool.map(_do_confirm, range(6)))

        assert all(r.status_code == 200 for r in resps), [r.text for r in resps]
        assert all(r.json()["image"]["image_id"] == str(img_id_a) for r in resps)
        assert (get_scoped_keys_dir(cfg) / f"image_{img_id_a}.key").is_file()
        assert not (get_staging_keys_dir(cfg) / f"{prep_a['upload_id']}.key").exists()

        # Repeat confirm after completion returns idempotent=True
        r_repeat = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_a["upload_id"], "tx_hash": tx_a},
        )
        assert r_repeat.status_code == 200 and r_repeat.json()["idempotent"] is True

        # --- Scenario B: Crash between Phase 1 + key copy and Phase 2 SQL commit -> 100% recovery ---
        raw_b = _make_pillow_image_bytes("WEBP", width=14, height=14, color=(90, 180, 40))
        prep_b = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("crash.webp", raw_b, "image/webp")},
        ).json()
        img_id_b, tx_b = chain.register_tx(
            sender=owner.address,
            cid=prep_b["cid"],
            original_hash_bytes=bytes.fromhex(prep_b["original_hash"].removeprefix("0x")),
        )

        def _simulate_crash(_img_id: int, _final_key_path: Path) -> None:
            raise RuntimeError("Simulated process crash before Phase 2 commit!")

        with pytest.raises(RuntimeError, match="Simulated process crash"):
            confirm_upload_service(
                upload_id=prep_b["upload_id"],
                tx_hash=tx_b,
                title="Recovered WebP",
                owner_wallet=owner.address,
                state=app.state.hybrid,
                before_phase2_hook=_simulate_crash,
            )

        # Verify intermediate state: status='confirming', BOTH final key AND staging key still intact (zero key loss!)
        with get_connection(clean_db) as conn:
            mid = get_pending_upload(
                conn,
                upload_id=prep_b["upload_id"],
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_MAIN,
                registry_address=REG_IMG_ADDR,
            )
        assert mid is not None and mid["status"] == "confirming"
        assert (get_scoped_keys_dir(cfg) / f"image_{img_id_b}.key").is_file()
        assert (get_staging_keys_dir(cfg) / f"{prep_b['upload_id']}.key").is_file()

        # Retry confirm via HTTP completes Phase 2 cleanly and image is downloadable!
        r_rec = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_b["upload_id"], "tx_hash": tx_b},
        )
        assert r_rec.status_code == 200, r_rec.text
        assert r_rec.json()["image"]["image_id"] == str(img_id_b)
        dl_b = client.get(f"/api/images/{img_id_b}/content", headers=headers)
        assert dl_b.status_code == 200 and dl_b.content == raw_b

        # --- Scenario C: Confirm AFTER TTL expiry when on-chain registration succeeded ---
        raw_c = _make_pillow_image_bytes("JPEG", width=18, height=18, color=(200, 60, 40))
        prep_c = client.post(
            "/api/images/prepare",
            headers=headers,
            files={"file": ("late.jpg", raw_c, "image/jpeg")},
        ).json()
        img_id_c, tx_c = chain.register_tx(
            sender=owner.address,
            cid=prep_c["cid"],
            original_hash_bytes=bytes.fromhex(prep_c["original_hash"].removeprefix("0x")),
        )
        # Force created_at & expires_at into the past (simulate TTL expiry while respecting expires_at > created_at)
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_uploads SET created_at = %s, expires_at = %s WHERE upload_id = %s",
                    (
                        datetime.now(timezone.utc) - timedelta(hours=3),
                        datetime.now(timezone.utc) - timedelta(hours=2),
                        prep_c["upload_id"],
                    ),
                )
        # Confirm still succeeds because staging key was NOT blindly deleted on TTL!
        r_late = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_c["upload_id"], "tx_hash": tx_c},
        )
        assert r_late.status_code == 200, r_late.text
        assert r_late.json()["image"]["image_id"] == str(img_id_c)

        # --- Scenario D: Safe expired-upload reconciliation (RPC down preserves key; on-chain found recovers; absent expires) ---
        raw_d1 = _make_pillow_image_bytes("PNG", width=8, height=8, color=(1, 2, 3))
        prep_d1 = client.post("/api/images/prepare", headers=headers, files={"file": ("d1.png", raw_d1, "image/png")}).json()
        raw_d2 = _make_pillow_image_bytes("PNG", width=8, height=8, color=(4, 5, 6))
        prep_d2 = client.post("/api/images/prepare", headers=headers, files={"file": ("d2.png", raw_d2, "image/png")}).json()
        # Only d1 is registered on-chain; d2 is truly abandoned
        img_id_d1, _ = chain.register_tx(
            sender=owner.address,
            cid=prep_d1["cid"],
            original_hash_bytes=bytes.fromhex(prep_d1["original_hash"].removeprefix("0x")),
        )
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_uploads SET created_at = %s, expires_at = %s WHERE upload_id IN (%s, %s)",
                    (
                        datetime.now(timezone.utc) - timedelta(hours=2),
                        datetime.now(timezone.utc) - timedelta(hours=1),
                        prep_d1["upload_id"],
                        prep_d2["upload_id"],
                    ),
                )

        # When RPC is down -> BOTH staging keys MUST be preserved!
        chain.fail_rpc = True
        stats_down = reconcile_expired_pending_uploads(state=app.state.hybrid)
        assert stats_down["skipped_rpc_unavailable"] == 2
        assert (get_staging_keys_dir(cfg) / f"{prep_d1['upload_id']}.key").is_file()
        assert (get_staging_keys_dir(cfg) / f"{prep_d2['upload_id']}.key").is_file()

        # When RPC recovers -> d1 is auto-recovered into confirmed, while d2 (not yet registered in current block)
        # CONSERVATIVELY preserves its staging key so a late-confirming registerImage tx NEVER loses its AES key!
        chain.fail_rpc = False
        stats_ok = reconcile_expired_pending_uploads(state=app.state.hybrid)
        assert stats_ok["recovered"] == 1 and stats_ok["preserved_unconfirmed"] == 1
        assert (get_scoped_keys_dir(cfg) / f"image_{img_id_d1}.key").is_file()
        assert (get_staging_keys_dir(cfg) / f"{prep_d2['upload_id']}.key").is_file()
        assert prep_d2["cid"] in ipfs.store  # Never deletes IPFS objects!

        # Late registration of d2 AFTER TTL + reconciliation still confirms cleanly with zero key loss!
        img_id_d2, tx_d2 = chain.register_tx(
            sender=owner.address,
            cid=prep_d2["cid"],
            original_hash_bytes=bytes.fromhex(prep_d2["original_hash"].removeprefix("0x")),
        )
        r_d2 = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_d2["upload_id"], "tx_hash": tx_d2},
        )
        assert r_d2.status_code == 200 and r_d2.json()["image"]["image_id"] == str(img_id_d2)
        assert client.get(f"/api/images/{img_id_d2}/content", headers=headers).content == raw_d2

        # --- Scenario E: LAB3-09B-GATE foreign final key protection & post-commit staging cleanup ---
        raw_e = _make_pillow_image_bytes("PNG", width=8, height=8, color=(77, 88, 99))
        prep_e = client.post("/api/images/prepare", headers=headers, files={"file": ("e.png", raw_e, "image/png")}).json()
        img_id_e, tx_e = chain.register_tx(
            sender=owner.address,
            cid=prep_e["cid"],
            original_hash_bytes=bytes.fromhex(prep_e["original_hash"].removeprefix("0x")),
        )
        # Plant a DIFFERENT foreign final key at image_{img_id_e}.key -> confirm MUST refuse & NEVER overwrite!
        foreign_key = b"\xAB" * 32
        foreign_key_path = get_scoped_keys_dir(cfg) / f"image_{img_id_e}.key"
        foreign_key_path.write_bytes(foreign_key)
        r_foreign = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_e["upload_id"], "tx_hash": tx_e},
        )
        assert r_foreign.status_code == 409
        assert foreign_key_path.read_bytes() == foreign_key
        foreign_key_path.unlink()

        # Now confirm succeeds; even if staging key somehow remained after COMMIT, idempotent confirm cleans it up!
        r_e_ok = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_e["upload_id"], "tx_hash": tx_e},
        )
        assert r_e_ok.status_code == 200
        staging_e = get_staging_keys_dir(cfg) / f"{prep_e['upload_id']}.key"
        staging_e.write_bytes((get_scoped_keys_dir(cfg) / f"image_{img_id_e}.key").read_bytes())
        r_e_clean = client.post(
            "/api/images/confirm",
            headers=headers,
            json={"upload_id": prep_e["upload_id"], "tx_hash": tx_e},
        )
        assert r_e_clean.status_code == 200 and r_e_clean.json()["idempotent"] is True
        assert not staging_e.exists()


# ---------------------------------------------------------------------------
# 4. Catalog, Deployment Isolation, Fail-Closed Download, Cache Hit, Revocation, Cold Fallback, Integrity, RPC Down
# ---------------------------------------------------------------------------


def test_owner_delivery_totals_scope_and_pagination(clean_db, manifest_file, tmp_path, verified_forecaster, monkeypatch):
    from contextlib import contextmanager

    import psycopg

    import backend.api.images as image_routes
    from backend.db import record_access_log

    owner, other, empty = (Account.create() for _ in range(3))
    main = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, deployment_id=DEP_MAIN)
    foreign = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, deployment_id=DEP_OTHER)
    chain = _FakeChainState()
    ipfs = _InMemoryIpfs()
    raw = _make_pillow_image_bytes("PNG", width=24, height=16, color=(15, 160, 220))
    with TestClient(_build_test_app(main, verified_forecaster, chain, ipfs)) as client, TestClient(
        _build_test_app(foreign, verified_forecaster, chain, ipfs)
    ) as foreign_client:
        def upload(client, config, wallet):
            return _upload_and_confirm_helper(client, owner_acct=wallet, cfg=config, chain_state=chain,
                                              raw_bytes=raw, title="Delivery fixture")["image_id"]

        first, second = (upload(client, main, owner) for _ in range(2))
        other_image = upload(client, main, other)
        foreign_image = upload(foreign_client, foreign, owner)
        with get_connection(clean_db) as conn:
            for config, image, kind, outcome, source in [
                (main, first, "user", "success", "ipfs"), (main, second, "user", "success", "ram_cache"),
                (main, first, "user", "denied", "none"), (main, second, "user", "error", "none"),
                (main, second, "prefetch", "success", "ipfs"), (main, other_image, "user", "success", "ipfs"),
                (foreign, foreign_image, "user", "success", "ipfs"),
            ]:
                record_access_log(conn, chain_id=config.expected_chain_id, deployment_id=config.deployment_id,
                                  registry_address=config.expected_image_registry, image_id=image, request_type=kind,
                                  status=outcome, source=source, duration_ms=0, bytes_served=1 if outcome == "success" else 0)

        assert "owner_successful_downloads" not in client.get("/api/images").json()
        assert client.get("/api/images?include_owner_stats=true").status_code == 401
        url = "/api/images?include_owner_stats=true&limit=1&offset=1"
        owner_header = _auth_header(owner.address, main)
        result = client.get(url, headers=owner_header).json()
        assert len(result["items"]) == 1 and result["owner_successful_downloads"] == "2"
        assert client.get(url + "&owner=" + other.address, headers=owner_header).json()["owner_successful_downloads"] == "2"
        assert client.get(url, headers=_auth_header(empty.address, main)).json()["owner_successful_downloads"] == "0"
        assert client.get(url, headers=_auth_header(other.address, main)).json()["owner_successful_downloads"] == "1"
        assert foreign_client.get(url, headers=_auth_header(owner.address, foreign)).json()["owner_successful_downloads"] == "1"

        @contextmanager
        def unavailable(_):
            raise psycopg.OperationalError("database unavailable")
            yield

        monkeypatch.setattr(image_routes, "get_connection", unavailable)
        assert client.get(url, headers=owner_header).status_code == 503


def test_catalog_isolation_download_cache_hit_revocation_cold_fallback_integrity_and_logging(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster
) -> None:
    owner = Account.create()
    buyer = Account.create()
    cfg_main = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, deployment_id=DEP_MAIN)
    cfg_other = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, deployment_id=DEP_OTHER)
    chain = _FakeChainState()
    chain.next_image_id = (1 << 256) - 1
    ipfs = _InMemoryIpfs()

    app_main = _build_test_app(cfg_main, verified_forecaster, chain, ipfs)
    app_other = _build_test_app(cfg_other, verified_forecaster, chain, ipfs)
    raw = _make_pillow_image_bytes("PNG", width=24, height=16, color=(15, 160, 220))
    expected_sha = "0x" + sha256_bytes(raw).hex()

    with TestClient(app_main) as client:
        up = _upload_and_confirm_helper(
            client, owner_acct=owner, cfg=cfg_main, chain_state=chain, raw_bytes=raw, title="Protected Art"
        )
        image_id = up["image_id"]
        chain.sales[image_id] = (50_000_000_000_000_001, True)

        # 1) Public catalog returns metadata with NO plaintext, NO keys, NO disk paths, has_access=None
        assert client.get(f"/api/images/{1 << 256}").status_code == 400
        assert client.get("/api/images", params={"offset": 1 << 63}).status_code == 422
        cat_pub = client.get("/api/images")
        assert cat_pub.status_code == 200
        cdata = cat_pub.json()
        assert cdata["total_returned"] == 1
        item = cdata["items"][0]
        assert item["image_id"] == str(image_id)
        assert item["status"] == "Active"
        assert item["sale"] == {"price_wei": "50000000000000001", "enabled": True}
        assert item["has_access"] is None
        assert item["in_ram_cache"] is False
        assert item["in_ipfs"] is True
        assert item["in_cold_storage"] is True
        assert "plaintext" not in cat_pub.text and str(tmp_path) not in cat_pub.text

        # CORS preflight exposes X-Storage-Source and X-Original-SHA256 for frontend
        cors_resp = client.get(
            "/api/images",
            headers={"Origin": "http://localhost:5173"},
        )
        exposed = cors_resp.headers.get("access-control-expose-headers", "")
        assert "X-Storage-Source" in exposed and "X-Original-SHA256" in exposed

        # 2) Deployment scope isolation: DEP_OTHER cannot see DEP_MAIN image!
        with TestClient(app_other) as other_client:
            assert other_client.get("/api/images").json()["total_returned"] == 0
            assert other_client.get(f"/api/images/{image_id}").status_code == 404

        # 3) Buyer without access -> has_access=False in detail, 403 on download & verify-integrity!
        buyer_hdr = _auth_header(buyer.address, cfg_main)
        det_before = client.get(f"/api/images/{image_id}", headers=buyer_hdr)
        assert det_before.status_code == 200 and det_before.json()["has_access"] is False

        dl_denied = client.get(f"/api/images/{image_id}/content", headers=buyer_hdr)
        assert dl_denied.status_code == 403 and dl_denied.json()["code"] == "access_denied"
        vi_denied = client.post(f"/api/images/{image_id}/verify-integrity", headers=buyer_hdr)
        assert vi_denied.status_code == 403

        # 4) Buyer purchases access -> 1st download hits IPFS, populates RAM cache, returns exact bytes & headers!
        chain.grants.add((image_id, buyer.address.lower()))
        det_after = client.get(f"/api/images/{image_id}", headers=buyer_hdr)
        assert det_after.status_code == 200 and det_after.json()["has_access"] is True

        cat_calls_before = ipfs.cat_calls
        dl_1 = client.get(f"/api/images/{image_id}/content", headers=buyer_hdr)
        assert dl_1.status_code == 200
        assert dl_1.content == raw
        assert dl_1.headers["content-type"] == "image/png"
        assert dl_1.headers["cache-control"] == "no-store"
        assert dl_1.headers["x-storage-source"] == "ipfs"
        assert dl_1.headers["x-original-sha256"] == expected_sha
        assert ipfs.cat_calls == cat_calls_before + 1

        # 5) 2nd download hits RAM cache directly (0 extra IPFS calls!)
        dl_2 = client.get(f"/api/images/{image_id}/content", headers=buyer_hdr)
        assert dl_2.status_code == 200 and dl_2.content == raw
        assert dl_2.headers["x-storage-source"] == "ram_cache"
        assert ipfs.cat_calls == cat_calls_before + 1
        assert client.get(f"/api/images/{image_id}", headers=buyer_hdr).json()["in_ram_cache"] is True

        # 6) verify-integrity succeeds AND does NOT add any row to access_log!
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM access_log")
                count_before_vi = int(cur.fetchone()["cnt"])

        vi_ok = client.post(f"/api/images/{image_id}/verify-integrity", headers=buyer_hdr)
        assert vi_ok.status_code == 200, vi_ok.text
        vi_data = vi_ok.json()
        assert vi_data["verified"] is True and vi_data["aes_gcm_valid"] is True and vi_data["sha256_matches"] is True
        assert vi_data["expected_hash"] == expected_sha and vi_data["computed_hash"] == expected_sha

        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM access_log")
                count_after_vi = int(cur.fetchone()["cnt"])
        assert count_after_vi == count_before_vi  # Internal verification never inflates ML demand counts!

        # 7) Revoke access while image is STILL resident in RAM cache -> MUST fail closed with 403!
        chain.grants.remove((image_id, buyer.address.lower()))
        assert client.get(f"/api/images/{image_id}").json()["in_ram_cache"] is True
        dl_revoked = client.get(f"/api/images/{image_id}/content", headers=buyer_hdr)
        assert dl_revoked.status_code == 403 and dl_revoked.json()["code"] == "access_denied"

        # 8) Cold storage fallback: clear RAM cache + simulate IPFS outage -> serves verified bytes from cold_storage!
        app_main.state.hybrid.ram_cache.clear()
        ipfs.fail_cat = True
        owner_hdr = _auth_header(owner.address, cfg_main)
        dl_cold = client.get(f"/api/images/{image_id}/content", headers=owner_hdr)
        assert dl_cold.status_code == 200 and dl_cold.content == raw
        assert dl_cold.headers["x-storage-source"] == "cold_storage"

        # 9) Integrity tamper detection: corrupt cold copy + clear RAM cache -> 409 integrity_mismatch (never serves bad bytes!)
        app_main.state.hybrid.ram_cache.clear()
        cold_path = get_scoped_cold_dir(cfg_main) / f"{up['prepare']['cid']}.enc"
        orig_enc = cold_path.read_bytes()
        tampered_enc = bytearray(orig_enc)
        tampered_enc[-1] ^= 0xFF
        cold_path.write_bytes(bytes(tampered_enc))

        dl_tampered = client.get(f"/api/images/{image_id}/content", headers=owner_hdr)
        assert dl_tampered.status_code == 409 and dl_tampered.json()["code"] == "integrity_mismatch"
        vi_tampered = client.post(f"/api/images/{image_id}/verify-integrity", headers=owner_hdr)
        assert vi_tampered.status_code == 409 and vi_tampered.json()["code"] == "integrity_mismatch"
        cold_path.write_bytes(orig_enc)
        ipfs.fail_cat = False

        # 10) RPC outage -> fail-closed 503 on download, catalog, detail, and verify-integrity!
        chain.fail_rpc = True
        assert client.get(f"/api/images/{image_id}/content", headers=owner_hdr).status_code == 503
        assert client.get("/api/images").status_code == 503
        assert client.get(f"/api/images/{image_id}").status_code == 503
        assert client.post(f"/api/images/{image_id}/verify-integrity", headers=owner_hdr).status_code == 503
        chain.fail_rpc = False

        # 11) Verify exact access_log telemetry recorded accurately for user downloads
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status, source, bytes_served, request_type FROM access_log ORDER BY request_id ASC"
                )
                logs = cur.fetchall()
        statuses_and_sources = [(r["status"], r["source"], int(r["bytes_served"])) for r in logs]
        assert all(r["request_type"] == "user" for r in logs)
        assert ("denied", "none", 0) in statuses_and_sources
        assert ("success", "ipfs", len(raw)) in statuses_and_sources
        assert ("success", "ram_cache", len(raw)) in statuses_and_sources
        assert ("success", "cold_storage", len(raw)) in statuses_and_sources
        assert ("error", "none", 0) in statuses_and_sources
