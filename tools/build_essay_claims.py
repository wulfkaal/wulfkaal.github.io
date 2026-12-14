#!/usr/bin/env python3
"""Build deterministic essay-claims/ projections from essay-claims/all.jsonl.

Schema: kaal-essay-claim-v1 (review_status: staged_unreviewed, verified, attested).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List


SCHEMA_VERSION = "kaal-essay-claim-v1"
VALID_REVIEW_STATUSES = {"staged_unreviewed", "verified", "attested"}


def normalize_record(raw: Dict[str, Any]) -> Dict[str, Any]:
    byte_range = raw.get("byte_range")
    if byte_range is None and "byte_start" in raw and "byte_end" in raw:
        byte_range = [int(raw["byte_start"]), int(raw["byte_end"])]
    status = str(raw.get("review_status") or raw.get("status") or "staged_unreviewed").strip()
    return {
        "schema_version": SCHEMA_VERSION,
        "id": str(raw.get("id") or raw.get("claim_id") or "").strip(),
        "essay_slug": str(raw.get("essay_slug") or raw.get("slug") or "").strip(),
        "canonical_url": str(raw.get("canonical_url") or raw.get("source_url") or raw.get("url") or "").strip(),
        "quote_verbatim": str(raw.get("quote_verbatim") or raw.get("quote") or raw.get("text") or "").strip(),
        "byte_range": [int(byte_range[0]), int(byte_range[1])] if isinstance(byte_range, (list, tuple)) and len(byte_range) == 2 else [0, 0],
        "body_sha256": str(raw.get("body_sha256") or raw.get("source_sha256") or "").strip().lower(),
        "afmr_families": list(raw.get("afmr_families") or []),
        "related_scholarly_claims": list(raw.get("related_scholarly_claims") or raw.get("cites") or []),
        "review_status": status,
    }


def validate_record(rec: Dict[str, Any], line_no: int) -> List[str]:
    errs: List[str] = []
    if rec.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"line {line_no}: schema_version must be {SCHEMA_VERSION}")
    if not str(rec.get("id", "")).startswith("kaal:claim:blog-"):
        errs.append(f"line {line_no}: id must start with 'kaal:claim:blog-'")
    if not rec.get("essay_slug"):
        errs.append(f"line {line_no}: missing essay_slug")
    if not str(rec.get("canonical_url", "")).startswith("https://"):
        errs.append(f"line {line_no}: canonical_url must start with https://")
    if not rec.get("quote_verbatim"):
        errs.append(f"line {line_no}: empty quote_verbatim")
    br = rec.get("byte_range")
    if not (isinstance(br, list) and len(br) == 2 and all(isinstance(x, int) for x in br) and 0 <= br[0] < br[1]):
        errs.append(f"line {line_no}: invalid byte_range {br!r}")
    sha = str(rec.get("body_sha256", ""))
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        errs.append(f"line {line_no}: invalid body_sha256")
    if rec.get("review_status") not in VALID_REVIEW_STATUSES:
        errs.append(f"line {line_no}: invalid review_status {rec.get('review_status')!r}")
    return errs


def main() -> int:
    parser = argparse.ArgumentParser(description="Build essay-claims/index.json and per-essay projections")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--normalize-inplace", action="store_true")
    args = parser.parse_args()

    all_path = args.repo / "essay-claims" / "all.jsonl"
    if not all_path.is_file():
        raise SystemExit(f"Missing {all_path}")

    records: List[Dict[str, Any]] = []
    errors: List[str] = []
    for idx, line in enumerate(all_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        raw = json.loads(line)
        rec = normalize_record(raw) if args.normalize_inplace else raw
        errors.extend(validate_record(rec, idx))
        records.append(rec)

    if errors:
        for e in errors[:20]:
            print(f"ERROR: {e}")
        return 1

    if args.normalize_inplace:
        all_path.write_text(
            "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records),
            encoding="utf-8",
        )

    by_essay: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    status_counts: Dict[str, int] = defaultdict(int)
    afmr_counts: Dict[str, int] = defaultdict(int)
    for rec in records:
        by_essay[rec["essay_slug"]].append(rec)
        status_counts[rec["review_status"]] += 1
        for fam in rec.get("afmr_families", []):
            afmr_counts[fam] += 1

    out_dir = args.repo / "essay-claims" / "by-essay"
    out_dir.mkdir(parents=True, exist_ok=True)
    for slug, items in sorted(by_essay.items()):
        payload = {
            "schema_version": SCHEMA_VERSION,
            "essay_slug": slug,
            "count": len(items),
            "claims": items,
        }
        (out_dir / f"{slug}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    index_payload = {
        "schema_version": SCHEMA_VERSION,
        "count": len(records),
        "essays_covered": len(by_essay),
        "review_status_counts": dict(sorted(status_counts.items())),
        "afmr_family_counts": dict(sorted(afmr_counts.items())),
        "all_jsonl_sha256": hashlib.sha256(all_path.read_bytes()).hexdigest(),
        "essays": sorted(by_essay.keys()),
    }
    index_path = args.repo / "essay-claims" / "index.json"
    index_path.write_text(json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Built {index_path}: {len(records)} essay claims across {len(by_essay)} essays")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
