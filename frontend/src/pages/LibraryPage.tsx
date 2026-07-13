/**
 * The home page: backend status, plugins list, ingest, tracks table, jobs.
 *
 * Track rows now link to /track/:hash, where the per-track view lives.
 */
import { useEffect, useReducer, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  api,
  type AnalysisLabelKind,
  type CandidateGraphBuildResult,
  type EnergyArc,
  type Health,
  type Job,
  type LabelRollup,
  type Plugin,
  type Project,
  type ProjectPlanState,
  type RenderArtifact,
  type RenderLabel,
  type RenderLabelKind,
  type RenderTechnique,
  type Track,
  type TransitionCandidate,
} from "../api";
import { RenderPanel } from "../components/RenderPanel";
import { SetPlannerSection } from "../components/SetPlannerSection";
import { TransitionGraphSection } from "../components/TransitionGraphSection";
import { Section, StatusPill } from "../components/ui";
import { fmtBytes } from "../lib/format";
import { LABEL_KINDS } from "../lib/labels";

export function LibraryPage() {
  const [state, dispatchLibrary] = useReducer(
    libraryReducer,
    INITIAL_LIBRARY_STATE,
  );
  const {
    health,
    healthErr,
    plugins,
    tracks,
    jobs,
    rollup,
    rollupErr,
    projects,
    selectedProjectId,
    projectDeleting,
    projectErr,
    graphResult,
    graphErr,
    graphBuilding,
    planState,
    planErr,
    planBuilding,
    renders,
    renderLabels,
    rendersErr,
    renderActionErr,
    renderingCandidateIds,
    pluginOutput,
    ingestPath,
  } = state;

  // mountedRef + seqRef mirror the pattern in TrackDetailPage: drop responses
  // from in-flight requests after unmount, and from older refresh cycles that
  // resolve after a newer one already ran. Without this, a refresh started
  // before unmount can land state on a dead component, or a slow first refresh
  // can clobber a fresher second one.
  const mountedRef = useRef(true);
  const refreshSeqRef = useRef(0);
  const selectedProjectIdRef = useRef(selectedProjectId);
  selectedProjectIdRef.current = selectedProjectId;

  async function refresh(signal?: AbortSignal) {
    const seq = ++refreshSeqRef.current;
    const selectedProjectIdAtStart = selectedProjectIdRef.current;
    const opts = signal ? { signal } : undefined;
    const [
      healthResult,
      pluginsResult,
      tracksResult,
      jobsResult,
      rollupResult,
      projectsResult,
    ] =
      // Single-user polling is acceptable here. Before any multi-user/shared
      // deployment, split these probes by cadence or add backoff.
      await Promise.allSettled([
        api.health(opts),
        api.listPlugins(opts),
        api.listTracks(opts),
        api.listJobs(opts),
        api.getLabelRollup(opts),
        api.listProjects(opts),
      ]);
    if (
      !mountedRef.current ||
      seq !== refreshSeqRef.current ||
      selectedProjectIdRef.current !== selectedProjectIdAtStart ||
      (signal?.aborted ?? false)
    ) {
      return;
    }
    const patch: Partial<LibraryState> = {};

    if (healthResult.status === "fulfilled") {
      patch.health = healthResult.value;
      patch.healthErr = null;
    } else {
      // Clear stale healthy state — if the latest probe failed, the UI must
      // not keep displaying the *previous* successful response as if it were
      // current. The error message takes the slot instead.
      patch.health = null;
      patch.healthErr = errorMessage(healthResult.reason);
    }

    if (pluginsResult.status === "fulfilled") {
      patch.plugins = pluginsResult.value;
    } else {
      console.error("listPlugins failed", pluginsResult.reason);
    }

    if (tracksResult.status === "fulfilled") {
      patch.tracks = tracksResult.value;
    } else {
      console.error("listTracks failed", tracksResult.reason);
    }

    if (jobsResult.status === "fulfilled") {
      patch.jobs = jobsResult.value;
    } else {
      console.error("listJobs failed", jobsResult.reason);
    }

    if (rollupResult.status === "fulfilled") {
      patch.rollup = rollupResult.value;
      patch.rollupErr = null;
    } else {
      patch.rollupErr = errorMessage(rollupResult.reason);
      console.error("getLabelRollup failed", rollupResult.reason);
    }

    let projectForRefresh: Project | null = null;
    if (projectsResult.status === "fulfilled") {
      patch.projects = projectsResult.value;
      projectForRefresh = selectProject(
        projectsResult.value,
        selectedProjectIdAtStart,
      );
      patch.selectedProjectId = projectForRefresh?.id ?? null;
    } else {
      console.error("listProjects failed", projectsResult.reason);
      projectForRefresh = selectProject(projects, selectedProjectIdAtStart);
    }

    const selectionChanged = projectForRefresh?.id !== selectedProjectIdAtStart;
    if (selectionChanged) {
      patch.graphResult = null;
      patch.graphErr = null;
      patch.planState = null;
      patch.planErr = null;
      patch.renders = [];
      patch.renderLabels = {};
      patch.rendersErr = null;
      patch.renderActionErr = null;
      patch.renderingCandidateIds = new Set();
    }

    if (projectForRefresh) {
      try {
        const renderRows = await api.listRenders(projectForRefresh.id, opts);
        const labels = await labelsForRenders(renderRows, opts);
        patch.renders = renderRows;
        patch.renderLabels = labels;
        patch.rendersErr = null;
      } catch (e) {
        patch.rendersErr = errorMessage(e);
        console.error("listRenders failed", e);
      }
      try {
        patch.planState = await api.getProjectPlan(projectForRefresh.id, opts);
        patch.planErr = null;
      } catch (e) {
        patch.planErr = errorMessage(e);
        console.error("getProjectPlan failed", e);
      }
    } else {
      patch.renders = [];
      patch.renderLabels = {};
      patch.rendersErr = null;
      patch.planState = null;
      patch.planErr = null;
    }
    if (
      !mountedRef.current ||
      seq !== refreshSeqRef.current ||
      selectedProjectIdRef.current !== selectedProjectIdAtStart ||
      (signal?.aborted ?? false)
    ) {
      return;
    }
    selectedProjectIdRef.current = projectForRefresh?.id ?? null;
    dispatchLibrary(patch);
  }

  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;

  useEffect(() => {
    mountedRef.current = true;
    const controller = new AbortController();
    refreshRef.current(controller.signal);
    const t = setInterval(() => refreshRef.current(controller.signal), 5000);
    return () => {
      mountedRef.current = false;
      controller.abort();
      clearInterval(t);
    };
  }, []);

  async function pingPlugin(name: string) {
    // ``ping`` is reserved by the SDK and supported by every plugin — safe to
    // call on any name without knowing what methods the plugin implements.
    try {
      const out = await api.callPlugin(name, "ping");
      dispatchLibrary({ pluginOutput: `${name}: ${JSON.stringify(out.result)}` });
    } catch (e) {
      dispatchLibrary({ pluginOutput: `${name}: error: ${errorMessage(e)}` });
    }
  }

  async function ingest() {
    if (!ingestPath.trim()) return;
    try {
      await api.ingestTrack(ingestPath.trim());
      dispatchLibrary({ ingestPath: "" });
      await refresh();
    } catch (e) {
      alert((e as Error).message);
    }
  }

  function chooseProject(projectId: number) {
    if (
      projectDeleting ||
      projectId === selectedProjectIdRef.current ||
      !projects.some((project) => project.id === projectId)
    ) {
      return;
    }
    selectedProjectIdRef.current = projectId;
    refreshSeqRef.current += 1;
    dispatchLibrary({
      selectedProjectId: projectId,
      projectErr: null,
      graphResult: null,
      graphErr: null,
      planState: null,
      planErr: null,
      renders: [],
      renderLabels: {},
      rendersErr: null,
      renderActionErr: null,
      renderingCandidateIds: new Set(),
    });
    void refresh();
  }

  async function deleteSelectedProject() {
    if (!selectedProject || projectDeleting) return;
    const projectId = selectedProject.id;
    if (!window.confirm(`Delete project #${projectId} ${selectedProject.name}?`)) {
      return;
    }
    dispatchLibrary({ projectDeleting: true, projectErr: null });
    try {
      await api.deleteProject(projectId);
      const remainingProjects = projects.filter((project) => project.id !== projectId);
      const fallbackProject = remainingProjects[0] ?? null;
      selectedProjectIdRef.current = fallbackProject?.id ?? null;
      refreshSeqRef.current += 1;
      dispatchLibrary({
        projects: remainingProjects,
        selectedProjectId: fallbackProject?.id ?? null,
        projectDeleting: false,
        graphResult: null,
        graphErr: null,
        planState: null,
        planErr: null,
        renders: [],
        renderLabels: {},
        rendersErr: null,
        renderActionErr: null,
        renderingCandidateIds: new Set(),
      });
      if (fallbackProject) {
        await refresh();
      }
    } catch (e) {
      dispatchLibrary({
        projectDeleting: false,
        projectErr:
          selectedProjectIdRef.current === projectId ? errorMessage(e) : null,
      });
    }
  }

  async function buildGraph() {
    const selectedProjectIdAtStart = selectedProjectIdRef.current;
    dispatchLibrary({ graphBuilding: true, graphErr: null });
    try {
      const project =
        selectedProject ??
        (await api.createProject({
          name: `Truth test graph ${new Date().toLocaleString()}`,
          intent: "Phase 3 mechanical transition candidate graph",
        }));
      const result = await api.buildCandidateGraph(project.id, {
        force: true,
        max_candidates_per_pair: 3,
      });
      if (selectedProjectIdRef.current !== selectedProjectIdAtStart) return;
      const renderRows = await api.listRenders(project.id);
      const projectPlan = await api.getProjectPlan(project.id);
      const labels = await labelsForRenders(renderRows);
      if (selectedProjectIdRef.current !== selectedProjectIdAtStart) return;
      selectedProjectIdRef.current = project.id;
      dispatchLibrary({
        graphResult: result,
        selectedProjectId: project.id,
        planState: projectPlan,
        renders: renderRows,
        renderLabels: labels,
        projects: upsertProject(projects, result.project),
      });
    } catch (e) {
      if (selectedProjectIdRef.current === selectedProjectIdAtStart) {
        dispatchLibrary({ graphErr: errorMessage(e) });
      }
    } finally {
      dispatchLibrary({ graphBuilding: false });
    }
  }

  const selectedProject =
    projects.find((project) => project.id === selectedProjectId) ??
    (graphResult?.project.id === selectedProjectId ? graphResult.project : null);
  const selectedGraphResult =
    graphResult?.project.id === selectedProjectId ? graphResult : null;
  const selectedPlanState =
    planState?.project_id === selectedProjectId ? planState : null;
  const selectedRenders =
    selectedProjectId === null
      ? []
      : renders.filter((render) => render.project_id === selectedProjectId);

  async function buildLocalSet(trackHashes: string[], energyArc: EnergyArc) {
    const selectedProjectIdAtStart = selectedProjectIdRef.current;
    dispatchLibrary({ planBuilding: true, planErr: null, graphErr: null });
    try {
      const project =
        selectedProject ??
        (await api.createProject({
          name: `Local listener set ${new Date().toLocaleString()}`,
          intent: "Deterministic local set planner",
        }));
      const graph = await api.buildCandidateGraph(project.id, {
        track_hashes: trackHashes,
        force: true,
        max_candidates_per_pair: 3,
      });
      if (selectedProjectIdRef.current !== selectedProjectIdAtStart) return;
      const planned = await api.buildProjectPlan(project.id, {
        track_hashes: trackHashes,
        energy_arc: energyArc,
        require_all: true,
        min_play_bars: 16,
      });
      if (selectedProjectIdRef.current !== selectedProjectIdAtStart) return;
      selectedProjectIdRef.current = project.id;
      dispatchLibrary({
        graphResult: graph,
        selectedProjectId: project.id,
        planState: planned,
        projects: upsertProject(projects, graph.project),
      });
    } catch (e) {
      if (selectedProjectIdRef.current === selectedProjectIdAtStart) {
        dispatchLibrary({ planErr: errorMessage(e) });
      }
    } finally {
      dispatchLibrary({ planBuilding: false });
    }
  }

  async function refreshRenders() {
    if (!selectedProject) return;
    const projectId = selectedProject.id;
    try {
      const renderRows = await api.listRenders(projectId);
      const labels = await labelsForRenders(renderRows);
      if (selectedProjectIdRef.current !== projectId) return;
      dispatchLibrary({
        renders: renderRows,
        renderLabels: labels,
        rendersErr: null,
      });
    } catch (e) {
      if (selectedProjectIdRef.current === projectId) {
        dispatchLibrary({ rendersErr: errorMessage(e) });
      }
    }
  }

  async function renderGraphCandidate(
    candidate: TransitionCandidate,
    technique: RenderTechnique,
  ) {
    if (
      !selectedProject ||
      candidate.id === null ||
      candidate.project_id !== selectedProject.id
    ) {
      return;
    }
    const projectId = selectedProject.id;
    dispatchLibrary({
      renderActionErr: null,
      renderingCandidateIds: new Set([...renderingCandidateIds, candidate.id]),
    });
    try {
      const artifact = await api.renderCandidate(projectId, candidate.id, {
        technique,
        force: false,
      });
      const labels = await api.listRenderLabels(artifact.id);
      if (selectedProjectIdRef.current !== projectId) return;
      dispatchLibrary({
        renders: upsertRender(renders, artifact),
        renderLabels: { ...renderLabels, [artifact.id]: labels },
      });
    } catch (e) {
      if (selectedProjectIdRef.current === projectId) {
        dispatchLibrary({ renderActionErr: errorMessage(e) });
      }
    } finally {
      if (selectedProjectIdRef.current === projectId) {
        const next = new Set(renderingCandidateIds);
        next.delete(candidate.id);
        dispatchLibrary({ renderingCandidateIds: next });
      }
    }
  }

  async function cancelRenderArtifact(render: RenderArtifact) {
    if (render.project_id !== selectedProjectIdRef.current) return;
    try {
      const cancelled = await api.cancelRender(render.id);
      if (render.project_id !== selectedProjectIdRef.current) return;
      dispatchLibrary({
        renders: upsertRender(renders, cancelled),
        renderActionErr: null,
      });
    } catch (e) {
      if (render.project_id === selectedProjectIdRef.current) {
        dispatchLibrary({ renderActionErr: errorMessage(e) });
      }
    }
  }

  async function deleteRenderArtifact(render: RenderArtifact) {
    if (render.project_id !== selectedProjectIdRef.current) return;
    try {
      await api.deleteRender(render.id);
      if (render.project_id !== selectedProjectIdRef.current) return;
      const nextLabels = { ...renderLabels };
      delete nextLabels[render.id];
      dispatchLibrary({
        renders: renders.filter((item) => item.id !== render.id),
        renderLabels: nextLabels,
        renderActionErr: null,
      });
    } catch (e) {
      if (render.project_id === selectedProjectIdRef.current) {
        dispatchLibrary({ renderActionErr: errorMessage(e) });
      }
    }
  }

  async function addRenderLabel(render: RenderArtifact, kind: RenderLabelKind) {
    if (render.project_id !== selectedProjectIdRef.current) return;
    try {
      const label = await api.addRenderLabel(render.id, kind);
      if (render.project_id !== selectedProjectIdRef.current) return;
      dispatchLibrary({
        renderLabels: {
          ...renderLabels,
          [render.id]: [...(renderLabels[render.id] ?? []), label],
        },
        renderActionErr: null,
      });
    } catch (e) {
      if (render.project_id === selectedProjectIdRef.current) {
        dispatchLibrary({ renderActionErr: errorMessage(e) });
      }
    }
  }

  async function deleteRenderLabel(render: RenderArtifact, label: RenderLabel) {
    if (render.project_id !== selectedProjectIdRef.current) return;
    try {
      await api.deleteRenderLabel(render.id, label.id);
      if (render.project_id !== selectedProjectIdRef.current) return;
      dispatchLibrary({
        renderLabels: {
          ...renderLabels,
          [render.id]: (renderLabels[render.id] ?? []).filter((item) => item.id !== label.id),
        },
        renderActionErr: null,
      });
    } catch (e) {
      if (render.project_id === selectedProjectIdRef.current) {
        dispatchLibrary({ renderActionErr: errorMessage(e) });
      }
    }
  }

  return (
    <div className="space-y-8">
      <Section title="Backend">
        {health ? (
          <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1 text-sm font-mono">
            <dt className="text-zinc-500">version</dt>
            <dd>{health.version}</dd>
            <dt className="text-zinc-500">schema</dt>
            <dd>v{health.schema_version}</dd>
            <dt className="text-zinc-500">project root</dt>
            <dd className="break-all">{health.project_root}</dd>
            <dt className="text-zinc-500">store root</dt>
            <dd className="break-all">{health.store_root}</dd>
          </dl>
        ) : (
          <p className="text-sm text-zinc-500">{healthErr ?? "loading…"}</p>
        )}
      </Section>

      <Section title="Plugins">
        {plugins.length === 0 && <p className="text-sm text-zinc-500">none discovered</p>}
        <ul className="space-y-2">
          {plugins.map((p) => (
            <li
              key={p.name}
              className="flex items-center justify-between gap-4 rounded-md border border-zinc-800 bg-zinc-900/50 px-3 py-2"
            >
              <div>
                <div className="flex items-center gap-2 font-mono text-sm">
                  {p.name}
                  <span className="text-zinc-500"> @ {p.version}</span>
                  {p.cloud_audio && (
                    <span
                      className="rounded bg-amber-900/40 px-1.5 py-0.5 text-[10px] text-amber-300"
                      title="Uploads audio off-machine. Set AIDJ_ALLOW_CLOUD_AUDIO=1 in the backend env to enable."
                    >
                      cloud
                    </span>
                  )}
                  {p.concurrency_safe && (
                    <span
                      className="rounded bg-emerald-900/40 px-1.5 py-0.5 text-[10px] text-emerald-300"
                      title="Multiple analyses can run in parallel against this plugin."
                    >
                      parallel-safe
                    </span>
                  )}
                </div>
                <div className="text-xs text-zinc-500">
                  {p.description || "—"}
                  <span className="ml-2 text-zinc-600">timeout {p.default_timeout_sec}s</span>
                </div>
              </div>
              <button
                type="button"
                onClick={() => pingPlugin(p.name)}
                className="rounded bg-zinc-700 px-3 py-1 text-xs hover:bg-zinc-600"
                title="Calls plugin.ping — every plugin supports this via the SDK"
              >
                ping
              </button>
            </li>
          ))}
        </ul>
        {pluginOutput && (
          <pre className="mt-3 overflow-x-auto rounded bg-black/50 p-3 text-xs text-zinc-300">
            {pluginOutput}
          </pre>
        )}
      </Section>

      <Section title="Tracks">
        <div className="flex gap-2">
          <input
            value={ingestPath}
            onChange={(e) => dispatchLibrary({ ingestPath: e.target.value })}
            onKeyDown={(e) => e.key === "Enter" && ingest()}
            placeholder="absolute path to an audio file (or any file for now)"
            aria-label="Path to local audio file to ingest"
            className="flex-1 rounded border border-zinc-800 bg-zinc-900 px-3 py-2 text-sm font-mono placeholder-zinc-600 focus:border-zinc-600 focus:outline-none"
          />
          <button
            type="button"
            onClick={ingest}
            className="rounded bg-blue-600 px-4 py-2 text-sm hover:bg-blue-500"
          >
            ingest
          </button>
        </div>
        {tracks.length === 0 ? (
          <p className="mt-3 text-sm text-zinc-500">none</p>
        ) : (
          <table className="mt-3 w-full text-xs font-mono">
            <thead className="text-left text-zinc-500">
              <tr>
                <th className="py-1 pr-3">hash</th>
                <th className="py-1 pr-3">format</th>
                <th className="py-1 pr-3">size</th>
                <th className="py-1">path</th>
              </tr>
            </thead>
            <tbody>
              {tracks.map((t) => (
                <tr key={t.content_hash} className="border-t border-zinc-800/50">
                  <td className="py-1 pr-3" title={t.content_hash}>
                    <Link
                      to={`/track/${t.content_hash}`}
                      className="text-purple-300 hover:text-purple-200"
                    >
                      {t.content_hash.slice(0, 12)}
                    </Link>
                  </td>
                  <td className="py-1 pr-3">{t.format ?? "—"}</td>
                  <td className="py-1 pr-3">{fmtBytes(t.file_size)}</td>
                  <td className="py-1 break-all text-zinc-400">{t.source_path}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Section>

      <Section title="Bake-off rollup">
        <RollupSection rollup={rollup} error={rollupErr} />
      </Section>

      <Section title="Project">
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Active project"
            value={selectedProjectId ?? ""}
            onChange={(event) => chooseProject(Number(event.target.value))}
            disabled={projects.length === 0 || projectDeleting}
            className="min-w-0 max-w-full rounded border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs font-mono text-zinc-100 disabled:cursor-not-allowed disabled:opacity-50 sm:w-80"
          >
            {projects.length === 0 && <option value="">no projects</option>}
            {projects.map((project) => (
              <option key={project.id} value={project.id}>
                {project.id} | {project.name}
              </option>
            ))}
          </select>
          <button
            type="button"
            aria-label="Delete selected project"
            title="Delete selected project"
            onClick={() => void deleteSelectedProject()}
            disabled={!selectedProject || projectDeleting}
            className="rounded border border-red-900/80 bg-red-950/50 px-2.5 py-1.5 text-xs text-red-200 hover:bg-red-900/60 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {projectDeleting ? "deleting…" : "delete"}
          </button>
        </div>
        {projectErr && <p className="mt-2 text-xs text-red-400">{projectErr}</p>}
      </Section>

      <Section title="Transition graph">
        <TransitionGraphSection
          project={selectedProject}
          result={selectedGraphResult}
          error={graphErr}
          building={graphBuilding}
          renderingCandidateIds={renderingCandidateIds}
          onBuild={() => void buildGraph()}
          onRender={(candidate, technique) => void renderGraphCandidate(candidate, technique)}
        />
      </Section>

      <Section title="Local set">
        <SetPlannerSection
          tracks={tracks}
          state={selectedPlanState}
          error={planErr}
          building={planBuilding}
          onBuild={(trackHashes, energyArc) => void buildLocalSet(trackHashes, energyArc)}
        />
      </Section>

      <Section title="Renders">
        <RenderPanel
          renders={selectedRenders}
          labelsByRender={renderLabels}
          error={rendersErr}
          actionError={renderActionErr}
          onRefresh={() => void refreshRenders()}
          onCancel={(render) => void cancelRenderArtifact(render)}
          onDelete={(render) => void deleteRenderArtifact(render)}
          onAddLabel={(render, kind) => void addRenderLabel(render, kind)}
          onDeleteLabel={(render, label) => void deleteRenderLabel(render, label)}
        />
      </Section>

      <Section title="Jobs">
        {jobs.length === 0 ? (
          <p className="text-sm text-zinc-500">none</p>
        ) : (
          <table className="w-full text-xs font-mono">
            <thead className="text-left text-zinc-500">
              <tr>
                <th className="py-1 pr-3">id</th>
                <th className="py-1 pr-3">kind</th>
                <th className="py-1 pr-3">status</th>
                <th className="py-1">retries</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((j) => (
                <tr key={j.id} className="border-t border-zinc-800/50">
                  <td className="py-1 pr-3">{j.id}</td>
                  <td className="py-1 pr-3">{j.kind}</td>
                  <td className="py-1 pr-3">
                    <StatusPill status={j.status} />
                  </td>
                  <td className="py-1">
                    {j.retries}/{j.max_retries}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Section>
    </div>
  );
}

type LibraryState = {
  health: Health | null;
  healthErr: string | null;
  plugins: Plugin[];
  tracks: Track[];
  jobs: Job[];
  rollup: LabelRollup | null;
  rollupErr: string | null;
  projects: Project[];
  selectedProjectId: number | null;
  projectDeleting: boolean;
  projectErr: string | null;
  graphResult: CandidateGraphBuildResult | null;
  graphErr: string | null;
  graphBuilding: boolean;
  planState: ProjectPlanState | null;
  planErr: string | null;
  planBuilding: boolean;
  renders: RenderArtifact[];
  renderLabels: Record<number, RenderLabel[]>;
  rendersErr: string | null;
  renderActionErr: string | null;
  renderingCandidateIds: Set<number>;
  pluginOutput: string;
  ingestPath: string;
};

const INITIAL_LIBRARY_STATE: LibraryState = {
  health: null,
  healthErr: null,
  plugins: [],
  tracks: [],
  jobs: [],
  rollup: null,
  rollupErr: null,
  projects: [],
  selectedProjectId: null,
  projectDeleting: false,
  projectErr: null,
  graphResult: null,
  graphErr: null,
  graphBuilding: false,
  planState: null,
  planErr: null,
  planBuilding: false,
  renders: [],
  renderLabels: {},
  rendersErr: null,
  renderActionErr: null,
  renderingCandidateIds: new Set(),
  pluginOutput: "",
  ingestPath: "",
};

function libraryReducer(
  state: LibraryState,
  patch: Partial<LibraryState>,
): LibraryState {
  return { ...state, ...patch };
}

function selectProject(
  projects: Project[],
  selectedProjectId: number | null,
): Project | null {
  return (
    projects.find((project) => project.id === selectedProjectId) ??
    projects[0] ??
    null
  );
}

function upsertProject(projects: Project[], project: Project): Project[] {
  const existing = projects.findIndex((item) => item.id === project.id);
  if (existing === -1) return [project, ...projects];
  const next = [...projects];
  next[existing] = project;
  return next;
}

// ---------------------------------------------------------------------------
// Bake-off rollup — analyzer × label-kind matrix, optional per-genre breakdown
// ---------------------------------------------------------------------------

function errorMessage(value: unknown): string {
  return value instanceof Error ? value.message : String(value);
}

async function labelsForRenders(
  renders: RenderArtifact[],
  opts?: { signal?: AbortSignal },
): Promise<Record<number, RenderLabel[]>> {
  const entries = await Promise.all(
    renders.map(async (render) => [render.id, await api.listRenderLabels(render.id, opts)] as const),
  );
  return Object.fromEntries(entries);
}

function upsertRender(renders: RenderArtifact[], render: RenderArtifact): RenderArtifact[] {
  const existing = renders.findIndex((item) => item.id === render.id);
  if (existing === -1) {
    return [render, ...renders];
  }
  const next = [...renders];
  next[existing] = render;
  return next;
}

function RollupSection({
  rollup,
  error,
}: {
  rollup: LabelRollup | null;
  error: string | null;
}) {
  const [byGenre, setByGenre] = useState(false);

  if (!rollup) {
    return (
      <p className="text-sm text-zinc-500">
        {error ? `rollup unavailable: ${error}` : "loading…"}
      </p>
    );
  }
  if (rollup.total_labels === 0) {
    return (
      <div className="space-y-2">
        {error && <p className="text-xs text-amber-300">rollup refresh failed: {error}</p>}
        <p className="text-sm text-zinc-500">
          no labels yet — open a track, run analyzers, listen with the click track,
          and tag each run with what you hear
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      {error && <p className="text-xs text-amber-300">rollup refresh failed: {error}</p>}
      <div className="flex flex-wrap items-center gap-3 text-xs text-zinc-500">
        <span>
          {rollup.total_labels} labels across {rollup.total_labeled_runs} analysis runs
        </span>
        <button
          type="button"
          onClick={() => setByGenre((v) => !v)}
          className="rounded bg-zinc-800 px-2 py-0.5 hover:bg-zinc-700"
        >
          {byGenre ? "hide genre breakdown" : "show by genre"}
        </button>
      </div>
      {byGenre ? (
        <RollupTableByGenre data={rollup.by_analyzer_and_genre} />
      ) : (
        <RollupTable data={rollup.by_analyzer} />
      )}
    </div>
  );
}

type CountsByKind = Partial<Record<AnalysisLabelKind, number>>;

function rowTotal(counts: CountsByKind): number {
  return Object.values(counts).reduce<number>((s, n) => s + (n ?? 0), 0);
}

function HeaderRow({ extraCols = 0 }: { extraCols?: number }) {
  return (
    <thead className="text-left text-zinc-500">
      <tr>
        <th className="py-1 pr-3">analyzer</th>
        {extraCols > 0 && <th className="py-1 pr-3">genre</th>}
        {LABEL_KINDS.map((k) => (
          <th
            key={k.kind}
            className="px-2 py-1 text-center"
            title={k.kind}
          >
            {k.tag}
          </th>
        ))}
        <th className="py-1 pl-3 text-right">total</th>
      </tr>
    </thead>
  );
}

function CountCells({ counts }: { counts: CountsByKind }) {
  return (
    <>
      {LABEL_KINDS.map((k) => {
        const n = counts[k.kind] ?? 0;
        return (
          <td
            key={k.kind}
            className={`px-2 py-1 text-center ${
              n > 0 ? `rounded ${k.tone}` : "text-zinc-700"
            }`}
          >
            {n > 0 ? n : "·"}
          </td>
        );
      })}
    </>
  );
}

function RollupTable({ data }: { data: Record<string, CountsByKind> }) {
  const analyzers = Object.keys(data).sort();
  return (
    <table className="w-full text-xs font-mono">
      <HeaderRow />
      <tbody>
        {analyzers.map((a) => {
          const counts = data[a];
          return (
            <tr key={a} className="border-t border-zinc-800/50">
              <td className="py-1 pr-3 text-zinc-100">{a}</td>
              <CountCells counts={counts} />
              <td className="py-1 pl-3 text-right text-zinc-400">
                {rowTotal(counts)}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function RollupTableByGenre({
  data,
}: {
  data: Record<string, Record<string, CountsByKind>>;
}) {
  const rows: { analyzer: string; genre: string; counts: CountsByKind }[] = [];
  for (const [analyzer, genres] of Object.entries(data)) {
    for (const [genre, counts] of Object.entries(genres)) {
      rows.push({ analyzer, genre, counts });
    }
  }
  rows.sort(
    (a, b) =>
      a.analyzer.localeCompare(b.analyzer) || a.genre.localeCompare(b.genre),
  );

  return (
    <table className="w-full text-xs font-mono">
      <HeaderRow extraCols={1} />
      <tbody>
        {rows.map(({ analyzer, genre, counts }) => (
          <tr
            key={`${analyzer}::${genre}`}
            className="border-t border-zinc-800/50"
          >
            <td className="py-1 pr-3 text-zinc-100">{analyzer}</td>
            <td className="py-1 pr-3 text-zinc-400">{genre}</td>
            <CountCells counts={counts} />
            <td className="py-1 pl-3 text-right text-zinc-400">
              {rowTotal(counts)}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
