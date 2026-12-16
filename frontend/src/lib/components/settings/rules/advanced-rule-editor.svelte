<script lang="ts">
  import { Button } from "$lib/components/ui/button/index.js";
  import { Switch } from "$lib/components/ui/switch/index.js";
  import { Checkbox } from "$lib/components/ui/checkbox/index.js";
  import { get_api, post_api } from "$lib/api";
  import { onMount } from "svelte";
  import { Input } from "$lib/components/ui/input/index.js";
  import { Label } from "$lib/components/ui/label/index.js";
  import { Textarea } from "$lib/components/ui/textarea/index.js";
  import * as Select from "$lib/components/ui/select/index.js";
  import * as Dialog from "$lib/components/ui/dialog/index.js";
  import Eye from "@lucide/svelte/icons/eye";
  import CompactPagination from "$lib/components/compact-pagination.svelte";
  import Notice from "$lib/components/notice.svelte";
  import PosterThumb from "$lib/components/requests/poster-thumb.svelte";
  import MediaTypeBadge from "$lib/components/requests/media-type-badge.svelte";
  import RadarrSVG from "$lib/components/svgs/radarr-svg.svelte";
  import SonarrSVG from "$lib/components/svgs/sonarr-svg.svelte";
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import Save from "@lucide/svelte/icons/save";
  import RuleNodeEditor from "$lib/components/settings/rules/rule-node-editor.svelte";
  import RuleExplainDialog from "$lib/components/settings/rules/rule-explain-dialog.svelte";
  import type { RuleExplainSnapshot } from "$lib/types/rule-explain";
  import { parseAutoDeleteDelay } from "$lib/components/settings/rules/rule-action-values.js";
  import { isConditionValueSet } from "$lib/components/settings/rules/rule-condition-value.js";
  import { movieRequesterWatchSummary } from "$lib/components/settings/rules/requester-watch-summary.js";
  import Spinner from "$lib/components/ui/spinner/spinner.svelte";
  import { toast } from "svelte-sonner";
  import {
    MEDIA_SERVERS,
    MediaType,
    type LibraryType,
    type PaginatedRulePreviewResponse,
    type QualityProfileLookup,
    type QualityProfileLookupItem,
    type ReclaimRule,
    type RuleDraft,
    type RuleCondition,
    type RuleConditionOperator,
    type RuleDefinition,
    type RuleNode,
    type RequesterWatchExplain,
    type RulePreviewEntry,
    type RuleOutcome,
    type GeneralSettings,
  } from "$lib/types/shared";
  import { formatFileSize } from "$lib/utils/formatters";
  import { guardUnsavedChanges } from "$lib/utils/unsaved-changes";

  interface Props {
    rule: RuleDraft | null;
    mode?: "create" | "edit";
    presetTitle?: string;
    libraries: LibraryType[];
    onSave: (rule: Partial<ReclaimRule>) => Promise<void>;
    onCancel: () => void;
  }

  let {
    rule: initialRule,
    mode,
    presetTitle = "",
    libraries,
    onSave,
    onCancel,
  }: Props = $props();

  type ArrInstance = {
    id: number;
    name: string;
    enabled: boolean;
    base_url: string;
  };

  const defaultDefinition = (): RuleDefinition => ({
    version: 1,
    root: {
      type: "group",
      op: "and",
      children: [],
    },
  });

  const cloneDefinition = (definition: RuleDefinition | null | undefined) => {
    if (!definition) return defaultDefinition();
    try {
      return structuredClone(definition);
    } catch {
      // svelte reactive proxies are not always structured cloneable
      return JSON.parse(JSON.stringify(definition)) as RuleDefinition;
    }
  };

  const initial = (() => {
    const currentRule = initialRule;
    return {
      name: currentRule?.name ?? "",
      description: currentRule?.description ?? "",
      enabled: currentRule?.enabled ?? true,
      targetScope:
        currentRule?.target_scope ??
        (currentRule?.media_type === MediaType.Series
          ? "series"
          : "movie_version"),
      definition: cloneDefinition(currentRule?.definition),
      action: currentRule?.action,
    };
  })();

  let name = $state(initial.name);
  let description = $state(initial.description);
  let enabled = $state(initial.enabled);
  let targetScope = $state<"movie_version" | "series" | "season" | "episode">(
    initial.targetScope,
  );
  let definition = $state<RuleDefinition>(initial.definition);
  let outcome = $state<RuleOutcome>(initial.action?.outcome ?? "candidate");
  let tagEnabled = $state(initial.action?.tag_enabled ?? false);
  let autoDeleteEnabled = $state(initial.action?.auto_delete_enabled ?? false);
  let moveInsteadOfDelete = $state(
    initial.action?.move_instead_of_delete ?? false,
  );
  let arrTag = $state(initial.action?.arr_tag ?? "");
  let autoDeleteDelayDays = $state<string | number | undefined>(
    initial.action?.auto_delete_delay_days?.toString() ?? "",
  );

  type ArrAction =
    | "delete"
    | "unmonitor"
    | "unmonitor_delete_monitor_new_seasons"
    | "unmonitor_delete_list_exclusion"
    | "unmonitor_delete_monitor_or_exclude"
    | "unmonitor_only"
    | "change_quality_profile";
  const ARR_ACTIONS: ArrAction[] = [
    "delete",
    "unmonitor",
    "unmonitor_delete_monitor_new_seasons",
    "unmonitor_delete_list_exclusion",
    "unmonitor_delete_monitor_or_exclude",
    "unmonitor_only",
    "change_quality_profile",
  ];
  let radarrArrAction = $state<ArrAction>(
    initial.targetScope === "movie_version"
      ? (initial.action?.arr_action ?? "delete")
      : "delete",
  );
  let sonarrArrAction = $state<ArrAction>(
    initial.targetScope !== "movie_version"
      ? (initial.action?.arr_action ?? "delete")
      : "delete",
  );
  const arrAction = $derived(
    targetScope === "movie_version" ? radarrArrAction : sonarrArrAction,
  );
  let qualityProfileId = $state<number | null>(
    initial.action?.quality_profile_id ?? null,
  );
  let triggerSearch = $state(initial.action?.trigger_search !== false);
  let qualityProfiles = $state<QualityProfileLookupItem[]>([]);
  let qualityProfilesLoading = $state(false);
  let qualityProfilesError = $state("");
  let radarrServiceConfigIds = $state<number[]>(
    initial.action?.radarr_service_config_ids ??
      (initial.action?.radarr_service_config_id != null
        ? [initial.action.radarr_service_config_id]
        : []),
  );
  let sonarrServiceConfigIds = $state<number[]>(
    initial.action?.sonarr_service_config_ids ??
      (initial.action?.sonarr_service_config_id != null
        ? [initial.action.sonarr_service_config_id]
        : []),
  );
  let mediaServerCount = $state(0);
  let radarrInstances = $state<ArrInstance[]>([]);
  let sonarrInstances = $state<ArrInstance[]>([]);
  let saving = $state(false);

  const editorSnapshot = () =>
    JSON.stringify({
      name,
      description,
      enabled,
      targetScope,
      definition,
      outcome,
      tagEnabled,
      autoDeleteEnabled,
      moveInsteadOfDelete,
      arrTag,
      autoDeleteDelayDays,
      radarrArrAction,
      sonarrArrAction,
      qualityProfileId,
      triggerSearch,
      radarrServiceConfigIds,
      sonarrServiceConfigIds,
    });
  const initialEditorSnapshot = editorSnapshot();
  const hasUnsavedChanges = $derived(
    editorSnapshot() !== initialEditorSnapshot,
  );
  const confirmDiscard = () =>
    !hasUnsavedChanges || window.confirm("Discard unsaved rule changes?");
  const cancel = () => {
    if (confirmDiscard()) onCancel();
  };

  // preview states
  let previewDialogOpen = $state(false);
  let ruleCheckOpen = $state(false);
  let ruleCheckSnapshot = $state<RuleExplainSnapshot | null>(null);
  let explainDialogOpen = $state(false);
  let explainLoading = $state(false);
  let explainError = $state<string | null>(null);
  let explainData = $state<RequesterWatchExplain | null>(null);
  let previewLoading = $state(false);
  let previewError = $state("");
  let previewData = $state<PaginatedRulePreviewResponse | null>(null);
  let previewSnapshot = $state<{
    name: string | null;
    media_type: MediaType;
    target_scope: "movie_version" | "series" | "season" | "episode";
    definition: RuleDefinition;
    outcome: RuleOutcome;
    per_page: number;
  } | null>(null);

  const PREVIEW_PER_PAGE = 25;

  const selectedMediaType = $derived(
    targetScope === "movie_version" ? MediaType.Movie : MediaType.Series,
  );

  const scopeLibraries = $derived(
    libraries.filter((library) => library.mediaType === selectedMediaType),
  );

  // One media server needs no disambiguation; several do. Libraries only ever
  // come from the main server, so this names that server rather than telling
  // several apart -- but with a second Plex configured, "Movies" alone does
  // not say whose Movies the rule is scoped to.
  const qualifyLibraries = $derived(mediaServerCount > 1);

  const scopeLibraryIds = $derived(
    new Set(scopeLibraries.map((library) => library.libraryId)),
  );
  const selectedArrInstances = $derived(
    targetScope === "movie_version" ? radarrInstances : sonarrInstances,
  );
  const selectedArrName = $derived(
    targetScope === "movie_version" ? "Radarr" : "Sonarr",
  );
  const selectedArrConfigIds = $derived(
    targetScope === "movie_version"
      ? radarrServiceConfigIds
      : sonarrServiceConfigIds,
  );

  // A Sonarr quality profile belongs to the series, so a season or episode
  // rule would silently re-profile the whole show; the server refuses those.
  const profileChangeAllowed = $derived(
    targetScope === "movie_version" || targetScope === "series",
  );
  // Profile IDs are per instance, so the rule has to name exactly one.
  const profileChangeSelectable = $derived(
    profileChangeAllowed && selectedArrConfigIds.length === 1,
  );

  const setArrAction = (value: ArrAction) => {
    if (targetScope === "movie_version") {
      radarrArrAction = value;
    } else {
      sonarrArrAction = value;
    }
  };

  const arrActionLabel = (value: ArrAction) => {
    switch (value) {
      case "unmonitor":
        return "Unmonitor + Delete File";
      case "unmonitor_delete_monitor_new_seasons":
        return "Unmonitor + Delete Files + Monitor New Seasons (only if latest season deleted)";
      case "unmonitor_delete_list_exclusion":
        return targetScope === "season"
          ? "Unmonitor + Delete Files + Add List Exclusion (only if ended and latest season deleted)"
          : "Unmonitor + Delete Files + Add List Exclusion";
      case "unmonitor_delete_monitor_or_exclude":
        return "Unmonitor + Delete Files + Monitor New Seasons OR Add List Exclusion";
      case "unmonitor_only":
        return "Unmonitor Only (Keep File)";
      case "change_quality_profile":
        return "Change Quality Profile";
      default:
        return "Delete";
    }
  };

  const loadQualityProfiles = async () => {
    if (!profileChangeSelectable) {
      qualityProfiles = [];
      return;
    }
    qualityProfilesLoading = true;
    qualityProfilesError = "";
    try {
      const service = targetScope === "movie_version" ? "radarr" : "sonarr";
      const lookup = await get_api<QualityProfileLookup>(
        `/api/rules/quality-profiles?service=${service}` +
          `&service_config_id=${selectedArrConfigIds[0]}`,
      );
      qualityProfiles = lookup.profiles;
      if (lookup.errors.length > 0) {
        qualityProfilesError = lookup.errors[0].message;
      }
      if (
        qualityProfileId != null &&
        !lookup.profiles.some((profile) => profile.id === qualityProfileId)
      ) {
        qualityProfileId = null;
      }
    } catch (e) {
      qualityProfiles = [];
      qualityProfilesError =
        e instanceof Error ? e.message : "Could not load quality profiles";
    } finally {
      qualityProfilesLoading = false;
    }
  };

  $effect(() => {
    if (
      targetScope !== "season" &&
      [
        "unmonitor_delete_monitor_new_seasons",
        "unmonitor_delete_list_exclusion",
        "unmonitor_delete_monitor_or_exclude",
      ].includes(sonarrArrAction)
    ) {
      sonarrArrAction = "unmonitor";
    }
    // the option stops being valid when the scope or instance choice changes
    if (arrAction === "change_quality_profile" && !profileChangeSelectable) {
      setArrAction("delete");
      return;
    }
    if (arrAction === "change_quality_profile") {
      void loadQualityProfiles();
    }
  });

  const toggleArrInstance = (instanceId: number, checked: boolean) => {
    const current =
      targetScope === "movie_version"
        ? radarrServiceConfigIds
        : sonarrServiceConfigIds;
    const next = checked
      ? Array.from(new Set([...current, instanceId]))
      : current.filter((id) => id !== instanceId);
    if (targetScope === "movie_version") {
      radarrServiceConfigIds = next;
    } else {
      sonarrServiceConfigIds = next;
    }
  };

  const normalizedTag = $derived(sanitizeTagInput(arrTag || name));

  const pathLibraryInclusionOperators = new Set<RuleConditionOperator>([
    "contains_any",
    "contains_all",
    "in",
    "equals",
  ]);

  const pathLibraryUnsupportedOperators = new Set<RuleConditionOperator>([
    "not_in",
    "not_contains_any",
    "not_contains_all",
    "not_equals",
    "exists",
    "not_exists",
  ]);

  // normalize library ids from a condition value, ensuring it's always an array of non empty strings
  const normalizeLibraryIds = (value: RuleCondition["value"]) =>
    (Array.isArray(value) ? value : [value])
      .filter((id): id is string | number => id !== null && id !== undefined)
      .map((id) => String(id).trim())
      .filter(Boolean);

  const hasValidConditions = (node: RuleNode): boolean => {
    if (node.type === "condition") return isConditionValueSet(node);
    if (node.children.length === 0) return false;
    return node.children.every((child) => hasValidConditions(child));
  };

  // recursively collect all library.id conditions in the rule tree
  const collectLibraryConditions = (node: RuleNode): RuleCondition[] => {
    if (node.type === "condition") {
      return node.field === "library.id" ? [node] : [];
    }
    return node.children.flatMap(collectLibraryConditions);
  };

  const derivePathScopeLibraryIds = (
    root: RuleDefinition["root"],
  ): string[] | null => {
    const conditions = collectLibraryConditions(root);
    if (conditions.length === 0) return null;

    const ids = new Set<string>();
    for (const condition of conditions) {
      if (pathLibraryUnsupportedOperators.has(condition.operator)) return null;
      if (!pathLibraryInclusionOperators.has(condition.operator)) return null;
      const values = normalizeLibraryIds(condition.value);
      if (values.length === 0) return null;
      for (const id of values) ids.add(id);
    }

    return ids.size > 0 ? Array.from(ids) : null;
  };

  const selectedPathScopeLibraryIds = $derived.by(() => {
    const ids = derivePathScopeLibraryIds(definition.root);
    if (!ids) return null;
    const allowed = ids.filter((id) => scopeLibraryIds.has(id));
    return allowed.length > 0 ? allowed : null;
  });

  const canSaveRule = $derived(
    name.trim().length > 0 && hasValidConditions(definition.root),
  );
  const canPreviewRule = $derived(hasValidConditions(definition.root));

  // allowed (lowercase letters, numbers, dashes, underscores)
  function sanitizeTagInput(value: string): string {
    // remove rec- if user tries to type it
    let v = value.replace(/^rec-/, "");
    // return empty if nothing left after removing disallowed chars
    if (!v) return "";
    // remove disallowed characters
    v = v.replace(/[^a-zA-Z0-9-]/g, "");
    // truncate to fit within 50 chars
    v = v.slice(0, 50);
    return `rec-${v}`;
  }

  const handleTagInput = (event: Event) => {
    const input = event.target as HTMLInputElement;
    arrTag = sanitizeTagInput(input.value);
  };

  const loadArrInstances = async () => {
    const services = await get_api<Record<string, any>>(
      "/api/settings/services",
    );
    radarrInstances = services.radarr?.instances ?? [];
    sonarrInstances = services.sonarr?.instances ?? [];
    // Counted across every media server type, not just the one that is main:
    // it is what decides whether a bare library name is ambiguous.
    mediaServerCount = MEDIA_SERVERS.reduce(
      (total, serverKey) =>
        total + (services[serverKey]?.instances?.length ?? 0),
      0,
    );
  };

  const save = async () => {
    saving = true;
    try {
      const autoDeleteDelay = parseAutoDeleteDelay(autoDeleteDelayDays);
      if (
        autoDeleteEnabled &&
        autoDeleteDelay !== null &&
        (!Number.isInteger(autoDeleteDelay) ||
          autoDeleteDelay < 0 ||
          autoDeleteDelay > 3650)
      ) {
        toast.error("Auto-delete delay must be a whole number from 0 to 3650");
        return;
      }
      if (
        outcome === "candidate" &&
        arrAction === "change_quality_profile" &&
        qualityProfileId == null
      ) {
        toast.error("Pick the quality profile to switch matching media onto");
        return;
      }
      await onSave({
        name: name.trim(),
        description: description.trim() || null,
        enabled,
        media_type: selectedMediaType,
        target_scope: targetScope,
        definition,
        action: {
          outcome,
          candidate: outcome === "candidate",
          tag_enabled: outcome === "candidate" ? tagEnabled : false,
          arr_tag: outcome === "candidate" ? normalizedTag : null,
          arr_action: outcome === "candidate" ? arrAction : "delete",
          quality_profile_id:
            outcome === "candidate" && arrAction === "change_quality_profile"
              ? qualityProfileId
              : null,
          trigger_search:
            outcome === "candidate" && arrAction === "change_quality_profile"
              ? triggerSearch
              : false,
          media_server_action:
            outcome === "candidate" && arrAction !== "change_quality_profile"
              ? "delete"
              : null,
          auto_delete_enabled:
            outcome === "candidate" ? autoDeleteEnabled : false,
          auto_delete_delay_days:
            outcome === "candidate" && autoDeleteEnabled
              ? autoDeleteDelay
              : null,
          move_instead_of_delete:
            outcome === "candidate" ? moveInsteadOfDelete : false,
          radarr_service_config_id:
            outcome === "candidate" &&
            targetScope === "movie_version" &&
            radarrServiceConfigIds.length === 1
              ? radarrServiceConfigIds[0]
              : null,
          sonarr_service_config_id:
            outcome === "candidate" &&
            targetScope !== "movie_version" &&
            sonarrServiceConfigIds.length === 1
              ? sonarrServiceConfigIds[0]
              : null,
          radarr_service_config_ids:
            outcome === "candidate" && targetScope === "movie_version"
              ? radarrServiceConfigIds
              : [],
          sonarr_service_config_ids:
            outcome === "candidate" && targetScope !== "movie_version"
              ? sonarrServiceConfigIds
              : [],
        },
      });
    } finally {
      saving = false;
    }
  };

  // --- preview helpers ----
  const previewSizeLabel = (value: number | null): string =>
    formatFileSize(value);

  const fileNameFromPath = (
    path: string | null,
    fallbackFileName: string | null = null,
  ): string => {
    if (fallbackFileName && fallbackFileName.trim()) {
      return fallbackFileName.trim();
    }
    if (!path) return "Unknown file";
    const parts = path.split(/[/\\]/);
    return parts[parts.length - 1] || "Unknown file";
  };

  const previewBadges = (entry: RulePreviewEntry): string[] => {
    const badges: string[] = [];
    if (entry.season_id !== null) {
      if (entry.season_max_video_height) {
        badges.push(`${entry.season_max_video_height}p`);
      }
      if (entry.season_has_dolby_vision) badges.push("DV");
      else if (entry.season_has_hdr) badges.push("HDR");
    } else {
      if (entry.version_video_resolution) {
        badges.push(entry.version_video_resolution);
      } else if (entry.version_video_height) {
        badges.push(`${entry.version_video_height}p`);
      }
      if (entry.version_video_dolby_vision) badges.push("DV");
      else if (entry.version_video_hdr) badges.push("HDR");
      if (entry.version_video_codec_family) {
        badges.push(entry.version_video_codec_family.toUpperCase());
      }
    }
    badges.push(previewSizeLabel(entry.estimated_space_bytes));
    return badges;
  };

  const previewRuleSummary = (entry: RulePreviewEntry): string[] =>
    entry.reason_tokens.slice(0, 2);

  const previewExtraRuleCount = (entry: RulePreviewEntry): number =>
    Math.max(0, entry.reason_tokens.length - 2);

  // Requester watch state has too many moving parts to debug from a boolean,
  // so each matching row can ask the backend to show its working. Both fields
  // are answered by the same explanation.
  const REQUESTER_HAS_WATCHED_FIELD = "seerr.requester_has_watched";
  const REQUESTER_WATCHED_AFTER_REQUEST_FIELD =
    "seerr.requester_watched_after_request";
  const REQUESTER_WATCH_FIELDS = [
    REQUESTER_HAS_WATCHED_FIELD,
    REQUESTER_WATCHED_AFTER_REQUEST_FIELD,
  ];

  const ruleUsesRequesterWatch = $derived.by(() => {
    const serialized = JSON.stringify(definition.root);
    return REQUESTER_WATCH_FIELDS.some((field) => serialized.includes(field));
  });

  // The explanation answers both halves whichever one the rule asked for, so
  // track which half is in play and stop the other from reading like a verdict
  // this rule acted on. Read from the previewed rule, since the explanation
  // describes that match rather than any edit made since.
  const requesterWatchFieldsUsed = $derived.by(() => {
    const serialized = JSON.stringify(
      (previewSnapshot?.definition ?? definition).root,
    );
    const hasWatched = serialized.includes(REQUESTER_HAS_WATCHED_FIELD);
    const afterRequest = serialized.includes(
      REQUESTER_WATCHED_AFTER_REQUEST_FIELD,
    );
    // Finding neither means we cannot tell which half matters, so leave both
    // reading normally rather than greying out the answer being looked for.
    if (!hasWatched && !afterRequest) {
      return { hasWatched: true, afterRequest: true };
    }
    return { hasWatched, afterRequest };
  });

  // Watching something before requesting it only counts against the item when
  // the rule asks the gated question and settings still enforce the gate.
  const requestDateGateInPlay = $derived(
    requesterWatchFieldsUsed.afterRequest &&
      explainData !== null &&
      !explainData.request_date_gate_ignored,
  );

  const explainMoment = (value: string | null): string => {
    if (!value) return "unknown";
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
  };

  const explainScopeFor = (entry: RulePreviewEntry): string => {
    if (entry.episode_id !== null) return "episode";
    if (entry.season_id !== null) return "season";
    if (entry.media_type === "series") return "series";
    return "movie_version";
  };

  const openRequesterWatchExplain = async (entry: RulePreviewEntry) => {
    if (entry.tmdb_id === null) return;
    explainDialogOpen = true;
    explainLoading = true;
    explainError = null;
    explainData = null;
    const params = new URLSearchParams({
      media_type: entry.media_type === "series" ? "series" : "movie",
      tmdb_id: String(entry.tmdb_id),
      target_scope: explainScopeFor(entry),
    });
    if (entry.season_number !== null && entry.season_number !== undefined) {
      params.set("season_number", String(entry.season_number));
    }
    if (entry.episode_number !== null && entry.episode_number !== undefined) {
      params.set("episode_number", String(entry.episode_number));
    }
    try {
      explainData = await get_api<RequesterWatchExplain>(
        `/api/rules/requester-watch-explain?${params.toString()}`,
      );
    } catch (error) {
      explainError =
        error instanceof Error ? error.message : "Failed to load explanation";
    } finally {
      explainLoading = false;
    }
  };

  const buildPreviewSnapshot = () => ({
    name: name.trim() || null,
    media_type: selectedMediaType,
    target_scope: targetScope,
    definition: cloneDefinition(definition),
    outcome,
    per_page: PREVIEW_PER_PAGE,
  });

  const loadPreviewPage = async (page: number, openDialog = true) => {
    const snapshot = page === 1 ? buildPreviewSnapshot() : previewSnapshot;
    if (!snapshot) return;
    previewLoading = true;
    previewError = "";
    if (page === 1) previewData = null;
    if (openDialog) previewDialogOpen = true;
    try {
      previewData = await post_api<PaginatedRulePreviewResponse>(
        "/api/rules/preview",
        {
          ...snapshot,
          page,
        },
      );
      previewSnapshot = snapshot;
    } catch (e: any) {
      previewData = null;
      previewError = e.message ?? "Failed to preview rule matches.";
    } finally {
      previewLoading = false;
    }
  };
  // --- preview helpers ----

  // "Ignore User Favorites" removes favorited items before any rule runs, so
  // favorite conditions in a cleanup rule silently never see them.
  let favoritesIgnore = $state<{
    allUsers: boolean;
    usernames: string[];
  } | null>(null);
  const loadFavoritesIgnore = async () => {
    try {
      const settings = await get_api<GeneralSettings>("/api/settings/general");
      favoritesIgnore = settings.favorites_ignore_enabled
        ? {
            allUsers: settings.favorites_protect_all_users,
            usernames: settings.favorites_usernames ?? [],
          }
        : null;
    } catch {
      // only feeds an advisory notice; the rule editor works without it
      favoritesIgnore = null;
    }
  };
  const usesFavoritesField = (node: RuleNode): boolean =>
    node.enabled !== false &&
    (node.type === "group"
      ? node.children.some(usesFavoritesField)
      : node.field.startsWith("favorites."));
  const showFavoritesIgnoreWarning = $derived(
    favoritesIgnore !== null &&
      outcome !== "protect" &&
      (favoritesIgnore.allUsers || favoritesIgnore.usernames.length > 0) &&
      usesFavoritesField(definition.root),
  );

  onMount(() => {
    loadArrInstances();
    loadFavoritesIgnore();
    return guardUnsavedChanges(() => hasUnsavedChanges, confirmDiscard);
  });
</script>

<div class="space-y-6">
  <div class="flex flex-col md:flex-row items-center justify-between gap-3">
    <div class="flex items-center gap-3">
      <Button
        variant="ghost"
        size="icon"
        onclick={cancel}
        aria-label="Back to rules"
        title="Back to rules"
      >
        <ArrowLeft class="size-5 text-primary" />
      </Button>
      <div>
        <h2 class="text-xl font-semibold text-foreground">
          {(mode ?? (initialRule ? "edit" : "create")) === "edit"
            ? "Edit Rule"
            : "New Rule"}
        </h2>
        <p class="text-sm text-muted-foreground">
          Build nested AND/OR rules for cleanup candidates or automated
          protections.
        </p>
      </div>
    </div>
    <div class="flex flex-wrap items-center justify-end gap-2">
      <Button
        type="button"
        variant="outline"
        disabled={!canPreviewRule}
        onclick={() => {
          ruleCheckSnapshot = buildPreviewSnapshot();
          ruleCheckOpen = true;
        }}
      >
        Why doesn’t this match?
      </Button>
      <Button
        type="button"
        variant="secondary"
        onclick={() => void loadPreviewPage(1)}
        disabled={previewLoading || !canPreviewRule}
      >
        {#if previewLoading}
          <Eye class="size-4 animate-spin" /> Previewing...
        {:else}
          <Eye class="size-4" /> Preview Matches
        {/if}
      </Button>
      <Button onclick={save} disabled={saving || !canSaveRule} class="gap-2 ">
        <Save class="size-4" />
        {saving ? "Saving..." : "Save Rule"}
      </Button>
    </div>
  </div>

  {#if presetTitle}
    <Notice type="info" title={`Draft from ${presetTitle}`}>
      Edit the conditions and outcome, then preview matches before saving.
      {#if outcome === "protect"}
        Enabling the rule creates protections for matching media on the next
        scan.
      {:else if outcome === "match"}
        Enabling the rule lets scripts read its matches through the API.
      {:else}
        Enabling the rule generates candidates; automatic deletion is a separate
        setting.
      {/if}
      Saving creates an independent rule that future preset updates will not change.
    </Notice>
  {/if}

  <div class="flex flex-col gap-4 rounded-lg border border-border bg-card p-5">
    <!-- toggle -->
    <div class="flex items-end justify-start gap-3">
      <span class="text-sm font-medium text-foreground">Enabled</span>
      <Switch
        checked={enabled}
        onCheckedChange={(value) => (enabled = value)}
      />
    </div>

    <div class="flex flex-col md:flex-row space-x-2 space-y-2">
      <!-- name -->
      <div class="space-y-2 w-full">
        <Label
          for="rule-name"
          class="block text-sm font-medium text-foreground"
        >
          Name
        </Label>
        <Input
          id="rule-name"
          class="input-hover-el text-foreground"
          bind:value={name}
          placeholder="Rule name"
        />
      </div>

      <!-- target -->
      <div class="space-y-2 w-full">
        <Label class="text-sm font-medium text-foreground">Target</Label>
        <Select.Root
          type="single"
          value={targetScope}
          onValueChange={(value) => {
            if (
              value === "movie_version" ||
              value === "series" ||
              value === "season" ||
              value === "episode"
            ) {
              targetScope = value;
            }
          }}
        >
          <Select.Trigger class="w-full flex-10 bg-card text-card-foreground ">
            {targetScope === "movie_version"
              ? "Movie version"
              : targetScope === "series"
                ? "Series"
                : targetScope === "season"
                  ? "Season"
                  : "Episode"}
          </Select.Trigger>
          <Select.Content>
            <Select.Item value="movie_version" label="Movie version">
              Movie version
            </Select.Item>
            <Select.Item value="series" label="Series">Series</Select.Item>
            <Select.Item value="season" label="Season">Season</Select.Item>
            <Select.Item value="episode" label="Episode">Episode</Select.Item>
          </Select.Content>
        </Select.Root>
      </div>
    </div>

    <div class="space-y-2">
      <Label
        for="rule-description"
        class="block text-sm font-medium text-foreground"
      >
        Description <span class="font-normal text-muted-foreground">
          (optional)
        </span>
      </Label>
      <Textarea
        id="rule-description"
        class="input-hover-el text-foreground"
        bind:value={description}
        placeholder="Describe what this rule is for"
      />
    </div>

    <div class="space-y-2">
      <Label class="text-sm font-medium text-foreground">Outcome</Label>
      <Select.Root
        type="single"
        value={outcome}
        onValueChange={(value) => {
          if (value === "candidate" || value === "protect" || value === "match")
            outcome = value;
        }}
      >
        <Select.Trigger class="w-full bg-card text-card-foreground ">
          {outcome === "protect"
            ? "Create automated protection"
            : outcome === "match"
              ? "Match only"
              : "Create cleanup candidate"}
        </Select.Trigger>
        <Select.Content>
          <Select.Item value="candidate" label="Create cleanup candidate">
            Create cleanup candidate
          </Select.Item>
          <Select.Item value="protect" label="Create automated protection">
            Create automated protection
          </Select.Item>
          <Select.Item value="match" label="Match only">Match only</Select.Item>
        </Select.Content>
      </Select.Root>
      <p class="text-xs text-muted-foreground">
        {outcome === "protect"
          ? "Matching items are protected on each cleanup scan. Protection always takes precedence over candidate rules."
          : outcome === "match"
            ? "Evaluated only when requested through the API (rules:read). Takes no action."
            : "Matching items become cleanup candidates and can use the configured Arr action."}
      </p>

      {#if outcome === "protect"}
        <Notice type="info" title="Rule-Managed Protection">
          Matching items in the selected library scope are protected
          automatically during cleanup scans. These protections are read-only on
          the Protected page and are removed when the rule no longer matches.
        </Notice>
      {/if}
    </div>
  </div>

  <div class="rounded-lg border border-border bg-card p-6 space-y-5">
    <div>
      <h3 class="font-semibold text-foreground">Conditions</h3>
      <p class="text-sm text-muted-foreground">
        Groups can be nested to combine broad filters with precise media-info
        checks.
      </p>
      <p class="text-xs text-muted-foreground mt-1">
        Up to 10 groups total are supported per rule, with up to 4 levels of
        nesting.
      </p>
      <p class="text-xs text-muted-foreground mt-1">
        Add a <strong>Library</strong> condition to limit this rule to specific
        libraries. Without one, it applies to every library.
        {#if qualifyLibraries}
          Libraries come from the main media server. Linked servers contribute
          watch data, not library contents.
        {/if}
      </p>
      {#if !hasValidConditions(definition.root)}
        <p class="text-xs text-amber-500 mt-1">
          Add at least one complete condition before saving.
        </p>
      {/if}
    </div>
    <div class="max-w-sm space-y-2">
      <Label for="rule-watch-history" class="text-sm font-medium">
        Watch history
      </Label>
      <Select.Root
        type="single"
        value={definition.watch_history ?? "current_copy"}
        onValueChange={(value) => {
          definition.watch_history =
            value === "any_copy" ? "any_copy" : "current_copy";
        }}
      >
        <Select.Trigger id="rule-watch-history" class="w-full bg-card">
          {definition.watch_history === "any_copy"
            ? "Any copy"
            : "Current copy"}
        </Select.Trigger>
        <Select.Content>
          <Select.Item value="current_copy" label="Current copy">
            Current copy
          </Select.Item>
          <Select.Item value="any_copy" label="Any copy">Any copy</Select.Item>
        </Select.Content>
      </Select.Root>
      <p class="text-xs text-muted-foreground">
        Any copy includes watches recorded before a file was re-added or the
        library was rebuilt.
      </p>
    </div>
    {#if showFavoritesIgnoreWarning && favoritesIgnore}
      <Notice type="warning" title="Ignore User Favorites is on">
        {#if favoritesIgnore.allUsers}
          Items any user favorited or watchlisted are removed before rules run,
          so this rule's favorite conditions can't match them.
        {:else}
          Items favorited or watchlisted by {favoritesIgnore.usernames.join(
            ", ",
          )} are removed before rules run, so this rule's favorite conditions can't
          match them.
        {/if}
        Change this under
        <strong>Settings → General → Ignore User Favorites</strong>. Turning it
        off lets every rule match favorites, so add
        <strong>Favorite/watchlist users does not exist</strong> to rules that should
        keep skipping them.
      </Notice>
    {/if}
    <div class="rounded-lg border border-border/60 bg-muted/20 p-2 md:p-5">
      <RuleNodeEditor
        node={definition.root}
        {targetScope}
        pathPickerMediaType={selectedMediaType}
        pathPickerLibraryIds={selectedPathScopeLibraryIds}
        libraries={scopeLibraries}
        {qualifyLibraries}
        onChange={() => (definition = { ...definition })}
      />
    </div>
  </div>

  {#if outcome === "candidate"}
    <div class="rounded-lg border border-border bg-card p-5 space-y-3">
      <div>
        <div class="flex items-center justify-between gap-3">
          <h3 class="font-semibold text-foreground">Automatic Deletion</h3>
          <Switch id="autoDeleteEnabled" bind:checked={autoDeleteEnabled} />
        </div>
        <p class="mt-1 text-sm text-muted-foreground">
          Enable this rule's candidates to be deleted by the scheduled
          <code>Delete Cleanup Candidates</code> task after their review period.
        </p>
      </div>
      {#if autoDeleteEnabled}
        <div class="space-y-2">
          <Label for="autoDeleteDelayDays" class="text-sm text-foreground">
            Delay in days
          </Label>
          <Input
            id="autoDeleteDelayDays"
            type="number"
            min="0"
            max="3650"
            step="1"
            bind:value={autoDeleteDelayDays}
            placeholder="Use default review period"
            class="max-w-xs"
          />
          <p class="text-xs text-muted-foreground">
            Leave blank to inherit the default {targetScope === "movie_version"
              ? "movie"
              : "TV"} review period. Use 0 for immediate eligibility. If multiple
            auto-delete-enabled rules match, the longest delay wins.
          </p>
        </div>
      {:else}
        <p class="text-xs text-muted-foreground">
          Matching candidates will appear in Candidates and Leaving Soon, but
          scheduled auto-delete will skip them until this rule is opted in.
        </p>
      {/if}
    </div>

    <div class="rounded-lg border border-border bg-card p-5 space-y-3">
      <div class="flex items-center justify-between gap-3">
        <div>
          <h3 class="font-semibold text-foreground">Move Instead of Delete</h3>
          <p class="mt-1 text-sm text-muted-foreground">
            Move this rule's candidates to the configured destination folder
            when a delete action runs. If disabled, delete actions remove files.
          </p>
        </div>
        <Switch id="moveInsteadOfDelete" bind:checked={moveInsteadOfDelete} />
      </div>
      <p class="text-xs text-muted-foreground">
        Destination folders are configured in General Settings. If multiple
        matched rules disagree, move wins over delete.
      </p>
    </div>

    <div class="rounded-lg border border-border bg-card p-5 space-y-4">
      <div>
        <h3 class="font-semibold text-foreground flex items-center gap-2">
          {#if selectedArrName === "Radarr"}
            <RadarrSVG class="size-4 inline" /> Radarr Configuration
          {:else if selectedArrName === "Sonarr"}
            <SonarrSVG class="size-4 inline" /> Sonarr Configuration
          {/if}
        </h3>
        <p class="mt-1 text-sm text-muted-foreground">
          Select instances for Arr tag conditions, managed tags, and ARR
          actions. With none selected, tag conditions use tags from all
          instances and deletion follows automatic path-based routing.
        </p>
      </div>

      <!-- instance -->
      <div class="space-y-2">
        <Label class="text-sm font-medium text-foreground">
          {selectedArrName} Instances
        </Label>
        <div class="grid gap-2 sm:grid-cols-2">
          {#each selectedArrInstances as instance}
            <Label
              class="flex items-center gap-2 rounded-md border border-border bg-background/40 p-3 text-sm
                text-foreground {instance.enabled ? '' : 'opacity-60'}"
            >
              <Checkbox
                checked={selectedArrConfigIds.includes(instance.id)}
                onCheckedChange={(checked) =>
                  toggleArrInstance(instance.id, checked === true)}
              />
              <span class="font-medium">
                {instance.name}{instance.enabled ? "" : " (disabled)"}
              </span>
            </Label>
          {/each}
        </div>
        {#if selectedArrInstances.length === 0}
          <p class="text-xs text-muted-foreground">
            No configured {selectedArrName} instances are available.
          </p>
        {:else if selectedArrConfigIds.length === 0}
          <p class="text-xs text-muted-foreground">
            Automatic routing is enabled; managed ARR tagging is disabled for
            this rule.
          </p>
        {/if}
      </div>

      {#if selectedArrConfigIds.length > 0}
        <!-- re-key the action control when the selected instance set changes -->
        <div class="space-y-2">
          <Label class="text-sm font-medium text-foreground">Action</Label>
          {#key `${targetScope}-${selectedArrConfigIds.join(",")}`}
            <Select.Root
              type="single"
              value={arrAction}
              onValueChange={(value) => {
                const next = ARR_ACTIONS.find((item) => item === value);
                if (!next) return;
                if (
                  next === "change_quality_profile" &&
                  !profileChangeSelectable
                )
                  return;
                setArrAction(next);
              }}
            >
              <Select.Trigger
                class="w-full min-h-9 data-[size=default]:h-auto whitespace-normal text-left bg-card text-card-foreground "
              >
                {arrActionLabel(arrAction)}
              </Select.Trigger>
              <Select.Content class="max-w-[calc(100vw-2rem)]">
                <Select.Item value="delete" label="Delete">Delete</Select.Item>
                <Select.Item value="unmonitor" label="Unmonitor + Delete File">
                  Unmonitor + Delete File
                </Select.Item>
                {#if targetScope === "season"}
                  <Select.Item
                    value="unmonitor_delete_monitor_new_seasons"
                    label={arrActionLabel(
                      "unmonitor_delete_monitor_new_seasons",
                    )}
                  >
                    {arrActionLabel("unmonitor_delete_monitor_new_seasons")}
                  </Select.Item>
                {/if}
                {#if targetScope === "season" || targetScope === "movie_version"}
                  <Select.Item
                    value="unmonitor_delete_list_exclusion"
                    label={arrActionLabel("unmonitor_delete_list_exclusion")}
                  >
                    {arrActionLabel("unmonitor_delete_list_exclusion")}
                  </Select.Item>
                {/if}
                {#if targetScope === "season"}
                  <Select.Item
                    value="unmonitor_delete_monitor_or_exclude"
                    label={arrActionLabel(
                      "unmonitor_delete_monitor_or_exclude",
                    )}
                  >
                    {arrActionLabel("unmonitor_delete_monitor_or_exclude")}
                  </Select.Item>
                {/if}
                <Select.Item
                  value="unmonitor_only"
                  label="Unmonitor Only (Keep File)"
                >
                  Unmonitor Only (Keep File)
                </Select.Item>
                {#if profileChangeSelectable}
                  <Select.Item
                    value="change_quality_profile"
                    label="Change Quality Profile"
                  >
                    Change Quality Profile
                  </Select.Item>
                {/if}
              </Select.Content>
            </Select.Root>
          {/key}
          {#if !profileChangeSelectable}
            <p class="text-xs text-muted-foreground">
              {#if !profileChangeAllowed}
                Changing the quality profile is available on movie and
                whole-series rules only, because a Sonarr quality profile
                applies to every season of a series.
              {:else}
                Select exactly one {selectedArrName} instance to switch matching media
                onto a different quality profile.
              {/if}
            </p>
          {/if}
          {#if arrAction === "change_quality_profile"}
            <div class="space-y-2 rounded-md border border-border p-3">
              <Label class="text-sm font-medium text-foreground">
                Quality profile
              </Label>
              {#if qualityProfilesLoading}
                <p class="text-xs text-muted-foreground">
                  Loading profiles from {selectedArrName}...
                </p>
              {:else}
                <Select.Root
                  type="single"
                  value={qualityProfileId != null
                    ? String(qualityProfileId)
                    : ""}
                  onValueChange={(value) => {
                    const parsed = Number(value);
                    qualityProfileId = Number.isFinite(parsed) ? parsed : null;
                  }}
                >
                  <Select.Trigger class="w-full bg-card text-card-foreground ">
                    {qualityProfiles.find(
                      (profile) => profile.id === qualityProfileId,
                    )?.name ?? "Select a profile"}
                  </Select.Trigger>
                  <Select.Content>
                    {#each qualityProfiles as profile (profile.id)}
                      <Select.Item
                        value={String(profile.id)}
                        label={profile.name}
                      >
                        {profile.name}
                      </Select.Item>
                    {/each}
                  </Select.Content>
                </Select.Root>
              {/if}
              {#if qualityProfilesError}
                <p class="text-xs text-destructive">{qualityProfilesError}</p>
              {/if}
              <div class="flex items-center justify-between pt-1">
                <div>
                  <p class="text-sm font-medium text-foreground">
                    Search after switching
                  </p>
                  <p class="text-xs text-muted-foreground">
                    Ask {selectedArrName} to look for a release matching the new profile.
                  </p>
                </div>
                <Switch bind:checked={triggerSearch} />
              </div>
            </div>
          {/if}
          {#if arrAction === "change_quality_profile"}
            <p class="text-xs text-muted-foreground">
              Nothing is deleted, moved or unmonitored. The {selectedArrName} entry
              keeps its files and moves onto the chosen profile. An item already on
              that profile is cleared from the candidate list without another search.
            </p>
          {:else if arrAction === "unmonitor"}
            <p class="text-xs text-muted-foreground">
              Files are deleted from disk but the entry remains in {selectedArrName}
              as unmonitored. Requires filesystem access on the Reclaimerr host.
            </p>
          {:else if arrAction === "unmonitor_delete_monitor_new_seasons"}
            <p class="text-xs text-muted-foreground">
              Unmonitors the removed season and keeps the show in Sonarr. When
              the latest known regular season is deleted or moved, enables
              series monitoring and Monitor New Seasons. Announced seasons
              count; specials do not. Other seasons keep their monitoring
              settings. Requires an available Sonarr instance.
            </p>
          {:else if arrAction === "unmonitor_delete_list_exclusion" || arrAction === "unmonitor_delete_monitor_or_exclude"}
            <p class="text-xs text-muted-foreground">
              Keeps the entry in {selectedArrName} after removing files.
              {#if targetScope === "season"}
                Adds a list exclusion only when Sonarr reports the show as ended
                and the removed season is the latest known regular season.
                Announced seasons count; specials do not.
                {#if arrAction === "unmonitor_delete_monitor_or_exclude"}
                  Otherwise, enables series and new-season monitoring only when
                  the latest regular season is removed. The ended branch takes
                  precedence.
                {/if}
              {:else}
                Unmonitors the movie and adds an import list exclusion after
                file removal. Requires filesystem access on the Reclaimerr host.
              {/if}
              Applies to deletion and moves. Requires an available {selectedArrName}
              instance.
            </p>
          {:else if arrAction === "unmonitor_only"}
            <p class="text-xs text-muted-foreground">
              The entry is set to unmonitored in {selectedArrName} and nothing is
              deleted - files are left on disk for manual review later.
            </p>
          {:else}
            <p class="text-xs text-muted-foreground">
              The {selectedArrName} entry and its files are fully removed.
            </p>
          {/if}
        </div>

        <!-- managed tag toggle -->
        <div class="space-y-3">
          <div class="flex items-center justify-between">
            <div>
              <p class="text-sm font-medium text-foreground">Managed Tag</p>
              <p class="text-xs text-muted-foreground">
                Apply a tag in {selectedArrName} to matched items.
              </p>
            </div>
            <Switch
              checked={tagEnabled}
              onCheckedChange={(value) => (tagEnabled = value)}
            />
          </div>

          {#if tagEnabled}
            <div class="space-y-1">
              <Input
                class="input-hover-el text-foreground"
                bind:value={arrTag}
                placeholder="rec-custom-tag"
                max={25}
                oninput={handleTagInput}
              />
              <p class="text-xs text-muted-foreground">
                Will be saved as {normalizedTag}
              </p>
            </div>
          {/if}
        </div>
      {/if}
    </div>
  {/if}
</div>

{#if ruleCheckOpen && ruleCheckSnapshot}
  <RuleExplainDialog bind:open={ruleCheckOpen} snapshot={ruleCheckSnapshot} />
{/if}

<!-- preview dialog -->
<Dialog.Root bind:open={previewDialogOpen}>
  <Dialog.Content
    onInteractOutside={(e) => {
      e.preventDefault(); // prevent clicking out of preview without hitting X
    }}
    class="w-full sm:max-w-4xl overflow-hidden bg-card text-card-foreground"
  >
    <Dialog.Header>
      <Dialog.Title>Preview Matches</Dialog.Title>
      <Dialog.Description>
        {outcome === "protect"
          ? "Dry run only. Previewing does not save the rule or create protections."
          : outcome === "match"
            ? "Dry run only. Previewing does not save the rule."
            : "Dry run only. Previewing does not save the rule or create cleanup candidates."}
      </Dialog.Description>
    </Dialog.Header>

    <div class="space-y-4">
      <div class="flex flex-col sm:flex-row items-center justify-between gap-3">
        <div class="text-sm text-muted-foreground">
          {#if previewData}
            <strong>{previewData.total}</strong> matching item{previewData.total ===
            1
              ? ""
              : "s"}

            <!-- preview data -->
            {#if previewData.metadata}
              <div class="mt-1 text-xs text-muted-foreground italic">
                Evaluated <strong>
                  {previewData.metadata.source_media_count}
                </strong>
                active source item{previewData.metadata.source_media_count === 1
                  ? ""
                  : "s"} before applying library scope and other rule conditions.
                {#if previewData.metadata.skipped_favorites_count > 0 || previewData.metadata.skipped_protected_count > 0}
                  Excluded
                  {#if previewData.metadata.skipped_favorites_count > 0}
                    {" "}
                    <strong>
                      {previewData.metadata.skipped_favorites_count}
                    </strong>
                    favorite{previewData.metadata.skipped_favorites_count === 1
                      ? ""
                      : "s"}
                  {/if}
                  {#if previewData.metadata.skipped_favorites_count > 0 && previewData.metadata.skipped_protected_count > 0}
                    {" "}
                    and
                  {/if}
                  {#if previewData.metadata.skipped_protected_count > 0}
                    {" "}
                    <strong>
                      {previewData.metadata.skipped_protected_count}
                    </strong>
                    protected item{previewData.metadata
                      .skipped_protected_count === 1
                      ? ""
                      : "s"}
                  {/if}
                {/if}
              </div>
            {/if}
          {:else}
            No preview loaded.
          {/if}
        </div>
        {#if previewData && previewData.total_pages > 1}
          <CompactPagination
            currentPage={previewData.page}
            totalPages={previewData.total_pages}
            onPageChange={(page) => void loadPreviewPage(page, false)}
          />
        {/if}
      </div>
      {#if previewData?.metadata && previewData.metadata.seerr_unavailable}
        {@const unavailableInstances =
          previewData.metadata.seerr_unavailable_instances ?? []}
        <Notice type="warning" title="Seerr Data Unavailable">
          {#if unavailableInstances.length > 0}
            {unavailableInstances.join(", ")} could not be read. Every Seerr condition
            is answered from all configured instances at once, so one of them being
            unreachable makes the whole answer unknown rather than partly right.
          {:else}
            Seerr request data could not be loaded, so every Seerr condition was
            unknown and matched nothing.
          {/if}
          This preview is not a reliable answer.
          {#if previewData.metadata.seerr_error}
            {previewData.metadata.seerr_error}
          {/if}
        </Notice>
      {/if}
      {#if previewData?.metadata && previewData.metadata.requester_watch_unavailable_count > 0}
        <Notice type="warning" title="Requester Watch State Unavailable">
          {previewData.metadata.requester_watch_unavailable_count} item{previewData
            .metadata.requester_watch_unavailable_count === 1
            ? ""
            : "s"} sit on a media server whose watch state could not be read, so
          <strong>Seerr requester has watched</strong> is unknown for them and matched
          neither true nor false. Run a media sync or check that server before relying
          on this rule.
        </Notice>
      {/if}
      {#if previewData?.metadata && previewData.metadata.watch_completion_unavailable_count > 0}
        <Notice type="warning" title="Watch Completion Unavailable">
          {previewData.metadata.watch_completion_unavailable_count} item{previewData
            .metadata.watch_completion_unavailable_count === 1
            ? ""
            : "s"} sit on a media server whose watch state could not be read, so
          <strong>Fully watched by users</strong> and
          <strong>Partial viewers in this or earlier seasons</strong> are
          unknown for them and matched neither <em>matches any</em> nor
          <em>matches none</em>. Run a media sync or check that server before
          relying on this rule.
        </Notice>
      {/if}
      {#if previewData?.metadata && previewData.metadata.sonarr_unavailable_count > 0}
        <Notice type="warning" title="Sonarr Data Unavailable">
          Sonarr rule data could not be evaluated for
          {previewData.metadata.sonarr_unavailable_count}
          series. Those unknown values did not match.
          {#if previewData.metadata.sonarr_error}
            {previewData.metadata.sonarr_error}
          {/if}
        </Notice>
      {/if}
      {#if previewData?.metadata && previewData.metadata.season_inventory_unavailable_count > 0}
        <Notice type="warning" title="Season Inventory Unavailable">
          The current rule required Sonarr's episode inventory, but it was
          unavailable for
          {previewData.metadata.season_inventory_unavailable_count}
          evaluated item{previewData.metadata
            .season_inventory_unavailable_count === 1
            ? ""
            : "s"}. Only those were treated as unknown and did not match. Run
          Sync Media to refresh the inventory.
          {#if previewData.metadata.season_inventory_unavailable_examples.length > 0}
            Examples:
            {previewData.metadata.season_inventory_unavailable_examples.join(
              ", ",
            )}.
          {/if}
        </Notice>
      {/if}
      {#if previewData?.metadata && previewData.metadata.playback_unavailable_count > 0}
        <Notice type="warning" title="Playback Coverage">
          Of the active source items, playback data could not be observed for
          {previewData.metadata.playback_unavailable_count}
          media target{previewData.metadata.playback_unavailable_count === 1
            ? ""
            : "s"}. These are unknown values and match neither true nor false.
          {#if previewData.metadata.playback_error}
            {previewData.metadata.playback_error}
          {/if}
        </Notice>
      {/if}
      <div class="h-[55vh] overflow-y-auto overflow-x-hidden pr-2">
        {#if previewError}
          <Notice type="error" title="Preview Failed">
            {previewError}
          </Notice>
        {:else if previewLoading}
          <div class="flex justify-center items-center py-20">
            <Spinner class="size-12 text-primary" />
          </div>
        {:else if previewData && previewData.items.length === 0}
          <div
            class="rounded-md border border-border bg-muted/20 p-6 text-sm text-muted-foreground"
          >
            No matching items for the current preview.
          </div>
        {:else if previewData}
          <div class="space-y-3 pr-1">
            {#each previewData.items as entry, index (`${entry.media_type}-${entry.media_id}-${entry.movie_version_id ?? "base"}-${entry.season_id ?? "none"}-${index}`)}
              {@const previewRules = previewRuleSummary(entry)}
              {@const extraRuleCount = previewExtraRuleCount(entry)}
              <div class="rounded-lg border border-border bg-muted/20 p-4">
                <div class="flex gap-3">
                  <PosterThumb
                    mediaType={entry.media_type}
                    posterUrl={entry.poster_url}
                  />
                  <div class="min-w-0 flex-1 space-y-2">
                    <div
                      class="flex flex-wrap items-start justify-between gap-2"
                    >
                      <div class="min-w-0">
                        <div class="text-sm font-medium text-foreground">
                          <span class="break-all">{entry.media_title}</span>
                          {#if entry.media_year}
                            <span class="text-muted-foreground">
                              ({entry.media_year})
                            </span>
                          {/if}
                        </div>
                        <div class="mt-1 flex flex-wrap items-center gap-2">
                          <MediaTypeBadge mediaType={entry.media_type} />
                          {#if entry.episode_id !== null}
                            <span class="text-xs text-muted-foreground">
                              S{String(entry.season_number ?? 0).padStart(
                                2,
                                "0",
                              )}E{String(entry.episode_number ?? 0).padStart(
                                2,
                                "0",
                              )}
                              {#if entry.episode_name}
                                "{entry.episode_name}"
                              {/if}
                            </span>
                          {:else if entry.season_id !== null}
                            <span class="text-xs text-muted-foreground">
                              Season {entry.season_number ?? "?"}
                            </span>
                          {:else if entry.movie_version_id !== null}
                            <span
                              class="text-xs text-muted-foreground break-all"
                            >
                              {fileNameFromPath(
                                entry.version_path,
                                entry.version_file_name,
                              )}
                            </span>
                          {/if}
                        </div>
                      </div>
                    </div>

                    <div class="flex flex-wrap gap-1.5">
                      {#each previewBadges(entry) as badge}
                        <span
                          class="text-xs leading-5 px-2 rounded-2xl border border-border bg-card text-foreground"
                        >
                          {badge}
                        </span>
                      {/each}
                    </div>

                    <div class="flex flex-wrap gap-1.5">
                      {#each previewRules as rule}
                        <span
                          class="text-xs leading-5 px-2 rounded-2xl border border-border bg-card text-foreground"
                        >
                          {rule}
                        </span>
                      {/each}
                      {#if extraRuleCount > 0}
                        <span
                          class="text-xs leading-5 px-2 rounded-full border border-border bg-card text-muted-foreground"
                        >
                          +{extraRuleCount} more
                        </span>
                      {/if}
                      {#if ruleUsesRequesterWatch && entry.tmdb_id !== null}
                        <button
                          type="button"
                          class="text-xs leading-5 px-2 rounded-2xl border border-border bg-card text-muted-foreground hover:text-foreground"
                          onclick={() => void openRequesterWatchExplain(entry)}
                        >
                          Why?
                        </button>
                      {/if}
                    </div>
                  </div>
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    </div>
  </Dialog.Content>
</Dialog.Root>

<!-- requester watch explanation dialog -->
<Dialog.Root bind:open={explainDialogOpen}>
  <Dialog.Content
    class="bg-card border border-border rounded-lg p-6 max-w-3xl w-full text-foreground max-h-[85vh] overflow-y-auto"
  >
    <Dialog.Header>
      <Dialog.Title class="text-xl font-semibold text-foreground mb-1">
        Seerr Requester Watch State
      </Dialog.Title>
      <Dialog.Description class="text-sm text-muted-foreground">
        Every identity tried and every completed watch found for this item.
      </Dialog.Description>
    </Dialog.Header>

    {#if explainLoading}
      <div class="py-8 text-center text-sm text-muted-foreground">
        Loading explanation...
      </div>
    {:else if explainError}
      <Notice type="error" title="Could Not Explain">{explainError}</Notice>
    {:else if explainData}
      <div class="space-y-4 text-sm">
        <div class="rounded-md border border-border bg-muted/20 p-3">
          <div class="font-medium">
            {explainData.title ?? `TMDB ${explainData.tmdb_id}`}
            <span class="text-muted-foreground">
              ({explainData.target_scope}{explainData.season_number !== null
                ? ` S${explainData.season_number}`
                : ""}{explainData.episode_number !== null
                ? `E${explainData.episode_number}`
                : ""})
            </span>
          </div>
          <div
            class="mt-1 {requesterWatchFieldsUsed.hasWatched
              ? ''
              : 'text-muted-foreground'}"
          >
            Seerr requester has watched:
            <strong>
              {explainData.result === null
                ? "unknown"
                : explainData.result
                  ? "true"
                  : "false"}
            </strong>
            {#if !requesterWatchFieldsUsed.hasWatched}
              <span>&mdash; not used by this rule</span>
            {/if}
          </div>
          <div
            class="mt-1 {requesterWatchFieldsUsed.afterRequest
              ? ''
              : 'text-muted-foreground'}"
          >
            Seerr requester watched after requesting:
            <strong>
              {explainData.result_after_request === null
                ? "unknown"
                : explainData.result_after_request
                  ? "true"
                  : "false"}
            </strong>
            {#if !requesterWatchFieldsUsed.afterRequest}
              <span>&mdash; not used by this rule</span>
            {:else if explainData.request_date_gate_ignored}
              <span class="text-muted-foreground">
                &mdash; request dates ignored (User Signals)
              </span>
            {/if}
          </div>
          <div class="mt-1 text-muted-foreground">{explainData.reason}</div>
        </div>

        {#if explainData.unobservable_services.length > 0}
          <Notice type="warning" title="Unreadable Media Server">
            {explainData.unobservable_services.join(", ")} could not report completion
            state, so this item cannot be judged.
          </Notice>
        {/if}

        <div>
          <div class="font-medium mb-1">Requesters</div>
          {#if explainData.requesters.length === 0}
            <div class="text-muted-foreground">
              No active Seerr request records a requester for this item.
            </div>
          {:else}
            <div class="space-y-2">
              {#each explainData.requesters as requester}
                <div class="rounded-md border border-border bg-muted/20 p-3">
                  <div>
                    {requester.display_name ??
                      `User ${requester.seerr_user_id}`}
                    <span class="text-muted-foreground">
                      (id {requester.seerr_user_id}{requester.service_name
                        ? ` on ${requester.service_name}`
                        : ""})
                    </span>
                  </div>
                  <div class="mt-1 text-muted-foreground break-all">
                    Seerr identities: {requester.identity_keys.join(", ") ||
                      "none"}
                  </div>
                  <div class="mt-1 text-muted-foreground">
                    First requested: {explainMoment(requester.requested_at)}
                  </div>
                  {#each Object.entries(requester.requested_seasons) as [season, requestedAt]}
                    <div class="mt-1 text-muted-foreground">
                      Season {season} requested: {explainMoment(requestedAt)}
                    </div>
                  {/each}
                  {#each Object.entries(requester.candidate_watch_keys) as [service, keys]}
                    <div class="mt-1 text-muted-foreground break-all">
                      Names tried on {service}: {keys.join(", ") || "none"}
                    </div>
                  {/each}
                  {#if explainData.media_type === MediaType.Movie}
                    {@const summary = movieRequesterWatchSummary(
                      requester,
                      explainData.request_date_gate_ignored,
                      requesterWatchFieldsUsed.afterRequest,
                    )}
                    <div
                      class="mt-1 break-all {summary.warning
                        ? 'text-amber-500'
                        : 'text-muted-foreground'}"
                    >
                      {summary.text}
                      {#if requester.movie_watched_at !== null}
                        ({explainMoment(requester.movie_watched_at)})
                      {/if}
                    </div>
                  {:else}
                    {#if requester.missing_episodes.length > 0}
                      <div class="mt-1 break-all text-amber-500">
                        Never watched ({requester.missing_episodes.length}): {requester.missing_episodes.join(
                          ", ",
                        )}
                      </div>
                    {/if}
                    {#if requester.episodes_watched_before_request.length > 0}
                      <div
                        class="mt-1 break-all {requestDateGateInPlay
                          ? 'text-amber-500'
                          : 'text-muted-foreground'}"
                      >
                        Watched before requesting ({requester
                          .episodes_watched_before_request.length}): {requester.episodes_watched_before_request.join(
                          ", ",
                        )}
                        {#if explainData.request_date_gate_ignored}
                          &mdash; still counted
                        {:else if !requesterWatchFieldsUsed.afterRequest}
                          &mdash; not used by this rule
                        {/if}
                      </div>
                    {/if}
                    {#if explainData.expected_episodes.length > 0 && requester.missing_episodes.length === 0 && requester.episodes_watched_before_request.length === 0}
                      <div class="mt-1 text-muted-foreground">
                        Watched every required episode, after requesting it.
                      </div>
                    {/if}
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        </div>

        <div>
          <div class="font-medium mb-1">Completed watches found</div>
          {#if explainData.evidence.length === 0}
            <div class="text-muted-foreground">
              No completed playback is recorded for this item.
            </div>
          {:else}
            <div class="space-y-2">
              {#each explainData.evidence as item}
                <div class="rounded-md border border-border bg-muted/20 p-3">
                  <div class="break-all">
                    <strong>{item.watch_user_key}</strong>
                    <span class="text-muted-foreground">
                      on {item.source_service}, latest {explainMoment(
                        item.watched_at,
                      )}
                    </span>
                    {#if item.matched_requester_ids.length > 0}
                      <span class="text-muted-foreground">
                        &mdash; matched requester {item.matched_requester_ids.join(
                          ", ",
                        )}
                      </span>
                    {:else}
                      <span class="text-muted-foreground">
                        &mdash; not matched to any requester
                      </span>
                    {/if}
                  </div>
                  {#if item.episodes.length > 0}
                    <div class="mt-1 text-muted-foreground break-all">
                      {item.episodes.length} episode{item.episodes.length === 1
                        ? ""
                        : "s"}: {item.episodes.join(", ")}
                    </div>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        </div>

        {#if explainData.expected_episodes.length > 0}
          <div>
            <div class="font-medium mb-1">
              Episodes required ({explainData.expected_episodes.length})
            </div>
            <div class="text-muted-foreground break-all">
              {explainData.expected_episodes.join(", ")}
            </div>
          </div>
        {/if}
      </div>
    {/if}
  </Dialog.Content>
</Dialog.Root>
