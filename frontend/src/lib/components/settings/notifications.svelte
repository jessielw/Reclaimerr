<script lang="ts">
  import { onMount } from "svelte";
  import type { Component } from "svelte";
  import { get_api, post_api, delete_api } from "$lib/api";
  import { NotificationChannel, NotificationType } from "$lib/types/shared";
  import type { NotificationEmailStatus } from "$lib/types/shared";
  import SmtpSettings from "./notifications/smtp-settings.svelte";
  import EmailTemplates from "./notifications/email-templates.svelte";
  import RestrictedDestinations from "./notifications/restricted-destinations.svelte";
  import Mail from "@lucide/svelte/icons/mail";
  import MessageSquare from "@lucide/svelte/icons/message-square";
  import { Button } from "$lib/components/ui/button/index.js";
  import { Switch } from "$lib/components/ui/switch/index.js";
  import { Badge } from "$lib/components/ui/badge/index.js";
  import Spinner from "$lib/components/ui/spinner/spinner.svelte";
  import Plus from "@lucide/svelte/icons/plus";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import TestTube from "@lucide/svelte/icons/test-tube";
  import Save from "@lucide/svelte/icons/save";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Check from "@lucide/svelte/icons/check";
  import X from "@lucide/svelte/icons/x";
  import { toast } from "svelte-sonner";
  import { Input } from "$lib/components/ui/input/index.js";
  import { Textarea } from "$lib/components/ui/textarea/index.js";
  import * as Select from "$lib/components/ui/select/index.js";

  interface Props {
    userRole: string;
    svgIcon: Component | null;
  }
  let { userRole, svgIcon }: Props = $props();

  interface NotificationConfig {
    id: number;
    enabled: boolean;
    name: string;
    channel: NotificationChannel;
    url: string;
    targetEmail: string;
    newCleanupCandidates: boolean;
    cleanupFilesRemoved: boolean;
    requestApproved: boolean;
    requestDeclined: boolean;
    adminMessage: boolean;
    taskFailure: boolean;
    adminNewDeleteRequest: boolean;
    adminNewProtectionRequest: boolean;
    adminRequestCancelled: boolean;
    adminDeleteExecutionFailed: boolean;
    updateAvailable: boolean;
    deleteRequestExecutionSucceeded: boolean;
    deleteRequestExecutionFailed: boolean;
    requesterLeavingSoon: boolean;
    preferences: Record<string, { detail: string; max_items?: number }>;
    // set by the server: non-admin destinations outside the built-in services
    // stay `pending` (and are never delivered to) until an admin approves them
    approval: string | null;
  }

  let loading = $state(false);
  let saving = $state(false);
  let testingIndex = $state<number | null>(null);
  let notifications = $state<NotificationConfig[]>([]);
  let expandedStates = $state<Record<number, boolean>>({});
  let editingTitle = $state<number | null>(null);
  let editedTitleValue = $state("");
  let isAdmin = $derived(userRole === "admin");
  let emailStatus = $state<NotificationEmailStatus>({
    available: false,
    account_email: null,
    already_configured: false,
    template_events: [],
    template_event_types: [],
    template_everyone: [],
  });

  const isEmail = (n: NotificationConfig) =>
    n.channel === NotificationChannel.SystemEmail;
  // an administrator sent this event's template to every Email destination, so
  // the dropdown no longer decides what is sent
  const isTemplateForced = (n: NotificationConfig, type: string) =>
    isEmail(n) && emailStatus.template_everyone.includes(type);
  // The server allows one email destination per user, so the add button goes
  // away once the list already holds one (saved or not).
  let hasEmailDestination = $derived(notifications.some(isEmail));
  const emailRecipient = (n: NotificationConfig) =>
    (isAdmin ? n.targetEmail.trim() : "") || emailStatus.account_email || "";

  // map enum values to camelCase property keys
  type NotificationKey = keyof Omit<
    NotificationConfig,
    | "id"
    | "enabled"
    | "name"
    | "channel"
    | "url"
    | "targetEmail"
    | "preferences"
    | "approval"
  >;

  const notificationTypeMap: Record<NotificationType, NotificationKey> = {
    [NotificationType.NewCleanupCandidates]: "newCleanupCandidates",
    [NotificationType.CleanupFilesRemoved]: "cleanupFilesRemoved",
    [NotificationType.RequestApproved]: "requestApproved",
    [NotificationType.RequestDeclined]: "requestDeclined",
    [NotificationType.AdminMessage]: "adminMessage",
    [NotificationType.TaskFailure]: "taskFailure",
    [NotificationType.AdminNewDeleteRequest]: "adminNewDeleteRequest",
    [NotificationType.AdminNewProtectionRequest]: "adminNewProtectionRequest",
    [NotificationType.AdminRequestCancelled]: "adminRequestCancelled",
    [NotificationType.AdminDeleteExecutionFailed]: "adminDeleteExecutionFailed",
    [NotificationType.UpdateAvailable]: "updateAvailable",
    [NotificationType.DeleteRequestExecutionSucceeded]:
      "deleteRequestExecutionSucceeded",
    [NotificationType.DeleteRequestExecutionFailed]:
      "deleteRequestExecutionFailed",
    [NotificationType.RequesterLeavingSoon]: "requesterLeavingSoon",
  };

  const defaultPreferences = () => ({
    [NotificationType.NewCleanupCandidates]: {
      detail: "top_n_summary",
      max_items: 5,
    },
    [NotificationType.CleanupFilesRemoved]: { detail: "standard" },
    [NotificationType.RequestApproved]: { detail: "standard" },
    [NotificationType.RequestDeclined]: { detail: "standard" },
    [NotificationType.AdminMessage]: { detail: "standard" },
    [NotificationType.TaskFailure]: { detail: "standard" },
    [NotificationType.AdminNewDeleteRequest]: { detail: "standard" },
    [NotificationType.AdminNewProtectionRequest]: { detail: "standard" },
    [NotificationType.AdminRequestCancelled]: { detail: "standard" },
    [NotificationType.AdminDeleteExecutionFailed]: { detail: "standard" },
    [NotificationType.DeleteRequestExecutionSucceeded]: { detail: "standard" },
    [NotificationType.DeleteRequestExecutionFailed]: { detail: "standard" },
    [NotificationType.RequesterLeavingSoon]: { detail: "standard" },
    [NotificationType.UpdateAvailable]: { detail: "standard" },
  });

  const normalizedPreferences = (
    raw: Record<string, { detail?: string; max_items?: number }> | undefined,
  ) => {
    const defaults = defaultPreferences();
    if (!raw) return defaults;
    return {
      ...defaults,
      ...raw,
      [NotificationType.NewCleanupCandidates]: {
        ...defaults[NotificationType.NewCleanupCandidates],
        ...(raw[NotificationType.NewCleanupCandidates] ?? {}),
      },
    };
  };

  // notification type metadata
  const notificationTypes = [
    {
      type: NotificationType.NewCleanupCandidates,
      label: "New Cleanup Candidates",
      description: "Notified when new media is marked for potential cleanup",
      adminOnly: false,
    },
    {
      type: NotificationType.CleanupFilesRemoved,
      label: "Cleanup Files Removed",
      description: "Get a summary after Reclaimerr removes media files",
      adminOnly: false,
    },
    {
      type: NotificationType.RequestApproved,
      label: "Request Approved",
      description: "Notified when your media requests are approved",
      adminOnly: false,
    },
    {
      type: NotificationType.RequestDeclined,
      label: "Request Declined",
      description: "Notified when your media requests are declined",
      adminOnly: false,
    },
    {
      type: NotificationType.AdminMessage,
      label: "Admin Messages",
      description: "Receive messages from administrators",
      adminOnly: false,
    },
    {
      type: NotificationType.TaskFailure,
      label: "Task Failures",
      description: "Notified when scheduled tasks fail (Admin only)",
      adminOnly: true,
    },
    {
      type: NotificationType.AdminNewDeleteRequest,
      label: "New Deletion Requests",
      description: "Notified when a user submits a deletion request",
      adminOnly: true,
    },
    {
      type: NotificationType.AdminNewProtectionRequest,
      label: "New Protection Requests",
      description: "Notified when a user submits a protection request",
      adminOnly: true,
    },
    {
      type: NotificationType.AdminRequestCancelled,
      label: "Request Cancellations",
      description: "Notified when a user cancels a pending request",
      adminOnly: true,
    },
    {
      type: NotificationType.AdminDeleteExecutionFailed,
      label: "Deletion Execution Failures",
      description: "Notified when an approved deletion fails",
      adminOnly: true,
    },
    {
      type: NotificationType.DeleteRequestExecutionSucceeded,
      label: "Deletion Completed",
      description: "Notified when your approved deletion finishes",
      adminOnly: false,
    },
    {
      type: NotificationType.DeleteRequestExecutionFailed,
      label: "Deletion Failed",
      description: "Notified when your approved deletion fails",
      adminOnly: false,
    },
    {
      type: NotificationType.RequesterLeavingSoon,
      label: "Your Requests Leaving Soon",
      description:
        "Notified before something you requested in Seerr is deleted automatically",
      adminOnly: false,
    },
    {
      type: NotificationType.UpdateAvailable,
      label: "Update Available",
      description: "Notified once when a newer Reclaimerr release is published",
      adminOnly: true,
    },
  ];

  // load existing notifications from API
  async function loadNotifications() {
    try {
      loading = true;
      const data = await get_api<
        Array<{
          id: number;
          enabled: boolean;
          name: string | null;
          channel: NotificationChannel;
          url: string | null;
          target_email: string | null;
          new_cleanup_candidates: boolean;
          cleanup_files_removed: boolean;
          request_approved: boolean;
          request_declined: boolean;
          admin_message: boolean;
          task_failure: boolean;
          admin_new_delete_request: boolean;
          admin_new_protection_request: boolean;
          admin_request_cancelled: boolean;
          admin_delete_execution_failed: boolean;
          update_available: boolean;
          delete_request_execution_succeeded: boolean;
          delete_request_execution_failed: boolean;
          requester_leaving_soon: boolean;
          preferences?: Record<string, { detail?: string; max_items?: number }>;
          approval?: string | null;
        }>
      >("/api/settings/notifications");

      notifications = data.map((n) => ({
        id: n.id,
        enabled: n.enabled,
        name: n.name || "",
        channel: n.channel ?? NotificationChannel.Apprise,
        url: n.url ?? "",
        targetEmail: n.target_email ?? "",
        newCleanupCandidates: n.new_cleanup_candidates,
        cleanupFilesRemoved: n.cleanup_files_removed,
        requestApproved: n.request_approved,
        requestDeclined: n.request_declined,
        adminMessage: n.admin_message,
        taskFailure: n.task_failure,
        adminNewDeleteRequest: n.admin_new_delete_request,
        adminNewProtectionRequest: n.admin_new_protection_request,
        adminRequestCancelled: n.admin_request_cancelled,
        adminDeleteExecutionFailed: n.admin_delete_execution_failed,
        updateAvailable: n.update_available,
        deleteRequestExecutionSucceeded: n.delete_request_execution_succeeded,
        deleteRequestExecutionFailed: n.delete_request_execution_failed,
        requesterLeavingSoon: n.requester_leaving_soon,
        preferences: normalizedPreferences(n.preferences),
        approval: n.approval ?? null,
      }));
    } catch (err: any) {
      toast.error(`Failed to load notifications: ${err.message}`);
    } finally {
      loading = false;
    }
  }

  // markdown is what makes apprise send a discord embed instead of plain text
  const DISCORD_WEBHOOK_PLACEHOLDER = "WEBHOOK_ID/WEBHOOK_TOKEN";
  const DISCORD_PRESET_URL =
    `discord://Reclaimerr@${DISCORD_WEBHOOK_PLACEHOLDER}?format=markdown` +
    "&avatar_url=https://raw.githubusercontent.com/jessielw/Reclaimerr/refs/heads/main/public/logo.png";

  // add new notification with default values
  function addNotification(
    channel: NotificationChannel = NotificationChannel.Apprise,
    preset: { name: string; url: string } | null = null,
  ) {
    const newId = Date.now() * -1; // generate a unique negative ID for new notifications
    notifications = [
      ...notifications,
      {
        id: newId,
        enabled: true,
        name:
          preset?.name ??
          (channel === NotificationChannel.SystemEmail ? "Email" : ""),
        channel,
        url: preset?.url ?? "",
        targetEmail: "",
        newCleanupCandidates: false,
        cleanupFilesRemoved: false,
        requestApproved: false,
        requestDeclined: false,
        adminMessage: false,
        taskFailure: false,
        adminNewDeleteRequest: false,
        adminNewProtectionRequest: false,
        adminRequestCancelled: false,
        adminDeleteExecutionFailed: false,
        updateAvailable: false,
        deleteRequestExecutionSucceeded: false,
        deleteRequestExecutionFailed: false,
        requesterLeavingSoon: true,
        preferences: defaultPreferences(),
        approval: null,
      },
    ];
    expandedStates[newId] = true; // auto-expand new notification
  }

  // save notification to API (create or update)
  async function saveNotification(index: number) {
    const notification = notifications[index];
    if (isEmail(notification)) {
      if (!emailRecipient(notification)) {
        toast.error(
          "No recipient address. Set an email address on your account, or enter one below.",
        );
        return;
      }
    } else if (!notification.url.trim()) {
      toast.error("Apprise URL is required");
      return;
    }

    try {
      saving = true;
      const payload = {
        id: notification.id > 0 ? notification.id : undefined,
        enabled: notification.enabled,
        name: notification.name.trim() || null,
        channel: notification.channel,
        url: isEmail(notification) ? null : notification.url,
        target_email:
          isEmail(notification) && isAdmin
            ? notification.targetEmail.trim() || null
            : null,
        new_cleanup_candidates: notification.newCleanupCandidates,
        cleanup_files_removed: notification.cleanupFilesRemoved,
        request_approved: notification.requestApproved,
        request_declined: notification.requestDeclined,
        admin_message: notification.adminMessage,
        task_failure: notification.taskFailure,
        admin_new_delete_request: notification.adminNewDeleteRequest,
        admin_new_protection_request: notification.adminNewProtectionRequest,
        admin_request_cancelled: notification.adminRequestCancelled,
        admin_delete_execution_failed: notification.adminDeleteExecutionFailed,
        update_available: notification.updateAvailable,
        delete_request_execution_succeeded:
          notification.deleteRequestExecutionSucceeded,
        delete_request_execution_failed:
          notification.deleteRequestExecutionFailed,
        requester_leaving_soon: notification.requesterLeavingSoon,
        preferences: notification.preferences,
      };

      const response = await post_api<{
        message: string;
        data: {
          id: number;
          enabled: boolean;
          name: string | null;
          channel: NotificationChannel;
          url: string | null;
          target_email: string | null;
          new_cleanup_candidates: boolean;
          cleanup_files_removed: boolean;
          request_approved: boolean;
          request_declined: boolean;
          admin_message: boolean;
          task_failure: boolean;
          admin_new_delete_request: boolean;
          admin_new_protection_request: boolean;
          admin_request_cancelled: boolean;
          admin_delete_execution_failed: boolean;
          update_available: boolean;
          delete_request_execution_succeeded: boolean;
          delete_request_execution_failed: boolean;
          requester_leaving_soon: boolean;
          preferences?: Record<string, { detail?: string; max_items?: number }>;
          approval?: string | null;
        };
      }>("/api/settings/notifications", payload);

      // update the notification with the returned data
      const oldId = notifications[index].id;
      notifications[index] = {
        id: response.data.id,
        enabled: response.data.enabled,
        name: response.data.name || "",
        channel: response.data.channel ?? NotificationChannel.Apprise,
        url: response.data.url ?? "",
        targetEmail: response.data.target_email ?? "",
        newCleanupCandidates: response.data.new_cleanup_candidates,
        cleanupFilesRemoved: response.data.cleanup_files_removed,
        requestApproved: response.data.request_approved,
        requestDeclined: response.data.request_declined,
        adminMessage: response.data.admin_message,
        taskFailure: response.data.task_failure,
        adminNewDeleteRequest: response.data.admin_new_delete_request,
        adminNewProtectionRequest: response.data.admin_new_protection_request,
        adminRequestCancelled: response.data.admin_request_cancelled,
        adminDeleteExecutionFailed: response.data.admin_delete_execution_failed,
        updateAvailable: response.data.update_available,
        deleteRequestExecutionSucceeded:
          response.data.delete_request_execution_succeeded,
        deleteRequestExecutionFailed:
          response.data.delete_request_execution_failed,
        requesterLeavingSoon: response.data.requester_leaving_soon,
        preferences: normalizedPreferences(response.data.preferences),
        approval: response.data.approval ?? null,
      };

      // update expanded state if ID changed (new notification saved)
      if (oldId !== response.data.id) {
        delete expandedStates[oldId];
        expandedStates[response.data.id] = expandedStates[oldId] ?? true;
      }

      toast.success(response.message);
    } catch (err: any) {
      toast.error(`Failed to save notification: ${err.message}`);
    } finally {
      saving = false;
    }
  }

  // delete notification
  async function deleteNotification(index: number) {
    const notification = notifications[index];
    if (notification.id < 0) {
      // just remove from list if not saved yet
      notifications = notifications.filter((_, i) => i !== index);
      return;
    }

    try {
      saving = true;
      await delete_api(`/api/settings/notifications/${notification.id}`);
      notifications = notifications.filter((_, i) => i !== index);
      delete expandedStates[notification.id];
      toast.success("Notification deleted successfully");
    } catch (err: any) {
      toast.error(`Failed to delete notification: ${err.message}`);
    } finally {
      saving = false;
    }
  }

  // toggle notification type on/off
  function toggleNotificationType(index: number, type: NotificationType) {
    const key = notificationTypeMap[type];
    notifications[index][key] = !notifications[index][key];
  }

  // toggle collapsible section
  function toggleExpanded(id: number) {
    expandedStates[id] = !expandedStates[id];
  }

  // edit title
  function startEditingTitle(index: number) {
    editingTitle = index;
    editedTitleValue = notifications[index].name;
  }

  // save edited title
  function saveTitle(index: number) {
    notifications[index].name = editedTitleValue.trim();
    editingTitle = null;
  }

  // cancel editing title
  function cancelEditTitle() {
    editingTitle = null;
    editedTitleValue = "";
  }

  // test notification
  async function testNotification(index: number) {
    const notification = notifications[index];
    if (isEmail(notification)) {
      if (!emailRecipient(notification)) {
        toast.error(
          "No recipient address. Set an email address on your account, or enter one below.",
        );
        return;
      }
    } else if (!notification.url.trim()) {
      toast.error("Apprise URL is required to test");
      return;
    } else if (notification.approval === "pending") {
      toast.error("An administrator needs to approve this destination first");
      return;
    }

    try {
      testingIndex = index;
      await post_api("/api/settings/notifications/test", {
        channel: notification.channel,
        url: isEmail(notification) ? null : notification.url,
        target_email: isEmail(notification)
          ? notification.targetEmail.trim() || null
          : null,
      });
      toast.success("Test notification sent successfully!");
    } catch (err: any) {
      toast.error(err.message, { duration: 15000 });
    } finally {
      testingIndex = null;
    }
  }

  // whether an email destination can be offered at all
  async function loadEmailStatus() {
    try {
      emailStatus = await get_api<NotificationEmailStatus>(
        "/api/settings/notifications/email-status",
      );
    } catch (err: any) {
      // a missing status only hides the email option, it is not worth a toast
      console.warn(`Failed to load email status: ${err.message}`);
    }
  }

  // Called when an admin changes the SMTP settings above. Reloading the list
  // would discard any unsaved destination the user has open, so it only
  // happens when the bulk enable actually created rows to show.
  async function refreshAfterSmtpChange(destinationsCreated: boolean) {
    await loadEmailStatus();
    if (destinationsCreated) {
      await loadNotifications();
    }
  }

  // load notifications on component mount
  onMount(() => {
    loadNotifications();
    loadEmailStatus();
  });
</script>

<div class="space-y-6">
  <div class="mb-6">
    <h2 class="flex items-center gap-3 text-xl font-semibold text-foreground">
      {console.log(svgIcon)}
      {#if svgIcon}
        {@const Icon = svgIcon}
        <Icon class="size-5" aria-hidden="true" />
      {/if}
      <span class="align-middle">Notifications</span>
    </h2>
    <p class="mt-1 text-sm text-muted-foreground">
      Configure Apprise notification services to receive alerts about media
      cleanup and requests
    </p>
  </div>

  {#if loading}
    <div
      class="flex p-8 text-center items-center justify-center text-muted-foreground gap-3"
    >
      <Spinner class="w-12 h-12 text-primary" />
    </div>
  {:else}
    {#if isAdmin}
      <SmtpSettings onChanged={refreshAfterSmtpChange} />
      <!-- templates only apply to email, so wait until email is set up -->
      {#if emailStatus.available}
        <EmailTemplates onChanged={loadEmailStatus} />
      {/if}
      <RestrictedDestinations />
    {/if}

    <!-- add notification buttons -->
    <div class="flex flex-wrap justify-end gap-3 mb-4">
      {#if emailStatus.available && !hasEmailDestination}
        <Button
          variant="outline"
          onclick={() => addNotification(NotificationChannel.SystemEmail)}
          class="gap-2"
        >
          <Mail />
          Add Email
        </Button>
      {/if}
      <Button
        variant="outline"
        onclick={() =>
          addNotification(NotificationChannel.Apprise, {
            name: "Discord",
            url: DISCORD_PRESET_URL,
          })}
        class="gap-2"
      >
        <MessageSquare />
        Add Discord
      </Button>
      <Button onclick={() => addNotification()} class="gap-2">
        <Plus />
        Add Notification Service
      </Button>
    </div>

    <!-- notifications list -->
    {#if notifications.length === 0}
      <div
        class="p-8 text-center border border-border rounded-lg bg-muted/20 text-muted-foreground"
      >
        <p>No notification services configured yet</p>
        <p class="text-sm mt-2">
          Click "Add Notification Service" to get started
        </p>
      </div>
    {:else}
      <div class="space-y-4">
        {#each notifications as notification, index}
          <div class="border border-border rounded-lg bg-card">
            <!-- collapsible header -->
            <div
              class="flex items-center justify-between p-4 hover:bg-muted/20
                transition-colors gap-3"
              onclick={() => toggleExpanded(notification.id)}
              role="button"
              tabindex="0"
              onkeydown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  toggleExpanded(notification.id);
                }
              }}
            >
              <!-- left side: chevron + title -->
              <div class="flex items-center gap-2 flex-1 min-w-0">
                <div class="shrink-0">
                  {#if expandedStates[notification.id]}
                    <ChevronDown class="size-5 text-muted-foreground" />
                  {:else}
                    <ChevronRight class="size-5 text-muted-foreground" />
                  {/if}
                </div>

                <h3
                  class="text-base md:text-lg font-medium text-foreground truncate"
                >
                  {notification.name || `Notification Service ${index + 1}`}
                </h3>
                {#if notification.approval === "pending"}
                  <Badge variant="outline" class="shrink-0">
                    Awaiting approval
                  </Badge>
                {/if}
              </div>

              <!-- right side: desktop only controls -->
              <div
                class="hidden md:flex items-center gap-3 shrink-0"
                onclick={(e) => e.stopPropagation()}
                role="none"
              >
                <label class="flex items-center gap-2">
                  <span class="text-sm text-foreground">Enabled</span>
                  <Switch
                    checked={notification.enabled}
                    onCheckedChange={(checked) =>
                      (notifications[index].enabled = checked)}
                  />
                </label>
                <Button
                  variant="destructive"
                  size="icon-sm"
                  onclick={() => deleteNotification(index)}
                  disabled={saving}
                >
                  <Trash2 />
                </Button>
              </div>
            </div>

            <!-- collapsible content -->
            {#if expandedStates[notification.id]}
              <div
                class="px-4 md:px-6 pb-6 pt-4 space-y-4 border-t border-border"
              >
                <!-- mobile controls -->
                <div
                  class="flex md:hidden flex-col gap-3 pb-4 border-b border-border"
                >
                  <!-- edit title -->
                  <div>
                    <div
                      class="block text-xs font-medium text-muted-foreground mb-1.5"
                    >
                      Service Name
                    </div>
                    <div class="flex items-center gap-2">
                      {#if editingTitle === index}
                        <Input
                          type="text"
                          bind:value={editedTitleValue}
                          onkeydown={(e) => {
                            if (e.key === "Enter") saveTitle(index);
                            if (e.key === "Escape") cancelEditTitle();
                          }}
                          placeholder="Enter a name..."
                          class="input-hover-el px-3 py-2 bg-background border border-input rounded-lg 
                            text-foreground focus:outline-none focus:ring-2 focus:ring-ring text-sm flex-1"
                          maxlength={50}
                        />
                        <Button
                          size="icon"
                          variant="default"
                          class="shrink-0"
                          onclick={() => saveTitle(index)}
                        >
                          <Check />
                        </Button>
                        <Button
                          size="icon"
                          variant="ghost"
                          class="shrink-0"
                          onclick={() => cancelEditTitle()}
                        >
                          <X />
                        </Button>
                      {:else}
                        <Input
                          type="text"
                          value={notification.name || ""}
                          readonly
                          disabled
                          placeholder="Click pencil to edit..."
                          class="px-3 py-2 bg-background border border-input rounded-lg 
                            text-foreground focus:outline-none focus:ring-2 focus:ring-ring text-sm flex-1"
                        />
                        <Button
                          size="icon"
                          variant="outline"
                          class="shrink-0"
                          onclick={() => startEditingTitle(index)}
                        >
                          <Pencil class="size-4" />
                        </Button>
                      {/if}
                    </div>
                  </div>

                  <!-- enable toggle and delete -->
                  <div class="flex items-center justify-between gap-3">
                    <label class="flex items-center gap-2">
                      <span class="text-sm text-foreground">Enabled</span>
                      <Switch
                        checked={notification.enabled}
                        onCheckedChange={(checked) =>
                          (notifications[index].enabled = checked)}
                      />
                    </label>
                    <Button
                      variant="destructive"
                      size="icon-sm"
                      onclick={() => deleteNotification(index)}
                      disabled={saving}
                    >
                      <Trash2 />
                    </Button>
                  </div>
                </div>

                <!-- desktop edit title -->
                <div class="hidden md:block">
                  <div class="block text-sm font-medium text-foreground mb-2">
                    Service Name
                  </div>
                  <div class="flex items-center gap-2">
                    {#if editingTitle === index}
                      <Input
                        type="text"
                        bind:value={editedTitleValue}
                        onkeydown={(e) => {
                          if (e.key === "Enter") saveTitle(index);
                          if (e.key === "Escape") cancelEditTitle();
                        }}
                        placeholder="Enter a name..."
                        class="input-hover-el px-3 py-2 bg-background border border-input rounded-lg 
                          text-foreground focus:outline-none focus:ring-2 focus:ring-ring text-sm flex-1"
                        maxlength={50}
                      />
                      <Button
                        size="icon"
                        variant="default"
                        onclick={() => saveTitle(index)}
                      >
                        <Check />
                      </Button>
                      <Button
                        size="icon"
                        variant="ghost"
                        onclick={() => cancelEditTitle()}
                      >
                        <X />
                      </Button>
                    {:else}
                      <Input
                        type="text"
                        value={notification.name || ""}
                        readonly
                        disabled
                        placeholder="Click pencil to edit..."
                        class="px-3 py-2 bg-background border border-input rounded-lg 
                          text-foreground focus:outline-none focus:ring-2 focus:ring-ring text-sm flex-1"
                      />
                      <Button
                        size="icon"
                        variant="outline"
                        onclick={() => startEditingTitle(index)}
                      >
                        <Pencil />
                      </Button>
                    {/if}
                  </div>
                  <p class="mt-1 text-xs text-muted-foreground">
                    Give this notification service a memorable name (optional)
                  </p>
                </div>

                <!-- destination: an email address, or an apprise url -->
                {#if isEmail(notification)}
                  <div>
                    <label
                      for="target-email-{index}"
                      class="block text-sm font-medium text-foreground mb-2"
                    >
                      Deliver to
                    </label>
                    <Input
                      id="target-email-{index}"
                      type="text"
                      bind:value={notification.targetEmail}
                      disabled={!isAdmin}
                      placeholder={emailStatus.account_email ||
                        "Enter an email address"}
                      class="input-hover-el text-sm"
                    />
                    <p class="mt-1 text-xs text-muted-foreground">
                      {#if !isAdmin}
                        {#if emailStatus.account_email}
                          Sent through the server's email settings to your
                          account address,
                          <strong>{emailStatus.account_email}</strong>.
                        {:else}
                          Your account has no email address. Add one on the
                          Account tab.
                        {/if}
                      {:else if notification.targetEmail.trim()}
                        Sent through the server's email settings to this
                        address.
                      {:else if emailStatus.account_email}
                        Sent through the server's email settings to your account
                        address, <strong>{emailStatus.account_email}</strong>.
                        Enter an address above to use a different one.
                      {:else}
                        Your account has no email address. Add one on the
                        Account tab, or enter an address above.
                      {/if}
                    </p>
                  </div>
                {:else}
                  <div>
                    <label
                      for="url-{index}"
                      class="block text-sm font-medium text-foreground mb-2"
                    >
                      Apprise URL
                    </label>
                    <Textarea
                      id="url-{index}"
                      bind:value={notification.url}
                      placeholder="e.g., discord://webhook_id/webhook_token or tgram://bot_token/chat_id"
                      class="input-hover-el font-mono text-sm"
                      rows={3}
                    ></Textarea>
                    {#if notification.url.includes(DISCORD_WEBHOOK_PLACEHOLDER)}
                      <p
                        class="mt-1 text-xs text-amber-600 dark:text-amber-400"
                      >
                        Replace <code>WEBHOOK_ID/WEBHOOK_TOKEN</code> with the
                        last two parts of your Discord webhook URL (<code>
                          https://discord.com/api/webhooks/ID/TOKEN
                        </code>).
                      </p>
                    {/if}
                    {#if !isAdmin}
                      <p class="mt-1 text-xs text-muted-foreground">
                        Discord, Telegram, Slack, Pushover, Pushbullet and
                        ntfy.sh work right away. Any other service is saved as
                        pending and needs an administrator to approve it before
                        it sends anything.
                      </p>
                    {/if}
                    {#if notification.approval === "pending"}
                      <p
                        class="mt-1 text-xs text-amber-600 dark:text-amber-400"
                      >
                        Awaiting administrator approval. Nothing is sent to this
                        destination until then, and editing the URL asks for
                        approval again.
                      </p>
                    {/if}
                    <p class="mt-1 text-xs text-muted-foreground">
                      Enter your Apprise-compatible notification URL. See <a
                        href="https://appriseit.com/getting-started/universal-syntax/"
                        target="_blank"
                        class="text-primary hover:underline"
                      >
                        Apprise documentation
                      </a>
                      for supported
                      <a
                        href="https://appriseit.com/services/"
                        target="_blank"
                        class="text-primary hover:underline"
                      >
                        services
                      </a>
                    </p>
                  </div>
                {/if}

                <!-- notification types -->
                <div>
                  <h4 class="text-sm font-medium text-foreground mb-3">
                    Notification Types
                  </h4>
                  <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
                    {#each notificationTypes as notifType}
                      {#if !notifType.adminOnly || isAdmin}
                        {@const labelId = `notification-${index}-${notifType.type}`}
                        <label
                          class="flex items-start flex-wrap gap-3 p-3 border border-border rounded-lg
                            hover:bg-muted/50 transition-colors"
                        >
                          <Switch
                            aria-labelledby={labelId}
                            aria-describedby={`${labelId}-description`}
                            checked={notification[
                              notificationTypeMap[notifType.type]
                            ]}
                            onCheckedChange={() =>
                              toggleNotificationType(index, notifType.type)}
                            class="mt-0.5"
                          />
                          <div class="flex-1">
                            <div class="flex items-center gap-2">
                              <span
                                id={labelId}
                                class="text-sm font-medium text-foreground"
                              >
                                {notifType.label}
                              </span>
                              {#if notifType.adminOnly}
                                <Badge variant="secondary" class="text-xs">
                                  Admin Only
                                </Badge>
                              {/if}
                            </div>
                            <p
                              id={`${labelId}-description`}
                              class="text-xs text-muted-foreground mt-0.5"
                            >
                              {notifType.description}
                            </p>
                            {#if notifType.type === NotificationType.NewCleanupCandidates}
                              <div
                                class="mt-2 flex flex-wrap items-center gap-2"
                              >
                                <Select.Root
                                  type="single"
                                  disabled={isTemplateForced(
                                    notification,
                                    NotificationType.NewCleanupCandidates,
                                  )}
                                  value={notification.preferences[
                                    NotificationType.NewCleanupCandidates
                                  ]?.detail ?? "top_n_summary"}
                                  onValueChange={(value) => {
                                    notification.preferences[
                                      NotificationType.NewCleanupCandidates
                                    ] = {
                                      ...notification.preferences[
                                        NotificationType.NewCleanupCandidates
                                      ],
                                      detail: value,
                                    };
                                  }}
                                >
                                  <Select.Trigger class="h-8 min-w-40 text-xs ">
                                    {#if isTemplateForced(notification, NotificationType.NewCleanupCandidates)}
                                      Template (set by admin)
                                    {:else if notification.preferences[NotificationType.NewCleanupCandidates]?.detail === "count_only"}
                                      Count only
                                    {:else if notification.preferences[NotificationType.NewCleanupCandidates]?.detail === "top_n_with_reasons"}
                                      Top N with reasons
                                    {:else if notification.preferences[NotificationType.NewCleanupCandidates]?.detail === "template"}
                                      Template
                                    {:else}
                                      Top N summary
                                    {/if}
                                  </Select.Trigger>
                                  <Select.Content>
                                    <Select.Item value="count_only">
                                      Count only
                                    </Select.Item>
                                    <Select.Item value="top_n_summary">
                                      Top N summary
                                    </Select.Item>
                                    <Select.Item value="top_n_with_reasons">
                                      Top N with reasons
                                    </Select.Item>
                                    {#if isEmail(notification) && emailStatus.template_event_types.includes(NotificationType.NewCleanupCandidates)}
                                      <Select.Item
                                        value="template"
                                        disabled={!emailStatus.template_events.includes(
                                          NotificationType.NewCleanupCandidates,
                                        )}
                                      >
                                        {emailStatus.template_events.includes(
                                          NotificationType.NewCleanupCandidates,
                                        )
                                          ? "Template"
                                          : "Template (none saved yet)"}
                                      </Select.Item>
                                    {/if}
                                  </Select.Content>
                                </Select.Root>
                                <Input
                                  type="number"
                                  min={1}
                                  max={20}
                                  class="h-8 w-24 text-xs"
                                  value={String(
                                    notification.preferences[
                                      NotificationType.NewCleanupCandidates
                                    ]?.max_items ?? 5,
                                  )}
                                  oninput={(e) => {
                                    const parsed = Number(
                                      e.currentTarget.value || "5",
                                    );
                                    notification.preferences[
                                      NotificationType.NewCleanupCandidates
                                    ] = {
                                      ...notification.preferences[
                                        NotificationType.NewCleanupCandidates
                                      ],
                                      max_items: Number.isFinite(parsed)
                                        ? Math.min(Math.max(parsed, 1), 20)
                                        : 5,
                                    };
                                  }}
                                />
                                <span class="text-xs text-muted-foreground">
                                  max items
                                </span>
                              </div>
                            {:else}
                              <div class="mt-2">
                                <Select.Root
                                  type="single"
                                  disabled={isTemplateForced(
                                    notification,
                                    notifType.type,
                                  )}
                                  value={notification.preferences[
                                    notifType.type
                                  ]?.detail ?? "standard"}
                                  onValueChange={(value) => {
                                    notification.preferences[notifType.type] = {
                                      ...notification.preferences[
                                        notifType.type
                                      ],
                                      detail: value,
                                    };
                                  }}
                                >
                                  <Select.Trigger class="h-8 min-w-28 text-xs ">
                                    {isTemplateForced(
                                      notification,
                                      notifType.type,
                                    )
                                      ? "Template (set by admin)"
                                      : notification.preferences[notifType.type]
                                            ?.detail === "compact"
                                        ? "Compact"
                                        : notification.preferences[
                                              notifType.type
                                            ]?.detail === "template"
                                          ? "Template"
                                          : "Standard"}
                                  </Select.Trigger>
                                  <Select.Content>
                                    <Select.Item value="compact">
                                      Compact
                                    </Select.Item>
                                    <Select.Item value="standard">
                                      Standard
                                    </Select.Item>
                                    {#if isEmail(notification) && emailStatus.template_event_types.includes(notifType.type)}
                                      <Select.Item
                                        value="template"
                                        disabled={!emailStatus.template_events.includes(
                                          notifType.type,
                                        )}
                                      >
                                        {emailStatus.template_events.includes(
                                          notifType.type,
                                        )
                                          ? "Template"
                                          : "Template (none saved yet)"}
                                      </Select.Item>
                                    {/if}
                                  </Select.Content>
                                </Select.Root>
                              </div>
                            {/if}
                          </div>
                        </label>
                      {/if}
                    {/each}
                  </div>
                </div>

                <!-- controls -->
                <div class="flex justify-end gap-2 pt-2">
                  <!-- test -->
                  <Button
                    onclick={() => testNotification(index)}
                    disabled={testingIndex !== null || saving}
                    class="gap-2"
                  >
                    {#if testingIndex === index}
                      <Spinner class="size-4" />
                    {:else}
                      <TestTube class="size-4" />
                    {/if}
                    Test
                  </Button>
                  <!-- save -->
                  <Button
                    onclick={() => saveNotification(index)}
                    disabled={testingIndex !== null || saving}
                    class="gap-2"
                  >
                    {#if saving}
                      <Spinner class="size-4" />
                    {:else}
                      <Save class="size-4" />
                    {/if}
                    Save
                  </Button>
                </div>
              </div>
            {/if}
          </div>
        {/each}
      </div>
    {/if}
  {/if}
</div>
