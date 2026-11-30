import { formatFileSize, cleanResolutionString } from "$lib/utils/formatters";
import { fileNameFromPath } from "$lib/utils/candidate-rules";
import { MediaType } from "$lib/types/shared";
import type {
  ArrRef,
  CandidatePlaybackWatcher,
  CandidatePlaybackWatchers,
  ReclaimCandidateEntry,
  SeerrLink,
  SeerrRequester,
} from "$lib/types/shared";
import type { GroupRow } from "$lib/components/candidates/view-types";

export const UNKNOWN_VALUE = "Unknown";

export type CandidateOriginMetadata = {
  arrRefs: ArrRef[];
  arrTags: string[];
  seerrLinks: SeerrLink[];
  seerrRequesters: SeerrRequester[];
  playbackWatchers: CandidatePlaybackWatchers | null;
};

/** The entries of a series group whose plays do not overlap.
 *
 * A whole-series candidate already covers every season and episode, and a
 * season candidate covers its own episodes, so counting those again would
 * double their plays.
 */
const nonOverlappingSeriesEntries = (
  entries: ReclaimCandidateEntry[],
): ReclaimCandidateEntry[] => {
  const whole = entries.find(
    (entry) => entry.season_id == null && entry.episode_id == null,
  );
  if (whole) return [whole];
  const seasonIds = new Set(
    entries
      .filter((entry) => entry.episode_id == null)
      .map((entry) => entry.season_id),
  );
  return entries.filter(
    (entry) => entry.episode_id == null || !seasonIds.has(entry.season_id),
  );
};

const addCounts = (
  left: number | null,
  right: number | null,
  combine: (left: number, right: number) => number,
): number | null =>
  left == null ? right : right == null ? left : combine(left, right);

/** Merge the watchers of several candidates into one summary.
 *
 * Series entries are separate seasons or episodes, so their plays add up.
 * Movie versions share one play history, so they take the max instead.
 * Distinct users cannot be summed either way: the same person watches many
 * episodes, and unnamed users cannot be told apart across entries.
 */
export const mergePlaybackWatchers = (
  entries: ReclaimCandidateEntry[],
): CandidatePlaybackWatchers | null => {
  const isSeries = entries.some(
    (entry) => entry.media_type === MediaType.Series,
  );
  const combine = isSeries ? (a: number, b: number) => a + b : Math.max;
  const users = new Map<string, CandidatePlaybackWatcher>();
  let userCount = 0;
  let playCount = 0;
  let lastActivityAt: string | null = null;
  for (const entry of isSeries
    ? nonOverlappingSeriesEntries(entries)
    : entries) {
    const watchers = entry.playback_watchers;
    if (!watchers) continue;
    for (const user of watchers.users) {
      const key = user.name.toLocaleLowerCase();
      const existing = users.get(key);
      users.set(key, {
        name: existing?.name ?? user.name,
        play_count: addCounts(
          existing?.play_count ?? null,
          user.play_count,
          combine,
        ),
        last_activity_at: laterDate(
          existing?.last_activity_at ?? null,
          user.last_activity_at,
        ),
      });
    }
    userCount = Math.max(userCount, watchers.user_count);
    playCount = combine(playCount, watchers.play_count);
    lastActivityAt = laterDate(lastActivityAt, watchers.last_activity_at);
  }
  userCount = Math.max(userCount, users.size);
  if (userCount < 1) return null;
  return {
    user_count: userCount,
    users: [...users.values()].sort(
      (left, right) =>
        (right.play_count ?? 0) - (left.play_count ?? 0) ||
        left.name.localeCompare(right.name),
    ),
    play_count: playCount,
    last_activity_at: lastActivityAt,
  };
};

const laterDate = (
  left: string | null,
  right: string | null,
): string | null => {
  if (!left) return right;
  if (!right) return left;
  return candidateCreatedAtEpoch(right) > candidateCreatedAtEpoch(left)
    ? right
    : left;
};

export const candidateOriginMetadata = (
  entries: ReclaimCandidateEntry[],
): CandidateOriginMetadata => {
  const arrRefs = new Map<string, ArrRef>();
  const arrTags = new Set<string>();
  // Keyed by the qualified id, not the bare one: the same user number on two
  // Seerrs is two people and must not collapse into one badge.
  const seerrRequesters = new Map<string, SeerrRequester>();
  const seerrLinks = new Map<number, SeerrLink>();

  for (const entry of entries) {
    for (const ref of entry.arr_refs) {
      arrRefs.set(`${ref.service_config_id}-${ref.arr_id}`, ref);
    }
    for (const tag of entry.arr_tags) arrTags.add(tag);
    for (const requester of entry.seerr_requesters) {
      seerrRequesters.set(requester.key, requester);
    }
    for (const link of entry.seerr_links) {
      seerrLinks.set(link.service_config_id, link);
    }
  }

  return {
    arrRefs: [...arrRefs.values()],
    arrTags: [...arrTags].sort((left, right) => left.localeCompare(right)),
    seerrLinks: [...seerrLinks.values()],
    seerrRequesters: [...seerrRequesters.values()].sort((left, right) =>
      left.display_name.localeCompare(right.display_name),
    ),
    playbackWatchers: mergePlaybackWatchers(entries),
  };
};

const candidateCreatedAtEpoch = (createdAt: string): number => {
  const hasTimezone = /[zZ]|[+-]\d{2}:\d{2}$/.test(createdAt);
  const parsed = Date.parse(hasTimezone ? createdAt : `${createdAt}Z`);
  return Number.isNaN(parsed) ? Number.NEGATIVE_INFINITY : parsed;
};

/** Every candidate entry in a group, including the whole-series entry. */
export const groupEntries = (row: GroupRow): ReclaimCandidateEntry[] =>
  row.group_type === "series_seasons"
    ? row.seriesEntry
      ? [row.seriesEntry, ...row.seasons]
      : row.seasons
    : row.versions;

/**
 * The entry the group header's action buttons act on: the whole-series entry
 * when one exists, otherwise the group's only entry. Groups with several
 * scoped entries return null and keep their actions on each sub row.
 */
export const groupHeaderEntry = (
  row: GroupRow,
): ReclaimCandidateEntry | null => {
  if (row.seriesEntry) return row.seriesEntry;
  const entries = groupEntries(row);
  return entries.length === 1 ? entries[0] : null;
};

const candidateDateEpoch = (value: string): number => {
  const hasTimezone = /[zZ]|[+-]\d{2}:\d{2}$/.test(value);
  const parsed = Date.parse(hasTimezone ? value : `${value}Z`);
  return Number.isNaN(parsed) ? Number.POSITIVE_INFINITY : parsed;
};

export const newestCandidateCreatedAt = (
  entries: ReclaimCandidateEntry[],
): string | null => {
  if (entries.length === 0) return null;

  let newest = entries[0].created_at;
  let newestEpoch = candidateCreatedAtEpoch(newest);

  for (const entry of entries) {
    const epoch = candidateCreatedAtEpoch(entry.created_at);
    if (epoch > newestEpoch) {
      newest = entry.created_at;
      newestEpoch = epoch;
    }
  }

  return newest;
};

const isPressureState = (entry: ReclaimCandidateEntry): boolean =>
  entry.auto_delete_state === "waiting_for_disk_pressure" ||
  entry.auto_delete_state === "disk_pressure_paused";

export const earliestAutoDeleteEntry = (
  entries: ReclaimCandidateEntry[],
): ReclaimCandidateEntry | null => {
  const activeEntries = entries.filter(
    (entry) => entry.auto_delete_is_active || entry.scheduled_deletion_at,
  );
  if (activeEntries.length === 0) return entries[0] ?? null;

  const scheduledEntries = activeEntries.filter(
    (entry) => entry.scheduled_deletion_at || !isPressureState(entry),
  );
  const timingEntries = scheduledEntries.length
    ? scheduledEntries
    : activeEntries;
  return timingEntries.reduce((earliest, entry) =>
    candidateDateEpoch(
      entry.scheduled_deletion_at ?? entry.auto_delete_eligible_at,
    ) <
    candidateDateEpoch(
      earliest.scheduled_deletion_at ?? earliest.auto_delete_eligible_at,
    )
      ? entry
      : earliest,
  );
};

/** The group member whose delete has failed the most, or null if none have.
 *
 * A grouped card spreads `entries[0]`, so without this a failure on any other
 * member of the group would never be shown.
 */
export const worstDeleteFailureEntry = (
  entries: ReclaimCandidateEntry[],
): ReclaimCandidateEntry | null => {
  let worst: ReclaimCandidateEntry | null = null;
  for (const entry of entries) {
    if ((entry.delete_attempts ?? 0) < 1) continue;
    if (!worst || (entry.delete_attempts ?? 0) > (worst.delete_attempts ?? 0)) {
      worst = entry;
    }
  }
  return worst;
};

const autoDeleteReviewPeriodLabel = (delayDays: number): string =>
  delayDays === 0 ? "no review period" : `${delayDays}-day review period`;

export const candidateAutoDeleteLabel = (
  entry: ReclaimCandidateEntry,
  formatDate: (value: string) => string,
): string => {
  if (entry.scheduled_deletion_at) {
    return `Manually scheduled for ${formatDate(entry.scheduled_deletion_at)}`;
  }
  if (entry.auto_delete_state === "canceled") {
    return "Auto-delete canceled";
  }
  if (!entry.auto_delete_is_active) {
    return "Not enabled for matched rule(s)";
  }
  if (entry.auto_delete_state === "postponed") {
    return `Postponed until ${formatDate(entry.auto_delete_eligible_at)}`;
  }
  if (isPressureState(entry)) {
    const status =
      entry.auto_delete_state === "disk_pressure_paused"
        ? "Pressure cleanup paused"
        : "Waiting for disk pressure";
    return `${status} · Review deadline ${formatDate(entry.auto_delete_eligible_at)}`;
  }
  const eligibleAt = candidateDateEpoch(entry.auto_delete_eligible_at);
  const remainingMs = eligibleAt - Date.now();
  const isEligible = entry.auto_delete_is_eligible || remainingMs <= 0;
  const policy = autoDeleteReviewPeriodLabel(entry.auto_delete_delay_days);
  const date = formatDate(entry.auto_delete_eligible_at);
  if (isEligible) return `Eligible now (${policy}; ${date})`;

  const remainingHours = Math.max(1, Math.ceil(remainingMs / 3_600_000));
  const remaining =
    remainingHours >= 48
      ? `${Math.ceil(remainingHours / 24)} days`
      : `${remainingHours} hour${remainingHours === 1 ? "" : "s"}`;
  return `Eligible ${date} (in ${remaining}; ${policy})`;
};

export const movieSummaryChips = (entry: ReclaimCandidateEntry): string[] => {
  const chips: string[] = [];
  if (entry.version_video_width && entry.version_video_height) {
    chips.push(`${entry.version_video_width}x${entry.version_video_height}`);
  }
  if (entry.version_video_codec_family) {
    chips.push(entry.version_video_codec_family.toUpperCase());
  }
  if (entry.version_video_dolby_vision) chips.push("DV");
  else if (entry.version_video_hdr) chips.push("HDR");
  if (entry.version_audio_codec_family) {
    chips.push(entry.version_audio_codec_family.toUpperCase());
  }
  chips.push(formatFileSize(entry.estimated_space_bytes));
  return chips;
};

export type CandidateMetaField = {
  label: string;
  value: string;
  containerClass?: string;
  labelClass?: string;
  valueClass?: string;
};

/** A library, labelled with its server when the payload names one.
 *
 * Two media servers can each hold a library called "Movies", so the bare name
 * is only unambiguous when the backend leaves `service_name` unset -- which it
 * does whenever a single media server is configured.
 */
const libraryLabel = (
  name: string,
  serviceName: string | null | undefined,
): string => (serviceName ? `${name} (${serviceName})` : name);

export const candidateLibraryNames = (
  entry: ReclaimCandidateEntry,
): string[] => {
  if (entry.media_libraries?.length) {
    return entry.media_libraries.map((lib) =>
      libraryLabel(lib.library_name, lib.service_name),
    );
  }
  if (entry.version_library_name) {
    return [
      libraryLabel(entry.version_library_name, entry.version_service_name),
    ];
  }
  if (entry.series_library_refs?.length) {
    return entry.series_library_refs.map((ref) =>
      libraryLabel(ref.library_name, ref.service_name),
    );
  }
  return [];
};

export const candidateWatchCountLabel = (
  entry: ReclaimCandidateEntry,
): string => {
  if (!entry.media_last_viewed_at) return "Never watched";
  const count = entry.media_view_count ?? 0;
  return `${count} view${count === 1 ? "" : "s"}`;
};

/** "3 attempts, last 12 Sep 2026 - <reason>", or null when nothing has failed.
 *
 * `last_delete_error` is cleared at the start of every attempt while
 * `delete_attempts` keeps counting, so the pair reads as "latest reason, total
 * attempts". A candidate that keeps failing silently is exactly the case this
 * line exists for. The backend already caps the reason at 500 characters, and
 * cutting it further hides the Arr/media-server response that explains it.
 */
export const candidateDeleteFailureLabel = (
  entry: ReclaimCandidateEntry,
  formatDate: (value: string) => string,
): string | null => {
  const attempts = entry.delete_attempts ?? 0;
  if (attempts < 1) return null;
  const parts = [`${attempts} attempt${attempts === 1 ? "" : "s"}`];
  if (entry.last_delete_attempt_at) {
    parts.push(`last ${formatDate(entry.last_delete_attempt_at)}`);
  }
  const summary = parts.join(", ");
  const error = entry.last_delete_error?.trim();
  return error ? `${summary} - ${error}` : summary;
};

export const candidateMediaMetaFields = (
  entry: ReclaimCandidateEntry,
  formatDate: (value: string) => string,
  includeFlagged = true,
  // autoDeleteLabel = "Auto-delete",
): CandidateMetaField[] => {
  const fields: CandidateMetaField[] = [];
  const libraries = candidateLibraryNames(entry);
  if (libraries.length > 0) {
    fields.push({ label: "Library", value: libraries.join(", ") });
  }
  fields.push({ label: "Watch Count", value: candidateWatchCountLabel(entry) });
  if (entry.media_added_at) {
    fields.push({
      label: "Media server added",
      value: formatDate(entry.media_added_at),
    });
  }
  if (entry.media_arr_added_at) {
    fields.push({
      label: "Latest Arr file added",
      value: formatDate(entry.media_arr_added_at),
    });
  }
  if (entry.media_last_viewed_at) {
    fields.push({
      label: "Last Viewed",
      value: formatDate(entry.media_last_viewed_at),
    });
  }
  if (includeFlagged) {
    fields.push({ label: "Flagged", value: formatDate(entry.created_at) });
  }
  fields.push({
    // label: entry.auto_delete_is_active
    //   ? autoDeleteLabel
    //   : "Auto-delete eligibility",
    label: entry.scheduled_deletion_at ? "Scheduled deletion" : "Auto delete",
    value: candidateAutoDeleteLabel(entry, formatDate),
    // containerClass: "rounded-sm bg-destructive/10 px-1.5",
    // labelClass: "font-medium text-destructive/75",
    valueClass: entry.auto_delete_is_active
      ? "font-semibold text-destructive/70"
      : "",
    // : "font-medium text-muted-foreground",
  });
  if (entry.playback_deferral) {
    fields.push({
      label: "Playback protection",
      value: `${entry.playback_deferral.message} ? checked ${formatDate(entry.playback_deferral.checked_at)}`,
    });
  }
  const deleteFailure = candidateDeleteFailureLabel(entry, formatDate);
  if (deleteFailure) {
    fields.push({
      label: "Delete failed",
      value: deleteFailure,
      containerClass: "rounded-sm bg-destructive/10 px-1.5",
      labelClass: "font-medium text-destructive/75",
      valueClass: "font-semibold text-destructive",
    });
  }
  return fields;
};

export const versionResolutionLabel = (
  entry: ReclaimCandidateEntry,
): string => {
  const res =
    entry.version_video_resolution ||
    (entry.version_video_height ? String(entry.version_video_height) : null);
  return cleanResolutionString(res) ?? UNKNOWN_VALUE;
};

export const seasonResolutionLabel = (entry: ReclaimCandidateEntry): string => {
  const res = entry.season_max_video_height
    ? String(entry.season_max_video_height)
    : null;
  return cleanResolutionString(res) ?? UNKNOWN_VALUE;
};

export const candidateFileName = (
  path: string | null,
  fallbackFileName: string | null = null,
): string => fileNameFromPath(path, fallbackFileName);

export const seriesGroupCountLabel = (
  entries: ReclaimCandidateEntry[],
): string => {
  const seasonCount = entries.filter((s) => s.episode_number == null).length;
  const episodeCount = entries.filter((s) => s.episode_number != null).length;
  return [
    seasonCount > 0
      ? `${seasonCount} season${seasonCount !== 1 ? "s" : ""}`
      : "",
    episodeCount > 0
      ? `${episodeCount} episode${episodeCount !== 1 ? "s" : ""}`
      : "",
  ]
    .filter(Boolean)
    .join(", ");
};

/**
 * Summarize the distinct seasons represented by a grouped series candidate.
 * Episode-level candidates are included so their parent season remains visible
 * before the group is expanded.
 */
export const seriesGroupSeasonLabel = (
  entries: ReclaimCandidateEntry[],
): string | null => {
  const seasonNumbers = [
    ...new Set(
      entries
        .map((entry) => entry.season_number)
        .filter((seasonNumber): seasonNumber is number => seasonNumber != null),
    ),
  ].sort((left, right) => left - right);

  if (seasonNumbers.length === 0) return null;

  return `${seasonNumbers.length === 1 ? "Season" : "Seasons"} ${seasonNumbers.join(", ")}`;
};

export const groupEpisodesBySeason = (
  entries: ReclaimCandidateEntry[],
): [number, ReclaimCandidateEntry[]][] => {
  const bySeason = new Map<number, ReclaimCandidateEntry[]>();
  for (const ep of entries) {
    const key = ep.season_number ?? 0;
    const current = bySeason.get(key) ?? [];
    current.push(ep);
    bySeason.set(key, current);
  }
  return [...bySeason.entries()].sort((a, b) => a[0] - b[0]);
};
