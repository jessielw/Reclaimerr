export interface PlaybackDeferral {
  code: "currently_playing" | "playback_unavailable" | "resync_pending";
  message: string;
  checked_at: string;
  server_config_ids: number[];
  completed_steps?: string[];
}

export enum UserRole {
  Admin = "admin",
  User = "user",
}

export interface User {
  id: number;
  username: string;
  display_name: string | null;
  email: string | null;
  date_format: "mdy" | "dmy" | "iso";
  role: UserRole;
  permissions: Permission[];
  allowed_pages: PageAccess[] | null;
  has_local_password: boolean;
  require_password_change: boolean;
}

export enum AlertLevel {
  // INFO = "info", // reserved for future use if we want non admin alerts
  WARNING = "warning",
  ERROR = "error",
}

export enum Permission {
  ManageUsers = "manage_users",
  ManageRequests = "manage_requests",
  Request = "request",
  AutoApprove = "auto_approve",
  ManageProtection = "manage_protection",
  ManageReclaim = "manage_reclaim",
}

export enum PageAccess {
  Dashboard = "dashboard",
  Movies = "movies",
  Series = "series",
  Requests = "requests",
  Protected = "protected",
  Candidates = "candidates",
  Duplicates = "duplicates",
  Calendar = "calendar",
  Storage = "storage",
  History = "history",
  Settings = "settings",
}

export interface UserProfile extends User {
  avatar_url: string | null;
  created_at: string;
  last_login_at: string | null;
  auth_source?: "forward_auth" | "local";
  logout_url?: string | null;
}

export interface AccountSession {
  session_id: string;
  user_agent: string | null;
  ip_address: string | null;
  created_at: string;
  last_seen_at: string | null;
  expires_at: string;
  is_current: boolean;
}

export interface MediaAuthProvider {
  service_config_id: number;
  service_type: string;
  name: string;
  auth_mode: "credentials" | "redirect";
}

export interface MediaAuthProvidersResponse {
  providers: MediaAuthProvider[];
  default_service_config_id: number | null;
}

export interface MediaIdentityItem {
  id: number;
  source_service: string;
  source_service_config_id: number;
  source_service_name: string;
  source_user_id: string;
  username: string;
  username_normalized: string;
  email: string | null;
  display_name: string | null;
  user_id: number | null;
  user_username: string | null;
  user_display_name: string | null;
  last_seen_at: string;
  linked_at: string | null;
}

export interface MediaIdentityListResponse {
  items: MediaIdentityItem[];
  total: number;
}

export enum MediaType {
  Movie = "movie",
  Series = "series",
}

export enum SettingsTab {
  MediaServers = "media_servers",
  Jellyfin = "jellyfin",
  Emby = "emby",
  Plex = "plex",
  Silo = "silo",
  Radarr = "radarr",
  Sonarr = "sonarr",
  Scryer = "scryer",
  Seerr = "seerr",
  Tautulli = "tautulli",
  Tracearr = "tracearr",
  MDBList = "mdblist",
  OMDb = "omdb",
  General = "general",
  Authentication = "authentication",
  Integrations = "integrations",
  UserSignals = "user_signals",
  Tasks = "tasks",
  Notifications = "notifications",
  Logs = "logs",
  Account = "account",
  Rules = "rules",
  Users = "users",
  About = "about",
}

export const MEDIA_SERVERS = [
  SettingsTab.Jellyfin,
  SettingsTab.Emby,
  SettingsTab.Plex,
  SettingsTab.Silo,
] as const;

export type LibraryType = {
  id: number;
  libraryId: string;
  libraryName: string;
  mediaType: MediaType;
  /** The provider type (plex/jellyfin/emby), which two Plex servers share. */
  serviceType: SettingsTab;
  /** The specific server, which is what tells those two Plex servers apart. */
  serviceConfigId: number | null;
  serviceName: string | null;
  selected: boolean;
};

/** A media library and the server that reported it. */
export interface CandidateLibraryRef {
  library_id: string;
  library_name: string;
  service: string | null;
  service_config_id: number | null;
  service_name: string | null;
}

export interface NotificationSetting {
  id: number;
  enabled: boolean;
  name: string | null;
  url: string;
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
  deleteRequestExecutionSucceeded: boolean;
  deleteRequestExecutionFailed: boolean;
  preferences: NotificationPreferences;
}

export interface NotificationTypePreference {
  detail: string;
  max_items?: number;
}

export type NotificationPreferences = Record<
  string,
  NotificationTypePreference
>;

export enum NotificationChannel {
  Apprise = "apprise",
  SystemEmail = "system_email",
}

export enum NotificationType {
  NewCleanupCandidates = "new_cleanup_candidates",
  CleanupFilesRemoved = "cleanup_files_removed",
  RequestApproved = "request_approved",
  RequestDeclined = "request_declined",
  AdminMessage = "admin_message",
  TaskFailure = "task_failure",
  AdminNewDeleteRequest = "admin_new_delete_request",
  AdminNewProtectionRequest = "admin_new_protection_request",
  AdminRequestCancelled = "admin_request_cancelled",
  AdminDeleteExecutionFailed = "admin_delete_execution_failed",
  DeleteRequestExecutionSucceeded = "delete_request_execution_succeeded",
  DeleteRequestExecutionFailed = "delete_request_execution_failed",
  RequesterLeavingSoon = "requester_leaving_soon",
  UpdateAvailable = "update_available",
}

export interface PathMapping {
  source_prefix: string;
  local_prefix: string;
  service_type?: string | null;
  service_config_id?: number | null;
}

export interface RequesterWatchUserMapping {
  /**
   * Which Seerr the requester belongs to. Null matches the *named* user on
   * every instance - a user id names a different person on each, so an
   * unscoped mapping matches on the username.
   */
  seerr_service_config_id: number | null;
  seerr_user_id: number | null;
  seerr_username: string | null;
  media_user_key: string;
  service_type: string | null;
}

export interface WatchUserLookup {
  user_key: string;
  user_key_normalized: string;
  source_services: string[];
  /** The account's other recorded names: ids, emails, a Tracearr identity. */
  aliases?: string[];
}

export interface SeerrUserLookup {
  /** The instance-qualified identity a rule stores: "<configId>:<userId>". */
  key: string;
  service_config_id: number;
  service_name: string | null;
  /** What this Seerr calls the user, which is what its own UI shows. */
  id: number;
  username: string | null;
  display_name: string | null;
  /** Every value requester matching actually tries. */
  identities?: string[];
}

export interface MovieCollectionLookup {
  name: string;
  movie_count: number;
}

export interface GenreLookup {
  name: string;
  media_count: number;
}

export interface MetadataValueLookup {
  value: string;
  name: string;
  media_count: number;
}

export interface MediaServerCollectionLookup {
  name: string;
  media_count: number;
}

export interface PaginatedMovieCollectionsResponse {
  items: MovieCollectionLookup[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export interface PaginatedGenresResponse {
  items: GenreLookup[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export interface PaginatedMetadataValuesResponse {
  items: MetadataValueLookup[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export interface PaginatedMediaServerCollectionsResponse {
  items: MediaServerCollectionLookup[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export interface GeneralSettings {
  worker_poll_min_seconds: number | null;
  worker_poll_max_seconds: number | null;
  path_mappings: PathMapping[];
  move_destination_movies: string | null;
  move_destination_series: string | null;
  active_playback_protection_enabled?: boolean;
  playback_unavailable_protection_enabled?: boolean;
  media_server_fallback_enabled: boolean;
  default_arr_delete_behavior:
    "unmonitor" | "unmonitor_only" | "remove_if_empty";
  add_arr_import_exclusions_on_delete: boolean;
  auto_delete_movie_delay_days: number;
  auto_delete_series_delay_days: number;
  delete_request_grace_period_days: number;
  application_url: string | null;
  playback_movie_min_seconds: number;
  playback_episode_min_seconds: number;
  database_backup_retention: number;
  requester_warning_days: number;
  favorites_ignore_enabled: boolean;
  favorites_protect_all_users: boolean;
  favorites_usernames: string[];
  requester_watch_user_mappings: RequesterWatchUserMapping[];
  requester_watch_ignore_request_date: boolean;
  default_allowed_pages: PageAccess[];
  leaving_soon_enabled: boolean;
  leaving_soon_movie_collection_title: string;
  leaving_soon_series_collection_title: string;
  leaving_soon_collection_membership: LeavingSoonCollectionMembership;
  leaving_soon_collection_sort: LeavingSoonCollectionSort;
  // Plex "Visible on" hubs; home covers both own and shared users' Home
  leaving_soon_visible_on_recommended: boolean;
  leaving_soon_visible_on_home: boolean;
  leaving_soon_emby_home_enabled: boolean;
  // filenames served from /static/collection-posters; managed by the poster
  // and thumb upload and delete endpoints, never sent back on the settings PUT.
  leaving_soon_movie_poster_path: string | null;
  leaving_soon_series_poster_path: string | null;
  // landscape thumbs; Jellyfin and Emby only
  leaving_soon_movie_thumb_path: string | null;
  leaving_soon_series_thumb_path: string | null;
}

// Plex only - Emby and Jellyfin expose no server-side collection ordering.
// Keep in sync with backend/enums/media.py.
export type LeavingSoonCollectionMembership =
  "all_candidates" | "scheduled_only";
export type LeavingSoonCollectionSort = "default" | "alpha" | "leaving_soonest";

export type ApiTokenScope =
  | "candidates:read"
  | "candidates:manage"
  | "delete_requests:read"
  | "delete_requests:create"
  | "delete_requests:manage"
  | "events:read"
  | "media:read"
  | "protections:read"
  | "protections:manage"
  | "rules:read"
  | "scheduled_deletions:read"
  | "scheduled_deletions:manage"
  | "system:read"
  | "tasks:read"
  | "tasks:run"
  | "users:read"
  | "users:manage";

export interface ApiTokenInfo {
  id: number;
  name: string;
  token_prefix: string;
  scopes: ApiTokenScope[];
  expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  created_at: string;
}

export interface ApiTokenCreated extends ApiTokenInfo {
  token: string;
}

export type LifecycleEventType =
  | "candidate.scheduled"
  | "candidate.canceled"
  | "candidate.postponed"
  | "candidate.timer_reset"
  | "candidate.protected"
  | "candidate.deleted"
  | "candidate.moved"
  | "candidate.unmonitored"
  | "candidate.unmonitored_only"
  | "candidate.profile_changed"
  | "protection.created"
  | "protection.removed";

export interface LifecycleWebhookEndpoint {
  id: number;
  name: string;
  enabled: boolean;
  method: "GET" | "POST";
  url_template: string;
  event_types: LifecycleEventType[];
  media_types: MediaType[];
  path_mode: "original" | "local" | "destination";
  body_template: string | null;
  timeout_seconds: number;
  auth_username: string | null;
  auth_password?: string | null;
  auth_password_is_set: boolean;
  headers: { name: string; value: string }[];
  created_at: string;
  updated_at: string;
}

export interface WebhookDeliveryInfo {
  id: number;
  event_id: string;
  event_type: LifecycleEventType;
  endpoint_id: number;
  endpoint_name: string;
  status: "pending" | "delivered" | "failed" | "canceled";
  attempts: number;
  next_attempt_at: string;
  last_status_code: number | null;
  last_error: string | null;
  delivered_at: string | null;
  created_at: string;
}

export interface MetadataProviderCoverageBucket {
  covered: number;
  total: number;
  percent: number;
}

export interface MetadataProviderCoverage {
  movies: MetadataProviderCoverageBucket;
  series: MetadataProviderCoverageBucket;
  total: MetadataProviderCoverageBucket;
}

export interface MetadataProviderStatus {
  service_type: string;
  name: string;
  configured: boolean;
  enabled: boolean;
  request_limit: number;
  request_delay_seconds: number;
  last_run_requests: number | null;
  last_run_request_limit: number | null;
  disabled_reason: string | null;
  last_checked_at: string | null;
  last_successful_refresh_at: string | null;
  last_error: string | null;
  coverage: MetadataProviderCoverage;
}

export interface MetadataProviderStatusResponse {
  providers: MetadataProviderStatus[];
  last_checked_at: string | null;
  last_successful_refresh_at: string | null;
  last_error: string | null;
}

export interface SMTPSettings {
  enabled: boolean;
  host: string;
  port: number;
  security: "starttls" | "ssl" | "insecure";
  username: string;
  from_address: string;
  from_name: string;
  reply_to: string | null;
  password_configured: boolean;
  updated_at: string | null;
  // only on a save that switched email on: destinations created as a result
  auto_enabled_users?: number;
}

export interface SMTPCoverage {
  total_users: number;
  with_email: number;
  already_enabled: number;
  eligible: number;
}

export interface SMTPEnableAllResult {
  created: number;
  skipped_no_email: number;
}

export interface NotificationEmailStatus {
  available: boolean;
  account_email: string | null;
  already_configured: boolean;
  // events an admin has written an email template for
  template_events: string[];
  // events that can have one at all
  template_event_types: string[];
  // events an administrator sends to every Email destination
  template_everyone: string[];
}

export interface LoginMethodsResponse {
  local_enabled: boolean;
  media_enabled: boolean;
  sso_enabled: boolean;
  local_recovery_active: boolean;
  sso_auto_login: boolean;
}

export interface OIDCSettings {
  enabled: boolean;
  allow_local_login: boolean;
  allow_media_login: boolean;
  allow_sso_login: boolean;
  media_login_configured: boolean;
  local_recovery_active: boolean;
  sso_tab_label: string;
  sso_button_label: string;
  issuer_url: string;
  client_id: string;
  scopes: string;
  email_claim: string;
  token_endpoint_auth_method: "client_secret_basic" | "client_secret_post";
  redirect_uri_override: string | null;
  client_secret_configured: boolean;
}

export interface FavoritesUserLookup {
  username: string;
  has_favorites: boolean;
  favorites_count: number;
  source_count: number;
  sources: string[];
}

export interface FavoritesMediaEntry {
  media_type: MediaType;
  tmdb_id: number;
  title: string;
  year: number | null;
  poster_url: string | null;
  favorite_user_count: number;
  favorite_users: string[];
  is_missing_metadata: boolean;
}

export interface PaginatedFavoritesMediaResponse {
  items: FavoritesMediaEntry[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export interface ReclaimRule {
  id: number;
  name: string;
  description: string | null;
  media_type: MediaType;
  enabled: boolean;
  target_scope: "movie_version" | "series" | "season" | "episode" | null;
  definition: RuleDefinition | null;
  action: RuleAction | null;
  created_at: string;
  updated_at: string;
}

export type RuleDraft = Omit<ReclaimRule, "id" | "created_at" | "updated_at">;

export interface RulePreset {
  id: string;
  version: number;
  title: string;
  description: string;
  prerequisites: string[];
  required_services: ("sonarr" | "seerr")[];
  target_scopes: NonNullable<RuleDraft["target_scope"]>[];
  required_inputs: (
    | "library.id"
    | "playback.fully_watched_usernames"
    | "favorites.watched_by_each_user"
  )[];
  rule: RuleDraft;
}

export type RuleGroupOperator = "and" | "or";
export type RuleConditionOperator =
  | "equals"
  | "not_equals"
  | "greater_than"
  | "greater_than_or_equal"
  | "less_than"
  | "less_than_or_equal"
  | "before"
  | "on_or_before"
  | "after"
  | "on_or_after"
  | "in"
  | "not_in"
  | "contains_any"
  | "not_contains_any"
  | "contains_all"
  | "not_contains_all"
  | "contains_substring"
  | "not_contains_substring"
  | "exists"
  | "not_exists"
  | "is_true"
  | "is_false"
  | "matches_any_regex"
  | "not_matches_any_regex";

// value shape for user-scoped playback fields, e.g.
// "playback.user_watched_duration_minutes" / "playback.user_watched_percent"
export interface UserScopedPlaybackValue {
  usernames: string[];
  amount: number | null;
}

export interface RuleCondition {
  type: "condition";
  enabled?: boolean;
  field: string;
  operator: RuleConditionOperator;
  value?:
    | string
    | number
    | boolean
    | string[]
    | number[]
    | UserScopedPlaybackValue
    | null;
}

export interface RuleGroup {
  type: "group";
  enabled?: boolean;
  op: RuleGroupOperator;
  children: RuleNode[];
}

export type RuleNode = RuleCondition | RuleGroup;

export interface RuleDefinition {
  version: number;
  root: RuleGroup;
  watch_history?: "current_copy" | "any_copy";
}

// "match" rules create nothing; they are evaluated through the API on demand
export type RuleOutcome = "candidate" | "protect" | "match";

export interface RuleAction {
  outcome: RuleOutcome;
  candidate: boolean;
  tag_enabled: boolean;
  arr_tag: string | null;
  arr_action:
    | "delete"
    | "unmonitor"
    | "unmonitor_delete_monitor_new_seasons"
    | "unmonitor_delete_list_exclusion"
    | "unmonitor_delete_monitor_or_exclude"
    | "unmonitor_only"
    | "change_quality_profile";
  media_server_action: "delete" | null;
  auto_delete_enabled: boolean;
  auto_delete_delay_days: number | null;
  move_instead_of_delete: boolean;
  /** Only set when arr_action is change_quality_profile. */
  quality_profile_id: number | null;
  trigger_search: boolean;
  radarr_service_config_id: number | null;
  sonarr_service_config_id: number | null;
  radarr_service_config_ids: number[];
  sonarr_service_config_ids: number[];
}

export interface QualityProfileLookupItem {
  service_config_id: number;
  service_name: string | null;
  id: number;
  name: string;
}

export interface QualityProfileLookupError {
  service_config_id: number;
  service_name: string | null;
  message: string;
}

export interface QualityProfileLookup {
  profiles: QualityProfileLookupItem[];
  errors: QualityProfileLookupError[];
}

export enum ScheduleType {
  Cron = "cron",
  Interval = "interval",
}

export enum TaskStatus {
  Scheduled = "scheduled",
  Queued = "queued",
  Completed = "completed",
  Error = "error",
  Running = "running",
  Disabled = "disabled",
}

export enum BackgroundJobStatus {
  Pending = "pending",
  Running = "running",
  Completed = "completed",
  Failed = "failed",
  Canceled = "canceled",
}

export enum BackgroundJobType {
  ServiceToggle = "service_toggle",
  TaskRun = "task_run",
  CandidateFileOp = "candidate_file_op",
  WebhookDelivery = "webhook_delivery",
  DuplicateDelete = "duplicate_delete",
}

export enum BackgroundJobPriority {
  Low = "low",
  Normal = "normal",
  High = "high",
}

export type CandidateFileOpScope =
  "movie" | "version" | "series" | "season" | "episode";

export interface CandidateFileOpJobItem {
  candidate_id: number;
  media_type: MediaType;
  scope: CandidateFileOpScope;
  title: string;
  year: number | null;
  tmdb_id: number | null;
  season_number: number | null;
  episode_number: number | null;
  episode_name: string | null;
  resolution: string | null;
  hdr: boolean | null;
  dolby_vision: boolean | null;
  display_label: string;
}

export interface CandidateFileOpJobProgress {
  total_items: number;
  completed_items: number;
  failed_items: number;
  deferred_items?: number;
  current_item_label: string | null;
  percent: number;
}

export interface CandidateFileOpJobResult {
  operation: "delete" | "move";
  processed: number;
  succeeded: number;
  failed: number;
  errors?: string[];
  deferred?: number;
  deferrals?: string[];
}

export interface CandidateFileOpJobPayload {
  scheduled_deletion_id?: number | null;
  operation: "delete" | "move";
  candidate_ids: number[];
  requested_by_user_id: number;
  requested_by_username: string;
  delete_request_id?: number | null;
  item_labels: string[];
  item_label_total?: number | null;
  item_details?: CandidateFileOpJobItem[];
  progress?: CandidateFileOpJobProgress | null;
  result?: CandidateFileOpJobResult | null;
}

export interface BackgroundJobRecord {
  id: number;
  job_type: BackgroundJobType;
  status: BackgroundJobStatus;
  priority: BackgroundJobPriority;
  concurrency_resources: string[];
  summary: string | null;
  dedupe_key: string | null;
  attempts: number;
  max_attempts: number;
  claimed_by: string | null;
  claimed_at: string | null;
  scheduled_at: string;
  started_at: string | null;
  completed_at: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
  payload: Record<string, unknown> | CandidateFileOpJobPayload;
}

// media browsing types
export interface MediaStatusInfo {
  is_candidate: boolean;
  candidate_id: number | null;
  candidate_reason: string | null;
  candidate_space_bytes: number | null;
  is_protected: boolean;
  protected_reason: string | null;
  protected_permanent: boolean;
  has_pending_request: boolean;
  request_id: number | null;
  request_status: string | null;
  request_reason: string | null;
  has_pending_delete_request: boolean;
  delete_request_id: number | null;
  delete_request_status: string | null;
  delete_request_reason: string | null;
}

export interface MovieVersion {
  id: number;
  service: string;
  service_item_id: string;
  service_media_id: string;
  library_id: string;
  library_name: string;
  service_config_id: number | null;
  service_name: string | null;
  path: string | null;
  size: number;
  added_at: string | null;
  arr_added_at: string | null;
  container: string | null;
}

export interface MovieWithStatus {
  id: number;
  title: string;
  year: number | null;
  tmdb_id: number;
  size: number | null;
  versions: MovieVersion[];
  arr_refs: ArrRef[];
  arr_tags: string[];
  seerr_links: SeerrLink[];
  seerr_requesters: SeerrRequester[];
  imdb_id: string | null;
  imdb_rating: number | null;
  imdb_vote_count: number | null;
  imdb_ratings_refreshed_at: string | null;
  anilist_id: number | null;
  anilist_score: number | null;
  anilist_popularity: number | null;
  anilist_favourites: number | null;
  anilist_refreshed_at: string | null;
  rottentomatoes_tomato_meter: number | null;
  rottentomatoes_tomato_vote_count: number | null;
  rottentomatoes_popcorn_meter: number | null;
  rottentomatoes_popcorn_vote_count: number | null;
  metacritic_metascore: number | null;
  metacritic_vote_count: number | null;
  metacritic_user_score: number | null;
  metacritic_user_vote_count: number | null;
  trakt_rating: number | null;
  trakt_vote_count: number | null;
  letterboxd_score: number | null;
  letterboxd_vote_count: number | null;
  external_ratings_source: string | null;
  external_ratings_refreshed_at: string | null;
  tmdb_title: string | null;
  original_title: string | null;
  tmdb_release_date: string | null;
  tmdb_collection_id: number | null;
  tmdb_collection_name: string | null;
  tmdb_in_collection: boolean | null;
  original_language: string | null;
  poster_url: string | null;
  backdrop_url: string | null;
  overview: string | null;
  genres: string[] | null;
  popularity: number | null;
  vote_average: number | null;
  vote_count: number | null;
  runtime: number | null;
  tagline: string | null;
  last_viewed_at: string | null;
  view_count: number;
  status: MediaStatusInfo;
  added_at: string | null;
  arr_added_at: string | null;
}

export interface SeriesServiceRef {
  service: string;
  service_id: string;
  library_id: string;
  library_name: string;
  service_config_id: number | null;
  service_name: string | null;
  path: string | null;
}

export interface SeriesWithStatus {
  id: number;
  title: string;
  year: number | null;
  tmdb_id: number;
  size: number | null;
  service_refs: SeriesServiceRef[];
  arr_refs: ArrRef[];
  arr_tags: string[];
  seerr_links: SeerrLink[];
  seerr_requesters: SeerrRequester[];
  imdb_id: string | null;
  imdb_rating: number | null;
  imdb_vote_count: number | null;
  imdb_ratings_refreshed_at: string | null;
  anilist_id: number | null;
  anilist_score: number | null;
  anilist_popularity: number | null;
  anilist_favourites: number | null;
  anilist_refreshed_at: string | null;
  rottentomatoes_tomato_meter: number | null;
  rottentomatoes_tomato_vote_count: number | null;
  rottentomatoes_popcorn_meter: number | null;
  rottentomatoes_popcorn_vote_count: number | null;
  metacritic_metascore: number | null;
  metacritic_vote_count: number | null;
  metacritic_user_score: number | null;
  metacritic_user_vote_count: number | null;
  trakt_rating: number | null;
  trakt_vote_count: number | null;
  letterboxd_score: number | null;
  letterboxd_vote_count: number | null;
  external_ratings_source: string | null;
  external_ratings_refreshed_at: string | null;
  tvdb_id: string | null;
  tmdb_title: string | null;
  original_title: string | null;
  tmdb_first_air_date: string | null;
  tmdb_last_air_date: string | null;
  original_language: string | null;
  poster_url: string | null;
  backdrop_url: string | null;
  overview: string | null;
  genres: string[] | null;
  popularity: number | null;
  vote_average: number | null;
  vote_count: number | null;
  season_count: number | null;
  tagline: string | null;
  last_viewed_at: string | null;
  view_count: number;
  status: MediaStatusInfo;
  has_season_candidates: boolean;
  library_season_count: number;
  library_episode_count: number;
  added_at: string | null;
  arr_added_at: string | null;
}

export interface SeasonWithStatus {
  id: number;
  season_number: number;
  episode_count: number | null;
  size: number | null; // bytes
  view_count: number;
  added_at: string | null;
  arr_added_at: string | null;
  last_viewed_at: string | null;
  air_date: string | null;
  status: MediaStatusInfo;
}

export interface EpisodeWithStatus {
  id: number;
  season_id: number;
  season_number: number;
  episode_number: number;
  name: string | null;
  size: number | null;
  view_count: number;
  air_date: string | null;
  arr_added_at: string | null;
  last_viewed_at: string | null;
  status: MediaStatusInfo;
}

export interface ArrRef {
  service_type: string;
  service_config_id: number;
  arr_id: number;
  service_name: string | null;
  item_url: string | null;
}

export interface SeerrLink {
  service_config_id: number;
  service_name: string | null;
  item_url: string | null;
}

export interface SeerrRequester {
  /** Instance-qualified, so user 3 on two Seerrs stays two people. */
  key: string;
  service_config_id: number;
  service_name: string | null;
  user_id: number;
  display_name: string;
  username: string | null;
  /** This requester's earliest request for the title (or season). */
  requested_at: string | null;
}

export type MediaItem = MovieWithStatus | SeriesWithStatus;

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export interface DuplicateFile {
  version_ids: number[];
  service: string;
  library_names: string[];
  path: string | null;
  size: number;
  added_at: string | null;
  video_resolution: string | null;
  video_width: number | null;
  video_height: number | null;
  video_codec_family: string | null;
  video_hdr: boolean | null;
  video_dolby_vision: boolean | null;
  video_bitrate_kbps: number | null;
  audio_codec_family: string | null;
  audio_channels: number | null;
  protected: boolean;
}

export interface DuplicateGroup {
  fully_protected: boolean;
  key: string;
  media_type: MediaType;
  item_id: number;
  title: string;
  year: number | null;
  poster_url: string | null;
  series_id: number | null;
  season_number: number | null;
  episode_number: number | null;
  episode_name: string | null;
  /** best first; files[0] is the suggested keeper */
  files: DuplicateFile[];
  manual_reason: string | null;
  cross_library: boolean;
  ignored: boolean;
  reclaimable_size: number;
}

export interface PaginatedDuplicatesResponse extends PaginatedResponse<DuplicateGroup> {
  summary: { groups: number; actionable: number; reclaimable_size: number };
}

export interface UpgradeLeftover {
  protected: boolean;
  id: number;
  movie_id: number | null;
  title: string;
  year: number | null;
  poster_url: string | null;
  source_title: string | null;
  /** the path as Radarr reported it */
  dropped_path: string;
  size: number;
  link_count: number;
  /** false when another hardlink keeps the data on disk */
  frees_space: boolean;
  imported_at: string | null;
  manual_reason: string | null;
  ignored: boolean;
}

export interface PaginatedLeftoversResponse extends PaginatedResponse<UpgradeLeftover> {
  summary: { leftovers: number; actionable: number; reclaimable_size: number };
  scan: {
    scanned_at: string | null;
    /** Radarr download folders the last scan couldn't reach */
    unmapped_roots: string[];
    running: boolean;
  };
}

export interface DuplicateKeeperPriorityEntry {
  key: string;
  enabled: boolean;
}

export interface SidebarIndicatorsResponse {
  has_candidates: boolean;
  has_pending_requests: boolean;
  has_pending_protection_requests: boolean;
  has_pending_delete_requests: boolean;
}

export interface UiIndicatorsResponse extends SidebarIndicatorsResponse {
  update_available: boolean;
  latest_version: string | null;
  latest_release_url: string | null;
  last_checked_at: string | null;
  has_unread_notices: boolean;
}

export interface AdminNotice {
  id: number;
  kind: string;
  severity: "warning" | "error" | string;
  title: string;
  message: string;
  action_label: string | null;
  action_href: string | null;
  is_read: boolean;
  is_active: boolean;
  read_at: string | null;
  last_occurred_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface AdminNoticesResponse {
  unread_count: number;
  items: AdminNotice[];
}

// exception requests
export enum ProtectionRequestStatus {
  Pending = "pending",
  Approved = "approved",
  Denied = "denied",
}

// exception request type used for both movie and series requests
export interface ProtectionRequest {
  id: number;
  media_type: MediaType;
  poster_url: string | null;
  media_id: number;
  target_scope:
    "movie" | "movie_version" | "series" | "season" | "episode" | null;
  movie_version_id: number | null;
  media_title: string;
  media_year: number | null;
  candidate_id: number | null;
  requested_by_user_id: number;
  requested_by_username: string;
  reason: string;
  requested_expires_at: string | null;
  status: ProtectionRequestStatus;
  reviewed_by_user_id: number | null;
  reviewed_by_username: string | null;
  reviewed_at: string | null;
  admin_notes: string | null;
  effective_permanent: boolean | null;
  effective_expires_at: string | null;
  season_id: number | null;
  season_number: number | null;
  episode_id: number | null;
  episode_number: number | null;
  episode_name: string | null;
  created_at: string;
  updated_at: string;
  version_resolution: string | null;
  version_file_name: string | null;
  version_size: number | null;
  version_video_codec: string | null;
  version_hdr: boolean | null;
  version_dolby_vision: boolean | null;
  season_size: number | null;
  season_resolution: string | null;
  season_video_codecs: string[] | null;
  season_hdr: boolean | null;
  season_dolby_vision: boolean | null;
}

// delete requests
export interface DeleteRequest {
  submitted_by_api_token_id?: number | null;
  submitted_by_api_token_name?: string | null;
  id: number;
  media_type: MediaType;
  poster_url: string | null;
  media_id: number;
  target_scope:
    "movie" | "movie_version" | "series" | "season" | "episode" | null;
  movie_version_id: number | null;
  target_available: boolean;
  media_title: string;
  media_year: number | null;
  requested_by_user_id: number;
  requested_by_username: string;
  reason: string | null;
  status: ProtectionRequestStatus;
  reviewed_by_user_id: number | null;
  reviewed_by_username: string | null;
  reviewed_at: string | null;
  admin_notes: string | null;
  executed_at: string | null;
  scheduled_deletion_id: number | null;
  scheduled_at: string | null;
  schedule_state: string | null;
  execution_error: string | null;
  playback_deferral?: PlaybackDeferral | null;
  season_id: number | null;
  season_number: number | null;
  episode_id: number | null;
  episode_number: number | null;
  episode_name: string | null;
  created_at: string;
  updated_at: string;
  version_resolution: string | null;
  version_file_name: string | null;
  version_size: number | null;
  version_video_codec: string | null;
  version_hdr: boolean | null;
  version_dolby_vision: boolean | null;
  season_size: number | null;
  season_resolution: string | null;
  season_video_codecs: string[] | null;
  season_hdr: boolean | null;
  season_dolby_vision: boolean | null;
}

export interface ProtectedEntry {
  id: number;
  media_type: MediaType;
  media_id: number;
  movie_version_id: number | null;
  season_id: number | null;
  season_number: number | null;
  episode_id: number | null;
  episode_number: number | null;
  episode_name: string | null;
  version_file_name: string | null;
  version_resolution: string | null;
  version_size: number | null;
  version_video_codec: string | null;
  version_hdr: boolean | null;
  version_dolby_vision: boolean | null;
  media_title: string;
  media_year: number | null;
  poster_url: string | null;
  tmdb_id: number | null;
  vote_average: number | null;
  vote_count: number | null;
  imdb_id: string | null;
  imdb_rating: number | null;
  imdb_vote_count: number | null;
  anilist_id: number | null;
  anilist_score: number | null;
  anilist_popularity: number | null;
  anilist_favourites: number | null;
  rottentomatoes_tomato_meter: number | null;
  rottentomatoes_tomato_vote_count: number | null;
  rottentomatoes_popcorn_meter: number | null;
  rottentomatoes_popcorn_vote_count: number | null;
  metacritic_metascore: number | null;
  metacritic_vote_count: number | null;
  metacritic_user_score: number | null;
  metacritic_user_vote_count: number | null;
  trakt_rating: number | null;
  trakt_vote_count: number | null;
  letterboxd_score: number | null;
  letterboxd_vote_count: number | null;
  external_ratings_source: string | null;
  external_ratings_refreshed_at: string | null;
  reason: string | null;
  protected_by_user_id: number | null;
  protected_by_username: string;
  source: "manual" | "rule" | "api";
  source_rule_id: number | null;
  source_rule_name: string | null;
  source_rule_description: string | null;
  permanent: boolean;
  expires_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface CandidatePlaybackWatcher {
  name: string;
  /** Null when only the media server's own watched state names the user. */
  play_count: number | null;
  last_activity_at: string | null;
}

export interface CandidatePlaybackWatchers {
  user_count: number;
  /** Most plays first. Can be shorter than `user_count` when some plays
   * carried no username. */
  users: CandidatePlaybackWatcher[];
  play_count: number;
  last_activity_at: string | null;
}

export interface ReclaimCandidateEntry {
  scheduled_deletion_id?: number | null;
  scheduled_deletion_at?: string | null;
  id: number;
  matched_rule_ids: number[];
  reason: string;
  media_type: MediaType;
  media_id: number;
  movie_version_id: number | null;
  media_title: string;
  media_year: number | null;
  poster_url: string | null;
  tmdb_id: number | null;
  tmdb_collection_id: number | null;
  tmdb_collection_name: string | null;
  tmdb_in_collection: boolean | null;
  imdb_id: string | null;
  imdb_rating: number | null;
  imdb_vote_count: number | null;
  anilist_id: number | null;
  anilist_score: number | null;
  anilist_popularity: number | null;
  anilist_favourites: number | null;
  rottentomatoes_tomato_meter: number | null;
  rottentomatoes_tomato_vote_count: number | null;
  rottentomatoes_popcorn_meter: number | null;
  rottentomatoes_popcorn_vote_count: number | null;
  metacritic_metascore: number | null;
  metacritic_vote_count: number | null;
  metacritic_user_score: number | null;
  metacritic_user_vote_count: number | null;
  trakt_rating: number | null;
  trakt_vote_count: number | null;
  letterboxd_score: number | null;
  letterboxd_vote_count: number | null;
  external_ratings_source: string | null;
  external_ratings_refreshed_at: string | null;
  genres: string[] | null;
  popularity: number | null;
  vote_average: number | null;
  vote_count: number | null;
  tmdb_status: string | null;
  media_libraries: CandidateLibraryRef[] | null;
  media_added_at: string | null;
  media_arr_added_at: string | null;
  media_last_viewed_at: string | null;
  media_view_count: number | null;
  playback_watchers?: CandidatePlaybackWatchers | null;
  arr_refs: ArrRef[];
  arr_tags: string[];
  seerr_links: SeerrLink[];
  seerr_requesters: SeerrRequester[];
  version_service: string | null;
  version_library_id: string | null;
  version_library_name: string | null;
  version_service_config_id: number | null;
  version_service_name: string | null;
  version_video_codec_family: string | null;
  version_audio_codec_family: string | null;
  version_video_width: number | null;
  version_video_height: number | null;
  version_video_resolution: string | null;
  version_video_hdr: boolean | null;
  version_video_dolby_vision: boolean | null;
  version_audio_channels: number | null;
  version_audio_languages: string[] | null;
  version_size: number | null;
  version_path: string | null;
  version_file_name: string | null;
  version_subtitle_languages: string[] | null;
  reason_parts: {
    rule_id: number | null;
    rule_name: string;
    rule_description: string | null;
    target_scope: string;
    season_label: string | null;
    conditions: {
      field: string;
      field_label: string;
      operator: string;
      operator_label: string;
      expected:
        string | number | boolean | (string | number | boolean)[] | null;
      actual: string | number | boolean | (string | number | boolean)[] | null;
      details: string[];
      display: string;
      history_sources?: { server: string; provider: string }[];
    }[];
    text: string;
  }[];
  reason_tokens: string[];
  estimated_space_bytes: number | null;
  has_pending_request: boolean;
  created_at: string;
  auto_delete_delay_days: number;
  auto_delete_eligible_at: string;
  auto_delete_is_eligible: boolean;
  auto_delete_is_active: boolean;
  auto_delete_state:
    | "disabled"
    | "scheduled"
    | "eligible"
    | "postponed"
    | "canceled"
    | "waiting_for_disk_pressure"
    | "disk_pressure_paused";
  auto_delete_cancelled_at: string | null;
  auto_delete_postponed_until: string | null;
  auto_delete_timer_started_at: string | null;
  lifecycle_reason: string | null;
  delete_operation: "delete" | "move";
  // set when an auto/manual delete attempt failed; last_delete_error is reset at
  // the start of each attempt, delete_attempts keeps counting up
  delete_attempts: number;
  last_delete_attempt_at: string | null;
  last_delete_error: string | null;
  playback_deferral?: PlaybackDeferral | null;
  // populated for season level candidates
  season_id: number | null;
  season_number: number | null;
  series_title: string | null;
  season_has_hdr: boolean | null;
  season_has_dolby_vision: boolean | null;
  season_max_video_width: number | null;
  season_max_video_height: number | null;
  season_video_codec_families: string[] | null;
  season_audio_codec_families: string[] | null;
  season_audio_languages: string[] | null;
  season_subtitle_languages: string[] | null;
  // populated for episode level candidates
  episode_id: number | null;
  episode_number: number | null;
  episode_name: string | null;
  series_library_refs: CandidateLibraryRef[] | null;
}

export interface CandidateRuleFilterOption {
  id: number;
  name: string;
  media_type: MediaType;
  enabled: boolean;
}

export type RulePreviewEntry = Omit<
  ReclaimCandidateEntry,
  | "id"
  | "matched_rule_ids"
  | "reason"
  | "has_pending_request"
  | "created_at"
  | "delete_operation"
>;

export interface RulePreviewMetadata {
  source_media_count: number;
  skipped_favorites_count: number;
  skipped_protected_count: number;
  sonarr_unavailable_count: number;
  sonarr_error: string | null;
  season_inventory_unavailable_count: number;
  season_inventory_unavailable_examples: string[];
  playback_unavailable_count: number;
  playback_error: string | null;
  seerr_unavailable: boolean;
  seerr_error: string | null;
  /** Names of the Seerr instances that could not be read. */
  seerr_unavailable_instances?: string[];
  requester_watch_unavailable_count: number;
  watch_completion_unavailable_count: number;
  matched_count: number;
}

export interface RequesterWatchRequesterDetail {
  /** Instance-qualified identity: "<configId>:<userId>". */
  seerr_requester_key: string;
  /** What that Seerr calls the user, which is what its own UI shows. */
  seerr_user_id: number;
  service_config_id: number | null;
  service_name: string | null;
  display_name: string | null;
  identity_keys: string[];
  requested_at: string | null;
  requested_seasons: Record<string, string>;
  candidate_watch_keys: Record<string, string[]>;
  missing_episodes: string[];
  episodes_watched_before_request: string[];
  movie_watched_at: string | null;
  movie_watched_before_request: boolean;
}

export interface RequesterWatchEvidence {
  source_service: string;
  watch_user_key: string;
  /** Instance-qualified requester identities. */
  matched_requester_ids: string[];
  watched_at: string | null;
  episodes: string[];
}

export interface RequesterWatchExplain {
  media_type: string;
  tmdb_id: number;
  title: string | null;
  target_scope: string;
  season_number: number | null;
  episode_number: number | null;
  result: boolean | null;
  result_after_request: boolean | null;
  request_date_gate_ignored: boolean;
  reason: string;
  holding_services: string[];
  unobservable_services: string[];
  requesters: RequesterWatchRequesterDetail[];
  expected_episodes: string[];
  evidence: RequesterWatchEvidence[];
}

export interface PaginatedRulePreviewResponse extends PaginatedResponse<RulePreviewEntry> {
  metadata?: RulePreviewMetadata | null;
}

export interface DashboardLeavingSoonTitle {
  media_id: number;
  media_type: MediaType;
  title: string;
  year: number | null;
  poster_url: string | null;
  season_number: number | null;
  episode_number: number | null;
  movie_version_id: number | null;
  size_bytes: number | null;
  delete_operation: "delete" | "move";
  delete_at: string;
  source: "candidate" | "manual" | "delete_request";
  scheduled_deletion_id: number | null;
  additional_count: number;
}

export interface DashboardRecentlyRemovedTitle {
  id: number;
  media_type: MediaType;
  title: string | null;
  poster_url: string | null;
  removed_at: string;
  copy_resolution: string | null;
}

export interface DashboardKpis {
  total_movies: number;
  total_series: number;
  total_movies_size_bytes: number;
  total_series_size_bytes: number;
  reclaimable_movies_bytes: number;
  reclaimable_series_bytes: number;
  reclaimable_total_bytes: number;
  reclaimed_movies: number;
  reclaimed_series: number;
  reclaimed_total_bytes: number;
  next_deletion_at?: string | null;
}

export interface ReclaimHistoryEntry {
  id: number;
  approved_by: string;
  media_type: string;
  tmdb_id: number | null;
  name: string | null;
  size: number | null;
  attributes: {
    resolution: string | null;
    hdr: boolean | null;
    dolby_vision: boolean | null;
    sonarr_monitor_new_seasons?: "enabled" | "skipped" | "failed" | null;
    sonarr_monitor_new_seasons_error?: string | null;
    arr_list_exclusion?: "added" | "skipped" | "failed" | null;
    arr_list_exclusion_error?: string | null;
  } | null;
  action: string;
  destination_path: string | null;
  created_at: string;
}

export interface ReAddInstance {
  service_config_id: number;
  service_name: string;
  root_folders: string[];
  quality_profiles: { id: number; name: string }[];
  already_added: boolean;
  error: string | null;
}

export interface ReAddOptions {
  history_id: number;
  media_type: string;
  service: "radarr" | "sonarr";
  title: string | null;
  unavailable_reason: string | null;
  instances: ReAddInstance[];
}

export interface ReAddResponse {
  message: string;
  title: string;
  exclusion_removed: boolean;
}

export interface DashboardRequestsSummary {
  pending_count: number;
  approved_7d: number;
  denied_7d: number;
  mine_pending: number;
  mine_active: number;
}

export interface DashboardServiceSummary {
  service_type: string;
  name: string;
  url: string;
  enabled: boolean;
  last_sync_at: string | null;
  is_main?: boolean;
}

export interface DashboardActivityItem {
  id: string;
  type: string;
  title: string;
  subtitle: string | null;
  created_at: string;
  actor_display: string | null;
  media_type: string | null;
  media_title: string | null;
}

export interface DashboardViewer {
  role: UserRole;
  can_view_admin_panels: boolean;
}

export interface DashboardResponse {
  kpis: DashboardKpis;
  requests: DashboardRequestsSummary;
  services: DashboardServiceSummary[];
  activity: DashboardActivityItem[];
  viewer: DashboardViewer;
  media_server_configured: boolean;
}

export interface CalendarItem {
  scheduled_deletion_id?: number | null;
  candidate_id: number | null;
  media_type: string;
  scope: "movie" | "version" | "series" | "season" | "episode";
  title: string;
  year: number | null;
  media_id: number;
  movie_version_id: number | null;
  series_id: number | null;
  season_id: number | null;
  episode_id: number | null;
  estimated_space_bytes: number | null;
  operation: "delete" | "move";
  state: string;
  eligible_at: string;
}

export interface ScheduledDeletion {
  id: number;
  scheduled_at: string;
  state: string;
  target: { title: string; scope: string; operation: "delete" | "move" };
  created_by_username: string;
  last_error: string | null;
}

export interface CalendarDay {
  /** Local YYYY-MM-DD, bucketed with the offset the client sent. */
  date: string;
  item_count: number;
  total_bytes: number;
  truncated: boolean;
  items: CalendarItem[];
}

export interface CandidateDeletionBlocker {
  code:
    | "active_protection"
    | "pending_protection_request"
    | "pending_delete_request"
    | "resync_pending"
    | "rule_data_unavailable"
    | "scheduled_deletion"
    | "manual_schedule";
  scope: CalendarItem["scope"] | null;
  target_id: number | null;
  season_number: number | null;
  episode_number: number | null;
}

export interface CalendarResponse {
  start: string;
  end: string;
  days: CalendarDay[];
  total_items: number;
  total_bytes: number;
  held_count: number;
  held_items: {
    candidate_id: number;
    title: string;
    year: number | null;
    blockers: CandidateDeletionBlocker[];
  }[];
}

export interface LogFileInfo {
  name: string;
  size_bytes: number;
  modified_at: string;
  is_current: boolean;
}

export interface LogEntryItem {
  raw: string;
  message: string;
  timestamp: string | null;
  level: string | null;
  source: string | null;
  task_child: boolean;
}

export interface LogTailResponse {
  file: string;
  entries: LogEntryItem[];
  file_size_bytes: number;
  scan_truncated: boolean;
  configured_level: string;
}

export interface StorageMountSource {
  service_type: string;
  service_config_id: number;
  name: string;
}

export interface StorageMount {
  path: string;
  label: string | null;
  total_bytes: number | null;
  free_bytes: number | null;
  used_bytes: number | null;
  sources: StorageMountSource[];
  capacity_mode: "auto" | "include" | "exclude";
  included_in_capacity: boolean;
  duplicate_of: string | null;
}

export interface StorageInstanceUsage {
  service_type: string;
  service_config_id: number;
  name: string;
  mount_count: number;
  total_bytes: number;
  free_bytes: number;
  used_bytes: number;
}

export interface StorageLibraryTotals {
  media_type: string;
  item_count: number;
  total_bytes: number;
}

export interface StorageReclaimable {
  media_type: string;
  candidate_count: number;
  total_bytes: number;
}

export interface StorageReclaimed {
  media_type: string;
  action: string;
  item_count: number;
  total_bytes: number;
}

export interface StorageResponse {
  mounts: StorageMount[];
  capacity_total_bytes: number;
  capacity_free_bytes: number;
  capacity_used_bytes: number;
  capacity_incomplete: boolean;
  instances: StorageInstanceUsage[];
  libraries: StorageLibraryTotals[];
  library_total_bytes: number;
  reclaimable: StorageReclaimable[];
  reclaimable_total_bytes: number;
  reclaimed: StorageReclaimed[];
  reclaimed_total_bytes: number;
  errors: string[];
}
