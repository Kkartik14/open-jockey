"""Phase 3 Transition Candidate Graph."""

from __future__ import annotations

from pathlib import Path

import pytest

import aidj.candidate_graph as candidate_graph
from aidj.candidate_graph import (
    ProjectNotFoundError,
    _candidate_targets,
    _incoming_cues,
    _outgoing_cues,
    build_candidate_graph,
    resolve_tempo_match,
)
from aidj.store import (
    analysis_labels,
    analysis_runs,
    candidates,
    db,
    projects,
    render_artifacts,
    render_labels,
    track_profiles,
    tracks,
)
from aidj.store._timestamps import utc_now_iso
from aidj.store.models import (
    CURRENT_PROFILE_VERSION,
    AnalysisLabelKind,
    AnalysisStatus,
    Beat,
    BeatGridBlock,
    CandidateVerification,
    CompletenessFields,
    EnergyBlock,
    FieldProvenance,
    KeyBlock,
    Readiness,
    RenderConfidenceSnapshot,
    RenderLabelKind,
    RenderRequestConfig,
    RenderTechnique,
    SourceAnchorPolicy,
    TempoBlock,
    TrackProfile,
    TransitionTechnique,
    VocalsBlock,
    VocalWindow,
)


def _track(tmp_path: Path, name: str) -> str:
    p = tmp_path / f"{name}.bin"
    p.write_bytes((name * 32).encode())
    return tracks.ingest(p).content_hash


def _analysis_run(track_hash: str, name: str = "librosa"):
    return analysis_runs.upsert(
        track_hash=track_hash,
        analyzer_name=name,
        analyzer_version="0.1.0",
        status=AnalysisStatus.COMPLETED,
        output={
            "tempo": {"bpm": 120.0},
            "beats": [{"time_sec": 0.0}],
            "sections": [],
            "duration_sec": 1.0,
        },
        started_at="2026-01-01 00:00:00",
        finished_at="2026-01-01 00:00:01",
    )


def _profile(
    track_hash: str,
    *,
    bpm: float,
    run_id: int | None = None,
    camelot: str | None = None,
    readiness: Readiness = Readiness.PARTIAL,
    vocal_evidence: bool = True,
    beat_count: int = 128,
    key_confidence: float = 0.9,
    energy_values: list[float] | None = None,
) -> TrackProfile:
    prov = FieldProvenance(source="librosa@0.1.0", analysis_run_id=run_id)
    beats = [
        Beat(time_sec=round(i * (60.0 / bpm), 3), is_downbeat=(i % 4 == 0))
        for i in range(beat_count)
    ]
    key = (
        KeyBlock(
            key="C",
            scale="major",
            camelot=camelot,
            confidence=key_confidence,
            provenance=prov,
        )
        if camelot
        else None
    )
    return TrackProfile(
        profile_version=CURRENT_PROFILE_VERSION,
        track_hash=track_hash,
        built_at=utc_now_iso(),
        readiness=readiness,
        completeness_score=0.7 if key else 0.4,
        fields=CompletenessFields(
            has_beat_grid=readiness is not Readiness.BLOCKED,
            has_energy=energy_values is not None and readiness is not Readiness.BLOCKED,
            has_key=key is not None,
            has_vocals=vocal_evidence and readiness is not Readiness.BLOCKED,
        ),
        tempo=TempoBlock(bpm=bpm, confidence=None, provenance=prov)
        if readiness is not Readiness.BLOCKED
        else None,
        beat_grid=BeatGridBlock(
            beats=beats,
            downbeat_count=sum(1 for b in beats if b.is_downbeat),
            duration_sec=beats[-1].time_sec + 2.0,
            provenance=prov,
        )
        if readiness is not Readiness.BLOCKED
        else None,
        key=key,
        energy=(
            EnergyBlock(
                sample_rate_hz=2.0,
                values=energy_values,
                track_energy=0.7,
                provenance=prov,
            )
            if energy_values is not None and readiness is not Readiness.BLOCKED
            else None
        ),
        vocals=(
            VocalsBlock(
                windows=[
                    VocalWindow(
                        start_sec=0.0,
                        end_sec=beats[-1].time_sec + 2.0,
                        is_vocal=False,
                        confidence=1.0,
                    )
                ],
                provenance=prov,
            )
            if vocal_evidence and readiness is not Readiness.BLOCKED
            else None
        ),
    )


def test_candidate_graph_refuses_outgoing_cues_inside_an_unresolved_peak(
    tmp_aidj, tmp_path: Path
) -> None:
    source = _track(tmp_path, "source-peak")
    target = _track(tmp_path, "target-entry")
    values = [0.35] * 260
    values[184:208] = [1.0] * 24  # 92-104s, covering the 96s phrase boundary.
    track_profiles.upsert(_profile(source, bpm=120.0, beat_count=256, energy_values=values))
    track_profiles.upsert(_profile(target, bpm=120.0, beat_count=256))
    project = projects.create("protect musical payoff")

    result = build_candidate_graph(
        project.id,
        track_hashes=[source, target],
        max_candidates_per_pair=8,
    )

    forward = [candidate for candidate in result.candidates if candidate.from_track == source]
    assert forward
    assert all(not 92.0 <= candidate.scores.from_cue_sec < 104.0 for candidate in forward)


def test_candidate_graph_uses_the_release_edge_instead_of_trailing_silence(
    tmp_aidj, tmp_path: Path
) -> None:
    source = _track(tmp_path, "source-release")
    target = _track(tmp_path, "target-after-release")
    values = [0.65] * 324
    values[256:] = [0.0] * (len(values) - 256)  # The music ends at 128s.
    track_profiles.upsert(_profile(source, bpm=120.0, beat_count=320, energy_values=values))
    track_profiles.upsert(_profile(target, bpm=120.0, beat_count=320))
    project = projects.create("mix at release edge")

    result = build_candidate_graph(
        project.id,
        track_hashes=[source, target],
        max_candidates_per_pair=8,
    )

    forward = [candidate for candidate in result.candidates if candidate.from_track == source]
    assert forward
    assert all(candidate.scores.from_cue_sec <= 128.0 for candidate in forward)


def test_candidate_graph_requires_an_audible_non_peak_incoming_runway(
    tmp_aidj, tmp_path: Path
) -> None:
    source = _track(tmp_path, "source-for-entry")
    target = _track(tmp_path, "target-runway")
    values = [0.45] * 260
    values[:24] = [0.0] * 24  # Twelve seconds of silence.
    values[24:56] = [0.35] * 32
    values[56:76] = [1.0] * 20  # Peak spanning the 32s phrase boundary.
    track_profiles.upsert(_profile(source, bpm=120.0, beat_count=256))
    track_profiles.upsert(_profile(target, bpm=120.0, beat_count=256, energy_values=values))
    project = projects.create("audible incoming runway")

    result = build_candidate_graph(project.id, track_hashes=[source, target])

    forward = [candidate for candidate in result.candidates if candidate.from_track == source]
    assert forward
    assert all(candidate.scores.to_cue_sec > 0.0 for candidate in forward)
    assert all(not 28.0 <= candidate.scores.to_cue_sec <= 38.0 for candidate in forward)


def test_candidate_graph_adds_a_beat_aligned_release_after_the_final_payoff(
    tmp_aidj, tmp_path: Path
) -> None:
    source = _track(tmp_path, "source-final-payoff")
    target = _track(tmp_path, "target-after-payoff")
    values = [0.4] * 324
    values[240:264] = [1.0] * 24  # Final peak from 120s through 132s.
    values[264:] = [0.0] * (len(values) - 264)
    track_profiles.upsert(_profile(source, bpm=120.0, beat_count=320, energy_values=values))
    track_profiles.upsert(_profile(target, bpm=120.0, beat_count=320))
    project = projects.create("wait for final payoff")

    result = build_candidate_graph(project.id, track_hashes=[source, target])

    forward = [candidate for candidate in result.candidates if candidate.from_track == source]
    assert forward
    assert any(130.0 <= candidate.scores.from_cue_sec <= 134.0 for candidate in forward)


def test_candidate_graph_does_not_exit_during_the_build_to_a_nearby_peak(
    tmp_aidj, tmp_path: Path
) -> None:
    source = _track(tmp_path, "source-build")
    target = _track(tmp_path, "target-after-build")
    values = [0.4] * 324
    values[240:264] = [1.0] * 24  # Peak begins one phrase after the 112s cue.
    track_profiles.upsert(_profile(source, bpm=120.0, beat_count=320, energy_values=values))
    track_profiles.upsert(_profile(target, bpm=120.0, beat_count=320))
    project = projects.create("protect build to payoff")

    result = build_candidate_graph(
        project.id,
        track_hashes=[source, target],
        max_candidates_per_pair=8,
    )

    forward = [candidate for candidate in result.candidates if candidate.from_track == source]
    assert forward
    assert all(not 108.0 <= candidate.scores.from_cue_sec < 120.0 for candidate in forward)


def _render_request_config() -> RenderRequestConfig:
    return RenderRequestConfig(
        source_anchor_policy=SourceAnchorPolicy.KEEP_OUTGOING_TEMPO,
        from_cue_sec=10.0,
        to_cue_sec=4.0,
        from_bpm=124.0,
        to_bpm=124.5,
        tempo_match_ratio=0.996,
        tempo_match_ratio_source="candidate",
        transition_length_sec=8.0,
        source_lead_in_sec=12.0,
        target_tail_sec=24.0,
        loudness_target_lufs=-14.0,
        output_sample_rate=44_100,
        output_channels=2,
        confidence_snapshot=RenderConfidenceSnapshot(
            from_beat_source="librosa@0.1.0",
            to_beat_source="librosa@0.1.0",
        ),
    )


def test_large_library_target_pruning_is_bounded_and_deterministic() -> None:
    profiles = [_profile(f"track-{index:03d}", bpm=80.0 + index % 90) for index in range(300)]
    source = profiles[0]

    first = _candidate_targets(source, profiles, resource_pruned=True)
    second = _candidate_targets(source, list(reversed(profiles)), resource_pruned=True)

    assert 24 <= len(first) <= 64
    assert source not in first
    assert [profile.track_hash for profile in first] == [profile.track_hash for profile in second]
    ring = sorted(profiles, key=lambda profile: profile.track_hash)
    source_index = ring.index(source)
    assert ring[(source_index - 1) % len(ring)] in first
    assert ring[(source_index + 1) % len(ring)] in first


def test_cue_search_uses_an_adaptive_phrase_pool_instead_of_two_fixed_cues() -> None:
    profile = _profile("long-track", bpm=120.0, beat_count=512)

    incoming = _incoming_cues(profile)
    outgoing = _outgoing_cues(profile)

    assert len(incoming) > 2
    assert len(outgoing) > 2
    assert all(cue.bar % 8 == 0 or cue.section_boundary for cue in incoming + outgoing)


def test_project_and_candidate_repository_roundtrip(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    lrun = _analysis_run(left)
    rrun = _analysis_run(right)
    track_profiles.upsert(_profile(left, bpm=124.0, run_id=lrun.id))
    track_profiles.upsert(_profile(right, bpm=126.0, run_id=rrun.id))
    project = projects.create("  Truth Test Mix  ", intent="test graph")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.project.name == "Truth Test Mix"
    assert result.requested_tracks == 2
    assert result.usable_tracks == 2
    assert len(result.candidates) == 6  # three choices for each directed pair
    stored = candidates.list_for_project(project.id)
    assert len(stored) == 6
    first = stored[0]
    assert first.id is not None
    assert first.from_track in {left, right}
    assert first.to_track in {left, right}
    assert first.from_track != first.to_track
    assert first.from_cue_bar % 8 == 0
    assert first.to_cue_bar == 0
    assert TransitionTechnique.PHRASE_SWAP in first.allowed_techniques
    assert first.scores.score > 0.7
    assert first.scores.verification is CandidateVerification.UNVERIFIED


def test_candidate_repository_rejects_non_json_techniques(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0))
    track_profiles.upsert(_profile(right, bpm=126.0))
    project = projects.create("bad techniques")
    result = build_candidate_graph(project.id, track_hashes=[left, right])
    first_id = result.candidates[0].id
    assert first_id is not None

    db.execute(
        "UPDATE candidates SET allowed_techniques=? WHERE id=?",
        ("long_crossfade,echo_out", first_id),
    )

    with pytest.raises(ValueError):
        candidates.list_for_project(project.id)


def test_candidate_graph_keeps_far_tempo_pairs_as_native_echo_bridges(
    tmp_aidj, tmp_path: Path
) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0))
    track_profiles.upsert(_profile(right, bpm=92.0))
    project = projects.create("tempo prune")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.usable_tracks == 2
    assert len(result.candidates) == 6
    assert all(
        candidate.allowed_techniques == [TransitionTechnique.ECHO_OUT]
        for candidate in result.candidates
    )
    assert all(candidate.scores.tempo_match_ratio == 1.0 for candidate in result.candidates)
    assert all(candidate.scores.native_tempo_fallback for candidate in result.candidates)
    assert all(
        next(
            assessment
            for assessment in candidate.scores.assessments
            if assessment.technique is TransitionTechnique.ECHO_OUT
        ).tempo_match_ratio
        == 1.0
        for candidate in result.candidates
    )


def test_harmonic_mismatch_prefers_a_separating_technique_over_long_overlap(
    tmp_aidj, tmp_path: Path
) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=136.0, camelot="5A"))
    track_profiles.upsert(_profile(right, bpm=143.5, camelot="8A"))
    project = projects.create("harmonic separation")

    result = build_candidate_graph(project.id, track_hashes=[left, right])
    forward = [candidate for candidate in result.candidates if candidate.from_track == left]

    assert forward
    assert all(
        candidate.scores.preferred_technique is TransitionTechnique.ECHO_OUT
        for candidate in forward
    )


def test_synthetic_librosa_downbeats_favor_phase_tolerant_techniques(
    tmp_aidj, tmp_path: Path
) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0, camelot="8A"))
    track_profiles.upsert(_profile(right, bpm=124.5, camelot="8A"))
    project = projects.create("synthetic phase")

    result = build_candidate_graph(project.id, track_hashes=[left, right])
    candidate = next(item for item in result.candidates if item.from_track == left)
    timing_by_technique = {
        assessment.technique: assessment.dimensions.timing
        for assessment in candidate.scores.assessments
    }

    assert timing_by_technique[TransitionTechnique.PHRASE_SWAP] == pytest.approx(0.48)
    assert timing_by_technique[TransitionTechnique.ECHO_OUT] == pytest.approx(0.87)
    assert any("downbeat phase is synthetic" in warning for warning in result.warnings)


def test_missing_vocal_evidence_disables_long_overlap_techniques(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0, vocal_evidence=False))
    track_profiles.upsert(_profile(right, bpm=124.5, vocal_evidence=False))
    project = projects.create("unknown vocals")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.candidates
    assert all(
        TransitionTechnique.FILTER_BLEND not in candidate.allowed_techniques
        and TransitionTechnique.LONG_CROSSFADE not in candidate.allowed_techniques
        for candidate in result.candidates
    )


def test_candidate_graph_skips_missing_and_blocked_profiles(tmp_aidj, tmp_path: Path) -> None:
    good = _track(tmp_path, "good")
    blocked = _track(tmp_path, "blocked")
    missing = _track(tmp_path, "missing")
    track_profiles.upsert(_profile(good, bpm=120.0))
    track_profiles.upsert(_profile(blocked, bpm=120.0, readiness=Readiness.BLOCKED))
    project = projects.create("skips")

    result = build_candidate_graph(
        project.id,
        track_hashes=[good, blocked, missing, "0" * 64],
    )

    assert result.usable_tracks == 1
    assert result.candidates == []
    assert result.skipped_tracks[blocked] == "profile_blocked"
    assert result.skipped_tracks[missing] == "profile_missing"
    assert result.skipped_tracks["0" * 64] == "track_missing"


def test_candidate_graph_replaces_existing_candidates(tmp_aidj, tmp_path: Path) -> None:
    a = _track(tmp_path, "a")
    b = _track(tmp_path, "b")
    c = _track(tmp_path, "c")
    for h, bpm in [(a, 120.0), (b, 121.0), (c, 122.0)]:
        track_profiles.upsert(_profile(h, bpm=bpm))
    project = projects.create("replace")

    first = build_candidate_graph(project.id, track_hashes=[a, b])
    assert len(first.candidates) == 6
    second = build_candidate_graph(project.id, track_hashes=[a, b, c])

    assert len(second.candidates) == 18
    assert len(candidates.list_for_project(project.id)) == 18


def test_candidate_graph_rebuild_preserves_matching_candidate_ids(tmp_aidj, tmp_path: Path) -> None:
    a = _track(tmp_path, "a")
    b = _track(tmp_path, "b")
    for h, bpm in [(a, 120.0), (b, 121.0)]:
        track_profiles.upsert(_profile(h, bpm=bpm))
    project = projects.create("stable ids")
    first = build_candidate_graph(project.id, track_hashes=[a, b])
    ids_by_key = {
        (c.from_track, c.to_track, c.from_cue_bar, c.to_cue_bar): c.id for c in first.candidates
    }

    # Rebuilding the same natural keys with changed scores must not churn ids.
    track_profiles.upsert(_profile(b, bpm=120.5))
    second = build_candidate_graph(project.id, track_hashes=[a, b])

    assert {
        (c.from_track, c.to_track, c.from_cue_bar, c.to_cue_bar): c.id for c in second.candidates
    } == ids_by_key


def test_candidate_graph_rebuild_deletes_only_candidates_no_longer_produced(
    tmp_aidj, tmp_path: Path
) -> None:
    a = _track(tmp_path, "a")
    b = _track(tmp_path, "b")
    c = _track(tmp_path, "c")
    for h, bpm in [(a, 120.0), (b, 121.0), (c, 122.0)]:
        track_profiles.upsert(_profile(h, bpm=bpm))
    project = projects.create("stable delete")
    first = build_candidate_graph(project.id, track_hashes=[a, b, c])
    ab_ids = {
        (edge.from_track, edge.to_track, edge.from_cue_bar, edge.to_cue_bar): edge.id
        for edge in first.candidates
        if c not in {edge.from_track, edge.to_track}
    }

    second = build_candidate_graph(project.id, track_hashes=[a, b])

    assert len(second.candidates) == 6
    assert {
        (edge.from_track, edge.to_track, edge.from_cue_bar, edge.to_cue_bar): edge.id
        for edge in second.candidates
    } == ab_ids
    assert all(c not in {edge.from_track, edge.to_track} for edge in second.candidates)


def test_candidate_graph_stores_tempo_match_ratio_for_half_time_pairs(
    tmp_aidj, tmp_path: Path
) -> None:
    full_time = _track(tmp_path, "full-time")
    half_time = _track(tmp_path, "half-time")
    track_profiles.upsert(_profile(full_time, bpm=124.0))
    track_profiles.upsert(_profile(half_time, bpm=62.0))
    project = projects.create("tempo ratio")

    result = build_candidate_graph(project.id, track_hashes=[full_time, half_time])

    forward = next(c for c in result.candidates if c.from_track == full_time)
    backward = next(c for c in result.candidates if c.from_track == half_time)
    assert forward.scores.tempo_delta_pct == 0.0
    assert forward.scores.tempo_match_ratio == 1.0
    assert forward.scores.effective_to_bpm == 124.0
    assert forward.scores.tempo_octave_factor == 2.0
    assert backward.scores.tempo_match_ratio == 1.0
    assert backward.scores.effective_to_bpm == 62.0
    assert backward.scores.tempo_octave_factor == 0.5


def test_octave_safe_resolver_is_the_single_ratio_and_delta_contract() -> None:
    forward = resolve_tempo_match(124.0, 62.0)
    backward = resolve_tempo_match(62.0, 124.0)

    assert forward.playback_ratio == 1.0
    assert forward.stretch_pct == 0.0
    assert forward.effective_to_bpm == 124.0
    assert forward.octave_factor == 2.0
    assert backward.playback_ratio == 1.0
    assert backward.stretch_pct == 0.0
    assert backward.effective_to_bpm == 62.0
    assert backward.octave_factor == 0.5

    with pytest.raises(ValueError):
        resolve_tempo_match(0.0, 120.0)


def test_candidate_graph_evaluates_every_ordered_pair_in_normal_libraries(
    tmp_aidj, tmp_path: Path
) -> None:
    hashes: list[str] = []
    for i in range(15):
        h = _track(tmp_path, f"track-{i}")
        hashes.append(h)
        track_profiles.upsert(_profile(h, bpm=124.0 + i * 0.1))
    project = projects.create("pre-prune")

    result = build_candidate_graph(project.id, track_hashes=hashes)

    assert result.usable_tracks == 15
    assert len(result.candidates) == 15 * 14 * 3
    assert not any("adaptive resource pruning" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    ("target_bpm", "expected"),
    [
        (
            123.0,
            {
                TransitionTechnique.PHRASE_SWAP,
                TransitionTechnique.FILTER_BLEND,
                TransitionTechnique.LONG_CROSSFADE,
                TransitionTechnique.ECHO_OUT,
            },
        ),
        (
            126.0,
            {
                TransitionTechnique.FILTER_BLEND,
                TransitionTechnique.LONG_CROSSFADE,
                TransitionTechnique.ECHO_OUT,
            },
        ),
        (
            132.0,
            {TransitionTechnique.LONG_CROSSFADE, TransitionTechnique.ECHO_OUT},
        ),
        (140.0, {TransitionTechnique.ECHO_OUT}),
    ],
)
def test_candidate_graph_applies_technique_specific_stretch_limits(
    tmp_aidj,
    tmp_path: Path,
    target_bpm: float,
    expected: set[TransitionTechnique],
) -> None:
    source = _track(tmp_path, "source")
    target = _track(tmp_path, "target")
    track_profiles.upsert(_profile(source, bpm=120.0))
    track_profiles.upsert(_profile(target, bpm=target_bpm))
    project = projects.create("technique thresholds")

    result = build_candidate_graph(project.id, track_hashes=[source, target])

    forward = next(candidate for candidate in result.candidates if candidate.from_track == source)
    assert set(forward.allowed_techniques) == expected
    assert forward.allowed_techniques[0] is forward.scores.preferred_technique
    assert {assessment.technique for assessment in forward.scores.assessments} == set(
        TransitionTechnique
    )


def test_candidate_graph_scores_cue_pairs_individually(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=120.0))
    track_profiles.upsert(_profile(right, bpm=120.0))
    project = projects.create("cue evidence")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    forward = [candidate for candidate in result.candidates if candidate.from_track == left]
    assert len(forward) == 3
    assert len({candidate.scores.score for candidate in forward}) > 1
    assert all("phrase" in candidate.scores.score_components for candidate in forward)


def test_candidate_graph_respects_force_false(tmp_aidj, tmp_path: Path) -> None:
    a = _track(tmp_path, "a")
    b = _track(tmp_path, "b")
    c = _track(tmp_path, "c")
    for h, bpm in [(a, 120.0), (b, 121.0), (c, 122.0)]:
        track_profiles.upsert(_profile(h, bpm=bpm))
    project = projects.create("cached")
    first = build_candidate_graph(project.id, track_hashes=[a, b])

    cached = build_candidate_graph(project.id, track_hashes=[a, b], force=False)

    assert [c.id for c in cached.candidates] == [c.id for c in first.candidates]
    assert any("recomputed from current inputs; candidates unchanged" in w for w in cached.warnings)

    expanded = build_candidate_graph(project.id, track_hashes=[a, b, c], force=False)
    pairs = {(item.from_track, item.to_track) for item in expanded.candidates}

    assert expanded.requested_tracks == 3
    assert pairs == {(x, y) for x in (a, b, c) for y in (a, b, c) if x != y}


def test_force_false_recomputes_after_analysis_label_change(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    left_run = _analysis_run(left)
    right_run = _analysis_run(right)
    track_profiles.upsert(_profile(left, bpm=124.0, run_id=left_run.id))
    track_profiles.upsert(_profile(right, bpm=124.5, run_id=right_run.id))
    project = projects.create("fresh evidence")
    first = build_candidate_graph(project.id, track_hashes=[left, right])
    ids_by_key = {
        (edge.from_track, edge.to_track, edge.from_cue_bar, edge.to_cue_bar): edge.id
        for edge in first.candidates
    }

    analysis_labels.add(
        analysis_run_id=right_run.id,
        kind=AnalysisLabelKind.WRONG_DOWNBEAT_PHASE,
    )
    rebuilt = build_candidate_graph(project.id, track_hashes=[left, right], force=False)

    assert rebuilt.candidates
    assert all(
        edge.scores.verification is CandidateVerification.HAS_FAILURE_LABEL
        for edge in rebuilt.candidates
    )
    assert all(
        edge.allowed_techniques == [TransitionTechnique.ECHO_OUT] for edge in rebuilt.candidates
    )
    assert {
        (edge.from_track, edge.to_track, edge.from_cue_bar, edge.to_cue_bar): edge.id
        for edge in rebuilt.candidates
    } == ids_by_key
    assert any("recomputed from current inputs; candidates changed" in w for w in rebuilt.warnings)


def test_force_false_recomputes_sparse_graph_deterministically(
    tmp_aidj, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lower only the activation threshold. Twenty-six tracks is the smallest
    # useful exercise of the production minimum target fan-out of 24.
    monkeypatch.setattr(candidate_graph, "FULL_PAIRWISE_TRACK_LIMIT", 10)
    track_hashes: list[str] = []
    for index in range(26):
        track_hash = _track(tmp_path, f"sparse-{index:02d}")
        track_hashes.append(track_hash)
        track_profiles.upsert(_profile(track_hash, bpm=118.0 + index * 0.1))
    project = projects.create("sparse cache")
    first = build_candidate_graph(
        project.id,
        track_hashes=track_hashes,
        max_candidates_per_pair=1,
    )
    first_ids = {
        (edge.from_track, edge.to_track, edge.from_cue_bar, edge.to_cue_bar): edge.id
        for edge in first.candidates
    }

    rebuilt = build_candidate_graph(
        project.id,
        track_hashes=list(reversed(track_hashes)),
        max_candidates_per_pair=1,
        force=False,
    )

    rebuilt_ids = {
        (edge.from_track, edge.to_track, edge.from_cue_bar, edge.to_cue_bar): edge.id
        for edge in rebuilt.candidates
    }
    assert len({(edge.from_track, edge.to_track) for edge in rebuilt.candidates}) == 26 * 24
    assert rebuilt_ids == first_ids
    assert any(
        "recomputed from current inputs; candidates unchanged" in w for w in rebuilt.warnings
    )


def test_candidate_graph_uses_label_verification_status(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    lrun = _analysis_run(left)
    rrun = _analysis_run(right)
    analysis_labels.add(analysis_run_id=lrun.id, kind=AnalysisLabelKind.CORRECT)
    analysis_labels.add(analysis_run_id=rrun.id, kind=AnalysisLabelKind.CORRECT)
    track_profiles.upsert(_profile(left, bpm=124.0, run_id=lrun.id, camelot="8B"))
    track_profiles.upsert(_profile(right, bpm=124.5, run_id=rrun.id, camelot="9B"))
    project = projects.create("verified")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.candidates[0].scores.verification is CandidateVerification.VERIFIED
    assert result.candidates[0].scores.key_compatible is True
    assert "verified_sources" in result.candidates[0].scores.reasons


def test_candidate_graph_accepts_relative_camelot_modes(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0, camelot="8A"))
    track_profiles.upsert(_profile(right, bpm=124.5, camelot="8B"))
    project = projects.create("relative modes")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.candidates
    assert {c.scores.key_compatible for c in result.candidates} == {True}
    assert all("harmonic_match" in c.scores.reasons for c in result.candidates)


def test_low_confidence_key_is_treated_as_unknown_not_a_full_harmonic_match(
    tmp_aidj, tmp_path: Path
) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0, camelot="8A", key_confidence=0.1))
    track_profiles.upsert(_profile(right, bpm=124.5, camelot="8A", key_confidence=0.1))
    project = projects.create("uncertain keys")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.candidates
    assert {candidate.scores.key_compatible for candidate in result.candidates} == {None}
    assert all("key_unknown" in candidate.scores.reasons for candidate in result.candidates)


def test_candidate_graph_requires_independent_failed_renders_before_suppression(
    tmp_aidj, tmp_path: Path
) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0))
    track_profiles.upsert(_profile(right, bpm=124.5))
    tracks.set_genre(left, "house")
    tracks.set_genre(right, "house")
    project = projects.create("feedback")
    first = build_candidate_graph(project.id, track_hashes=[left, right])
    candidate = next(c for c in first.candidates if c.from_track == left)
    assert candidate.id is not None
    assert TransitionTechnique.LONG_CROSSFADE in candidate.allowed_techniques

    render = render_artifacts.create_running(
        project_id=project.id,
        candidate_id=candidate.id,
        from_track=candidate.from_track,
        to_track=candidate.to_track,
        technique=RenderTechnique.LONG_CROSSFADE,
        request_config=_render_request_config(),
    )
    for _ in range(3):
        render_labels.add(render_id=render.id, kind=RenderLabelKind.TOO_ABRUPT)
    assert render.claim_token is not None
    render_artifacts.fail(
        render_id=render.id,
        claim_token=render.claim_token,
        error="listening trial complete",
    )

    rebuilt = build_candidate_graph(project.id, track_hashes=[left, right])
    matching = [c for c in rebuilt.candidates if c.from_track == left]
    assert matching
    assert all(TransitionTechnique.LONG_CROSSFADE in c.allowed_techniques for c in matching)

    for _ in range(2):
        trial = render_artifacts.create_running(
            project_id=project.id,
            candidate_id=candidate.id,
            from_track=candidate.from_track,
            to_track=candidate.to_track,
            technique=RenderTechnique.LONG_CROSSFADE,
            request_config=_render_request_config(),
        )
        render_labels.add(render_id=trial.id, kind=RenderLabelKind.TOO_ABRUPT)
        assert trial.claim_token is not None
        render_artifacts.fail(
            render_id=trial.id,
            claim_token=trial.claim_token,
            error="listening trial complete",
        )

    rebuilt = build_candidate_graph(project.id, track_hashes=[left, right])

    matching = [c for c in rebuilt.candidates if c.from_track == left]
    assert matching
    assert all(TransitionTechnique.LONG_CROSSFADE not in c.allowed_techniques for c in matching)


def test_candidate_graph_penalizes_failure_labeled_sources(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    lrun = _analysis_run(left)
    rrun = _analysis_run(right)
    analysis_labels.add(analysis_run_id=lrun.id, kind=AnalysisLabelKind.CORRECT)
    analysis_labels.add(analysis_run_id=rrun.id, kind=AnalysisLabelKind.WRONG_DOWNBEAT_PHASE)
    track_profiles.upsert(_profile(left, bpm=124.0, run_id=lrun.id))
    track_profiles.upsert(_profile(right, bpm=124.5, run_id=rrun.id))
    project = projects.create("failure")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.candidates[0].scores.verification is CandidateVerification.HAS_FAILURE_LABEL
    assert "failure_labeled_source" in result.candidates[0].scores.reasons
    assert all(
        candidate.allowed_techniques == [TransitionTechnique.ECHO_OUT]
        for candidate in result.candidates
    )


def test_wrong_section_label_does_not_disable_beatmatched_techniques(
    tmp_aidj, tmp_path: Path
) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    left_run = _analysis_run(left)
    right_run = _analysis_run(right)
    analysis_labels.add(analysis_run_id=left_run.id, kind=AnalysisLabelKind.CORRECT)
    analysis_labels.add(
        analysis_run_id=right_run.id,
        kind=AnalysisLabelKind.WRONG_SECTION_LABELS,
    )
    track_profiles.upsert(_profile(left, bpm=124.0, run_id=left_run.id))
    track_profiles.upsert(_profile(right, bpm=124.5, run_id=right_run.id))
    project = projects.create("section labels")

    result = build_candidate_graph(project.id, track_hashes=[left, right])

    assert result.candidates
    assert all(
        TransitionTechnique.PHRASE_SWAP in candidate.allowed_techniques
        for candidate in result.candidates
    )
    assert all(
        candidate.scores.score_components.get("structure") is None
        for candidate in result.candidates
    )


def test_candidate_graph_rejects_unknown_project(tmp_aidj) -> None:
    try:
        build_candidate_graph(999)
    except ProjectNotFoundError as exc:
        assert "999" in str(exc)
    else:
        raise AssertionError("expected ProjectNotFoundError")


def test_track_delete_cascades_candidate_edges(tmp_aidj, tmp_path: Path) -> None:
    left = _track(tmp_path, "left")
    right = _track(tmp_path, "right")
    track_profiles.upsert(_profile(left, bpm=124.0))
    track_profiles.upsert(_profile(right, bpm=126.0))
    project = projects.create("cascade")
    result = build_candidate_graph(project.id, track_hashes=[left, right])
    assert result.candidates

    assert tracks.delete(left) is True

    assert candidates.list_for_project(project.id) == []
