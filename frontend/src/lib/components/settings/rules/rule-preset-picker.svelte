<script lang="ts">
  import { onMount } from "svelte";
  import { get_api } from "$lib/api";
  import { Button } from "$lib/components/ui/button/index.js";
  import { Checkbox } from "$lib/components/ui/checkbox/index.js";
  import * as Dialog from "$lib/components/ui/dialog/index.js";
  import Notice from "$lib/components/notice.svelte";
  import Spinner from "$lib/components/ui/spinner/spinner.svelte";
  import {
    type LibraryType,
    type RuleDraft,
    type RulePreset,
  } from "$lib/types/shared";
  import { createPresetDraft, MAX_FAVORITER_GROUPS } from "./rule-presets.js";

  let {
    libraries,
    onSelect,
    onCancel,
  }: {
    libraries: LibraryType[];
    onSelect: (draft: RuleDraft, title: string) => void;
    onCancel: () => void;
  } = $props();

  let loading = $state(true);
  let error = $state("");
  let catalog = $state<RulePreset[]>([]);
  let selected = $state<RulePreset | null>(null);
  let libraryIds = $state<string[]>([]);
  let usernames = $state<string[]>([]);
  let users = $state<
    { username: string; display_name?: string | null; aliases?: string[] }[]
  >([]);
  let usersError = $state("");
  // loaded only when a preset needs them: the lookup can refresh the
  // favorites snapshot from every media server
  let favoriteUsers = $state<
    { username: string; favorites_count: number }[] | null
  >(null);
  let favoriteUsersError = $state("");
  let availableServices = $state<string[]>([]);
  let servicesError = $state("");
  let targetScope =
    $state<NonNullable<RuleDraft["target_scope"]>>("movie_version");
  const missingServices = $derived(
    selected?.required_services.filter(
      (service) => !availableServices.includes(service),
    ) ?? [],
  );
  const matchingLibraries = $derived(
    libraries.filter(
      (library) =>
        library.mediaType ===
        (targetScope === "movie_version" ? "movie" : "series"),
    ),
  );
  const needsUsers = $derived(
    selected?.required_inputs.includes("playback.fully_watched_usernames") ??
      false,
  );
  const needsFavoriteUsers = $derived(
    selected?.required_inputs.includes("favorites.watched_by_each_user") ??
      false,
  );
  // Names with playback recorded under them (or an alias of them). A favoriter
  // missing here can never count as finished, so their favorites stay put.
  const watchNames = $derived(
    new Set(
      users.flatMap((user) =>
        [user.username, ...(user.aliases ?? [])].map((name) =>
          name.trim().toLowerCase(),
        ),
      ),
    ),
  );
  const ready = $derived(
    selected !== null &&
      libraryIds.length > 0 &&
      missingServices.length === 0 &&
      (!needsUsers || (usernames.length > 0 && !usersError)) &&
      (!needsFavoriteUsers ||
        (usernames.length > 0 &&
          usernames.length <= MAX_FAVORITER_GROUPS &&
          !favoriteUsersError)),
  );

  async function loadFavoriteUsers() {
    if (favoriteUsers !== null) return;
    favoriteUsersError = "";
    try {
      favoriteUsers = (
        await get_api<{ username: string; favorites_count: number }[]>(
          "/api/settings/general/favorites-users",
        )
      ).filter((user) => user.favorites_count > 0);
    } catch {
      favoriteUsers = [];
      favoriteUsersError =
        "Could not load favorites users. Close this picker and try again.";
    }
  }

  function selectPreset(preset: RulePreset) {
    selected = preset;
    targetScope = preset.target_scopes[0];
    libraryIds = [];
    usernames = [];
    error = "";
    if (preset.required_inputs.includes("favorites.watched_by_each_user"))
      void loadFavoriteUsers();
  }

  function openDraft() {
    if (!selected || !ready) return;
    try {
      const draft = createPresetDraft(selected, {
        libraryIds,
        usernames,
        libraries,
        users,
        favoriteUsers: favoriteUsers ?? [],
        targetScope,
        availableServices,
      });
      onSelect(draft, selected.title);
    } catch (err) {
      error =
        err instanceof Error ? err.message : "Could not prepare this preset.";
    }
  }

  onMount(async () => {
    const results = await Promise.allSettled([
      get_api<RulePreset[]>("/api/rules/presets"),
      get_api<{ username: string; display_name?: string | null }[]>(
        "/api/rules/playback-users?limit=500",
      ),
      get_api<Record<string, { instances?: { enabled: boolean }[] }>>(
        "/api/settings/services",
      ),
    ]);
    const [presetsResult, usersResult, servicesResult] = results;
    if (presetsResult.status === "fulfilled") catalog = presetsResult.value;
    else
      error = "Could not load rule presets. Close this picker and try again.";
    if (usersResult.status === "fulfilled") users = usersResult.value;
    else usersError = "Could not load users. Close this picker and try again.";
    if (servicesResult.status === "fulfilled")
      availableServices = Object.entries(servicesResult.value)
        .filter(([, config]) =>
          config?.instances?.some((instance) => instance.enabled),
        )
        .map(([service]) => service);
    else
      servicesError =
        "Could not check integrations. Close this picker and try again.";
    loading = false;
  });
</script>

<Dialog.Root
  open={true}
  onOpenChange={(open) => {
    if (!open) onCancel();
  }}
>
  <Dialog.Content class="sm:max-w-3xl max-h-[90vh] overflow-y-auto">
    <Dialog.Header>
      <Dialog.Title>Add from preset</Dialog.Title>
      <Dialog.Description>
        Choose a starting point, configure it, then preview in the rule editor.
        Nothing is saved here.
      </Dialog.Description>
    </Dialog.Header>
    {#if loading}
      <div class="flex justify-center p-6"><Spinner class="size-8" /></div>
    {:else}
      {#if error}<Notice type="error" title="Preset unavailable">
          {error}
        </Notice>{/if}
      {#if !selected}
        <div class="grid gap-3 sm:grid-cols-2">
          {#each catalog as preset (preset.id)}
            <button
              type="button"
              class="rounded-lg border border-border bg-card p-4 text-left hover:border-primary focus-visible:outline-2 focus-visible:outline-primary"
              onclick={() => selectPreset(preset)}
            >
              <span class="block font-semibold text-foreground">
                {preset.title}
              </span>
              <span class="block text-xs font-medium text-primary mt-1">
                {preset.rule.action?.outcome === "protect"
                  ? "Protection"
                  : preset.rule.action?.outcome === "match"
                    ? "Match only"
                    : "Cleanup candidates"}
              </span>
              <span class="mt-1 block text-sm text-muted-foreground">
                {preset.description}
              </span>
            </button>
          {/each}
        </div>
      {:else}
        <div class="space-y-4">
          <div>
            <h3 class="font-semibold">{selected.title}</h3>
            <p class="text-sm text-muted-foreground">{selected.description}</p>
            {#each selected.prerequisites as prerequisite}
              <p class="mt-2 text-sm text-muted-foreground">{prerequisite}</p>
            {/each}
          </div>
          {#if selected.target_scopes.length > 1}
            <div class="space-y-2">
              <label for="preset-target" class="block font-medium">
                Protect
              </label>
              <select
                id="preset-target"
                class="w-full rounded-md border border-border bg-card p-2 text-sm"
                bind:value={targetScope}
                onchange={() => (libraryIds = [])}
              >
                {#each selected.target_scopes as scope}
                  <option value={scope}>
                    {scope === "movie_version" ? "Movies" : "Whole shows"}
                  </option>
                {/each}
              </select>
            </div>
          {/if}
          {#each missingServices as service}
            <Notice
              type="warning"
              title={`${service === "sonarr" ? "Sonarr" : "Seerr"} needed`}
            >
              {servicesError ||
                `Configure, enable, and sync ${service === "sonarr" ? "Sonarr" : "Seerr"} before using this preset.`}
            </Notice>
          {/each}
          <fieldset class="space-y-2">
            <legend class="mb-2 font-medium">Libraries (required)</legend>
            {#each matchingLibraries as library (`${library.serviceConfigId}:${library.libraryId}`)}
              <label class="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={libraryIds.includes(library.libraryId)}
                  onCheckedChange={(checked) => {
                    libraryIds = checked
                      ? [...libraryIds, library.libraryId]
                      : libraryIds.filter((id) => id !== library.libraryId);
                  }}
                />
                {library.libraryName}
                <span class="text-muted-foreground">
                  ({library.serviceName || library.serviceType})
                </span>
              </label>
            {:else}
              <Notice type="warning" title="Library needed">
                Configure and sync a matching library on your main media server
                before using this preset.
              </Notice>
            {/each}
          </fieldset>
          {#if needsUsers}
            <fieldset class="space-y-2">
              <legend class="mb-2 font-medium">
                Users who must all finish {targetScope === "series"
                  ? "the show"
                  : "the season"} (required)
              </legend>
              {#if usersError}
                <Notice type="error" title="Users unavailable">
                  {usersError}
                </Notice>
              {:else if users.length === 0}
                <Notice type="warning" title="Watch data needed">
                  Sync per-user watch data first. No users with imported watch
                  data are available.
                </Notice>
              {:else}
                <div class="max-h-40 overflow-y-auto space-y-2">
                  {#each users as user (user.username)}
                    <label class="flex items-center gap-2 text-sm">
                      <Checkbox
                        checked={usernames.includes(user.username)}
                        onCheckedChange={(checked) => {
                          usernames = checked
                            ? [...usernames, user.username]
                            : usernames.filter(
                                (name) => name !== user.username,
                              );
                        }}
                      />
                      {user.display_name ?? user.username}
                    </label>
                  {/each}
                </div>
              {/if}
            </fieldset>
          {/if}
          {#if needsFavoriteUsers}
            <fieldset class="space-y-2">
              <legend class="mb-2 font-medium">
                Users whose favorites count (required, up to {MAX_FAVORITER_GROUPS})
              </legend>
              <p class="text-sm text-muted-foreground">
                Each chosen user who favorited an item must finish it before it
                matches. Favorites from users you leave out are not checked, so
                choose everyone whose favorites should hold media.
              </p>
              {#if favoriteUsersError}
                <Notice type="error" title="Users unavailable">
                  {favoriteUsersError}
                </Notice>
              {:else if favoriteUsers === null}
                <div class="flex justify-center p-2">
                  <Spinner class="size-5" />
                </div>
              {:else if favoriteUsers.length === 0}
                <Notice type="warning" title="Favorites needed">
                  No users have imported favorites or watchlists. Sync favorites
                  first.
                </Notice>
              {:else}
                <div class="max-h-40 overflow-y-auto space-y-2">
                  {#each favoriteUsers as user (user.username)}
                    <label class="flex items-center gap-2 text-sm">
                      <Checkbox
                        checked={usernames.includes(user.username)}
                        disabled={!usernames.includes(user.username) &&
                          usernames.length >= MAX_FAVORITER_GROUPS}
                        onCheckedChange={(checked) => {
                          usernames = checked
                            ? [...usernames, user.username]
                            : usernames.filter(
                                (name) => name !== user.username,
                              );
                        }}
                      />
                      {user.username}
                      <span class="text-muted-foreground">
                        ({user.favorites_count} favorite{user.favorites_count ===
                        1
                          ? ""
                          : "s"})
                      </span>
                      {#if !usersError && !watchNames.has(user.username
                            .trim()
                            .toLowerCase())}
                        <span class="text-xs text-amber-500">
                          no watch data under this name, so their favorites
                          never match
                        </span>
                      {/if}
                    </label>
                  {/each}
                </div>
              {/if}
            </fieldset>
          {/if}
          {#if selected.rule.action?.outcome === "protect"}
            <Notice type="info" title="Protection starts disabled">
              Enable the saved rule to protect matching media on the next scan.
              This preset creates protections, not cleanup candidates. Review
              matches before saving.
            </Notice>
          {:else if selected.rule.action?.outcome === "match"}
            <Notice type="info" title="Starts disabled">
              Enable the saved rule to read its matches through the API. It
              takes no action on its own.
            </Notice>
          {:else}
            <Notice type="info" title="Starts disabled">
              The draft starts with the rule, automatic deletion, moves, and Arr
              tagging off. Enabling the rule generates candidates; automatic
              deletion is a separate choice. Review the action and preview
              matches before saving.
            </Notice>
          {/if}
        </div>
      {/if}
    {/if}
    <Dialog.Footer>
      {#if selected}<Button
          variant="secondary"
          onclick={() => {
            selected = null;
            error = "";
          }}
        >
          Back to presets
        </Button>{/if}
      <Button variant="outline" onclick={onCancel}>Cancel</Button>
      {#if selected}<Button disabled={!ready} onclick={openDraft}>
          Open in editor
        </Button>{/if}
    </Dialog.Footer>
  </Dialog.Content>
</Dialog.Root>
