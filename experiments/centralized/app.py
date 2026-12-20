"""Local comparison server with its own PostgreSQL schema and storage."""
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from psycopg import connect
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from backend.cache.ram_cache import CacheKey, RAMCache, retrieve_image_with_cache
from backend.crypto_storage import encrypt_image, save_cold_copy, save_key
from backend.image_flow import AccessDeniedError
from backend.ipfs_client import ipfs_add_and_pin, ipfs_cat
from oracle.preparation import load_verified_oracle_forecaster

from ..common import FROZEN, IPFS, ROOT


def database():
    return connect(os.environ["LAB4_CENTRAL_DB"], row_factory=dict_row)


def actor(request: Request):
    name = request.headers.get("x-lab4-actor", "")
    supplied = request.headers.get("x-lab4-session", "")
    if not re.fullmatch(r"[a-z0-9_-]{1,60}", name) or not hmac.compare_digest(supplied, session(name)):
        raise HTTPException(401, "Unknown experimental identity")
    return name


def session(name):
    return hmac.digest(os.environ["LAB4_CENTRAL_AUTH"].encode(), name.encode(), "sha256").hex()


@asynccontextmanager
async def startup(app):
    with database() as conn:
        conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
    app.state.forecaster = load_verified_oracle_forecaster(
        artifacts_dir=FROZEN, trusted_manifest_path=ROOT / "ml/trusted_artifacts.json")
    yield


app = FastAPI(title="Lab 4 centralized comparison", lifespan=startup)
cache = RAMCache(int(os.environ.get("LAB4_CACHE_BYTES", "67108864")))
storage = Path("/storage")
zero_address = "0x" + "0"*40


class Price(BaseModel):
    amount: int = Field(gt=0, le=10**12)


class ForecastFeatures(BaseModel):
    lag1: int = Field(ge=0)
    lag2: int = Field(ge=0)
    lag7: int = Field(ge=0)
    mean7: float = Field(ge=0, allow_inf_nan=False)
    weekday: int = Field(ge=0, le=6)


@app.get("/health")
def health():
    with database() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/images")
def create_image(file: UploadFile = File(), name: str = Depends(actor)):
    content = file.file.read(10*1024*1024+1)
    if not content or len(content) > 10*1024*1024:
        raise HTTPException(422, "Invalid file size")
    # The shared comparison fixture uses the PNG format.
    from PIL import Image, UnidentifiedImageError
    import io
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.format != "PNG":
                raise ValueError("The comparison fixture must be PNG")
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as error:
        raise HTTPException(422, "Invalid PNG") from error
    digest = hashlib.sha256(content).digest()
    encrypted, key = encrypt_image(content)
    cid = ipfs_add_and_pin(encrypted, api_url=IPFS)
    save_cold_copy(storage/"cold", cid, encrypted)
    with database() as conn:
        row = conn.execute(
            "INSERT INTO lab4_central.images(owner,cid,digest,encrypted_size) VALUES (%s,%s,%s,%s) RETURNING id",
            (name, cid, digest, len(encrypted))).fetchone()
        save_key(storage/"keys", row["id"], key)
    return {"image_id": row["id"], "sha256": digest.hex()}


@app.put("/images/{image}/sale")
def set_sale(image: int, price: Price, name: str = Depends(actor)):
    with database() as conn:
        updated = conn.execute("UPDATE lab4_central.images SET price=%s WHERE id=%s AND owner=%s",
                               (price.amount, image, name))
        if not updated.rowcount:
            raise HTTPException(403, "Owner required")
    return {"price": price.amount}


@app.post("/images/{image}/buy")
def buy(image: int, name: str = Depends(actor)):
    with database() as conn:
        row = conn.execute("SELECT owner,price FROM lab4_central.images WHERE id=%s FOR UPDATE", (image,)).fetchone()
        if row is None or row["price"] is None or name == row["owner"]:
            raise HTTPException(409, "Sale unavailable")
        right = conn.execute("INSERT INTO lab4_central.rights VALUES (%s,%s) ON CONFLICT DO NOTHING", (image, name))
        if not right.rowcount:
            raise HTTPException(409, "Access already exists")
        price = row["price"]
        conn.execute("INSERT INTO lab4_central.balances VALUES (%s,1000000000000) ON CONFLICT DO NOTHING", (name,))
        debit = conn.execute("UPDATE lab4_central.balances SET credits=credits-%s WHERE actor=%s AND credits >= %s",
                             (price, name, price))
        if not debit.rowcount:
            raise HTTPException(409, "Insufficient experimental credits")
        conn.execute("INSERT INTO lab4_central.balances VALUES (%s,%s) ON CONFLICT(actor) DO UPDATE "
                     "SET credits=lab4_central.balances.credits+EXCLUDED.credits", (row["owner"], price))
    return {"paid_test_credits": price}


@app.delete("/images/{image}/access/{recipient}")
def revoke(image: int, recipient: str, name: str = Depends(actor)):
    with database() as conn:
        if conn.execute("SELECT 1 FROM lab4_central.images WHERE id=%s AND owner=%s FOR UPDATE",
                        (image, name)).fetchone() is None:
            raise HTTPException(403, "Owner required")
        conn.execute("DELETE FROM lab4_central.rights WHERE image_id=%s AND actor=%s", (image, recipient))
    return {"revoked": True}


@app.get("/images/{image}/content")
def download(image: int, name: str = Depends(actor)):
    with database() as conn:
        row = conn.execute("SELECT i.*, EXISTS(SELECT 1 FROM lab4_central.rights WHERE image_id=i.id AND actor=%s) AS allowed "
                           "FROM lab4_central.images i WHERE id=%s", (name, image)).fetchone()
    if row is None:
        raise HTTPException(404, "Unknown image")
    try:
        loaded = retrieve_image_with_cache(
            cache=cache, cache_key=CacheKey(31337, "lab4-central", zero_address, image), user_address=name,
            cold_dir=storage/"cold", keys_dir=storage/"keys",
            has_access_fn=lambda *_: row["owner"] == name or row["allowed"],
            get_record_fn=lambda _: {"cid": row["cid"], "original_hash": row["digest"]},
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=IPFS),
            expected_encrypted_size=row["encrypted_size"])
    except AccessDeniedError as error:
        raise HTTPException(403, "Access denied") from error
    return Response(loaded.plaintext, media_type="image/png", headers={
        "X-Storage-Source": loaded.source, "X-Original-SHA256": row["digest"].hex()})


@app.post("/images/{image}/audit")
def audit(image: int, features: ForecastFeatures, name: str = Depends(actor)):
    if name != "operator":
        raise HTTPException(403, "Operator required")
    result = app.state.forecaster.predict_one(features.model_dump())
    record = {"image_id": image, "forecast": result, "features": features.model_dump()}
    raw = json.dumps(record, sort_keys=True).encode()
    digest = hashlib.sha256(raw).digest()
    with database() as conn:
        if conn.execute("SELECT 1 FROM lab4_central.images WHERE id=%s", (image,)).fetchone() is None:
            raise HTTPException(404, "Unknown image")
        audit_id = conn.execute("INSERT INTO lab4_central.audits(image_id,content,digest) VALUES (%s,%s,%s) RETURNING id",
                                (image, raw, digest)).fetchone()["id"]
    return {"audit_id": audit_id, "sha256": digest.hex()}


@app.get("/audits/{audit_id}")
def get_audit(audit_id: int, name: str = Depends(actor)):
    with database() as conn:
        row = conn.execute("SELECT content,digest FROM lab4_central.audits WHERE id=%s", (audit_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Unknown audit")
    if hashlib.sha256(row["content"]).digest() != row["digest"]:
        raise HTTPException(409, "Audit digest mismatch")
    return {"sha256": row["digest"].hex(), "report": json.loads(row["content"])}
