"""Focused tests for the deterministic local energy analyzer."""

from __future__ import annotations

import math
import shutil
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from aidj import energy_analysis
from aidj.store.models import Section, SectionLabel

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None,
    reason="ffmpeg not on PATH",
)


def _write_envelope_wav(path: Path, *, duration_sec: float = 14.0) -> Path:
    sample_rate = 8_000
    count = int(duration_sec * sample_rate)
    times = np.arange(count, dtype=np.float64) / sample_rate

    amplitude = np.full(count, 0.04, dtype=np.float64)
    build = (times >= 3.0) & (times < 7.0)
    amplitude[build] = 0.04 + (times[build] - 3.0) * (0.66 / 4.0)
    amplitude[(times >= 7.0) & (times < 9.0)] = 0.70
    amplitude[(times >= 10.0)] = 0.90

    audio = amplitude * np.sin(2.0 * math.pi * 220.0 * times)
    samples = np.clip(audio * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(samples.tobytes())
    return path


def _write_silence_wav(path: Path, *, duration_sec: float = 2.0) -> Path:
    sample_rate = 8_000
    samples = np.zeros(int(duration_sec * sample_rate), dtype="<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(samples.tobytes())
    return path


@needs_ffmpeg
def test_analyze_energy_builds_normalised_curve_sections_and_markers(tmp_path: Path) -> None:
    path = _write_envelope_wav(tmp_path / "dynamic.wav")
    sections = [
        Section(start_sec=0.0, end_sec=3.0, label=SectionLabel.INTRO),
        Section(start_sec=3.0, end_sec=7.0, label=SectionLabel.BRIDGE),
        Section(start_sec=10.0, end_sec=14.0, label=SectionLabel.CHORUS),
    ]

    result = energy_analysis.analyze_energy(path, sections)

    assert result.sample_rate_hz == pytest.approx(2.0)
    assert 27 <= len(result.values) <= 29
    assert all(0.0 <= value <= 1.0 for value in result.values)
    assert max(result.values) > 0.9
    assert result.section_energy["intro"] < result.section_energy["bridge"]
    assert result.section_energy["bridge"] < result.section_energy["chorus"]
    assert any(1.5 <= marker <= 5.0 for marker in result.build_times_sec)
    assert any(9.0 <= marker <= 11.5 for marker in result.drop_times_sec)
    assert result.integrated_lufs is None or math.isfinite(result.integrated_lufs)
    assert result.track_energy is not None and 0.0 <= result.track_energy <= 1.0
    assert set(result.energy_features) == {
        "density",
        "compression",
        "bass_density",
        "motion",
    }
    assert result.provenance.source == "aidj.energy@0.2.0"
    assert result.provenance.analysis_run_id is None


@needs_ffmpeg
def test_analyze_energy_treats_silence_as_valid_zero_energy(tmp_path: Path) -> None:
    path = _write_silence_wav(tmp_path / "silence.wav")

    result = energy_analysis.analyze_energy(path)

    assert result.values == [0.0, 0.0, 0.0, 0.0]
    assert result.section_energy == {}
    assert result.build_times_sec == []
    assert result.drop_times_sec == []
    assert result.track_energy == 0.0
    assert all(value == 0.0 for value in result.energy_features.values())


def test_analyze_energy_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(energy_analysis.EnergyAnalysisError, match="audio file not found"):
        energy_analysis.analyze_energy(tmp_path / "missing.mp3")


def test_track_energy_compensates_for_mastering_level() -> None:
    times = np.arange(32_000, dtype=np.float64) / 8_000.0
    quiet = 0.1 * np.sin(2.0 * math.pi * 120.0 * times)
    loud = 0.5 * np.sin(2.0 * math.pi * 120.0 * times)

    quiet_features = energy_analysis._track_energy_features(
        quiet,
        energy_analysis._windowed_rms(quiet),
        -23.0,
    )
    loud_features = energy_analysis._track_energy_features(
        loud,
        energy_analysis._windowed_rms(loud),
        -9.02,
    )

    assert quiet_features == pytest.approx(loud_features, abs=0.01)


def test_analyze_energy_rejects_missing_ffmpeg(tmp_path: Path) -> None:
    path = tmp_path / "audio.wav"
    path.write_bytes(b"present")
    with (
        patch.object(energy_analysis.shutil, "which", return_value=None),
        pytest.raises(energy_analysis.EnergyAnalysisError, match="ffmpeg is not on PATH"),
    ):
        energy_analysis.analyze_energy(path)


@needs_ffmpeg
def test_analyze_energy_fails_closed_on_invalid_audio(tmp_path: Path) -> None:
    path = tmp_path / "invalid.mp3"
    path.write_bytes(b"not audio")

    with pytest.raises(energy_analysis.EnergyAnalysisError, match="ffmpeg decode failed"):
        energy_analysis.analyze_energy(path)
