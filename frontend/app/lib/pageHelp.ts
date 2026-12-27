/**
 * pageHelp — what the "About this page" drawer (F1) says on each admin page.
 *
 * Each entry maps a route prefix (or pattern) to texts in the "tour" namespace:
 * `page_help.<id>.title`, `.description` and `.action_<action>` for each
 * action. The first matching prefix wins, so more specific routes come before
 * their parents. `guide` names a how-to guide the drawer offers to start.
 */

export interface PageHelpEntry {
  /** i18n key for page title (tour namespace) */
  titleKey: string;
  /** i18n key for page description (tour namespace) */
  descriptionKey: string;
  /** i18n keys for bullet-point actions (tour namespace) */
  actionKeys: string[];
  /** A how-to guide for the page's main task. */
  guide?: string;
  /** Where Help explains the page: the console serves Help at /help (see {@link helpUrl}). */
  doc?: string;
}

interface PageHelpDef {
  /** A path prefix, or a pattern for a page a prefix cannot single out. */
  prefix: string | RegExp;
  /** Only on this tab of the page (its `?tab=`). */
  tab?: string;
  id: string;
  actions: string[];
  guide?: string;
  /** The Help page for it: a path under docs/help/pages, without ".md", and a `#section` if one fits. */
  doc?: string;
}

/** Ordered list: most specific prefixes first. */
const PAGES: PageHelpDef[] = [
  {
    prefix: "/admin/dashboard",
    id: "dashboard",
    actions: ["getting_started", "attention", "customize", "status"],
    doc: "administer/dashboard",
  },

  // Containers, images, networks, stacks
  {
    prefix: "/admin/containers/new",
    id: "create_container",
    actions: ["image", "config", "class"],
    doc: "operate/containers",
  },
  {
    prefix: /^\/admin\/containers\/[^/]+\/edit/,
    id: "edit_container",
    actions: ["change", "save"],
    doc: "operate/containers",
  },
  {
    prefix: "/admin/containers/",
    id: "container_detail",
    actions: ["logs", "edit", "exec"],
    doc: "operate/containers",
  },
  {
    prefix: "/admin/containers",
    id: "containers",
    actions: ["filter", "control", "class", "create"],
    doc: "operate/containers",
  },
  {
    prefix: "/admin/images",
    id: "images",
    actions: ["pull", "prune"],
    doc: "operate/containers",
  },
  {
    prefix: "/admin/networks",
    id: "networks",
    actions: ["create", "inspect", "delete"],
    doc: "operate/containers",
  },
  {
    prefix: "/admin/stacks",
    id: "stacks",
    actions: ["deploy", "diff", "rollback"],
    doc: "operate/containers",
  },

  // Observability, logs, data residency
  {
    prefix: "/admin/observability",
    id: "observability",
    actions: ["overview", "requests", "pricing", "export"],
    doc: "administer/usage",
  },
  {
    prefix: "/admin/usage",
    id: "usage",
    actions: ["totals", "groups", "tree", "small", "people", "settings"],
    doc: "administer/usage#the-usage-page",
  },
  {
    prefix: "/admin/budgets",
    id: "budgets",
    actions: ["list", "create", "modes", "tree", "chargeback", "settings"],
    doc: "administer/budgets",
  },
  {
    prefix: "/admin/logs",
    id: "logs",
    actions: ["filter", "audit"],
    doc: "operate/failures",
  },
  {
    prefix: "/admin/security-map",
    id: "security_map",
    actions: ["residency", "where", "volume"],
    doc: "administer/providers",
  },
  {
    prefix: "/admin/server-certificate",
    id: "server_certificate",
    actions: ["download", "install"],
    doc: "operate/https",
  },

  // LLM
  {
    prefix: "/admin/llm/agent-trace",
    id: "agent_trace",
    actions: ["find", "inspect", "routing", "live"],
    doc: "administer/llm-calls",
  },
  {
    prefix: "/admin/llm/endpoint",
    id: "endpoint",
    actions: ["docs", "container"],
  },
  {
    prefix: "/admin/llm/runtimes/",
    id: "runtime_detail",
    actions: ["control", "config", "logs"],
    doc: "administer/providers",
  },
  {
    prefix: "/admin/llm/providers",
    id: "providers",
    actions: ["add", "test", "price", "manage"],
    guide: "connect_provider",
    doc: "administer/providers",
  },

  // AI infrastructure
  {
    prefix: "/admin/nodes/profiles",
    id: "node_profiles",
    actions: ["create", "assign"],
    doc: "operate/machines",
  },
  {
    prefix: "/admin/nodes/",
    id: "node_detail",
    actions: ["status", "maintenance", "updates", "vllm"],
    doc: "operate/machines",
  },
  {
    prefix: "/admin/nodes",
    id: "nodes",
    actions: ["add", "status", "maintenance", "delete"],
    guide: "add_machine",
    doc: "operate/machines",
  },
  {
    prefix: "/admin/clusters/",
    id: "cluster_detail",
    actions: ["deploy", "machines", "wiring", "security", "runtime", "control"],
    doc: "operate/clusters",
  },
  {
    prefix: "/admin/clusters",
    id: "clusters",
    actions: ["create", "open", "found"],
    guide: "create_cluster",
    doc: "operate/clusters",
  },
  {
    prefix: "/admin/marketplace",
    id: "marketplace",
    actions: ["find", "fit", "host", "local", "token"],
    guide: "host_model",
    doc: "administer/models",
  },
  {
    prefix: "/admin/deployments/",
    id: "deployment_detail",
    actions: ["scale", "change", "logs", "control"],
    doc: "administer/deployments",
  },
  {
    prefix: "/admin/deployments",
    id: "deployments",
    actions: ["deploy", "control", "open"],
    guide: "host_model",
    doc: "administer/deployments",
  },
  { prefix: "/admin/scheduler", id: "scheduler", actions: ["watch", "retry"] },

  // Access control
  {
    prefix: "/admin/users",
    id: "users",
    actions: ["create", "roles", "developer", "suspend", "tokens", "delete"],
    guide: "invite_people",
    doc: "administer/users",
  },
  {
    prefix: "/admin/roles",
    id: "roles",
    actions: ["create", "edit"],
    doc: "administer/users",
  },
  {
    prefix: "/admin/groups",
    id: "groups",
    actions: ["create", "members", "tree"],
    doc: "administer/users#teams-in-a-tree",
  },
  {
    prefix: "/admin/api-tokens",
    id: "api_tokens",
    actions: ["uses", "revoke"],
    doc: "administer/users",
  },
  {
    prefix: "/admin/auth-providers",
    id: "auth_providers",
    actions: ["add", "auto"],
    doc: "administer/sign-in",
  },

  // Privacy
  {
    prefix: "/admin/pii/dashboard",
    id: "pii_dashboard",
    actions: ["stats", "breakdown"],
    doc: "administer/policies",
  },
  {
    prefix: "/admin/pii/activity",
    id: "pii_activity",
    actions: ["filter"],
    doc: "administer/policies",
  },
  {
    prefix: "/admin/pii/policies",
    id: "pii_policies",
    actions: ["load", "edit", "preview"],
    doc: "administer/policies",
  },

  // Knowledge (RAG)
  {
    prefix: "/admin/rag/knowledge-base",
    id: "rag_knowledge_base",
    actions: ["upload", "describe", "retry"],
    doc: "use/knowledge",
  },
  {
    prefix: "/admin/rag/documents",
    id: "rag_documents",
    actions: ["upload", "manage"],
    doc: "use/knowledge",
  },
  {
    prefix: "/admin/rag/collections",
    id: "rag_collections",
    actions: ["create", "delete"],
    doc: "use/knowledge",
  },
  {
    prefix: "/admin/rag/runtime",
    id: "rag_runtime",
    actions: ["view", "edit"],
  },
  {
    prefix: "/admin/rag/collectors",
    id: "rag_collectors",
    actions: ["run", "jobs"],
  },
  {
    prefix: "/admin/rag/explorer",
    id: "rag_explorer",
    actions: ["container", "upload", "publish"],
  },
  { prefix: "/admin/rag/publishes", id: "rag_publishes", actions: ["watch"] },
  {
    prefix: "/admin/rag/search",
    id: "rag_search",
    actions: ["query", "pro"],
    doc: "use/knowledge",
  },

  // Chat workspace
  {
    prefix: "/admin/chat/projects",
    id: "chat_projects",
    actions: ["browse", "delete"],
  },
  {
    prefix: "/admin/chat/sessions",
    id: "chat_sessions",
    actions: ["browse", "delete"],
  },
  {
    prefix: "/admin/chat/attachments",
    id: "chat_attachments",
    actions: ["browse", "delete"],
  },

  // Extensions
  {
    prefix: "/admin/mcp/servers/",
    id: "mcp_detail",
    actions: ["tools", "test", "edit"],
    doc: "administer/mcp-servers",
  },
  {
    prefix: "/admin/mcp/servers",
    id: "mcp_servers",
    actions: ["register", "pii", "scan"],
    doc: "administer/mcp-servers",
  },
  {
    prefix: "/admin/skills/",
    id: "skill_detail",
    actions: ["edit", "share", "export"],
    doc: "administer/skills",
  },
  {
    prefix: "/admin/skills",
    id: "skills",
    actions: ["create", "publish", "views"],
    doc: "administer/skills",
  },

  // Agents and governance
  {
    prefix: "/admin/agents/",
    id: "agent_detail",
    actions: ["definition", "publish", "access", "activity"],
    doc: "administer/agents",
  },
  {
    prefix: "/admin/agents",
    id: "agents",
    actions: ["create", "open"],
    doc: "administer/agents",
  },
  {
    prefix: "/admin/governance",
    id: "governance",
    actions: ["rules", "classes", "decisions"],
    doc: "administer/policies",
  },

  {
    prefix: "/admin/updates",
    id: "updates",
    actions: ["check", "upgrade", "parts", "offline"],
    doc: "operate/upgrading",
  },
  {
    prefix: "/admin/check-content",
    id: "check_content",
    actions: ["check", "verdict", "download", "public"],
    doc: "use/checking-content",
  },
  {
    prefix: "/admin/settings",
    tab: "mail",
    id: "settings_mail",
    actions: ["server", "test", "state"],
    doc: "administer/mail",
  },
  {
    prefix: "/admin/settings",
    id: "settings",
    actions: ["general", "modules", "usage", "appearance"],
    doc: "administer/index",
  },
  {
    prefix: "/admin/profile",
    id: "profile",
    actions: ["password", "tokens", "revoke"],
    guide: "create_api_token",
    doc: "use/account",
  },
];

function toEntry(def: PageHelpDef): PageHelpEntry {
  return {
    titleKey: `page_help.${def.id}.title`,
    descriptionKey: `page_help.${def.id}.description`,
    actionKeys: def.actions.map((a) => `page_help.${def.id}.action_${a}`),
    guide: def.guide,
    doc: def.doc,
  };
}

/**
 * Where the console serves a Help page (built into the frontend image from docs/help). `doc` may name a
 * section, `administer/usage#the-usage-page`: the German pages keep the English section names as anchors.
 */
export function helpUrl(doc?: string, language?: string): string {
  // Help is in English and German (docs/help/pages-de, served under /help/de); the other console
  // languages read the English one.
  const root = language?.toLowerCase().startsWith("de") ? "/help/de/" : "/help/";
  if (!doc) return root;
  const [page, section] = doc.split("#", 2);
  return `${root}${page}/${section ? `#${section}` : ""}`;
}

/** The Help page of `/pair`, where a person approves an app's sign-in (a page of its own, without the drawer). */
export const PAIR_HELP_DOC = "use/sign-in-an-app";

/** Every Help page the console links to (without its section): a test holds them to pages that exist. */
export function pageHelpDocs(): string[] {
  return [
    ...new Set([
      ...PAGES.map((p) => p.doc?.split("#")[0]).filter((d): d is string => Boolean(d)),
      PAIR_HELP_DOC,
    ]),
  ];
}

/**
 * Resolve the best-matching page help entry for the current pathname, and the query string (*search*) for
 * an entry of one tab. Returns `null` if no match is found.
 */
export function resolvePageHelp(pathname: string, search = ""): PageHelpEntry | null {
  const tab = new URLSearchParams(search).get("tab");
  const def = PAGES.find(
    (p) =>
      (p.tab === undefined || p.tab === tab) &&
      (typeof p.prefix === "string"
        ? pathname.startsWith(p.prefix)
        : p.prefix.test(pathname)),
  );
  return def ? toEntry(def) : null;
}

/** Every page's entry, for tests. */
export function allPageHelp(): (PageHelpEntry & { prefix: string })[] {
  return PAGES.map((p) => ({ prefix: String(p.prefix), ...toEntry(p) }));
}
