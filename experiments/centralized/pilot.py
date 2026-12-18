"""Measured comparison scenario using the common synthetic image."""
import asyncio
import csv
import hashlib
from time import perf_counter_ns

import httpx

from .app import session
from ..common import CENTRAL, FROZEN
from ..workload import DATE, _requests, image_fixture


def run_flow(log, args):
    data = image_fixture(args.seed)
    digest = hashlib.sha256(data).hexdigest()
    with (FROZEN / "prepared/val_select.csv").open(newline="", encoding="utf-8") as file:
        matched = next(row for row in csv.DictReader(file) if row["image_id"] == "783" and row["date"] == DATE)
    features = {key: int(matched[key]) for key in ("lag1", "lag2", "lag7", "weekday")}
    features["mean7"] = float(matched["mean7"])
    with httpx.Client(base_url=CENTRAL, timeout=30, trust_env=False) as client:
        begin = perf_counter_ns()

        def request(name, phase, method, path, **kwargs):
            with log.phase("E10", phase, architecture="centralized"):
                response = client.request(method, path, headers={"X-Lab4-Actor": name, "X-Lab4-Session": session(name)}, **kwargs)
                response.raise_for_status()
                return response

        buyer = "buyer-" + hashlib.sha256(log.args.run_id.encode()).hexdigest()[:20]
        image = request("owner", "register", "POST", "/images",
                        files={"file": ("sample.png", data, "image/png")}).json()["image_id"]
        request("owner", "sale", "PUT", f"/images/{image}/sale", json={"amount": 10**12})
        request(buyer, "buy", "POST", f"/images/{image}/buy")
        download = request(buyer, "full_download", "GET", f"/images/{image}/content")
        with log.phase("E10", "sha256", architecture="centralized", byte_count=len(download.content),
                       storage_source=download.headers["x-storage-source"]):
            if hashlib.sha256(download.content).hexdigest() != digest or download.headers["x-original-sha256"] != digest:
                raise RuntimeError("Centralized download verification failed")
        audit = request("operator", "ml_and_audit", "POST", f"/images/{image}/audit", json=features).json()
        checked = request("operator", "audit_verification", "GET", f"/audits/{audit['audit_id']}").json()
        if audit["sha256"] != checked["sha256"]:
            raise RuntimeError("Centralized audit verification failed")
        request("owner", "revoke", "DELETE", f"/images/{image}/access/{buyer}")
        denied = client.get(f"/images/{image}/content", headers={"X-Lab4-Actor": buyer, "X-Lab4-Session": session(buyer)})
        if denied.status_code != 403:
            raise RuntimeError("Revoked centralized access was not blocked")
        log.add("E10", phase="total", architecture="centralized", elapsed_ms=(perf_counter_ns()-begin)/1e6,
                flow_profile="shared",
                image_id=image, file_sha256=digest, audit_id=audit["audit_id"], revoked_http_status=denied.status_code)

def load(log, args):
    if args.mode != "ram":
        raise ValueError("Compare the same protected RAM download in both architectures")
    if args.series == "pilot" and (args.clients > 20 or args.seconds > 5 or args.minimum > 60):
        raise ValueError("Keep the load pilot short")
    data = image_fixture(args.seed)
    digest = hashlib.sha256(data).hexdigest()

    def headers(name):
        return {"X-Lab4-Actor": name, "X-Lab4-Session": session(name)}

    with httpx.Client(base_url=CENTRAL, timeout=30, trust_env=False) as client:
        response = client.post("/images", headers=headers("owner"),
                               files={"file": ("sample.png", data, "image/png")})
        response.raise_for_status()
        image = response.json()["image_id"]
        client.put(f"/images/{image}/sale", headers=headers("owner"), json={"amount": 10**12}).raise_for_status()
        users = [headers(f"load-{image}-{i}") for i in range(args.clients)]
        for identity in users:
            client.post(f"/images/{image}/buy", headers=identity).raise_for_status()
        client.get(f"/images/{image}/content", headers=users[0]).raise_for_status()
        warmed = client.get(f"/images/{image}/content", headers=users[0])
        if warmed.headers.get("x-storage-source") != "ram_cache" or hashlib.sha256(warmed.content).hexdigest() != digest:
            raise RuntimeError("The centralized RAM positive control failed")
    log.save("fixture.json", dict(image_id=image, architecture="centralized", byte_count=len(data), sha256=digest,
                                 warmup_seconds=args.warmup, min_duration_seconds=args.seconds,
                                 minimum_successes=args.minimum, clients=args.clients, mode=args.mode,
                                 mix={"download": 100}))
    asyncio.run(_requests(log, args, image, len(data), users, {}, centralized=True))
