# open-jockey

> A personal, local-first AI DJ — *in active development*. Goal: point it at a folder of music, get back a continuous DJ-style mix, with audio never leaving your machine. **Today local analysis, energy-enriched profiles, Transition Candidate Graph v3, a deterministic set planner, and individual transition rendering exist. Full-set audio assembly does not.**

The design splits the work into four layers (see [How it works](#how-it-works)). When complete, open-jockey will do the analysis, planning, and rendering locally so a folder of songs becomes a continuous set without manual beatmatching, cue points, or transition planning. The diagram below describes the *design target*; the [Status](#status) and [Roadmap](#roadmap) sections describe what's actually built today.

## Why local-first

- **No streaming integration** (Spotify, Apple Music, AudioShake, Music AI, etc.). Your library stays where it is.
- **No cloud audio processing.** Beat detection, key detection, stem separation, time-stretching, EQ, and rendering all run on your machine.
- **No LLM is required.** The local planner orders tracks and selects concrete graph candidates using exact dynamic programming for small sets and deterministic beam search for larger sets. A future LLM may express high-level intent, but it must remain behind the same graph validator and never needs the audio.

## Status

**Phase 0 + Phase 1 done. Phase 2 partly done. Graph v3, the renderer, and the deterministic planner baseline have landed. Full-set assembly has not.**

What's actually built today:

- ✅ Phase 0 foundation — project store (SQLite + content-addressed cache), plugin runtime (uv-managed subprocess per plugin), FastAPI app, React/Vite frontend, full pytest suite.
- ✅ Phase 1 analyzer pipeline — `BeatGridAnalysis` + `KeyAnalysis` schemas, atomic `analysis_runs` lifecycle (claim-token, force, stale recovery), analyze API + dual beat-grid UI with click-track verification, 8 structured failure-mode labels with per-analyzer / per-genre rollup. Plugins: `allin1` (local — currently broken on `madmom` import; quarantined behind `allin1_remote`), `allin1_remote` (Modal GPU, cloud-audio-gated), `librosa` (local baseline), and `essentia` (locked and exercised on the five-song local bakeoff; key truth still needs listening). `madmom_msaf` is quarantined.
- 🚧 Phase 2 — Canonical Track Intelligence: `TrackProfile` provenance/readiness, deterministic profile builder, profile API, and a local ffmpeg/NumPy energy analyzer are implemented. **Still to do**: lazy demucs + vocal windows, batch profile build, profile-coverage UI, and label-driven analyzer selection. Analyzer and transition labels still require human listening.
- 🚧 Phase 3 — Transition Candidate Graph v3: all ordered track pairs are considered through 50 tracks, cue pairs are phrase/section aligned, outgoing peaks and dead-air entries are rejected when energy evidence exists, half/double-time resolution is playback-safe, and each technique has independent feasibility, score dimensions, and native-tempo fallback evidence. Larger libraries use a deterministic multidimensional sparse graph with explicit connectivity bridges. Graph evidence is not proof that its input beat grids are musically correct.
- 🚧 Phase 4 — Transition Renderer first pass: render artifact + label tables, render API, local ffmpeg execution for all four techniques (`phrase_swap`, `filter_blend`, `long_crossfade`, `echo_out`), beat-relative windows, native-tempo equal-power echo bridges, loudness/limiter and transition-continuity gates, versioned cache reuse, browser playback, cancellation, stale recovery, and deletion cleanup.
- 🚧 Phase 5 — Deterministic Local Set Planner v1: exact search while the estimated state space fits a 50,000-state budget (currently through 12 tracks), deterministic beam search above it, journey/rise/steady energy arcs, minimum-play chronology, strict full-coverage mode with partial-route diagnostics, persisted plans, API contracts, and a project-scoped Library planning UI.

What's NOT built and what the architecture diagram below describes as *design intent* only:

- ❌ Full-set audio assembly and timeline export
- ❌ Stem-aware vocal protection, plan editing, and partial full-set re-render
- ❌ Optional LLM intent adapter

The `stems` SQLite table still exists as an empty stub to reserve the schema; no code populates stems yet.

See [Roadmap](#roadmap) for the full table.

## How it works

**Current architecture (full-set assembly is still missing).** The **Transition Candidate Graph** is the hard contract between analysis, planning, and rendering. The planner can rank only concrete cue/technique actions that the graph has declared feasible:

```
                +------------------------------------+
                |  PROJECT STORE                     |
                |  SQLite + content-addressed cache  |
                |  jobs · model versions · projects  |
                +-----^---------^----------^---------+
                      |         |          |
+---------------------+--+   +--+----------+--+   +--+--------------+
|  ANALYZER              |-->| TRANSITION     |-->|  LOCAL PLANNER  |
|  - plugin per analyzer |   | CANDIDATE      |   |  - adapter      |
|  - own venv/subprocess |   | GRAPH          |   |  - picks among  |
|  - librosa, essentia   |   | nodes + edges  |   |    candidates   |
+------------------------+   +----------------+   +--------+--------+
                                                           |
                                                           v
                                                  +--------+--------+
                                                  |  RENDERER       |
                                                  |  automation     |
                                                  |  envelopes      |
                                                  +-----------------+
```

Neither the local planner nor a future LLM adapter can invent cue bars or pick incompatible transitions. The renderer compiles each chosen technique into deterministic gain, EQ, filter, delay, and tempo operations; no model sits in the audio path.

## Quickstart

### Prerequisites

- **Python 3.11–3.13** (uv installs it automatically on first run)
- **Node.js 20.19+ or 22.12+** recommended. Vite is pinned to v6 so older Node still works; upgrade Node to bump it to v7+.
- **[`uv`](https://docs.astral.sh/uv/)** for the Python project + per-plugin venvs.

### Install

```bash
cd backend  && uv sync     && cd ..
cd frontend && npm install && cd ..
```

### Run

In two terminals:

```bash
# terminal 1 — backend on http://127.0.0.1:8000
cd backend && uv run aidj serve --reload

# terminal 2 — frontend on http://127.0.0.1:5173 (proxies /api → :8000)
cd frontend && npm run dev
```

Open <http://127.0.0.1:5173>. The health badge goes green, discovered plugins show a `ping` button, and an ingest box accepts local file paths.

## Repo layout

```
open-jockey/
├── README.md                  # this file
├── .gitignore
├── backend/                   # Python backend  (see backend/README.md)
│   ├── pyproject.toml
│   ├── aidj/                  # the `aidj` Python package + CLI
│   └── tests/                 # pytest suite
├── frontend/                  # Vite + React + TS UI  (see frontend/README.md)
│   ├── package.json
│   └── src/
└── plugins/                   # one directory per plugin  (see plugins/README.md)
    └── echo/                  # trivial RPC smoke test
```

The Python package is named `aidj` — that's the import name and the CLI command. The repo is named `open-jockey`. They don't have to match.

Runtime data (SQLite DB, plugin logs, content-addressed cache) lives in `.aidj/` at the repo root and is gitignored. This workspace also keeps repo-local uv/Python tooling there. It is regenerable, but do not delete it casually: doing so loses the current DB, renders, caches, logs, and downloaded toolchain.

## Development

### Run the test suite

```bash
cd backend && uv run pytest -q
```

The backend suite is 300+ tests. It covers the store, migrations, API routes, plugin RPC, analyzer runs, labels, waveform peaks, energy/profile persistence, candidate graphs, local planning, and renderer artifacts.

### CLI

```bash
cd backend
uv run aidj info          # project root, store paths, registered plugins
uv run aidj serve         # FastAPI server
uv run aidj serve --reload --port 8000
```

### Layered docs

- [`backend/README.md`](backend/README.md) — Python project layout, repo functions, how to add a route or entity
- [`frontend/README.md`](frontend/README.md) — Vite/React stack, proxy setup, version pinning rationale
- [`plugins/README.md`](plugins/README.md) — manifest format, JSON-RPC contract, how to write a new analyzer

## Roadmap

| Phase | What | Status |
| --- | --- | --- |
| 0 | Project Store, plugin runtime, FastAPI app, frontend skeleton, test suite | done |
| 1 | Analyzer pipeline (schema/repo/API/plugin contract), `allin1` + `allin1_remote` + `librosa` + `essentia` plugins, dual beat-grid UI, click-track verification, structured failure-mode labels, per-analyzer + per-genre rollup | done (running the bake-off itself is user activity) |
| 2 | **Canonical Track Intelligence**: `TrackProfile` contract + persistence, deterministic profile builder, local energy analyzer, lazy demucs stem bake-off + vocal windows, batch profile build, profile-coverage UI, label-driven analyzer selection | in progress (energy landed; vocals/batch/label-aware selection remain) |
| 3 | Transition Candidate Graph: cue-point extraction, technique-aware edge generation, scoring, resource pruning | Graph v3 landed; human truth labels remain |
| 4 | Renderer with beat-relative automation, all transition techniques | first pass landed |
| 5 | Deterministic local planner with exact/beam search, persisted plan API, and UI | baseline landed |
| 6 | Full-set assembly, plan editing UI, partial re-render, optional LLM intent adapter | |
| 7 | Final-set mastering/export polish, project save/load polish, GPU acceleration | |
