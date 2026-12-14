#!/usr/bin/env python3
"""Enforce scholarly PDF-coverage invariant, sitemap-backed essay census, and essay schema hygiene.

Checks:
  1. Requires `papers.json` to be a JSON object with a `works` list and verifies
     strict work-level identity and digest parity between `papers.json::works`
     and `claims/all.jsonl`.
  2. Parses the XML sitemap (`--sitemap`) and enforces strict census invariants
     (including exact-count pins) in the process exit code.
  3. Fails closed if any `essays-src/*.json` file lacks exact (unstripped)
     `schema_version == "kaal-essay-source-v1"`, lacks `canonical_url`, or
     duplicates a canonical URL.
"""

from __future__ import annotations

import argparse
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

BLOG_URL_RE = re.compile(r"^https?://(?:www\.)?wulfkaal\.com/\d{4}/\d{2}/\d{2}/[^/]+/?$", re.IGNORECASE)
EXPECTED_ESSAY_SCHEMA = "kaal-essay-source-v1"


def _extract_works_list(papers_raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(papers_raw, dict) or not isinstance(papers_raw.get("works"), list):
        raise ValueError("papers.json must be a JSON object with a 'works' list")
    return papers_raw["works"]


SHA256_LOWER_RE = re.compile(r"^[0-9a-f]{64}$")
DIGEST_FIELDS = ("pdf_sha256", "source_sha256", "sha256")
PDF_LOCATOR_FIELDS = ("pdf_raw_url", "filename", "pdf_url", "pdf_path", "pdf", "local_pdf", "source_pdf")


def _inspect_pdf_metadata(work: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    populated: List[Tuple[str, str]] = []
    for key in DIGEST_FIELDS:
        if key not in work or work.get(key) is None:
            continue
        val = work.get(key)
        if not isinstance(val, str):
            return "", f"non_string_digest:{key}"
        if val == "":
            continue
        if not SHA256_LOWER_RE.match(val):
            return "", f"invalid_lowercase_sha256:{key}"
        populated.append((key, val))
    unique_digests = {v for _, v in populated}
    if len(unique_digests) > 1:
        return "", "conflicting_digest_aliases"
    digest = populated[0][1] if populated else ""
    has_locator = any(isinstance(work.get(k), str) and work.get(k).strip() for k in PDF_LOCATOR_FIELDS) or (
        work.get("has_pdf") is True
    )
    if has_locator and not digest:
        return "", "pdf_locator_without_digest"
    if digest and not has_locator:
        return "", "digest_without_pdf_locator"
    return digest, None


def _pdf_digest(work: Dict[str, Any]) -> str:
    digest, err = _inspect_pdf_metadata(work)
    return "" if err else digest


def _has_pdf(work: Dict[str, Any]) -> bool:
    digest, err = _inspect_pdf_metadata(work)
    return bool(digest) and err is None


def _norm_work_id(raw: Any) -> str:
    if isinstance(raw, int):
        return str(raw)
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if ":" in s:
        s = s.rsplit(":", 1)[-1].strip()
    if s.lower().startswith("ssrn-"):
        s = s[5:]
    return s


SSRN_URL_RE = re.compile(r"abstract(?:_id)?=(\d+)", re.IGNORECASE)


def _work_id_set(work: Dict[str, Any]) -> Set[str]:
    keys: Set[str] = set()
    for field in ("ssrn_id", "related_ssrn_id", "ssrn", "work_id", "id", "canonical_id", "alias_ssrn_id", "slug"):
        norm = _norm_work_id(work.get(field))
        if norm:
            keys.add(norm)
    for url_field in ("ssrn_url", "url", "canonical_url"):
        val = work.get(url_field)
        if isinstance(val, str):
            m = SSRN_URL_RE.search(val)
            if m:
                keys.add(m.group(1))
    for list_field in ("aliases", "ssrn_aliases", "alternate_ids"):
        aliases = work.get(list_field)
        if isinstance(aliases, list):
            for a in aliases:
                norm = _norm_work_id(a)
                if norm:
                    keys.add(norm)
    return keys


def _norm_url(url: str) -> str:
    return url.strip().rstrip("/").lower()


def _parse_sitemap_xml(sitemap_path: Path) -> Set[str]:
    urls: Set[str] = set()
    tree = ET.parse(sitemap_path)
    root = tree.getroot()
    for elem in root.iter():
        if elem.tag.endswith("loc") and elem.text:
            loc = elem.text.strip()
            if BLOG_URL_RE.match(loc):
                urls.add(_norm_url(loc))
    return urls


def _verify_claims_membership(repo: Path, with_pdf: List[Dict[str, Any]]) -> Dict[str, Any]:
    claims_path = repo / "claims" / "all.jsonl"
    if not claims_path.is_file():
        return {
            "ok": False,
            "error": "missing claims/all.jsonl",
            "matched_works": 0,
            "expected_pdf_works": len(with_pdf),
            "unmatched_claim_refs": [],
            "digest_mismatches": [],
        }

    SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
    work_ids_list: List[Set[str]] = [_work_id_set(w) for w in with_pdf]
    work_digests: List[str] = [_pdf_digest(w) for w in with_pdf]

    matched_work_indices: Set[int] = set()
    unmatched_work_ids: Set[str] = set()
    conflicting_claim_refs: List[str] = []
    digest_mismatches: List[str] = []
    rows_without_work_id = 0

    for line_no, line in enumerate(claims_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        src = row.get("source") if isinstance(row.get("source"), dict) else {}

        claim_ids: Set[str] = set()
        primary_wid = ""
        for container in (src, row):
            for field in ("work_id", "ssrn_id", "paper_id"):
                norm = _norm_work_id(container.get(field))
                if norm:
                    claim_ids.add(norm)
                    if not primary_wid:
                        primary_wid = norm
            for url_field in ("ssrn_url", "canonical_url"):
                val = container.get(url_field)
                if isinstance(val, str):
                    m = SSRN_URL_RE.search(val)
                    if m:
                        claim_ids.add(m.group(1))

        claim_digest = ""
        for container in (src, row):
            for field in ("source_sha256", "pdf_sha256", "sha256"):
                val = container.get(field)
                if isinstance(val, str) and val != "":
                    claim_digest = val
                    break
            if claim_digest:
                break

        if not claim_ids:
            rows_without_work_id += 1
            continue

        matched_indices = [idx for idx, wids in enumerate(work_ids_list) if claim_ids & wids]
        if len(matched_indices) == 0:
            unmatched_work_ids.add(primary_wid or f"line:{line_no}")
        elif len(matched_indices) > 1:
            conflicting_claim_refs.append(f"line:{line_no}:{primary_wid}")
        else:
            matched_idx = matched_indices[0]
            matched_work_indices.add(matched_idx)
            expected_digest = work_digests[matched_idx]
            if (
                not SHA256_HEX_RE.match(expected_digest)
                or not SHA256_HEX_RE.match(claim_digest)
                or claim_digest != expected_digest
            ):
                digest_mismatches.append(f"line:{line_no}:{primary_wid}")

    return {
        "ok": (
            len(matched_work_indices) == len(with_pdf)
            and len(unmatched_work_ids) == 0
            and len(conflicting_claim_refs) == 0
            and len(digest_mismatches) == 0
            and rows_without_work_id == 0
        ),
        "matched_works": len(matched_work_indices),
        "expected_pdf_works": len(with_pdf),
        "rows_without_work_id": rows_without_work_id,
        "unmatched_claim_refs": sorted(unmatched_work_ids)[:10],
        "conflicting_claim_refs": conflicting_claim_refs[:10],
        "digest_mismatches": digest_mismatches[:10],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify scholarly PDF coverage, sitemap-backed essay census, and essays-src schema hygiene"
    )
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--sitemap", type=Path, required=True, help="Path to cached wulfkaal.com XML sitemap")
    parser.add_argument("--expected-sitemap-essays", type=int, default=170)
    parser.add_argument("--expected-covered", type=int, default=9)
    parser.add_argument("--expected-uncovered", type=int, default=161)
    parser.add_argument("--expected-outside-sitemap", type=int, default=1)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    claims_idx = json.loads((args.repo / "claims" / "index.json").read_text(encoding="utf-8"))
    papers_raw = json.loads((args.repo / "papers.json").read_text(encoding="utf-8"))
    works = _extract_works_list(papers_raw)

    works_covered = int(claims_idx.get("works_covered", -1))
    with_pdf: List[Dict[str, Any]] = []
    without_pdf: List[Any] = []
    invalid_pdf_metadata: List[str] = []
    for w in works:
        wid = w.get("id") or w.get("ssrn_id") or w.get("slug") or w.get("title") or "unknown"
        digest, err = _inspect_pdf_metadata(w)
        if err is not None:
            invalid_pdf_metadata.append(f"{wid}:{err}")
        elif digest:
            with_pdf.append(w)
        else:
            without_pdf.append(wid)
    membership = _verify_claims_membership(args.repo, with_pdf)
    pdf_ok = (
        len(works) > 0
        and len(with_pdf) > 0
        and len(invalid_pdf_metadata) == 0
        and works_covered == len(with_pdf)
        and membership["ok"]
    )

    essays_src_dir = args.repo / "essays-src"
    essays_src_urls: Set[str] = set()
    invalid_schema_version: List[str] = []
    missing_canonical_url: List[str] = []
    duplicate_canonical_urls: List[str] = []
    essays_src_files = sorted(essays_src_dir.glob("*.json")) if essays_src_dir.is_dir() else []
    for ef in essays_src_files:
        data = json.loads(ef.read_text(encoding="utf-8"))
        raw_schema = data.get("schema_version")
        if not isinstance(raw_schema, str) or raw_schema != EXPECTED_ESSAY_SCHEMA:
            invalid_schema_version.append(ef.name)
        canonical = str(data.get("canonical_url", "")).strip()
        if canonical:
            norm = _norm_url(canonical)
            if norm in essays_src_urls:
                duplicate_canonical_urls.append(ef.name)
            essays_src_urls.add(norm)
        else:
            missing_canonical_url.append(ef.name)

    essays_schema_ok = (
        len(essays_src_files) > 0
        and len(invalid_schema_version) == 0
        and len(missing_canonical_url) == 0
        and len(duplicate_canonical_urls) == 0
    )

    sitemap_urls: Set[str] = set()
    sitemap_source = str(args.sitemap)
    if args.sitemap.is_file():
        sitemap_urls = _parse_sitemap_xml(args.sitemap)
    else:
        sitemap_source = f"missing:{args.sitemap}"

    in_sitemap_covered = sorted(sitemap_urls & essays_src_urls)
    in_sitemap_uncovered = sorted(sitemap_urls - essays_src_urls)
    outside_sitemap = sorted(essays_src_urls - sitemap_urls)

    census_pin_errors: List[str] = []
    if len(sitemap_urls) != args.expected_sitemap_essays:
        census_pin_errors.append(f"sitemap_essays_total={len(sitemap_urls)} != expected {args.expected_sitemap_essays}")
    if len(in_sitemap_covered) != args.expected_covered:
        census_pin_errors.append(f"sitemap_essays_covered={len(in_sitemap_covered)} != expected {args.expected_covered}")
    if len(in_sitemap_uncovered) != args.expected_uncovered:
        census_pin_errors.append(f"sitemap_essays_uncovered={len(in_sitemap_uncovered)} != expected {args.expected_uncovered}")
    if len(outside_sitemap) != args.expected_outside_sitemap:
        census_pin_errors.append(f"outside_sitemap={len(outside_sitemap)} != expected {args.expected_outside_sitemap}")

    essay_census_ok = (
        args.sitemap.is_file()
        and len(sitemap_urls) > 0
        and len(in_sitemap_covered) > 0
        and len(census_pin_errors) == 0
    )

    essay_claims_idx_path = args.repo / "essay-claims" / "index.json"
    essay_claims_count = 0
    if essay_claims_idx_path.is_file():
        essay_claims_count = int(json.loads(essay_claims_idx_path.read_text(encoding="utf-8")).get("count", 0))

    all_ok = pdf_ok and essay_census_ok and essays_schema_ok

    report: Dict[str, Any] = {
        "all_invariants_ok": all_ok,
        "papers_total": len(works),
        "works_with_source_pdf": len(with_pdf),
        "works_covered_in_claims_index": works_covered,
        "claims_membership": membership,
        "no_source_pdf_excluded_count": len(without_pdf),
        "no_source_pdf_excluded": without_pdf,
        "invalid_pdf_metadata": invalid_pdf_metadata,
        "pdf_coverage_invariant_ok": pdf_ok,
        "sitemap_source": sitemap_source,
        "sitemap_essays_total": len(sitemap_urls),
        "sitemap_essays_covered_in_essays_src": len(in_sitemap_covered),
        "sitemap_essays_uncovered": len(in_sitemap_uncovered),
        "census_pin_errors": census_pin_errors,
        "essay_census_invariant_ok": essay_census_ok,
        "essays_src_total": len(essays_src_files),
        "essays_src_outside_sitemap_count": len(outside_sitemap),
        "essays_src_outside_sitemap": outside_sitemap,
        "essays_src_invalid_schema_version": invalid_schema_version,
        "essays_src_missing_canonical_url": missing_canonical_url,
        "essays_src_duplicate_canonical_urls": duplicate_canonical_urls,
        "essays_schema_invariant_ok": essays_schema_ok,
        "essay_claims_count": essay_claims_count,
    }

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"INVARIANT: all_ok={all_ok} | papers={report['papers_total']} "
            f"with_pdf={report['works_with_source_pdf']} matched={membership['matched_works']} "
            f"excluded={report['no_source_pdf_excluded_count']} pdf_ok={pdf_ok} | "
            f"sitemap_essays={report['sitemap_essays_total']} covered={report['sitemap_essays_covered_in_essays_src']} "
            f"uncovered={report['sitemap_essays_uncovered']} outside={report['essays_src_outside_sitemap_count']} "
            f"census_ok={essay_census_ok} | essays_schema_ok={essays_schema_ok} essay_claims={essay_claims_count}"
        )
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
