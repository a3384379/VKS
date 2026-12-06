"""Evaluate graph pilot monitoring records without changing any project."""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import pairwise
from math import ceil
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, ValidationError
from vks_api.business_graph_contracts import GraphDigest, GraphRecord

from packages.private_files import write_private_file

WINDOW = timedelta(minutes=15)
MIN_REQUESTS = 30
MIN_REVIEWS = 30
MIN_OBSERVATION = timedelta(days=7)
GRAPH_READ_PATH = re.compile(r"^/api/(v3|v5)/projects/([0-9a-fA-F-]{36})/(business-graphs|graph-evolution)(?:/|$)")
GRAPH_READ_ROUTES = {("v3", "business-graphs"), ("v5", "graph-evolution")}


class ProjectScope(GraphRecord):
    project_id: UUID
    scale: str = Field(min_length=1, max_length=48)
    channel: Literal["rules", "background_model", "window_model"]
    baseline_p95_ms: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class ReadObservation(GraphRecord):
    project_id: UUID
    request_id: UUID
    started_at: AwareDatetime
    http_status: int = Field(ge=200, le=599)
    duration_ms: float = Field(ge=0, allow_inf_nan=False)


class ScanObservation(GraphRecord):
    project_id: UUID
    run_id: UUID
    scheduled_at: AwareDatetime
    source_changed_at: AwareDatetime | None = None
    first_suggestion_at: AwareDatetime | None = None
    chapters_processed: int = Field(ge=0)
    chapters_reused: int = Field(ge=0)
    deduplicated_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class QueueObservation(GraphRecord):
    project_id: UUID
    sampled_at: AwareDatetime
    pending_jobs: int = Field(ge=0)


class ReviewObservation(GraphRecord):
    project_id: UUID
    group_id: GraphDigest
    reviewed_at: AwareDatetime
    outcome: Literal["accepted", "dismissed", "deferred"]
    accepted_facts: list[GraphDigest] = Field(default_factory=list)
    conflicting: bool = False
    withdrawn_at: AwareDatetime | None = None


class PreviewObservation(GraphRecord):
    project_id: UUID
    preview_id: UUID
    observed_at: AwareDatetime
    stale_recomputed: bool


class StopIncident(GraphRecord):
    project_id: UUID
    incident_id: UUID
    observed_at: AwareDatetime
    kind: Literal["permission_leak", "history_drift", "partial_commit", "unsupported_business_issue"]


class RolloutObservations(GraphRecord):
    phase: Literal["pilot", "ten_percent", "general"]
    eligible_projects: int = Field(ge=1)
    observed_from: AwareDatetime
    observed_until: AwareDatetime
    projects: list[ProjectScope] = Field(min_length=1)
    complete_read_observation: bool
    reads: list[ReadObservation] = Field(default_factory=list)
    scans: list[ScanObservation] = Field(default_factory=list)
    queues: list[QueueObservation] = Field(default_factory=list)
    reviews: list[ReviewObservation] = Field(default_factory=list)
    previews: list[PreviewObservation] = Field(default_factory=list)
    incidents: list[StopIncident] = Field(default_factory=list)


def ratio(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def percentile(values, fraction):
    return sorted(values)[ceil(len(values) * fraction) - 1] if values else None


def window_start(value):
    value = value.astimezone(UTC)
    return value.replace(minute=value.minute // 15 * 15, second=0, microsecond=0)


def evaluated_windows(reads, baseline, observed_from, observed_until):
    buckets = defaultdict(list)
    for read in reads:
        start = window_start(read.started_at)
        if observed_from <= start and start + WINDOW <= observed_until:
            buckets[start].append(read)
    windows, breaches = [], []
    previous = None
    for start, rows in sorted(buckets.items()):
        count = len(rows)
        errors = sum(read.http_status >= 400 for read in rows)
        p95 = percentile([read.duration_ms for read in rows], 0.95)
        enough = count >= MIN_REQUESTS
        failed = enough and (errors * 100 > count or baseline is not None and p95 > baseline * 1.30)
        if failed and previous and previous["failed"] and start - previous["start"] == WINDOW:
            breaches.append([previous["start"].isoformat(), start.isoformat()])
        previous = {"start": start, "failed": failed}
        windows.append({
            "start": start.isoformat(), "requests": count, "errors": errors, "error_rate": ratio(errors, count),
            "p95_ms": p95, "enough_requests": enough, "limit_exceeded": failed,
        })
    return windows, breaches


def summarize(scans, queues, reviews, previews):
    delays = [
        (scan.first_suggestion_at - scan.source_changed_at).total_seconds()
        for scan in scans if scan.source_changed_at is not None and scan.first_suggestion_at is not None
    ]
    delays.sort()
    middle = len(delays) // 2
    median = (delays[middle] + delays[~middle]) / 2 if delays else None
    chapters_processed = sum(row.chapters_processed for row in scans)
    chapters_reused = sum(row.chapters_reused for row in scans)
    input_tokens = sum(row.input_tokens for row in scans)
    output_tokens = sum(row.output_tokens for row in scans)
    accepted = [row for row in reviews if row.outcome == "accepted"]
    facts = {(row.project_id, fact) for row in accepted for fact in row.accepted_facts}
    effective = len(accepted) + sum(row.outcome == "dismissed" for row in reviews)
    return {
        "scans": len(scans),
        "delay_samples": len(delays),
        "delay_median_s": median,
        "delay_p95_s": percentile(delays, 0.95),
        "queue_samples": len(queues),
        "queue_max": max((row.pending_jobs for row in queues), default=None),
        "chapters_processed": chapters_processed,
        "chapters_reused": chapters_reused,
        "cache_reuse_rate": ratio(chapters_reused, chapters_processed + chapters_reused),
        "deduplicated_calls": sum(row.deduplicated_calls for row in scans),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "accepted_facts": len(facts),
        "tokens_per_accepted_fact": ratio(input_tokens + output_tokens, len(facts)) if scans else None,
        "effective_reviews": effective,
        "conflict_groups": sum(row.conflicting for row in reviews),
        "preview_attempts": len(previews),
        "stale_recompute_rate": ratio(sum(row.stale_recomputed for row in previews), len(previews)),
        "accepted_groups": len(accepted),
        "withdrawal_rate": ratio(sum(row.withdrawn_at is not None for row in accepted), len(accepted)),
    }


def scoped_rows(rows, projects, observed_from, observed_until, time_field, identity_field):
    grouped = defaultdict(list)
    seen = set()
    for item in rows:
        identity = item.project_id, getattr(item, identity_field)
        if identity in seen:
            raise ValueError(f"Duplicate observation: {identity_field}")
        seen.add(identity)
        if item.project_id not in projects:
            raise ValueError("An observation belongs to a project outside the rollout")
        if not observed_from <= getattr(item, time_field) < observed_until:
            raise ValueError("An observation is outside the rollout period")
        project = projects[item.project_id]
        grouped[project.scale, project.channel].append(item)
    return grouped


def evaluate(observations):
    start, end = observations.observed_from, observations.observed_until
    if start >= end:
        raise ValueError("The observation period must have a positive duration")
    projects = {item.project_id: item for item in observations.projects}
    if len(projects) != len(observations.projects) or len(projects) > observations.eligible_projects:
        raise ValueError("The project list must be unique and within the eligible population")
    baselines, populations = {}, Counter()
    for project in observations.projects:
        key = project.scale, project.channel
        if key in baselines and baselines[key] != project.baseline_p95_ms:
            raise ValueError("Projects in the same scale and channel must use the same baseline")
        baselines[key] = project.baseline_p95_ms
        populations[key] += 1

    def scoped(rows, time_field, identity_field):
        return scoped_rows(rows, projects, start, end, time_field, identity_field)

    reads = scoped(observations.reads, "started_at", "request_id")
    scans = scoped(observations.scans, "scheduled_at", "run_id")
    queues = scoped(observations.queues, "sampled_at", "sampled_at")
    reviews = scoped(observations.reviews, "reviewed_at", "group_id")
    previews = scoped(observations.previews, "observed_at", "preview_id")
    scoped(observations.incidents, "observed_at", "incident_id")
    for scan in observations.scans:
        if scan.source_changed_at is not None and scan.source_changed_at > scan.scheduled_at:
            raise ValueError("A run cannot be scheduled before the material change it observes")
        if scan.first_suggestion_at is not None and (
            scan.source_changed_at is None or not scan.scheduled_at <= scan.first_suggestion_at < end
        ):
            raise ValueError("Suggestion times must follow scheduling and the original material change")
    for review in observations.reviews:
        if review.accepted_facts and review.outcome != "accepted":
            raise ValueError("Only an accepted review can contain accepted facts")
        if review.withdrawn_at is not None and (
            review.outcome != "accepted" or not review.reviewed_at <= review.withdrawn_at < end
        ):
            raise ValueError("A withdrawal must follow acceptance within the observation period")

    cohorts = []
    any_breach = False
    missing_read_measurement = not observations.complete_read_observation
    missing_rollout_measurement = False
    for key, baseline in sorted(baselines.items()):
        windows, breaches = evaluated_windows(reads[key], baseline, start, end)
        any_breach |= bool(breaches)
        qualified = [datetime.fromisoformat(row["start"]) for row in windows if row["enough_requests"]]
        consecutive = any(right - left == WINDOW for left, right in pairwise(qualified))
        missing_read_measurement |= not consecutive or baseline is None
        missing_rollout_measurement |= not (scans[key] and queues[key] and previews[key])
        cohorts.append({
            "scale": key[0], "channel": key[1], "projects": populations[key], "baseline_p95_ms": baseline,
            **summarize(scans[key], queues[key], reviews[key], previews[key]),
            "read_windows": windows, "consecutive_breaches": breaches,
        })
    reviewed = sum(row["effective_reviews"] for row in cohorts)
    minimum_projects = {"pilot": 2, "ten_percent": (observations.eligible_projects + 9) // 10,
                        "general": observations.eligible_projects}[observations.phase]
    wait_for = []
    if len(projects) < minimum_projects:
        wait_for.append("project_population")
    if end - start < MIN_OBSERVATION:
        wait_for.append("observation_period")
    if reviewed < MIN_REVIEWS:
        wait_for.append("effective_reviews")
    if missing_read_measurement:
        wait_for.append("read_observation")
    if missing_rollout_measurement:
        wait_for.append("rollout_metrics")
    if observations.incidents:
        action = "stop_applying"
    elif any_breach:
        action = "pause_expansion"
    elif wait_for:
        action = "continue_observing"
    else:
        action = "review_expansion"
    return {
        "source": "supplied_observations", "phase": observations.phase,
        "observed_from": start.isoformat(), "observed_until": end.isoformat(),
        "projects": len(projects), "minimum_projects": minimum_projects, "effective_reviews": reviewed,
        "complete_read_observation": observations.complete_read_observation, "cohorts": cohorts,
        "incidents": [item.model_dump(mode="json") for item in observations.incidents],
        "action": action, "waiting_for": wait_for,
    }


def origin_key(parts):
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def import_studio_reads(paths, studio_origin, observations):
    """Keep only completed graph-request measurements from the nominated Studio."""
    origin = urlsplit(studio_origin)
    if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.username is not None
            or origin.path not in {"", "/"} or origin.query or origin.fragment):
        raise ValueError("Specify the exact Studio origin, with no path or query")
    studio = origin_key(origin)
    projects = {project.project_id for project in observations.projects}
    imported = {}
    incomplete = 0
    for path in paths:
        try:
            entries = json.loads(path.read_bytes())["log"]["entries"]
            if not isinstance(entries, list):
                raise TypeError
            repeated = Counter()
            for entry in entries:
                request = entry["request"]
                if request["method"] != "GET":
                    continue
                parts = urlsplit(request["url"])
                match = GRAPH_READ_PATH.match(parts.path)
                if not match or (match[1], match[3]) not in GRAPH_READ_ROUTES or origin_key(parts) != studio:
                    continue
                project_id = UUID(match[2])
                if project_id not in projects:
                    continue
                started = datetime.fromisoformat(entry["startedDateTime"])
                if started.utcoffset() is None:
                    raise ValueError
                if not observations.observed_from <= started < observations.observed_until:
                    continue
                status, duration = entry["response"]["status"], entry["time"]
                if isinstance(status, int) and status == 0 or isinstance(duration, (int, float)) and duration < 0:
                    incomplete += 1
                    continue
                identity = f"{project_id}:{started.astimezone(UTC).isoformat()}:{parts.path}:{status}:{duration}"
                repeated[identity] += 1
                request_id = uuid5(NAMESPACE_URL, f"vks:graph-rollout:{identity}:{repeated[identity]}")
                imported[request_id] = ReadObservation(project_id=project_id, request_id=request_id,
                                                       started_at=started, http_status=status, duration_ms=duration)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("Invalid Studio HAR metadata in an observation file") from None
    return list(imported.values()), incomplete


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--studio-origin", help="Exact origin of the authorized Studio session")
    parser.add_argument("--studio-har", type=Path, action="append", default=[])
    args = parser.parse_args()
    if args.studio_har and not args.studio_origin:
        parser.error("--studio-har requires --studio-origin")
    raw = args.observations.read_bytes()
    try:
        observations = RolloutObservations.model_validate_json(raw)
    except ValidationError:
        parser.error("Invalid observation records. Use the documented metadata and timestamp fields.")
    try:
        imported, incomplete = import_studio_reads(args.studio_har, args.studio_origin, observations) if args.studio_har else ([], 0)
        if imported or incomplete:
            observations = observations.model_copy(update={
                "reads": [*observations.reads, *imported],
                "complete_read_observation": observations.complete_read_observation and not incomplete,
            })
        report = evaluate(observations)
    except ValueError as error:
        parser.error(str(error))
    if args.studio_har:
        report["studio_har"] = {"completed_reads": len(imported), "incomplete_entries": incomplete}
    report["observation_sha256"] = sha256(raw).hexdigest()
    destination = args.output.resolve()
    if ".vks" not in destination.parts:
        parser.error("Keep private acceptance output under .vks/")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private_file(destination, (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode())
    print(json.dumps({"action": report["action"], "source": report["source"]}))


if __name__ == "__main__":
    main()
