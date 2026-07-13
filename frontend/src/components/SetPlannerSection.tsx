import { useEffect, useRef, useState } from "react";
import type { EnergyArc, ProjectPlanState, Track } from "../api";

type Props = {
  tracks: Track[];
  state: ProjectPlanState | null;
  error: string | null;
  building: boolean;
  onBuild: (trackHashes: string[], energyArc: EnergyArc) => void;
};

const ARC_OPTIONS: { value: EnergyArc; label: string }[] = [
  { value: "journey", label: "Journey" },
  { value: "rise", label: "Rise" },
  { value: "steady", label: "Steady" },
];

export function SetPlannerSection({ tracks, state, error, building, onBuild }: Props) {
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [energyArc, setEnergyArc] = useState<EnergyArc>("journey");
  const selectionInitialised = useRef(false);

  useEffect(() => {
    setSelected((current) => {
      const available = new Set(tracks.map((track) => track.content_hash));
      const retained = new Set([...current].filter((hash) => available.has(hash)));
      if (!selectionInitialised.current && available.size > 0) {
        selectionInitialised.current = true;
        return available;
      }
      return retained;
    });
  }, [tracks]);

  const plan = state?.plan ?? null;
  const trackByHash = new Map(tracks.map((track) => [track.content_hash, track]));

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <select
            value={energyArc}
            onChange={(event) => setEnergyArc(event.target.value as EnergyArc)}
            aria-label="Energy arc"
            className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-100"
          >
            {ARC_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
          <span className="text-xs font-mono text-zinc-500">
            {selected.size}/{tracks.length} selected
          </span>
        </div>
        <button
          type="button"
          onClick={() => onBuild([...selected], energyArc)}
          disabled={building || selected.size === 0}
          className="rounded bg-emerald-700 px-3 py-1.5 text-xs hover:bg-emerald-600 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {building ? "planning..." : "build local set"}
        </button>
      </div>

      <div className="grid gap-1 sm:grid-cols-2 lg:grid-cols-3">
        {tracks.map((track) => (
          <label
            key={track.content_hash}
            className="flex min-w-0 items-center gap-2 border-b border-zinc-800/60 py-1 text-xs"
          >
            <input
              type="checkbox"
              checked={selected.has(track.content_hash)}
              onChange={(event) => {
                setSelected((current) => {
                  const next = new Set(current);
                  if (event.target.checked) next.add(track.content_hash);
                  else next.delete(track.content_hash);
                  return next;
                });
              }}
            />
            <span className="truncate" title={track.source_path}>
              {displayName(track.source_path)}
            </span>
          </label>
        ))}
      </div>

      {error && <p className="text-xs text-red-400">{error}</p>}
      {state && state.status !== "valid" && (
        <p className="text-xs text-amber-300">
          plan {state.status}{state.issues.length ? `: ${state.issues.join("; ")}` : ""}
        </p>
      )}

      {plan && (
        <div className="space-y-2">
          <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs font-mono text-zinc-400">
            <span>{plan.complete ? "complete" : "partial"}</span>
            <span>{plan.algorithm}</span>
            <span>score {plan.objective_score.toFixed(3)}</span>
            <span>{plan.energy_arc} arc</span>
          </div>
          <ol className="space-y-1">
            {plan.tracks.map((plannedTrack, index) => {
              const transition = plan.transitions[index];
              const sourceTrack = trackByHash.get(plannedTrack.track_hash);
              return (
                <li key={plannedTrack.track_hash} className="border-t border-zinc-800/60 pt-2">
                  <div className="flex flex-wrap items-baseline justify-between gap-2 text-sm">
                    <span>
                      <span className="mr-2 font-mono text-zinc-500">{index + 1}</span>
                      {sourceTrack ? displayName(sourceTrack.source_path) : plannedTrack.display_name}
                    </span>
                    <span className="font-mono text-xs text-zinc-500">
                      {plannedTrack.bpm.toFixed(1)} BPM
                      {plannedTrack.camelot ? ` / ${plannedTrack.camelot}` : ""}
                    </span>
                  </div>
                  {transition && (
                    <div className="ml-6 mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono text-zinc-400">
                      <span>{transition.technique}</span>
                      <span>
                        {formatSec(transition.from_cue_sec)} -&gt; {formatSec(transition.to_cue_sec)}
                      </span>
                      <span>score {transition.score.toFixed(3)}</span>
                      {transition.confidence != null && (
                        <span>confidence {transition.confidence.toFixed(3)}</span>
                      )}
                      {transition.uses_native_tempo && (
                        <span className="text-emerald-300">native tempo</span>
                      )}
                    </div>
                  )}
                </li>
              );
            })}
          </ol>
          {plan.warnings.map((warning) => (
            <p key={warning} className="text-xs text-amber-300">
              {warning}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}

function displayName(path: string): string {
  const filename = path.split(/[\\/]/).pop() ?? path;
  return filename.replace(/\.[^.]+$/, "");
}

function formatSec(value: number): string {
  const minutes = Math.floor(value / 60);
  const seconds = Math.round(value % 60)
    .toString()
    .padStart(2, "0");
  return `${minutes}:${seconds}`;
}
