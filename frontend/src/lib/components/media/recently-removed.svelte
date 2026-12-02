<script lang="ts">
  import { get_api } from "$lib/api";
  import { hasPageAccess } from "$lib/page-access";
  import { auth } from "$lib/stores/auth";
  import PosterRow, {
    type PosterRowEntry,
  } from "$lib/components/media/poster-row.svelte";
  import {
    PageAccess,
    type DashboardRecentlyRemovedTitle,
  } from "$lib/types/shared";
  import {
    formatDateTimeToLocaleString,
    formatDistanceToNow,
  } from "$lib/utils/date";

  type RemovedEntry = PosterRowEntry<DashboardRecentlyRemovedTitle>;

  const canViewHistory = $derived(
    hasPageAccess($auth.user, PageAccess.History),
  );

  const toEntry = (item: DashboardRecentlyRemovedTitle): RemovedEntry => {
    const title = item.title?.trim() || "Unknown title";
    const resolution = item.copy_resolution?.trim();
    const quality = /^(2160p?|4k(?: uhd)?|uhd)$/i.test(resolution ?? "")
      ? "UHD"
      : resolution;
    const detail =
      quality && quality.toLowerCase() !== "unknown"
        ? `${quality} copy removed`
        : undefined;
    const query = new URLSearchParams({
      search: item.title?.slice(0, 200) ?? "",
      media_type: item.media_type,
    });

    return {
      key: String(item.id),
      mediaType: item.media_type,
      title,
      subtitle: formatDistanceToNow(item.removed_at),
      detail,
      posterUrl: item.poster_url,
      tooltip: [
        title,
        ...(detail ? [detail] : []),
        `Removed ${formatDateTimeToLocaleString(item.removed_at)}`,
      ],
      href: `#/history?${query}`,
      data: item,
    };
  };

  const fetchEntries = async (count: number): Promise<RemovedEntry[]> => {
    const items = await get_api<DashboardRecentlyRemovedTitle[]>(
      `/api/dashboard/recently-removed?limit=${count}`,
    );
    return items.map(toEntry);
  };
</script>

{#if canViewHistory}
  <PosterRow
    title="Recently Removed"
    storageKey="dashboard_recently_removed"
    emptyText="No recent removals."
    {fetchEntries}
  />
{/if}
