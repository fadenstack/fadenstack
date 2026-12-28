/**
 * Governance for administrators (`/api/admin/governance`): tool rules (deny,
 * ask or allow, by tool name), tool classes (what a tool does, which the tool
 * modes act on), and the decisions the checks made. The gateway reads rules
 * at most 30 s old. See docs/help/pages/administer/policies.md.
 */
import { json, query, requester, segment } from "./http";

const request = requester("/api/admin/governance");

/**
 * `allow` lets a read or write tool run without the tool mode's question (the
 * open-world question below Auto included). It never lifts the question for a
 * destructive or unclassified tool, nor an agent author's, and never shows a
 * tool the mode hides. One for every tool (`*`) is refused.
 */
export type ToolRuleAction = "deny" | "approval_required" | "allow";
/** `annotations`: trust what these tools' MCP server says about them. */
export type ToolClassValue = "read" | "write" | "destructive" | "annotations";
export type DecisionStage = "input" | "output" | "tool";

/** What the server adds to every rule. */
export interface Stored {
  id: string;
  tenant_id: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface ToolRuleFields {
  name: string;
  /** A glob over tool names: `mcp.github.*`, `knowledge_search`, `*`. */
  tool_pattern: string;
  action: ToolRuleAction;
  /** What the user is told. */
  message: string;
  category: string;
  /** Orders rules of the same action; a deny wins over ask whatever the priority. */
  priority: number;
  enabled: boolean;
  /** The rule holds for this agent only; null: for every agent and plain chats. */
  agent_id: string | null;
}

export type ToolRule = ToolRuleFields &
  Stored & {
    /** Why the system switched it off: `legacy_allow`, an allow from before 0.7.5. Switching it on clears it. */
    disabled_reason: string | null;
    created_by: string | null;
    updated_by: string | null;
  };

export interface ToolClassFields {
  tool_pattern: string;
  tool_class: ToolClassValue;
  /** Reaches outside the organisation: below Auto, such a tool asks where the mode would run it. */
  open_world: boolean | null;
  note: string | null;
  priority: number;
}

/** `admin`: an admin's rule; `default`: core's default for an SDK tool; `sdk`: an SDK tool accepted for one agent. */
export type ToolClassOrigin = "admin" | "default" | "sdk";

export type ToolClassRule = ToolClassFields &
  Stored & {
    origin: ToolClassOrigin;
    /** For `sdk` rows: the agent the tool was accepted for. */
    agent_id: string | null;
    /** For `sdk` rows: the SDK that declared it. */
    declared_by: string | null;
    created_by: string | null;
    updated_by: string | null;
  };

/** An SDK's own tool, as the tenant's current apps declare it, against what an admin accepted. */
export interface SdkTool {
  agent_id: string;
  name: string;
  status: "proposed" | "accepted" | "changed";
  declared_class: "read" | "write" | "destructive" | "unknown";
  declared_open_world: boolean;
  /** The app version's manifests disagree on its class or open-world mark: the stricter one is shown. */
  variants_disagree: boolean;
  /** Whether a current app declares it (an accepted tool no app declares any more is listed too). */
  declared: boolean;
  /** Whether an admin can accept it. Never in 0.7.5: another tool may carry the same name. */
  acceptable: boolean;
  declared_by: string[];
  apps: string[];
  description: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  accepted_id: string | null;
  accepted_class: string | null;
  accepted_open_world: boolean | null;
}

export interface SdkToolAccept {
  agent_id: string;
  name: string;
  tool_class: "read" | "write" | "destructive";
  open_world: boolean | null;
}

export interface PolicyDecision {
  id: string;
  user_id: string | null;
  agent_id: string | null;
  session_id: string | null;
  request_id: string | null;
  stage: DecisionStage;
  outcome: string;
  policy_id: string | null;
  category: string | null;
  message: string | null;
  check: string | null;
  /** A keyed hash of refused text: "the same text again", nothing more. */
  content_hmac: string | null;
  tool_id: string | null;
  created_at: string;
}

export interface DecisionFilter {
  stage?: DecisionStage;
  outcome?: string;
  agent_id?: string;
  user_id?: string;
  limit?: number;
}

/** Reads and writes in named places: what a "working alongside" grant allows. */
export interface GrantTarget {
  type: string;
  identifiers: string[];
  actions?: string[];
}

/**
 * A person let one agent on one of their devices run, for a while, what
 * would otherwise ask: one tool (`time`) or reads and writes in named places
 * (`work`); or switched approvals off for one conversation (`bypass`). An
 * administrator may end one; it holds from the agent's next call.
 */
export interface Grant {
  id: string;
  kind: "time" | "work" | "bypass";
  status: "active" | "paused";
  user_id: string;
  agent_id: string;
  agent_version: string | null;
  device_id: string | null;
  conversation_id: string | null;
  scope: { tools?: string[]; classes?: string[]; targets?: GrantTarget[] };
  issued_at: string;
  expires_at: string;
  paused_at: string | null;
  max_calls: number | null;
  calls_used: number;
  remaining_s: number;
  /** Calls the device reported and the gateway did not record, or the reverse. */
  flags: number;
  /** For a Bypass grant: how the person signed in again before it, with which provider, and when. */
  step_up_method?: string | null;
  step_up_provider?: string | null;
  step_up_at?: string | null;
}

/** How and when the person signed in again before a Bypass grant (`method`: password, oidc, saml or ldap). */
export interface GrantStepUp {
  method: string;
  provider: string | null;
  at: string | null;
}

/**
 * One call under a grant, as the device reported it and the gateway recorded it. The place, the arguments and the
 * result are there as far as the grant recorded them and the gateway decrypted them for this read.
 */
export interface GrantCall {
  id: string;
  request_id: string | null;
  call_id: string;
  tool_id: string | null;
  side: "client" | "gateway";
  created_at: string;
  reported_at: string | null;
  flag: "gateway_only" | null;
  target?: string | null;
  arguments?: Record<string, unknown> | null;
  /** For a grant that records results: how the call ended, and the error or the start of the result. */
  outcome?: "ok" | "error" | null;
  result?: string | null;
  result_at?: string | null;
}

/** The calls of a grant: what the gateway recorded, and the device's reports it has no record of. */
export interface GrantCalls {
  data: GrantCall[];
  device_only: { call_id: string; created_at: string }[];
  kind?: "time" | "work" | "bypass";
  /** `unavailable`: the gateway could not decrypt the places and arguments for this read. */
  evidence?: "shown" | "unavailable";
  evidence_level?: "decisions" | "calls" | "results" | null;
  /** The person's own words on why (Bypass), if they gave any. */
  reason?: string | null;
  /** The second sign-in the grant was given after, if it had one. */
  step_up?: GrantStepUp | null;
}

/** List, create, change and remove one kind of ordered pattern rule. */
export interface RuleApi<Fields, Rule extends Fields & Stored> {
  list: () => Promise<Rule[]>;
  create: (fields: Fields) => Promise<Rule>;
  update: (id: string, fields: Fields) => Promise<Rule>;
  remove: (id: string) => Promise<void>;
}

function ruleApi<Fields, Rule extends Fields & Stored>(
  path: string,
): RuleApi<Fields, Rule> {
  return {
    list: async () => (await request<{ data: Rule[] }>(path)).data,
    create: (fields) => request<Rule>(path, json("POST", fields)),
    update: (id, fields) =>
      request<Rule>(`${path}/${segment(id)}`, json("PUT", fields)),
    remove: (id) => request<void>(`${path}/${segment(id)}`, json("DELETE")),
  };
}

const toolClassRules = ruleApi<ToolClassFields, ToolClassRule>("/tool-classes");

/**
 * Gives the tenant core's defaults it was not given yet, as rows to change or delete (a POST: reading the list
 * writes nothing). Someone who may only read the classes is refused; the list then shows what is stored.
 */
async function seedToolDefaults(): Promise<void> {
  try {
    await request<{ seeded: boolean }>("/tool-classes/defaults", json("POST"));
  } catch {
    // Reading on: the list below says what there is.
  }
}

export const governanceApi = {
  toolRules: ruleApi<ToolRuleFields, ToolRule>("/tool-rules"),
  toolClasses: {
    ...toolClassRules,
    list: async () => {
      await seedToolDefaults();
      return toolClassRules.list();
    },
  } satisfies RuleApi<ToolClassFields, ToolClassRule>,
  /** The SDKs' own tools the apps propose; a proposal changes nothing until accepted. */
  sdkTools: async () => (await request<{ data: SdkTool[] }>("/sdk-tools")).data,
  acceptSdkTool: (fields: SdkToolAccept) =>
    request<ToolClassRule>("/sdk-tools/accept", json("POST", fields)),
  decisions: async (filter: DecisionFilter = {}) =>
    (
      await request<{ data: PolicyDecision[] }>(
        `/decisions${query({ limit: 200, ...filter })}`,
      )
    ).data,
  grants: async () =>
    (
      await request<{ data: Grant[] }>(
        `/grants${query({ tenant_id: "default" })}`,
      )
    ).data,
  revokeGrant: (id: string) =>
    request<void>(`/grants/${segment(id)}`, json("DELETE")),
  /** Needs the role approvals_auditor; every read is audited. */
  grantCalls: (id: string) =>
    request<GrantCalls>(`/grants/${segment(id)}/calls`),
};
