"""Minimal IPFS Kubo HTTP RPC client using httpx."""

from __future__ import annotations

import httpx

DEFAULT_IPFS_API_URL = "http://127.0.0.1:5001/api/v0"


class IpfsError(RuntimeError):
    """Raised when IPFS Kubo RPC is unreachable or returns an error."""


def _endpoint(api_url: str, path: str) -> str:
    return f"{api_url.rstrip('/')}/{path.lstrip('/')}"


def ipfs_version(api_url: str = DEFAULT_IPFS_API_URL, timeout: float = 5.0) -> str:
    """Query the local Kubo node version via POST /api/v0/version."""
    try:
        response = httpx.post(_endpoint(api_url, "version"), timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        return str(payload["Version"])
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise IpfsError(f"Failed to query IPFS version at {api_url}: {exc}") from exc


def ipfs_add_and_pin(
    encrypted_bytes: bytes,
    api_url: str = DEFAULT_IPFS_API_URL,
    filename: str = "image.enc",
    timeout: float = 10.0,
) -> str:
    """Upload encrypted bytes to Kubo with pinning enabled and return the CID."""
    if not encrypted_bytes:
        raise ValueError("encrypted_bytes must not be empty")
    try:
        response = httpx.post(
            _endpoint(api_url, "add"),
            params={"pin": "true", "cid-version": "1"},
            files={"file": (filename, encrypted_bytes, "application/octet-stream")},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        cid = str(payload["Hash"])
        if not cid:
            raise IpfsError("Kubo returned an empty CID")
        return cid
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise IpfsError(f"Failed to add encrypted object to IPFS at {api_url}: {exc}") from exc


def ipfs_is_pinned(
    cid: str,
    api_url: str = DEFAULT_IPFS_API_URL,
    timeout: float = 5.0,
) -> bool:
    """Verify whether a CID is pinned in the local Kubo node."""
    try:
        response = httpx.post(
            _endpoint(api_url, "pin/ls"),
            params={"arg": cid, "type": "all"},
            timeout=timeout,
        )
        if response.status_code == 500:
            return False
        response.raise_for_status()
        payload = response.json()
        return cid in payload.get("Keys", {})
    except (httpx.HTTPError, ValueError) as exc:
        raise IpfsError(f"Failed to inspect pin status for {cid}: {exc}") from exc


def ipfs_cat(
    cid: str,
    api_url: str = DEFAULT_IPFS_API_URL,
    timeout: float = 10.0,
) -> bytes:
    """Fetch raw encrypted bytes for a CID from Kubo via POST /api/v0/cat."""
    if not cid:
        raise ValueError("cid must not be empty")
    try:
        response = httpx.post(
            _endpoint(api_url, "cat"),
            params={"arg": cid},
            timeout=timeout,
        )
        response.raise_for_status()
        return response.content
    except httpx.HTTPError as exc:
        raise IpfsError(f"Failed to fetch CID {cid} from IPFS at {api_url}: {exc}") from exc
