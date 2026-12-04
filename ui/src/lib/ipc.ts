import { invoke } from "@tauri-apps/api/core";
import type {
  Account,
  AuthSession,
  AuthStatus,
  DeleteFailsafeLimits,
  StopState,
  PendingDeletion,
  DaemonStatus,
  SyncPair,
  ConflictRecord,
  LogEntry,
  ConflictResolution,
} from "./types";

export async function getStatus(): Promise<DaemonStatus> {
  return invoke<DaemonStatus>("get_status");
}

export async function getSyncPairs(): Promise<SyncPair[]> {
  return invoke<SyncPair[]>("get_sync_pairs");
}

export async function addSyncPair(
  localPath: string,
  remoteFolderId: string,
  ignoreHidden?: boolean,
  accountId?: string,
  provider?: string,
  syncMode?: string
): Promise<SyncPair> {
  return invoke<SyncPair>("add_sync_pair", {
    localPath,
    remoteFolderId,
    ignoreHidden,
    accountId,
    provider,
    syncMode,
  });
}

export async function removeSyncPair(pairId: string): Promise<void> {
  return invoke("remove_sync_pair", { pairId });
}

export async function setConflictStrategy(strategy: string): Promise<void> {
  return invoke("set_conflict_strategy", { strategy });
}

export async function setPairConflictStrategy(pairId: string, strategy: string): Promise<void> {
  return invoke("set_pair_conflict_strategy", { pairId, strategy });
}

export async function repairPair(pairId: string, dryRun: boolean): Promise<{ repaired: number; stubs: string[]; dry_run: boolean }> {
  return invoke("repair", { pairId, dryRun });
}

export async function resolveConflict(
  conflictId: string,
  resolution: ConflictResolution
): Promise<void> {
  return invoke("resolve_conflict", { conflictId, resolution });
}

export async function forceSync(pairId?: string): Promise<void> {
  return invoke("force_sync", { pairId });
}

export async function pauseSync(pairId?: string): Promise<void> {
  return invoke("pause_sync", { pairId });
}

export async function resumeSync(pairId?: string): Promise<void> {
  return invoke("resume_sync", { pairId });
}

export async function getActivityLog(
  limit: number,
  offset: number,
  filter = "all"
): Promise<LogEntry[]> {
  return invoke<LogEntry[]>("get_activity_log", { limit, offset, filter });
}

export async function getConflicts(): Promise<ConflictRecord[]> {
  return invoke<ConflictRecord[]>("get_conflicts");
}

export async function startAuth(): Promise<unknown> {
  return invoke("start_auth");
}

export async function logout(): Promise<void> {
  return invoke("logout");
}

export async function connectDaemon(): Promise<void> {
  return invoke("connect_daemon");
}

export async function setSyncMode(
  pairId: string,
  syncMode: string
): Promise<void> {
  return invoke("set_sync_mode", { pairId, syncMode });
}

export async function setIgnoreHidden(
  pairId: string,
  ignoreHidden: boolean
): Promise<void> {
  return invoke("set_ignore_hidden", { pairId, ignoreHidden });
}

export async function setIgnorePatterns(
  pairId: string,
  patterns: string[]
): Promise<void> {
  return invoke("set_ignore_patterns", { pairId, patterns });
}

// One `request` object, not flat arguments: Tauri renames top-level arguments
// from camelCase, so `server_url` and `app_password` arrived as nothing (#101).
// `headless: true` matches the web transport. Without it, Google runs a blocking
// local-server flow inside the daemon, which outlasts the bridge's 30-second
// timeout and holds the bridge for that time.
export async function addAccount(provider?: string, extra?: Record<string, string>): Promise<unknown> {
  return invoke("add_account", {
    request: { provider: provider || "gdrive", headless: true, ...extra },
  });
}

export async function exchangeAuthCode(provider: string, code: string, state?: string): Promise<unknown> {
  return invoke("exchange_auth_code", { provider, code, state });
}

// A background sign-in (OneDrive device code): pending, ok, error or cancelled.
export async function getAuthStatus(state: string): Promise<AuthStatus> {
  return invoke<AuthStatus>("get_auth_status", { state });
}

export async function removeAccount(email: string, provider?: string): Promise<void> {
  return invoke("remove_account", { email, provider });
}

export async function listAccounts(): Promise<Account[]> {
  return invoke<Account[]>("list_accounts");
}

export async function setNotificationPrefs(prefs: {
  notify_sync_complete?: boolean;
  notify_conflicts?: boolean;
  notify_errors?: boolean;
}): Promise<{
  notify_sync_complete: boolean;
  notify_conflicts: boolean;
  notify_errors: boolean;
}> {
  return invoke("set_notification_prefs", {
    notifySyncComplete: prefs.notify_sync_complete,
    notifyConflicts: prefs.notify_conflicts,
    notifyErrors: prefs.notify_errors,
  });
}

export async function getNotificationPrefs(): Promise<{
  notify_sync_complete: boolean;
  notify_conflicts: boolean;
  notify_errors: boolean;
}> {
  return invoke("get_notification_prefs");
}

export async function setBandwidthLimits(params: {
  max_upload_kbps?: number;
  max_download_kbps?: number;
}): Promise<{
  max_upload_kbps: number;
  max_download_kbps: number;
}> {
  return invoke("set_bandwidth_limits", {
    maxUploadKbps: params.max_upload_kbps,
    maxDownloadKbps: params.max_download_kbps,
  });
}

export async function getBandwidthLimits(): Promise<{
  max_upload_kbps: number;
  max_download_kbps: number;
}> {
  return invoke("get_bandwidth_limits");
}

export async function setSyncRules(
  pairId: string,
  rules: {
    max_file_size_mb?: number;
    include_regex?: string[];
    exclude_regex?: string[];
    min_date?: string;
  }
): Promise<unknown> {
  return invoke("set_sync_rules", { pairId, rules });
}

export async function getSyncRules(
  pairId: string
): Promise<{
  max_file_size_mb: number;
  include_regex: string[];
  exclude_regex: string[];
  min_date: string;
}> {
  return invoke("get_sync_rules", { pairId });
}

export async function setProxy(prefs: {
  http_proxy?: string;
  https_proxy?: string;
  no_proxy?: string;
}): Promise<{
  http_proxy: string;
  https_proxy: string;
  no_proxy: string;
}> {
  return invoke("set_proxy", {
    httpProxy: prefs.http_proxy,
    httpsProxy: prefs.https_proxy,
    noProxy: prefs.no_proxy,
  });
}

export async function getProxy(): Promise<{
  http_proxy: string;
  https_proxy: string;
  no_proxy: string;
}> {
  return invoke("get_proxy");
}

export async function listRemoteFolders(
  parentId: string,
  accountId?: string
): Promise<{
  folders: Array<{ id: string; name: string }>;
  shared_drives?: Array<{ id: string; name: string }>;
  parent_id: string;
  error?: string;
}> {
  return invoke("list_remote_folders", { parentId, accountId });
}

export async function createRemoteFolder(
  parentId: string,
  name: string,
  accountId?: string
): Promise<{ id: string; name: string; error?: string }> {
  return invoke("create_remote_folder", { parentId, name, accountId });
}

export async function setAccountMaxTransfers(
  email: string,
  maxConcurrentTransfers: number
): Promise<unknown> {
  return invoke("set_account_max_transfers", { email, maxConcurrentTransfers });
}

// ── Delete fail-safe (#53) ──────────────────────────────────────────

export async function getMaxDeletions(): Promise<DeleteFailsafeLimits> {
  return invoke<DeleteFailsafeLimits>("get_max_deletions");
}

export async function setMaxDeletions(
  maxDeletionsPerSync: number | null,
  pairId?: string,
  deletionWindowSeconds?: number
): Promise<{ status: string }> {
  return invoke<{ status: string }>("set_max_deletions", {
    maxDeletionsPerSync,
    pairId,
    deletionWindowSeconds,
  });
}

export async function getPendingDeletions(pairId?: string): Promise<PendingDeletion[]> {
  return invoke<PendingDeletion[]>("get_pending_deletions", { pairId });
}

export async function resolvePendingDeletions(
  pairId: string,
  approve: boolean
): Promise<{ status: string; batches: number }> {
  return invoke<{ status: string; batches: number }>("resolve_pending_deletions", {
    pairId,
    approve,
  });
}

// ── Emergency stop (#54) ────────────────────────────────────────────

export async function getStopState(): Promise<StopState> {
  return invoke<StopState>("get_stop_state");
}

export async function emergencyStop(accountId?: string): Promise<{
  pairs_stopped: number;
  operations_cancelled: number;
}> {
  return invoke("emergency_stop", { accountId });
}

export async function emergencyResume(accountId?: string): Promise<{
  pairs_resumed: number;
}> {
  return invoke("emergency_resume", { accountId });
}

// ── Sign-in ─────────────────────────────────────────────────────────
//
// Stubs, on purpose. The desktop app reaches the daemon over a Unix domain
// socket, so the HTTP port's authentication never applies to it — the boundary
// is filesystem permissions, exactly as it was before this feature. Reporting
// "none" is what makes AuthGate render the app immediately here.

export async function getAuthSession(): Promise<AuthSession> {
  return { auth: "none", setup_available: false, authenticated: true, username: null };
}

export async function signIn(_username: string, _password: string): Promise<void> {
  throw new Error("Sign-in is a web UI feature.");
}

export async function signInWithToken(_token: string): Promise<void> {
  throw new Error("Sign-in is a web UI feature.");
}

export async function createAccount(
  _token: string,
  _username: string,
  _password: string
): Promise<void> {
  throw new Error("Sign-in is a web UI feature.");
}

export async function signOut(): Promise<void> {
  throw new Error("Sign-in is a web UI feature.");
}

export async function changePassword(_current: string, _next: string): Promise<void> {
  throw new Error("Sign-in is a web UI feature.");
}
