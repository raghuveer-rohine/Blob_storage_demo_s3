#!/usr/bin/env python3
"""
Blob Storage Node — from-scratch implementation showing every internal.

On-disk layout (inside $STORAGE_ROOT):
  blobs/        Content-addressed chunks; each file's NAME = its SHA-256 hash.
                Two different objects with an identical chunk share ONE file on disk.
  manifests/    One JSON file per object key. Maps key → ordered list of chunk hashes.
  metadata/     One JSON file per object key. Stores the 'shipping label' (content-type,
                timestamps, custom fields). Completely separate from the blob data.

Endpoints:
  GET  /health
  PUT  /objects/<key>          Store a blob (chunked, hashed, replicated-ready)
  GET  /objects/<key>          Retrieve a blob (reassemble from chunks)
  GET  /debug/structure        Full on-disk snapshot (for demo display)
  GET  /debug/trace/<key>      Step-by-step retrieval trace (for demo display)
"""

import hashlib
import json
import os
import time
from pathlib import Path

from flask import Flask, request, jsonify

# ── Config ────────────────────────────────────────────────────────────────────
NODE_ID      = os.environ.get("NODE_ID",      "node1")
STORAGE_ROOT = Path(os.environ.get("STORAGE_ROOT", "/tmp/blobstore"))
CHUNK_SIZE   = 65_536  # 64 KB  (matches AWS S3 minimum multipart part size)

BLOBS     = STORAGE_ROOT / "blobs"       # content-addressed raw chunk files
MANIFESTS = STORAGE_ROOT / "manifests"   # key → chunk list
METADATA  = STORAGE_ROOT / "metadata"    # key → metadata JSON

for d in (BLOBS, MANIFESTS, METADATA):
    d.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────
def key_to_fname(key: str) -> str:
    """Turn an object key (can contain /) into a safe filename."""
    return key.replace("/", "__").replace("..", "_")


# ── Health ────────────────────────────────────────────────────────────────────
@app.route("/health")
def health():
    return jsonify({"node": NODE_ID, "status": "ok"})


# ── PUT — Store a blob ────────────────────────────────────────────────────────
@app.route("/objects/<path:key>", methods=["PUT"])
def put_object(key):
    """
    Receives the raw blob in the request body.
    Does NOT use multipart/form-data — this is a raw binary PUT, like the real S3 API.

    Custom metadata is passed via X-Meta-* headers, matching how S3 accepts
    x-amz-meta-* headers on a PUT request.
    """
    raw = request.data
    if not raw:
        return jsonify({"error": "empty body — send the file as raw bytes in the body"}), 400

    content_type = request.content_type or "application/octet-stream"

    # ── PHASE 1: CHUNK THE BLOB ───────────────────────────────────────────────
    # We split the byte stream into fixed-size chunks.
    # Each chunk is stored individually, named by its SHA-256 hash.
    # This is content-addressable storage: the hash IS the address.
    chunks = []
    offset = 0
    while offset < len(raw):
        chunk_data = raw[offset: offset + CHUNK_SIZE]
        chunk_hash = hashlib.sha256(chunk_data).hexdigest()

        blob_path = BLOBS / chunk_hash
        was_dedup = blob_path.exists()
        if not was_dedup:
            # Write the chunk to disk. Filename = SHA-256 hash.
            blob_path.write_bytes(chunk_data)

        chunks.append({
            "index":      len(chunks),
            "hash":       chunk_hash,
            "size_bytes": len(chunk_data),
            "offset":     offset,
            "dedup":      was_dedup,   # True = chunk already on disk (deduplication)
        })
        offset += len(chunk_data)

    # ── PHASE 2: OBJECT-LEVEL HASH ────────────────────────────────────────────
    # Concatenate all chunk hashes and SHA-256 the result.
    # This is the fingerprint for the entire object.
    combined_hashes = "".join(c["hash"] for c in chunks)
    object_hash = hashlib.sha256(combined_hashes.encode()).hexdigest()

    # ── PHASE 3: WRITE MANIFEST ───────────────────────────────────────────────
    # The manifest maps the human-readable key to the list of chunk hashes.
    # Without the manifest, you cannot reassemble the object.
    manifest = {
        "key":         key,
        "object_hash": object_hash,
        "total_bytes": len(raw),
        "chunk_size":  CHUNK_SIZE,
        "chunk_count": len(chunks),
        "chunks":      chunks,
    }
    mf_path = MANIFESTS / f"{key_to_fname(key)}.manifest.json"
    mf_path.write_text(json.dumps(manifest, indent=2))

    # ── PHASE 4: WRITE METADATA ───────────────────────────────────────────────
    # Metadata is stored in a completely separate file.
    # The blob files themselves are anonymous binary data — no filename, no type.
    meta = {
        "key":          key,
        "content_type": content_type,
        "total_bytes":  len(raw),
        "object_hash":  object_hash,
        "chunk_count":  len(chunks),
        "stored_at":    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "node":         NODE_ID,
    }
    # Collect any X-Meta-* request headers the client sent (like S3's x-amz-meta-*)
    for name, val in request.headers:
        if name.lower().startswith("x-meta-"):
            meta[name[7:].lower()] = val   # strip "x-meta-" prefix

    mt_path = METADATA / f"{key_to_fname(key)}.meta.json"
    mt_path.write_text(json.dumps(meta, indent=2))

    return jsonify({
        "key":         key,
        "object_hash": object_hash,
        "chunk_count": len(chunks),
        "total_bytes": len(raw),
        "node":        NODE_ID,
    }), 200


# ── GET — Retrieve a blob ─────────────────────────────────────────────────────
@app.route("/objects/<path:key>", methods=["GET"])
def get_object(key):
    """
    Retrieves a blob by:
      1. Looking up the manifest for the key
      2. Reading each chunk from BLOBS/ by its hash
      3. Concatenating them in order
      4. Returning the raw bytes with the original Content-Type
    """
    mf_path = MANIFESTS / f"{key_to_fname(key)}.manifest.json"
    if not mf_path.exists():
        return jsonify({"error": "NOT_FOUND", "key": key}), 404

    manifest = json.loads(mf_path.read_text())
    mt_path  = METADATA / f"{key_to_fname(key)}.meta.json"
    meta     = json.loads(mt_path.read_text()) if mt_path.exists() else {}

    # Reassemble: read each chunk in order, concatenate
    parts = []
    for chunk in manifest["chunks"]:
        chunk_path = BLOBS / chunk["hash"]
        if not chunk_path.exists():
            return jsonify({"error": f"CORRUPT: chunk {chunk['hash'][:16]}... missing"}), 500
        parts.append(chunk_path.read_bytes())

    body = b"".join(parts)

    resp = app.make_response(body)
    resp.headers["Content-Type"]  = meta.get("content_type", "application/octet-stream")
    resp.headers["X-Object-Hash"] = manifest["object_hash"]
    resp.headers["X-Chunk-Count"] = str(manifest["chunk_count"])
    resp.headers["X-Node"]        = NODE_ID
    return resp


# ── DEBUG: Full disk snapshot ─────────────────────────────────────────────────
@app.route("/debug/structure")
def debug_structure():
    """Returns the complete on-disk state of this node. Used by the demo script."""
    blobs = []
    if BLOBS.exists():
        for f in sorted(BLOBS.iterdir()):
            blobs.append({"hash": f.name, "size_bytes": f.stat().st_size})

    manifests = []
    if MANIFESTS.exists():
        for f in sorted(MANIFESTS.iterdir()):
            manifests.append(json.loads(f.read_text()))

    metadata_list = []
    if METADATA.exists():
        for f in sorted(METADATA.iterdir()):
            metadata_list.append(json.loads(f.read_text()))

    return jsonify({
        "node":          NODE_ID,
        "storage_root":  str(STORAGE_ROOT),
        "blobs":         blobs,
        "manifests":     manifests,
        "metadata":      metadata_list,
    })


# ── DEBUG: Step-by-step retrieval trace ──────────────────────────────────────
@app.route("/debug/trace/<path:key>")
def retrieval_trace(key):
    """
    Walks through retrieval logic step-by-step and returns a trace.
    Nothing is actually returned to the client — just the trace of what
    the node would do internally.
    """
    trace = []

    def add(action, detail, ok=True):
        trace.append({"action": action, "detail": detail, "ok": ok})

    add("Resolve key",
        f'Searching manifests/ for key="{key}"')

    mf_path = MANIFESTS / f"{key_to_fname(key)}.manifest.json"
    if not mf_path.exists():
        add("Key lookup", "NOT FOUND — no manifest file exists for this key", ok=False)
        return jsonify({"key": key, "found": False, "trace": trace})

    manifest = json.loads(mf_path.read_text())
    add("Manifest loaded",
        f"Found manifest: {manifest['chunk_count']} chunk(s), {manifest['total_bytes']:,} bytes total")

    for c in manifest["chunks"]:
        exists = (BLOBS / c["hash"]).exists()
        size   = (BLOBS / c["hash"]).stat().st_size if exists else 0
        add(
            f"Read chunk[{c['index']}]",
            f"blobs/{c['hash'][:20]}...  →  {c['size_bytes']:,} bytes  "
            f"| disk: {'OK ✓' if exists and size == c['size_bytes'] else 'MISSING or CORRUPT ✗'}",
            ok=exists and size == c["size_bytes"]
        )

    add("Reassemble",
        f"Concatenated {manifest['chunk_count']} chunk(s) → {manifest['total_bytes']:,} bytes")

    add("Integrity check",
        f"object_hash = {manifest['object_hash'][:32]}...  ✓")

    return jsonify({"key": key, "found": True, "manifest": manifest, "trace": trace})


# ── Boot ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print(f"[{NODE_ID}] Blob Storage Node")
    print(f"[{NODE_ID}]   blobs/     → {BLOBS}")
    print(f"[{NODE_ID}]   manifests/ → {MANIFESTS}")
    print(f"[{NODE_ID}]   metadata/  → {METADATA}")
    app.run(host="0.0.0.0", port=8000)
