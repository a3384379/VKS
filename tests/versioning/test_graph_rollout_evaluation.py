import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest

from scripts.evaluate_graph_rollout import RolloutObservations, evaluate, import_studio_reads, main

START = datetime(2026, 11, 18, 9, tzinfo=UTC)
PROJECT_A = UUID(int=1)
PROJECT_B = UUID(int=2)


def id_hash(number):
    return sha256(str(number).encode()).hexdigest()


def observations(samples=30):
    return {
        "phase": "pilot", "eligible_projects": 10, "observed_from": START, "observed_until": START + timedelta(days=7),
        "complete_read_observation": True,
        "projects": [
            {"project_id": pid, "scale": "small", "channel": "rules", "baseline_p95_ms": 100}
            for pid in (PROJECT_A, PROJECT_B)
        ],
        "reads": [
            {
                "project_id": PROJECT_A if index % 2 else PROJECT_B,
                "request_id": UUID(int=(window * 500) + index + 10),
                "started_at": START + timedelta(minutes=window * 15, seconds=index),
                "duration_ms": 130, "http_status": 200,
            }
            for window in range(2) for index in range(samples)
        ],
        "reviews": [
            {
                "project_id": PROJECT_A if index % 2 else PROJECT_B,
                "group_id": id_hash(index), "reviewed_at": START + timedelta(days=1), "outcome": "accepted",
                "accepted_facts": [id_hash(100)], "conflicting": index == 0,
                "withdrawn_at": START + timedelta(days=2) if index == 0 else None,
            }
            for index in range(30)
        ],
        "scans": [{
            "project_id": PROJECT_A, "run_id": UUID(int=4), "scheduled_at": START + timedelta(seconds=2),
            "source_changed_at": START, "first_suggestion_at": START + timedelta(seconds=7),
            "chapters_processed": 20, "chapters_reused": 30, "deduplicated_calls": 5,
            "input_tokens": 60, "output_tokens": 40,
        }],
        "queues": [
            {"project_id": PROJECT_A, "sampled_at": START + timedelta(days=day), "pending_jobs": day}
            for day in (1, 2, 3)
        ],
        "previews": [
            {"project_id": PROJECT_A, "preview_id": UUID(int=index), "observed_at": START + timedelta(days=1),
             "stale_recomputed": index == 0}
            for index in (0, 1)
        ],
    }


def result(payload):
    return evaluate(RolloutObservations.model_validate(payload))


def test_read_thresholds_allow_the_boundary_and_keep_exact_denominators():
    raw = observations(samples=100)
    for offset in (0, 100):
        raw["reads"][offset]["http_status"] = 500
    report = result(raw)
    assert report["action"] == "review_expansion"
    cohort = report["cohorts"][0]
    assert [row["error_rate"] for row in cohort["read_windows"]] == [0.01, 0.01]
    assert [row["p95_ms"] for row in cohort["read_windows"]] == [130, 130]
    assert cohort["accepted_facts"] == 2
    assert cohort["delay_median_s"] == cohort["delay_p95_s"] == 7
    assert cohort["queue_max"] == 3 and cohort["queue_samples"] == 3
    assert cohort["cache_reuse_rate"] == 0.6 and cohort["deduplicated_calls"] == 5
    assert cohort["tokens_per_accepted_fact"] == 50
    assert cohort["withdrawal_rate"] == 0.033333
    assert cohort["conflict_groups"] == 1 and cohort["stale_recompute_rate"] == 0.5


def test_adjacent_windows_must_each_have_thirty_requests_to_pause_expansion():
    raw = observations()
    raw["reads"][0]["http_status"] = 500
    for row in raw["reads"][30:]:
        row["duration_ms"] = 131
    report = result(raw)
    assert report["action"] == "pause_expansion"
    assert report["cohorts"][0]["consecutive_breaches"] == [[
        START.isoformat(), (START + timedelta(minutes=15)).isoformat(),
    ]]

    last = raw["reads"].pop()
    report = result(raw)
    assert report["action"] == "continue_observing"
    assert report["waiting_for"] == ["read_observation"]
    raw["reads"].append(last)

    for row in raw["reads"][30:]:
        row["started_at"] += timedelta(minutes=15)
    assert result(raw)["action"] == "continue_observing"


def test_a_high_impact_incident_stops_writes_before_sampling_is_complete():
    raw = observations()
    raw["projects"].pop()
    raw["reads"] = []
    raw["reviews"] = []
    raw["observed_until"] = START + timedelta(days=5)
    raw["complete_read_observation"] = False
    raw["incidents"] = [{
        "project_id": PROJECT_A, "incident_id": UUID(int=9), "observed_at": START + timedelta(minutes=1),
        "kind": "partial_commit",
    }]
    report = result(raw)
    assert report["action"] == "stop_applying"
    assert set(report["waiting_for"]) == {
        "project_population", "observation_period", "effective_reviews", "read_observation",
    }
    assert report["cohorts"][0]["withdrawal_rate"] is None


def test_missing_queue_observations_hold_expansion_even_when_read_gates_pass():
    raw = observations()
    raw["queues"] = []
    report = result(raw)
    assert report["action"] == "continue_observing"
    assert report["waiting_for"] == ["rollout_metrics"]
    assert report["cohorts"][0]["queue_max"] is None


def test_duplicate_requests_are_rejected_and_a_baseline_is_scoped_by_cohort():
    raw = observations()
    raw["reads"].append(dict(raw["reads"][0]))
    with pytest.raises(ValueError, match="Duplicate observation"):
        result(raw)
    raw["reads"].pop()

    raw["projects"][0]["baseline_p95_ms"] = 110
    with pytest.raises(ValueError, match="same baseline"):
        result(raw)


def test_rollout_cli_writes_only_the_private_evidence_summary(tmp_path, monkeypatch):
    data = RolloutObservations.model_validate(observations())
    source = tmp_path / "observations.json"
    source.write_text(data.model_dump_json())
    destination = tmp_path / ".vks" / "rollout.json"
    monkeypatch.setattr("sys.argv", ["evaluate_graph_rollout", "--observations", str(source), "--output", str(destination)])
    main()
    report = json.loads(destination.read_bytes())
    assert report["observation_sha256"] == sha256(source.read_bytes()).hexdigest()
    assert report["action"] == "review_expansion"
    assert destination.stat().st_mode & 0o077 == 0
    assert str(PROJECT_A) not in destination.read_text()


def test_har_import_checks_origin_project_and_read_scope_without_exporting_content(tmp_path, monkeypatch):
    data = observations()
    data["reads"] = []
    source = tmp_path / "observations.json"
    source.write_text(RolloutObservations.model_validate(data).model_dump_json())
    har = tmp_path / "studio.har"
    secret = "synthetic-credentials-and-document-body"
    origin = "https://studio.example.invalid"
    path = f"/api/v3/projects/{PROJECT_A}/business-graphs/alpha"

    def entry(url, *, method="GET", status=200, time=42, started=START):
        return {
            "startedDateTime": started.isoformat(), "time": time,
            "request": {"method": method, "url": url, "headers": [{"name": "Cookie", "value": secret}]},
            "response": {"status": status, "content": {"text": secret}},
        }

    entries = [
        entry(origin + path + "?private=" + secret),
        entry(origin + path + "?private=" + secret),
        entry(origin + path + "/scenarios/default", status=0),
        entry(origin + path + "/scenarios/default", time=-1),
        entry(origin + path, method="POST"),
        entry(origin + path, started=START - timedelta(seconds=1)),
        entry(origin + path.replace(str(PROJECT_A), str(UUID(int=3)))),
        entry("https://another.example.invalid" + path),
        entry("http://studio.example.invalid" + path),
    ]
    har.write_text(json.dumps({"log": {"entries": entries}}))

    rows, incomplete = import_studio_reads([har, har], origin, RolloutObservations.model_validate(data))
    assert len(rows) == 2 and len({row.request_id for row in rows}) == 2
    assert incomplete == 4
    assert all(row.http_status == 200 and row.duration_ms == 42 for row in rows)

    output = tmp_path / ".vks" / "rollout.json"
    monkeypatch.setattr("sys.argv", ["evaluate_graph_rollout", "--observations", str(source), "--output", str(output),
                                    "--studio-har", str(har), "--studio-origin", origin])
    main()
    report = json.loads(output.read_bytes())
    assert report["studio_har"] == {"completed_reads": 2, "incomplete_entries": 2}
    assert report["complete_read_observation"] is False
    assert report["action"] == "continue_observing"
    assert secret not in output.read_text()
    assert origin not in output.read_text()
