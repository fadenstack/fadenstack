/**
 * A person's own tool rules (`/api/users/me/tool-rules`): ask first, or switch a
 * tool off, by name, optionally for one agent. Never allow: a person's rule only
 * tightens what the administrator set, and the server refuses an allow. They
 * hold for the person's chats and agents, at most 30 s after a change.
 */
import { json, requester, segment } from "./http";

const request = requester("/api/users/me/tool-rules");

export type MyToolRuleAction = "deny" | "approval_required";

export interface MyToolRuleFields {
  /** A tool name, or a pattern with *: `web_search`, `own-planner__*`. */
  tool_pattern: string;
  action: MyToolRuleAction;
  /** For this agent only; null: for every agent and plain chats. */
  agent_id: string | null;
}

export interface MyToolRule extends MyToolRuleFields {
  id: string;
  created_at: string | null;
  updated_at: string | null;
}

export const myToolRulesApi = {
  list: async () => (await request<{ data: MyToolRule[] }>("")).data,
  create: (fields: MyToolRuleFields) => request<MyToolRule>("", json("POST", fields)),
  remove: (id: string) => request<void>(`/${segment(id)}`, json("DELETE")),
};
