#!/usr/bin/env python3
"""Verify essay-claims/all.jsonl, essay-claims/index.json, byte-range quotes, source bindings, and scholarly isolation.

When --essay-bodies-dir contains `<essay_slug>.txt` (or `<essay_slug>.md`),
verifies SHA-256(body_bytes) == body_sha256 and
body_bytes[start:end].decode('utf-8') == quote_verbatim.
Fails closed if claims/all.jsonl is missing, if an essay claim does not bind to
a matching essays-src/<slug>.json record, or if --require-bodies is set and any
essay body file is missing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional, Set

from build_essay_claims import validate_record


def _norm_url(url: str) -> str:
    return url.strip().rstrip("/").lower()


def _find_body_file(bodies_dir: Optional[Path], slug: str) -> Optional[Path]:
    if bodies_dir is None or not bodies_dir.is_dir():
        return None
    for ext in (".txt", ".md", ".html"):
        candidate = bodies_dir / f"{slug}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _load_essay_sources(essays_src_dir: Path) -> Dict[str, Dict[str, Any]]:
    sources: Dict[str, Dict[str, Any]] = {}
    if not essays_src_dir.is_dir():
        return sources
    for ef in sorted(essays_src_dir.glob("*.json")):
        data = json.loads(ef.read_text(encoding="utf-8"))
        slug = str(data.get("slug") or ef.stem).strip()
        sources[slug] = data
        sources[ef.stem] = data
    return sources


def main() -> int:
    parser = argparse.ArgumentParser(description="Check essay-claims/ invariants, byte ranges, and scholarly isolation")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--essay-bodies-dir", type=Path, default=None, help="Directory holding fetched essay body bytes")
    parser.add_argument("--require-bodies", action="store_true", help="Fail closed if any essay body file is missing")
    args = parser.parse_args()

    all_path = args.repo / "essay-claims" / "all.jsonl"
    index_path = args.repo / "essay-claims" / "index.json"
    scholarly_path = args.repo / "claims" / "all.jsonl"
    essays_src_dir = args.repo / "essays-src"
    bodies_dir = args.essay_bodies_dir or (args.repo / "private" / "essay-bodies")

    if not all_path.is_file() or not index_path.is_file():
        print("FAIL: missing essay-claims/all.jsonl or essay-claims/index.json")
        return 1

    if not scholarly_path.is_file():
        print("FAIL: missing scholarly baseline claims/all.jsonl (cannot verify collision isolation)")
        return 1

    scholarly_ids: Set[str] = set()
    for line in scholarly_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            cid = rec.get("id") or rec.get("claim_id")
            if cid:
                scholarly_ids.add(str(cid))

    if not scholarly_ids:
        print("FAIL: claims/all.jsonl contains zero scholarly claim IDs")
        return 1

    essay_sources = _load_essay_sources(essays_src_dir)
    if not essay_sources:
        print("FAIL: missing or empty essays-src/ directory (cannot verify essay source bindings)")
        return 1

    body_cache: Dict[str, Optional[bytes]] = {}
    seen_ids: Set[str] = set()
    slugs: Set[str] = set()
    errors = []
    count = 0
    byte_verified = 0

    for idx, line in enumerate(all_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        rec = json.loads(line)
        errors.extend(validate_record(rec, idx))
        cid = str(rec.get("id", ""))
        slug = str(rec.get("essay_slug", ""))
        if cid in seen_ids:
            errors.append(f"line {idx}: duplicate essay claim id {cid}")
        if cid in scholarly_ids:
            errors.append(f"line {idx}: collision with scholarly claims/all.jsonl id {cid}")
        seen_ids.add(cid)
        slugs.add(slug)
        count += 1

        src_meta = essay_sources.get(slug)
        if src_meta is None:
            errors.append(f"line {idx}: essay_slug {slug} has no matching essays-src/*.json record")
        else:
            src_url = str(src_meta.get("canonical_url", "")).strip()
            claim_url = str(rec.get("canonical_url") or rec.get("source_url") or "").strip()
            if not src_url or not claim_url:
                errors.append(f"line {idx}: missing canonical_url/source_url binding for {slug}")
            elif _norm_url(src_url) != _norm_url(claim_url):
                errors.append(f"line {idx}: claim URL {claim_url} mismatches essays-src canonical_url {src_url}")
            src_body_sha = str(src_meta.get("body_sha256", "")).strip()
            claim_body_sha = str(rec.get("body_sha256", "")).strip()
            hex64_ok = lambda s: len(s) == 64 and all(c in "0123456789abcdef" for c in s)
            if not hex64_ok(claim_body_sha):
                errors.append(f"line {idx}: missing or invalid lowercase 64-hex claim body_sha256 for {slug}")
            if not hex64_ok(src_body_sha):
                errors.append(f"line {idx}: missing or invalid lowercase 64-hex essays-src body_sha256 for {slug}")
            elif hex64_ok(claim_body_sha) and src_body_sha != claim_body_sha:
                errors.append(f"line {idx}: claim body_sha256 mismatches essays-src body_sha256 for {slug}")

        if slug not in body_cache:
            bf = _find_body_file(bodies_dir, slug)
            body_cache[slug] = bf.read_bytes() if bf is not None else None

        body_bytes = body_cache[slug]
        if body_bytes is None:
            if args.require_bodies:
                errors.append(f"line {idx}: missing essay body file for {slug} in {bodies_dir}")
        else:
            actual_body_sha = hashlib.sha256(body_bytes).hexdigest()
            if actual_body_sha != rec.get("body_sha256"):
                errors.append(f"line {idx}: body_sha256 mismatch for {slug}")
            start, end = rec["byte_range"]
            if end > len(body_bytes):
                errors.append(f"line {idx}: byte_range [{start}, {end}) exceeds body length {len(body_bytes)}")
            else:
                extracted = body_bytes[start:end].decode("utf-8", errors="replace")
                if extracted != rec["quote_verbatim"]:
                    errors.append(f"line {idx}: quote_verbatim does not match body_bytes[{start}:{end}]")
                else:
                    byte_verified += 1

    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    if index_data.get("count") != count:
        errors.append(f"index count mismatch: index={index_data.get('count')} vs all.jsonl={count}")
    if index_data.get("essays_covered") != len(slugs):
        errors.append(f"essays_covered mismatch: index={index_data.get('essays_covered')} vs actual={len(slugs)}")
    actual_sha = hashlib.sha256(all_path.read_bytes()).hexdigest()
    if index_data.get("all_jsonl_sha256") != actual_sha:
        errors.append("index all_jsonl_sha256 mismatch")

    if errors:
        for e in errors[:25]:
            print(f"FAIL: {e}")
        return 1

    print(
        f"PASS: {count} essay claims across {len(slugs)} essays verified "
        f"(byte_verified={byte_verified}/{count}); 0 collisions with {len(scholarly_ids)} scholarly claims"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
