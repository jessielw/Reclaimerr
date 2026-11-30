<script lang="ts">
  import MediaTypeBadge from "$lib/components/requests/media-type-badge.svelte";
  import PosterThumb from "$lib/components/requests/poster-thumb.svelte";
  import CandidateTmdbMeta from "$lib/components/candidates/candidate-tmdb-meta.svelte";
  import CandidateActionButtons from "$lib/components/candidates/candidate-action-buttons.svelte";
  import OriginMetadata from "$lib/components/media/origin-metadata.svelte";
  import { MediaType, type ReclaimCandidateEntry } from "$lib/types/shared";
  import { formatFileSize, cleanResolutionString } from "$lib/utils/formatters";
  import {
    groupRuleNames,
    extractPathNoFile,
  } from "$lib/utils/candidate-rules";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Badge from "$lib/components/ui/badge/badge.svelte";
  import CandidateFlatCard from "$lib/components/candidates/candidate-flat-card.svelte";
  import CandidateVersionInfoDialog from "$lib/components/candidates/candidate-version-info-dialog.svelte";
  import CandidateSeasonInfoDialog from "$lib/components/candidates/candidate-season-info-dialog.svelte";
  import CandidateMatchDetails from "$lib/components/candidates/candidate-match-details.svelte";
  import {
    UNKNOWN_VALUE,
    candidateMediaMetaFields,
    candidateOriginMetadata,
    earliestAutoDeleteEntry,
    groupEpisodesBySeason,
    movieSummaryChips,
    newestCandidateCreatedAt,
    seriesGroupCountLabel,
    seriesGroupSeasonLabel,
    worstDeleteFailureEntry,
    groupEntries,
    groupHeaderEntry,
  } from "$lib/components/candidates/view-utils";
  import type {
    DisplayRow,
    GroupRow,
  } from "$lib/components/candidates/view-types";

  interface Props {
    rows: DisplayRow[];
    canBulkSelect: boolean;
    canDelete: boolean;
    selectedIds: Set<number>;
    expandedGroups: Set<number>;
    allPageSelected: boolean;
    toggleSelect: (id: number) => void;
    toggleSelectAll: () => void;
    toggleGroupSelect: (row: GroupRow) => void;
    isGroupAllSelected: (row: GroupRow) => boolean;
    isGroupPartialSelected: (row: GroupRow) => boolean;
    toggleExpand: (mediaId: number) => void;
    openSingleRequest: (entry: ReclaimCandidateEntry) => void;
    openSingleDelete: (entry: ReclaimCandidateEntry) => void;
    openSingleMove: (entry: ReclaimCandidateEntry) => void;
    moveEnabled: boolean;
    formatDate: (value: string) => string;
    groupTotalBytes: (row: GroupRow) => number;
  }

  let {
    rows,
    canBulkSelect,
    canDelete,
    selectedIds,
    expandedGroups,
    allPageSelected,
    toggleSelect,
    toggleSelectAll,
    toggleGroupSelect,
    isGroupAllSelected,
    isGroupPartialSelected,
    toggleExpand,
    openSingleRequest,
    openSingleDelete,
    openSingleMove,
    moveEnabled,
    formatDate,
    groupTotalBytes,
  }: Props = $props();

  let expandedSeasons = $state(new Set<string>());
  let versionInfoTarget = $state<ReclaimCandidateEntry | null>(null);
  let seasonInfoTarget = $state<ReclaimCandidateEntry | null>(null);

  const toggleSeasonExpand = (key: string) => {
    const next = new Set(expandedSeasons);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    expandedSeasons = next;
  };

  const openVersionInfo = (entry: ReclaimCandidateEntry) => {
    versionInfoTarget = entry;
  };

  const closeVersionInfo = () => {
    versionInfoTarget = null;
  };

  const openSeasonInfo = (entry: ReclaimCandidateEntry) => {
    seasonInfoTarget = entry;
  };

  const closeSeasonInfo = () => {
    seasonInfoTarget = null;
  };
</script>

<div class="divide-y divide-border">
  {#each rows as row (row.kind === "flat" ? `mobile-flat-${row.entry.id}` : `mobile-group-${row.group_type}-${row.media_id}`)}
    {#if row.kind === "flat"}
      {@const entry = row.entry}
      <CandidateFlatCard
        {entry}
        {canBulkSelect}
        {canDelete}
        {selectedIds}
        {toggleSelect}
        {openSingleRequest}
        {openSingleDelete}
        {openSingleMove}
        {moveEnabled}
        {formatDate}
        posterSize={"154"}
        tailWindElSize="w-28"
      >
        {#snippet summary()}
          {#if entry.media_type === MediaType.Movie}
            {#each movieSummaryChips(entry) as chip}
              <span
                class="text-xs leading-5 px-2 rounded-full border border-border bg-muted/50 text-foreground"
              >
                {chip}
              </span>
            {/each}
          {:else}
            <span
              class="text-xs leading-5 px-2 rounded-full border border-border bg-muted/50 text-foreground"
            >
              {formatFileSize(entry.estimated_space_bytes)}
            </span>
          {/if}
        {/snippet}
      </CandidateFlatCard>
    {:else if row.group_type === "movie_versions"}
      {@const expanded = expandedGroups.has(row.media_id)}
      {@const headerEntry = groupHeaderEntry(row)}
      {@const allSel = isGroupAllSelected(row)}
      {@const partSel = isGroupPartialSelected(row)}
      {@const allRules = groupRuleNames(row.versions)}
      {@const groupDateAdded = newestCandidateCreatedAt(row.versions)}
      {@const groupAutoDelete =
        earliestAutoDeleteEntry(row.versions) ?? row.versions[0]}
      {@const groupWorstFailure = worstDeleteFailureEntry(row.versions)}
      {@const groupOrigin = candidateOriginMetadata(row.versions)}
      {@const groupMetaFields = candidateMediaMetaFields(
        {
          ...row.versions[0],
          created_at: groupDateAdded ?? row.versions[0].created_at,
          auto_delete_delay_days: groupAutoDelete.auto_delete_delay_days,
          scheduled_deletion_id: groupAutoDelete.scheduled_deletion_id ?? null,
          scheduled_deletion_at: groupAutoDelete.scheduled_deletion_at ?? null,
          auto_delete_eligible_at: groupAutoDelete.auto_delete_eligible_at,
          auto_delete_is_eligible: groupAutoDelete.auto_delete_is_eligible,
          auto_delete_state: groupAutoDelete.auto_delete_state,
          delete_attempts: groupWorstFailure?.delete_attempts ?? 0,
          last_delete_attempt_at:
            groupWorstFailure?.last_delete_attempt_at ?? null,
          last_delete_error: groupWorstFailure?.last_delete_error ?? null,
          playback_deferral:
            row.versions.find((entry) => entry.playback_deferral)
              ?.playback_deferral ?? null,
        },
        formatDate,
        true,
      )}
      <div class="p-4 space-y-3">
        <div class="flex gap-3">
          {#if canBulkSelect}
            <input
              type="checkbox"
              checked={allSel}
              indeterminate={partSel}
              onchange={() => toggleGroupSelect(row)}
              class="mt-1 accent-primary"
            />
          {/if}
          <button
            type="button"
            class="flex-1 text-left"
            onclick={() => toggleExpand(row.media_id)}
          >
            <div class="flex items-start gap-3">
              <PosterThumb
                mediaType={MediaType.Movie}
                posterUrl={row.poster_url}
                posterSize={"154"}
                tailWindElSize="w-28"
                showMediaType={true}
              />
              <div class="min-w-0">
                <div class="text-sm font-medium text-foreground">
                  {row.media_title}
                  {#if row.media_year}
                    <span class="text-muted-foreground">
                      ({row.media_year})
                    </span>
                  {/if}
                </div>
                <div class="mt-1 flex items-center gap-2">
                  <MediaTypeBadge mediaType={MediaType.Movie} />
                  <span class="text-xs text-amber-400">
                    {row.versions.length} version{row.versions.length !== 1
                      ? "s"
                      : ""}
                  </span>
                  <ChevronRight
                    class={`size-4 text-muted-foreground transition-transform ${expanded ? "rotate-90" : ""}`}
                  />
                </div>
                <div class="mt-2 flex flex-wrap gap-1.5">
                  {#each movieSummaryChips(row.versions[0]) as chip}
                    <span
                      class="text-xs leading-5 px-2 rounded-full border border-border bg-muted/50 text-foreground"
                    >
                      {chip}
                    </span>
                  {/each}
                </div>
                <div class="mt-2 flex flex-wrap gap-x-3 gap-y-0.5">
                  {#each groupMetaFields as field}
                    <span
                      class={`text-xs wrap-break-word ${field.containerClass ?? ""}`}
                    >
                      <span class={field.labelClass ?? "text-muted-foreground"}>
                        {field.label}:
                      </span>
                      <span
                        class={field.valueClass ??
                          "font-medium text-foreground/80"}
                      >
                        {field.value}
                      </span>
                    </span>
                  {/each}
                </div>
                <div class="mt-2 flex flex-wrap gap-1.5">
                  {#if allRules.length > 0}
                    {#each allRules as rule}
                      <Badge
                        class="border-primary whitespace-break-spaces"
                        variant="secondary"
                      >
                        {rule}
                      </Badge>
                    {/each}
                  {/if}
                </div>
                <CandidateTmdbMeta entry={row.versions[0]} />
              </div>
            </div>
          </button>
        </div>
        <OriginMetadata
          arrRefs={groupOrigin.arrRefs}
          arrTags={groupOrigin.arrTags}
          seerrLinks={groupOrigin.seerrLinks}
          seerrRequesters={groupOrigin.seerrRequesters}
          playbackWatchers={groupOrigin.playbackWatchers}
          compact
          class={canBulkSelect ? "ml-7" : ""}
        />
        <!-- whole-series or single-entry groups act from the header -->
        {#if headerEntry}
          <div class="flex justify-end gap-2">
            <CandidateActionButtons
              entry={headerEntry}
              {canDelete}
              {moveEnabled}
              {openSingleRequest}
              {openSingleDelete}
              {openSingleMove}
            />
          </div>
        {/if}
        {#if expanded}
          <div class="pl-7 space-y-2">
            <h2>Versions</h2>
            {#each row.versions as version (version.id)}
              {@const metaFields = candidateMediaMetaFields(
                version,
                formatDate,
                false,
              )}
              <div
                class="flex gap-3 rounded-md border border-border bg-muted/30 p-3"
              >
                {#if canBulkSelect}
                  <input
                    type="checkbox"
                    checked={selectedIds.has(version.id)}
                    onchange={() => toggleSelect(version.id)}
                    class="mt-0.5 accent-primary"
                  />
                {/if}
                <div class="flex-1 space-y-2">
                  {#if version.version_file_name}
                    <div class="space-y-1 text-xs">
                      <div
                        class="tracking-wide text-muted-foreground flex items-start justify-between gap-2"
                      >
                        FILE NAME
                        <div class="text-xs text-muted-foreground">
                          Flagged: {formatDate(version.created_at)}
                        </div>
                      </div>
                      <div class="text-foreground break-all">
                        {version.version_file_name}
                      </div>
                    </div>
                  {/if}

                  {#if version.version_path}
                    <div class="space-y-1 text-xs">
                      <div class="tracking-wide text-muted-foreground">
                        PATH
                      </div>
                      <div class="text-foreground break-all">
                        {extractPathNoFile(version.version_path)}
                      </div>
                    </div>
                  {/if}

                  {#if version.version_video_resolution}
                    <div class="space-y-1 text-xs">
                      <div class="tracking-wide text-muted-foreground">
                        RESOLUTION
                      </div>
                      <div class="text-foreground">
                        {cleanResolutionString(
                          version.version_video_resolution,
                        )}
                      </div>
                    </div>
                  {/if}

                  {#if version.estimated_space_bytes}
                    <div class="space-y-1 text-xs">
                      <div class="tracking-wide text-muted-foreground">
                        SIZE
                      </div>
                      <div class="text-foreground">
                        {formatFileSize(version.estimated_space_bytes)}
                      </div>
                    </div>
                  {/if}

                  {#each metaFields as field}
                    <div
                      class={`space-y-1 text-xs ${field.containerClass ?? ""}`}
                    >
                      <div
                        class={`tracking-wide ${field.labelClass ?? "text-muted-foreground"}`}
                      >
                        {field.label.toUpperCase()}
                      </div>
                      <div
                        class={`break-all ${field.valueClass ?? "text-foreground"}`}
                      >
                        {field.value}
                      </div>
                    </div>
                  {/each}

                  <CandidateMatchDetails entry={version} />

                  <div class="flex justify-end gap-2">
                    <CandidateActionButtons
                      entry={version}
                      {canDelete}
                      {moveEnabled}
                      {openSingleRequest}
                      {openSingleDelete}
                      {openSingleMove}
                      onInfo={openVersionInfo}
                      compact
                    />
                  </div>
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {:else}
      {@const expanded = expandedGroups.has(row.media_id)}
      {@const headerEntry = groupHeaderEntry(row)}
      {@const allSel = isGroupAllSelected(row)}
      {@const partSel = isGroupPartialSelected(row)}
      {@const entries = groupEntries(row)}
      {@const allRules = groupRuleNames(entries)}
      {@const groupCountLabel = seriesGroupCountLabel(row.seasons)}
      {@const seasonSummary = seriesGroupSeasonLabel(row.seasons)}
      {@const groupDateAdded = newestCandidateCreatedAt(entries)}
      {@const groupMetaSource = row.seriesEntry ?? row.seasons[0]}
      {@const groupAutoDelete =
        earliestAutoDeleteEntry(entries) ?? groupMetaSource}
      {@const seriesGroupWorstFailure = worstDeleteFailureEntry(entries)}
      {@const groupOrigin = candidateOriginMetadata(entries)}
      {@const seriesGroupMetaFields = candidateMediaMetaFields(
        {
          ...groupMetaSource,
          created_at: groupDateAdded ?? groupMetaSource.created_at,
          auto_delete_delay_days: groupAutoDelete.auto_delete_delay_days,
          scheduled_deletion_id: groupAutoDelete.scheduled_deletion_id ?? null,
          scheduled_deletion_at: groupAutoDelete.scheduled_deletion_at ?? null,
          auto_delete_eligible_at: groupAutoDelete.auto_delete_eligible_at,
          auto_delete_is_eligible: groupAutoDelete.auto_delete_is_eligible,
          auto_delete_state: groupAutoDelete.auto_delete_state,
          delete_attempts: seriesGroupWorstFailure?.delete_attempts ?? 0,
          last_delete_attempt_at:
            seriesGroupWorstFailure?.last_delete_attempt_at ?? null,
          last_delete_error: seriesGroupWorstFailure?.last_delete_error ?? null,
          playback_deferral:
            entries.find((entry) => entry.playback_deferral)
              ?.playback_deferral ?? null,
        },
        formatDate,
        true,
      )}
      <div class="p-4 space-y-3">
        <div class="flex gap-3">
          {#if canBulkSelect}
            <input
              type="checkbox"
              checked={allSel}
              indeterminate={partSel}
              onchange={() => toggleGroupSelect(row)}
              class="mt-1 accent-primary"
            />
          {/if}
          <button
            type="button"
            class="flex-1 text-left"
            onclick={() => toggleExpand(row.media_id)}
          >
            <div class="flex items-start gap-3">
              <PosterThumb
                mediaType={MediaType.Series}
                posterUrl={row.poster_url}
                posterSize={"154"}
                tailWindElSize="w-28"
                showMediaType={true}
              />
              <div class="min-w-0">
                <div class="text-sm font-medium text-foreground">
                  {row.media_title}
                  {#if row.media_year}
                    <span class="text-muted-foreground">
                      ({row.media_year})
                    </span>
                  {/if}
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-2">
                  <MediaTypeBadge mediaType={MediaType.Series} />
                  {#if seasonSummary}
                    <span class="text-xs text-foreground">{seasonSummary}</span>
                  {/if}
                  <span class="text-xs text-amber-400">{groupCountLabel}</span>
                  <ChevronRight
                    class={`size-4 text-muted-foreground transition-transform ${expanded ? "rotate-90" : ""}`}
                  />
                </div>
                <div class="mt-2 text-xs text-muted-foreground">
                  Total: {formatFileSize(groupTotalBytes(row))}
                </div>
                <div class="mt-2 flex flex-wrap gap-x-3 gap-y-0.5">
                  {#each seriesGroupMetaFields as field}
                    <span
                      class={`text-xs wrap-break-word ${field.containerClass ?? ""}`}
                    >
                      <span class={field.labelClass ?? "text-muted-foreground"}>
                        {field.label}:
                      </span>
                      <span
                        class={field.valueClass ??
                          "font-medium text-foreground/80"}
                      >
                        {field.value}
                      </span>
                    </span>
                  {/each}
                </div>
                <div class="mt-2 flex flex-wrap gap-1.5">
                  {#if allRules.length > 0}
                    {#each allRules as rule}
                      <Badge
                        class="border-primary whitespace-break-spaces"
                        variant="secondary"
                      >
                        {rule}
                      </Badge>
                    {/each}
                  {/if}
                </div>
                <CandidateTmdbMeta entry={row.seriesEntry ?? row.seasons[0]} />
              </div>
            </div>
          </button>
        </div>
        <OriginMetadata
          arrRefs={groupOrigin.arrRefs}
          arrTags={groupOrigin.arrTags}
          seerrLinks={groupOrigin.seerrLinks}
          seerrRequesters={groupOrigin.seerrRequesters}
          playbackWatchers={groupOrigin.playbackWatchers}
          compact
          class={canBulkSelect ? "ml-7" : ""}
        />
        <!-- whole-series or single-entry groups act from the header -->
        {#if headerEntry}
          <div class="flex justify-end gap-2">
            <CandidateActionButtons
              entry={headerEntry}
              {canDelete}
              {moveEnabled}
              {openSingleRequest}
              {openSingleDelete}
              {openSingleMove}
            />
          </div>
        {/if}
        {#if expanded}
          {@const seasonItems = row.seasons.filter(
            (s) => s.episode_number == null,
          )}
          {@const episodeItems = row.seasons.filter(
            (s) => s.episode_number != null,
          )}
          {@const episodesBySeason = groupEpisodesBySeason(episodeItems)}
          <div class="pl-7 space-y-2">
            {#if seasonItems.length > 0}
              <h2 class="text-xs uppercase tracking-wide text-muted-foreground">
                Seasons
              </h2>
              {#each seasonItems as season (season.id)}
                {@const metaFields = candidateMediaMetaFields(
                  season,
                  formatDate,
                  false,
                )}
                <div
                  class="flex gap-3 rounded-md border border-border bg-muted/30 p-3"
                >
                  {#if canBulkSelect}
                    <input
                      type="checkbox"
                      checked={selectedIds.has(season.id)}
                      onchange={() => toggleSelect(season.id)}
                      class="mt-0.5 accent-primary"
                    />
                  {/if}
                  <div class="flex-1 space-y-2">
                    <div class="space-y-1 text-xs">
                      <div
                        class="tracking-wide text-muted-foreground flex items-start justify-between gap-2"
                      >
                        SEASON
                        <div class="text-xs text-muted-foreground">
                          Flagged: {formatDate(season.created_at)}
                        </div>
                      </div>
                      <div class="text-foreground">
                        {season.season_number != null
                          ? `Season ${season.season_number}`
                          : UNKNOWN_VALUE}
                      </div>
                    </div>

                    {#if season.season_max_video_height}
                      <div class="space-y-1 text-xs">
                        <div class="tracking-wide text-muted-foreground">
                          RESOLUTION
                        </div>
                        <div class="text-foreground">
                          {cleanResolutionString(
                            String(season.season_max_video_height),
                          )}
                        </div>
                      </div>
                    {/if}

                    {#if season.estimated_space_bytes}
                      <div class="space-y-1 text-xs">
                        <div class="tracking-wide text-muted-foreground">
                          SIZE
                        </div>
                        <div class="text-foreground">
                          {formatFileSize(season.estimated_space_bytes)}
                        </div>
                      </div>
                    {/if}

                    {#each metaFields as field}
                      <div
                        class={`space-y-1 text-xs ${field.containerClass ?? ""}`}
                      >
                        <div
                          class={`tracking-wide ${field.labelClass ?? "text-muted-foreground"}`}
                        >
                          {field.label.toUpperCase()}
                        </div>
                        <div
                          class={`break-all ${field.valueClass ?? "text-foreground"}`}
                        >
                          {field.value}
                        </div>
                      </div>
                    {/each}

                    <CandidateMatchDetails entry={season} />
                    <div class="flex justify-end gap-2">
                      <CandidateActionButtons
                        entry={season}
                        {canDelete}
                        {moveEnabled}
                        {openSingleRequest}
                        {openSingleDelete}
                        {openSingleMove}
                        onInfo={openSeasonInfo}
                        compact
                      />
                    </div>
                  </div>
                </div>
              {/each}
            {/if}

            {#if episodesBySeason.length > 0}
              <h2
                class="text-xs uppercase tracking-wide text-muted-foreground {seasonItems.length >
                0
                  ? 'mt-2'
                  : ''}"
              >
                Episodes
              </h2>
              {#each episodesBySeason as [seasonNum, episodes]}
                {@const seasonKey = `${row.media_id}-${seasonNum}`}
                {@const isSeasonOpen = expandedSeasons.has(seasonKey)}
                {@const seasonTotalBytes = episodes.reduce(
                  (acc, e) => acc + (e.estimated_space_bytes ?? 0),
                  0,
                )}
                <button
                  type="button"
                  onclick={() => toggleSeasonExpand(seasonKey)}
                  class="w-full flex items-center gap-2 px-3 py-2 rounded-md border border-border/60 bg-muted/20 hover:bg-muted/40 transition-colors text-xs"
                >
                  <ChevronRight
                    class={`size-3.5 text-muted-foreground transition-transform ${isSeasonOpen ? "rotate-90" : ""}`}
                  />
                  <span class="text-foreground font-medium">
                    Season {seasonNum}
                  </span>
                  <span class="text-amber-400">
                    {episodes.length} episode{episodes.length !== 1 ? "s" : ""}
                  </span>
                  <span class="ml-auto text-muted-foreground">
                    {formatFileSize(seasonTotalBytes)}
                  </span>
                </button>

                {#if isSeasonOpen}
                  <div class="pl-4 space-y-2">
                    {#each episodes as ep (ep.id)}
                      {@const epLabel = `S${String(ep.season_number ?? 0).padStart(2, "0")}E${String(ep.episode_number).padStart(2, "0")}`}
                      {@const metaFields = candidateMediaMetaFields(
                        ep,
                        formatDate,
                        false,
                      )}
                      <div
                        class="flex gap-3 rounded-md border border-border bg-muted/30 p-3"
                      >
                        {#if canBulkSelect}
                          <input
                            type="checkbox"
                            checked={selectedIds.has(ep.id)}
                            onchange={() => toggleSelect(ep.id)}
                            class="mt-0.5 accent-primary"
                          />
                        {/if}
                        <div class="flex-1 space-y-2">
                          <div class="space-y-1 text-xs">
                            <div
                              class="tracking-wide text-muted-foreground flex items-start justify-between gap-2"
                            >
                              EPISODE
                              <div class="text-xs text-muted-foreground">
                                Flagged: {formatDate(ep.created_at)}
                              </div>
                            </div>
                            <div class="text-foreground font-mono">
                              {epLabel}
                              {#if ep.episode_name}
                                <span class="font-sans text-muted-foreground">
                                  - {ep.episode_name}
                                </span>
                              {/if}
                            </div>
                          </div>

                          {#if ep.estimated_space_bytes}
                            <div class="space-y-1 text-xs">
                              <div class="tracking-wide text-muted-foreground">
                                SIZE
                              </div>
                              <div class="text-foreground">
                                {formatFileSize(ep.estimated_space_bytes)}
                              </div>
                            </div>
                          {/if}

                          {#each metaFields as field}
                            <div
                              class={`space-y-1 text-xs ${field.containerClass ?? ""}`}
                            >
                              <div
                                class={`tracking-wide ${field.labelClass ?? "text-muted-foreground"}`}
                              >
                                {field.label.toUpperCase()}
                              </div>
                              <div
                                class={`break-all ${field.valueClass ?? "text-foreground"}`}
                              >
                                {field.value}
                              </div>
                            </div>
                          {/each}

                          <CandidateMatchDetails entry={ep} />
                          <div class="flex justify-end gap-2">
                            <CandidateActionButtons
                              entry={ep}
                              {canDelete}
                              {moveEnabled}
                              {openSingleRequest}
                              {openSingleDelete}
                              {openSingleMove}
                              compact
                            />
                          </div>
                        </div>
                      </div>
                    {/each}
                  </div>
                {/if}
              {/each}
            {/if}
          </div>
        {/if}
      </div>
    {/if}
  {/each}
</div>

<CandidateVersionInfoDialog
  entry={versionInfoTarget}
  {formatDate}
  onClose={closeVersionInfo}
/>

<CandidateSeasonInfoDialog
  entry={seasonInfoTarget}
  {formatDate}
  onClose={closeSeasonInfo}
/>
