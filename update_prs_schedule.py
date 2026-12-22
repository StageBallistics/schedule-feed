#!/usr/bin/env python3
"""Fetch upcoming Precision Rifle Series (PRS) matches across all regions & series.

Uses PRS's public ImpactScoring website API (the same endpoints used by
https://www.precisionrifleseries.com/series?id=1,2,5) with Python stdlib only.

Writes normalized JSON to prs_schedule.json (and optionally copies it to
app/src/main/assets/prs_schedule.json with --sync-assets).

If the match list is unchanged from the existing prs_schedule.json,
the file is left untouched (unless --force is passed) so scheduled GitHub
Actions runs do not create empty timestamp-only commits.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API_BASE = "https://app-api.impactscoring.net"
USER_AGENT = "StageBallistics-ScheduleSync/0.41 (+https://github.com/StageBallistics/StageBallistics)"
PAGE_SIZE = 10
MAX_PAGES_PER_QUERY = 40  # safety cap: up to 400 matches per region/series

# (series_id, normalized_series, normalized_tier, default_region_if_no_regions)
SERIES_CONFIG = [
    (1, "Centerfire", "Pro", "Pro Series"),
    (2, "Centerfire", "Regional", None),
    (5, "Rimfire", "Regional", None),
]


def fetch_json(path: str, params: dict[str, Any], retries: int = 3) -> dict[str, Any]:
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(params)}"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Origin": "https://www.precisionrifleseries.com",
        "Referer": "https://www.precisionrifleseries.com/",
    }
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status} for {url}")
                data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(data, dict):
                    raise RuntimeError(f"Unexpected JSON root type for {url}")
                if data.get("errorCode") not in (None, 0):
                    raise RuntimeError(f"API errorCode={data.get('errorCode')} for {url}: {data.get('errorMessage')}")
                return data
        except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"Failed to fetch {url} after {retries} attempts: {last_err}") from last_err


def parse_iso_date(raw: Any) -> str:
    if not raw or not isinstance(raw, str):
        return ""
    s = raw.strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return ""


def format_city_state(m: dict[str, Any]) -> str:
    city = (m.get("city") or "").strip()
    us_state = ((m.get("usState") or {}).get("name") or "").strip()
    state = (m.get("state") or "").strip()
    country = ((m.get("country") or {}).get("name") or "").strip()

    state_part = us_state or state
    parts = [p for p in (city, state_part) if p]
    out = ", ".join(parts)
    if country and country.lower() not in ("united states", "usa", "us"):
        out = f"{out}, {country}" if out else country
    return out


def format_location(m: dict[str, Any]) -> str:
    addr1 = (m.get("address") or "").strip()
    addr2 = (m.get("address2") or "").strip()
    if addr1 and addr2 and addr2.lower() not in addr1.lower():
        return f"{addr1}, {addr2}"
    return addr1 or addr2


def fetch_paginated_matches(series_id: int, region_id: int | None = None) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_local: set[int] = set()
    offset = 0
    for _ in range(MAX_PAGES_PER_QUERY):
        params: dict[str, Any] = {
            "seriesId": series_id,
            "pageSize": PAGE_SIZE,
            "offset": offset,
        }
        if region_id is not None:
            params["regionId"] = region_id
        data = fetch_json("/rest/website/getUpcomingMatches", params)
        batch = data.get("payload") or []
        if not isinstance(batch, list) or not batch:
            break
        new_in_batch = 0
        for item in batch:
            mid = item.get("id")
            if mid is not None and mid not in seen_local:
                seen_local.add(mid)
                collected.append(item)
                new_in_batch += 1
        offset += len(batch)
        if len(batch) < PAGE_SIZE or new_in_batch == 0:
            break
    return collected


def scrape_all_matches() -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}

    for series_id, series_name, tier_name, default_region in SERIES_CONFIG:
        page_data = fetch_json(
            "/rest/website/getSeriesPageDataV2",
            {"id": series_id, "upcomingMatchesForAllRegions": "true"},
        )
        payload = page_data.get("payload") or {}
        series_obj = payload.get("series") or {}
        raw_regions = series_obj.get("regions") or []

        regions: list[tuple[int | None, str]] = []
        for r in raw_regions:
            rid = r.get("id")
            rname = (r.get("name") or "").strip()
            if isinstance(rid, int) and rid > 0 and rname:
                regions.append((rid, rname))

        if not regions:
            regions = [(None, default_region or series_name)]

        for rid, rname in regions:
            raw_matches = fetch_paginated_matches(series_id, rid)
            for m in raw_matches:
                if m.get("canceled"):
                    continue
                mid = m.get("id")
                name = (m.get("name") or "").strip()
                start_date = parse_iso_date(m.get("startDate"))
                if not mid or not name or not start_date:
                    continue
                end_date = parse_iso_date(m.get("endDate")) or start_date
                if end_date < start_date:
                    end_date = start_date

                entry_id = f"prs-{mid}"
                entry = {
                    "id": entry_id,
                    "name": name,
                    "startDate": start_date,
                    "endDate": end_date,
                    "region": rname,
                    "series": series_name,
                    "tier": tier_name,
                    "location": format_location(m),
                    "cityState": format_city_state(m),
                    "url": f"https://www.impactscoring.net/match/view?id={mid}",
                }
                # Keep first seen (Pro Series runs before Regional so Pro tier wins if shared)
                if entry_id not in by_id:
                    by_id[entry_id] = entry

    matches = sorted(
        by_id.values(),
        key=lambda x: (x["startDate"], x["endDate"], x["region"], x["name"], x["id"]),
    )
    if not matches:
        raise RuntimeError(
            "PRS schedule scraper returned 0 upcoming matches; refusing to overwrite schedule with empty data."
        )
    return matches


def main() -> int:
    parser = argparse.ArgumentParser(description="Update prs_schedule.json from PRS public API.")
    parser.add_argument("--force", action="store_true", help="Write even if the matches list did not change.")
    parser.add_argument("--output", help="Output JSON path (defaults to schedule/prs_schedule.json).")
    parser.add_argument(
        "--sync-assets",
        action="store_true",
        help="Also copy prs_schedule.json to app/src/main/assets/prs_schedule.json.",
    )
    args = parser.parse_args()

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    out_path = pathlib.Path(args.output).resolve() if args.output else (repo_root / "schedule" / "prs_schedule.json")
    asset_path = repo_root / "app" / "src" / "main" / "assets" / "prs_schedule.json"

    matches = scrape_all_matches()

    existing_matches = None
    if out_path.exists():
        try:
            existing_matches = json.loads(out_path.read_text(encoding="utf-8")).get("matches")
        except Exception:
            existing_matches = None

    if not args.force and existing_matches == matches:
        print(f"No changes in {len(matches)} upcoming PRS matches; leaving {out_path} untouched.")
    else:
        payload = {
            "schemaVersion": 1,
            "updatedAtUtc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "precisionrifleseries.com",
            "matches": matches,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        regions = sorted({m["region"] for m in matches})
        series = sorted({m["series"] for m in matches})
        print(
            f"Wrote {len(matches)} upcoming PRS matches to {out_path} "
            f"(series={series}, regions={len(regions)}: {', '.join(regions)})"
        )

    if args.sync_assets:
        asset_path.parent.mkdir(parents=True, exist_ok=True)
        asset_path.write_text(out_path.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Synced bundled asset to {asset_path}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as err:
        print(f"ERROR: {err}", file=sys.stderr)
        raise SystemExit(1)
