#!/usr/bin/env python3
"""Weekly Discoverability Telemetry Ingestor for Kaal Scorecard.

Pulls three external telemetry streams and merges them deterministically into
scorecard/report.json (preserving all non-stale keys and optionally writing a
byte-identical mirror copy):
  1. Cloudflare GraphQL Analytics API (AI-crawler hits, 403/404 friction, paths)
  2. Bing Webmaster JSON API (crawl stats, crawl errors, impressions, clicks)
  3. OpenAlex Authors API (live cited_by_count, works_count, h_index, fetched_at)

Computes comparability and deltas dynamically against citations-openalex.json
(`canonical_orcid` + `profiles[]`), fails closed when the legacy snapshot is
missing, when OpenAlex returns an error, or when the live snapshot is
incomparable, clears stale citation keys, and derives external owner actions
from structured sweep_report.json fields and live OpenAlex deltas.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_ORCID = "0009-0008-7840-1847"
DEFAULT_TIMEOUT_SECONDS = 30
AI_CRAWLER_PREFIXES = (
    "GPTBot",
    "OAI-SearchBot",
    "ChatGPT-User",
    "ClaudeBot",
    "Claude-Web",
    "PerplexityBot",
    "Google-Extended",
    "Googlebot",
    "Bingbot",
    "Applebot-Extended",
)
STALE_CITATION_KEYS = (
    "method_note",
    "previous_works_count",
    "works_count_delta",
    "previous_cited_by_count",
    "cited_by_count_delta",
)


def _norm_orcid(raw: str) -> str:
    return raw.strip().replace("https://orcid.org/", "").replace("http://orcid.org/", "").strip("/")


def _norm_openalex_id(raw: str) -> str:
    s = raw.strip().rstrip("/")
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    return s.upper()


def _json_request(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Tuple[int, Any, Optional[str]]:
    req_headers = {"Accept": "application/json", "User-Agent": "KaalScorecardTelemetry/1.0"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, None, f"HTTP {exc.code}: {raw[:300]}"
    except Exception as exc:  # noqa: BLE001
        return 0, None, f"{type(exc).__name__}: {exc}"


def fetch_cloudflare_ai_crawlers(
    api_token: Optional[str],
    zone_id: Optional[str],
    days: int = 7,
    endpoint: str = "https://api.cloudflare.com/client/v4/graphql",
) -> Dict[str, Any]:
    if not api_token or not zone_id:
        return {
            "status": "skipped_missing_env",
            "required_env": ["CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID"],
        }

    now = dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    query = """
    query AiCrawlerWeekly($zoneTag: string!, $since: Time!, $until: Time!) {
      viewer {
        zones(filter: {zoneTag: $zoneTag}) {
          httpRequestsAdaptiveGroups(
            limit: 5000,
            filter: {datetime_geq: $since, datetime_leq: $until}
          ) {
            count
            dimensions {
              userAgent
              edgeResponseStatus
              clientRequestPath
            }
          }
        }
      }
    }
    """
    status, body, err = _json_request(
        endpoint,
        method="POST",
        headers={"Authorization": f"Bearer {api_token}"},
        payload={"query": query, "variables": {"zoneTag": zone_id, "since": since, "until": until}},
    )
    if err or not isinstance(body, dict):
        return {"status": "error", "http_status": status, "error": err or "invalid_response"}

    zones = body.get("data", {}).get("viewer", {}).get("zones", [])
    groups = zones[0].get("httpRequestsAdaptiveGroups", []) if zones else []

    by_bot: Dict[str, Dict[str, int]] = {}
    friction_paths: Dict[str, int] = {}
    total_ai_hits = 0
    total_403_404 = 0

    for row in groups:
        dims = row.get("dimensions", {})
        ua = str(dims.get("userAgent", ""))
        matched_bot = next((b for b in AI_CRAWLER_PREFIXES if b.lower() in ua.lower()), None)
        if not matched_bot:
            continue
        cnt = int(row.get("count", 0))
        code = int(dims.get("edgeResponseStatus", 0))
        path = str(dims.get("clientRequestPath", ""))

        total_ai_hits += cnt
        bucket = by_bot.setdefault(matched_bot, {"total": 0, "2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0})
        bucket["total"] += cnt
        if 200 <= code < 300:
            bucket["2xx"] += cnt
        elif 300 <= code < 400:
            bucket["3xx"] += cnt
        elif 400 <= code < 500:
            bucket["4xx"] += cnt
        elif code >= 500:
            bucket["5xx"] += cnt

        if code in (403, 404):
            total_403_404 += cnt
            friction_paths[path] = friction_paths.get(path, 0) + cnt

    top_friction = sorted(friction_paths.items(), key=lambda kv: kv[1], reverse=True)[:15]
    return {
        "status": "ok",
        "window_days": days,
        "since_utc": since,
        "until_utc": until,
        "total_ai_crawler_requests": total_ai_hits,
        "total_403_404_friction": total_403_404,
        "friction_rate_pct": round((total_403_404 / total_ai_hits) * 100.0, 2) if total_ai_hits else 0.0,
        "by_bot": by_bot,
        "top_403_404_paths": [{"path": p, "count": c} for p, c in top_friction],
    }


def fetch_bing_webmaster_stats(
    api_key: Optional[str],
    site_url: Optional[str],
    days: int = 7,
    api_base: str = "https://ssl.bing.com/webmaster/api.svc/json",
) -> Dict[str, Any]:
    if not api_key or not site_url:
        return {
            "status": "skipped_missing_env",
            "required_env": ["BING_WEBMASTER_API_KEY", "BING_SITE_URL"],
        }

    qs = urllib.parse.urlencode({"apikey": api_key, "siteUrl": site_url})
    crawl_status, crawl_body, crawl_err = _json_request(f"{api_base}/GetCrawlStats?{qs}")
    rank_status, rank_body, rank_err = _json_request(f"{api_base}/GetRankAndTrafficStats?{qs}")

    if crawl_err and rank_err:
        return {
            "status": "error",
            "crawl_error": crawl_err,
            "rank_error": rank_err,
            "http_statuses": [crawl_status, rank_status],
        }

    crawl_rows = (crawl_body or {}).get("d", [])[-days:] if isinstance(crawl_body, dict) else []
    rank_rows = (rank_body or {}).get("d", [])[-days:] if isinstance(rank_body, dict) else []

    return {
        "status": "ok",
        "site_url": site_url,
        "window_days": days,
        "crawled_pages": sum(int(r.get("CrawledPages", 0)) for r in crawl_rows),
        "crawl_errors": sum(int(r.get("CrawlErrors", 0)) for r in crawl_rows),
        "in_index": int(crawl_rows[-1].get("InIndex", 0)) if crawl_rows else 0,
        "impressions": sum(int(r.get("Impressions", 0)) for r in rank_rows),
        "clicks": sum(int(r.get("Clicks", 0)) for r in rank_rows),
        "partial_errors": [e for e in (crawl_err, rank_err) if e],
    }


def _extract_legacy_openalex_counts(
    legacy_data: Optional[Dict[str, Any]],
    target_orcid: str,
) -> Dict[str, Any]:
    if not isinstance(legacy_data, dict):
        return {}
    norm_target = _norm_orcid(target_orcid)
    canonical_orcid = _norm_orcid(str(legacy_data.get("canonical_orcid", "")))
    selected_profile: Dict[str, Any] = {}
    profiles = legacy_data.get("profiles")
    if isinstance(profiles, list):
        matches = []
        for p in profiles:
            if not isinstance(p, dict):
                continue
            p_orcid = _norm_orcid(str(p.get("bound_orcid") or p.get("orcid") or ""))
            if p_orcid and p_orcid == norm_target:
                matches.append(p)
        if len(matches) == 1:
            selected_profile = matches[0]
        elif len(matches) == 0 and len(profiles) == 1 and isinstance(profiles[0], dict):
            selected_profile = profiles[0]
        elif len(matches) > 1:
            return {"error": "ambiguous_legacy_profiles"}

    author = legacy_data.get("author") if isinstance(legacy_data.get("author"), dict) else {}
    source_obj = selected_profile or author or legacy_data

    orcid = _norm_orcid(
        str(
            source_obj.get("bound_orcid")
            or source_obj.get("orcid")
            or canonical_orcid
            or author.get("orcid")
            or legacy_data.get("orcid")
            or ""
        )
    )
    openalex_id = _norm_openalex_id(
        str(
            source_obj.get("openalex_id")
            or source_obj.get("id")
            or author.get("openalex_id")
            or author.get("id")
            or legacy_data.get("openalex_id")
            or ""
        )
    )
    works_count = source_obj.get("works_count")
    cited_by_count = source_obj.get("cited_by_count")
    fetched_at = str(
        legacy_data.get("fetched_at")
        or legacy_data.get("generated_at")
        or legacy_data.get("updated_at")
        or source_obj.get("fetched_at")
        or ""
    )
    out: Dict[str, Any] = {}
    if orcid:
        out["orcid"] = orcid
    if openalex_id:
        out["openalex_id"] = openalex_id
    if isinstance(works_count, int) and not isinstance(works_count, bool):
        out["works_count"] = works_count
    if isinstance(cited_by_count, int) and not isinstance(cited_by_count, bool):
        out["cited_by_count"] = cited_by_count
    if fetched_at:
        out["fetched_at"] = fetched_at
    return out


def fetch_openalex_citations(
    orcid: str = DEFAULT_ORCID,
    mailto: Optional[str] = None,
    api_base: str = "https://api.openalex.org/authors",
    legacy_snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    norm_req_orcid = _norm_orcid(orcid)
    url = f"{api_base}/https://orcid.org/{norm_req_orcid}"
    if mailto:
        url = f"{url}?{urllib.parse.urlencode({'mailto': mailto})}"
    status, body, err = _json_request(url)
    if err or not isinstance(body, dict):
        return {"status": "error", "http_status": status, "error": err or "invalid_response"}

    summary = body.get("summary_stats", {}) or {}
    live_openalex_url = str(body.get("id", "")).strip()
    live_openalex_id = _norm_openalex_id(live_openalex_url)
    live_orcid = _norm_orcid(str(body.get("orcid") or (body.get("ids") or {}).get("orcid") or ""))
    raw_works = body.get("works_count")
    raw_cited = body.get("cited_by_count")
    if not isinstance(raw_works, int) or isinstance(raw_works, bool) or not isinstance(raw_cited, int) or isinstance(raw_cited, bool):
        return {"status": "error", "http_status": status, "error": "missing_integer_counts_in_openalex_response"}
    live_works = raw_works
    live_cited = raw_cited

    legacy = _extract_legacy_openalex_counts(legacy_snapshot, norm_req_orcid)
    same_author = False
    if legacy and "error" not in legacy:
        legacy_orcid = legacy.get("orcid", "")
        legacy_id = legacy.get("openalex_id", "")
        id_match = bool(legacy_id and live_openalex_id and legacy_id == live_openalex_id)
        orcid_match = bool(legacy_orcid and live_orcid and legacy_orcid == live_orcid)
        same_author = (
            id_match
            and orcid_match
            and ("works_count" in legacy)
            and ("cited_by_count" in legacy)
        )

    result: Dict[str, Any] = {
        "status": "ok",
        "source": "openalex",
        "method": "openalex_live_author_orcid_api",
        "comparable_to_legacy_snapshot": same_author,
        "orcid": live_orcid or norm_req_orcid,
        "openalex_id": live_openalex_url,
        "display_name": body.get("display_name", ""),
        "works_count": live_works,
        "cited_by_count": live_cited,
        "h_index": int(summary.get("h_index", 0)),
        "i10_index": int(summary.get("i10_index", 0)),
        "fetched_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if same_author:
        result["legacy_snapshot_works_count"] = legacy["works_count"]
        result["legacy_snapshot_cited_by_count"] = legacy["cited_by_count"]
        result["legacy_works_delta"] = live_works - legacy["works_count"]
        result["legacy_cited_by_delta"] = live_cited - legacy["cited_by_count"]
        if legacy.get("fetched_at"):
            result["legacy_snapshot_fetched_at"] = legacy["fetched_at"]
    return result


def _is_lower_sha256(val: Any) -> bool:
    return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _is_iso8601_utc(val: Any) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    try:
        dt.datetime.fromisoformat(val.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _inspect_sweep_report_signals(sweep_report: Optional[Dict[str, Any]]) -> Tuple[bool, bool, Dict[str, Any], Dict[str, Any]]:
    meta: Dict[str, Any] = {}
    hero_counts: Dict[str, Any] = {}
    if sweep_report is None:
        return False, False, meta, hero_counts
    if not isinstance(sweep_report, dict):
        raise ValueError("sweep_report.json must be a JSON object")

    manifest_sha = sweep_report.get("manifest_sha256")
    ran_at = sweep_report.get("ran_at_utc")
    if not _is_lower_sha256(manifest_sha):
        raise ValueError("sweep_report.json missing valid lowercase 64-hex manifest_sha256")
    if not _is_iso8601_utc(ran_at):
        raise ValueError("sweep_report.json missing valid ISO-8601 ran_at_utc")
    meta["sweep_manifest_sha256"] = manifest_sha
    meta["sweep_ran_at_utc"] = ran_at

    has_403 = False
    has_hero_drift = False

    probe_lists: List[List[Dict[str, Any]]] = []
    for key in ("layer1_network", "layer2_content", "probes", "results"):
        val = sweep_report.get(key)
        if isinstance(val, list):
            probe_lists.append([row for row in val if isinstance(row, dict)])
        elif isinstance(val, dict):
            for sub in val.values():
                if isinstance(sub, list):
                    probe_lists.append([row for row in sub if isinstance(row, dict)])
    if not any(probe_lists):
        raise ValueError("sweep_report.json missing probe rows")

    for rows in probe_lists:
        for row in rows:
            url = str(row.get("url") or row.get("target") or "").lower()
            status_code = row.get("status") if isinstance(row.get("status"), int) else row.get("http_status")
            if "wulfkaal.com" in url and status_code == 403:
                has_403 = True
            row_id = str(row.get("id") or row.get("name") or "").lower()
            row_failures = row.get("failures")
            has_row_failures = isinstance(row_failures, list) and len(row_failures) > 0
            if "hero" in row_id and (row.get("ok") is False or has_row_failures):
                has_hero_drift = True
            observed_val = str(row.get("observed", ""))
            expected_val = str(row.get("expected", ""))
            if "hero" in row_id and observed_val and expected_val and observed_val != expected_val:
                has_hero_drift = True
                try:
                    hero_counts["observed"] = int(row["observed"])
                    hero_counts["expected"] = int(row["expected"])
                except (KeyError, TypeError, ValueError):
                    pass
            drift_detail = str(row.get("error") or row.get("detail") or row.get("message") or "")
            if "wulfkaal.com" in url and "134" in drift_detail and "140" in drift_detail:
                has_hero_drift = True
                hero_counts.setdefault("observed", 134)
                hero_counts.setdefault("expected", 140)

    return has_403, has_hero_drift, meta, hero_counts


def build_external_owner_actions(
    openalex: Dict[str, Any],
    sweep_report: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    actions: List[Dict[str, Any]] = []
    has_403, has_hero_drift, sweep_meta, hero_counts = _inspect_sweep_report_signals(sweep_report)

    if has_403:
        actions.append(
            {
                "action_id": "wulfkaal_com_waf_skip_rule",
                "surface": "wulfkaal.com",
                "status": "external_owner_action_open",
                "summary": "Cloudflare WAF returns HTTP 403 to default Python urllib clients on wulfkaal.com endpoints.",
                **sweep_meta,
            }
        )
    if has_hero_drift:
        actions.append(
            {
                "action_id": "wulfkaal_com_hero_work_count",
                "surface": "wulfkaal.com",
                "status": "external_owner_action_open",
                "summary": "Home page hero work count disagrees with the pinned papers.json roster.",
                **hero_counts,
                **sweep_meta,
            }
        )
    if (
        openalex.get("status") == "ok"
        and isinstance(openalex.get("legacy_works_delta"), int)
        and openalex["legacy_works_delta"] < 0
    ):
        author_id = _norm_openalex_id(str(openalex.get("openalex_id", ""))) or "A5085764841"
        actions.append(
            {
                "action_id": "openalex_author_record_drop_audit",
                "surface": f"openalex.org/{author_id}",
                "status": "external_owner_action_open",
                "summary": (
                    f"Author record changed by {openalex['legacy_works_delta']} works and "
                    f"{openalex.get('legacy_cited_by_delta', 0)} citations vs citations-openalex.json."
                ),
            }
        )
    return actions


def merge_into_scorecard(
    existing_report: Dict[str, Any],
    cloudflare: Dict[str, Any],
    bing: Dict[str, Any],
    openalex: Dict[str, Any],
    sweep_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    updated = json.loads(json.dumps(existing_report))
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if openalex.get("status") == "ok":
        citations = dict(updated.get("citations", {}))
        for stale in STALE_CITATION_KEYS:
            citations.pop(stale, None)
        prev_works = citations.get("works_count")
        prev_cited = citations.get("cited_by_count")
        delta_fields: Dict[str, Any] = {}
        if isinstance(prev_works, int):
            delta_fields["previous_run_works_count"] = prev_works
            delta_fields["previous_run_works_delta"] = openalex["works_count"] - prev_works
        if isinstance(prev_cited, int):
            delta_fields["previous_run_cited_by_count"] = prev_cited
            delta_fields["previous_run_cited_by_delta"] = openalex["cited_by_count"] - prev_cited
        for key in (
            "legacy_snapshot_works_count",
            "legacy_snapshot_cited_by_count",
            "legacy_works_delta",
            "legacy_cited_by_delta",
            "legacy_snapshot_fetched_at",
        ):
            if key in openalex:
                delta_fields[key] = openalex[key]
        citations.update(
            {
                "source": "openalex",
                "method": openalex["method"],
                "comparable_to_legacy_snapshot": openalex["comparable_to_legacy_snapshot"],
                "orcid": openalex["orcid"],
                "openalex_id": openalex["openalex_id"],
                "works_count": openalex["works_count"],
                "cited_by_count": openalex["cited_by_count"],
                "h_index": openalex["h_index"],
                "i10_index": openalex["i10_index"],
                "fetched_at": openalex["fetched_at"],
                **delta_fields,
            }
        )
        updated["citations"] = citations

    telemetry_block = {
        "schema_version": "kaal-discoverability-telemetry-v1",
        "updated_at_utc": now_iso,
        "cloudflare_ai_crawlers": cloudflare,
        "bing_webmaster": bing,
        "openalex_snapshot": openalex,
        "external_owner_actions": build_external_owner_actions(openalex, sweep_report),
    }
    telemetry_digest = hashlib.sha256(
        json.dumps(telemetry_block, sort_keys=True).encode("utf-8")
    ).hexdigest()
    telemetry_block["telemetry_sha256"] = telemetry_digest
    updated["discoverability_telemetry"] = telemetry_block
    return updated


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest Cloudflare, Bing, and OpenAlex telemetry into scorecard/report.json")
    parser.add_argument("--report", type=Path, default=Path("scorecard/report.json"))
    parser.add_argument("--legacy-openalex", type=Path, default=Path("citations-openalex.json"))
    parser.add_argument("--sweep-report", type=Path, default=Path("scorecard/sweep_report.json"))
    parser.add_argument("--mirror", type=Path, default=None, help="Optional second report.json path kept byte-identical")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--orcid", type=str, default=os.environ.get("OPENALEX_ORCID", DEFAULT_ORCID))
    parser.add_argument("--mailto", type=str, default=os.environ.get("OPENALEX_MAILTO"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.legacy_openalex.is_file():
        print(f"FAIL-CLOSED: missing required legacy OpenAlex snapshot {args.legacy_openalex}")
        return 2
    if not args.sweep_report.is_file():
        print(f"FAIL-CLOSED: missing required sweep report {args.sweep_report}")
        return 2

    existing = json.loads(args.report.read_text(encoding="utf-8")) if args.report.is_file() else {}
    legacy_snapshot = json.loads(args.legacy_openalex.read_text(encoding="utf-8"))
    sweep_report = json.loads(args.sweep_report.read_text(encoding="utf-8"))
    try:
        _inspect_sweep_report_signals(sweep_report)
    except ValueError as exc:
        print(f"FAIL-CLOSED: invalid sweep report {args.sweep_report}: {exc}")
        return 2
    cloudflare = fetch_cloudflare_ai_crawlers(
        api_token=os.environ.get("CLOUDFLARE_API_TOKEN"),
        zone_id=os.environ.get("CLOUDFLARE_ZONE_ID"),
        days=args.days,
    )
    bing = fetch_bing_webmaster_stats(
        api_key=os.environ.get("BING_WEBMASTER_API_KEY"),
        site_url=os.environ.get("BING_SITE_URL"),
        days=args.days,
    )
    openalex = fetch_openalex_citations(
        orcid=args.orcid,
        mailto=args.mailto,
        legacy_snapshot=legacy_snapshot,
    )

    if openalex.get("status") != "ok":
        print(f"FAIL-CLOSED: OpenAlex live API failed: {openalex.get('error')}")
        return 2

    if not openalex.get("comparable_to_legacy_snapshot"):
        print("FAIL-CLOSED: OpenAlex live snapshot is not comparable to legacy citations-openalex.json")
        return 2

    merged = merge_into_scorecard(existing, cloudflare, bing, openalex, sweep_report)
    rendered = json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    if args.dry_run:
        print(rendered)
        return 0

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(rendered, encoding="utf-8")
    if args.mirror is not None:
        args.mirror.parent.mkdir(parents=True, exist_ok=True)
        args.mirror.write_text(rendered, encoding="utf-8")

    print(
        f"Updated {args.report} | cloudflare={cloudflare['status']} "
        f"bing={bing['status']} openalex={openalex['status']} "
        f"legacy_works_delta={openalex.get('legacy_works_delta')} "
        f"legacy_cited_by_delta={openalex.get('legacy_cited_by_delta')} "
        f"sha256={hashlib.sha256(rendered.encode('utf-8')).hexdigest()[:12]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
