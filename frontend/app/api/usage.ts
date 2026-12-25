/**
 * Usage: what people used of the models, and the privacy rules around it.
 *
 * - `/api/usage/me`: the caller's own usage (every signed-in person, M03), the
 *   limits that apply and who may see their figures (M14); `/me/export` is the
 *   Art. 15 download (M13).
 * - `/api/admin/usage` (`usage:read`): totals and groups, every figure over at
 *   least k people (M04, M05); no person dimension (M11).
 * - `/api/admin/usage/people`: per-person figures of others, only with
 *   person-level reporting on, the usage auditor grant and a reason (M02, M06,
 *   M07); the server records each call. `/people/choices` lists whom to pick
 *   (people, teams) under the same gate, so a usage auditor needs no
 *   administrator's lists.
 * - A reason travels in the `X-Faden-Reason` header, percent-encoded, never in
 *   an address: servers and proxies log addresses (ASVS 14.2.1). The server
 *   refuses one in the query (422 `reason_in_query`).
 * - `/api/admin/usage/settings`, `/limits`, `/statement`: the privacy settings,
 *   the instance's caps, the configuration statement (S09).
 *
 * Refusals the console words itself carry a code (`USAGE_ERROR_CODES`);
 * a settings write the server rejects field by field carries `problems`.
 */
import { ApiError, query, readError, segment } from "./http";

const ME = "/api/usage/me";
const ADMIN = "/api/admin/usage";

// ── Types ────────────────────────────────────────────────────────────────────

/**
 * What every figure carries. `cost` per currency; `{}` when no price applies. A figure about fewer than
 * k people is hidden: every measure null, `cost` too (M04) -- see `isHidden`.
 */
export interface Measures {
  requests: number | null;
  /** Status 400 or above, refusals not counted. */
  failed: number | null;
  /** Refused by a limit or an admission check. */
  refused: number | null;
  /** All input, cached included. */
  input_tokens: number | null;
  cached_input_tokens: number | null;
  /** All output, reasoning included. */
  output_tokens: number | null;
  reasoning_tokens: number | null;
  cost: Record<string, number> | null;
}

/** A figure the server hides (fewer than k people): its measures are null. */
export function isHidden(measures: Pick<Measures, "requests">): boolean {
  return measures.requests === null;
}

export type MyBucket = "day" | "month";
export type AdminBucket = "hour" | "day" | "month";
export type GroupBy = "team" | "agent" | "model" | "provider";
export type Granularity = "day" | "month";

/** One period of a series: a date (`YYYY-MM-DD`, usage time zone) or an hour (ISO-8601 UTC). */
export interface UsagePeriod extends Measures {
  period: string;
}

/** One row of a breakdown; `key` null: none (no agent, no project). */
export interface UsageBreakdown extends Measures {
  key: string | null;
  label: string | null;
}

export type CapKind = "rpm" | "tpm" | "tokens_per_day";

/**
 * A limit of the instance and where it stands now. `used` is null for the per-minute limits (counted in
 * the gateway's memory) and for today's tokens while fewer than k other people used the instance today
 * (it would give away what they used, M02).
 */
export interface UsageCap {
  kind: CapKind;
  limit: number;
  used: number | null;
  resets_at: string | null;
}

/** A block an extension adds (budgets, later): a kind and its fields. */
export interface UsageSection {
  kind: string;
  data: Record<string, unknown>;
}

/** Who may see the caller's figures, for the notice on their page (M14). */
export interface MyPrivacy {
  person_reporting: boolean;
  granularity: Granularity;
  retention_days: number;
  /** Audited views of the caller's figures by others. */
  views_of_my_data: number;
  /** The organisation's privacy notice (an https address), when one is set: the own view links to it (M14). */
  notice_url?: string | null;
}

export interface MyUsage {
  time_zone: string;
  from: string;
  to: string;
  bucket: MyBucket;
  totals: Measures;
  series: UsagePeriod[];
  by_model: UsageBreakdown[];
  by_agent: UsageBreakdown[];
  by_project: UsageBreakdown[];
  caps: UsageCap[];
  sections: UsageSection[];
  privacy: MyPrivacy;
}

/**
 * What a period of the admin series is: `shown`; `under_k` (fewer than k people that day, or an hour hidden
 * with them); `not_counted` (a change of the time zone may have cut the day, or an hour of a day its hours do
 * not add up to); `open` (not finished yet: a day counts about two days after it ends); `gone` (a day older
 * than the daily figures are kept, an hour older than the hourly ones). A month is shown when any of its days
 * is, else the first of open, not counted, under k, gone.
 */
export type UsagePeriodState = "shown" | "under_k" | "not_counted" | "open" | "gone";

/** A period of the admin series; `suppressed`: no measures to show (`state` says why). */
export interface AdminUsagePeriod extends UsagePeriod {
  suppressed: boolean;
  state: UsagePeriodState;
  /** Months: how many of its days count in no figure. */
  days_left_out?: number;
}

/** The days of the range that count in no figure, by reason. */
export interface UsageDaysLeftOut {
  under_k: number;
  not_counted: number;
  open: number;
  gone: number;
}

/**
 * A group of the admin view. `other`: the row the groups with fewer than k people were merged into (it
 * holds at least k itself, else its measures are null); its `people` is null. `key` null and `other`
 * false: no team ("Unassigned": people without a usage group), no agent, an unknown model or provider.
 *
 * By team the rows form a tree: `parent_key` (null at the top) and `path` (keys, top first); a team's
 * measures include its sub-teams; the sub-teams of a parent too small to show alone come as one `other`
 * row with that `parent_key` ("smaller teams").
 */
export interface AdminUsageGroup extends Measures {
  key: string | null;
  label: string | null;
  other: boolean;
  people: number | null;
  suppressed: boolean;
  parent_key?: string | null;
  path?: string[];
}

/** By team: the tree as it was when the usage happened (`recorded`), or as it is today (`current`). */
export type TeamStructure = "recorded" | "current";

export interface AdminUsage {
  time_zone: string;
  from: string;
  to: string;
  bucket: AdminBucket;
  group_by: GroupBy;
  /** k: the fewest people a shown figure covers. */
  min_group_size: number;
  /** Fewer than k active people on the instance (S12). */
  small_instance: boolean;
  /**
   * The finished days shown, added up: a lower bound. `people` is the most on one day, null below k.
   */
  totals: Measures & { people: number | null };
  series: AdminUsagePeriod[];
  groups: AdminUsageGroup[];
  /** The days of the range left out of every figure. */
  days_left_out: UsageDaysLeftOut;
  /** The newest finished day (`YYYY-MM-DD`); null: none yet. */
  closed_through: string | null;
  person_reporting: boolean;
  /** Person-level reporting is on and the caller holds `usage.people:audit`. */
  can_view_people: boolean;
  /** Blocks an extension adds (budgets, later). */
  sections?: UsageSection[];
  /** By team: the structure the rows follow. */
  structure?: TeamStructure;
  /**
   * Totals and series about fewer than k people shown anyway: to a usage auditor with person-level
   * reporting on, for the reason sent (recorded like a per-person view).
   */
  unhidden?: boolean;
}

/** Whose per-person figures: one team or one person, and why. */
export interface PeopleQuery {
  from?: string;
  to?: string;
  team?: string;
  person?: string;
  /** 10 to 500 characters; recorded with the view. */
  reason: string;
}

export interface PersonUsageRow extends Measures {
  person: { id: string; name: string | null; email: string };
  period: string;
}

/** Rows sorted by name, then period -- never by usage (M11). */
export interface PeopleUsage {
  granularity: Granularity;
  rows: PersonUsageRow[];
}

/** Whom a usage auditor may pick for the per-person view: people by address, teams by name. */
export interface PeopleChoices {
  people: { id: string; email: string }[];
  /** `parent_id` and `archived_at` when the server sends them (the picker then shows the tree). */
  teams: { id: string; name: string; parent_id?: string | null; archived_at?: string | null }[];
  /** How long per-person figures are kept, when the server says; the view's range stays inside it. */
  person_retention_days?: number;
}

/** A file the server sent: its content and the name to save it under. */
export interface DownloadedFile {
  blob: Blob;
  filename: string;
}

/** The `usage.*` system settings, without the prefix (C2). */
export interface UsageSettings {
  person_reporting: boolean;
  min_group_size: number;
  person_granularity: Granularity;
  request_log_retention_days: number;
  person_retention_days: number;
  hourly_retention_days: number;
  daily_retention_months: number;
  time_zone: string;
  /** The organisation's privacy notice: an https address, or empty for none. */
  privacy_notice_url?: string;
}

/** A privacy notice address the backend takes: empty, or an https URL. */
export function noticeUrlOk(value: string): boolean {
  const text = value.trim();
  if (!text) return true;
  try {
    return new URL(text).protocol === "https:";
  } catch {
    return false;
  }
}

/** The instance's caps; null: no limit. */
export interface UsageLimits {
  rpm_limit: number | null;
  tpm_limit: number | null;
  tokens_per_day: number | null;
}

// ── Rules shared with the backend ────────────────────────────────────────────

/** The ranges the backend enforces (C2); the form checks them before it sends. */
export const USAGE_SETTING_RANGES = {
  min_group_size: { min: 5, max: 50 },
  request_log_retention_days: { min: 7, max: 365 },
  person_retention_days: { min: 31, max: 400 },
  hourly_retention_days: { min: 31, max: 180 },
  daily_retention_months: { min: 13, max: 60 },
} as const;

export type RangedSetting = keyof typeof USAGE_SETTING_RANGES;

/** Past this, keeping per-person figures needs a documented reason (S06). */
export const PERSON_RETENTION_WARN_DAYS = 90;

/** A reason for a per-person view: at least this long, at most `REASON_MAX` (M07). */
export const REASON_MIN = 10;
export const REASON_MAX = 500;

/** Whether a reason may be sent: 10 to 500 characters, spaces at the ends not counted. */
export function reasonOk(reason: string): boolean {
  const n = reason.trim().length;
  return n >= REASON_MIN && n <= REASON_MAX;
}

/** The request header a reason travels in (never the query string: addresses end up in logs). */
export const REASON_HEADER = "X-Faden-Reason";

/** The headers that carry `reason` (percent-encoded UTF-8, as the server reads it); none without one. */
export function reasonHeaders(reason?: string | null): Record<string, string> {
  return reason ? { [REASON_HEADER]: encodeURIComponent(reason) } : {};
}

/** The refusals the console words itself (`usage.errors.<code>`). */
export const USAGE_ERROR_CODES = [
  "person_reporting_off",
  "not_usage_auditor",
  "reason_required",
  "root_mode",
] as const;

export type UsageErrorCode = (typeof USAGE_ERROR_CODES)[number];

export function isUsageErrorCode(code: string | undefined): code is UsageErrorCode {
  return (USAGE_ERROR_CODES as readonly string[]).includes(code ?? "");
}

/** One field the server rejected. */
export interface SettingsProblem {
  field: string;
  code: "out_of_range" | "invalid" | (string & {});
}

/** A 422 that names the fields: `{"detail": {"problems": [...]}}`. */
export class UsageProblemsError extends ApiError {
  constructor(readonly problems: SettingsProblem[]) {
    super(problems.map((p) => `${p.field}: ${p.code}`).join("; "), 422);
    this.name = "UsageProblemsError";
  }
}

// ── Calls ────────────────────────────────────────────────────────────────────

async function request<T>(url: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(url, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init.headers ?? {}) },
    credentials: "include",
  });
  if (!res.ok) {
    const problems = await res
      .clone()
      .json()
      .then((body: { detail?: { problems?: SettingsProblem[] } }) => body?.detail?.problems)
      .catch(() => undefined);
    if (Array.isArray(problems)) throw new UsageProblemsError(problems);
    throw await readError(res);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

function put<T>(url: string, body: unknown): Promise<T> {
  return request<T>(url, { method: "PUT", body: JSON.stringify(body) });
}

/** The file name a `Content-Disposition: attachment` answer gives, if any (no path parts). */
export function attachmentName(res: Pick<Response, "headers">): string | null {
  const header = res.headers.get("content-disposition") ?? "";
  const encoded = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
  let name: string | null = null;
  if (encoded) {
    try {
      name = decodeURIComponent(encoded[1].trim());
    } catch {
      name = null;
    }
  }
  name ??= /filename\s*=\s*"([^"]*)"/i.exec(header)?.[1] ?? /filename\s*=\s*([^;\s]+)/i.exec(header)?.[1] ?? null;
  const base = name?.split(/[\\/]/).pop()?.trim();
  return base ? base : null;
}

export interface RangeParams {
  from?: string;
  to?: string;
}

export const usageApi = {
  /** The caller's own usage; the server's default is the last 30 days, per day. */
  me(params: RangeParams & { bucket?: MyBucket } = {}) {
    return request<MyUsage>(`${ME}${query({ ...params })}`);
  },

  /** Where the browser downloads the caller's own data (rollups, request records, views of it). */
  meExportUrl(format: "json" | "csv") {
    return `${ME}/export${query({ format })}`;
  },

  /**
   * Totals and groups, k-suppressed; by team, as recorded (default) or in today's structure. `reason`
   * (a usage auditor's, 10-500 characters, sent as a header) shows totals and series about fewer than k
   * people anyway on a small instance; refused like `people`.
   */
  admin({
    reason,
    ...params
  }: RangeParams & { bucket?: AdminBucket; group_by?: GroupBy; structure?: TeamStructure; reason?: string } = {}) {
    return request<AdminUsage>(`${ADMIN}${query({ ...params })}`, { headers: reasonHeaders(reason) });
  },

  /** Per-person figures of a team or a person (the reason as a header); refused with a code unless allowed. */
  people({ reason, ...params }: PeopleQuery) {
    return request<PeopleUsage>(`${ADMIN}/people${query({ ...params })}`, { headers: reasonHeaders(reason) });
  },

  /** Whom the per-person view may be asked about; the same gate as `people` (the switch on, the grant). */
  peopleChoices() {
    return request<PeopleChoices>(`${ADMIN}/people/choices`);
  },

  /**
   * One person's data for a usage auditor to save: the same gate as `people` (switch on, the grant, a
   * reason of 10-500 characters, as a header), and each download recorded with that reason (M07, M13).
   * Fetched, not linked: a link cannot carry the header.
   */
  async peopleExport(userId: string, format: "json" | "csv", reason: string): Promise<DownloadedFile> {
    const res = await fetch(`${ADMIN}/people/${segment(userId)}/export${query({ format })}`, {
      headers: reasonHeaders(reason),
      credentials: "include",
    });
    if (!res.ok) throw await readError(res);
    return { blob: await res.blob(), filename: attachmentName(res) ?? `usage-${userId}.${format}` };
  },

  settings() {
    return request<UsageSettings>(`${ADMIN}/settings`);
  },

  /** Only the fields given change; `person_reporting` needs root mode. */
  updateSettings(changes: Partial<UsageSettings>) {
    return put<UsageSettings>(`${ADMIN}/settings`, changes);
  },

  limits() {
    return request<UsageLimits>(`${ADMIN}/limits`);
  },

  updateLimits(limits: UsageLimits) {
    return put<UsageLimits>(`${ADMIN}/limits`, limits);
  },

  /** Where the browser downloads the configuration statement (Markdown). */
  statementUrl(language: string) {
    return `${ADMIN}/statement${query({ language })}`;
  },
};
