#!/usr/bin/env python3
"""Kaal visibility sweep: exogenous probes of the published machine surfaces.

Reads a locked manifest (default manifests/sweep_urls.json) and runs three layers:

  Layer 1  GET probes. Redirects are not followed. Checks status, Content-Type
           prefix, body parse (text, json, jsonl, xml) and latency against the
           class SLO in the manifest.
  Layer 2  POST JSON probes of the answer service (/api/answer, /api/rpc).
  Layer 3  Local gates run against the working tree: the unit tests, the corpus
           count check, and graph release verification against an explicit local
           release directory (never the remote default).

It also runs the manifest's cross-surface assertions (live bytes against the
working tree, home page hero count against the roster).

Standard library only. Writes nothing unless --out is given. Exit status is 0
when no check fails, 1 otherwise. Warnings do not fail the run. The report
records the sha256 of the manifest it ran, so a report cannot be replayed
against a different manifest without the mismatch showing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def fetch(url, method, user_agent, timeout, payload=None):
    headers = {"User-Agent": user_agent, "Accept": "*/*"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.monotonic()
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            body = resp.read()
            status, ctype = resp.status, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        body, status, ctype = b"", exc.code, exc.headers.get("Content-Type", "")
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "error": str(exc)[:200], "ms": (time.monotonic() - started) * 1000, "body": b"", "content_type": ""}
    return {"status": status, "error": None, "ms": (time.monotonic() - started) * 1000, "body": body, "content_type": ctype}


def parse_body(kind, body):
    """Return (ok, detail). detail carries a record count for jsonl."""
    try:
        if kind == "json":
            json.loads(body.decode("utf-8"))
        elif kind == "jsonl":
            lines = [ln for ln in body.decode("utf-8").splitlines() if ln.strip()]
            for ln in lines:
                json.loads(ln)
            return True, len(lines)
        elif kind == "xml":
            ET.fromstring(body)
        elif kind == "text":
            body.decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:120]
    return True, None


def p95(values):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


def probe(entry, defaults, slo, method, bodies):
    samples = int(entry.get("samples", defaults["samples"]))
    user_agent = entry.get("user_agent", defaults["user_agent"])
    timings, last = [], None
    failures = []
    warnings = []
    for sample_idx in range(samples):
        sample = fetch(entry["url"], method, user_agent, defaults["timeout_seconds"], entry.get("payload"))
        last = sample
        timings.append(sample["ms"])
        prefix = f"sample {sample_idx + 1}/{samples}: " if samples > 1 else ""
        if sample["status"] != entry["status"]:
            err_tail = f" ({sample['error']})" if sample.get("error") else ""
            failures.append(f"{prefix}status {sample['status']} != {entry['status']}{err_tail}")
        if "content_type" in entry and entry["content_type"].lower() not in sample["content_type"].lower():
            failures.append(f"{prefix}content-type {sample['content_type']!r} missing {entry['content_type']!r}")
        parsed_ok, parse_err = parse_body(entry.get("parse", "text"), sample["body"])
        if not parsed_ok:
            failures.append(f"{prefix}parse({entry.get('parse')}): {parse_err}")
        if "require_keys" in entry and parsed_ok and entry.get("parse") == "json":
            try:
                data = json.loads(sample["body"].decode("utf-8"))
                for key in entry["require_keys"]:
                    if key not in data:
                        failures.append(f"{prefix}missing json key {key!r}")
            except Exception as exc:
                failures.append(f"{prefix}json key check failed: {exc}")
    observed = round(sorted(timings)[min(len(timings) - 1, int(0.95 * len(timings)))])
    cls = entry.get("class")
    cls_slo = slo.get(cls) if isinstance(slo, dict) and isinstance(cls, str) else None
    p95_limit = cls_slo.get("p95_fail_above") if isinstance(cls_slo, dict) else None
    p95_warn = cls_slo.get("p95_warn_above") if isinstance(cls_slo, dict) else None
    if not isinstance(p95_limit, (int, float)) or isinstance(p95_limit, bool) or p95_limit <= 0:
        failures.append(f"invalid or missing latency SLO class {cls!r}")
    else:
        if observed > p95_limit:
            failures.append(f"p95 {observed}ms > {p95_limit}ms ({cls})")
        elif isinstance(p95_warn, (int, float)) and not isinstance(p95_warn, bool) and observed > p95_warn:
            warnings.append(f"p95 {observed}ms > warn {p95_warn}ms ({cls})")
    if isinstance(bodies, dict) and last is not None:
        bodies[entry["id"]] = last["body"]
    return {
        "id": entry["id"], "url": entry["url"], "method": method, "user_agent": user_agent,
        "status": last["status"], "content_type": last["content_type"], "bytes": len(last["body"]),
        "body_sha256": hashlib.sha256(last["body"]).hexdigest(), "samples": samples,
        "p50_ms": round(sorted(timings)[len(timings) // 2]), "p95_ms": observed,
        "failures": failures, "warnings": warnings,
    }


def cross_check(check, bodies, entries, defaults):
    body = bodies.get(check["url_id"], b"")
    local = ROOT / check["local_path"]
    kind = check["kind"]
    if kind == "jsonl_line_count_equals_local":
        live = len([ln for ln in body.decode("utf-8", "replace").splitlines() if ln.strip()])
        want = len([ln for ln in local.read_text(encoding="utf-8").splitlines() if ln.strip()])
    elif kind == "sha256_equals_local":
        live, want = hashlib.sha256(body).hexdigest(), hashlib.sha256(local.read_bytes()).hexdigest()
    elif kind == "regex_int_equals_local_json_len":
        if check.get("user_agent"):
            body = fetch(entries[check["url_id"]]["url"], "GET", check["user_agent"], defaults["timeout_seconds"])["body"]
        match = re.search(check["regex"], body.decode("utf-8", "replace"))
        live = int(match.group(1)) if match else None
        data = json.loads(local.read_text(encoding="utf-8"))
        want = len(data[check["json_list_key"]] if isinstance(data, dict) else data)
    else:
        return {"id": check["id"], "failures": [f"unknown kind {kind}"], "warnings": []}
    return {"id": check["id"], "kind": kind, "observed": live, "expected": want,
            "failures": [] if live == want else [f"observed {live} != expected {want}"], "warnings": []}


def run_local(entry):
    started = time.monotonic()
    proc = subprocess.run(entry["argv"], cwd=ROOT, capture_output=True, text=True)
    tail = (proc.stdout + proc.stderr).strip().splitlines()[-3:]
    return {"id": entry["id"], "argv": entry["argv"], "returncode": proc.returncode,
            "seconds": round(time.monotonic() - started, 1), "tail": tail,
            "failures": [] if proc.returncode == 0 else [f"exit {proc.returncode}"], "warnings": []}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, default=ROOT / "manifests/sweep_urls.json")
    parser.add_argument("--layers", default="1,2,3", help="comma separated subset of 1,2,3")
    parser.add_argument("--out", type=Path, help="write the JSON report here")
    args = parser.parse_args()

    raw = args.manifest.read_bytes()
    manifest = json.loads(raw)
    defaults, slo = manifest["defaults"], manifest["latency_slo_ms"]
    layers = set(args.layers.split(","))
    bodies, results = {}, {"layer1": [], "layer2": [], "cross_surface": [], "layer3": []}

    if "1" in layers:
        for entry in manifest["layer1_get"]:
            results["layer1"].append(probe(entry, defaults, slo, "GET", bodies))
        entries = {e["id"]: e for e in manifest["layer1_get"]}
        for check in manifest["cross_surface"]:
            results["cross_surface"].append(cross_check(check, bodies, entries, defaults))
    if "2" in layers:
        for entry in manifest["layer2_post"]:
            results["layer2"].append(probe(entry, defaults, slo, "POST", bodies))
    if "3" in layers:
        for entry in manifest["layer3_local"]:
            results["layer3"].append(run_local(entry))

    rows = [row for group in results.values() for row in group]
    failed = [row for row in rows if row["failures"]]
    warned = [row for row in rows if row["warnings"]]
    report = {
        "schema_version": "kaal-sweep-report-v1",
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "ran_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "layers": sorted(layers),
        "checks": len(rows), "failed": len(failed), "warned": len(warned),
        "results": results,
    }
    for row in rows:
        mark = "FAIL" if row["failures"] else ("warn" if row["warnings"] else "ok")
        print(f"{mark:4} {row['id']}: {'; '.join(row['failures'] + row['warnings'])}")
    print(f"\n{len(rows)} checks, {len(failed)} failed, {len(warned)} warned, manifest sha256 {report['manifest_sha256'][:12]}")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
