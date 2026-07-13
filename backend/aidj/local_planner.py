"""Deterministic, local-only set planning over persisted transition candidates.

The planner never invents cue points. It selects a concrete candidate and one
of that candidate's feasible techniques for every step in the route. Exact
dynamic programming is practical for small crates; larger requests use a
bounded, deterministic beam search over the same state representation.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from aidj.store import candidates, projects, track_profiles, tracks
from aidj.store._timestamps import utc_now_iso
from aidj.store.models import (
    CURRENT_GRAPH_VERSION,
    CURRENT_PLANNER_VERSION,
    CURRENT_PROFILE_VERSION,
    EnergyArc,
    LocalSetPlan,
    PlannedTrack,
    PlannedTransition,
    PlannerAlgorithm,
    Readiness,
    TechniqueAssessment,
    Track,
    TrackProfile,
    TransitionCandidate,
    TransitionTechnique,
)

EXACT_STATE_BUDGET = 50_000
_TRANSITION_WEIGHT = 0.88
_ENERGY_WEIGHT = 1.0 - _TRANSITION_WEIGHT
_SCORE_EPSILON = 1e-12

# A plain crossfade alters the signal least. The values are deliberately small:
# musical evidence remains dominant, while equal or near-equal choices prefer
# the less processed render path.
_TECHNIQUE_INVASIVENESS: dict[TransitionTechnique, float] = {
    TransitionTechnique.LONG_CROSSFADE: 0.0,
    TransitionTechnique.PHRASE_SWAP: 0.25,
    TransitionTechnique.FILTER_BLEND: 0.55,
    TransitionTechnique.ECHO_OUT: 0.85,
}


class PlannerError(RuntimeError):
    """The requested project cannot be planned from its current evidence."""


class NoCompleteRouteError(PlannerError):
    """Strict planning failed, with the best honest partial route attached."""

    def __init__(self, best_partial: LocalSetPlan) -> None:
        self.best_partial = best_partial
        self.unplanned_track_hashes = list(best_partial.unplanned_track_hashes)
        self.issues = list(best_partial.warnings)
        super().__init__(
            "no complete evidence-backed route covers all requested tracks; "
            f"planned {len(best_partial.ordered_track_hashes)}/"
            f"{len(best_partial.requested_track_hashes)}, unplanned: "
            + ", ".join(self.unplanned_track_hashes)
        )


@dataclass(frozen=True)
class _TrackEvidence:
    track: Track
    profile: TrackProfile
    energy: float | None


@dataclass(frozen=True)
class _Action:
    candidate: TransitionCandidate
    technique: TransitionTechnique
    score: float
    raw_score: float
    confidence: float
    tempo_match_ratio: float
    uses_native_tempo: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class _SearchState:
    mask: int
    ordered: tuple[str, ...]
    actions: tuple[_Action, ...]
    transition_score_sum: float
    energy_fit_sum: float

    @property
    def last_track(self) -> str:
        return self.ordered[-1]

    @property
    def last_action(self) -> _Action | None:
        return self.actions[-1] if self.actions else None


def build_local_plan(
    project_id: int,
    track_hashes: list[str] | None = None,
    energy_arc: EnergyArc = EnergyArc.JOURNEY,
    require_all: bool = True,
    min_play_bars: int = 16,
    beam_width: int = 256,
) -> LocalSetPlan:
    """Build the best deterministic route through the requested project graph.

    Requests whose estimated dynamic-programming state count fits
    :data:`EXACT_STATE_BUDGET` use exact search. Larger requests use deterministic
    beam search. In strict mode,
    failure to cover every requested track raises :class:`NoCompleteRouteError`
    and exposes the best partial plan instead of silently dropping favorites.
    """

    if projects.get(project_id) is None:
        raise PlannerError(f"project not found: {project_id}")
    if min_play_bars < 0:
        raise PlannerError("min_play_bars must be >= 0")
    if beam_width < 1:
        raise PlannerError("beam_width must be >= 1")
    try:
        selected_arc = EnergyArc(energy_arc)
    except ValueError as exc:
        raise PlannerError(f"unsupported energy arc: {energy_arc}") from exc

    requested = _requested_hashes(track_hashes)
    evidence, excluded_profiles = _load_evidence(requested)
    plannable = [track_hash for track_hash in requested if track_hash in evidence]
    all_candidates = candidates.list_all_for_project(project_id)
    fingerprint = graph_fingerprint(all_candidates)
    selected = set(plannable)
    graph_candidates = [
        candidate
        for candidate in _planning_candidates(all_candidates)
        if candidate.from_track in selected and candidate.to_track in selected
    ]
    outgoing = _group_actions(graph_candidates)

    exact_states = len(plannable) * (1 << max(0, len(plannable) - 1))
    algorithm = (
        PlannerAlgorithm.EXACT_DP
        if exact_states <= EXACT_STATE_BUDGET
        else PlannerAlgorithm.BEAM_SEARCH
    )
    if not plannable:
        best = _SearchState(
            mask=0,
            ordered=(),
            actions=(),
            transition_score_sum=0.0,
            energy_fit_sum=0.0,
        )
    elif algorithm is PlannerAlgorithm.EXACT_DP:
        best = _exact_search(
            plannable,
            evidence,
            outgoing,
            selected_arc,
            min_play_bars,
            len(requested),
        )
    else:
        best = _beam_search(
            plannable,
            evidence,
            outgoing,
            selected_arc,
            min_play_bars,
            beam_width,
            len(requested),
        )

    plan = _materialize_plan(
        project_id=project_id,
        requested=requested,
        evidence=evidence,
        state=best,
        algorithm=algorithm,
        energy_arc=selected_arc,
        min_play_bars=min_play_bars,
        graph_hash=fingerprint,
        beam_width=beam_width,
        excluded_profiles=excluded_profiles,
    )
    if require_all and not plan.complete:
        raise NoCompleteRouteError(plan)
    return plan


def graph_fingerprint(graph_candidates: list[TransitionCandidate]) -> str:
    """Return an order-independent fingerprint of every planning input edge."""

    payload = [
        {
            "id": candidate.id,
            "project_id": candidate.project_id,
            "from_track": candidate.from_track,
            "to_track": candidate.to_track,
            "from_cue_bar": candidate.from_cue_bar,
            "to_cue_bar": candidate.to_cue_bar,
            "scores": candidate.scores.model_dump(mode="json"),
            "allowed_techniques": sorted(
                technique.value for technique in candidate.allowed_techniques
            ),
        }
        for candidate in sorted(_planning_candidates(graph_candidates), key=_candidate_key)
    ]
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _requested_hashes(track_hashes: list[str] | None) -> list[str]:
    if track_hashes is None:
        requested = sorted(track.content_hash for track in tracks.list_all(limit=100_000))
    else:
        requested = list(track_hashes)
    if not requested:
        raise PlannerError("at least one track is required to build a set")
    if len(set(requested)) != len(requested):
        raise PlannerError("requested track hashes must be unique")
    return requested


def profile_planning_issue(track_hash: str) -> str | None:
    """Return why current canonical evidence cannot participate in planning."""
    if tracks.get(track_hash) is None:
        return "track_missing"
    profile = track_profiles.get(track_hash)
    if profile is None:
        return "profile_missing"
    if profile.profile_version < CURRENT_PROFILE_VERSION:
        return f"profile_version_{profile.profile_version}_requires_{CURRENT_PROFILE_VERSION}"
    if track_profiles.is_stale(track_hash):
        return "profile_stale"
    if profile.readiness is Readiness.BLOCKED:
        return "profile_blocked"
    if profile.tempo is None or profile.beat_grid is None:
        return "missing_tempo_or_beat_grid"
    return None


def _load_evidence(
    requested: list[str],
) -> tuple[dict[str, _TrackEvidence], dict[str, str]]:
    evidence: dict[str, _TrackEvidence] = {}
    excluded: dict[str, str] = {}
    problems: list[str] = []
    for track_hash in requested:
        issue = profile_planning_issue(track_hash)
        if issue is not None:
            if issue == "profile_stale" or issue.startswith("profile_version_"):
                excluded[track_hash] = issue
            else:
                problems.append(f"{track_hash}: {issue}")
            continue
        track = tracks.get(track_hash)
        profile = track_profiles.get(track_hash)
        assert track is not None and profile is not None
        evidence[track_hash] = _TrackEvidence(
            track=track,
            profile=profile,
            energy=_profile_energy(profile),
        )
    if problems:
        raise PlannerError("requested tracks are not plannable: " + "; ".join(problems))
    return evidence, excluded


def _profile_energy(profile: TrackProfile) -> float | None:
    if profile.energy is None:
        return None
    return profile.energy.track_energy


def _group_actions(graph_candidates: list[TransitionCandidate]) -> dict[str, list[_Action]]:
    outgoing: dict[str, list[_Action]] = {}
    for candidate in graph_candidates:
        action = _best_action(candidate)
        if action is not None:
            outgoing.setdefault(candidate.from_track, []).append(action)
    for actions in outgoing.values():
        actions.sort(key=_action_key)
    return outgoing


def _planning_candidates(
    graph_candidates: list[TransitionCandidate],
) -> list[TransitionCandidate]:
    """Keep only edges with the current graph contract and explicit actions."""
    return [
        candidate
        for candidate in graph_candidates
        if candidate.scores.graph_version == CURRENT_GRAPH_VERSION
        and any(
            assessment.technique in candidate.allowed_techniques
            for assessment in candidate.scores.assessments
        )
    ]


def _best_action(candidate: TransitionCandidate) -> _Action | None:
    if candidate.id is None or candidate.scores.graph_version != CURRENT_GRAPH_VERSION:
        return None
    assessment_by_technique = {
        assessment.technique: assessment for assessment in candidate.scores.assessments
    }
    actions: list[_Action] = []
    for technique in sorted(candidate.allowed_techniques, key=lambda item: item.value):
        assessment = assessment_by_technique.get(technique)
        if assessment is None or not assessment.feasible:
            continue
        action = _make_action(candidate, technique, assessment)
        if action is not None:
            actions.append(action)
    if not actions:
        return None
    return min(actions, key=_action_choice_key)


def _make_action(
    candidate: TransitionCandidate,
    technique: TransitionTechnique,
    assessment: TechniqueAssessment,
) -> _Action | None:
    raw_score = assessment.score
    confidence = assessment.confidence
    ratio = assessment.tempo_match_ratio
    uses_native_tempo = technique is TransitionTechnique.ECHO_OUT
    if uses_native_tempo:
        ratio = 1.0
    if not math.isfinite(ratio) or ratio <= 0.0:
        return None

    invasiveness = _TECHNIQUE_INVASIVENESS[technique]
    # Keep transition evidence dominant while resolving close calls toward a
    # render path that changes the original recording less.
    risk_adjusted = raw_score * (0.70 + 0.30 * confidence)
    score = 0.97 * risk_adjusted + 0.03 * (1.0 - invasiveness)
    reasons = list(candidate.scores.reasons)
    reasons.extend(assessment.reasons)
    reasons.extend(f"warning:{warning}" for warning in assessment.warnings)
    reasons.append(f"technique={technique.value}")
    reasons.append(f"candidate_score={raw_score:.3f}")
    reasons.append(f"evidence_confidence={confidence:.3f}")
    if uses_native_tempo:
        reasons.append("native_tempo_echo_fallback")
    return _Action(
        candidate=candidate,
        technique=technique,
        score=min(1.0, max(0.0, score)),
        raw_score=raw_score,
        confidence=confidence,
        tempo_match_ratio=ratio,
        uses_native_tempo=uses_native_tempo,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def _action_choice_key(action: _Action) -> tuple[float, int, float, str]:
    preferred = action.candidate.scores.preferred_technique
    return (
        -action.score,
        0 if action.technique is preferred else 1,
        _TECHNIQUE_INVASIVENESS[action.technique],
        action.technique.value,
    )


def _exact_search(
    requested: list[str],
    evidence: dict[str, _TrackEvidence],
    outgoing: dict[str, list[_Action]],
    energy_arc: EnergyArc,
    min_play_bars: int,
    arc_track_count: int,
) -> _SearchState:
    index = {track_hash: position for position, track_hash in enumerate(requested)}
    layer = _initial_states(requested, evidence, energy_arc, arc_track_count)
    best = _best_state(layer.values())
    for _depth in range(1, len(requested)):
        next_layer: dict[tuple[int, int], _SearchState] = {}
        for state in layer.values():
            for action in outgoing.get(state.last_track, []):
                target_index = index.get(action.candidate.to_track)
                if target_index is None or state.mask & (1 << target_index):
                    continue
                if not _chronology_allows(state.last_action, action, min_play_bars):
                    continue
                extended = _extend_state(
                    state,
                    action,
                    target_index,
                    evidence,
                    energy_arc,
                    arc_track_count,
                )
                key = (extended.mask, action.candidate.id or -1)
                current = next_layer.get(key)
                if current is None or _is_better_same_coverage(extended, current):
                    next_layer[key] = extended
        if not next_layer:
            break
        layer = next_layer
        layer_best = _best_state(layer.values())
        if _is_better(layer_best, best):
            best = layer_best
    return best


def _beam_search(
    requested: list[str],
    evidence: dict[str, _TrackEvidence],
    outgoing: dict[str, list[_Action]],
    energy_arc: EnergyArc,
    min_play_bars: int,
    beam_width: int,
    arc_track_count: int,
) -> _SearchState:
    index = {track_hash: position for position, track_hash in enumerate(requested)}
    # Starting-track choice is musically meaningful. Evaluate every possible
    # start once before applying the beam bound so an arbitrary hash ordering
    # cannot discard the only connected route before search even begins.
    layer = list(_initial_states(requested, evidence, energy_arc, arc_track_count).values())
    best = _best_state(layer)
    for _depth in range(1, len(requested)):
        deduped: dict[tuple[int, int], _SearchState] = {}
        for state in layer:
            for action in outgoing.get(state.last_track, []):
                target_index = index.get(action.candidate.to_track)
                if target_index is None or state.mask & (1 << target_index):
                    continue
                if not _chronology_allows(state.last_action, action, min_play_bars):
                    continue
                extended = _extend_state(
                    state,
                    action,
                    target_index,
                    evidence,
                    energy_arc,
                    arc_track_count,
                )
                key = (extended.mask, action.candidate.id or -1)
                current = deduped.get(key)
                if current is None or _is_better_same_coverage(extended, current):
                    deduped[key] = extended
        if not deduped:
            break
        layer = sorted(deduped.values(), key=_state_sort_key)[:beam_width]
        layer_best = _best_state(layer)
        if _is_better(layer_best, best):
            best = layer_best
    return best


def _initial_states(
    requested: list[str],
    evidence: dict[str, _TrackEvidence],
    energy_arc: EnergyArc,
    total: int,
) -> dict[tuple[int, int], _SearchState]:
    return {
        (1 << index, -(index + 1)): _SearchState(
            mask=1 << index,
            ordered=(track_hash,),
            actions=(),
            transition_score_sum=0.0,
            energy_fit_sum=_energy_fit(
                evidence[track_hash].energy, _arc_target(energy_arc, 0, total)
            ),
        )
        for index, track_hash in enumerate(requested)
    }


def _extend_state(
    state: _SearchState,
    action: _Action,
    target_index: int,
    evidence: dict[str, _TrackEvidence],
    energy_arc: EnergyArc,
    total_tracks: int,
) -> _SearchState:
    target = action.candidate.to_track
    position = len(state.ordered)
    target_energy = _arc_target(energy_arc, position, total_tracks)
    return _SearchState(
        mask=state.mask | (1 << target_index),
        ordered=(*state.ordered, target),
        actions=(*state.actions, action),
        transition_score_sum=state.transition_score_sum + action.score,
        energy_fit_sum=state.energy_fit_sum + _energy_fit(evidence[target].energy, target_energy),
    )


def _chronology_allows(
    previous: _Action | None,
    following: _Action,
    min_play_bars: int,
) -> bool:
    if previous is None:
        return True
    if previous.candidate.to_track != following.candidate.from_track:
        return False
    return previous.candidate.to_cue_bar + min_play_bars <= following.candidate.from_cue_bar


def _best_state(states: Iterable[_SearchState]) -> _SearchState:
    iterator = iter(states)
    try:
        best = next(iterator)
    except StopIteration as exc:  # pragma: no cover - at least one track is required
        raise PlannerError("planner search produced no states") from exc
    for state in iterator:
        if _is_better(state, best):
            best = state
    return best


def _is_better(left: _SearchState, right: _SearchState) -> bool:
    if len(left.ordered) != len(right.ordered):
        return len(left.ordered) > len(right.ordered)
    return _is_better_same_coverage(left, right)


def _is_better_same_coverage(left: _SearchState, right: _SearchState) -> bool:
    left_score = _objective_score(left)
    right_score = _objective_score(right)
    if abs(left_score - right_score) > _SCORE_EPSILON:
        return left_score > right_score
    return _state_signature(left) < _state_signature(right)


def _state_sort_key(state: _SearchState) -> tuple[float, tuple[object, ...]]:
    return (-_objective_score(state), _state_signature(state))


def _state_signature(state: _SearchState) -> tuple[object, ...]:
    return (
        state.ordered,
        tuple((action.candidate.id, action.technique.value) for action in state.actions),
    )


def _objective_score(state: _SearchState) -> float:
    if not state.ordered:
        return 0.0
    energy_mean = state.energy_fit_sum / len(state.ordered)
    if not state.actions:
        return min(1.0, max(0.0, energy_mean))
    transition_mean = state.transition_score_sum / len(state.actions)
    return min(
        1.0,
        max(0.0, _TRANSITION_WEIGHT * transition_mean + _ENERGY_WEIGHT * energy_mean),
    )


def _arc_target(energy_arc: EnergyArc, position: int, total: int) -> float:
    if total <= 1:
        return 0.55
    progress = position / (total - 1)
    if energy_arc is EnergyArc.RISE:
        return 0.25 + 0.70 * progress
    if energy_arc is EnergyArc.STEADY:
        return 0.55
    # A listener-oriented journey warms up, reaches its peak around 70% of the
    # set, then releases some intensity instead of ending abruptly at the peak.
    if progress <= 0.70:
        return 0.30 + 0.65 * (progress / 0.70)
    return 0.95 - 0.40 * ((progress - 0.70) / 0.30)


def _energy_fit(energy: float | None, target: float) -> float:
    if energy is None:
        return 0.5
    return 1.0 - abs(energy - target)


def _materialize_plan(
    *,
    project_id: int,
    requested: list[str],
    evidence: dict[str, _TrackEvidence],
    state: _SearchState,
    algorithm: PlannerAlgorithm,
    energy_arc: EnergyArc,
    min_play_bars: int,
    graph_hash: str,
    beam_width: int,
    excluded_profiles: dict[str, str],
) -> LocalSetPlan:
    ordered_set = set(state.ordered)
    unplanned = [track_hash for track_hash in requested if track_hash not in ordered_set]
    planned_tracks: list[PlannedTrack] = []
    missing_energy = 0
    for position, track_hash in enumerate(state.ordered):
        item = evidence[track_hash]
        assert item.profile.tempo is not None
        target = _arc_target(energy_arc, position, len(requested))
        reasons = [f"energy_target={target:.3f}"]
        if item.energy is None:
            missing_energy += 1
            reasons.append("energy_unavailable_neutral")
        else:
            reasons.append(f"energy_fit={_energy_fit(item.energy, target):.3f}")
        planned_tracks.append(
            PlannedTrack(
                position=position,
                track_hash=track_hash,
                display_name=_display_name(item.track),
                bpm=item.profile.tempo.bpm,
                camelot=item.profile.key.camelot if item.profile.key is not None else None,
                energy=item.energy,
                arc_target=target,
                reasons=reasons,
            )
        )

    planned_transitions = [
        PlannedTransition(
            position=position,
            candidate_id=_required_candidate_id(action.candidate),
            from_track=action.candidate.from_track,
            to_track=action.candidate.to_track,
            technique=action.technique,
            # Keep the graph's technique assessment visible. The planner's
            # small invasiveness cost is part of objective_score, not a rewrite
            # of the evidence score shown to users.
            score=round(action.raw_score, 6),
            confidence=round(action.confidence, 6),
            from_cue_bar=action.candidate.from_cue_bar,
            to_cue_bar=action.candidate.to_cue_bar,
            from_cue_sec=action.candidate.scores.from_cue_sec,
            to_cue_sec=action.candidate.scores.to_cue_sec,
            tempo_match_ratio=round(action.tempo_match_ratio, 6),
            uses_native_tempo=action.uses_native_tempo,
            reasons=list(action.reasons),
        )
        for position, action in enumerate(state.actions)
    ]

    warnings: list[str] = []
    if missing_energy:
        warnings.append(
            f"energy unavailable for {missing_energy} track(s); arc fit treated as neutral"
        )
    native_count = sum(action.uses_native_tempo for action in state.actions)
    if native_count:
        warnings.append(f"{native_count} transition(s) use native-tempo echo fallback")
    warnings.extend(f"{track_hash}: {reason}" for track_hash, reason in excluded_profiles.items())
    if unplanned:
        warnings.append(
            f"planned {len(state.ordered)}/{len(requested)} tracks; "
            "no usable evidence-backed route covers the remainder"
        )
    if algorithm is PlannerAlgorithm.BEAM_SEARCH:
        warnings.append(f"used deterministic approximate beam search (width={beam_width})")

    return LocalSetPlan(
        planner_version=CURRENT_PLANNER_VERSION,
        project_id=project_id,
        created_at=utc_now_iso(),
        graph_fingerprint=graph_hash,
        algorithm=algorithm,
        energy_arc=energy_arc,
        min_play_bars=min_play_bars,
        objective_score=round(_objective_score(state), 6),
        complete=not unplanned,
        requested_track_hashes=requested,
        ordered_track_hashes=list(state.ordered),
        unplanned_track_hashes=unplanned,
        tracks=planned_tracks,
        transitions=planned_transitions,
        warnings=warnings,
    )


def _display_name(track: Track) -> str:
    return Path(track.source_path).stem or track.content_hash[:12]


def _required_candidate_id(candidate: TransitionCandidate) -> int:
    if candidate.id is None:  # pragma: no cover - unpersisted candidates are filtered
        raise PlannerError("planner selected an unpersisted candidate")
    return candidate.id


def _candidate_key(candidate: TransitionCandidate) -> tuple[object, ...]:
    return (
        candidate.project_id,
        candidate.from_track,
        candidate.to_track,
        candidate.from_cue_bar,
        candidate.to_cue_bar,
        candidate.id if candidate.id is not None else -1,
    )


def _action_key(action: _Action) -> tuple[object, ...]:
    return (
        action.candidate.to_track,
        -action.score,
        action.candidate.from_cue_bar,
        action.candidate.to_cue_bar,
        action.candidate.id,
        action.technique.value,
    )
