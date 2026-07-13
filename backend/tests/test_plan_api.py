"""Public API contracts for deterministic local set planning."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aidj.api.main import app
from aidj.local_planner import build_local_plan
from aidj.store import analysis_runs, projects, track_profiles, tracks
from aidj.store._timestamps import utc_now_iso
from aidj.store.models import (
    CURRENT_PROFILE_VERSION,
    Beat,
    BeatGridBlock,
    CompletenessFields,
    FieldProvenance,
    Readiness,
    TempoBlock,
    TrackProfile,
)


@pytest.fixture
def client(tmp_aidj) -> Iterator[TestClient]:
    with TestClient(app) as value:
        yield value


def _track_with_profile(tmp_path: Path, name: str = "favorite") -> str:
    path = tmp_path / f"{name}.bin"
    path.write_bytes(name.encode() * 32)
    track_hash = tracks.ingest(path).content_hash
    provenance = FieldProvenance(source="librosa@0.1.0")
    beats = [Beat(time_sec=i * 0.5, is_downbeat=i % 4 == 0) for i in range(128)]
    track_profiles.upsert(
        TrackProfile(
            profile_version=CURRENT_PROFILE_VERSION,
            track_hash=track_hash,
            built_at=utc_now_iso(),
            readiness=Readiness.PARTIAL,
            completeness_score=0.4,
            fields=CompletenessFields(has_beat_grid=True),
            tempo=TempoBlock(bpm=120.0, provenance=provenance),
            beat_grid=BeatGridBlock(
                beats=beats,
                downbeat_count=32,
                duration_sec=64.0,
                provenance=provenance,
            ),
        )
    )
    return track_hash


def test_plan_endpoint_reports_missing_then_persists_single_track_plan(
    client: TestClient,
    tmp_path: Path,
) -> None:
    track_hash = _track_with_profile(tmp_path)
    project = projects.create("listener set")

    missing = client.get(f"/api/projects/{project.id}/plan")
    assert missing.status_code == 200
    assert missing.json() == {
        "project_id": project.id,
        "status": "missing",
        "plan": None,
        "issues": [],
    }

    built = client.post(
        f"/api/projects/{project.id}/plan/build",
        json={"track_hashes": [track_hash], "require_all": True},
    )
    assert built.status_code == 200
    body = built.json()
    assert body["status"] == "valid"
    assert body["plan"]["complete"] is True
    assert body["plan"]["ordered_track_hashes"] == [track_hash]
    assert body["plan"]["transitions"] == []

    loaded = client.get(f"/api/projects/{project.id}/plan")
    assert loaded.status_code == 200
    assert loaded.json() == body


def test_plan_build_rejects_duplicate_favorites(client: TestClient, tmp_path: Path) -> None:
    track_hash = _track_with_profile(tmp_path)
    project = projects.create("duplicates")

    response = client.post(
        f"/api/projects/{project.id}/plan/build",
        json={"track_hashes": [track_hash, track_hash]},
    )

    assert response.status_code == 422


def test_plan_endpoint_classifies_legacy_project_json(client: TestClient) -> None:
    project = projects.create("legacy", plan={"target": "old contract"})

    response = client.get(f"/api/projects/{project.id}/plan")

    assert response.status_code == 200
    assert response.json()["status"] == "legacy"
    assert response.json()["plan"] is None


@pytest.mark.parametrize(
    ("field", "unsupported"),
    [
        ("plan_version", 999),
        ("planner_name", "remote_llm"),
        ("planner_version", "999.0.0"),
    ],
)
def test_plan_endpoint_rejects_unsupported_persisted_planner_identity(
    client: TestClient,
    tmp_path: Path,
    field: str,
    unsupported: object,
) -> None:
    track_hash = _track_with_profile(tmp_path, field)
    source_project = projects.create(f"source {field}")
    payload = build_local_plan(source_project.id, [track_hash]).model_dump(mode="json")
    payload[field] = unsupported
    project = projects.create(f"unsupported {field}", plan=payload)

    response = client.get(f"/api/projects/{project.id}/plan")

    assert response.status_code == 200
    assert response.json()["status"] == "invalid"
    assert response.json()["plan"] is None
    assert field in response.json()["issues"][0]


def test_project_creation_rejects_arbitrary_plan_payload(client: TestClient) -> None:
    response = client.post(
        "/api/projects",
        json={"name": "client-owned plan", "plan": {"target": "arbitrary"}},
    )

    assert response.status_code == 422
    assert client.get("/api/projects").json() == []


@pytest.mark.parametrize(
    ("profile_change", "expected_issue"),
    [
        ("missing", "profile_missing"),
        ("old", "profile_version_"),
        ("stale", "profile_stale"),
        ("blocked", "profile_blocked"),
    ],
)
def test_loaded_plan_is_stale_when_requested_profile_is_no_longer_plannable(
    client: TestClient,
    tmp_path: Path,
    profile_change: str,
    expected_issue: str,
) -> None:
    track_hash = _track_with_profile(tmp_path, profile_change)
    project = projects.create(f"profile becomes {profile_change}")
    built = client.post(
        f"/api/projects/{project.id}/plan/build",
        json={"track_hashes": [track_hash]},
    )
    assert built.status_code == 200
    assert built.json()["status"] == "valid"

    profile = track_profiles.get(track_hash)
    assert profile is not None
    if profile_change == "missing":
        track_profiles.delete(track_hash)
    elif profile_change == "old":
        track_profiles.upsert(
            profile.model_copy(update={"profile_version": CURRENT_PROFILE_VERSION - 1})
        )
    elif profile_change == "blocked":
        track_profiles.upsert(profile.model_copy(update={"readiness": Readiness.BLOCKED}))
    else:
        claim = analysis_runs.claim_running(
            track_hash=track_hash,
            analyzer_name="new-evidence",
            analyzer_version="1",
            force=True,
            stale_after_sec=60.0,
        )
        analysis_runs.complete_run(
            track_hash=track_hash,
            analyzer_name="new-evidence",
            analyzer_version="1",
            claim_token=claim.token,
            output={},
            confidence=1.0,
            finished_at="9999-01-01 00:00:00",
        )

    loaded = client.get(f"/api/projects/{project.id}/plan")

    assert loaded.status_code == 200
    assert loaded.json()["status"] == "stale"
    assert loaded.json()["plan"] is not None
    assert any(expected_issue in issue for issue in loaded.json()["issues"])


def test_strict_plan_reports_conflict_instead_of_omitting_favorites(
    client: TestClient,
    tmp_path: Path,
) -> None:
    first = _track_with_profile(tmp_path, "first")
    second = _track_with_profile(tmp_path, "second")
    project = projects.create("disconnected")

    response = client.post(
        f"/api/projects/{project.id}/plan/build",
        json={"track_hashes": [first, second], "require_all": True},
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "no_complete_route"
    assert len(detail["best_partial_track_order"]) == 1
    assert len(detail["unplanned_tracks"]) == 1
    assert projects.get(project.id).plan is None


def test_strict_plan_conflict_exposes_profile_exclusion_reason(
    client: TestClient,
    tmp_path: Path,
) -> None:
    valid = _track_with_profile(tmp_path, "valid")
    stale = _track_with_profile(tmp_path, "stale")
    claim = analysis_runs.claim_running(
        track_hash=stale,
        analyzer_name="new-evidence",
        analyzer_version="1",
        force=True,
        stale_after_sec=60.0,
    )
    analysis_runs.complete_run(
        track_hash=stale,
        analyzer_name="new-evidence",
        analyzer_version="1",
        claim_token=claim.token,
        output={},
        confidence=1.0,
        finished_at="9999-01-01 00:00:00",
    )
    project = projects.create("stale favorite")

    response = client.post(
        f"/api/projects/{project.id}/plan/build",
        json={"track_hashes": [valid, stale], "require_all": True},
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["unplanned_tracks"] == [stale]
    assert any(f"{stale}: profile_stale" in issue for issue in detail["issues"])
    assert "chronological" not in detail["message"]
