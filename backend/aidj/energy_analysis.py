"""Deterministic, local energy-envelope analysis.

Audio is decoded by ffmpeg to low-rate mono PCM over stdout.  No scratch file
is created, and this module has no store dependency: callers decide if and when
the returned :class:`EnergyBlock` is persisted in a profile.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import numpy as np

from aidj.store.models import EnergyBlock, FieldProvenance, Section

ANALYZER_VERSION = "0.2.0"
PROVENANCE_SOURCE = f"aidj.energy@{ANALYZER_VERSION}"

PCM_SAMPLE_RATE_HZ = 8_000
ENERGY_SAMPLE_RATE_HZ = 2.0
FFMPEG_TIMEOUT_SEC = 300.0

_DB_FLOOR = -80.0
_SMOOTHING_SAMPLES = 3
_MIN_ROBUST_RANGE_DB = 1.0
_MARKER_REFRACTORY_SEC = 8.0


class EnergyAnalysisError(RuntimeError):
    """Raised when local audio cannot be decoded into a usable envelope."""


def analyze_energy(
    path: Path | str,
    sections: list[Section] | None = None,
) -> EnergyBlock:
    """Return a smoothed, normalised energy curve for one local audio file.

    The curve is sampled at approximately 2 Hz.  Values describe relative
    energy within the track, not a library-wide absolute loudness scale.
    Integrated LUFS is measured separately on a best-effort basis; its failure
    never invalidates an otherwise usable energy curve.
    """
    source_path = Path(path).expanduser().resolve()
    if not source_path.is_file():
        raise EnergyAnalysisError(f"audio file not found: {source_path}")
    if shutil.which("ffmpeg") is None:
        raise EnergyAnalysisError(
            "ffmpeg is not on PATH; install it with `brew install ffmpeg` "
            "(macOS) or your package manager"
        )

    pcm = _decode_mono_pcm(source_path)
    if pcm.size == 0:
        raise EnergyAnalysisError(f"ffmpeg decoded no audio samples from {source_path}")

    rms = _windowed_rms(pcm)
    values = _normalise_energy(rms)
    sample_rate_hz = PCM_SAMPLE_RATE_HZ / _window_size()
    build_times, drop_times = _detect_markers(values, sample_rate_hz)
    integrated_lufs = _measure_integrated_lufs(source_path)
    features = _track_energy_features(pcm, rms, integrated_lufs)
    track_energy = sum(
        weight * features[name]
        for name, weight in {
            "density": 0.45,
            "compression": 0.25,
            "bass_density": 0.20,
            "motion": 0.10,
        }.items()
    )

    return EnergyBlock(
        sample_rate_hz=sample_rate_hz,
        values=[round(float(value), 6) for value in values],
        integrated_lufs=integrated_lufs,
        track_energy=round(track_energy, 6),
        energy_features=features,
        section_energy=_section_averages(values, sample_rate_hz, sections or []),
        drop_times_sec=drop_times,
        build_times_sec=build_times,
        provenance=FieldProvenance(source=PROVENANCE_SOURCE),
    )


def _track_energy_features(
    pcm: np.ndarray,
    rms: np.ndarray,
    integrated_lufs: float | None,
) -> dict[str, float]:
    """Derive bounded cross-track features after playback loudness compensation."""
    if pcm.size == 0 or rms.size == 0 or float(np.max(np.abs(pcm))) <= 1e-9:
        return {
            "density": 0.0,
            "compression": 0.0,
            "bass_density": 0.0,
            "motion": 0.0,
        }

    frame_db = 20.0 * np.log10(np.maximum(rms, 10.0 ** (_DB_FLOOR / 20.0)))
    gain_db = -14.0 - integrated_lufs if integrated_lufs is not None else 0.0
    compensated_db = np.clip(frame_db + gain_db, _DB_FLOOR, 0.0)
    density = float(np.mean(np.clip((compensated_db + 40.0) / 28.0, 0.0, 1.0)))

    global_rms = math.sqrt(float(np.mean(np.square(pcm))))
    robust_peak = float(np.percentile(np.abs(pcm), 99.9))
    crest_db = 20.0 * math.log10(max(robust_peak, 1e-9) / max(global_rms, 1e-9))
    compression = float(np.clip((18.0 - crest_db) / 12.0, 0.0, 1.0))

    smoothed_db = _moving_average(compensated_db, _SMOOTHING_SAMPLES)
    movement_db = float(np.mean(np.abs(np.diff(smoothed_db)))) if rms.size > 1 else 0.0
    motion = float(np.clip(movement_db / 3.0, 0.0, 1.0))

    return {
        "density": round(density, 6),
        "compression": round(compression, 6),
        "bass_density": round(_bass_density(pcm), 6),
        "motion": round(motion, 6),
    }


def _bass_density(pcm: np.ndarray) -> float:
    frame_size = 2_048
    padded = np.pad(pcm, (0, max(0, frame_size - pcm.size)))
    window = np.hanning(frame_size)
    frequencies = np.fft.rfftfreq(frame_size, d=1.0 / PCM_SAMPLE_RATE_HZ)
    bass = (frequencies >= 40.0) & (frequencies <= 200.0)
    audible = (frequencies >= 40.0) & (frequencies <= 3_500.0)
    bass_power = 0.0
    audible_power = 0.0
    for start in range(0, max(1, padded.size - frame_size + 1), frame_size):
        frame = padded[start : start + frame_size]
        if frame.size < frame_size:
            frame = np.pad(frame, (0, frame_size - frame.size))
        power = np.square(np.abs(np.fft.rfft(frame * window)))
        bass_power += float(np.sum(power[bass]))
        audible_power += float(np.sum(power[audible]))
    ratio = bass_power / audible_power if audible_power > 1e-12 else 0.0
    return float(np.clip((ratio - 0.08) / 0.52, 0.0, 1.0))


def _decode_mono_pcm(path: Path) -> np.ndarray:
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        str(PCM_SAMPLE_RATE_HZ),
        "-f",
        "f32le",
        "-acodec",
        "pcm_f32le",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=FFMPEG_TIMEOUT_SEC,
        )
    except FileNotFoundError as exc:  # PATH can change after the preflight check.
        raise EnergyAnalysisError("ffmpeg disappeared from PATH during analysis") from exc
    except subprocess.TimeoutExpired as exc:
        raise EnergyAnalysisError(
            f"ffmpeg decode timed out after {FFMPEG_TIMEOUT_SEC:.0f}s: {path}"
        ) from exc

    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()[:300]
        raise EnergyAnalysisError(f"ffmpeg decode failed for {path}: {detail or 'unknown error'}")
    if len(result.stdout) % np.dtype("<f4").itemsize:
        raise EnergyAnalysisError(f"ffmpeg returned malformed float32 PCM for {path}")

    pcm = np.frombuffer(result.stdout, dtype="<f4").astype(np.float64)
    if not np.all(np.isfinite(pcm)):
        raise EnergyAnalysisError(f"ffmpeg returned non-finite PCM samples for {path}")
    return pcm


def _window_size() -> int:
    return max(1, round(PCM_SAMPLE_RATE_HZ / ENERGY_SAMPLE_RATE_HZ))


def _windowed_rms(pcm: np.ndarray) -> np.ndarray:
    window_size = _window_size()
    count = math.ceil(pcm.size / window_size)
    rms = np.empty(count, dtype=np.float64)
    for index in range(count):
        window = pcm[index * window_size : (index + 1) * window_size]
        rms[index] = math.sqrt(float(np.mean(np.square(window))))
    return rms


def _normalise_energy(rms: np.ndarray) -> np.ndarray:
    db = 20.0 * np.log10(np.maximum(rms, 10.0 ** (_DB_FLOOR / 20.0)))
    smoothed = _moving_average(np.clip(db, _DB_FLOOR, 0.0), _SMOOTHING_SAMPLES)

    low, high = np.percentile(smoothed, [10.0, 95.0])
    if high - low >= _MIN_ROBUST_RANGE_DB:
        normalised = (smoothed - low) / (high - low)
    else:
        # A constant tone still has meaningful absolute energy.  Mapping the
        # clamped dBFS range avoids turning it into either an artificial peak or
        # silence merely because its within-track dynamic range is tiny.
        normalised = (smoothed - _DB_FLOOR) / abs(_DB_FLOOR)
    return np.clip(normalised, 0.0, 1.0)


def _moving_average(values: np.ndarray, width: int) -> np.ndarray:
    if values.size < 2 or width <= 1:
        return values.copy()
    width = min(width, int(values.size))
    if width % 2 == 0:
        width -= 1
    if width <= 1:
        return values.copy()
    radius = width // 2
    padded = np.pad(values, (radius, radius), mode="edge")
    kernel = np.full(width, 1.0 / width, dtype=np.float64)
    return np.convolve(padded, kernel, mode="valid")


def _section_averages(
    values: np.ndarray,
    sample_rate_hz: float,
    sections: list[Section],
) -> dict[str, float]:
    if values.size == 0 or not sections:
        return {}

    duration_sec = values.size / sample_rate_hz
    sample_times = (np.arange(values.size, dtype=np.float64) + 0.5) / sample_rate_hz
    by_label: dict[str, list[float]] = {}
    for section in sections:
        start = max(0.0, section.start_sec)
        end = min(duration_sec, section.end_sec)
        if end <= start:
            continue
        selected = values[(sample_times >= start) & (sample_times < end)]
        if selected.size == 0:
            midpoint = (start + end) / 2.0
            index = min(values.size - 1, max(0, int(midpoint * sample_rate_hz)))
            selected = values[index : index + 1]
        by_label.setdefault(section.label.value, []).extend(float(value) for value in selected)

    return {
        label: round(float(np.mean(label_values)), 6)
        for label, label_values in sorted(by_label.items())
    }


def _detect_markers(values: np.ndarray, sample_rate_hz: float) -> tuple[list[float], list[float]]:
    if values.size < 2:
        return [], []

    refractory = max(1, round(_MARKER_REFRACTORY_SEC * sample_rate_hz))
    drop_context = max(2, round(2.0 * sample_rate_hz))
    drop_times: list[float] = []
    last_drop = -refractory
    for index in range(1, values.size):
        # In DJ terminology a drop is the sharp arrival of high energy, not a
        # downward change in the envelope.  Compare two seconds on either side
        # so a single loud beat is not promoted to a structural marker.
        if index < drop_context or index + drop_context > values.size:
            continue
        before = values[index - drop_context : index]
        after = values[index : index + drop_context]
        if (
            index - last_drop >= refractory
            and values[index] >= 0.65
            and values[index] - values[index - 1] >= 0.2
            and float(np.mean(after)) >= 0.65
            and float(np.mean(after) - np.mean(before)) >= 0.35
        ):
            drop_times.append(round((index + 0.5) / sample_rate_hz, 3))
            last_drop = index

    build_window = max(3, round(3.0 * sample_rate_hz))
    build_times: list[float] = []
    last_build = -refractory
    for index in range(build_window, values.size):
        segment = values[index - build_window : index + 1]
        changes = np.diff(segment)
        rising_steps = int(np.count_nonzero(changes > 0.01))
        falling_steps = int(np.count_nonzero(changes < -0.03))
        if (
            index - last_build >= refractory
            and values[index] - values[index - build_window] >= 0.3
            and rising_steps >= math.ceil(build_window * 0.6)
            and falling_steps <= 1
        ):
            first_rise = int(np.flatnonzero(changes > 0.01)[0])
            start_index = index - build_window + first_rise + 1
            build_times.append(round((start_index + 0.5) / sample_rate_hz, 3))
            last_build = index

    return build_times, drop_times


def _measure_integrated_lufs(path: Path) -> float | None:
    """Best-effort EBU R128 measurement using ffmpeg's loudnorm scanner."""
    command = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-af",
        "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=FFMPEG_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None

    start = result.stderr.rfind("{")
    end = result.stderr.find("}", start)
    if start < 0 or end < 0:
        return None
    try:
        value = float(json.loads(result.stderr[start : end + 1])["input_i"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return round(value, 3) if math.isfinite(value) else None
