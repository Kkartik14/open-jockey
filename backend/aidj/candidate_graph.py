"""Deterministic transition candidate graph.

The graph expands canonical ``TrackProfile`` evidence into directed cue pairs.
It decides what the local renderer can safely attempt; set ordering remains a
separate planner concern. Scores are explanatory rankings, not a replacement
for listening labels.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from aidj.mix_policy import transition_timing_policy
from aidj.store import (
    analysis_labels,
    candidates,
    projects,
    render_labels,
    track_profiles,
    tracks,
)
from aidj.store.models import (
    CURRENT_GRAPH_VERSION,
    CURRENT_PROFILE_VERSION,
    AnalysisLabelKind,
    CandidateGraphBuildResult,
    CandidateVerification,
    Readiness,
    RenderLabelKind,
    RenderTechnique,
    ScoreDimensions,
    SectionLabel,
    TechniqueAssessment,
    TrackProfile,
    TransitionCandidate,
    TransitionScores,
    TransitionTechnique,
)

PHRASE_BARS = 8
DEFAULT_MAX_CANDIDATES_PER_PAIR = 3
FULL_PAIRWISE_TRACK_LIMIT = 50
_PEAK_PERCENTILE = 0.80
_MIN_PEAK_RELATIVE_ENERGY = 0.72
_MAX_PEAK_RELATIVE_ENERGY = 0.85
_MIN_AUDIBLE_RELATIVE_ENERGY = 0.08
_MIN_RELEASE_LEAD_ENERGY = 0.40
_MIN_RELEASE_DELTA = 0.25
_MAX_RELEASE_FOLLOWING_ENERGY = 0.55

_TECHNIQUE_STRETCH_LIMITS: dict[TransitionTechnique, float | None] = {
    TransitionTechnique.PHRASE_SWAP: 3.0,
    TransitionTechnique.FILTER_BLEND: 6.0,
    TransitionTechnique.LONG_CROSSFADE: 10.0,
    TransitionTechnique.ECHO_OUT: None,
}
_TECHNIQUE_ORDER = {
    technique: index
    for index, technique in enumerate(
        (
            TransitionTechnique.PHRASE_SWAP,
            TransitionTechnique.FILTER_BLEND,
            TransitionTechnique.LONG_CROSSFADE,
            TransitionTechnique.ECHO_OUT,
        )
    )
}
_TECHNIQUE_QUALITY_PRIOR: dict[TransitionTechnique, float] = {
    TransitionTechnique.PHRASE_SWAP: 1.0,
    TransitionTechnique.FILTER_BLEND: 0.98,
    TransitionTechnique.LONG_CROSSFADE: 0.94,
    TransitionTechnique.ECHO_OUT: 0.82,
}
_SCORE_WEIGHTS: dict[str, float] = {
    "timing": 0.18,
    "window": 0.12,
    "tempo": 0.17,
    "phrase": 0.14,
    "structure": 0.10,
    "harmonic": 0.10,
    "energy": 0.08,
    "vocal_safety": 0.06,
    "feedback": 0.05,
}
_TIMING_FAILURE_LABELS = frozenset(
    {
        AnalysisLabelKind.HALF_TIME,
        AnalysisLabelKind.DOUBLE_TIME,
        AnalysisLabelKind.WRONG_DOWNBEAT_PHASE,
        AnalysisLabelKind.EARLY_BY_MS,
        AnalysisLabelKind.LATE_BY_MS,
        AnalysisLabelKind.UNUSABLE,
    }
)
_ENTRY_SECTION_SCORES: dict[SectionLabel, float] = {
    SectionLabel.INTRO: 1.0,
    SectionLabel.INSTRUMENTAL: 0.9,
    SectionLabel.BREAKDOWN: 0.8,
    SectionLabel.VERSE: 0.65,
    SectionLabel.UNKNOWN: 0.55,
    SectionLabel.BRIDGE: 0.55,
    SectionLabel.CHORUS: 0.45,
    SectionLabel.DROP: 0.4,
    SectionLabel.OUTRO: 0.1,
}
_EXIT_SECTION_SCORES: dict[SectionLabel, float] = {
    SectionLabel.OUTRO: 1.0,
    SectionLabel.INSTRUMENTAL: 0.9,
    SectionLabel.BREAKDOWN: 0.85,
    SectionLabel.UNKNOWN: 0.55,
    SectionLabel.BRIDGE: 0.55,
    SectionLabel.VERSE: 0.45,
    SectionLabel.CHORUS: 0.4,
    SectionLabel.DROP: 0.3,
    SectionLabel.INTRO: 0.2,
}


class ProjectNotFoundError(LookupError):
    """Raised when a candidate graph is requested for an unknown project."""


@dataclass(frozen=True)
class TempoMatchResolution:
    """One octave-aware interpretation used by scoring and rendering."""

    from_bpm: float
    to_bpm: float
    effective_to_bpm: float
    octave_factor: float
    playback_ratio: float
    stretch_pct: float


@dataclass(frozen=True)
class CuePoint:
    bar: int
    time_sec: float
    phrase_strength: float
    grid_confidence: float
    section_label: SectionLabel | None = None
    section_boundary: bool = False
    section_alignment: float = 0.0
    energy_release: bool = False


def resolve_tempo_match(from_bpm: float, to_bpm: float) -> TempoMatchResolution:
    """Resolve half/double-time ambiguity and return the actual playback ratio.

    Choosing the effective target BPM and deriving the ratio in one place keeps
    the graph from declaring an octave relation compatible and then rendering
    it at half or double speed.
    """
    if not math.isfinite(from_bpm) or not math.isfinite(to_bpm) or from_bpm <= 0 or to_bpm <= 0:
        raise ValueError("from_bpm and to_bpm must be finite positive numbers")

    preference = {1.0: 0, 0.5: 1, 2.0: 2}
    choices: list[tuple[float, int, float, float]] = []
    for factor in (1.0, 0.5, 2.0):
        effective = to_bpm * factor
        ratio = from_bpm / effective
        choices.append((abs(math.log2(ratio)), preference[factor], factor, ratio))
    _, _, factor, ratio = min(choices)
    effective = to_bpm * factor
    stretch_pct = (max(ratio, 1.0 / ratio) - 1.0) * 100.0
    return TempoMatchResolution(
        from_bpm=from_bpm,
        to_bpm=to_bpm,
        effective_to_bpm=effective,
        octave_factor=factor,
        playback_ratio=ratio,
        stretch_pct=stretch_pct,
    )


def build_candidate_graph(
    project_id: int,
    *,
    track_hashes: list[str] | None = None,
    max_candidates_per_pair: int = DEFAULT_MAX_CANDIDATES_PER_PAIR,
    force: bool = True,
) -> CandidateGraphBuildResult:
    """Build and persist deterministic, technique-aware transition edges."""
    project = projects.get(project_id)
    if project is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    if max_candidates_per_pair < 1:
        raise ValueError("max_candidates_per_pair must be >= 1")

    requested = _requested_track_hashes(track_hashes)
    existing = candidates.list_all_for_project(project_id)
    profiles, skipped = _usable_profiles(requested)
    labels_by_run = _labels_for_profiles(profiles)
    genres_by_hash = _genres_for_profiles(profiles)
    render_feedback = render_labels.rollup_by_technique_and_pair()
    resource_pruned = len(profiles) > FULL_PAIRWISE_TRACK_LIMIT

    built: list[TransitionCandidate] = []
    for source in profiles:
        for target in _candidate_targets(source, profiles, resource_pruned=resource_pruned):
            built.extend(
                _build_pair_candidates(
                    project_id,
                    source,
                    target,
                    labels_by_run,
                    genres_by_hash,
                    render_feedback,
                    max_candidates=max_candidates_per_pair,
                )
            )

    graph_unchanged = _candidate_payloads(existing) == _candidate_payloads(built)
    persisted = candidates.replace_for_project(project_id, built)
    warnings = [
        "candidate graph is deterministic evidence; listening labels remain truth",
    ]
    if not force:
        change = "unchanged" if graph_unchanged else "changed"
        warnings.append(f"candidate graph recomputed from current inputs; candidates {change}")
    if resource_pruned:
        warnings.append("adaptive connected resource pruning applied above 50 usable tracks")
    if any(c.scores.verification is not CandidateVerification.VERIFIED for c in persisted):
        warnings.append("one or more candidates use unverified or failure-labeled analyzer output")
    if any(_uses_synthetic_downbeats(profile) for profile in profiles):
        warnings.append(
            "librosa downbeat phase is synthetic; verify click tracks before trusting phrase mixes"
        )
    return CandidateGraphBuildResult(
        project=project,
        requested_tracks=len(requested),
        usable_tracks=len(profiles),
        skipped_tracks=skipped,
        candidates=persisted,
        warnings=warnings,
    )


def _candidate_payloads(
    items: list[TransitionCandidate],
) -> dict[tuple[str, str, int, int], tuple[dict[str, object], tuple[str, ...]]]:
    """Return persisted semantics without database identity or timestamps."""
    return {
        (
            item.from_track,
            item.to_track,
            item.from_cue_bar,
            item.to_cue_bar,
        ): (
            item.scores.model_dump(mode="json"),
            tuple(technique.value for technique in item.allowed_techniques),
        )
        for item in items
    }


def _requested_track_hashes(track_hashes: list[str] | None) -> list[str]:
    if track_hashes is not None:
        return list(dict.fromkeys(track_hashes))
    return [track.content_hash for track in tracks.list_all(limit=10_000)]


def _candidate_targets(
    source: TrackProfile,
    profiles: list[TrackProfile],
    *,
    resource_pruned: bool,
) -> list[TrackProfile]:
    targets = [profile for profile in profiles if profile.track_hash != source.track_hash]
    if not resource_pruned:
        return sorted(targets, key=lambda profile: profile.track_hash)

    assert source.tempo is not None
    limit = max(24, min(64, math.ceil(2.0 * math.sqrt(len(profiles)))))
    ring = sorted(profiles, key=lambda profile: profile.track_hash)
    source_index = next(index for index, profile in enumerate(ring) if profile is source)
    bridges = {
        ring[(source_index - 1) % len(ring)].track_hash,
        ring[(source_index + 1) % len(ring)].track_hash,
    }
    bridge_targets = [target for target in targets if target.track_hash in bridges]
    ranked = sorted(
        (target for target in targets if target.track_hash not in bridges),
        key=lambda target: (-_target_prefilter_score(source, target), target.track_hash),
    )
    selected = [*ranked[: max(0, limit - len(bridge_targets))], *bridge_targets]
    return sorted(selected, key=lambda profile: profile.track_hash)


def _target_prefilter_score(source: TrackProfile, target: TrackProfile) -> float:
    assert source.tempo is not None and target.tempo is not None
    stretch = resolve_tempo_match(source.tempo.bpm, target.tempo.bpm).stretch_pct
    tempo = math.exp(-stretch / 12.0)
    harmonic = _harmonic_score(source, target)
    harmonic = 0.5 if harmonic is None else harmonic
    source_energy = source.energy.track_energy if source.energy is not None else None
    target_energy = target.energy.track_energy if target.energy is not None else None
    energy = (
        0.5
        if source_energy is None or target_energy is None
        else 1.0 - abs(source_energy - target_energy)
    )
    return 0.60 * tempo + 0.25 * harmonic + 0.15 * energy


def _usable_profiles(track_hashes: list[str]) -> tuple[list[TrackProfile], dict[str, str]]:
    profiles: list[TrackProfile] = []
    skipped: dict[str, str] = {}
    for track_hash in track_hashes:
        if tracks.get(track_hash) is None:
            skipped[track_hash] = "track_missing"
            continue
        profile = track_profiles.get(track_hash)
        if profile is None:
            skipped[track_hash] = "profile_missing"
            continue
        if profile.profile_version < CURRENT_PROFILE_VERSION or track_profiles.is_stale(track_hash):
            skipped[track_hash] = "profile_stale"
            continue
        if profile.readiness is Readiness.BLOCKED:
            skipped[track_hash] = "profile_blocked"
            continue
        if profile.tempo is None or profile.beat_grid is None:
            skipped[track_hash] = "missing_tempo_or_beat_grid"
            continue
        if not _bar_cues(profile):
            skipped[track_hash] = "no_phrase_cues"
            continue
        profiles.append(profile)
    return profiles, skipped


def _labels_for_profiles(
    profiles: list[TrackProfile],
) -> dict[int, list[AnalysisLabelKind]]:
    run_ids = [
        profile.beat_grid.provenance.analysis_run_id
        for profile in profiles
        if profile.beat_grid is not None
        and profile.beat_grid.provenance.analysis_run_id is not None
    ]
    labels = analysis_labels.list_for_runs(run_ids)
    return {run_id: [label.kind for label in items] for run_id, items in labels.items()}


def _genres_for_profiles(profiles: list[TrackProfile]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for profile in profiles:
        track = tracks.get(profile.track_hash)
        result[profile.track_hash] = track.genre if track is not None else None
    return result


def _build_pair_candidates(
    project_id: int,
    source: TrackProfile,
    target: TrackProfile,
    labels_by_run: dict[int, list[AnalysisLabelKind]],
    genres_by_hash: dict[str, str | None],
    render_feedback: dict[tuple[RenderTechnique, str], dict[RenderLabelKind, int]],
    *,
    max_candidates: int,
) -> list[TransitionCandidate]:
    assert source.tempo is not None and source.beat_grid is not None
    assert target.tempo is not None and target.beat_grid is not None

    tempo = resolve_tempo_match(source.tempo.bpm, target.tempo.bpm)
    family = render_labels.pair_family_key(
        from_beat_source=source.beat_grid.provenance.source,
        to_beat_source=target.beat_grid.provenance.source,
        from_genre=genres_by_hash.get(source.track_hash),
        to_genre=genres_by_hash.get(target.track_hash),
    )
    verification = _verification_status(source, target, labels_by_run)
    pair_labels = _profile_labels(source, labels_by_run) + _profile_labels(target, labels_by_run)
    timing_failed = any(label in _TIMING_FAILURE_LABELS for label in pair_labels)
    sections_trusted = AnalysisLabelKind.WRONG_SECTION_LABELS not in pair_labels
    harmonic_score = _harmonic_score(source, target)
    key_compatible = _key_compatible(source, target)

    pair: list[TransitionCandidate] = []
    for from_cue in _outgoing_cues(source):
        for to_cue in _incoming_cues(target):
            structure_score = _structure_score(
                from_cue,
                to_cue,
                sections_trusted=sections_trusted,
            )
            energy_score = _energy_compatibility(source, target, from_cue, to_cue)
            assessments = _assess_techniques(
                source,
                target,
                from_cue,
                to_cue,
                tempo,
                verification,
                timing_failed=timing_failed,
                harmonic_score=harmonic_score,
                structure_score=structure_score,
                energy_score=energy_score,
                family=family,
                render_feedback=render_feedback,
            )
            feasible = [assessment for assessment in assessments if assessment.feasible]
            if not feasible:
                continue
            feasible.sort(
                key=lambda assessment: (
                    -assessment.score,
                    _TECHNIQUE_ORDER[assessment.technique],
                )
            )
            preferred = feasible[0]
            allowed = [assessment.technique for assessment in feasible]
            reasons = _base_reasons(tempo, key_compatible, verification)
            if source.energy is not None:
                reasons.append("peak_protected_exit")
            if from_cue.energy_release:
                reasons.append("energy_release_exit")
            if target.energy is not None:
                reasons.append("audible_non_peak_entry")
            reasons.extend(reason for reason in preferred.reasons if reason not in reasons)
            components = {
                name: value
                for name, value in preferred.dimensions.model_dump().items()
                if value is not None
            }
            pair.append(
                TransitionCandidate(
                    project_id=project_id,
                    from_track=source.track_hash,
                    to_track=target.track_hash,
                    from_cue_bar=from_cue.bar,
                    to_cue_bar=to_cue.bar,
                    scores=TransitionScores(
                        graph_version=CURRENT_GRAPH_VERSION,
                        score=preferred.score,
                        confidence=preferred.confidence,
                        tempo_delta_pct=round(tempo.stretch_pct, 6),
                        tempo_match_ratio=round(preferred.tempo_match_ratio, 6),
                        effective_to_bpm=round(tempo.effective_to_bpm, 6),
                        tempo_octave_factor=tempo.octave_factor,
                        from_bpm=source.tempo.bpm,
                        to_bpm=target.tempo.bpm,
                        from_cue_sec=from_cue.time_sec,
                        to_cue_sec=to_cue.time_sec,
                        phrase_bars=PHRASE_BARS,
                        key_compatible=key_compatible,
                        verification=verification,
                        from_source=source.beat_grid.provenance.source,
                        to_source=target.beat_grid.provenance.source,
                        score_components=components,
                        preferred_technique=preferred.technique,
                        native_tempo_fallback=preferred.technique is TransitionTechnique.ECHO_OUT,
                        assessments=assessments,
                        reasons=reasons,
                    ),
                    allowed_techniques=allowed,
                )
            )
    pair.sort(
        key=lambda candidate: (
            -candidate.scores.score,
            candidate.from_cue_bar,
            candidate.to_cue_bar,
        )
    )
    return pair[:max_candidates]


def _assess_techniques(
    source: TrackProfile,
    target: TrackProfile,
    from_cue: CuePoint,
    to_cue: CuePoint,
    tempo: TempoMatchResolution,
    verification: CandidateVerification,
    *,
    timing_failed: bool,
    harmonic_score: float | None,
    structure_score: float | None,
    energy_score: float | None,
    family: str,
    render_feedback: dict[tuple[RenderTechnique, str], dict[RenderLabelKind, int]],
) -> list[TechniqueAssessment]:
    assessments: list[TechniqueAssessment] = []
    for technique in _TECHNIQUE_ORDER:
        limit = _TECHNIQUE_STRETCH_LIMITS[technique]
        ratio = 1.0 if technique is TransitionTechnique.ECHO_OUT else tempo.playback_ratio
        feedback_counts = render_feedback.get((RenderTechnique(technique.value), family), {})
        reasons: list[str] = []
        warnings: list[str] = []
        failures: list[str] = []

        if timing_failed and technique is not TransitionTechnique.ECHO_OUT:
            failures.append("known_timing_failure")
        if limit is not None and tempo.stretch_pct > limit + 1e-9:
            failures.append(f"stretch_exceeds_{limit:g}_percent")
        if _technique_hard_failed(feedback_counts):
            failures.append("suppressed_by_render_feedback")

        musical_timing = transition_timing_policy(technique.value, source.tempo.bpm)
        min_overlap = musical_timing.minimum_transition_sec
        source_post = source.beat_grid.duration_sec - from_cue.time_sec
        target_post = target.beat_grid.duration_sec - to_cue.time_sec
        target_output_post = target_post / ratio
        available = min(source_post, target_output_post)
        if available + 1e-9 < min_overlap:
            failures.append("insufficient_audio_window")

        vocal_safety = _vocal_safety(
            source,
            target,
            from_cue,
            to_cue,
            musical_timing.preferred_transition_sec,
            technique,
        )
        if vocal_safety is None:
            warnings.append("vocal_evidence_unavailable")
            if technique in {
                TransitionTechnique.FILTER_BLEND,
                TransitionTechnique.LONG_CROSSFADE,
            }:
                failures.append("vocal_evidence_required_for_long_overlap")
        elif vocal_safety < 0.5 and technique is not TransitionTechnique.ECHO_OUT:
            failures.append("vocal_collision")

        phrase = _phrase_score(source, target, from_cue, to_cue)
        timing = _timing_score(
            verification,
            from_cue,
            to_cue,
            technique,
            timing_failed=timing_failed,
        )
        window = min(
            1.0,
            max(0.0, available / musical_timing.preferred_transition_sec),
        )
        if technique is TransitionTechnique.ECHO_OUT:
            pulse_distance = abs(math.log2(tempo.playback_ratio))
            tempo_score = math.exp(-pulse_distance / 0.35)
            reasons.append("native_tempo_bridge")
            if tempo.stretch_pct > 10.0:
                warnings.append("large_native_tempo_change")
        else:
            assert limit is not None
            # Audible stretch is the same signal whichever beatmatched
            # technique permits it; the policy limit controls feasibility,
            # not an artificial score advantage for looser techniques.
            tempo_score = math.exp(-tempo.stretch_pct / 4.0)
            reasons.append(f"tempo_stretch={tempo.stretch_pct:.2f}%")

        feedback_score = _feedback_score(feedback_counts)
        technique_harmonic = _technique_harmonic_score(harmonic_score, technique)
        dimensions = ScoreDimensions(
            timing=round(timing, 6),
            window=round(window, 6),
            tempo=round(tempo_score, 6),
            phrase=round(phrase, 6),
            structure=round(structure_score, 6) if structure_score is not None else None,
            harmonic=round(technique_harmonic, 6) if technique_harmonic is not None else None,
            energy=round(energy_score, 6) if energy_score is not None else None,
            vocal_safety=round(vocal_safety, 6) if vocal_safety is not None else None,
            feedback=round(feedback_score, 6) if feedback_score is not None else None,
        )
        score, confidence = _score_dimensions(dimensions)
        feasible = not failures
        if not feasible:
            reasons.extend(failures)
            score = 0.0
        else:
            reasons.extend(("phrase_aligned", "audio_window_valid"))
            score *= _TECHNIQUE_QUALITY_PRIOR[technique]
        assessments.append(
            TechniqueAssessment(
                technique=technique,
                feasible=feasible,
                score=round(score, 6),
                confidence=round(confidence, 6),
                tempo_match_ratio=round(ratio, 6),
                dimensions=dimensions,
                reasons=reasons,
                warnings=warnings,
            )
        )
    return assessments


def _technique_harmonic_score(
    harmonic_score: float | None,
    technique: TransitionTechnique,
) -> float | None:
    """Account for how much tonal overlap each technique exposes.

    The underlying key relation is unchanged. This dimension measures render
    safety: echo-out largely separates the songs, while a long crossfade leaves
    both tonal centres audible together.
    """
    if harmonic_score is None:
        return None
    concealment = {
        TransitionTechnique.LONG_CROSSFADE: 0.0,
        TransitionTechnique.FILTER_BLEND: 0.30,
        TransitionTechnique.PHRASE_SWAP: 0.50,
        TransitionTechnique.ECHO_OUT: 0.85,
    }[technique]
    return harmonic_score + (1.0 - harmonic_score) * concealment


def _vocal_safety(
    source: TrackProfile,
    target: TrackProfile,
    from_cue: CuePoint,
    to_cue: CuePoint,
    transition_sec: float,
    technique: TransitionTechnique,
) -> float | None:
    source_vocal = _has_vocal_overlap(source, from_cue.time_sec, transition_sec)
    target_vocal = _has_vocal_overlap(target, to_cue.time_sec, transition_sec)
    if source_vocal is None or target_vocal is None:
        return None
    raw = 0.0 if source_vocal and target_vocal else 0.55 if source_vocal or target_vocal else 1.0
    concealment = {
        TransitionTechnique.LONG_CROSSFADE: 0.0,
        TransitionTechnique.FILTER_BLEND: 0.0,
        TransitionTechnique.PHRASE_SWAP: 0.40,
        TransitionTechnique.ECHO_OUT: 0.80,
    }[technique]
    return raw + (1.0 - raw) * concealment


def _has_vocal_overlap(
    profile: TrackProfile,
    cue_sec: float,
    duration_sec: float,
) -> bool | None:
    if profile.vocals is None:
        return None
    end_sec = cue_sec + duration_sec
    return any(
        window.is_vocal and window.start_sec < end_sec and window.end_sec > cue_sec
        for window in profile.vocals.windows
    )


def _score_dimensions(dimensions: ScoreDimensions) -> tuple[float, float]:
    values = dimensions.model_dump()
    known_weight = sum(_SCORE_WEIGHTS[name] for name, value in values.items() if value is not None)
    if known_weight <= 0:
        return 0.0, 0.0
    quality = (
        sum(_SCORE_WEIGHTS[name] * value for name, value in values.items() if value is not None)
        / known_weight
    )
    coverage = known_weight / sum(_SCORE_WEIGHTS.values())
    score = quality * (0.85 + 0.15 * coverage)
    timing = dimensions.timing if dimensions.timing is not None else 0.5
    return min(1.0, max(0.0, score)), min(1.0, max(0.0, coverage * timing))


def _base_reasons(
    tempo: TempoMatchResolution,
    key_compatible: bool | None,
    verification: CandidateVerification,
) -> list[str]:
    reasons = ["phrase_aligned", f"tempo_delta={tempo.stretch_pct:.2f}%"]
    if tempo.octave_factor != 1.0:
        reasons.append(f"tempo_octave_factor={tempo.octave_factor:g}")
    if key_compatible is True:
        reasons.append("harmonic_match")
    elif key_compatible is False:
        reasons.append("harmonic_mismatch")
    else:
        reasons.append("key_unknown")
    if verification is CandidateVerification.VERIFIED:
        reasons.append("verified_sources")
    elif verification is CandidateVerification.HAS_FAILURE_LABEL:
        reasons.append("failure_labeled_source")
    elif verification is CandidateVerification.PARTIAL:
        reasons.append("partially_verified_sources")
    else:
        reasons.append("unverified_sources")
    return reasons


def _feedback_score(counts: dict[RenderLabelKind, int]) -> float | None:
    if not counts:
        return None
    good = counts.get(RenderLabelKind.GOOD, 0)
    bad = sum(counts.get(kind, 0) for kind in render_labels.BAD_RENDER_LABELS)
    return (good + 2.0) / (good + bad + 4.0)


def _technique_hard_failed(counts: dict[RenderLabelKind, int]) -> bool:
    bad = sum(counts.get(kind, 0) for kind in render_labels.BAD_RENDER_LABELS)
    total = sum(counts.values())
    return bad >= 3 and total > 0 and (bad / total) >= 0.6


def _tempo_delta_pct(from_bpm: float, to_bpm: float) -> float:
    try:
        return resolve_tempo_match(from_bpm, to_bpm).stretch_pct
    except ValueError:
        return math.inf


def tempo_match_ratio(from_bpm: float, to_bpm: float) -> float:
    """Playback ratio that matches incoming audio using octave-safe tempo."""
    return resolve_tempo_match(from_bpm, to_bpm).playback_ratio


def _bar_cues(profile: TrackProfile) -> list[CuePoint]:
    assert profile.beat_grid is not None
    beats = sorted(profile.beat_grid.beats, key=lambda beat: beat.time_sec)
    downbeats = [beat.time_sec for beat in beats if beat.is_downbeat]
    explicit = len(downbeats) >= 2
    boundaries = downbeats if explicit else [beat.time_sec for beat in beats[::4]]
    grid_confidence = _grid_confidence(profile, explicit=explicit)
    cues = [
        CuePoint(
            bar=index,
            time_sec=time_sec,
            phrase_strength=_phrase_strength(index),
            grid_confidence=grid_confidence,
        )
        for index, time_sec in enumerate(boundaries)
    ]
    return _annotate_section_boundaries(profile, cues)


def _uses_synthetic_downbeats(profile: TrackProfile) -> bool:
    if profile.beat_grid is None:
        return False
    analyzer = profile.beat_grid.provenance.source.partition("@")[0]
    return analyzer == "librosa"


def _grid_confidence(profile: TrackProfile, *, explicit: bool) -> float:
    if not explicit:
        return 0.55
    if _uses_synthetic_downbeats(profile):
        # The local librosa plugin assumes beat zero is bar zero and then marks
        # every fourth beat. That is useful scaffolding, not a downbeat model.
        return 0.60
    assert profile.beat_grid is not None
    analyzer = profile.beat_grid.provenance.source.partition("@")[0]
    if analyzer in {"allin1", "allin1_remote"}:
        return 0.90
    return 0.75


def _phrase_strength(bar: int) -> float:
    if bar % 32 == 0:
        return 1.0
    if bar % 16 == 0:
        return 0.92
    if bar % 8 == 0:
        return 0.82
    return 0.55


def _annotate_section_boundaries(
    profile: TrackProfile,
    cues: list[CuePoint],
) -> list[CuePoint]:
    if not cues or profile.sections is None:
        return cues
    intervals = [
        right.time_sec - left.time_sec
        for left, right in zip(cues, cues[1:], strict=False)
        if right.time_sec > left.time_sec
    ]
    bar_duration = sorted(intervals)[len(intervals) // 2] if intervals else 2.0
    annotated = list(cues)
    for section in profile.sections.items:
        for boundary in (section.start_sec, section.end_sec):
            nearest_index = min(
                range(len(annotated)),
                key=lambda index: abs(annotated[index].time_sec - boundary),
            )
            error = abs(annotated[nearest_index].time_sec - boundary)
            if error > bar_duration * 0.5:
                continue
            alignment = math.exp(-error / max(0.05, bar_duration * 0.25))
            current = annotated[nearest_index]
            if alignment > current.section_alignment:
                annotated[nearest_index] = replace(
                    current,
                    phrase_strength=max(current.phrase_strength, 0.9 * alignment),
                    section_label=section.label,
                    section_boundary=True,
                    section_alignment=alignment,
                )
    return annotated


def _phrase_boundary_cues(profile: TrackProfile) -> list[CuePoint]:
    cues = _bar_cues(profile)
    if not cues:
        return []
    selected = [cue for cue in cues if cue.bar % PHRASE_BARS == 0 or cue.section_boundary]
    if cues[0] not in selected:
        selected.append(cues[0])
    return sorted(set(selected), key=lambda cue: (cue.time_sec, cue.bar))


def _incoming_cues(profile: TrackProfile) -> list[CuePoint]:
    cues = _phrase_boundary_cues(profile)
    assert profile.beat_grid is not None
    pool = [
        cue
        for cue in cues
        if cue.time_sec <= profile.beat_grid.duration_sec * 0.5
        and not _cue_is_unresolved_peak(profile, cue.time_sec)
        and _cue_has_audible_runway(profile, cue.time_sec)
    ]
    if not pool:
        pool = cues[:1] if profile.energy is None else []
    limit = _adaptive_cue_limit(len(cues))
    ranked = sorted(
        pool,
        key=lambda cue: (
            not cue.section_boundary,
            -_ENTRY_SECTION_SCORES.get(cue.section_label, 0.5),
            -cue.phrase_strength,
            cue.time_sec,
        ),
    )[:limit]
    return sorted(ranked, key=lambda cue: (cue.time_sec, cue.bar))


def _outgoing_cues(profile: TrackProfile) -> list[CuePoint]:
    assert profile.beat_grid is not None
    cue_by_bar = {cue.bar: cue for cue in _phrase_boundary_cues(profile)}
    cue_by_bar.update({cue.bar: cue for cue in _energy_release_cues(profile)})
    cues = [
        cue
        for cue in cue_by_bar.values()
        if profile.beat_grid.duration_sec - cue.time_sec >= 2.0
        and not _cue_is_unresolved_peak(profile, cue.time_sec)
        and not _cue_precedes_peak_payoff(profile, cue.time_sec)
        and _cue_has_audible_lead(profile, cue.time_sec)
    ]
    pool = [cue for cue in cues if cue.time_sec >= profile.beat_grid.duration_sec * 0.5]
    if not pool:
        pool = cues[-1:] if profile.energy is None else []
    limit = _adaptive_cue_limit(len(cues))
    ranked = sorted(
        pool,
        key=lambda cue: (
            not cue.energy_release,
            not cue.section_boundary,
            -_EXIT_SECTION_SCORES.get(cue.section_label, 0.5),
            -cue.phrase_strength,
            -cue.time_sec,
        ),
    )[:limit]
    return sorted(ranked, key=lambda cue: (-cue.time_sec, cue.bar))


def _energy_release_cues(profile: TrackProfile) -> list[CuePoint]:
    if profile.energy is None or not profile.energy.values or profile.tempo is None:
        return []
    one_bar_sec = 240.0 / profile.tempo.bpm
    releases: list[CuePoint] = []
    for cue in _bar_cues(profile):
        before = _relative_energy_mean(profile, cue.time_sec - one_bar_sec, cue.time_sec)
        after = _relative_energy_mean(profile, cue.time_sec, cue.time_sec + one_bar_sec)
        if (
            before >= _MIN_RELEASE_LEAD_ENERGY
            and before - after >= _MIN_RELEASE_DELTA
            and after <= _MAX_RELEASE_FOLLOWING_ENERGY
        ):
            releases.append(
                replace(
                    cue,
                    phrase_strength=max(cue.phrase_strength, 0.95),
                    energy_release=True,
                )
            )
    return releases


def _cue_is_unresolved_peak(profile: TrackProfile, time_sec: float) -> bool:
    """Reject an exit that starts while the track is still at its payoff.

    The curve is relative within a track, so the absolute floor prevents a
    quiet, flat song from classifying every phrase as a peak while the 80th
    percentile adapts to consistently energetic material.
    """
    peak_floor = _peak_floor(profile)
    if peak_floor is None:
        return False
    return _relative_energy_at(profile, time_sec) >= peak_floor


def _cue_precedes_peak_payoff(profile: TrackProfile, time_sec: float) -> bool:
    peak_floor = _peak_floor(profile)
    if (
        peak_floor is None
        or profile.energy is None
        or profile.tempo is None
        or profile.beat_grid is None
        or not profile.beat_grid.beats
    ):
        return False
    phrase_sec = PHRASE_BARS * 4.0 * 60.0 / profile.tempo.bpm
    last_beat_sec = max(beat.time_sec for beat in profile.beat_grid.beats)
    end_sec = min(time_sec + phrase_sec, last_beat_sec)
    if end_sec <= time_sec:
        return False
    rate = profile.energy.sample_rate_hz
    start = max(0, int(math.floor(time_sec * rate)) + 1)
    end = min(len(profile.energy.values), int(math.ceil(end_sec * rate)))
    return any(value >= peak_floor for value in profile.energy.values[start:end])


def _peak_floor(profile: TrackProfile) -> float | None:
    if profile.energy is None or not profile.energy.values:
        return None
    return max(
        _MIN_PEAK_RELATIVE_ENERGY,
        min(
            _MAX_PEAK_RELATIVE_ENERGY,
            _percentile(profile.energy.values, _PEAK_PERCENTILE),
        ),
    )


def _cue_has_audible_lead(profile: TrackProfile, time_sec: float) -> bool:
    if profile.energy is None or not profile.energy.values or profile.tempo is None:
        return True
    one_bar_sec = 240.0 / profile.tempo.bpm
    return (
        _relative_energy_mean(profile, time_sec - one_bar_sec, time_sec)
        >= _MIN_AUDIBLE_RELATIVE_ENERGY
    )


def _cue_has_audible_runway(profile: TrackProfile, time_sec: float) -> bool:
    if profile.energy is None or not profile.energy.values or profile.tempo is None:
        return True
    one_bar_sec = 240.0 / profile.tempo.bpm
    return (
        _relative_energy_mean(profile, time_sec, time_sec + one_bar_sec)
        >= _MIN_AUDIBLE_RELATIVE_ENERGY
    )


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(math.ceil(fraction * len(ordered))) - 1))
    return ordered[index]


def _relative_energy_at(profile: TrackProfile, time_sec: float) -> float:
    assert profile.energy is not None and profile.energy.values
    index = min(
        len(profile.energy.values) - 1,
        max(0, int(round(time_sec * profile.energy.sample_rate_hz))),
    )
    return profile.energy.values[index]


def _relative_energy_mean(profile: TrackProfile, start_sec: float, end_sec: float) -> float:
    assert profile.energy is not None and profile.energy.values
    rate = profile.energy.sample_rate_hz
    start = max(0, min(len(profile.energy.values) - 1, int(math.floor(start_sec * rate))))
    end = max(start + 1, min(len(profile.energy.values), int(math.ceil(end_sec * rate))))
    window = profile.energy.values[start:end]
    return sum(window) / len(window)


def _adaptive_cue_limit(total_phrase_cues: int) -> int:
    return max(4, min(16, math.ceil(2.0 * math.sqrt(max(1, total_phrase_cues)))))


def _phrase_score(
    source: TrackProfile,
    target: TrackProfile,
    from_cue: CuePoint,
    to_cue: CuePoint,
) -> float:
    assert source.beat_grid is not None and target.beat_grid is not None
    source_position = from_cue.time_sec / max(source.beat_grid.duration_sec, 1e-9)
    target_position = to_cue.time_sec / max(target.beat_grid.duration_sec, 1e-9)
    exit_position = 0.55 + 0.45 * source_position
    entry_position = 1.0 - 0.5 * target_position
    base = math.sqrt(from_cue.phrase_strength * to_cue.phrase_strength)
    return min(1.0, max(0.0, base * math.sqrt(exit_position * entry_position)))


def _timing_score(
    verification: CandidateVerification,
    from_cue: CuePoint,
    to_cue: CuePoint,
    technique: TransitionTechnique,
    *,
    timing_failed: bool,
) -> float:
    if verification is CandidateVerification.VERIFIED:
        return 1.0
    trust = {
        CandidateVerification.PARTIAL: 0.86,
        CandidateVerification.UNVERIFIED: 0.8,
        # A section-only failure must not imply that beat timing is bad.
        CandidateVerification.HAS_FAILURE_LABEL: 0.45 if timing_failed else 0.8,
    }[verification]
    evidence = trust * math.sqrt(from_cue.grid_confidence * to_cue.grid_confidence)
    forgiveness = {
        TransitionTechnique.PHRASE_SWAP: 0.0,
        TransitionTechnique.FILTER_BLEND: 0.30,
        TransitionTechnique.LONG_CROSSFADE: 0.50,
        TransitionTechnique.ECHO_OUT: 0.75,
    }[technique]
    return evidence + (1.0 - evidence) * forgiveness


def _structure_score(
    from_cue: CuePoint,
    to_cue: CuePoint,
    *,
    sections_trusted: bool,
) -> float | None:
    if not sections_trusted:
        return None
    values: list[float] = []
    if from_cue.section_label is not None:
        values.append(_EXIT_SECTION_SCORES[from_cue.section_label])
    if to_cue.section_label is not None:
        values.append(_ENTRY_SECTION_SCORES[to_cue.section_label])
    if not values:
        return None
    boundary_alignment = max(from_cue.section_alignment, to_cue.section_alignment, 0.5)
    return sum(values) / len(values) * boundary_alignment


def _energy_compatibility(
    source: TrackProfile,
    target: TrackProfile,
    from_cue: CuePoint,
    to_cue: CuePoint,
) -> float | None:
    left = _energy_at(source, from_cue.time_sec)
    right = _energy_at(target, to_cue.time_sec)
    if left is None or right is None:
        return None
    return max(0.0, 1.0 - abs(left - right))


def _energy_at(profile: TrackProfile, time_sec: float) -> float | None:
    if profile.energy is None or profile.energy.track_energy is None or not profile.energy.values:
        return None
    relative_mean = sum(profile.energy.values) / len(profile.energy.values)
    index = min(
        len(profile.energy.values) - 1,
        max(0, int(round(time_sec * profile.energy.sample_rate_hz))),
    )
    relative_delta = profile.energy.values[index] - relative_mean
    return min(1.0, max(0.0, profile.energy.track_energy + 0.35 * relative_delta))


def _verification_status(
    source: TrackProfile,
    target: TrackProfile,
    labels_by_run: dict[int, list[AnalysisLabelKind]],
) -> CandidateVerification:
    source_labels = _profile_labels(source, labels_by_run)
    target_labels = _profile_labels(target, labels_by_run)
    all_labels = source_labels + target_labels
    if any(label is not AnalysisLabelKind.CORRECT for label in all_labels):
        return CandidateVerification.HAS_FAILURE_LABEL
    source_ok = AnalysisLabelKind.CORRECT in source_labels
    target_ok = AnalysisLabelKind.CORRECT in target_labels
    if source_ok and target_ok:
        return CandidateVerification.VERIFIED
    if source_ok or target_ok or all_labels:
        return CandidateVerification.PARTIAL
    return CandidateVerification.UNVERIFIED


def _profile_labels(
    profile: TrackProfile,
    labels_by_run: dict[int, list[AnalysisLabelKind]],
) -> list[AnalysisLabelKind]:
    if profile.beat_grid is None:
        return []
    run_id = profile.beat_grid.provenance.analysis_run_id
    return labels_by_run.get(run_id, []) if run_id is not None else []


def _harmonic_score(source: TrackProfile, target: TrackProfile) -> float | None:
    if source.key is None or target.key is None:
        return None
    relation = _raw_harmonic_relation(source, target)
    if relation is None:
        return None
    if source.key.confidence is None or target.key.confidence is None:
        return 0.5
    confidence = math.sqrt(source.key.confidence * target.key.confidence)
    return 0.5 + (relation - 0.5) * confidence


def _raw_harmonic_relation(source: TrackProfile, target: TrackProfile) -> float | None:
    assert source.key is not None and target.key is not None
    left = _parse_camelot(source.key.camelot)
    right = _parse_camelot(target.key.camelot)
    if left is None or right is None:
        return None
    left_number, left_mode = left
    right_number, right_mode = right
    distance = min((left_number - right_number) % 12, (right_number - left_number) % 12)
    if left_number == right_number and left_mode == right_mode:
        return 1.0
    if left_number == right_number:
        return 0.95
    if left_mode == right_mode and distance == 1:
        return 0.9
    if left_mode == right_mode and distance == 2:
        return 0.55
    return 0.2


def _key_compatible(source: TrackProfile, target: TrackProfile) -> bool | None:
    if source.key is None or target.key is None:
        return None
    if source.key.confidence is None or target.key.confidence is None:
        return None
    confidence = math.sqrt(source.key.confidence * target.key.confidence)
    relation = _raw_harmonic_relation(source, target)
    if relation is None or confidence < 0.5:
        return None
    return relation >= 0.9


def _parse_camelot(value: str | None) -> tuple[int, str] | None:
    if not value or len(value) < 2:
        return None
    mode = value[-1].upper()
    number = value[:-1]
    if mode not in {"A", "B"} or not number.isdigit():
        return None
    parsed = int(number)
    return (parsed, mode) if 1 <= parsed <= 12 else None
