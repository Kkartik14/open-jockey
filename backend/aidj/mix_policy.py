"""Shared musical timing policy for graph scoring and audio rendering."""

from __future__ import annotations

import math
from dataclasses import dataclass

ASSUMED_BEATS_PER_BAR = 4


@dataclass(frozen=True)
class TransitionTimingPolicy:
    """Wall-clock timing derived from a 4/4 musical shape and outgoing BPM."""

    preferred_transition_sec: float
    minimum_transition_sec: float
    source_lead_in_sec: float
    target_tail_sec: float


@dataclass(frozen=True)
class _MusicalShape:
    transition_beats: float
    minimum_beats: float
    source_lead_bars: float
    target_tail_bars: float


_SHAPES: dict[str, _MusicalShape] = {
    # A phrase swap gets out of the way quickly after the shared downbeat.
    "phrase_swap": _MusicalShape(2.0, 0.5, 2.0, 4.0),
    # Blends need enough time for the EQ hand-off to sound intentional.
    "filter_blend": _MusicalShape(16.0, 4.0, 4.0, 8.0),
    "long_crossfade": _MusicalShape(32.0, 8.0, 8.0, 8.0),
    # Echo-out is a native-tempo bridge, so overlap stays deliberately short.
    "echo_out": _MusicalShape(4.0, 1.0, 2.0, 8.0),
}


def transition_timing_policy(technique: str, bpm: float) -> TransitionTimingPolicy:
    """Return deterministic seconds while keeping every window beat-relative.

    Profiles do not currently carry a time signature. Popular-music mixing is
    therefore explicitly modelled as 4/4; once time signatures are analysed,
    this policy can accept that evidence without changing callers.
    """
    if technique not in _SHAPES:
        raise ValueError(f"unknown transition technique: {technique}")
    if not math.isfinite(bpm) or bpm <= 0:
        raise ValueError("bpm must be a finite positive number")

    shape = _SHAPES[technique]
    beat_sec = 60.0 / bpm
    bar_sec = beat_sec * ASSUMED_BEATS_PER_BAR
    return TransitionTimingPolicy(
        preferred_transition_sec=shape.transition_beats * beat_sec,
        minimum_transition_sec=shape.minimum_beats * beat_sec,
        source_lead_in_sec=shape.source_lead_bars * bar_sec,
        target_tail_sec=shape.target_tail_bars * bar_sec,
    )
