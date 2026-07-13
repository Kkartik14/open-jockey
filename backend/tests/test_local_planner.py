"""Deterministic local planner search and safety contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from aidj.local_planner import NoCompleteRouteError, PlannerError, build_local_plan
from aidj.store import analysis_runs, candidates, projects, track_profiles, tracks
from aidj.store._timestamps import utc_now_iso
from aidj.store.models import (
    CURRENT_GRAPH_VERSION,
    CURRENT_PROFILE_VERSION,
    Beat,
    BeatGridBlock,
    CandidateVerification,
    CompletenessFields,
    EnergyArc,
    EnergyBlock,
    FieldProvenance,
    PlannerAlgorithm,
    Readiness,
    ScoreDimensions,
    TechniqueAssessment,
    TempoBlock,
    TrackProfile,
    TransitionCandidate,
    TransitionScores,
    TransitionTechnique,
)


def _add_track(
    tmp_path: Path, name: str, *, bpm: float = 120.0, energy: float | None = None
) -> str:
    path = tmp_path / f"{name}.mp3"
    path.write_bytes((name * 16).encode())
    track = tracks.ingest(path)
    provenance = FieldProvenance(source="test@1", analysis_run_id=None)
    beats = [Beat(time_sec=float(index), is_downbeat=index % 4 == 0) for index in range(256)]
    energy_block = (
        EnergyBlock(
            sample_rate_hz=1.0,
            values=[energy],
            track_energy=energy,
            provenance=FieldProvenance(source="test.energy@1", analysis_run_id=None),
        )
        if energy is not None
        else None
    )
    profile = TrackProfile(
        profile_version=CURRENT_PROFILE_VERSION,
        track_hash=track.content_hash,
        built_at=utc_now_iso(),
        readiness=Readiness.PARTIAL,
        completeness_score=0.6 if energy_block else 0.4,
        fields=CompletenessFields(has_beat_grid=True, has_energy=energy_block is not None),
        tempo=TempoBlock(bpm=bpm, provenance=provenance),
        beat_grid=BeatGridBlock(
            beats=beats,
            downbeat_count=64,
            duration_sec=256.0,
            provenance=provenance,
        ),
        energy=energy_block,
    )
    track_profiles.upsert(profile)
    return track.content_hash


def _candidate(
    project_id: int,
    source: str,
    target: str,
    *,
    score: float,
    from_bar: int = 64,
    to_bar: int = 0,
    techniques: tuple[TransitionTechnique, ...] = (TransitionTechnique.LONG_CROSSFADE,),
    native_fallback: bool = False,
    assessment_scores: dict[TransitionTechnique, float] | None = None,
    graph_version: int = CURRENT_GRAPH_VERSION,
    include_assessments: bool = True,
) -> TransitionCandidate:
    assessments = (
        [
            TechniqueAssessment(
                technique=technique,
                feasible=True,
                score=assessment_scores.get(technique, score) if assessment_scores else score,
                confidence=0.8,
                tempo_match_ratio=1.0 if native_fallback else 1.02,
                dimensions=ScoreDimensions(timing=0.9, tempo=0.8),
            )
            for technique in techniques
        ]
        if include_assessments
        else []
    )
    return TransitionCandidate(
        project_id=project_id,
        from_track=source,
        to_track=target,
        from_cue_bar=from_bar,
        to_cue_bar=to_bar,
        scores=TransitionScores(
            graph_version=graph_version,
            score=score,
            confidence=0.8,
            tempo_delta_pct=2.0,
            tempo_match_ratio=2.0 if native_fallback else 1.02,
            from_bpm=120.0,
            to_bpm=118.0,
            from_cue_sec=float(from_bar * 2),
            to_cue_sec=float(to_bar * 2),
            phrase_bars=8,
            key_compatible=True,
            verification=CandidateVerification.VERIFIED,
            from_source="test@1",
            to_source="test@1",
            preferred_technique=techniques[0],
            native_tempo_fallback=native_fallback,
            assessments=assessments,
            reasons=["synthetic_candidate"],
        ),
        allowed_techniques=list(techniques),
    )


def _persist(project_id: int, built: list[TransitionCandidate]) -> None:
    candidates.replace_for_project(project_id, built)


def test_exact_dp_avoids_greedy_trap_and_is_deterministic(tmp_aidj, tmp_path: Path) -> None:
    a = _add_track(tmp_path, "a")
    b = _add_track(tmp_path, "b")
    c = _add_track(tmp_path, "c")
    project = projects.create("global optimum")
    _persist(
        project.id,
        [
            _candidate(project.id, a, b, score=0.99),
            _candidate(project.id, b, c, score=0.10),
            _candidate(project.id, a, c, score=0.80),
            _candidate(project.id, c, b, score=0.80),
        ],
    )

    first = build_local_plan(project.id, [a, b, c])
    second = build_local_plan(project.id, [a, b, c])

    assert first.algorithm is PlannerAlgorithm.EXACT_DP
    assert first.complete is True
    assert first.ordered_track_hashes == [a, c, b]
    assert [transition.candidate_id for transition in first.transitions] == [
        transition.candidate_id for transition in second.transitions
    ]
    assert first.graph_fingerprint == second.graph_fingerprint


def test_middle_track_chronology_is_a_hard_constraint(tmp_aidj, tmp_path: Path) -> None:
    a = _add_track(tmp_path, "a")
    b = _add_track(tmp_path, "b")
    c = _add_track(tmp_path, "c")
    project = projects.create("chronology")
    _persist(
        project.id,
        [
            _candidate(project.id, a, b, score=0.9, to_bar=8),
            # 8 incoming + 16 minimum > this outgoing bar, so B would run backward.
            _candidate(project.id, b, c, score=0.9, from_bar=16),
        ],
    )

    with pytest.raises(NoCompleteRouteError) as exc_info:
        build_local_plan(project.id, [a, b, c], min_play_bars=16)

    error = exc_info.value
    assert len(error.best_partial.ordered_track_hashes) == 2
    assert len(error.unplanned_track_hashes) == 1
    partial = build_local_plan(
        project.id,
        [a, b, c],
        require_all=False,
        min_play_bars=16,
    )
    assert partial.complete is False
    assert len(partial.ordered_track_hashes) == 2
    assert partial.unplanned_track_hashes


def test_native_tempo_fallback_forces_safe_echo_action(tmp_aidj, tmp_path: Path) -> None:
    source = _add_track(tmp_path, "source", bpm=70.0)
    target = _add_track(tmp_path, "target", bpm=150.0)
    project = projects.create("tempo escape")
    _persist(
        project.id,
        [
            _candidate(
                project.id,
                source,
                target,
                score=0.62,
                techniques=(TransitionTechnique.ECHO_OUT,),
                native_fallback=True,
            )
        ],
    )

    plan = build_local_plan(project.id, [source, target])

    transition = plan.transitions[0]
    assert transition.technique is TransitionTechnique.ECHO_OUT
    assert transition.uses_native_tempo is True
    assert transition.tempo_match_ratio == 1.0
    assert "native_tempo_echo_fallback" in transition.reasons


def test_equal_assessments_choose_less_invasive_technique(tmp_aidj, tmp_path: Path) -> None:
    source = _add_track(tmp_path, "source")
    target = _add_track(tmp_path, "target")
    project = projects.create("technique choice")
    techniques = (
        TransitionTechnique.ECHO_OUT,
        TransitionTechnique.FILTER_BLEND,
        TransitionTechnique.LONG_CROSSFADE,
    )
    _persist(
        project.id,
        [_candidate(project.id, source, target, score=0.8, techniques=techniques)],
    )

    plan = build_local_plan(project.id, [source, target])

    assert plan.transitions[0].technique is TransitionTechnique.LONG_CROSSFADE


def test_rise_arc_uses_profile_energy_to_order_equal_edges(tmp_aidj, tmp_path: Path) -> None:
    low = _add_track(tmp_path, "low", energy=0.2)
    middle = _add_track(tmp_path, "middle", energy=0.6)
    high = _add_track(tmp_path, "high", energy=0.9)
    requested = [high, low, middle]
    project = projects.create("energy rise")
    built = [
        _candidate(project.id, source, target, score=0.8)
        for source in requested
        for target in requested
        if source != target
    ]
    _persist(project.id, built)

    plan = build_local_plan(project.id, requested, energy_arc=EnergyArc.RISE)

    assert plan.ordered_track_hashes == [low, middle, high]
    assert [track.energy for track in plan.tracks] == [0.2, 0.6, 0.9]
    assert [track.arc_target for track in plan.tracks] == pytest.approx([0.25, 0.60, 0.95])


def test_single_track_plan_needs_no_candidates(tmp_aidj, tmp_path: Path) -> None:
    only = _add_track(tmp_path, "only")
    project = projects.create("one track")

    plan = build_local_plan(project.id, [only])

    assert plan.complete is True
    assert plan.ordered_track_hashes == [only]
    assert plan.transitions == []
    assert plan.algorithm is PlannerAlgorithm.EXACT_DP
    assert "energy_unavailable_neutral" in plan.tracks[0].reasons


def test_more_than_twelve_tracks_use_deterministic_beam_search(tmp_aidj, tmp_path: Path) -> None:
    requested = [_add_track(tmp_path, f"track-{index:02d}") for index in range(13)]
    project = projects.create("large crate")
    _persist(
        project.id,
        [
            _candidate(project.id, requested[index], requested[index + 1], score=0.8)
            for index in range(len(requested) - 1)
        ],
    )

    plan = build_local_plan(project.id, requested, beam_width=8)

    assert plan.algorithm is PlannerAlgorithm.BEAM_SEARCH
    assert plan.complete is True
    assert plan.ordered_track_hashes == requested
    assert len(plan.transitions) == 12


def test_invalid_project_and_request_evidence_raise_clear_errors(tmp_aidj, tmp_path: Path) -> None:
    with pytest.raises(PlannerError, match="project not found"):
        build_local_plan(999, ["missing"])

    track_hash = _add_track(tmp_path, "duplicate")
    project = projects.create("invalid inputs")
    with pytest.raises(PlannerError, match="must be unique"):
        build_local_plan(project.id, [track_hash, track_hash])

    missing_path = tmp_path / "missing-profile.mp3"
    missing_path.write_bytes(b"missing profile")
    missing_profile = tracks.ingest(missing_path)
    with pytest.raises(PlannerError, match="profile_missing"):
        build_local_plan(project.id, [missing_profile.content_hash])


def test_stale_and_old_profiles_are_unplanned_with_strict_diagnostics(
    tmp_aidj,
    tmp_path: Path,
) -> None:
    valid = _add_track(tmp_path, "valid")
    old = _add_track(tmp_path, "old")
    stale = _add_track(tmp_path, "stale")

    old_profile = track_profiles.get(old)
    assert old_profile is not None
    track_profiles.upsert(
        old_profile.model_copy(update={"profile_version": CURRENT_PROFILE_VERSION - 1})
    )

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
    assert track_profiles.is_stale(stale) is True

    project = projects.create("profile gates")
    requested = [valid, old, stale]
    _persist(
        project.id,
        [
            _candidate(project.id, source, target, score=0.9)
            for source in requested
            for target in requested
            if source != target
        ],
    )

    partial = build_local_plan(project.id, requested, require_all=False)

    assert partial.complete is False
    assert partial.ordered_track_hashes == [valid]
    assert partial.unplanned_track_hashes == [old, stale]
    assert any(f"{old}: profile_version_" in warning for warning in partial.warnings)
    assert any(f"{stale}: profile_stale" in warning for warning in partial.warnings)

    with pytest.raises(NoCompleteRouteError) as exc_info:
        build_local_plan(project.id, requested, require_all=True)
    assert exc_info.value.best_partial.ordered_track_hashes == [valid]
    assert exc_info.value.unplanned_track_hashes == [old, stale]
    assert "chronological" not in str(exc_info.value)
    assert any(f"{old}: profile_version_" in issue for issue in exc_info.value.issues)
    assert any(f"{stale}: profile_stale" in issue for issue in exc_info.value.issues)


def test_planner_ignores_legacy_graphs_and_unassessed_techniques(
    tmp_aidj,
    tmp_path: Path,
) -> None:
    first = _add_track(tmp_path, "first")
    second = _add_track(tmp_path, "second")
    third = _add_track(tmp_path, "third")
    project = projects.create("current evidence only")
    eligible = _candidate(project.id, first, second, score=0.7)
    legacy = _candidate(
        project.id,
        second,
        third,
        score=0.99,
        graph_version=CURRENT_GRAPH_VERSION - 1,
    )
    unassessed = _candidate(
        project.id,
        third,
        first,
        score=0.99,
        include_assessments=False,
    )
    _persist(project.id, [eligible, legacy, unassessed])

    plan = build_local_plan(
        project.id,
        [first, second, third],
        require_all=False,
    )

    assert plan.complete is False
    assert plan.ordered_track_hashes == [first, second]
    eligible_id = next(
        candidate.id
        for candidate in candidates.list_all_for_project(project.id)
        if candidate.from_track == first and candidate.to_track == second
    )
    assert [transition.candidate_id for transition in plan.transitions] == [eligible_id]
