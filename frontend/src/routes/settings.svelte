<script lang="ts">
  import { onMount } from "svelte";
  import { delete_api, get_api, post_api } from "$lib/api";
  import ServiceConfigForm from "$lib/components/settings/service-config-form.svelte";
  import MetadataProviderStatusPanel from "$lib/components/settings/metadata-provider-status-panel.svelte";
  import InstanceManagerBar from "$lib/components/settings/instance-manager-bar.svelte";
  import MediaServers from "$lib/components/settings/media-servers.svelte";
  import Notifications from "$lib/components/settings/notifications.svelte";
  import Logs from "$lib/components/settings/logs.svelte";
  import Tasks from "$lib/components/settings/tasks/tasks.svelte";
  import Account from "$lib/components/settings/account.svelte";
  import Users from "$lib/components/settings/users.svelte";
  import About from "$lib/components/settings/about.svelte";
  import General from "$lib/components/settings/general.svelte";
  import Authentication from "$lib/components/settings/authentication.svelte";
  import Integrations from "$lib/components/settings/integrations.svelte";
  import UserSignals from "$lib/components/settings/user-signals.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import * as AlertDialog from "$lib/components/ui/alert-dialog/index.js";
  import { Label } from "$lib/components/ui/label/index.js";
  import Spinner from "$lib/components/ui/spinner/spinner.svelte";
  import TestButton from "$lib/components/test-button.svelte";
  import * as Select from "$lib/components/ui/select";
  import Save from "@lucide/svelte/icons/save";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import Plus from "@lucide/svelte/icons/plus";
  import Wrench from "@lucide/svelte/icons/wrench";
  import Bell from "@lucide/svelte/icons/bell";
  import ScrollText from "@lucide/svelte/icons/scroll-text";
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import Server from "@lucide/svelte/icons/server";
  import RadarrSVG from "$lib/components/svgs/radarr-svg.svelte";
  import SonarrSVG from "$lib/components/svgs/sonarr-svg.svelte";
  import SeerrSVG from "$lib/components/svgs/seerr-svg.svelte";
  import TautulliSVG from "$lib/components/svgs/tautulli-svg.svelte";
  import TracearrSVG from "$lib/components/svgs/tracearr-svg.svelte";
  import BookAlert from "@lucide/svelte/icons/book-alert";
  import UserCog from "@lucide/svelte/icons/user-cog";
  import KeyRound from "@lucide/svelte/icons/key-round";
  import Webhook from "@lucide/svelte/icons/webhook";
  import { toast } from "svelte-sonner";
  import { toTitleCase } from "$lib/utils/strings";
  import {
    SettingsTab,
    Permission,
    MEDIA_SERVERS,
    type MetadataProviderStatusResponse,
  } from "$lib/types/shared";
  import { auth } from "$lib/stores/auth";

  type Tab = {
    id: SettingsTab;
    label: string;
    icon: any;
    desc?: string;
    baseUrlPlaceholder?: string;
    adminOnly?: boolean;
    lockName?: boolean;
    hideBaseUrl?: boolean;
    showExternalUrl?: boolean;
  };

  type TabGroup = {
    label: string;
    tabs: Tab[];
    adminOnly?: boolean;
  };

  interface ServiceConfig {
    id?: number | null;
    name?: string;
    enabled: boolean;
    baseUrl: string;
    apiKey: string;
    extraSettings?: Record<string, any>;
  }

  type ServiceState = {
    config: ServiceConfig;
    apiKeyIsSet: boolean;
  };

  type ConfirmIntent =
    | { kind: "switch-instance"; serviceId: string; targetId: number | null }
    | { kind: "new-instance"; serviceId: string }
    | { kind: "delete-instance"; serviceId: string };

  // Non-media-server configuration tabs. Media servers are managed by MediaServers.
  const serviceTabs = [
    SettingsTab.Radarr,
    SettingsTab.Sonarr,
    SettingsTab.Scryer,
    SettingsTab.Seerr,
    SettingsTab.Tautulli,
    SettingsTab.Tracearr,
    SettingsTab.MDBList,
    SettingsTab.OMDb,
  ];
  const metadataProviderTabs = [SettingsTab.MDBList, SettingsTab.OMDb];

  const DEFAULT_SERVICE_NAMES: Partial<Record<string, string>> = {
    [SettingsTab.MDBList]: "MDBList",
    [SettingsTab.OMDb]: "OMDb",
  };

  const DEFAULT_SERVICE_BASE_URLS: Partial<Record<string, string>> = {
    [SettingsTab.MDBList]: "https://api.mdblist.com",
    [SettingsTab.OMDb]: "https://www.omdbapi.com",
  };

  const serviceDisplayName = (serviceId: string) =>
    DEFAULT_SERVICE_NAMES[serviceId] ?? toTitleCase(serviceId);

  const serviceBaseUrl = (serviceId: string, value?: string | null) => {
    const baseUrl = (value ?? "").trim();
    return baseUrl || DEFAULT_SERVICE_BASE_URLS[serviceId] || "";
  };

  const isMetadataProviderTab = (serviceId: string) =>
    metadataProviderTabs.includes(serviceId as SettingsTab);

  // default extra settings are sent when saved and keep initial form fields populated.
  const DEFAULT_EXTRA_SETTINGS: Partial<Record<string, Record<string, any>>> = {
    [SettingsTab.Radarr]: { timeout: 300 },
    [SettingsTab.Sonarr]: { timeout: 300 },
    [SettingsTab.Tracearr]: { timeout: 30, server_bindings: [] },
    [SettingsTab.MDBList]: {
      request_limit: 950,
      supporter_mode: false,
      request_delay_seconds: 1.0,
    },
    [SettingsTab.OMDb]: { request_limit: 950 },
  };

  // organize tabs into groups
  const tabGroups: TabGroup[] = [
    {
      label: "Services",
      adminOnly: true,
      tabs: [
        {
          id: SettingsTab.MediaServers,
          label: "Media Servers",
          icon: Server,
          adminOnly: true,
        },
        {
          id: SettingsTab.Radarr,
          label: "Radarr",
          icon: RadarrSVG,
          desc: "Enable this to integrate with Radarr for movie management and automated cleanup",
          baseUrlPlaceholder: "e.g. http://localhost:7878",
          adminOnly: true,
          showExternalUrl: true,
        },
        {
          id: SettingsTab.Sonarr,
          label: "Sonarr",
          icon: SonarrSVG,
          desc: "Enable this to integrate with Sonarr for series management and automated cleanup",
          baseUrlPlaceholder: "e.g. http://localhost:8989",
          adminOnly: true,
          showExternalUrl: true,
        },
        {
          id: SettingsTab.Seerr,
          label: "Seerr",
          icon: SeerrSVG,
          desc: "Enable this to use Seerr request data for cleanup rules and to synchronize media deletions",
          baseUrlPlaceholder: "e.g. http://localhost:5055",
          adminOnly: true,
          showExternalUrl: true,
        },
        {
          id: SettingsTab.Scryer,
          label: "Scryer",
          icon: Server,
          desc: "Test read-only access to your Scryer version and library list. Create an API key in Scryer under Profile → API keys.",
          baseUrlPlaceholder: "e.g. http://localhost:8080",
          adminOnly: true,
          lockName: true,
        },
        {
          id: SettingsTab.Tautulli,
          label: "Tautulli",
          icon: TautulliSVG,
          desc: "Enable this to improve Plex playback history by supplementing it with data from Tautulli",
          baseUrlPlaceholder: "e.g. http://localhost:8181",
          adminOnly: true,
          lockName: true,
        },
        {
          id: SettingsTab.Tracearr,
          label: "Tracearr",
          icon: TracearrSVG,
          desc: "Use Tracearr public API v2 as the authoritative durable playback history source for selected media servers",
          baseUrlPlaceholder: "e.g. http://localhost:3000",
          adminOnly: true,
          lockName: true,
        },
      ],
    },
    {
      label: "Metadata Providers",
      adminOnly: true,
      tabs: [
        {
          id: SettingsTab.MDBList,
          label: "MDBList",
          icon: KeyRound,
          desc:
            "Enable this to allow Reclaimerr to collect metadata for Rotten Tomatoes, Metacritic, " +
            "Trakt, and Letterboxd.",
          baseUrlPlaceholder: "https://api.mdblist.com",
          adminOnly: true,
          lockName: true,
          hideBaseUrl: true,
        },
        {
          id: SettingsTab.OMDb,
          label: "OMDb",
          icon: KeyRound,
          desc: "Enable this to fill/supplement Tomatometer and Metacritic metadata",
          baseUrlPlaceholder: "https://www.omdbapi.com",
          adminOnly: true,
          lockName: true,
          hideBaseUrl: true,
        },
      ],
    },
    {
      label: "System",
      tabs: [
        { id: SettingsTab.Account, label: "Account", icon: UserCog },
        {
          id: SettingsTab.Authentication,
          label: "Authentication",
          icon: KeyRound,
          adminOnly: true,
        },
        {
          id: SettingsTab.Integrations,
          label: "Integrations",
          icon: Webhook,
          adminOnly: true,
        },
        {
          id: SettingsTab.General,
          label: "General",
          icon: Wrench,
          adminOnly: true,
        },
        { id: SettingsTab.Notifications, label: "Notifications", icon: Bell },
        {
          id: SettingsTab.Tasks,
          label: "Tasks",
          icon: CalendarClock,
          adminOnly: true,
        },
        {
          id: SettingsTab.Logs,
          label: "Logs",
          icon: ScrollText,
          adminOnly: true,
        },
        {
          id: SettingsTab.Users,
          label: "Users",
          icon: UserCog,
          adminOnly: true,
        },
        {
          id: SettingsTab.UserSignals,
          label: "User Signals",
          icon: UserCog,
          adminOnly: true,
        },
      ],
    },
    {
      label: "Info",
      tabs: [{ id: SettingsTab.About, label: "About", icon: BookAlert }],
    },
  ];

  // filter tabs based on user role
  const isAdmin = $derived($auth.user?.role === "admin");
  const canManageUsers = $derived(
    isAdmin || ($auth.user?.permissions ?? []).includes(Permission.ManageUsers),
  );
  const filteredTabGroups = $derived(
    tabGroups
      .filter((group) => !group.adminOnly || isAdmin)
      .map((group) => ({
        ...group,
        tabs: group.tabs.filter((tab) => {
          if (tab.id === SettingsTab.Users) {
            return canManageUsers;
          }
          return !tab.adminOnly || isAdmin;
        }),
      }))
      .filter((group) => group.tabs.length > 0),
  );

  // flatten for easier lookup
  const tabs: Tab[] = $derived(
    filteredTabGroups.flatMap((group) => group.tabs),
  );

  // states
  let loading = $state(false);
  let testingService = $state(false);
  let savingService = $state(false);
  let metadataProviderStatus = $state<MetadataProviderStatusResponse | null>(
    null,
  );
  let metadataProviderStatusLoading = $state(false);
  let metadataProviderStatusError = $state<string | null>(null);
  type TestStatus = "idle" | "loading" | "success" | "error";
  type ScryerConnection = {
    version: string;
    libraries: { id: string; name: string; facet: string }[];
  };
  let scryerConnection = $state<ScryerConnection | null>(null);
  let serviceTestStatus = $state<Record<SettingsTab, TestStatus>>({
    [SettingsTab.Radarr]: "idle",
    [SettingsTab.Sonarr]: "idle",
    [SettingsTab.Scryer]: "idle",
    [SettingsTab.Seerr]: "idle",
    [SettingsTab.Tautulli]: "idle",
    [SettingsTab.Tracearr]: "idle",
    [SettingsTab.MDBList]: "idle",
    [SettingsTab.OMDb]: "idle",
    [SettingsTab.MediaServers]: "idle",
    [SettingsTab.Jellyfin]: "idle",
    [SettingsTab.Emby]: "idle",
    [SettingsTab.Plex]: "idle",
    [SettingsTab.Silo]: "idle",
    [SettingsTab.General]: "idle",
    [SettingsTab.Authentication]: "idle",
    [SettingsTab.Integrations]: "idle",
    [SettingsTab.UserSignals]: "idle",
    [SettingsTab.Tasks]: "idle",
    [SettingsTab.Notifications]: "idle",
    [SettingsTab.Logs]: "idle",
    [SettingsTab.Account]: "idle",
    [SettingsTab.Rules]: "idle",
    [SettingsTab.Users]: "idle",
    [SettingsTab.About]: "idle",
  });

  // set initial active tab to first available tab for user
  let activeTab = $state(
    $auth.user?.role === "admin"
      ? SettingsTab.MediaServers
      : SettingsTab.Notifications,
  );

  // empty state for a service
  const emptyServiceState = (serviceId?: string): ServiceState => ({
    config: {
      enabled: true,
      name: serviceId ? serviceDisplayName(serviceId) : "",
      baseUrl: serviceId ? (DEFAULT_SERVICE_BASE_URLS[serviceId] ?? "") : "",
      apiKey: "",
      extraSettings: serviceId ? (DEFAULT_EXTRA_SETTINGS[serviceId] ?? {}) : {},
    },
    apiKeyIsSet: false,
  });

  let serviceState = $state<Record<string, ServiceState>>({
    [SettingsTab.Radarr]: emptyServiceState(SettingsTab.Radarr),
    [SettingsTab.Sonarr]: emptyServiceState(SettingsTab.Sonarr),
    [SettingsTab.Scryer]: emptyServiceState(SettingsTab.Scryer),
    [SettingsTab.Seerr]: emptyServiceState(SettingsTab.Seerr),
    [SettingsTab.Tautulli]: emptyServiceState(SettingsTab.Tautulli),
    [SettingsTab.Tracearr]: emptyServiceState(SettingsTab.Tracearr),
    [SettingsTab.MDBList]: emptyServiceState(SettingsTab.MDBList),
    [SettingsTab.OMDb]: emptyServiceState(SettingsTab.OMDb),
  });
  // Service tabs that can hold several named instances at once. A Seerr
  // usually sits beside each media server, so it belongs here with the arrs.
  const MULTI_INSTANCE_TABS: string[] = [
    SettingsTab.Radarr,
    SettingsTab.Sonarr,
    SettingsTab.Seerr,
  ];
  const isMultiInstanceTab = (serviceId: string) =>
    MULTI_INSTANCE_TABS.includes(serviceId);

  let arrInstances = $state<Record<string, ServiceConfig[]>>({
    [SettingsTab.Radarr]: [],
    [SettingsTab.Sonarr]: [],
    [SettingsTab.Seerr]: [],
  });
  let showConfirmDialog = $state(false);
  let confirmTitle = $state("");
  let confirmDescription = $state("");
  let confirmActionLabel = $state("Confirm");
  let confirmActionClass = $state("hover");
  let confirmIntent = $state<ConfirmIntent | null>(null);

  type TracearrCandidate = {
    id: string;
    name: string;
    server_type?: string | null;
    match: "confirmed" | "conflict" | "unverified";
    matches: number;
    contradictions: number;
    checked: number;
  };

  type TracearrMediaServer = {
    service_config_id: number;
    name: string;
    server_type: string;
    candidates: TracearrCandidate[];
    recommended_tracearr_server_id?: string | null;
  };

  let tracearrDiscovery = $state<{
    media_servers: TracearrMediaServer[];
  } | null>(null);
  let discoveringTracearr = $state(false);
  let tautulliPlexServers = $state<Array<{ id: number; name: string }>>([]);

  // helper to get instance name for select trigger
  const getArrInstanceName = (serviceId: string, id: number | null) => {
    if (id === null) return null;
    const instance = (arrInstances[serviceId] ?? []).find(
      (item) => item.id === id,
    );
    if (!instance) return null;
    return `${instance.name}${instance.enabled ? "" : " (disabled)"}`;
  };

  // helper to check if current config has unsaved changes compared to loaded instances
  const hasDirtyConfig = (serviceId: string) => {
    const current = serviceState[serviceId as SettingsTab].config;
    const saved = (arrInstances[serviceId] ?? []).find(
      (x) => x.id === current.id,
    );
    if (!saved) {
      return !!(
        current.baseUrl.trim() ||
        current.apiKey.trim() ||
        (current.name ?? "").trim() !== serviceDisplayName(serviceId) ||
        current.enabled
      );
    }
    return (
      current.name !== saved.name ||
      current.enabled !== saved.enabled ||
      current.baseUrl !== saved.baseUrl ||
      JSON.stringify(current.extraSettings ?? {}) !==
        JSON.stringify(saved.extraSettings ?? {}) ||
      !!current.apiKey.trim()
    );
  };

  // confirm dialog handlers
  const openConfirmDialog = (
    intent: ConfirmIntent,
    options: {
      title: string;
      description: string;
      actionLabel: string;
      destructive?: boolean;
    },
  ) => {
    confirmIntent = intent;
    confirmTitle = options.title;
    confirmDescription = options.description;
    confirmActionLabel = options.actionLabel;
    confirmActionClass = options.destructive
      ? "hover bg-destructive text-destructive-foreground hover:bg-destructive/90"
      : "hover";
    showConfirmDialog = true;
  };

  const closeConfirmDialog = () => {
    showConfirmDialog = false;
    confirmIntent = null;
  };

  // handlers for arr instance selection/creation/deletion with confirm dialog if dirty config exists
  const applyArrInstanceSelection = (serviceId: string, id: number | null) => {
    const instance = arrInstances[serviceId]?.find((item) => item.id === id);
    if (!instance) return;
    serviceTestStatus[serviceId as SettingsTab] = "idle";
    serviceState[serviceId as SettingsTab].config = {
      ...instance,
      apiKey: "",
      extraSettings: resolveExtraSettings(instance.extraSettings, serviceId),
    };
    serviceState[serviceId as SettingsTab].apiKeyIsSet = true;
  };

  // create new instance draft with confirm if dirty
  const createNewArrInstanceDraft = (serviceId: string) => {
    serviceTestStatus[serviceId as SettingsTab] = "idle";
    serviceState[serviceId as SettingsTab] = emptyServiceState(serviceId);
  };

  // instance selection with confirm if dirty
  const selectArrInstance = (serviceId: string, id: number | null) => {
    if (hasDirtyConfig(serviceId)) {
      openConfirmDialog(
        { kind: "switch-instance", serviceId, targetId: id },
        {
          title: "Discard Unsaved Changes?",
          description:
            "You have unsaved changes. Switching instances will discard them.",
          actionLabel: "Discard and Switch",
        },
      );
      return;
    }
    applyArrInstanceSelection(serviceId, id);
  };

  // delete instance with confirm
  const newArrInstance = (serviceId: string) => {
    if (hasDirtyConfig(serviceId)) {
      openConfirmDialog(
        { kind: "new-instance", serviceId },
        {
          title: "Discard Unsaved Changes?",
          description:
            "You have unsaved changes. Creating a new draft will discard them.",
          actionLabel: "Discard and Create",
        },
      );
      return;
    }
    createNewArrInstanceDraft(serviceId);
  };

  // perform instance deletion
  const performDeleteArrInstance = async (serviceId: string) => {
    const current = serviceState[serviceId as SettingsTab].config;
    if (!current.id) return;
    try {
      const response: {
        message: string;
        data: {
          affected_rules?: Array<{ id: number; name: string }>;
          disabled_rule_count?: number;
          removed_path_mappings?: number;
          removed_requester_mappings?: number;
        };
      } = await delete_api(`/api/settings/service/${current.id}`);
      if (serviceId === SettingsTab.Scryer) {
        scryerConnection = null;
        serviceTestStatus[SettingsTab.Scryer] = "idle";
      }
      arrInstances[serviceId] = (arrInstances[serviceId] ?? []).filter(
        (x) => x.id !== current.id,
      );
      const next = (arrInstances[serviceId] ?? [])[0];
      if (next?.id) selectArrInstance(serviceId, next.id);
      else {
        serviceState[serviceId as SettingsTab] = emptyServiceState(serviceId);
        serviceState[serviceId as SettingsTab].config.enabled = false;
      }
      toast.success(response.message);
      const affectedRules = response.data.affected_rules ?? [];
      const disabledRuleCount = response.data.disabled_rule_count ?? 0;
      const removedMappings = response.data.removed_path_mappings ?? 0;
      const removedRequesterMappings =
        response.data.removed_requester_mappings ?? 0;
      if (affectedRules.length || removedMappings || removedRequesterMappings) {
        toast.warning(
          [
            affectedRules.length
              ? `${affectedRules.length} dependent rule target(s) were updated${
                  disabledRuleCount
                    ? `; ${disabledRuleCount} rule(s) with no targets were disabled`
                    : ""
                }`
              : "",
            removedMappings
              ? `${removedMappings} scoped path mapping(s) were removed`
              : "",
            removedRequesterMappings
              ? `${removedRequesterMappings} requester watch mapping(s) were removed`
              : "",
          ]
            .filter(Boolean)
            .join(". "),
          { duration: 8000 },
        );
      }
    } catch (err: any) {
      toast.error(
        `Error deleting ${serviceDisplayName(serviceId)} instance: ${err.message}`,
      );
    }
  };

  // delete instance with confirm
  const deleteArrInstance = (serviceId: string) => {
    const current = serviceState[serviceId as SettingsTab].config;
    if (!current.id) return;
    openConfirmDialog(
      { kind: "delete-instance", serviceId },
      {
        title: "Delete Instance",
        description: `Permanently delete ${current.name ?? serviceDisplayName(serviceId)}? This cannot be undone.`,
        actionLabel: "Delete",
        destructive: true,
      },
    );
  };

  // handler for confirm dialog action button
  const confirmPendingAction = async () => {
    const intent = confirmIntent;
    if (!intent) return;
    closeConfirmDialog();

    if (intent.kind === "switch-instance") {
      applyArrInstanceSelection(intent.serviceId, intent.targetId);
      return;
    }

    if (intent.kind === "new-instance") {
      createNewArrInstanceDraft(intent.serviceId);
      return;
    }

    await performDeleteArrInstance(intent.serviceId);
  };

  // Clear a connection result when the configuration changes.
  const handleServiceChange = (event: CustomEvent) => {
    const { field, value } = event.detail;
    serviceTestStatus[activeTab] = "idle";
    if (activeTab === SettingsTab.Scryer) scryerConnection = null;
    if (
      activeTab === SettingsTab.Tracearr &&
      (field === "baseUrl" || field === "apiKey")
    ) {
      tracearrDiscovery = null;
    }
    if (field === "enabled") serviceState[activeTab].config.enabled = value;
    else if (field === "name") serviceState[activeTab].config.name = value;
    else if (field === "baseUrl")
      serviceState[activeTab].config.baseUrl = value;
    else if (field === "apiKey") serviceState[activeTab].config.apiKey = value;
    else if (field.startsWith("extraSettings.")) {
      const key = field.slice("extraSettings.".length);
      serviceState[activeTab].config.extraSettings = {
        ...(serviceState[activeTab].config.extraSettings ?? {}),
        [key]: value,
      };
    }
  };

  const currentTracearrBindings = () =>
    (serviceState[SettingsTab.Tracearr].config.extraSettings?.server_bindings ??
      []) as Array<{
      service_config_id: number;
      service_config_name?: string;
      tracearr_server_id: string;
      tracearr_server_name: string;
      server_type: string;
    }>;

  const setTracearrBinding = (
    mediaServer: TracearrMediaServer,
    tracearrServerId: string,
  ) => {
    // a Tracearr server can only be bound once, so picking one already used by
    // another media server moves it rather than producing an unsavable pair
    const existing = currentTracearrBindings().filter(
      (binding) =>
        binding.service_config_id !== mediaServer.service_config_id &&
        binding.tracearr_server_id !== tracearrServerId,
    );
    const candidate = mediaServer.candidates.find(
      (item) => item.id === tracearrServerId,
    );
    const bindings = candidate
      ? [
          ...existing,
          {
            service_config_id: mediaServer.service_config_id,
            service_config_name: mediaServer.name,
            tracearr_server_id: candidate.id,
            tracearr_server_name: candidate.name,
            server_type: mediaServer.server_type,
          },
        ]
      : existing;
    serviceState[SettingsTab.Tracearr].config.extraSettings = {
      ...(serviceState[SettingsTab.Tracearr].config.extraSettings ?? {}),
      server_bindings: bindings,
    };
  };

  const discoverTracearrServers = async () => {
    const config = serviceState[SettingsTab.Tracearr].config;
    discoveringTracearr = true;
    try {
      const payload: Record<string, unknown> = {
        id: config.id,
        base_url: config.baseUrl.replace(/\/+$/, ""),
      };
      if (config.apiKey) payload.api_key = config.apiKey;
      tracearrDiscovery = await post_api(
        "/api/settings/tracearr/discover",
        payload,
      );
      for (const mediaServer of tracearrDiscovery?.media_servers ?? []) {
        const bindings = currentTracearrBindings();
        const hasBinding = bindings.some(
          (binding) =>
            binding.service_config_id === mediaServer.service_config_id,
        );
        const recommended = mediaServer.recommended_tracearr_server_id;
        const recommendedTaken = bindings.some(
          (binding) => binding.tracearr_server_id === recommended,
        );
        if (!hasBinding && recommended && !recommendedTaken) {
          setTracearrBinding(mediaServer, recommended);
        }
      }
      toast.success("Tracearr servers discovered");
    } catch (err: any) {
      tracearrDiscovery = null;
      toast.error(`Tracearr discovery failed: ${err.message}`);
    } finally {
      discoveringTracearr = false;
    }
  };

  // helper to resolve extra settings with defaults (used when loading settings from backend,
  // if backend doesn't send extra_settings or sends empty object, we want to use our defined
  // defaults so that form fields aren't blank)
  const resolveExtraSettings = (
    extra_settings: Record<string, any> | undefined | null,
    serviceId: string,
  ): Record<string, any> => {
    return extra_settings && Object.keys(extra_settings).length > 0
      ? extra_settings
      : (DEFAULT_EXTRA_SETTINGS[serviceId] ?? {});
  };

  const loadMetadataProviderStatus = async () => {
    try {
      metadataProviderStatusLoading = true;
      metadataProviderStatusError = null;
      metadataProviderStatus = await get_api<MetadataProviderStatusResponse>(
        "/api/settings/metadata-providers/status",
      );
    } catch (err: any) {
      metadataProviderStatusError =
        err?.message ?? "Failed to load metadata provider status";
    } finally {
      metadataProviderStatusLoading = false;
    }
  };

  const getMetadataProviderStatus = (serviceId: string) =>
    metadataProviderStatus?.providers.find(
      (provider) => provider.service_type === serviceId,
    ) ?? null;

  // test service connection
  const testServiceConnection = async (serviceId: string) => {
    testingService = true;
    serviceTestStatus[serviceId as SettingsTab] = "loading";
    const config = serviceState[serviceId as SettingsTab].config;
    if (serviceId === SettingsTab.Scryer) scryerConnection = null;
    const baseUrl = serviceBaseUrl(serviceId, config.baseUrl).replace(
      /\/+$/,
      "",
    );
    try {
      // only send api_key if the user typed a new one (backend resolves existing key otherwise)
      const payload: Record<string, unknown> = {
        service_type: serviceId,
        id: config.id,
        name: config.name || serviceDisplayName(serviceId),
        enabled: config.enabled,
        base_url: baseUrl,
      };
      if (config.apiKey) payload.api_key = config.apiKey;
      const response = await post_api<{ data: { scryer?: ScryerConnection } }>(
        "/api/settings/test/service",
        payload,
      );
      if (!response) {
        throw new Error("Connection test failed");
      }
      if (serviceId === SettingsTab.Scryer) {
        if (serviceTestStatus[SettingsTab.Scryer] !== "loading") return;
        scryerConnection = response.data.scryer ?? null;
      }
      serviceTestStatus[serviceId as SettingsTab] = "success";
      if (isMetadataProviderTab(serviceId)) {
        await loadMetadataProviderStatus();
      }
    } catch (err: any) {
      if (
        serviceId === SettingsTab.Scryer &&
        serviceTestStatus[SettingsTab.Scryer] !== "loading"
      )
        return;
      serviceTestStatus[serviceId as SettingsTab] = "error";
      toast.error(
        `Connection test for ${serviceDisplayName(serviceId)} failed: ${err.message}`,
      );
    } finally {
      testingService = false;
    }
  };

  // save service settings
  const saveServiceSettings = async (serviceId: string) => {
    savingService = true;
    const config = serviceState[serviceId as SettingsTab].config;
    const baseUrl = serviceBaseUrl(serviceId, config.baseUrl).replace(
      /\/+$/,
      "",
    );
    try {
      const response: {
        message: string;
        data: {
          service_type: string;
          id: number;
          name: string;
          enabled: boolean;
          base_url: string;
          api_key: string;
          extra_settings?: Record<string, any>;
        };
      } = await post_api("/api/settings/save/service", {
        service_type: serviceId,
        id: config.id,
        name: config.name || serviceDisplayName(serviceId),
        base_url: baseUrl,
        enabled: config.enabled,
        extra_settings: config.extraSettings,
        // only send api_key if the user typed a new one (backend resolves existing key otherwise)
        ...(config.apiKey ? { api_key: config.apiKey } : {}),
      });
      // update state: clear the typed key, keep baseUrl/enabled from response
      serviceState[serviceId as SettingsTab].config = {
        id: response.data.id,
        name: response.data.name,
        enabled: response.data.enabled,
        baseUrl: serviceBaseUrl(serviceId, response.data.base_url),
        extraSettings: resolveExtraSettings(
          response.data.extra_settings,
          serviceId,
        ),
        apiKey: "",
      };
      serviceState[serviceId as SettingsTab].apiKeyIsSet =
        !!response.data.api_key;
      if (isMultiInstanceTab(serviceId)) {
        const saved = serviceState[serviceId as SettingsTab].config;
        const existing = arrInstances[serviceId] ?? [];
        arrInstances[serviceId] = [
          ...existing.filter((item) => item.id !== saved.id),
          { ...saved },
        ].sort((a, b) => (a.name ?? "").localeCompare(b.name ?? ""));
      }
      toast.success(response.message);
      if (isMetadataProviderTab(serviceId)) {
        await loadMetadataProviderStatus();
      }
    } catch (err: any) {
      toast.error(
        `Error saving settings for ${serviceDisplayName(serviceId)}: ${err.message}`,
      );
    } finally {
      savingService = false;
    }
  };

  // load non-media-server service settings; media servers are handled by MediaServers component
  const loadServiceSettings = async () => {
    try {
      loading = true;
      const rawServices = await get_api<
        Record<
          string,
          {
            enabled: boolean;
            id?: number;
            name?: string;
            base_url: string;
            api_key: string;
            extra_settings?: Record<string, any>;
            instances?: Array<{
              id: number;
              name: string;
              enabled: boolean;
              base_url: string;
              api_key: string;
              extra_settings?: Record<string, any>;
            }>;
          }
        >
      >("/api/settings/services");

      tautulliPlexServers = (
        rawServices[SettingsTab.Plex]?.instances ?? []
      ).map((server) => ({ id: server.id, name: server.name }));
      for (const [serviceId, config] of Object.entries(rawServices)) {
        if ((MEDIA_SERVERS as readonly string[]).includes(serviceId)) continue;
        const instance =
          isMultiInstanceTab(serviceId) && config.instances?.length
            ? config.instances[0]
            : config;
        if (isMultiInstanceTab(serviceId)) {
          arrInstances[serviceId] =
            config.instances?.map((item) => ({
              id: item.id,
              name: item.name,
              enabled: item.enabled,
              baseUrl: serviceBaseUrl(serviceId, item.base_url),
              apiKey: "",
              extraSettings: resolveExtraSettings(
                item.extra_settings,
                serviceId,
              ),
            })) ?? [];
        }
        serviceState[serviceId as SettingsTab].config = {
          id: instance.id ?? null,
          name: instance.name ?? serviceDisplayName(serviceId),
          enabled: instance.enabled,
          baseUrl: serviceBaseUrl(serviceId, instance.base_url),
          apiKey: "",
          extraSettings: resolveExtraSettings(
            instance.extra_settings,
            serviceId,
          ),
        };
        serviceState[serviceId as SettingsTab].apiKeyIsSet = !!instance.api_key;
      }
    } catch (err: any) {
      toast.warning(`Error loading settings: ${err.message}`);
    } finally {
      loading = false;
    }
  };

  $effect(() => {
    if (activeTab === SettingsTab.Tautulli) {
      void get_api<
        Record<string, { instances?: Array<{ id: number; name: string }> }>
      >("/api/settings/services")
        .then((services) => {
          tautulliPlexServers = (
            services[SettingsTab.Plex]?.instances ?? []
          ).map((server) => ({ id: server.id, name: server.name }));
        })
        .catch((error: Error) =>
          toast.error("Could not load Plex servers: " + error.message),
        );
    }
  });

  // helper to load icon from tabs
  const getTabIcon = (tabId: SettingsTab) => {
    const tab = tabs.find((t) => t.id === tabId);
    return tab ? tab.icon : null;
  };

  // load settings on mount
  onMount(() => {
    // only admins right now can adjust these settings
    if (isAdmin) {
      loadServiceSettings();
      loadMetadataProviderStatus();
    }
  });
</script>

<div class="p-2.5 md:p-8">
  <div class="max-w-7xl mx-auto">
    <div class="mb-2">
      <h1 class="text-3xl font-bold text-foreground mb-2">Settings</h1>
    </div>

    {#if loading}
      <div
        class="flex p-8 items-center justify-center text-center gap-3 text-muted-foreground"
      >
        <Spinner class="size-5 text-primary" />
        Loading settings...
      </div>
    {:else}
      <div
        class="bg-card rounded-lg border border-border flex flex-col md:flex-row"
      >
        <!-- mobile: native grouped select -->
        <div class="md:hidden p-4 border-b border-border">
          <label for="settings-tab-select" class="sr-only">
            Select Settings Tab
          </label>
          <div class="relative">
            <select
              id="settings-tab-select"
              bind:value={activeTab}
              class="w-full px-4 py-3 bg-background border border-input rounded-lg text-foreground
                     appearance-none focus:outline-none focus:ring-2 focus:ring-ring
                     focus:border-transparent pr-10"
            >
              {#each filteredTabGroups as group}
                <optgroup label={group.label}>
                  {#each group.tabs as tab}
                    <option value={tab.id}>{tab.label}</option>
                  {/each}
                </optgroup>
              {/each}
            </select>
            <div
              class="pointer-events-none absolute inset-y-0 right-0 flex items-center px-3 text-muted-foreground"
            >
              <svg
                class="size-5"
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 20 20"
                fill="currentColor"
              >
                <path
                  fill-rule="evenodd"
                  d="M5.293 7.293a1 1 0 011.414 0L10 10.586l3.293-3.293a1 1 0 111.414 1.414l-4 4a1 1 0
                  01-1.414 0l-4-4a1 1 0 010-1.414z"
                  clip-rule="evenodd"
                />
              </svg>
            </div>
          </div>
        </div>

        <!-- desktop: grouped left sidebar -->
        <nav
          class="hidden md:flex flex-col w-52 border-r border-border py-4 shrink-0"
        >
          {#each filteredTabGroups as group}
            <div class="mb-3 px-3">
              <p
                class="text-xs font-semibold uppercase tracking-wider text-muted-foreground/60 mb-1 px-2"
              >
                {group.label}
              </p>
              {#each group.tabs as tab}
                <button
                  class="w-full flex items-center gap-2.5 px-2 py-1.5 rounded-md text-sm transition-colors

                    {activeTab === tab.id
                    ? 'bg-primary/10 text-primary font-medium'
                    : 'text-muted-foreground hover:bg-accent hover:text-accent-foreground'}"
                  onclick={() => (activeTab = tab.id)}
                >
                  <tab.icon class="size-4 shrink-0" />
                  {tab.label}
                </button>
              {/each}
            </div>
          {/each}
        </nav>

        <!-- content panel -->
        <div class="flex-1 p-6 min-w-0">
          <!-- settings -->
          {#if serviceTabs.includes(activeTab)}
            {#if isMultiInstanceTab(activeTab)}
              {#snippet instanceSelector()}
                <Label class="space-y-1">
                  <span class="text-sm font-medium text-foreground">
                    Instance
                  </span>
                  <Select.Root
                    type="single"
                    value={serviceState[activeTab].config.id !== null
                      ? String(serviceState[activeTab].config.id)
                      : undefined}
                    onValueChange={(value) =>
                      selectArrInstance(
                        activeTab,
                        value ? Number(value) : null,
                      )}
                  >
                    <Select.Trigger size="sm" class="w-40 md:min-w-56">
                      {#if serviceState[activeTab].config.id !== null}
                        {getArrInstanceName(
                          activeTab,
                          serviceState[activeTab].config.id ?? null,
                        ) ?? "Selected instance"}
                      {:else}
                        Select an instance...
                      {/if}
                    </Select.Trigger>
                    <Select.Content>
                      {#if (arrInstances[activeTab] ?? []).length === 0}
                        <Select.Item value="__empty" disabled>
                          No instances available
                        </Select.Item>
                      {:else}
                        {#each arrInstances[activeTab] ?? [] as instance}
                          <Select.Item
                            value={String(instance.id ?? "")}
                            label={`${instance.name}${instance.enabled ? "" : " (disabled)"}`}
                          >
                            {instance.name}{instance.enabled
                              ? ""
                              : " (disabled)"}
                          </Select.Item>
                        {/each}
                      {/if}
                    </Select.Content>
                  </Select.Root>
                </Label>
              {/snippet}
              {#snippet instanceActions()}
                <div class="flex flex-wrap items-center gap-2">
                  <Button
                    size="sm"
                    class="bg-add/70 hover:bg-add/80"
                    onclick={() => newArrInstance(activeTab)}
                  >
                    <Plus class="size-3.5" />
                    New
                  </Button>
                  <Button
                    size="sm"
                    class="bg-destructive/70 hover:bg-destructive/80"
                    onclick={() => deleteArrInstance(activeTab)}
                    disabled={!serviceState[activeTab].config.id}
                  >
                    <Trash2 class="size-3.5" />
                    Delete
                  </Button>
                </div>
              {/snippet}
              <InstanceManagerBar
                selector={instanceSelector}
                actions={instanceActions}
              />
            {/if}
            <ServiceConfigForm
              tabLabel={tabs.find((t) => t.id === activeTab)?.label || ""}
              tabIcon={getTabIcon(activeTab)}
              enabled={serviceState[activeTab].config.enabled}
              desc={tabs.find((t) => t.id === activeTab)?.desc || ""}
              name={serviceState[activeTab].config.name}
              lockedName={tabs.find((t) => t.id === activeTab)?.lockName
                ? tabs.find((t) => t.id === activeTab)?.label
                : undefined}
              baseUrl={serviceState[activeTab].config.baseUrl}
              apiKey={serviceState[activeTab].config.apiKey}
              apiKeyIsSet={serviceState[activeTab].apiKeyIsSet}
              baseUrlPlaceholder={tabs.find((t) => t.id === activeTab)
                ?.baseUrlPlaceholder || "http://localhost:8096"}
              hideBaseUrl={tabs.find((t) => t.id === activeTab)?.hideBaseUrl ??
                false}
              fixedBaseUrl={DEFAULT_SERVICE_BASE_URLS[activeTab]}
              showExternalUrl={tabs.find((t) => t.id === activeTab)
                ?.showExternalUrl ?? false}
              extraSettings={serviceState[activeTab].config.extraSettings ?? {}}
              onchange={handleServiceChange}
            />
            {#if activeTab === SettingsTab.Scryer}
              <div role="status" class="mt-4 space-y-1 text-sm">
                {#if scryerConnection}
                  <p>Scryer {scryerConnection.version}</p>
                  {#if scryerConnection.libraries.length}
                    <ul class="list-disc pl-5">
                      {#each scryerConnection.libraries as library (library.id)}
                        <li>
                          {library.name} ({toTitleCase(
                            library.facet.toLowerCase(),
                          )})
                        </li>
                      {/each}
                    </ul>
                  {:else}
                    <p>This API key can see zero libraries.</p>
                  {/if}
                {/if}
              </div>
            {/if}
            {#if activeTab === SettingsTab.Tautulli}
              <div class="mt-5 space-y-2">
                <label for="tautulli-plex-server" class="text-sm font-medium">
                  Plex server
                </label>
                <select
                  id="tautulli-plex-server"
                  class="w-full rounded-md border border-border bg-background px-3 py-2 text-sm"
                  value={serviceState[SettingsTab.Tautulli].config.extraSettings
                    ?.plex_service_config_id ?? ""}
                  onchange={(event) => {
                    serviceState[SettingsTab.Tautulli].config.extraSettings = {
                      ...serviceState[SettingsTab.Tautulli].config
                        .extraSettings,
                      plex_service_config_id: event.currentTarget.value
                        ? Number(event.currentTarget.value)
                        : null,
                    };
                  }}
                >
                  <option value="">Choose a Plex server</option>
                  {#each tautulliPlexServers as server}
                    <option value={server.id}>{server.name}</option>
                  {/each}
                </select>
                <p class="text-xs text-muted-foreground">
                  The Plex server this Tautulli instance tracks. Changing it
                  remaps retained Tautulli history to that server.
                </p>
              </div>
            {/if}
            {#if activeTab === SettingsTab.Tracearr}
              <div class="mt-5 rounded-lg border border-border p-4 space-y-4">
                <div class="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <h3 class="font-medium text-foreground">
                      Playback history bindings
                    </h3>
                    <p class="mt-1 text-xs text-muted-foreground">
                      Automatic uses Tracearr for bound servers. Choose a
                      different provider in Media Servers to override it. Native
                      watch snapshots remain available.
                    </p>
                  </div>
                  <Button
                    variant="outline"
                    size="sm"
                    class="gap-2"
                    onclick={discoverTracearrServers}
                    disabled={discoveringTracearr ||
                      !serviceState[activeTab].config.baseUrl}
                  >
                    {#if discoveringTracearr}
                      <Spinner class="size-4" />
                    {:else}
                      <Server class="size-4" />
                    {/if}
                    Discover servers
                  </Button>
                </div>

                {#if tracearrDiscovery}
                  {#if tracearrDiscovery.media_servers.length === 0}
                    <p class="text-sm text-muted-foreground">
                      Configure and enable a media server before binding
                      Tracearr.
                    </p>
                  {:else}
                    <div class="space-y-4">
                      {#each tracearrDiscovery.media_servers as mediaServer}
                        {@const selectedBinding =
                          currentTracearrBindings().find(
                            (binding) =>
                              binding.service_config_id ===
                              mediaServer.service_config_id,
                          )}
                        <div
                          class="grid gap-2 md:grid-cols-[minmax(0,1fr)_minmax(15rem,1.5fr)] md:items-center"
                        >
                          <div>
                            <p class="text-sm font-medium text-foreground">
                              {mediaServer.name}
                            </p>
                            <p class="text-xs text-muted-foreground">
                              {toTitleCase(mediaServer.server_type)}
                            </p>
                          </div>
                          <select
                            class="w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground"
                            value={selectedBinding?.tracearr_server_id ?? ""}
                            onchange={(event) =>
                              setTracearrBinding(
                                mediaServer,
                                event.currentTarget.value,
                              )}
                          >
                            <option value="">
                              Use existing history provider
                            </option>
                            {#each mediaServer.candidates as candidate}
                              <option value={candidate.id}>
                                {candidate.name} - {candidate.match ===
                                "confirmed"
                                  ? `confirmed (${candidate.matches} matches)`
                                  : candidate.match === "conflict"
                                    ? "library conflict - confirm manually"
                                    : "unverified - confirm manually"}
                              </option>
                            {/each}
                          </select>
                        </div>
                      {/each}
                    </div>
                  {/if}
                {:else if currentTracearrBindings().length > 0}
                  <div class="space-y-1 text-sm text-muted-foreground">
                    {#each currentTracearrBindings() as binding}
                      <p>
                        {binding.service_config_name ||
                          toTitleCase(binding.server_type)} → {binding.tracearr_server_name}
                      </p>
                    {/each}
                    <p class="pt-1 text-xs">
                      Discover again to verify or change these bindings.
                    </p>
                  </div>
                {:else}
                  <p class="text-sm text-muted-foreground">
                    Discover servers, then confirm which Tracearr server belongs
                    to each Reclaimerr media server.
                  </p>
                {/if}
              </div>
            {/if}
            {#if isMetadataProviderTab(activeTab)}
              <div class="mt-4">
                <MetadataProviderStatusPanel
                  provider={getMetadataProviderStatus(activeTab)}
                  loading={metadataProviderStatusLoading}
                  error={metadataProviderStatusError}
                />
              </div>
            {/if}

            <!-- action buttons for service tabs -->
            <div class="flex gap-3 justify-end mt-3">
              {#if activeTab !== SettingsTab.Radarr && activeTab !== SettingsTab.Sonarr && serviceState[activeTab].config.id}
                <Button
                  onclick={() => deleteArrInstance(activeTab)}
                  disabled={savingService || testingService}
                  class="gap-2 bg-destructive/80 hover:bg-destructive text-destructive-foreground"
                >
                  <Trash2 class="size-4" />
                  Delete
                </Button>
              {/if}
              <TestButton
                onclick={() => testServiceConnection(activeTab)}
                disabled={testingService || savingService}
                status={serviceTestStatus[activeTab]}
                class="gap-2"
                size="default"
              >
                Test
              </TestButton>
              <Button
                onclick={() => saveServiceSettings(activeTab)}
                disabled={savingService || testingService}
                class="gap-2"
              >
                {#if savingService}
                  <Spinner class="size-4" />
                {:else}
                  <Save class="size-4" />
                {/if}
                Save
              </Button>
            </div>

            <!-- media servers -->
          {:else if activeTab === SettingsTab.MediaServers}
            <MediaServers />

            <!-- general settings -->
          {:else if activeTab === SettingsTab.General}
            <General svgIcon={getTabIcon(activeTab)} />

            <!-- authentication settings -->
          {:else if activeTab === SettingsTab.Authentication}
            <Authentication svgIcon={getTabIcon(activeTab)} />
          {:else if activeTab === SettingsTab.Integrations}
            <Integrations svgIcon={getTabIcon(activeTab)} />

            <!-- tasks -->
          {:else if activeTab === SettingsTab.Tasks}
            <Tasks svgIcon={getTabIcon(activeTab)} />

            <!-- notifications -->
          {:else if activeTab === SettingsTab.Notifications}
            <Notifications
              userRole={$auth.user?.role || "user"}
              svgIcon={getTabIcon(activeTab)}
            />

            <!-- logs -->
          {:else if activeTab === SettingsTab.Logs}
            <Logs svgIcon={getTabIcon(activeTab)} />

            <!-- account -->
          {:else if activeTab === SettingsTab.Account}
            <Account svgIcon={getTabIcon(activeTab)} />

            <!-- users -->
          {:else if activeTab === SettingsTab.Users}
            <Users svgIcon={getTabIcon(activeTab)} />

            <!-- user signals settings -->
          {:else if activeTab === SettingsTab.UserSignals}
            <UserSignals svgIcon={getTabIcon(activeTab)} />

            <!-- about -->
          {:else if activeTab === SettingsTab.About}
            <About svgIcon={getTabIcon(activeTab)} />
          {/if}
        </div>
      </div>
    {/if}
  </div>
</div>

<AlertDialog.Root
  open={showConfirmDialog}
  onOpenChange={(value) => {
    showConfirmDialog = value;
    if (!value) confirmIntent = null;
  }}
>
  <AlertDialog.Content
    class="bg-card border border-border rounded-lg p-6 max-w-md w-full"
  >
    <AlertDialog.Header>
      <AlertDialog.Title class="text-xl font-semibold text-foreground mb-2">
        {confirmTitle}
      </AlertDialog.Title>
      <AlertDialog.Description class="text-muted-foreground">
        {confirmDescription}
      </AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer class="flex justify-end gap-3 pt-4">
      <AlertDialog.Cancel
        class="hover text-foreground bg-secondary"
        onclick={closeConfirmDialog}
      >
        Cancel
      </AlertDialog.Cancel>
      <AlertDialog.Action
        class={confirmActionClass}
        onclick={confirmPendingAction}
      >
        {confirmActionLabel}
      </AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
