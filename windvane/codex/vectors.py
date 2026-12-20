"""Optional local vectors for replaceable, redacted Codex previews."""

import base64
import hashlib
import json
import math
from pathlib import Path
import struct

from windvane import atomic, semantic
from windvane.mining import sources
from windvane.privacy import redact
from windvane.semantic.config import embed_signature


def _path(directory: Path, sid: str):
    from windvane.mining.search import codex_preview_path

    preview = codex_preview_path(directory, sid)
    if preview:
        file = preview.with_suffix(".vectors")
        if not file.is_symlink():
            return file
    return None


def _key(row):
    text = redact(row["preview"])
    return f"{row['msg_offset']}:" + hashlib.sha256(text.encode()).hexdigest()


def _load(file, meta, signature):
    try:
        data = json.loads(file.read_bytes())
        if data["revision"] == meta["revision"] and data["model"] == signature:
            return data
    except (KeyError, OSError, TypeError, ValueError, RecursionError):
        pass
    return {}


def _pack(rows, vectors):
    if not vectors or len(vectors) != len(rows):
        return {}
    dim = len(vectors[0])
    if not 0 < dim <= 16384:
        return {}
    chunks = {}
    for row, vector in zip(rows, vectors):
        if len(vector) != dim or not all(math.isfinite(v) for v in vector):
            return {}
        raw = struct.pack(f"<{dim}e", *vector)
        chunks[_key(row)] = base64.b64encode(raw).decode("ascii")
    return chunks


def build(directory: Path, project: str, index) -> int:
    """Publish a whole revision or none. The shared Claude shards stay append-only."""
    from windvane.daemon import embed_batch_via_server
    from windvane.mining.search import _codex_previews

    if not semantic.enabled():
        return 0
    written = 0
    signature = embed_signature()
    for sid, meta in index.sessions.items():
        if meta.get("source") != "codex" or sid != meta.get("session_id"):
            continue
        try:
            file = _path(directory, sid)
            if not file:
                continue
            rows = _codex_previews(directory, meta, project)
            if not rows:
                continue
            old = _load(file, meta, signature).get("vectors")
            if isinstance(old, dict) and old.keys() == {_key(r) for r in rows}:
                continue
            vectors = []
            for n in range(0, len(rows), 128):
                batch = [redact(r["preview"]) for r in rows[n:n + 128]]
                encoded = embed_batch_via_server(batch)
                if len(encoded) != len(batch):
                    break
                vectors.extend(encoded)
            chunks = _pack(rows, vectors)
            if chunks and sources.belongs(meta, project) and embed_signature() == signature:
                atomic.write_json(file, dict(model=signature, revision=meta["revision"], vectors=chunks))
                written += len(rows)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, OverflowError, struct.error):
            continue
    return written


def score(loaded, chunks, project, query, scores, query_vector):
    """Match by source revision and preview identity even for a filtered search."""
    from windvane.daemon import embed_via_server

    if not loaded.codex or not loaded.codex_directory or not semantic.enabled():
        return
    by_sid = {}
    for pos, row in enumerate(chunks):
        sid = row.get("session_id")
        if sid in loaded.codex:
            by_sid.setdefault(sid, []).append((pos, row))
    signature = embed_signature()
    for sid, items in by_sid.items():
        meta = loaded.codex[sid]
        file = _path(loaded.codex_directory, sid)
        if not file or not file.is_file() or not sources.belongs(meta, project):
            continue
        vectors = _load(file, meta, signature).get("vectors")
        if not isinstance(vectors, dict):
            continue
        if not query_vector:
            query_vector = embed_via_server(query)
        if not query_vector or not all(math.isfinite(x) for x in query_vector):
            return
        unpack = struct.Struct(f"<{len(query_vector)}e")
        for pos, row in items:
            try:
                vector = unpack.unpack(base64.b64decode(vectors[_key(row)], validate=True))
                value = sum(a * b for a, b in zip(vector, query_vector))
                if math.isfinite(value):
                    scores[pos] = value
            except (KeyError, ValueError, TypeError, struct.error):
                continue
