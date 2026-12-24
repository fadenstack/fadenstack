import type { DrainPlan } from "~/api/inference";
import type { HardwareInfo } from "~/api/admin";

const BASE = "/api/admin/system";

export interface NodeEnrollmentToken {
  id: string;
  token: string;
  expires_at: string;
  note?: string | null;
}

/**
 * A machine waiting to be let in.
 *
 * Everything here is what the machine *claims* except `source_ip`, which is
 * where the request actually came from. Both are shown, because approving is
 * only meaningful if you can see what you are approving.
 */
export interface NodeJoinRequest {
  id: string;
  /** Short and human-comparable. Not a secret. */
  code: string;
  agent_id: string;
  host: string;
  source_ip?: string | null;
  version?: string | null;
  capabilities: Record<string, unknown>;
  created_at: string;
  expires_at: string;
}

export interface ManagedNode {
  id: string;
  agent_id: string;
  host: string;
  status: string;
  version?: string | null;
  /** The agent version this server installs, when this machine's is older. Updating is the operator's step. */
  agent_update?: string | null;
  labels: Record<string, unknown>;
  capabilities: Record<string, unknown>;
  maintenance_mode: boolean;
  draining: boolean;
  scheduler_eligible: boolean;
  last_seen?: string | null;
  created_at: string;
  updated_at: string;
  profile_id?: string | null;
  /** The profile revision the machine last confirmed holding: compare with a profile's sync_revision. */
  profile_applied?: string | null;
  latest_inventory?: Record<string, unknown> | null;
  latest_utilization?: Record<string, unknown> | null;
}

export interface NodeProfile {
  id: string;
  /** What a machine confirms once it holds this version of the profile. */
  sync_revision?: string;
  name: string;
  description?: string | null;
  is_default: boolean;
  runtime_config: Record<string, unknown>;
  gpu_config: Record<string, unknown>;
  storage_config: Record<string, unknown>;
  network_config: Record<string, unknown>;
  logging_config: Record<string, unknown>;
  security_config: Record<string, unknown>;
  update_config: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface NodeProfileCreatePayload {
  name: string;
  description?: string | null;
  is_default?: boolean;
  runtime_config?: Record<string, unknown>;
  gpu_config?: Record<string, unknown>;
  storage_config?: Record<string, unknown>;
  network_config?: Record<string, unknown>;
  logging_config?: Record<string, unknown>;
  security_config?: Record<string, unknown>;
  update_config?: Record<string, unknown>;
}

export interface NodeProfileUpdatePayload {
  name?: string;
  description?: string | null;
  is_default?: boolean;
  runtime_config?: Record<string, unknown>;
  gpu_config?: Record<string, unknown>;
  storage_config?: Record<string, unknown>;
  network_config?: Record<string, unknown>;
  logging_config?: Record<string, unknown>;
  security_config?: Record<string, unknown>;
  update_config?: Record<string, unknown>;
}

/** One model in a machine's own store (``GET /nodes/{id}/models``). */
export interface MachineModel {
  model_id: string;
  name: string;
  hf_repo_id: string | null;
  status: string;
  size_bytes: number;
  /** Why the last delete failed, or what the last copy said. */
  status_message: string | null;
  updated_at: string;
  /** A deployment on this machine serves it: the server refuses to delete it. */
  in_use: boolean;
}

export interface MachineModels {
  /** The machine's agent deletes models (a Mac with the native runtime). */
  removable: boolean;
  models: MachineModel[];
}

export interface NodeCommand {
  id: string;
  node_id: string;
  command_type: string;
  status: string;
  correlation_id?: string | null;
  idempotency_key: string;
  payload: Record<string, unknown>;
  result?: Record<string, unknown> | null;
  timeout_sec?: number | null;
  error_code?: string | null;
  error_message?: string | null;
  issued_at: string;
  dispatched_at?: string | null;
  acked_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
}

export interface NodeCommandTimeline {
  command: NodeCommand;
  events: Array<{
    seq: number;
    phase: string;
    message: string;
    payload?: Record<string, unknown> | null;
    ts: string;
  }>;
}

interface IssueNodeCommandPayload {
  command_type: string;
  payload?: Record<string, unknown>;
  idempotency_key?: string;
  correlation_id?: string;
  timeout_sec?: number;
}

/**
 * The text of a failed response: FastAPI's ``detail`` when it is a sentence (a refusal such as
 * "Drain it first" reads as that, not as JSON), else the body as it came.
 */
export function responseErrorText(body: string): string {
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    if (typeof parsed.detail === "string") return parsed.detail;
  } catch {
    // not JSON: the body is the text
  }
  return body;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  // A leading "/api/" means the caller named a full path: the install
  // endpoints sit outside the admin/system tree.
  const url = path.startsWith("/api/") ? path : `${BASE}${path}`;
  const res = await fetch(url, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init.headers ?? {}),
    },
    credentials: "include",
  });
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${responseErrorText(text)}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const nodesApi = {
  createEnrollmentToken(note?: string) {
    return request<NodeEnrollmentToken>("/nodes/enrollment-tokens", {
      method: "POST",
      body: JSON.stringify({ note: note?.trim() || null }),
    });
  },

  list() {
    return request<ManagedNode[]>("/nodes");
  },

  /**
   * Where a machine being added should be pointed.
   *
   * The backend answers from its own interfaces. This browser's URL is not
   * the same question: the operator may be on a proxy, a tunnel or
   * localhost, none of which another machine can reach.
   */
  installAddress() {
    return request<{
      url: string;
      seen_as: string;
      candidates: { url: string; interface: string }[];
      request_origin_is_reachable: boolean;
      /** Set when HTTPS is served with a certificate of the install's own authority. */
      ca_sha256?: string | null;
    }>("/api/install/address");
  },

  /** Machines that have asked to join and are waiting for a decision. */
  listJoinRequests() {
    return request<NodeJoinRequest[]>("/nodes/join-requests");
  },

  approveJoinRequest(requestId: string) {
    return request<NodeJoinRequest>(
      `/nodes/join-requests/${encodeURIComponent(requestId)}/approve`,
      { method: "POST", body: JSON.stringify({ message: null }) },
    );
  },

  rejectJoinRequest(requestId: string, message?: string) {
    return request<NodeJoinRequest>(
      `/nodes/join-requests/${encodeURIComponent(requestId)}/reject`,
      { method: "POST", body: JSON.stringify({ message: message ?? null }) },
    );
  },

  get(nodeId: string) {
    return request<ManagedNode>(`/nodes/${encodeURIComponent(nodeId)}`);
  },

  delete(nodeId: string) {
    return request<void>(`/nodes/${encodeURIComponent(nodeId)}`, {
      method: "DELETE",
    });
  },

  setMaintenance(nodeId: string, enabled: boolean, reason?: string) {
    return request<ManagedNode>(
      `/nodes/${encodeURIComponent(nodeId)}/maintenance`,
      {
        method: "POST",
        body: JSON.stringify({
          enabled,
          reason: reason?.trim() || null,
        }),
      },
    );
  },

  /**
   * Drain a machine (its model copies move to the cluster's other machines),
   * or stop draining it. ``stopUnmovable``: the operator saw the plan and
   * agreed that the copies that cannot move stop.
   */
  setDrain(nodeId: string, enabled: boolean, stopUnmovable = false) {
    return request<ManagedNode>(`/nodes/${encodeURIComponent(nodeId)}/drain`, {
      method: "POST",
      body: JSON.stringify({ enabled, stop_unmovable: stopUnmovable }),
    });
  },

  /** What draining this machine would do. Asks the cluster's head (seconds). */
  drainPlan(nodeId: string) {
    return request<DrainPlan>(`/nodes/${encodeURIComponent(nodeId)}/drain-plan`);
  },

  /** The models the server knows to be in this machine's store. */
  models(nodeId: string) {
    return request<MachineModels>(`/nodes/${encodeURIComponent(nodeId)}/models`);
  },

  /** Tell the machine to delete one model from its store; it reports back as a command. */
  removeModel(nodeId: string, modelId: string) {
    return request<NodeCommand>(
      `/nodes/${encodeURIComponent(nodeId)}/models/${encodeURIComponent(modelId)}`,
      { method: "DELETE" },
    );
  },

  issueCommand(nodeId: string, payload: IssueNodeCommandPayload) {
    return request<NodeCommand>(
      `/nodes/${encodeURIComponent(nodeId)}/commands`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    );
  },

  listCommands(nodeId: string) {
    return request<NodeCommand[]>(
      `/nodes/${encodeURIComponent(nodeId)}/commands`,
    );
  },

  commandTimeline(nodeId: string, commandId: string) {
    return request<NodeCommandTimeline>(
      `/nodes/${encodeURIComponent(nodeId)}/commands/${encodeURIComponent(commandId)}`,
    );
  },

  /** Get GPU hardware info for a specific node (same shape as /admin/hardware). */
  hardware(nodeId: string) {
    return request<HardwareInfo>(
      `/nodes/${encodeURIComponent(nodeId)}/hardware`,
    );
  },

  // ── Node Profiles ──────────────────────────────────────────

  listProfiles() {
    return request<NodeProfile[]>("/node-profiles");
  },

  getProfile(profileId: string) {
    return request<NodeProfile>(
      `/node-profiles/${encodeURIComponent(profileId)}`,
    );
  },

  createProfile(payload: NodeProfileCreatePayload) {
    return request<NodeProfile>("/node-profiles", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  updateProfile(profileId: string, payload: NodeProfileUpdatePayload) {
    return request<NodeProfile>(
      `/node-profiles/${encodeURIComponent(profileId)}`,
      { method: "PUT", body: JSON.stringify(payload) },
    );
  },

  deleteProfile(profileId: string) {
    return request<void>(`/node-profiles/${encodeURIComponent(profileId)}`, {
      method: "DELETE",
    });
  },

  assignProfile(nodeId: string, profileId: string) {
    return request<ManagedNode>(
      `/nodes/${encodeURIComponent(nodeId)}/profile`,
      { method: "PUT", body: JSON.stringify({ profile_id: profileId }) },
    );
  },

  unassignProfile(nodeId: string) {
    return request<ManagedNode>(
      `/nodes/${encodeURIComponent(nodeId)}/profile`,
      { method: "DELETE" },
    );
  },
};
