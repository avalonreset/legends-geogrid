#!/usr/bin/env python
"""
DataForSEO-powered local SEO geo-grid runner for legends-geogrid.

This script creates a grid around a target coordinate, calls the DataForSEO
Google Maps SERP live endpoint, matches a target business in each result set,
and writes raw JSON plus Markdown/HTML heatmap reports.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import re
import sys
import tempfile
from urllib.parse import urlparse
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


DATAFORSEO_MAPS_LIVE_URL = "https://api.dataforseo.com/v3/serp/google/maps/live/advanced"
DATAFORSEO_MAPS_TASK_POST_URL = "https://api.dataforseo.com/v3/serp/google/maps/task_post"
DATAFORSEO_MAPS_TASK_GET_ADVANCED_URL = "https://api.dataforseo.com/v3/serp/google/maps/task_get/advanced/{task_id}"
LIVE_COST_PER_TASK_USD = 0.002
PRIORITY_COST_PER_TASK_USD = 0.0012
STANDARD_COST_PER_TASK_USD = 0.0006
QUEUE_TASK_BATCH_SIZE = 100
NO_SEARCH_RESULTS_STATUS = 40102
RANK_BASIS = "organic_maps_rank_group"
COST_PER_TASK_USD = {
    "standard": STANDARD_COST_PER_TASK_USD,
    "priority": PRIORITY_COST_PER_TASK_USD,
    "live": LIVE_COST_PER_TASK_USD,
}


@dataclass(frozen=True)
class GridPoint:
    row: int
    col: int
    lat: float
    lng: float
    tag: str


@dataclass
class PointResult:
    point: GridPoint
    rank: int | None
    matched_item: dict[str, Any] | None
    top_items: list[dict[str, Any]]
    error: str | None = None
    status: str = "unknown"
    returned_items_count: int = 0
    organic_items_count: int = 0
    observed_ranks: tuple[int, ...] = ()
    sampled_at: str | None = None


def provider_sampled_at(task):
    """Provider observation time only; export time is not measurement time."""
    results = task.get('result') or []
    value = results[0].get('datetime') if results and isinstance(results[0], dict) else None
    if not isinstance(value, str):
        return None
    try:
        stamp = dt.datetime.fromisoformat(value.strip().replace('Z', '+00:00').replace(' +', '+'))
        return stamp.astimezone(dt.timezone.utc).isoformat() if stamp.tzinfo else None
    except ValueError:
        return None


def measurement_settings(args: argparse.Namespace) -> dict[str, Any]:
    """Persist the measurement and matching contract, not only a display label."""
    fields = ("method", "keyword", "center_lat", "center_lng", "radius_km", "grid_size",
              "depth", "zoom", "device", "language_code", "se_domain", "search_places",
              "target_name", "target_domain", "target_cid", "target_place_id",
              "match_threshold", "top_competitors")
    return {"schema_version": 4, **{key: getattr(args, key, None) for key in fields},
            "search_this_area": getattr(args, "search_this_area", True),
            "rank_basis": RANK_BASIS,
            "identifier_policy": "all_supplied_exact_no_fallback",
            "domain_policy": "ambiguous_branches_require_identifier"}


def normalize(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def estimate_scan_cost(task_count: int, depth: int, method: str) -> float:
    """Return the documented base estimate, including depth billing units."""
    if task_count < 0:
        raise ValueError("task_count cannot be negative")
    if depth < 1:
        raise ValueError("depth must be positive")
    if method not in COST_PER_TASK_USD:
        raise ValueError(f"unsupported method: {method}")
    depth_units = math.ceil(depth / 100)
    return task_count * COST_PER_TASK_USD[method] * depth_units


def validate_run_args(args: argparse.Namespace) -> None:
    if not -90 < args.center_lat < 90:
        raise ValueError("center_lat must be greater than -90 and less than 90")
    if not -180 <= args.center_lng <= 180:
        raise ValueError("center_lng must be between -180 and 180")
    if not math.isfinite(args.radius_km) or args.radius_km <= 0:
        raise ValueError("radius_km must be finite and positive")
    if args.grid_size > 51:
        raise ValueError("grid_size cannot exceed 51")
    if args.depth < 1:
        raise ValueError("depth must be positive")
    if not 3 <= args.zoom <= 21:
        raise ValueError("zoom must be between 3 and 21")
    if not 0 < args.match_threshold <= 1:
        raise ValueError("match_threshold must be greater than 0 and at most 1")
    if args.top_competitors < 0:
        raise ValueError("top_competitors must be non-negative")
    if not math.isfinite(args.confirm_cost_usd) or args.confirm_cost_usd < 0:
        raise ValueError("confirm-cost-usd must be a finite, non-negative number")


def generate_grid(center_lat: float, center_lng: float, grid_size: int, radius_km: float) -> list[GridPoint]:
    if not math.isfinite(center_lat) or not -90 < center_lat < 90:
        raise ValueError("center_lat must be finite and strictly between the poles")
    if not math.isfinite(center_lng) or not -180 <= center_lng <= 180:
        raise ValueError("center_lng must be finite and between -180 and 180")
    if type(grid_size) is not int or grid_size < 1 or grid_size % 2 == 0 or grid_size > 51:
        raise ValueError("grid_size must be an odd positive integer, for example 3, 5, or 7")
    if not math.isfinite(radius_km) or radius_km <= 0:
        raise ValueError("radius_km must be finite and positive")

    center_index = (grid_size - 1) / 2
    step_km = 0 if grid_size == 1 else (2 * radius_km) / (grid_size - 1)
    points: list[GridPoint] = []
    lat_factor = 111.32
    lng_factor = 111.32 * math.cos(math.radians(center_lat))

    for row in range(grid_size):
        for col in range(grid_size):
            dy = (center_index - row) * step_km
            dx = (col - center_index) * step_km
            lat = center_lat + (dy / lat_factor)
            longitude_offset = dx / lng_factor
            if not -90 < lat < 90 or abs(longitude_offset) >= 180:
                raise ValueError("grid crosses a pole or spans half the world; reduce radius")
            lng = (center_lng + longitude_offset + 180) % 360 - 180
            points.append(GridPoint(row=row, col=col, lat=lat, lng=lng, tag=f"r{row}c{col}"))
    return points


def build_tasks(args: argparse.Namespace, points: list[GridPoint]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for point in points:
        if not math.isfinite(point.lat) or not math.isfinite(point.lng) or not -90 < point.lat < 90 or not -180 <= point.lng <= 180:
            raise ValueError("every request origin must have valid finite coordinates")
        task: dict[str, Any] = {
            "keyword": args.keyword,
            "location_coordinate": f"{point.lat:.7f},{point.lng:.7f},{args.zoom}z",
            "language_code": args.language_code,
            "device": args.device,
            "depth": args.depth,
            "tag": point.tag,
            "search_places": args.search_places,
            "search_this_area": getattr(args, "search_this_area", True),
        }
        if args.se_domain:
            task["se_domain"] = args.se_domain
        if args.method == "standard":
            task["priority"] = 1
        elif args.method == "priority":
            task["priority"] = 2
        tasks.append(task)
    return tasks


def call_dataforseo_live_task(task: dict[str, Any], timeout: int) -> dict[str, Any]:
    return http_json(DATAFORSEO_MAPS_LIVE_URL, timeout=timeout, payload=[task])


def call_dataforseo_live(tasks: list[dict[str, Any]], timeout: int) -> dict[str, Any]:
    """Call the live endpoint once per task and combine the results.

    DataForSEO queue endpoints support larger task arrays, but the Google Maps
    live endpoint currently rejects multi-task payloads with "You can set only
    one task at a time." The fan-out is intentional for this POC.
    """
    combined: dict[str, Any] = {
        "version": "fanout",
        "status_code": 20000,
        "status_message": "Ok.",
        "time": None,
        "cost": 0,
        "tasks_count": len(tasks),
        "tasks_error": 0,
        "tasks": [],
    }
    for index, task in enumerate(tasks, start=1):
        print(f"  point {index}/{len(tasks)} {task.get('tag')}", file=sys.stderr)
        payload = call_dataforseo_live_task(task, timeout)
        combined["cost"] += float(payload.get("cost") or 0)
        task_items = payload.get("tasks") or []
        if not task_items:
            combined["tasks_error"] += 1
            combined["tasks"].append(
                {
                    "status_code": payload.get("status_code") or 50000,
                    "status_message": payload.get("status_message") or "No task returned",
                    "data": task,
                    "result": [],
                    "cost": 0,
                }
            )
            continue
        returned_task = task_items[0]
        returned_task.setdefault("data", task)
        status_code = int(returned_task.get("status_code") or 0)
        if status_code >= 40000 and status_code != NO_SEARCH_RESULTS_STATUS:
            combined["tasks_error"] += 1
        combined["tasks"].append(returned_task)
    return combined


def http_json(url: str, timeout: int, payload: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Use the shared kit after the runner has checked its execution/spend gates.

    Lazy import preserves credential-free estimates and offline report examples.
    Raw task statuses remain available to the queue and evidence parsers.
    """
    try:
        from legends_dataforseo import API_ROOT, api_request
    except ImportError as exc:
        raise RuntimeError(
            "Fresh scans require legends-dataforseo-kit. "
            "Run: python -m pip install -r requirements-dataforseo.txt"
        ) from exc
    if not url.startswith(API_ROOT + "/"):
        raise ValueError("Only the official DataForSEO v3 API is supported")
    return api_request(url[len(API_ROOT):], payload, timeout=timeout,
                       confirm=payload is not None, consumer="legends-geogrid")


def call_dataforseo_standard(tasks: list[dict[str, Any]], timeout: int, poll_seconds: int, poll_interval: int) -> dict[str, Any]:
    task_ids: list[str] = []
    post_cost = 0.0
    post_errors = 0
    post_tasks: list[dict[str, Any]] = []
    post_responses: list[dict[str, Any]] = []

    for start in range(0, len(tasks), QUEUE_TASK_BATCH_SIZE):
        batch = tasks[start : start + QUEUE_TASK_BATCH_SIZE]
        print(f"  post batch {start + 1}-{start + len(batch)}", file=sys.stderr)
        post_payload = http_json(DATAFORSEO_MAPS_TASK_POST_URL, timeout=timeout, payload=batch)
        post_responses.append(post_payload)
        for task in post_payload.get("tasks") or []:
            post_tasks.append(task)
            post_cost += float(task.get("cost") or 0)
            if int(task.get("status_code") or 0) >= 40000:
                post_errors += 1
                continue
            task_id = task.get("id")
            if task_id:
                task_ids.append(str(task_id))

    combined: dict[str, Any] = {
        "version": "standard-queue",
        "status_code": 20000 if post_errors == 0 else 20100,
        "status_message": "Ok." if post_errors == 0 else "Task post completed with errors.",
        "time": None,
        "cost": post_cost,
        "tasks_count": len(tasks),
        "tasks_error": post_errors,
        "post_response": {
            "status_code": 20000 if post_errors == 0 else 20100,
            "status_message": "Aggregated queue task_post responses.",
            "tasks_count": len(tasks),
            "tasks_error": post_errors,
            "tasks": post_tasks,
        },
        "post_responses": post_responses,
        "tasks": [],
    }

    deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=poll_seconds)
    pending = set(task_ids)
    last_payloads: dict[str, dict[str, Any]] = {}

    while pending and dt.datetime.now(dt.timezone.utc) < deadline:
        for task_id in list(pending):
            print(f"  poll {task_id}", file=sys.stderr)
            get_url = DATAFORSEO_MAPS_TASK_GET_ADVANCED_URL.format(task_id=task_id)
            get_payload = http_json(get_url, timeout=timeout)
            last_payloads[task_id] = get_payload
            get_tasks = get_payload.get("tasks") or []
            if not get_tasks:
                continue
            get_task = get_tasks[0]
            status_code = int(get_task.get("status_code") or 0)
            if status_code in {20000, NO_SEARCH_RESULTS_STATUS}:
                combined["tasks"].append(get_task)
                pending.remove(task_id)
            elif status_code >= 40000 and status_code not in {40601, 40602}:
                combined["tasks_error"] += 1
                combined["tasks"].append(get_task)
                pending.remove(task_id)
        if pending:
            import time

            time.sleep(poll_interval)

    for task_id in sorted(pending):
        combined["tasks_error"] += 1
        fallback = (last_payloads.get(task_id, {}).get("tasks") or [{}])[0]
        fallback.setdefault("id", task_id)
        fallback.setdefault("status_code", 40602)
        fallback.setdefault("status_message", "Task was not ready before poll timeout")
        fallback.setdefault("result", [])
        combined["tasks"].append(fallback)

    return combined


def item_domain(item: dict[str, Any]) -> str:
    return str(item.get("domain") or item.get("url") or "")


def canonical_domain(value: str | None) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    parsed = urlparse(text if "://" in text else f"//{text}")
    host = (parsed.hostname or "").rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def domain_matches(candidate: str | None, target: str | None) -> bool:
    candidate_host = canonical_domain(candidate)
    target_host = canonical_domain(target)
    return bool(
        candidate_host
        and target_host
        and (candidate_host == target_host or candidate_host.endswith(f".{target_host}"))
    )


def match_score(item: dict[str, Any], args: argparse.Namespace) -> float:
    title_norm = normalize(str(item.get("title") or ""))
    target_norm = normalize(args.target_name)
    cid = str(item.get("cid") or "")
    place_id = str(item.get("place_id") or "")

    if args.target_cid or args.target_place_id:
        return float((not args.target_cid or cid == str(args.target_cid)) and
                     (not args.target_place_id or place_id == str(args.target_place_id)))
    if domain_matches(item_domain(item), args.target_domain):
        return 0.95
    if target_norm and title_norm == target_norm:
        return 0.92
    if target_norm and title_norm and (target_norm in title_norm or title_norm in target_norm):
        return 0.86
    if target_norm and title_norm:
        return SequenceMatcher(None, title_norm, target_norm).ratio()
    return 0.0


def organic_maps_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Exclude ad item types and explicitly paid Maps search placements."""
    return [item for item in items if item.get("type") in {None, "maps_search"}
            and not item.get("is_paid")]


def organic_rank(item: dict[str, Any]) -> int | None:
    """Missing group rank is unknown; absolute position can include paid items."""
    value = item.get("rank_group")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def summarize_item(item: dict[str, Any]) -> dict[str, Any]:
    rating = item.get("rating") or {}
    return {
        "rank": organic_rank(item),
        "rank_group": item.get("rank_group"),
        "rank_absolute": item.get("rank_absolute"),
        "title": item.get("title"),
        "category": item.get("category"),
        "domain": item.get("domain"),
        "address": item.get("address"),
        "rating": rating.get("value") if isinstance(rating, dict) else None,
        "votes_count": rating.get("votes_count") if isinstance(rating, dict) else None,
        "cid": item.get("cid"),
        "place_id": item.get("place_id"),
        "latitude": item.get("latitude"),
        "longitude": item.get("longitude"),
    }


def extract_items(task: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    if int(task.get("status_code") or 0) == NO_SEARCH_RESULTS_STATUS:
        return [], None  # Provider's explicit terminal "No Search Results." response.
    if int(task.get("status_code") or 0) != 20000:
        return [], str(task.get("status_message") or "DataForSEO task error")
    results = task.get("result") or []
    if not results:
        return [], None  # Successful empty viewport (documented with search_places=false).
    items = results[0].get("items") or []
    return [item for item in items if isinstance(item, dict)], None


def parse_results(payload: dict[str, Any], points: list[GridPoint], args: argparse.Namespace) -> list[PointResult]:
    point_by_tag = {point.tag: point for point in points}
    results_by_tag: dict[str, PointResult] = {}

    for index, task in enumerate(payload.get("tasks") or []):
        fallback = points[index] if index < len(points) else None
        tag = (task.get("data") or {}).get("tag") or task.get("tag") or (fallback.tag if fallback else "")
        point = point_by_tag.get(str(tag))
        if point is None or point.tag in results_by_tag:
            continue
        raw_items, error = extract_items(task)
        items = organic_maps_items(raw_items)

        best_item = None
        best_score = 0.0
        for item in items:
            score = match_score(item, args)
            if score > best_score:
                best_score = score
                best_item = item

        if best_score < args.match_threshold:
            best_item = None

        ambiguous = False
        if args.target_domain and not args.target_cid and not args.target_place_id:
            candidates = [item for item in items if domain_matches(item_domain(item), args.target_domain)]
            # Only proven duplicate records may collapse into a single branch.
            identities = {(str(item.get("cid")) if item.get("cid") else
                           str(item.get("place_id")) if item.get("place_id") else
                           f"unidentified-record-{index}") for index, item in enumerate(candidates)}
            ambiguous = len(identities) > 1
            if ambiguous:
                best_item = None
                error = "Ambiguous domain branches; supply target CID or place ID"

        rank = None
        if best_item:
            rank = organic_rank(best_item)
        invalid_target_rank = best_item is not None and rank is None
        if invalid_target_rank:
            error = "Matched target has no valid organic rank; visibility is unresolved"

        observed_ranks = tuple(sorted({organic_rank(item) for item in items} - {None}))
        depth = getattr(args, "depth", 20)
        depth_reached = set(range(1, depth + 1)).issubset(observed_ranks)
        status = ("ambiguous_target" if ambiguous else "invalid_target_rank" if invalid_target_rank else
                  "provider_error" if error else "found" if rank is not None else
                  "empty_results" if not raw_items else "no_organic_results" if not items else
                  "not_returned_depth_reached" if depth_reached
                  else "not_returned_incomplete")

        results_by_tag[point.tag] = PointResult(
            point=point,
            rank=rank,
            matched_item=summarize_item(best_item) if best_item else None,
            top_items=[summarize_item(item) for item in sorted(items, key=lambda item: organic_rank(item) or math.inf)[: args.top_competitors]],
            error=error,
            status=status,
            returned_items_count=len(raw_items),
            organic_items_count=len(items),
            observed_ranks=observed_ranks,
            sampled_at=provider_sampled_at(task),
        )

    return [
        results_by_tag.get(
            point.tag,
            PointResult(
                point=point,
                rank=None,
                matched_item=None,
                top_items=[],
                error="No API result returned for this coordinate",
                status="missing_result",
            ),
        )
        for point in points
    ]


def rank_symbol(rank: int | None, is_center: bool = False) -> str:
    if rank is None or rank < 1:
        value = "-"
    elif rank <= 9:
        value = str(rank)
    elif rank <= 20:
        value = "+"
    else:
        value = "-"
    return f"[{value}]" if is_center else f" {value} "


def rank_class(rank: int | None) -> str:
    # Rank 0 is a common provider sentinel for "not ranked".
    if rank is None or rank < 1:
        return "rank-none"
    if rank == 1:
        return "rank-one"
    if rank <= 3:
        return "rank-top3"
    if rank <= 10:
        return "rank-visible"
    if rank <= 20:
        return "rank-buried"
    return "rank-none"


STATUS_LABELS = {
    "found": "Found",
    "not_returned_depth_reached": "Not in the full returned list",
    "not_returned_incomplete": "Short list, target absent (unknown)",
    "empty_results": "No results returned (unknown)",
    "no_organic_results": "No organic Maps results (unknown)",
    "ambiguous_target": "Ambiguous target identity",
    "invalid_target_rank": "Target matched without a valid rank",
    "provider_error": "Provider error",
    "missing_result": "No API result for this point",
}


def result_class(result: PointResult) -> str:
    """Colour class that keeps a measured miss apart from missing evidence."""
    if result.rank is not None:
        return rank_class(result.rank)
    if result.error and result.status != "ambiguous_target":
        return "rank-error"
    if result.status == "not_returned_depth_reached":
        return "rank-none"
    if result.status == "empty_results":
        return "rank-empty"
    return "rank-short"


def calculate_metrics(results: list[PointResult]) -> dict[str, Any]:
    ranks = [result.rank for result in results
             if result.rank is not None and result.rank >= 1 and not result.error]
    top3 = [rank for rank in ranks if rank <= 3]
    visible = [rank for rank in ranks if rank <= 10]
    total = len(results)
    error_points = sum(1 for result in results if result.error)
    def eligible(cutoff: int) -> int:
        return sum(1 for result in results if not result.error and
                   (result.rank is not None or set(range(1, cutoff + 1)).issubset(result.observed_ranks)))
    top3_denominator, visible_denominator = eligible(3), eligible(10)
    return {
        "points": total,
        "found_points": len(ranks),
        "top3_points": len(top3),
        "visible_points": len(visible),
        "solv": round((len(top3) / top3_denominator) * 100, 1) if top3_denominator else None,
        "visible_share": round((len(visible) / visible_denominator) * 100, 1) if visible_denominator else None,
        "top3_eligible_points": top3_denominator,
        "visible_eligible_points": visible_denominator,
        "average_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
        "not_found_points": sum(1 for result in results if result.status.startswith("not_returned")),
        "empty_result_points": sum(1 for result in results if result.status == "empty_results"),
        "incomplete_result_points": sum(1 for result in results if result.status == "not_returned_incomplete"),
        "status_counts": {state: sum(result.status == state for result in results)
                          for state in sorted({result.status for result in results})},
        "error_points": error_points,
    }


def format_share(value: float | None) -> str:
    return "N/A" if value is None else f"{value}%"


def prospecting_verdict(metrics: dict[str, Any]) -> tuple[str, str]:
    if metrics.get("status_counts", {}).get("ambiguous_target"):
        return ("Ambiguous business identity",
                "Multiple branches match the domain. Supply the intended branch CID or place ID before interpreting its coverage.")
    if int(metrics.get("error_points") or 0):
        return (
            "Incomplete scan",
            "One or more coordinates did not return a usable API result. Retry those points before interpreting coverage.",
        )
    if (metrics.get("empty_result_points") or metrics.get("incomplete_result_points") or
            metrics.get("status_counts", {}).get("no_organic_results") or
            metrics.get("solv") is None or metrics.get("visible_share") is None):
        return ("Measurement needs calibration",
                "Empty or short result sets do not establish a rank beyond depth or an absence of market demand. Review viewport settings before drawing coverage conclusions.")
    solv = float(metrics["solv"])
    visible = float(metrics["visible_share"])
    if solv < 20 and visible < 35:
        return (
            "High outreach opportunity",
            "The business is not consistently present in the local top 3 and has a clear visibility gap outside its immediate strongest point.",
        )
    if solv < 50:
        return (
            "Moderate outreach opportunity",
            "The business has a foothold, but the map shows enough weak coverage to justify a targeted local SEO conversation.",
        )
    return (
        "Retention / defense opportunity",
        "The business already has meaningful coverage; the angle is competitor defense, review velocity, and protecting strong zones.",
    )


def weak_zone_summary(results: list[PointResult], grid_size: int) -> str:
    labels = {
        (0, 0): "northwest",
        (0, grid_size // 2): "north",
        (0, grid_size - 1): "northeast",
        (grid_size // 2, 0): "west",
        (grid_size // 2, grid_size // 2): "center",
        (grid_size // 2, grid_size - 1): "east",
        (grid_size - 1, 0): "southwest",
        (grid_size - 1, grid_size // 2): "south",
        (grid_size - 1, grid_size - 1): "southeast",
    }
    weak = []
    for result in results:
        if not result.error and ((result.rank is not None and result.rank > 3) or
                                 (result.rank is None and {1, 2, 3}.issubset(result.observed_ranks))):
            label = labels.get((result.point.row, result.point.col), result.point.tag)
            weak.append(label)
    if not weak:
        return "No weak zones established by the eligible measurements."
    return "Weakest coverage appears around: " + ", ".join(weak[:6]) + ("." if len(weak) <= 6 else ", and more.")


def competitor_counts(results: list[PointResult]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for result in results:
        if result.error and result.status != "ambiguous_target":
            continue
        seen = set()
        for item in result.top_items:
            title = item.get("title")
            rank = item.get("rank")
            if not title or type(rank) is not int or not 1 <= rank <= 3 or title in seen:
                continue
            seen.add(title)
            counts[title] = counts.get(title, 0) + 1
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:10]


def render_ascii_grid(results: list[PointResult], grid_size: int) -> str:
    by_cell = {(result.point.row, result.point.col): result for result in results}
    center = grid_size // 2
    lines = ["     W -------- E"]
    for row in range(grid_size):
        prefix = "  N " if row == 0 else ("  S " if row == grid_size - 1 else "  | ")
        cells = []
        for col in range(grid_size):
            result = by_cell.get((row, col))
            cells.append(rank_symbol(result.rank, is_center=(row == center and col == center)) if result else "?")
        lines.append(prefix + " ".join(cells))
    return "\n".join(lines)


def render_markdown(args: argparse.Namespace, results: list[PointResult], payload: dict[str, Any], started_at: str) -> str:
    metrics = calculate_metrics(results)
    verdict, verdict_reason = prospecting_verdict(metrics)
    weak_summary = weak_zone_summary(results, args.grid_size)
    grid = render_ascii_grid(results, args.grid_size)
    competitors = competitor_counts(results)
    actual_cost = sum(float(task.get("cost") or 0) for task in payload.get("tasks") or [])
    if payload.get("cost"):
        actual_cost = float(payload.get("cost") or actual_cost)
    estimated_live = estimate_scan_cost(len(results), args.depth, "live")
    estimated_priority = estimate_scan_cost(len(results), args.depth, "priority")
    estimated_standard = estimate_scan_cost(len(results), args.depth, "standard")

    lines = [
        f"# Local SEO Geo-Grid Proof: {args.target_name}",
        "",
        f"- Generated: {started_at}",
        f"- Keyword: `{args.keyword}`",
        f"- Location: {args.location_label}",
        f"- Center: `{args.center_lat:.7f},{args.center_lng:.7f}`",
        f"- Grid: {args.grid_size}x{args.grid_size} ({len(results)} points), radius {args.radius_km:g} km",
        f"- Data source: DataForSEO Google Maps SERP {args.method}",
        f"- Measurement settings: `{json.dumps(measurement_settings(args), sort_keys=True)}`",
        f"- Estimated cost: ${estimated_live:.4f} live, ${estimated_priority:.4f} priority, or ${estimated_standard:.4f} standard",
        f"- Reported API cost: ${actual_cost:.4f}" if actual_cost else "- Reported API cost: not returned in payload",
        "",
        "## Heatmap",
        "",
        "```text",
        grid,
        "```",
        "",
        "Legend: `1` is rank 1, `2-3` is top 3, `4-9` is visible, `+` is rank 10-20, `-` has no numeric rank. See each point's status; absence does not establish a rank beyond depth.",
        "",
        "## Prospecting Verdict",
        "",
        f"- Verdict: {verdict}",
        f"- Why: {verdict_reason}",
        f"- Weak-zone narrative: {weak_summary}",
        "- Interpretation: compare identical measurement settings; calibrate short or empty viewports before making recommendations.",
        f"- Trust receipt: raw DataForSEO request, response, and parsed grid are saved in this run folder.",
        "",
        "## Metrics",
        "",
        f"- Observed top-3 share: {format_share(metrics['solv'])} ({metrics['top3_points']}/{metrics['top3_eligible_points']} eligible points)",
        f"- Observed top-10 share: {format_share(metrics['visible_share'])} ({metrics['visible_points']}/{metrics['visible_eligible_points']} eligible points)",
        "- Denominators include a found target or a complete returned rank sequence through the cutoff. Excluded points remain unknown; these shares are not whole-market estimates. N/A means no eligible measurements.",
        f"- Average rank where found: {metrics['average_rank'] if metrics['average_rank'] is not None else 'no data'}",
        f"- Not found: {metrics['not_found_points']} points",
        f"- API/result errors: {metrics['error_points']} points",
        f"- Point statuses: {json.dumps(metrics['status_counts'], sort_keys=True)}",
        "",
        "## Grid Details",
        "",
        "| Point | Coordinate | Rank | Matched title | Top result | Status | Returned items |",
        "|---|---:|---:|---|---|---|---:|",
    ]

    for result in results:
        matched = result.matched_item or {}
        top = result.top_items[0] if result.top_items else {}
        lines.append(
            "| "
            + result.point.tag
            + " | "
            + f"{result.point.lat:.6f},{result.point.lng:.6f}"
            + " | "
            + (str(result.rank) if result.rank is not None else "-")
            + " | "
            + str(matched.get("title") or "-").replace("|", "\\|")
            + " | "
            + str(top.get("title") or "-").replace("|", "\\|")
            + f" | {result.status} | {result.returned_items_count} |"
        )

    lines.extend(["", "## Repeated Top Competitors", ""])
    if competitors:
        for title, count in competitors:
            lines.append(f"- {title}: observed in the organic top 3 at {count} sampled points")
        lines.append("- Counts use retained organic group ranks 1–3, once per title per point. Short lists and competitor retention limits can omit appearances; counts are not market shares.")
    else:
        lines.append("- no data")

    lines.extend(
        [
            "",
            "## Why This Beats A Commodity Heatmap",
            "",
            "- It uses source receipts, not screenshots only.",
            "- It distinguishes not-found, visible, and top-3 coverage.",
            "- It names repeated competitor pressure by grid point.",
            "- It supports affordability mode (`standard` queue) for bulk prospecting and live mode for demos.",
            "- It can be plugged into Local SEO Brain so recommendations cite GBP, website, review, citation, and map-grid evidence together.",
            "",
            "## Notes",
            "",
            "- If the target is not found but a human can see it on Google Maps, tighten matching with `--target-cid`, `--target-place-id`, or `--target-domain`.",
            "- For prospecting, run 3x3 first, then escalate weak/high-value prospects to 5x5 or 7x7.",
            "- Do not use Google Places as the rank-tracking backbone; it returns place data, not a search-rank grid.",
        ]
    )
    return "\n".join(lines) + "\n"


def render_html(args: argparse.Namespace, results: list[PointResult], markdown_path: Path) -> str:
    metrics = calculate_metrics(results)
    verdict, verdict_reason = prospecting_verdict(metrics)
    weak_summary = weak_zone_summary(results, args.grid_size)
    from report_street_html import street_map_panel
    street_panel = street_map_panel(args, results)
    title = f"legends-geogrid - {args.target_name}"
    grid_size = args.grid_size
    compact = grid_size > 7
    wide = grid_size > 9

    # Schematic local east/north distances. A supplied image has no extent or
    # projection contract, so it must not appear underneath geographic pins.
    def offsets(point: GridPoint) -> tuple[float, float]:
        longitude_delta = (point.lng - args.center_lng + 180) % 360 - 180
        return (longitude_delta * 111.32 * math.cos(math.radians(args.center_lat)),
                (point.lat - args.center_lat) * 111.32)
    extent = max([abs(value) for result in results for value in offsets(result.point)] or [0])
    half_width_km = max(1, math.ceil(extent * 1.2))
    # Size pins from the physical point spacing so dense grids never overlap.
    spacing_km = (2 * args.radius_km / (grid_size - 1)) if grid_size > 1 else args.radius_km
    pin_size = max(1.5, min(12.0, spacing_km / (2 * half_width_km) * 100 * 0.86))

    cells = []
    pins = []
    center_index = grid_size // 2
    for result in results:
        label = "-" if result.rank is None else str(result.rank)
        if result.rank is None and result.status == "empty_results":
            label = ""
        matched_title = (result.matched_item or {}).get("title") or STATUS_LABELS.get(result.status, result.status)
        tooltip = f"{result.point.tag} | {result.point.lat:.6f},{result.point.lng:.6f} | {matched_title}"
        east_km, north_km = offsets(result.point)
        left = 50 + east_km / (2 * half_width_km) * 100
        top = 50 - north_km / (2 * half_width_km) * 100
        is_center = result.point.row == center_index and result.point.col == center_index
        center_class = " center-pin" if is_center else ""
        css = result_class(result)
        tag = "" if compact else f"<small>{html.escape(result.point.tag)}</small>"
        cells.append(
            f'<div class="cell {css}{center_class}" title="{html.escape(tooltip)}">'
            f'<span>{html.escape(label)}</span>{tag}</div>'
        )
        pins.append(
            f'<div class="rank-pin {css}{center_class}" '
            f'style="left:{left:.3f}%;top:{top:.3f}%;" title="{html.escape(tooltip)}">'
            f'<span>{html.escape(label)}</span>{tag}</div>'
        )
    competitors = competitor_counts(results)[:6]
    max_count = max([count for _, count in competitors] or [1])
    competitor_rows = "".join(
        f'<div class="bar-row"><span>{html.escape(title)}</span><b style="width:{(count / max_count) * 100:.1f}%"></b><em>{count}</em></div>'
        for title, count in competitors
    )
    status_rows = "".join(
        f'<tr><td>{html.escape(STATUS_LABELS.get(state, state))}<br><code>{html.escape(state)}</code></td><td>{count}</td></tr>'
        for state, count in sorted(metrics["status_counts"].items(), key=lambda pair: -pair[1])
    )
    settings_rows = "".join(
        f'<tr><th><code>{html.escape(str(key))}</code></th><td>{html.escape(str(value))}</td></tr>'
        for key, value in measurement_settings(args).items()
    )
    map_surface = '<div class="schematic-north">N</div>'
    map_layer_note = (f"Schematic local east/north distances, approximate kilometres; north up. "
                      f"Extent: {half_width_km} km each side of center; points {spacing_km:.2f} km apart. "
                      "No street basemap. Provider zoom controls acquisition only.")
    if getattr(args, "map_image", ""):
        map_layer_note += " Supplied image omitted because its geographic extent is unspecified."
    layout_class = "layout layout-wide" if wide else "layout"
    grid_class = "grid grid-compact" if compact else "grid"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: Arial, sans-serif; margin: 0; color: #17202a; background: #f6f7f9; }}
    main {{ max-width: 1120px; margin: 0 auto; padding-bottom: 32px; }}
    header {{ padding: 28px 32px 20px; background: #ffffff; border-bottom: 1px solid #d7dde5; }}
    h1 {{ font-size: 26px; margin: 0 0 8px; }}
    .meta {{ color: #52606d; }}
    .metrics {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; padding: 20px 32px 0; }}
    .metric {{ background: white; border: 1px solid #d7dde5; border-radius: 8px; padding: 14px; color: #52606d; font-size: 14px; }}
    .metric strong {{ display: block; font-size: 24px; color: #17202a; margin-bottom: 4px; }}
    .layout {{ display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(0, .55fr); gap: 20px; padding: 20px 32px 0; }}
    .side {{ display: grid; gap: 20px; align-content: start; }}
    .layout-wide {{ grid-template-columns: minmax(0, 1fr); }}
    .layout-wide .side {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    .supporting {{ padding: 20px 32px 0; }}
    .panel {{ background: #fff; border: 1px solid #d7dde5; border-radius: 8px; padding: 18px; min-width: 0; }}
    .panel h2 {{ margin: 0 0 12px; font-size: 18px; }}
    .panel h3 {{ margin: 18px 0 8px; font-size: 15px; }}
    .map-shell {{ position: relative; aspect-ratio: 1; width: 100%; max-width: 820px; margin: 0 auto; overflow: hidden; border-radius: 8px; border: 1px solid #c9d3df; background: #eef2f6; background-image: linear-gradient(#d5dee8 1px, transparent 1px), linear-gradient(90deg, #d5dee8 1px, transparent 1px); background-size: 25% 25%; container-type: inline-size; --pin: {pin_size:.3f}; }}
    .schematic-north {{ position: absolute; top: 8px; left: 50%; transform: translateX(-50%); font-weight: bold; z-index: 3; color: #52606d; }}
    .pin-layer {{ position: absolute; inset: 0; z-index: 2; }}
    .rank-pin {{ position: absolute; width: calc(var(--pin) * 1%); aspect-ratio: 1; transform: translate(-50%, -50%); border-radius: 999px; display: flex; flex-direction: column; align-items: center; justify-content: center; border: 2px solid #fff; box-shadow: 0 2px 6px rgba(15, 23, 42, .3); font-weight: 800; overflow: hidden; }}
    .rank-pin span {{ font-size: max(9px, calc(var(--pin) * .45cqw)); line-height: 1; }}
    .rank-pin small {{ font-size: max(7px, calc(var(--pin) * .16cqw)); margin-top: 2px; opacity: .84; }}
    .center-pin {{ outline: 3px solid #155eef; outline-offset: 2px; z-index: 3; }}
    .map-legend {{ display: flex; flex-wrap: wrap; gap: 8px 16px; margin-top: 14px; color: #52606d; font-size: 13px; }}
    .legend-dot {{ display: inline-block; width: 12px; height: 12px; border-radius: 999px; margin-right: 5px; vertical-align: -2px; }}
    .legend-ring {{ display: inline-block; width: 12px; height: 12px; border-radius: 999px; margin-right: 5px; vertical-align: -2px; outline: 3px solid #155eef; outline-offset: 1px; }}
    .grid {{ display: grid; grid-template-columns: repeat({grid_size}, minmax(0, 1fr)); gap: 8px; container-type: inline-size; }}
    .grid-compact {{ gap: 3px; }}
    .cell {{ aspect-ratio: 1; border-radius: 6px; display: flex; flex-direction: column; align-items: center; justify-content: center; border: 1px solid rgba(0,0,0,.08); min-width: 0; }}
    .cell span {{ font-size: max(9px, calc(55cqw / {grid_size})); font-weight: 700; line-height: 1; }}
    .cell small {{ margin-top: 6px; color: rgba(0,0,0,.55); }}
    .cell.center-pin {{ outline-offset: 1px; }}
    .rank-one {{ background: #0f9f6e; color: white; }}
    .rank-top3 {{ background: #8bd450; color: #102a12; }}
    .rank-visible {{ background: #ffd166; color: #3b2f00; }}
    .rank-buried {{ background: #f79d65; color: #3a1600; }}
    .rank-none {{ background: #e55b5b; color: white; }}
    .rank-short {{ background: #c3cad3; color: #3e4c59; }}
    .rank-empty {{ background: #f1f4f7; color: #9aa5b1; border: 1px dashed #b8c2cc; box-shadow: none; }}
    .rank-error {{ background: #3e4c59; color: white; }}
    .bar-row {{ position: relative; display: grid; grid-template-columns: minmax(0, 1fr) 36px; gap: 8px; align-items: center; margin: 8px 0; min-height: 30px; }}
    .bar-row b {{ position: absolute; left: 0; top: 0; bottom: 0; background: #dbeafe; border-radius: 6px; z-index: 0; }}
    .bar-row span, .bar-row em {{ position: relative; z-index: 1; padding: 0 8px; font-style: normal; overflow-wrap: anywhere; }}
    .bar-row em {{ text-align: right; font-weight: 700; }}
    .verdict {{ font-weight: 700; font-size: 16px; margin: 0 0 8px; }}
    p {{ line-height: 1.45; margin: 0 0 10px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    td, th {{ padding: 6px 4px; border-bottom: 1px solid #edf0f3; text-align: left; vertical-align: top; overflow-wrap: anywhere; }}
    td:last-child {{ text-align: right; }}
    th {{ font-weight: normal; color: #52606d; width: 40%; }}
    .settings td {{ text-align: left; }}
    details {{ margin-top: 14px; }}
    summary {{ cursor: pointer; color: #155eef; }}
    code {{ font-size: 11px; color: #7b8794; }}
    .notes {{ margin-top: 12px; color: #52606d; font-size: 13px; line-height: 1.45; }}
    a {{ color: #155eef; }}
    @media (max-width: 760px) {{
      header, .metrics, .layout, .supporting {{ padding-left: 16px; padding-right: 16px; }}
      .metrics {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .layout, .layout-wide .side {{ grid-template-columns: minmax(0, 1fr); }}
    }}
  </style>
</head>
<body>
  <main>
    <header>
      <h1>{html.escape(title)}</h1>
      <div class="meta">Keyword: {html.escape(args.keyword)} | {html.escape(args.location_label)} | {grid_size}x{grid_size}, {args.radius_km:g} km radius | DataForSEO {html.escape(args.method)}</div>
    </header>
    <section class="metrics">
      <div class="metric"><strong>{format_share(metrics['solv'])}</strong>Observed top-3 share ({metrics['top3_eligible_points']} eligible)</div>
      <div class="metric"><strong>{format_share(metrics['visible_share'])}</strong>Observed top-10 share ({metrics['visible_eligible_points']} eligible)</div>
      <div class="metric"><strong>{metrics['average_rank'] if metrics['average_rank'] is not None else 'no data'}</strong>Avg rank where found</div>
      <div class="metric"><strong>{metrics['found_points']} / {metrics['points']}</strong>Points where found</div>
    </section>
    <section class="{layout_class}">
      <div class="panel">
        {street_panel}
        <details><summary>Coordinate-only diagnostic (no street map)</summary>
        <h2>Rank origins (schematic diagnostic)</h2>
        <div class="map-shell">
          {map_surface}
          <div class="pin-layer">{''.join(pins)}</div>
        </div>
        <div class="map-legend">
          <span><i class="legend-dot rank-one"></i>rank 1</span>
          <span><i class="legend-dot rank-top3"></i>rank 2-3</span>
          <span><i class="legend-dot rank-visible"></i>rank 4-10</span>
          <span><i class="legend-dot rank-buried"></i>rank 11-20</span>
          <span><i class="legend-dot rank-none"></i>not in full returned list</span>
          <span><i class="legend-dot rank-short"></i>short list, target absent (unknown)</span>
          <span><i class="legend-dot rank-empty"></i>no results (unknown)</span>
          <span><i class="legend-ring"></i>business center</span>
        </div>
        <div class="notes">{html.escape(map_layer_note)} Hover a point for its tag, coordinates and status.</div>
        </details>
      </div>
      <div class="side">
        <aside class="panel">
          <h2>Competitor pressure</h2>
          <p class="notes">Points where each business appears in the top 3.</p>
          {competitor_rows or '<p>no data</p>'}
        </aside>
        <aside class="panel">
          <h2>Prospecting verdict</h2>
          <p class="verdict">{html.escape(verdict)}</p>
          <p>{html.escape(verdict_reason)}</p>
          <p>{html.escape(weak_summary)}</p>
          <h3>Point status</h3>
          <table>{status_rows}</table>
          <details><summary>Measurement settings</summary><table class="settings">{settings_rows}</table></details>
          <div class="notes">Rank pins: DataForSEO Google Maps SERP results. A missing rank is not a claim of rank beyond depth or no market. Shares exclude points without a found target or a complete returned rank sequence through the cutoff; they are not whole-market estimates.</div>
          <p class="notes"><a href="{html.escape(markdown_path.name)}">Open Markdown report</a></p>
        </aside>
      </div>
    </section>
    <section class="supporting">
      <div class="panel"><h2>Rank grid data</h2><div class="{grid_class}">{''.join(cells)}</div></div>
    </section>
  </main>
</body>
</html>
"""


def _safe_local_path(value: str | Path) -> Path:
    p = Path(value).expanduser().absolute()
    for idx, part in enumerate((p, *p.parents)):
        if idx > 0 and sys.platform == "darwin" and part in {Path("/var"), Path("/tmp"), Path("/etc")}:
            continue
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise ValueError("Refusing to access symlink or junction path.")
        try:
            st = part.lstat()
            if getattr(st, "st_reparse_tag", 0) == 0xA0000003 or (
                getattr(st, "st_file_attributes", 0) & 0x400
            ):
                raise ValueError("Refusing to access Windows reparse point.")
        except OSError:
            continue
    return p


def write_outputs(args: argparse.Namespace, tasks: list[dict[str, Any]], payload: dict[str, Any], results: list[PointResult]) -> dict[str, str]:
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    run_slug = f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{normalize(args.target_name)[:32] or 'target'}"
    output_root = _safe_local_path(args.output_dir).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    output_dir = Path(tempfile.mkdtemp(prefix=run_slug + "-", dir=output_root))

    raw_payload = output_dir / "dataforseo-response.raw.json"
    raw_tasks = output_dir / "dataforseo-request-tasks.json"
    parsed_json = output_dir / "parsed-grid.json"
    markdown_path = output_dir / "heatmap-report.md"
    html_path = output_dir / "heatmap-report.html"

    raw_tasks.write_text(json.dumps(tasks, indent=2), encoding="utf-8")
    raw_payload.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    parsed_json.write_text(
        json.dumps(
            {
                "target": args.target_name,
                "generated_at": started_at,
                "keyword": args.keyword,
                "location": args.location_label,
                "measurement_settings": measurement_settings(args),
                "metrics": calculate_metrics(results),
                "results": [
                    {
                        "point": result.point.__dict__,
                        "rank": result.rank,
                        "matched_item": result.matched_item,
                        "top_items": result.top_items,
                        "error": result.error,
                        "status": result.status,
                        "returned_items_count": result.returned_items_count,
                        "organic_items_count": result.organic_items_count,
                        "observed_ranks": list(result.observed_ranks),
                        "sampled_at": result.sampled_at,
                    }
                    for result in results
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    markdown_path.write_text(render_markdown(args, results, payload, started_at), encoding="utf-8")
    html_path.write_text(render_html(args, results, markdown_path), encoding="utf-8")
    report_config = output_dir / "report-config.json"
    report_config.write_text(json.dumps({
        "schema_version": 1,
        "business": {"name": args.target_name, "location": args.location_label,
                     "lat": args.center_lat, "lng": args.center_lng},
        "thesis": "Visibility may vary across the sampled search origins.",
        "objectives": ["Review recorded visibility at the sampled origins."],
        "map": {"provider": "auto"},
        "lanes": [{"query_id": "scan", "label": args.keyword, "query": args.keyword,
                   "records_path": parsed_json.name}],
    }, indent=2), encoding="utf-8")


    return {
        "output_dir": str(output_dir),
        "raw_payload": str(raw_payload),
        "raw_tasks": str(raw_tasks),
        "parsed_json": str(parsed_json),
        "markdown": str(markdown_path),
        "html": str(html_path),
        "report_config": str(report_config),
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Estimate or run a DataForSEO Google Maps geo-grid scan")
    parser.add_argument("--method", choices=["live", "priority", "standard"], default="standard")
    parser.add_argument("--keyword", required=True, help="Local-intent keyword, for example 'pizza' or 'emergency dentist'")
    parser.add_argument("--target-name", required=True, help="Business name to match in Maps SERP items")
    parser.add_argument("--center-lat", type=float, required=True)
    parser.add_argument("--center-lng", type=float, required=True)
    parser.add_argument("--location-label", default="Unspecified location")
    parser.add_argument("--radius-km", type=float, default=1.2)
    parser.add_argument("--grid-size", type=int, default=5)
    parser.add_argument("--depth", type=int, default=100)
    parser.add_argument("--zoom", type=int, default=15)
    parser.add_argument("--device", choices=["desktop", "mobile"], default="desktop")
    parser.add_argument("--language-code", default="en")
    parser.add_argument("--se-domain", default="google.com")
    parser.add_argument("--search-places", action="store_true", help="Enable DataForSEO search_places mode")
    parser.add_argument("--search-this-area", action=argparse.BooleanOptionalAction, default=True,
                        help="Constrain to displayed area (default true, matching the previous provider default); --no-search-this-area disables")
    parser.add_argument("--target-domain", default="")
    parser.add_argument("--target-cid", default="")
    parser.add_argument("--target-place-id", default="")
    parser.add_argument("--match-threshold", type=float, default=0.82)
    parser.add_argument("--top-competitors", type=int, default=5)
    parser.add_argument("--output-dir", default="runs")
    parser.add_argument("--map-image", default="", help="Legacy option; unregistered images are omitted from the distance schematic")
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--poll-seconds", type=int, default=360)
    parser.add_argument("--poll-interval", type=int, default=15)
    parser.add_argument("--diagnostic", action="store_true", help="Explicit raw-query scan, not a researched study; normally use tools/study.py")
    parser.add_argument("--execute", action="store_true", help="Spend DataForSEO credits; omitted means estimate only")
    parser.add_argument("--confirm-cost-usd", type=float, default=0.0, help="Required maximum estimated spend when --execute is used")
    parser.add_argument("--estimate-only", action="store_true", help="Deprecated compatibility flag; estimates are already the default")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    validate_run_args(args)
    if args.execute and not args.diagnostic:
        raise ValueError("Use tools/study.py with a validated research plan, or explicitly select --diagnostic for a raw-query scan")
    points = generate_grid(args.center_lat, args.center_lng, args.grid_size, args.radius_km)
    tasks = build_tasks(args, points)
    live_estimate = estimate_scan_cost(len(tasks), args.depth, "live")
    priority_estimate = estimate_scan_cost(len(tasks), args.depth, "priority")
    standard_estimate = estimate_scan_cost(len(tasks), args.depth, "standard")

    if args.estimate_only or not args.execute:
        print(
            json.dumps(
                {
                    "status": "estimate-only",
                    "execute": False,
                    "measurement_settings": measurement_settings(args),
                    "tasks": len(tasks),
                    "live_estimate_usd": round(live_estimate, 4),
                    "priority_estimate_usd": round(priority_estimate, 4),
                    "standard_estimate_usd": round(standard_estimate, 4),
                    "grid": [point.__dict__ for point in points],
                },
                indent=2,
            )
        )
        return 0

    expected = {
        "live": live_estimate,
        "priority": priority_estimate,
        "standard": standard_estimate,
    }[args.method]
    if expected > args.confirm_cost_usd + 1e-6:
        raise RuntimeError(
            f"Refusing to execute: estimated cost ${expected:.4f} exceeds "
            f"--confirm-cost-usd ${args.confirm_cost_usd:.4f}"
        )

    if args.method == "live":
        print(f"Running {len(tasks)} DataForSEO Maps live tasks (~${live_estimate:.4f})", file=sys.stderr)
        payload = call_dataforseo_live(tasks, timeout=args.timeout)
    else:
        print(f"Posting {len(tasks)} DataForSEO Maps {args.method} queue tasks (~${expected:.4f})", file=sys.stderr)
        payload = call_dataforseo_standard(tasks, timeout=args.timeout, poll_seconds=args.poll_seconds, poll_interval=args.poll_interval)
    results = parse_results(payload, points, args)
    outputs = write_outputs(args, tasks, payload, results)
    metrics = calculate_metrics(results)
    print(json.dumps({"metrics": metrics, "outputs": outputs}, indent=2))
    return 2 if metrics["error_points"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
