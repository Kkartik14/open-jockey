import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectPlanState, Track } from "../api";
import { SetPlannerSection } from "./SetPlannerSection";

const tracks: Track[] = [
  {
    content_hash: "aaa",
    source_path: "/music/First Song.mp3",
    duration_sec: 180,
    sample_rate: 44100,
    channels: 2,
    format: "mp3",
    bitrate: 192000,
    file_size: 100,
    genre: null,
  },
  {
    content_hash: "bbb",
    source_path: "/music/Second Song.mp3",
    duration_sec: 200,
    sample_rate: 44100,
    channels: 2,
    format: "mp3",
    bitrate: 192000,
    file_size: 100,
    genre: null,
  },
];

const validPlan: ProjectPlanState = {
  project_id: 7,
  status: "valid",
  issues: [],
  plan: {
    plan_version: 1,
    planner_name: "local_heuristic",
    planner_version: "0.1.0",
    project_id: 7,
    created_at: "2026-07-13 00:00:00",
    graph_fingerprint: "abc",
    algorithm: "exact_dp",
    energy_arc: "journey",
    min_play_bars: 16,
    objective_score: 0.82,
    complete: true,
    requested_track_hashes: ["aaa", "bbb"],
    ordered_track_hashes: ["aaa", "bbb"],
    unplanned_track_hashes: [],
    warnings: ["1 transition(s) use native-tempo echo fallback"],
    tracks: [
      {
        position: 0,
        track_hash: "aaa",
        display_name: "First Song",
        bpm: 124,
        camelot: "8A",
        energy: 0.4,
        arc_target: 0.3,
        reasons: [],
      },
      {
        position: 1,
        track_hash: "bbb",
        display_name: "Second Song",
        bpm: 82,
        camelot: "2B",
        energy: 0.7,
        arc_target: 0.55,
        reasons: [],
      },
    ],
    transitions: [
      {
        position: 0,
        candidate_id: 9,
        from_track: "aaa",
        to_track: "bbb",
        technique: "echo_out",
        score: 0.71,
        from_cue_bar: 64,
        to_cue_bar: 0,
        from_cue_sec: 120,
        to_cue_sec: 0,
        tempo_match_ratio: 1,
        uses_native_tempo: true,
        reasons: ["native_tempo_echo_fallback"],
      },
    ],
  },
};

afterEach(cleanup);

describe("SetPlannerSection", () => {
  it("selects tracks that arrive after the initial empty library render", async () => {
    const props = {
      state: null,
      error: null,
      building: false,
      onBuild: vi.fn(),
    };
    const { rerender } = render(<SetPlannerSection tracks={[]} {...props} />);

    expect(screen.getByText("0/0 selected")).toBeInTheDocument();
    rerender(<SetPlannerSection tracks={tracks} {...props} />);

    await waitFor(() => expect(screen.getByText("2/2 selected")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "build local set" })).toBeEnabled();
  });

  it("selects the local library and submits the chosen energy arc", async () => {
    const onBuild = vi.fn();
    render(
      <SetPlannerSection
        tracks={tracks}
        state={null}
        error={null}
        building={false}
        onBuild={onBuild}
      />,
    );
    await waitFor(() => expect(screen.getByText("2/2 selected")).toBeInTheDocument());

    const user = userEvent.setup();
    await user.selectOptions(screen.getByRole("combobox", { name: "Energy arc" }), "rise");
    await user.click(screen.getByRole("button", { name: "build local set" }));

    expect(onBuild).toHaveBeenCalledWith(["aaa", "bbb"], "rise");
  });

  it("shows an explainable native-tempo plan timeline", () => {
    render(
      <SetPlannerSection
        tracks={tracks}
        state={validPlan}
        error={null}
        building={false}
        onBuild={vi.fn()}
      />,
    );

    expect(screen.getAllByText("First Song")).toHaveLength(2);
    expect(screen.getAllByText("Second Song")).toHaveLength(2);
    expect(screen.getByText("echo_out")).toBeInTheDocument();
    expect(screen.getByText("native tempo")).toBeInTheDocument();
    expect(screen.getByText("score 0.710")).toBeInTheDocument();
  });
});
