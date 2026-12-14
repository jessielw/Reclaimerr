<script lang="ts">
  import { get_api, post_api, put_api } from "$lib/api";
  import ErrorBox from "$lib/components/error-box.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import { formatDateTimeToLocaleString } from "$lib/utils/date";
  import { formatFileSize } from "$lib/utils/formatters";
  import type { StorageMount } from "$lib/types/shared";

  type Source = {
    service_type: "local" | "radarr" | "sonarr";
    service_config_id: number | null;
    path: string;
  };
  type Policy = {
    enabled: boolean;
    source: Source;
    unit: "gib" | "percent";
    start: number;
    target: number;
    review_days: number;
    rule_ids: number[];
    library_ids: number[];
  };
  type Run = {
    started_at: string;
    before_free_bytes?: number | null;
    after_free_bytes?: number | null;
    deleted?: number;
    unverified?: number;
    reason: string;
  };
  type ActiveRun = { id: string; stop_requested: boolean };
  type Setup = {
    policy: Policy | null;
    last_run: Run | null;
    rules: { id: number; name: string; available: boolean; enabled: boolean }[];
    libraries: { id: number; name: string }[];
  };
  type Preview = {
    free_bytes: number;
    total_bytes: number;
    below_start_threshold: boolean;
    estimated_bytes: number;
    unverified: number;
    candidates: {
      candidate_id: number;
      title: string;
      library_name: string | null;
      file_name: string | null;
      imported_at: string;
      estimated_bytes: number;
    }[];
  };

  let {
    mounts,
    refreshedAt,
  }: { mounts: StorageMount[]; refreshedAt: string | null } = $props();

  const endpoint = "/api/storage/pressure";
  const runEndpoint = `${endpoint}/run`;
  const labels: Record<string, string> = {
    above_start_threshold: "Free space was at or above the start threshold.",
    target_reached: "The filesystem reached the recovery target.",
    waiting_for_review: "Selected items are in their review period.",
    eligible_targets_exhausted:
      "Eligible targets ran out before reaching the recovery target.",
    disk_unavailable: "The filesystem reading could not be verified.",
    eligibility_unavailable: "Current eligibility could not be verified.",
    queue_unverified:
      "Cleanup stopped before deleting any items because the oldest-first order could not be verified.",
    rule_changed: "Cleanup stopped because an authorizing rule changed.",
    stopped_by_admin: "An administrator stopped this run.",
    verification_failed:
      "The target or filesystem could not be verified before deletion.",
    deletion_unverified: "The deletion outcome could not be verified.",
    deletion_deferred: "Playback protection deferred the deletion.",
    no_space_reclaimed:
      "Free space did not increase after the last confirmed deletion.",
    target_exceeds_capacity:
      "The recovery target exceeds the filesystem's capacity.",
    cleanup_failed: "The cleanup task could not finish.",
  };
  const keyForSource = (source: Source) =>
    JSON.stringify([
      source.service_type,
      source.service_config_id,
      source.path,
    ]);

  let setup = $state<Setup | null>(null);
  let enabled = $state(false);
  let sourceKey = $state("local");
  let localPath = $state("");
  let unit = $state<Policy["unit"]>("gib");
  let start = $state<number>();
  let target = $state<number>();
  let reviewDays = $state<number | undefined>(0);
  let ruleIds = $state<number[]>([]);
  let libraryIds = $state<number[]>([]);
  let preview = $state<Preview | null>(null);
  let expanded = $state(false);
  let activeRun = $state<ActiveRun | null>(null);
  let requestingStop = $state(false);
  let busy = $state<"save" | "preview" | null>(null);
  let error = $state("");
  let message = $state("");
  let form = $state<HTMLFormElement>();
  let targetInput = $state<HTMLInputElement>();
  let sourceOptions = $derived.by(() => {
    const options = new Map<string, { label: string; source: Source }>();
    for (const mount of mounts) {
      for (const instance of mount.sources) {
        if (
          instance.service_type !== "radarr" &&
          instance.service_type !== "sonarr"
        )
          continue;
        const source: Source = {
          service_type: instance.service_type,
          service_config_id: instance.service_config_id,
          path: mount.path,
        };
        options.set(keyForSource(source), {
          label: `${instance.name} · ${mount.path}`,
          source,
        });
      }
    }
    const saved = setup?.policy?.source;
    if (
      saved &&
      saved.service_type !== "local" &&
      !options.has(keyForSource(saved))
    ) {
      options.set(keyForSource(saved), {
        label: `${saved.path} (saved Arr mount)`,
        source: saved,
      });
    }
    return options;
  });

  async function stopRun() {
    if (requestingStop || !activeRun || activeRun.stop_requested) return;
    const id = activeRun.id;
    requestingStop = true;
    error = "";
    try {
      const response = await post_api<ActiveRun>(`${runEndpoint}/${id}/stop`);
      if (activeRun?.id === id) activeRun = response;
      message =
        "Stop requested. Cleanup will finish any deletion already in progress.";
    } catch (failure) {
      error =
        failure instanceof Error ? failure.message : "Could not stop cleanup.";
    } finally {
      requestingStop = false;
    }
  }

  let rules = $derived([
    ...(setup?.rules ?? []),
    ...ruleIds
      .filter((id) => !setup?.rules.some((rule) => rule.id === id))
      .map((id) => ({
        id,
        name: `Rule ${id} (removed)`,
        available: false,
        enabled: false,
      })),
  ]);
  let libraries = $derived([
    ...(setup?.libraries ?? []),
    ...libraryIds
      .filter((id) => !setup?.libraries.some((library) => library.id === id))
      .map((id) => ({ id, name: `Library ${id} (unavailable)` })),
  ]);

  async function load() {
    try {
      const result = await get_api<Setup>(endpoint);
      const initialLoad = setup === null;
      setup = result;
      const saved = initialLoad ? result.policy : null;
      if (!saved) return;
      enabled = saved.enabled;
      sourceKey =
        saved.source.service_type === "local"
          ? "local"
          : keyForSource(saved.source);
      localPath =
        saved.source.service_type === "local" ? saved.source.path : "";
      unit = saved.unit;
      start = saved.start;
      target = saved.target;
      reviewDays = saved.review_days ?? 0;
      ruleIds = [...saved.rule_ids];
      libraryIds = [...saved.library_ids];
    } catch (failure) {
      error =
        failure instanceof Error
          ? failure.message
          : "Could not load disk-pressure cleanup.";
    }
  }

  function clearFeedback() {
    targetInput?.setCustomValidity("");
    preview = null;
    message = "";
    error = "";
  }

  async function submit(action: "save" | "preview") {
    if (busy || !form || !targetInput) return;
    clearFeedback();
    if (start !== undefined && target !== undefined && target <= start) {
      targetInput.setCustomValidity(
        "Enter a recovery target above the start threshold.",
      );
    }
    if (
      !form.reportValidity() ||
      start === undefined ||
      target === undefined ||
      reviewDays === undefined
    )
      return;
    if (!ruleIds.length && (enabled || action === "preview")) {
      error = "Select at least one cleanup rule.";
      form.querySelector<HTMLInputElement>('input[name="rule_ids"]')?.focus();
      return;
    }
    const source =
      sourceKey === "local"
        ? {
            service_type: "local" as const,
            service_config_id: null,
            path: localPath.trim(),
          }
        : sourceOptions.get(sourceKey)?.source;
    if (!source || !source.path) {
      error = "Select an Arr mount or enter a local storage path.";
      return;
    }
    const policy: Policy = {
      enabled,
      source,
      unit,
      start,
      target,
      review_days: reviewDays,
      rule_ids: ruleIds,
      library_ids: libraryIds,
    };
    busy = action;
    try {
      if (action === "save") {
        const saved = await put_api<Policy>(endpoint, policy);
        if (setup) setup.policy = saved;
        message = saved.enabled
          ? "Disk-pressure cleanup enabled."
          : "Disk-pressure cleanup paused.";
      } else {
        preview = await post_api<Preview>(`${endpoint}/preview`, policy);
        message = "Preview ready.";
      }
    } catch (failure) {
      error =
        failure instanceof Error
          ? failure.message
          : "Disk-pressure request failed.";
    } finally {
      busy = null;
    }
  }

  $effect(() => {
    if (refreshedAt) void load();
  });

  $effect(() => {
    if (!expanded) return;
    const request = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function pollRun() {
      try {
        const current = await get_api<ActiveRun | null>(
          runEndpoint,
          request.signal,
        );
        if (request.signal.aborted) return;
        const previous = activeRun;
        // A read started before the stop request may return after its response.
        if (current && previous?.id === current.id && previous.stop_requested) {
          current.stop_requested = true;
        }
        activeRun = current;
        if (previous && previous.id !== current?.id) void load();
      } catch {
        // Keep the last observed run available if a status request fails.
      } finally {
        if (!request.signal.aborted) timer = setTimeout(pollRun, 2500);
      }
    }
    void pollRun();
    return () => {
      request.abort();
      clearTimeout(timer);
    };
  });
</script>

<section class="rounded-lg border border-border bg-card">
  <details class="p-4" bind:open={expanded}>
    <summary class="cursor-pointer font-semibold focus-visible:outline-2">
      <span id="storage-pressure-heading">Disk-pressure cleanup</span>
      {#if setup?.policy?.enabled}
        <span class="ml-2 text-xs font-normal text-muted-foreground">
          Enabled
        </span>
      {/if}
    </summary>

    <div class="mt-4 space-y-4">
      <div role="alert"><ErrorBox {error} /></div>
      <div role="status" class="text-sm text-muted-foreground">{message}</div>
      {#if activeRun}
        <div
          class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-3"
        >
          <p id="storage-pressure-run-status" class="text-sm">
            {activeRun.stop_requested
              ? "Stopping after the current item"
              : "Disk-pressure cleanup is running"}
          </p>
          <Button
            type="button"
            variant="outline"
            aria-describedby="storage-pressure-run-status"
            aria-disabled={requestingStop || activeRun.stop_requested}
            onclick={stopRun}
          >
            Stop after current item
          </Button>
        </div>
      {/if}
      {#if setup}
        <form
          bind:this={form}
          aria-labelledby="storage-pressure-heading"
          method="post"
          action={endpoint}
          oninput={clearFeedback}
          onsubmit={(event) => {
            event.preventDefault();
            void submit("save");
          }}
          class="space-y-4"
        >
          <fieldset disabled={busy !== null} class="space-y-4">
            <legend class="sr-only">Cleanup policy settings</legend>
            <div class="space-y-1">
              <input
                type="checkbox"
                id="pressure-enabled"
                name="enabled"
                bind:checked={enabled}
              />
              <label for="pressure-enabled">
                Enable scheduled disk-pressure cleanup
              </label>
              <p class="text-xs text-muted-foreground">
                Runs after ordinary retention in the Delete cleanup candidates
                task.
              </p>
            </div>

            <div class="space-y-1">
              <label class="block text-sm font-medium" for="pressure-source">
                Storage source
              </label>
              <select
                id="pressure-source"
                name="source"
                class="pressure-control"
                bind:value={sourceKey}
              >
                <option value="local">Local filesystem path</option>
                {#each [...sourceOptions] as [key, option] (key)}
                  <option value={key}>{option.label}</option>
                {/each}
              </select>
            </div>
            {#if sourceKey === "local"}
              <div class="space-y-1">
                <label class="block text-sm font-medium" for="pressure-path">
                  Absolute path on the Reclaimerr host
                </label>
                <input
                  class="pressure-control"
                  id="pressure-path"
                  name="local_path"
                  required
                  maxlength="4096"
                  autocomplete="off"
                  spellcheck="false"
                  bind:value={localPath}
                />
              </div>
            {/if}

            <fieldset class="space-y-2">
              <legend class="text-sm font-medium">Threshold unit</legend>
              <div class="flex flex-wrap gap-5">
                <label class="flex items-center gap-2">
                  <input
                    type="radio"
                    name="unit"
                    bind:group={unit}
                    value="gib"
                  /> GiB
                </label>
                <label class="flex items-center gap-2">
                  <input
                    type="radio"
                    name="unit"
                    bind:group={unit}
                    value="percent"
                  /> Percent
                </label>
              </div>
            </fieldset>

            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="block text-sm font-medium" for="pressure-start">
                  Start below
                </label>
                <input
                  class="pressure-control"
                  type="number"
                  id="pressure-start"
                  name="start"
                  min="0.01"
                  max={unit === "percent" ? 100 : undefined}
                  step="any"
                  inputmode="decimal"
                  required
                  bind:value={start}
                />
              </div>
              <div class="space-y-1">
                <label class="block text-sm font-medium" for="pressure-target">
                  Recover to
                </label>
                <input
                  class="pressure-control"
                  type="number"
                  id="pressure-target"
                  name="target"
                  min="0.01"
                  max={unit === "percent" ? 100 : undefined}
                  step="any"
                  inputmode="decimal"
                  required
                  bind:value={target}
                  bind:this={targetInput}
                />
              </div>
            </div>

            <div class="space-y-1">
              <label
                class="block text-sm font-medium"
                for="pressure-review-days"
              >
                Review period (days)
              </label>
              <input
                class="pressure-control"
                type="number"
                id="pressure-review-days"
                name="review_days"
                min="0"
                max="3650"
                step="1"
                required
                aria-describedby="pressure-review-help"
                bind:value={reviewDays}
              />
              <p
                class="text-xs text-muted-foreground"
                id="pressure-review-help"
              >
                When free space falls below the start threshold, selected items
                appear in Leaving Soon for this many days. Use 0 to keep the
                existing cleanup timing.
              </p>
            </div>

            <fieldset class="space-y-1">
              <legend class="text-sm font-medium">Cleanup rules</legend>
              <p class="text-xs text-muted-foreground">
                Select automatic movie-version, series, season, or episode
                Delete rules with no disk-space conditions. Selected rules stay
                out of ordinary scheduled cleanup, including while paused.
                Deselecting a rule returns it to ordinary cleanup.
              </p>
              {#each rules as rule (rule.id)}
                <label class="flex items-center gap-2 py-1 text-sm">
                  <input
                    type="checkbox"
                    name="rule_ids"
                    value={rule.id}
                    bind:group={ruleIds}
                  />
                  {rule.name}{!rule.available
                    ? " · unavailable"
                    : rule.enabled
                      ? ""
                      : " · disabled"}
                </label>
              {:else}
                <p class="text-sm text-muted-foreground">
                  No compatible rules are available.
                </p>
              {/each}
            </fieldset>

            {#if libraries.length}
              <fieldset class="space-y-1">
                <legend class="text-sm font-medium">Libraries</legend>
                <p class="text-xs text-muted-foreground">
                  Leave all unchecked to use any library matched by the selected
                  rules.
                </p>
                {#each libraries as library (library.id)}
                  <label class="flex items-center gap-2 py-1 text-sm">
                    <input
                      type="checkbox"
                      name="library_ids"
                      value={library.id}
                      bind:group={libraryIds}
                    />
                    {library.name}
                  </label>
                {/each}
              </fieldset>
            {/if}
          </fieldset>
          <div class="flex flex-wrap gap-2">
            <Button type="submit" disabled={busy !== null}>
              {busy === "save" ? "Saving…" : "Save policy"}
            </Button>
            <Button
              type="button"
              variant="outline"
              disabled={busy !== null}
              onclick={() => submit("preview")}
            >
              {busy === "preview" ? "Checking candidates…" : "Preview cleanup"}
            </Button>
          </div>
        </form>

        {#if preview}
          <div class="space-y-2 border-t border-border pt-3">
            <h3 class="font-medium">Cleanup preview</h3>
            <p class="text-sm text-muted-foreground">
              {formatFileSize(preview.free_bytes)} free of {formatFileSize(
                preview.total_bytes,
              )} · {formatFileSize(preview.estimated_bytes)} estimated across {preview
                .candidates.length} eligible targets.
              {preview.below_start_threshold
                ? "Free space is below the start threshold."
                : "Free space is at or above the start threshold."}
            </p>
            {#if preview.unverified}
              <p class="text-sm text-muted-foreground">
                Cleanup will stop before deleting because {preview.unverified} targets
                could not be verified.
              </p>
            {/if}
            {#if preview.candidates.length}
              <ol
                class="max-h-72 list-decimal space-y-1 overflow-auto pl-6 pr-2 text-sm"
              >
                {#each preview.candidates as candidate (candidate.candidate_id)}
                  <li class="break-words py-1">
                    {candidate.title}{candidate.library_name
                      ? ` · ${candidate.library_name}`
                      : ""}{candidate.file_name
                      ? ` · ${candidate.file_name}`
                      : ""}
                    <span class="block text-xs text-muted-foreground">
                      {formatDateTimeToLocaleString(candidate.imported_at)} · {formatFileSize(
                        candidate.estimated_bytes,
                      )}
                    </span>
                  </li>
                {/each}
              </ol>
            {/if}
          </div>
        {/if}

        {#if setup.last_run}
          {@const run = setup.last_run}
          <div class="space-y-1 border-t border-border pt-3 text-sm">
            <h3 class="font-medium">Last scheduled run</h3>
            <p class="text-muted-foreground">
              {formatDateTimeToLocaleString(run.started_at)} · {labels[
                run.reason
              ] ?? run.reason}
            </p>
            {#if run.before_free_bytes != null}
              <p>
                Free before {formatFileSize(run.before_free_bytes)} · Free after {run.after_free_bytes ==
                null
                  ? "unavailable"
                  : formatFileSize(run.after_free_bytes)} · {run.deleted ?? 0} deleted
              </p>
            {/if}
            {#if run.unverified}
              <p class="text-muted-foreground">
                {run.unverified} targets could not be verified.
              </p>
            {/if}
          </div>
        {/if}
      {:else if !error}
        <p class="text-sm text-muted-foreground">Loading cleanup settings…</p>
      {/if}
    </div>
  </details>
</section>

<style>
  .pressure-control {
    width: 100%;
    min-height: 3rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.375rem;
    background: var(--background);
    font: inherit;
  }
  .pressure-control:focus-visible {
    outline: 2px solid var(--ring);
    outline-offset: 2px;
  }
</style>
