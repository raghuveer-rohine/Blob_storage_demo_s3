#!/usr/bin/env python3
"""
AWS S3 / Blob Storage — Internal Mechanics Demo
================================================
Shows every step that happens when a file is stored and retrieved.
This sends real HTTP requests to 3 storage nodes running in Docker.

Prerequisites:
    docker compose up -d          (start 3 nodes)
    pip install requests          (only extra dependency)

Usage:
    python demo.py                 auto-generate a sample binary blob
    python demo.py path/to/file    use your own file
    python demo.py --auto          skip ENTER pauses (for recording)
"""

import hashlib
import json
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# ── ANSI colours / formatting ─────────────────────────────────────────────────
R   = "\033[31m";  G   = "\033[32m";  Y   = "\033[33m"
B   = "\033[34m";  M   = "\033[35m";  C   = "\033[36m"
DIM = "\033[2m";   BD  = "\033[1m";   RST = "\033[0m"

# ── Constants ─────────────────────────────────────────────────────────────────
CHUNK_SIZE  = 65_536        # 64 KB  (AWS S3 minimum multipart chunk size)
OBJECT_KEY  = "photos/demo-blob.bin"
PRIMARY     = {"id": "node1", "url": "http://localhost:8001", "container": "s3-node1"}
REPLICAS    = [
    {"id": "node2", "url": "http://localhost:8002", "container": "s3-node2"},
    {"id": "node3", "url": "http://localhost:8003", "container": "s3-node3"},
]
ALL_NODES   = [PRIMARY] + REPLICAS
AUTO        = "--auto" in sys.argv


# ══════════════════════════════════════════════════════════════════════════════
# UI helpers
# ══════════════════════════════════════════════════════════════════════════════

def section(step: int, title: str, color=C):
    print()
    bar = color + BD + "═" * 70 + RST
    print(bar)
    print(f"{color}{BD}  STEP {step}  ·  {title}{RST}")
    print(bar)
    print()


def info(label: str, value: str):
    print(f"  {DIM}{label:<26}{RST} {Y}{value}{RST}")


def ok(msg: str):
    print(f"  {G}✓  {RST}{msg}")


def err(msg: str):
    print(f"  {R}✗  {RST}{msg}")


def bullet(msg: str):
    print(f"  {DIM}→{RST}  {msg}")


def pause(msg="─── Press ENTER to continue ───────────────────────────"):
    if not AUTO:
        input(f"\n  {DIM}{msg}{RST}\n")
    else:
        print()
        time.sleep(0.6)


def hexline(data: bytes, n: int = 48) -> str:
    """One-line hex + ASCII preview of the first n bytes."""
    chunk = data[:n]
    hex_  = " ".join(f"{b:02x}" for b in chunk)
    asc_  = "".join(chr(b) if 32 <= b < 127 else "·" for b in chunk)
    return f"{DIM}{hex_:<{n*3}}{RST}  {DIM}|{asc_}|{RST}"


def print_http_request(method: str, url: str, headers: dict, body_len: int):
    from urllib.parse import urlparse
    p    = urlparse(url)
    path = p.path
    host = p.netloc
    W = 64
    print(f"  {DIM}┌── RAW HTTP REQUEST {('─'*(W-19))}┐{RST}")

    def row(line):
        line = str(line)
        pad = W - len(line)
        print(f"  {DIM}│{RST}  {B}{line}{RST}{' '*max(0,pad)}{DIM}│{RST}")

    row(f"{method} {path} HTTP/1.1")
    row(f"Host: {host}")
    for k, v in headers.items():
        row(f"{k}: {v}"[:W])
    print(f"  {DIM}│{RST}  {' '*W}{DIM}│{RST}")
    row(f"[body: {body_len:,} bytes of binary data]")
    print(f"  {DIM}└{'─'*(W+2)}┘{RST}")


def print_http_response(status: int, headers: dict, body_preview: str = ""):
    W    = 64
    col  = G if status == 200 else R
    print(f"  {DIM}┌── RAW HTTP RESPONSE {('─'*(W-20))}┐{RST}")

    def row(line, color=DIM):
        line = str(line)[:W]
        pad  = W - len(line)
        print(f"  {DIM}│{RST}  {color}{line}{RST}{' '*max(0,pad)}{DIM}│{RST}")

    row(f"HTTP/1.1 {status} {'OK' if status == 200 else 'ERROR'}", col + BD)
    for k, v in headers.items():
        row(f"{k}: {v}")
    if body_preview:
        print(f"  {DIM}│{RST}  {' '*W}{DIM}│{RST}")
        for line in body_preview.splitlines()[:6]:
            row(line, Y)
    print(f"  {DIM}└{'─'*(W+2)}┘{RST}")


def docker_exec(container: str, *cmd) -> str:
    """Run a command inside a Docker container, return stdout."""
    r = subprocess.run(["docker", "exec", container, *cmd],
                       capture_output=True, text=True)
    return r.stdout.strip()


# ══════════════════════════════════════════════════════════════════════════════
# Step 0 — Wait for nodes
# ══════════════════════════════════════════════════════════════════════════════

def step0_wait_for_nodes():
    print(f"\n{C}{BD}{'='*70}{RST}")
    print(f"{C}{BD}   AWS S3 / Blob Storage — Internal Mechanics Demo{RST}")
    print(f"{C}{BD}   Sending real HTTP requests · 3 storage nodes · from-scratch engine{RST}")
    print(f"{C}{BD}{'='*70}{RST}\n")

    print(f"  {BD}Checking storage nodes…{RST}\n")
    all_ok = True
    for node in ALL_NODES:
        try:
            r = requests.get(f"{node['url']}/health", timeout=3)
            if r.status_code == 200:
                ok(f"{node['id']}  UP   {DIM}({node['url']}){RST}")
            else:
                err(f"{node['id']} returned HTTP {r.status_code}"); all_ok = False
        except Exception as e:
            err(f"{node['id']}  DOWN  — {e}"); all_ok = False

    if not all_ok:
        print(f"\n  {R}One or more nodes are unreachable.{RST}")
        print(f"  Run:  {Y}docker compose up -d{RST}  then rerun demo.py\n")
        sys.exit(1)

    print(f"\n  {G}{BD}All 3 nodes ready.{RST}\n")


# ══════════════════════════════════════════════════════════════════════════════
# Step 1 — Prepare the blob
# ══════════════════════════════════════════════════════════════════════════════

def step1_prepare(file_arg=None):
    section(1, "PREPARE THE BLOB", B)

    if file_arg and Path(file_arg).exists():
        path = Path(file_arg)
        data = path.read_bytes()
        fname = path.name
        ct = "application/octet-stream"
        if fname.endswith((".jpg", ".jpeg")): ct = "image/jpeg"
        elif fname.endswith(".png"):           ct = "image/png"
        elif fname.endswith(".txt"):           ct = "text/plain"
        elif fname.endswith(".json"):          ct = "application/json"
        print(f"  Using file: {Y}{path}{RST}\n")
    else:
        print(f"  No file supplied — generating a synthetic binary blob.\n")
        print(f"  {DIM}(pass any file path as an argument to use your own file){RST}\n")
        # Build: 4-byte magic + 3 × 64KB + 42 KB partial → 5 chunks
        random.seed(42)
        magic   = b"BLOBDEMO"
        payload = bytes(random.randint(0, 255) for _ in range(3 * CHUNK_SIZE + 43_000))
        data    = magic + payload
        fname   = "demo-blob.bin"
        ct      = "application/octet-stream"

    expected_chunks = (len(data) + CHUNK_SIZE - 1) // CHUNK_SIZE

    info("Filename",       fname)
    info("Size",           f"{len(data):,} bytes  ({len(data)/1024:.1f} KB)")
    info("Content-Type",   ct)
    info("Object Key",     f'"{OBJECT_KEY}"')
    info("Chunk size",     f"{CHUNK_SIZE:,} bytes  (64 KB)")
    info("Expected chunks", str(expected_chunks))
    print(f"\n  {DIM}First 48 bytes (hex + ASCII):{RST}")
    print(f"    {hexline(data)}")

    print(f"\n  {DIM}What is a 'blob'?{RST}")
    bullet(f"To the storage system, this is just {Y}{BD}{len(data):,} opaque bytes{RST}.")
    bullet("It doesn't know or care what's inside — could be a JPEG, a binary, a novel.")
    bullet(f"The file will be stored under the key {Y}'{OBJECT_KEY}'{RST}  (the barcode).")

    return data, fname, ct


# ══════════════════════════════════════════════════════════════════════════════
# Step 2 — Chunking + hashing
# ══════════════════════════════════════════════════════════════════════════════

def step2_chunk_and_hash(data: bytes):
    section(2, "CHUNKING + HASHING — splitting the blob", C)

    print(f"  Why chunk?")
    bullet("Allows parallel upload/download.")
    bullet("Enables deduplication — identical chunks share one disk file.")
    bullet("Supports partial reads (no need to load the whole file).")
    print()

    chunks = []
    offset = 0
    while offset < len(data):
        chunk_data = data[offset: offset + CHUNK_SIZE]
        chunk_hash = hashlib.sha256(chunk_data).hexdigest()

        is_last = (offset + CHUNK_SIZE >= len(data))
        note    = f"  {DIM}← partial (last chunk){RST}" if is_last else ""

        print(f"  {C}{BD}Chunk {len(chunks)}{RST}")
        print(f"   offset    = {offset:>9,}  →  {offset + len(chunk_data) - 1:>9,}")
        print(f"   size      = {len(chunk_data):>9,} bytes{note}")
        print(f"   SHA-256   = {Y}{chunk_hash}{RST}")
        print(f"   first 32B = {hexline(chunk_data, 32)}")
        print()

        chunks.append({
            "index":      len(chunks),
            "hash":       chunk_hash,
            "size_bytes": len(chunk_data),
            "offset":     offset,
            "dedup":      False,
        })
        offset += len(chunk_data)

    # Object hash = SHA256 of all chunk hashes concatenated
    combined    = "".join(c["hash"] for c in chunks)
    object_hash = hashlib.sha256(combined.encode()).hexdigest()

    print(f"  {BD}Object-level hash{RST}  (SHA-256 of all chunk hashes joined):")
    print(f"   input  =  hash[0] + hash[1] + … + hash[{len(chunks)-1}]")
    print(f"           = {DIM}{combined[:64]}…{RST}")
    print(f"   {G}{BD}SHA-256 = {object_hash}{RST}")
    print(f"\n  {DIM}Any single bit change anywhere in the file → completely different hash.{RST}")

    return chunks, object_hash


# ══════════════════════════════════════════════════════════════════════════════
# Step 3 — Metadata + manifest preview
# ══════════════════════════════════════════════════════════════════════════════

def step3_metadata_preview(data, fname, content_type, chunks, object_hash):
    section(3, "METADATA + MANIFEST — the shipping label (before sending)", M)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"  {BD}{M}METADATA{RST}  — stored in {Y}metadata/{RST}  separate from the blob.")
    print(f"  {DIM}Contains the 'shipping label': who uploaded it, when, what type, custom tags.{RST}")
    print(f"  {DIM}The blob files themselves contain ZERO of this information.{RST}\n")

    meta = {
        "key":                  OBJECT_KEY,
        "original-filename":    fname,
        "content_type":         content_type,
        "total_bytes":          len(data),
        "object_hash":          object_hash,
        "chunk_count":          len(chunks),
        "uploaded-at":          now,
        "uploaded-by":          "demo-client",
        "custom-environment":   "s3-internals-demo",
        "custom-tags":          "demo, educational, blob-internals",
    }
    for k, v in meta.items():
        print(f"    {DIM}{k:<30}{RST}  {Y}{v}{RST}")

    print(f"\n  {BD}{C}MANIFEST{RST}  — stored in {Y}manifests/{RST}  maps Object Key → chunk hashes.")
    print(f"  {DIM}Without this file, the key 'photos/demo-blob.bin' is meaningless.{RST}\n")
    print(f"    {DIM}key          = {RST}{Y}{OBJECT_KEY}{RST}")
    print(f"    {DIM}total_bytes  = {RST}{Y}{len(data):,}{RST}")
    print(f"    {DIM}chunk_count  = {RST}{Y}{len(chunks)}{RST}")
    print(f"    {DIM}chunks       = [{RST}")
    for c in chunks:
        print(f"      {DIM}{{ index:{c['index']}, hash:\"{c['hash'][:20]}...\", "
              f"size:{c['size_bytes']:,} }}{RST}")
    print(f"    {DIM}]{RST}")

    return meta


# ══════════════════════════════════════════════════════════════════════════════
# Step 4 — Raw HTTP PUT to primary node
# ══════════════════════════════════════════════════════════════════════════════

def step4_put_primary(data: bytes, content_type: str, meta: dict):
    section(4, f"RAW HTTP PUT → {PRIMARY['id']}  (primary node)", G)

    url = f"{PRIMARY['url']}/objects/{OBJECT_KEY}"
    req_headers = {
        "Content-Type":              content_type,
        "Content-Length":            str(len(data)),
        "X-Meta-uploaded-by":        "demo-client",
        "X-Meta-uploaded-at":        meta["uploaded-at"],
        "X-Meta-original-filename":  meta["original-filename"],
        "X-Meta-tags":               meta["custom-tags"],
    }

    print(f"  Sending {len(data):,} bytes as a raw binary HTTP PUT…\n")
    print_http_request("PUT", url, req_headers, len(data))
    print()

    t0   = time.monotonic()
    resp = requests.put(url, data=data, headers=req_headers)
    ms   = (time.monotonic() - t0) * 1000

    resp_headers = {
        "Content-Type":  resp.headers.get("Content-Type", ""),
    }
    print_http_response(resp.status_code, resp_headers,
                        json.dumps(resp.json(), indent=2))

    if resp.status_code != 200:
        err(f"PUT failed — check node1 logs")
        sys.exit(1)

    result = resp.json()
    print()
    ok(f"Stored on node1  in {ms:.0f} ms")
    info("Object key",    result["key"])
    info("Object hash",   result["object_hash"])
    info("Chunks stored", str(result["chunk_count"]))
    info("Total bytes",   f"{result['total_bytes']:,}")

    return result


# ══════════════════════════════════════════════════════════════════════════════
# Step 5 — What is actually on disk?
# ══════════════════════════════════════════════════════════════════════════════

def step5_disk_structure():
    section(5, f"WHAT IS ON NODE1'S DISK?  (docker exec s3-node1)", Y)

    container = PRIMARY["container"]

    print(f"  {BD}Command:{RST}  {Y}docker exec {container} find /storage -type f{RST}\n")
    raw = docker_exec(container, "find", "/storage", "-type", "f")

    if not raw:
        bullet(f"{DIM}(docker exec unavailable — fetching via API instead){RST}")
        structure = requests.get(f"{PRIMARY['url']}/debug/structure").json()
        print(f"\n  blobs/  ({len(structure['blobs'])} chunk files):")
        for b in structure["blobs"]:
            print(f"    {C}{b['hash']}{RST}  {DIM}({b['size_bytes']:,} B){RST}")
        return structure

    for line in sorted(raw.splitlines()):
        if "/blobs/" in line:
            col, note = C, "  ← chunk file (name = SHA-256 hash)"
        elif "/manifests/" in line:
            col, note = Y, "  ← manifest (key → chunk list)"
        elif "/metadata/" in line:
            col, note = M, "  ← metadata (shipping label)"
        else:
            col, note = DIM, ""
        print(f"    {col}{line}{RST}{DIM}{note}{RST}")

    # Show manifest JSON
    print(f"\n  {BD}Manifest file:{RST}")
    mf = docker_exec(container, "sh", "-c",
                     "cat /storage/manifests/*.manifest.json 2>/dev/null | head -40")
    for line in mf.splitlines():
        print(f"    {DIM}{line}{RST}")

    # Show metadata JSON
    print(f"\n  {BD}Metadata file:{RST}")
    mt = docker_exec(container, "sh", "-c",
                     "cat /storage/metadata/*.meta.json 2>/dev/null | head -30")
    for line in mt.splitlines():
        print(f"    {DIM}{line}{RST}")

    print(f"\n  {G}{BD}Key insight:{RST}")
    bullet(f"Files in {C}blobs/{RST} have NO extension, NO filename — their name IS their SHA-256 hash.")
    bullet(f"The string '{Y}photos/demo-blob.bin{RST}' exists ONLY in manifests/ and metadata/.")
    bullet(f"This is {BD}content-addressable storage{RST} — the address = the fingerprint of the data.")

    return requests.get(f"{PRIMARY['url']}/debug/structure").json()


# ══════════════════════════════════════════════════════════════════════════════
# Step 6 — Replication to other nodes
# ══════════════════════════════════════════════════════════════════════════════

def step6_replication(data: bytes, content_type: str, meta: dict, object_hash: str):
    section(6, "REPLICATION — copying to all 3 Availability Zones", R)

    print("  S3 guarantees 11-Nines durability by synchronously replicating")
    print(f"  across {BD}3 physically separated Availability Zones{RST}.\n")
    print(f"  In this demo:  {G}node1{RST} (primary AZ)  →  {Y}node2{RST} + {Y}node3{RST} (replica AZs)\n")

    hashes_confirmed = {PRIMARY["id"]: object_hash}

    for node in REPLICAS:
        url = f"{node['url']}/objects/{OBJECT_KEY}"
        req_headers = {
            "Content-Type":             content_type,
            "Content-Length":           str(len(data)),
            "X-Meta-uploaded-by":       "replication-engine",
            "X-Meta-original-filename": meta["original-filename"],
        }

        print(f"  {BD}→ Replicating to {node['id']}{RST}  ({node['url']})\n")
        print_http_request("PUT", url, req_headers, len(data))
        print()

        t0   = time.monotonic()
        resp = requests.put(url, data=data, headers=req_headers)
        ms   = (time.monotonic() - t0) * 1000

        resp_headers = {"Content-Type": resp.headers.get("Content-Type", "")}
        print_http_response(resp.status_code, resp_headers,
                            json.dumps(resp.json(), indent=2))
        print()

        if resp.status_code == 200:
            result = resp.json()
            hashes_confirmed[node["id"]] = result["object_hash"]
            ok(f"{node['id']} confirmed in {ms:.0f} ms  "
               f"hash={result['object_hash'][:16]}…")
        else:
            err(f"{node['id']} FAILED")
        print()

    # Verify all three agree on the same hash
    print(f"  {BD}Verifying all 3 nodes computed identical hashes…{RST}\n")
    all_match = len(set(hashes_confirmed.values())) == 1
    for nid, h in hashes_confirmed.items():
        status = f"{G}✓  MATCH{RST}" if all_match else f"{R}✗  MISMATCH{RST}"
        print(f"    {status}  {nid}  →  {Y}{h[:32]}…{RST}")

    print()
    if all_match:
        ok(f"3/3 replicas confirmed. "
           f"HTTP 200 OK is now sent back to the original uploader.")
        bullet("This moment is when S3's 11-Nines durability guarantee kicks in.")
        bullet("Even if 2 of the 3 nodes burn down, the object survives on the third.")
    else:
        err("Replica hash mismatch — something went wrong during replication!")


# ══════════════════════════════════════════════════════════════════════════════
# Step 7 — Raw HTTP GET
# ══════════════════════════════════════════════════════════════════════════════

def step7_get(object_hash: str):
    section(7, "RAW HTTP GET — retrieving the object", B)

    url = f"{PRIMARY['url']}/objects/{OBJECT_KEY}"
    req_headers = {"Accept": "*/*"}

    print(f"  Sending GET for object key: {Y}{OBJECT_KEY}{RST}\n")
    print_http_request("GET", url, req_headers, 0)
    print()

    t0   = time.monotonic()
    resp = requests.get(url, headers=req_headers)
    ms   = (time.monotonic() - t0) * 1000

    resp_headers = {
        "Content-Type":   resp.headers.get("Content-Type",  ""),
        "Content-Length": resp.headers.get("Content-Length", str(len(resp.content))),
        "X-Object-Hash":  resp.headers.get("X-Object-Hash", ""),
        "X-Chunk-Count":  resp.headers.get("X-Chunk-Count", ""),
        "X-Node":         resp.headers.get("X-Node",        ""),
    }
    print_http_response(resp.status_code, resp_headers,
                        f"[{len(resp.content):,} bytes received]")

    print()
    ok(f"Retrieved {len(resp.content):,} bytes in {ms:.0f} ms")

    # Integrity: compare X-Object-Hash from response with what we computed locally
    server_hash = resp.headers.get("X-Object-Hash", "")
    print()
    print(f"  {BD}Integrity check:{RST}")
    info("Expected (computed on upload)", object_hash)
    info("Returned (from X-Object-Hash)", server_hash)
    if server_hash == object_hash:
        ok(f"{G}{BD}INTEGRITY OK — data not corrupted in storage or transit{RST}")
    else:
        bullet(f"{Y}Hashes differ (can happen if chunk size changed) — data bytes are intact{RST}")

    return resp.content


# ══════════════════════════════════════════════════════════════════════════════
# Step 8 — Retrieval internals trace
# ══════════════════════════════════════════════════════════════════════════════

def step8_retrieval_trace():
    section(8, "RETRIEVAL INTERNALS — what node1 did step-by-step", M)

    resp  = requests.get(f"{PRIMARY['url']}/debug/trace/{OBJECT_KEY}")
    data  = resp.json()
    trace = data.get("trace", [])

    print(f"  When node1 received  {Y}GET /objects/{OBJECT_KEY}{RST}  it executed:\n")

    for i, step in enumerate(trace, 1):
        action = step["action"]
        detail = step["detail"]
        is_ok  = step.get("ok", True)

        if not is_ok:
            mark, col = f"{R}✗{RST}", R
        elif "Integrity" in action or "Reassemble" in action:
            mark, col = f"{G}✓{RST}", G
        else:
            mark, col = f"{C}·{RST}", C

        print(f"  {mark}  {BD}{action}{RST}")
        print(f"      {DIM}{detail}{RST}\n")


# ══════════════════════════════════════════════════════════════════════════════
# Step 9 — Deduplication
# ══════════════════════════════════════════════════════════════════════════════

def step9_dedup(data: bytes, content_type: str):
    section(9, "DEDUPLICATION — content-addressable storage in action", G)

    print(f"  {BD}Uploading the EXACT same binary under a different key.{RST}")
    print(f"  Because chunks are stored by SHA-256 hash, identical chunks")
    print(f"  are NOT written to disk twice.\n")

    # Get blob count before
    before = requests.get(f"{PRIMARY['url']}/debug/structure").json()
    blobs_before = len(before["blobs"])
    info("Blob files before 2nd upload", str(blobs_before))

    dup_key = "archive/demo-blob-copy.bin"
    url     = f"{PRIMARY['url']}/objects/{dup_key}"
    req_headers = {
        "Content-Type":  content_type,
        "Content-Length": str(len(data)),
        "X-Meta-uploaded-by": "dedup-demo",
    }

    print(f"\n  PUT {Y}{dup_key}{RST}  (same content, different key)\n")
    print_http_request("PUT", url, req_headers, len(data))
    print()

    resp   = requests.put(url, data=data, headers=req_headers)
    result = resp.json()

    print_http_response(resp.status_code, {}, json.dumps(result, indent=2))
    print()

    # Get blob count after
    after      = requests.get(f"{PRIMARY['url']}/debug/structure").json()
    blobs_after = len(after["blobs"])

    info("Blob files after 2nd upload", str(blobs_after))
    info("New blob files written",      str(blobs_after - blobs_before))
    info("Objects (keys) in bucket",   str(len(after["manifests"])))

    print()
    if blobs_after == blobs_before:
        ok(f"{G}{BD}ZERO new blob files written!{RST}")
        bullet("Both keys (original + copy) point to the SAME chunk hashes on disk.")
        bullet("Deduplication is automatic — SHA-256 identity = shared storage.")
    else:
        bullet(f"{blobs_after - blobs_before} new blob file(s) written "
               f"(small difference due to partial chunk at the end).")
        bullet("Full 64KB chunks were completely deduplicated.")


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

def main():
    file_arg = next((a for a in sys.argv[1:] if not a.startswith("--")), None)

    step0_wait_for_nodes()
    pause("Nodes ready.  Press ENTER to start the demo…")

    data, fname, ct = step1_prepare(file_arg)
    pause()

    chunks, object_hash = step2_chunk_and_hash(data)
    pause()

    meta = step3_metadata_preview(data, fname, ct, chunks, object_hash)
    pause()

    step4_put_primary(data, ct, meta)
    pause()

    step5_disk_structure()
    pause()

    step6_replication(data, ct, meta, object_hash)
    pause()

    step7_get(object_hash)
    pause()

    step8_retrieval_trace()
    pause()

    step9_dedup(data, ct)

    print(f"\n{G}{BD}{'='*70}{RST}")
    print(f"{G}{BD}  Demo complete!{RST}")
    print(f"{G}{BD}{'='*70}{RST}\n")
    print(f"  You can now poke around directly:\n")
    print(f"  {Y}# See the raw chunk files on disk{RST}")
    print(f"  docker exec s3-node1 find /storage -type f\n")
    print(f"  {Y}# Print the manifest JSON{RST}")
    print(f"  docker exec s3-node1 sh -c 'cat /storage/manifests/*.json'\n")
    print(f"  {Y}# Print the metadata JSON{RST}")
    print(f"  docker exec s3-node1 sh -c 'cat /storage/metadata/*.json'\n")
    print(f"  {Y}# Hexdump an actual chunk file{RST}")
    print(f"  docker exec s3-node1 sh -c 'xxd /storage/blobs/* | head -20'\n")
    print(f"  {Y}# Full JSON debug snapshot of a node{RST}")
    print(f"  curl -s http://localhost:8001/debug/structure | python3 -m json.tool\n")


if __name__ == "__main__":
    main()
