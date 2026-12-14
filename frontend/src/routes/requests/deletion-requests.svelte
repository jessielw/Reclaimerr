<script lang="ts">
  import { onDestroy, onMount } from "svelte";
  import { get_api, post_api, delete_api } from "$lib/api";
  import ErrorBox from "$lib/components/error-box.svelte";
  import Spinner from "$lib/components/ui/spinner.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import * as Dialog from "$lib/components/ui/dialog/index.js";
  import MediaTypeBadge from "$lib/components/requests/media-type-badge.svelte";
  import PosterThumb from "$lib/components/requests/poster-thumb.svelte";
  import RequestStatusBadge from "$lib/components/requests/request-status-badge.svelte";
  import { Textarea } from "$lib/components/ui/textarea/index.js";
  import { Label } from "$lib/components/ui/label/index.js";
  import DeletionTiming from "$lib/components/candidates/deletion-timing.svelte";
  import {
    localDateTime,
    scheduledDeletionError,
    scheduledDeletionTime,
  } from "$lib/utils/scheduled-deletion-time.js";
  import RequestsFilterBar from "$lib/components/requests/requests-filter-bar.svelte";
  import { toast } from "svelte-sonner";
  import { auth } from "$lib/stores/auth";
  import {
    type DeleteRequest,
    ProtectionRequestStatus,
    Permission,
  } from "$lib/types/shared";
  import { formatDate, formatDateTimeToLocaleString } from "$lib/utils/date";
  import { formatFileSize } from "$lib/utils/formatters";
  import CheckCircle from "@lucide/svelte/icons/check-circle";
  import XCircle from "@lucide/svelte/icons/x-circle";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import { cleanResolutionString } from "$lib/utils/formatters";

  type StatusFilter = "all" | ProtectionRequestStatus;
  type SortOrder = "desc" | "asc";

  const canManageRequests = $derived(
    $auth.user?.role === "admin" ||
      ($auth.user?.permissions ?? []).includes(Permission.ManageRequests),
  );

  let loading = $state(false);
  let error = $state<string | null>(null);
  let requests = $state<DeleteRequest[]>([]);
  let statusFilter = $state<StatusFilter>(ProtectionRequestStatus.Pending);
  let searchQuery = $state("");
  let sortOrder = $state<SortOrder>("desc");
  let selectedRequestId = $state<number | null>(null);

  let approveDialogOpen = $state(false);
  let approveTarget = $state<DeleteRequest | null>(null);
  let approveNotes = $state("");
  let approveSubmitting = $state(false);
  let approveMode = $state<"default" | "now" | "later">("default");
  let approveTime = $state("");
  let approveGraceDays = $state(0);
  let approveDefaultTime = $state("");
  let approveValidationRequested = $state(false);
  let approvalOptionsLoading = $state(false);

  let scheduleDialogOpen = $state(false);
  let scheduleTarget = $state<DeleteRequest | null>(null);
  let scheduleAction = $state<"reschedule" | "cancel">("reschedule");
  let scheduleTime = $state("");
  let scheduleSubmitting = $state(false);
  let scheduleValidationRequested = $state(false);

  let denyDialogOpen = $state(false);
  let denyTarget = $state<DeleteRequest | null>(null);
  let denyNotes = $state("");
  let denySubmitting = $state(false);

  let cancelTarget = $state<DeleteRequest | null>(null);
  let cancelDialogOpen = $state(false);
  let cancelSubmitting = $state(false);
  let queuedExecutionRefreshInterval: number | null = null;

  const filteredRequests = $derived.by(() => {
    const normalizedSearch = searchQuery.trim().toLowerCase();
    let result =
      statusFilter === "all"
        ? [...requests]
        : requests.filter((r) => r.status === statusFilter);

    if (normalizedSearch) {
      result = result.filter((r) =>
        [r.media_title, r.reason, r.requested_by_username, r.execution_error]
          .filter(Boolean)
          .join(" ")
          .toLowerCase()
          .includes(normalizedSearch),
      );
    }

    result.sort((a, b) => {
      const aTime = new Date(a.created_at).getTime();
      const bTime = new Date(b.created_at).getTime();
      return sortOrder === "desc" ? bTime - aTime : aTime - bTime;
    });
    return result;
  });

  const selectedRequest = $derived(
    filteredRequests.find((r) => r.id === selectedRequestId) ?? null,
  );

  const loadRequests = async (showSpinner = true) => {
    if (showSpinner) {
      loading = true;
    }
    error = null;
    try {
      requests = canManageRequests
        ? await get_api<DeleteRequest[]>("/api/delete-requests")
        : await get_api<DeleteRequest[]>("/api/delete-requests/my");
    } catch (e: any) {
      error = e.message ?? "Failed to load delete requests.";
    } finally {
      if (showSpinner) {
        loading = false;
      }
    }
  };

  let retrySubmitting = $state(false);
  const retryRequest = async (request: DeleteRequest) => {
    retrySubmitting = true;
    try {
      await post_api(`/api/delete-requests/${request.id}/retry`, {});
      toast.success("Deletion retry queued");
      await loadRequests(false);
    } catch (e: any) {
      toast.error(e.message ?? "Failed to queue retry");
    } finally {
      retrySubmitting = false;
    }
  };

  const hasQueuedExecution = $derived(
    requests.some(
      (request) =>
        request.status === ProtectionRequestStatus.Approved &&
        request.executed_at == null &&
        request.execution_error == null &&
        (!request.schedule_state ||
          ["scheduled", "running"].includes(request.schedule_state)) &&
        request.target_available !== false &&
        !request.playback_deferral,
    ),
  );

  $effect(() => {
    if (filteredRequests.length === 0) {
      selectedRequestId = null;
      return;
    }
    if (!filteredRequests.some((request) => request.id === selectedRequestId)) {
      selectedRequestId = filteredRequests[0].id;
    }
  });

  const openApprove = async (req: DeleteRequest) => {
    approvalOptionsLoading = true;
    try {
      const options = await get_api<{
        delete_request_grace_period_days: number;
      }>("/api/delete-requests/approval-options");
      approveGraceDays = options.delete_request_grace_period_days;
      approveDefaultTime = new Date(
        Date.now() + approveGraceDays * 86400000,
      ).toISOString();
      approveTarget = req;
      approveNotes = "";
      approveMode = "default";
      approveTime = "";
      approveValidationRequested = false;
      approveDialogOpen = true;
    } catch (e: any) {
      toast.error(e.message ?? "Failed to load approval options.");
    } finally {
      approvalOptionsLoading = false;
    }
  };

  const openSchedule = (
    request: DeleteRequest,
    action: "reschedule" | "cancel",
  ) => {
    scheduleTarget = request;
    scheduleAction = action;
    scheduleTime = request.scheduled_at
      ? localDateTime(new Date(request.scheduled_at))
      : "";
    scheduleValidationRequested = false;
    scheduleDialogOpen = true;
  };

  function validateTime(form: HTMLFormElement, value: string): boolean {
    const error = scheduledDeletionError(value);
    const input = form.querySelector<HTMLInputElement>(
      'input[type="datetime-local"]',
    );
    if (input) {
      input.setCustomValidity(error);
      if (error) input.reportValidity();
    }
    return !error;
  }

  const submitSchedule = async (form: HTMLFormElement) => {
    if (!scheduleTarget?.scheduled_deletion_id || scheduleSubmitting) return;
    scheduleValidationRequested = true;
    if (scheduleAction === "reschedule" && !validateTime(form, scheduleTime))
      return;
    scheduleSubmitting = true;
    try {
      await post_api(
        `/api/media/scheduled-deletions/${scheduleTarget.scheduled_deletion_id}/${scheduleAction}`,
        scheduleAction === "reschedule"
          ? { scheduled_at: scheduledDeletionTime(scheduleTime) }
          : {},
      );
      toast.success(
        scheduleAction === "cancel"
          ? "Scheduled deletion canceled. Normal cleanup rules apply again."
          : "Deletion rescheduled.",
      );
      scheduleDialogOpen = false;
      await loadRequests(false);
    } catch (e: any) {
      toast.error(e.message ?? "Failed to update scheduled deletion.");
      await loadRequests(false);
    } finally {
      scheduleSubmitting = false;
    }
  };

  const openDeny = (req: DeleteRequest) => {
    denyTarget = req;
    denyNotes = "";
    denyDialogOpen = true;
  };

  const openCancel = (req: DeleteRequest) => {
    cancelTarget = req;
    cancelDialogOpen = true;
  };

  const formatTarget = (req: DeleteRequest): string => {
    if (req.episode_number != null) {
      const label = `S${String(req.season_number ?? 0).padStart(2, "0")}E${String(req.episode_number).padStart(2, "0")}`;
      return req.episode_name ? `${label} "${req.episode_name}"` : label;
    }
    if (req.season_number != null) return `Season ${req.season_number}`;
    if (req.target_scope === "movie_version" || req.movie_version_id != null)
      return "Specific version";
    return req.media_type === "movie" ? "Whole movie" : "Whole series";
  };

  const requestScope = (req: DeleteRequest): string => {
    if (req.target_scope) return req.target_scope;
    if (req.episode_number != null) return "episode";
    if (req.season_number != null) return "season";
    if (req.movie_version_id != null) return "movie_version";
    return req.media_type === "movie" ? "movie" : "series";
  };

  const targetDetailsHeading = (req: DeleteRequest): string => {
    if (requestScope(req) === "episode") return "Episode Details";
    if (requestScope(req) === "season") return "Season Details";
    return "Version Details";
  };

  const hasTargetDetails = (req: DeleteRequest): boolean =>
    ["movie_version", "season", "episode"].includes(requestScope(req));

  const submitApprove = async (form: HTMLFormElement) => {
    if (!approveTarget || approveSubmitting) return;
    approveValidationRequested = true;
    if (approveMode === "later" && !validateTime(form, approveTime)) return;
    approveSubmitting = true;
    try {
      const result = await post_api<DeleteRequest>(
        `/api/delete-requests/${approveTarget.id}/approve`,
        {
          admin_notes: approveNotes.trim() || null,
          ...(approveMode === "default"
            ? {}
            : {
                scheduled_at:
                  approveMode === "now"
                    ? null
                    : scheduledDeletionTime(approveTime),
              }),
        },
      );
      toast.success(
        result.scheduled_at
          ? `Deletion scheduled for ${formatDateTimeToLocaleString(result.scheduled_at)}.`
          : "Delete request approved and queued.",
      );
      approveDialogOpen = false;
      await loadRequests();
    } catch (e: any) {
      toast.error(e.message ?? "Failed to approve request.");
    } finally {
      approveSubmitting = false;
    }
  };

  const submitDeny = async () => {
    if (!denyTarget) return;
    denySubmitting = true;
    try {
      await post_api(`/api/delete-requests/${denyTarget.id}/deny`, {
        admin_notes: denyNotes.trim() || null,
      });
      toast.success("Delete request denied.");
      denyDialogOpen = false;
      await loadRequests();
    } catch (e: any) {
      toast.error(e.message ?? "Failed to deny request.");
    } finally {
      denySubmitting = false;
    }
  };

  const submitCancel = async () => {
    if (!cancelTarget) return;
    cancelSubmitting = true;
    try {
      await delete_api(`/api/delete-requests/${cancelTarget.id}`);
      toast.success("Delete request cancelled.");
      cancelDialogOpen = false;
      await loadRequests();
    } catch (e: any) {
      toast.error(e.message ?? "Failed to cancel request.");
    } finally {
      cancelSubmitting = false;
    }
  };

  onMount(() => {
    loadRequests();
  });

  $effect(() => {
    if (!hasQueuedExecution) {
      if (queuedExecutionRefreshInterval) {
        clearInterval(queuedExecutionRefreshInterval);
        queuedExecutionRefreshInterval = null;
      }
      return;
    }

    if (queuedExecutionRefreshInterval) {
      clearInterval(queuedExecutionRefreshInterval);
    }
    queuedExecutionRefreshInterval = window.setInterval(
      () => {
        void loadRequests(false);
      },
      requests.some((request) => request.scheduled_deletion_id) ? 30000 : 10000,
    );

    return () => {
      if (queuedExecutionRefreshInterval) {
        clearInterval(queuedExecutionRefreshInterval);
        queuedExecutionRefreshInterval = null;
      }
    };
  });

  onDestroy(() => {
    if (queuedExecutionRefreshInterval) {
      clearInterval(queuedExecutionRefreshInterval);
    }
  });
</script>

<div class="px-2.5 md:px-8 pb-2.5 md:pb-8 pt-4 md:pt-4">
  <div class="mx-auto max-w-7xl space-y-6">
    <RequestsFilterBar bind:searchQuery bind:statusFilter bind:sortOrder />

    {#if loading}
      <div class="flex items-center justify-center py-20">
        <Spinner class="size-10 text-primary" />
      </div>
    {:else if error}
      <ErrorBox {error} />
    {:else if filteredRequests.length === 0}
      <div class="rounded-xl border bg-card p-10 text-center">
        <p class="text-lg font-medium">No delete requests found</p>
      </div>
    {:else}
      <div class="grid gap-4 lg:grid-cols-[360px_minmax(0,1fr)]">
        <div class="overflow-hidden rounded-xl border bg-card">
          {#each filteredRequests as req (req.id)}
            <button
              class="w-full border-b p-4 text-left transition-colors hover:bg-muted/55 {selectedRequestId ===
              req.id
                ? 'bg-muted/65'
                : ''}"
              onclick={() => (selectedRequestId = req.id)}
            >
              <div class="flex items-start gap-3">
                <PosterThumb
                  mediaType={req.media_type}
                  posterUrl={req.poster_url}
                  posterSize={"154"}
                  tailWindElSize="w-28"
                  showMediaType={true}
                />
                <div class="min-w-0 flex-1">
                  <div class="flex items-start justify-between gap-2">
                    <div>
                      <p class="font-medium text-foreground">
                        {req.media_title}
                      </p>
                      <p class="text-sm text-muted-foreground">
                        Requested {formatDate(req.created_at)}
                      </p>
                      <p class="text-xs text-muted-foreground">
                        Target: {formatTarget(req)}
                      </p>
                    </div>
                    <RequestStatusBadge status={req.status} />
                  </div>
                  <div
                    class="mt-2 flex items-center gap-2 text-sm text-muted-foreground"
                  >
                    <MediaTypeBadge mediaType={req.media_type} />
                    <span>@{req.requested_by_username}</span>
                  </div>
                  {#if req.playback_deferral}
                    <p class="text-xs text-amber-500">
                      {req.playback_deferral.message}
                    </p>
                  {/if}
                  {#if req.schedule_state}
                    <p class="mt-2 text-sm text-muted-foreground">
                      Deletion: {req.schedule_state}{#if req.scheduled_at && req.schedule_state === "scheduled"}
                        · {formatDateTimeToLocaleString(req.scheduled_at)}{/if}
                    </p>
                  {/if}
                  {#if req.target_available === false}
                    <p class="mt-2 text-sm text-amber-500">
                      Requested version unavailable
                    </p>
                  {/if}
                  {#if req.execution_error}
                    <p class="mt-2 line-clamp-2 text-sm text-red-500">
                      {req.execution_error}
                    </p>
                  {/if}
                </div>
              </div>
            </button>
          {/each}
        </div>

        <div class="rounded-xl border bg-card p-6">
          {#if selectedRequest}
            <div class="space-y-6">
              <div class="flex items-start justify-between gap-4">
                <div>
                  <h2 class="text-2xl font-semibold text-foreground">
                    {selectedRequest.media_title}
                  </h2>
                  <p class="text-sm text-muted-foreground">
                    {#if selectedRequest.submitted_by_api_token_id != null}
                      Submitted {formatDate(selectedRequest.created_at)} by
                      {selectedRequest.submitted_by_api_token_name}
                      (API token #{selectedRequest.submitted_by_api_token_id})
                      on behalf of @{selectedRequest.requested_by_username}
                    {:else}
                      Requested {formatDate(selectedRequest.created_at)} by @{selectedRequest.requested_by_username}
                    {/if}
                  </p>
                </div>
                <RequestStatusBadge status={selectedRequest.status} />
              </div>

              <div class="grid gap-4 md:grid-cols-2">
                <div>
                  <p class="text-sm font-medium text-foreground">Target</p>
                  <p class="text-sm text-muted-foreground">
                    <MediaTypeBadge mediaType={selectedRequest.media_type} />
                    <span class="ml-2">{formatTarget(selectedRequest)}</span>
                  </p>
                </div>
                <div>
                  <p class="text-sm font-medium text-foreground">Execution</p>
                  <p class="text-sm text-muted-foreground">
                    {#if selectedRequest.executed_at}
                      Deleted {formatDate(selectedRequest.executed_at)}
                    {:else if selectedRequest.schedule_state}
                      Deletion {selectedRequest.schedule_state}
                      {#if selectedRequest.scheduled_at && selectedRequest.schedule_state === "scheduled"}
                        for {formatDateTimeToLocaleString(
                          selectedRequest.scheduled_at,
                        )}
                      {/if}
                    {:else if selectedRequest.status === ProtectionRequestStatus.Approved}
                      Approved, not completed
                    {:else}
                      Not executed
                    {/if}
                  </p>
                </div>
              </div>

              {#if hasTargetDetails(selectedRequest)}
                <div class="text-foreground/75">
                  <p class="mb-2 text-sm font-medium text-foreground">
                    {targetDetailsHeading(selectedRequest)}
                  </p>
                  <div class="flex flex-wrap gap-1.5">
                    <!-- filename -->
                    {#if selectedRequest.version_file_name}
                      <span
                        class="break-all rounded-full border bg-muted px-2.5 py-0.5 font-mono text-xs"
                        title={selectedRequest.version_file_name}
                      >
                        {selectedRequest.version_file_name}
                      </span>
                    {/if}
                    <!-- resolution -->
                    {#if selectedRequest.version_resolution ?? selectedRequest.season_resolution}
                      <span
                        class="rounded-full border bg-muted px-2.5 py-0.5 text-xs font-medium"
                      >
                        {cleanResolutionString(
                          selectedRequest.version_resolution ??
                            selectedRequest.season_resolution,
                        )}
                      </span>
                    {/if}
                    <!-- video codec -->
                    {#if selectedRequest.version_video_codec}
                      <span
                        class="rounded-full border bg-muted px-2.5 py-0.5 text-xs font-medium"
                      >
                        {selectedRequest.version_video_codec.toUpperCase()}
                      </span>
                    {/if}
                    <!-- season video codecs -->
                    {#if selectedRequest.season_video_codecs?.length}
                      {#each selectedRequest.season_video_codecs as codec}
                        <span
                          class="rounded-full border bg-muted px-2.5 py-0.5 text-xs font-medium"
                        >
                          {codec.toUpperCase()}
                        </span>
                      {/each}
                    {/if}
                    <!-- HDR -->
                    {#if selectedRequest.version_hdr ?? selectedRequest.season_hdr}
                      <span
                        class="rounded-full border bg-muted px-2.5 py-0.5 text-xs font-medium"
                      >
                        HDR
                      </span>
                    {/if}
                    <!-- dolby vision -->
                    {#if selectedRequest.version_dolby_vision ?? selectedRequest.season_dolby_vision}
                      <span
                        class="rounded-full border bg-muted px-2.5 py-0.5 text-xs font-medium"
                      >
                        Dolby Vision
                      </span>
                    {/if}
                    <!-- file size -->
                    {#if selectedRequest.version_size ?? selectedRequest.season_size}
                      <span
                        class="rounded-full border bg-muted px-2.5 py-0.5 text-xs font-medium"
                      >
                        {formatFileSize(
                          selectedRequest.version_size ??
                            selectedRequest.season_size,
                        )}
                      </span>
                    {/if}
                  </div>
                </div>
              {/if}

              {#if selectedRequest.target_available === false}
                <div
                  class="rounded-lg border border-amber-500/30 bg-amber-500/10 p-4 text-sm"
                >
                  <p class="font-medium">Requested version unavailable</p>
                  <p class="mt-1 text-muted-foreground">
                    The specific version requested for “{selectedRequest.media_title}”
                    is no longer available. This request cannot delete another
                    version or the whole movie.
                  </p>
                  {#if selectedRequest.status === ProtectionRequestStatus.Pending}
                    <p class="mt-2 text-muted-foreground">
                      {#if canManageRequests}
                        Deny this outdated request to clear it from the pending
                        list.
                      {:else}
                        Cancel this outdated request to clear it from the
                        pending list.
                      {/if}
                      To request deletion of a current version, open the movie in
                      Movies and choose Request Deletion.
                    </p>
                  {/if}
                </div>
              {/if}

              <div>
                <p class="mb-2 text-sm font-medium text-foreground">
                  Request Reason
                </p>
                <p
                  class="rounded-lg border bg-background/60 p-4 text-sm text-foreground"
                >
                  {selectedRequest.reason || "No reason provided"}
                </p>
              </div>

              {#if selectedRequest.status === ProtectionRequestStatus.Approved && !selectedRequest.scheduled_deletion_id && !selectedRequest.executed_at && !selectedRequest.execution_error && !selectedRequest.playback_deferral && selectedRequest.target_available !== false}
                <div>
                  <p class="mb-2 text-sm font-medium text-amber-500">
                    Execution Status
                  </p>
                  <p
                    class="rounded-lg border border-amber-500/30 bg-amber-500/10 p-4 text-sm text-amber-200"
                  >
                    This request has been approved and queued for background
                    execution.
                  </p>
                </div>
              {/if}

              {#if selectedRequest.admin_notes}
                <div>
                  <p class="mb-2 text-sm font-medium text-foreground">
                    Admin Notes
                  </p>
                  <p
                    class="rounded-lg border bg-background/60 p-4 text-sm text-foreground"
                  >
                    {selectedRequest.admin_notes}
                  </p>
                </div>
              {/if}

              {#if selectedRequest.playback_deferral}
                <div
                  class="rounded-lg border border-amber-500/30 bg-amber-500/10 p-4 text-sm"
                >
                  <p>{selectedRequest.playback_deferral.message}</p>
                  {#each selectedRequest.playback_deferral.completed_steps ?? [] as step}
                    <p class="text-muted-foreground">{step}</p>
                  {/each}
                  <p class="text-muted-foreground">
                    Checked {formatDate(
                      selectedRequest.playback_deferral.checked_at,
                    )}. Retry when playback has ended.
                  </p>
                </div>
              {/if}

              {#if selectedRequest.execution_error}
                <div>
                  <p class="mb-2 text-sm font-medium text-red-500">
                    Execution Error
                  </p>
                  <p
                    class="rounded-lg border border-red-500/30 bg-red-500/10 p-4 text-sm text-red-200"
                  >
                    {selectedRequest.execution_error}
                  </p>
                </div>
              {/if}

              <div class="flex flex-wrap gap-3">
                {#if canManageRequests && selectedRequest.status === ProtectionRequestStatus.Approved && !selectedRequest.scheduled_deletion_id && !selectedRequest.executed_at && (selectedRequest.execution_error || selectedRequest.playback_deferral)}
                  <Button
                    disabled={retrySubmitting ||
                      selectedRequest.target_available === false}
                    onclick={() => retryRequest(selectedRequest)}
                  >
                    Retry deletion
                  </Button>
                {/if}
                {#if canManageRequests && selectedRequest.scheduled_deletion_id && ["scheduled", "blocked", "failed"].includes(selectedRequest.schedule_state ?? "")}
                  <Button
                    onclick={() => openSchedule(selectedRequest, "reschedule")}
                  >
                    Reschedule deletion
                  </Button>
                  <Button
                    variant="secondary"
                    onclick={() => openSchedule(selectedRequest, "cancel")}
                  >
                    Cancel deletion
                  </Button>
                {/if}
                {#if canManageRequests && selectedRequest.status === ProtectionRequestStatus.Pending}
                  <!-- approve delete request -->
                  <Button
                    disabled={approvalOptionsLoading ||
                      selectedRequest.target_available === false}
                    onclick={() => openApprove(selectedRequest)}
                  >
                    <CheckCircle class="size-4" /> Approve
                  </Button>

                  <!-- deny delete request -->
                  <Button
                    variant="secondary"
                    onclick={() => openDeny(selectedRequest)}
                  >
                    <XCircle class="size-4" /> Deny
                  </Button>
                {/if}

                <!-- cancel delete request -->
                {#if selectedRequest.status === ProtectionRequestStatus.Pending && selectedRequest.requested_by_user_id === $auth.user?.id}
                  <Button
                    variant="destructive"
                    onclick={() => openCancel(selectedRequest)}
                  >
                    <Trash2 class="size-4" /> Cancel Request
                  </Button>
                {/if}
              </div>
            </div>
          {:else}
            <p class="text-muted-foreground">
              Select a request to view details.
            </p>
          {/if}
        </div>
      </div>
    {/if}
  </div>
</div>

<!-- modals -->
<!-- approve delete request -->
<Dialog.Root bind:open={approveDialogOpen}>
  <Dialog.Content
    class="max-h-[90dvh] overflow-y-auto sm:max-w-xl text-foreground"
  >
    <Dialog.Header>
      <Dialog.Title>Approve Delete Request</Dialog.Title>
      <Dialog.Description>
        {#if approveTarget}
          Choose when to delete <strong>{approveTarget.media_title}</strong>.
        {/if}
      </Dialog.Description>
    </Dialog.Header>
    <form
      method="post"
      action={approveTarget
        ? `/api/delete-requests/${approveTarget.id}/approve`
        : undefined}
      onsubmit={(event) => {
        event.preventDefault();
        void submitApprove(event.currentTarget);
      }}
    >
      <div class="space-y-3 py-4">
        <fieldset class="space-y-2">
          <legend class="mb-2 font-medium">Deletion timing</legend>
          <label class="flex min-h-10 items-center gap-2">
            <input
              type="radio"
              name="approval-timing"
              value="default"
              bind:group={approveMode}
            />
            Use configured grace period ({approveGraceDays} days)
          </label>
          <label class="flex min-h-10 items-center gap-2">
            <input
              type="radio"
              name="approval-timing"
              value="now"
              bind:group={approveMode}
            /> Delete now
          </label>
          <label class="flex min-h-10 items-center gap-2">
            <input
              type="radio"
              name="approval-timing"
              value="later"
              bind:group={approveMode}
            /> Choose date/time
          </label>
        </fieldset>
        {#if approveMode === "later"}
          <DeletionTiming
            mode="later"
            allowNow={false}
            bind:value={approveTime}
            validationRequested={approveValidationRequested}
          />
        {:else if approveMode === "default" && approveGraceDays > 0}
          <p class="text-sm text-muted-foreground">
            Deletion will run at or after approximately {formatDateTimeToLocaleString(
              approveDefaultTime,
            )} in your local timezone. The grace period starts on approval.
          </p>
        {:else}
          <p class="text-sm text-muted-foreground">
            Deletion will be queued immediately after approval.
          </p>
        {/if}
        <Label for="approve-notes">Admin notes (optional)</Label>
        <Textarea
          id="approve-notes"
          name="admin_notes"
          bind:value={approveNotes}
          placeholder="Admin notes (optional)"
          rows={4}
        />
      </div>
      <Dialog.Footer>
        <Button
          type="button"
          variant="secondary"
          onclick={() => (approveDialogOpen = false)}
        >
          Cancel
        </Button>
        <Button
          variant="destructive"
          type="submit"
          disabled={approveSubmitting}
        >
          {approveSubmitting ? "Approving..." : "Approve deletion"}
        </Button>
      </Dialog.Footer>
    </form>
  </Dialog.Content>
</Dialog.Root>

<Dialog.Root bind:open={scheduleDialogOpen}>
  <Dialog.Content
    class="max-h-[90dvh] overflow-y-auto sm:max-w-xl text-foreground"
  >
    <Dialog.Header>
      <Dialog.Title>
        {scheduleAction === "cancel"
          ? "Cancel scheduled deletion"
          : "Reschedule deletion"}
      </Dialog.Title>
      <Dialog.Description>
        {scheduleTarget?.media_title}. {scheduleAction === "cancel"
          ? "Approval history will be kept. Normal cleanup rules apply again; canceling does not protect the media."
          : "Choose a future deletion time. Protection and playback will be checked when it runs."}
      </Dialog.Description>
    </Dialog.Header>
    <form
      method="post"
      action={`/api/media/scheduled-deletions/${scheduleTarget?.scheduled_deletion_id}/${scheduleAction}`}
      onsubmit={(event) => {
        event.preventDefault();
        void submitSchedule(event.currentTarget);
      }}
    >
      {#if scheduleAction === "reschedule"}
        <div class="py-4">
          <DeletionTiming
            mode="later"
            allowNow={false}
            bind:value={scheduleTime}
            validationRequested={scheduleValidationRequested}
          />
        </div>
      {/if}
      <Dialog.Footer>
        <Button
          type="button"
          variant="secondary"
          onclick={() => (scheduleDialogOpen = false)}
        >
          Back
        </Button>
        <Button type="submit" disabled={scheduleSubmitting}>
          {scheduleSubmitting
            ? "Saving..."
            : scheduleAction === "cancel"
              ? "Cancel deletion"
              : "Reschedule deletion"}
        </Button>
      </Dialog.Footer>
    </form>
  </Dialog.Content>
</Dialog.Root>

<!-- deny delete request -->
<Dialog.Root bind:open={denyDialogOpen}>
  <Dialog.Content class="sm:max-w-xl text-foreground">
    <Dialog.Header>
      <Dialog.Title>Deny Delete Request</Dialog.Title>
      <Dialog.Description>
        {#if denyTarget}
          Denying delete request for <strong>{denyTarget.media_title}</strong>.
        {/if}
      </Dialog.Description>
    </Dialog.Header>
    <div class="space-y-3 py-4">
      <Textarea
        bind:value={denyNotes}
        placeholder="Explain why this request is being denied..."
        rows={4}
      />
    </div>
    <Dialog.Footer>
      <Button variant="secondary" onclick={() => (denyDialogOpen = false)}>
        Cancel
      </Button>
      <Button onclick={submitDeny} disabled={denySubmitting}>
        {denySubmitting ? "Denying..." : "Deny"}
      </Button>
    </Dialog.Footer>
  </Dialog.Content>
</Dialog.Root>

<!-- cancel delete request -->
<Dialog.Root bind:open={cancelDialogOpen}>
  <Dialog.Content class="sm:max-w-lg text-foreground">
    <Dialog.Header>
      <Dialog.Title>Cancel Delete Request</Dialog.Title>
      <Dialog.Description>
        {#if cancelTarget}
          Are you sure you want to cancel your delete request for <strong>
            {cancelTarget.media_title}
          </strong>?
        {/if}
      </Dialog.Description>
    </Dialog.Header>
    <Dialog.Footer>
      <Button variant="secondary" onclick={() => (cancelDialogOpen = false)}>
        Keep
      </Button>
      <Button
        variant="destructive"
        onclick={submitCancel}
        disabled={cancelSubmitting}
      >
        {cancelSubmitting ? "Cancelling..." : "Cancel Request"}
      </Button>
    </Dialog.Footer>
  </Dialog.Content>
</Dialog.Root>
