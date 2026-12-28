import {
  type RouteConfig,
  index,
  layout,
  route,
} from "@react-router/dev/routes";

export default [
  index("routes/home.tsx"),
  route("/login", "routes/login.tsx"),
  route("/forgot-password", "routes/forgot-password.tsx"),
  route("/reset-password", "routes/reset-password.tsx"),
  // The second sign-in before Bypass is switched on in a chat app; opened by the app, no console sign-in.
  route("/step-up", "routes/step-up.tsx"),
  // Checking a picture or file without an account, when an administrator
  // offers it; otherwise the page says it is not offered here.
  route("/check", "routes/check.tsx"),
  // Approving an app's sign-in by its code (pairing): any signed-in person, not only those who chat.
  route("/pair", "routes/pair.tsx"),
  // Which build this server runs: open pages ask, to notice an upgrade.
  route("/_build", "routes/build.ts"),
  // Standalone chat UI
  layout("routes/chat.tsx", [
    // One route, not two: as separate entries, starting a chat (/chat ->
    // /chat/:id) unmounted and remounted the whole page, which re-fetched
    // the sidebar, languages, policies and models in the same instant the
    // first message went out -- ten requests competing with the reply.
    route("/chat/:sessionId?", "pages/chat/ChatPage.tsx"),
    // The skills a user owns, is shared or can see -- outside the admin pages.
    route("/apps", "pages/apps/MyAppsPage.tsx"),
    route("/skills", "pages/skills/MySkillsPage.tsx"),
    route("/skills/:id", "pages/skills/MySkillPage.tsx"),
    // The agents a user looks after (maintainers, agents permissions) -- the
    // admin console is for superusers.
    route("/agents", "pages/agents/MyAgentsPage.tsx"),
    route("/agents/:slug", "pages/agents/MyAgentPage.tsx"),
    // Checking content for marks of AI generation (provenance:check).
    route("/check-content", "pages/check/CheckContentPage.tsx"),
  ]),
  // The signed-in person's own pages, whichever modules are on.
  layout("routes/account.tsx", [
    // Everyone's own usage of the models, its limits and who may see it.
    route("/usage", "pages/usage/MyUsagePage.tsx"),
    // Everyone's own tool rules: ask first or switch a tool off (never allow).
    route("/my-tool-rules", "pages/account/MyToolRulesPage.tsx"),
  ]),
  layout("routes/admin.tsx", [
    route("/admin", "pages/admin/AdminRouteRedirectPage.tsx"),
    route("/admin/dashboard", "pages/admin/DashboardPage.tsx"),
    route("/admin/containers", "pages/admin/ContainersPage.tsx"),
    route("/admin/containers/new", "pages/admin/CreateContainerPage.tsx"),
    route("/admin/containers/:id", "pages/admin/ContainerDetailPage.tsx"),
    route("/admin/containers/:id/edit", "pages/admin/CreateContainerPage.tsx", {
      id: "admin-container-edit",
    }),
    route("/admin/images", "pages/admin/ImagesPage.tsx"),
    route("/admin/networks", "pages/admin/NetworksPage.tsx"),
    route("/admin/stacks", "pages/admin/StacksPage.tsx"),
    route("/admin/logs", "pages/admin/LogsPage.tsx"),
    route("/admin/audit", "pages/admin/AuditRedirectPage.tsx"),
    route("/admin/settings", "pages/admin/SettingsPage.tsx"),
    route("/admin/updates", "pages/admin/UpdatesPage.tsx"),
    route("/admin/users", "pages/admin/UsersPage.tsx"),
    route("/admin/roles", "pages/admin/RolesPage.tsx"),
    route("/admin/groups", "pages/admin/GroupsPage.tsx"),
    route("/admin/api-tokens", "pages/admin/ApiTokensPage.tsx"),
    route("/admin/auth-providers", "pages/admin/AuthProvidersPage.tsx"),
    route("/admin/llm/providers", "pages/admin/llm/ProvidersPage.tsx"),
    // The models pages moved into the marketplace; old links land there.
    route("/admin/llm/models", "pages/admin/marketplace/ModelsRedirect.tsx", { id: "legacy-models" }),
    route("/admin/llm/models/:id", "pages/admin/marketplace/ModelsRedirect.tsx", { id: "legacy-model-detail" }),
    route("/admin/llm/runtimes", "pages/admin/llm/RuntimesPage.tsx"),
    route("/admin/llm/runtimes/:id", "pages/admin/llm/RuntimeDetailPage.tsx"),
    // Clusters and deployments - separate from the legacy Runtime screens
    // by design (migration plan requirement 3).
    route("/admin/clusters", "pages/admin/clusters/ClustersPage.tsx"),
    route("/admin/clusters/:id", "pages/admin/clusters/ClusterDetailPage.tsx"),
    route("/admin/marketplace", "pages/admin/marketplace/MarketplacePage.tsx"),
    route("/admin/deployments", "pages/admin/clusters/DeploymentsPage.tsx"),
    route(
      "/admin/deployments/:id",
      "pages/admin/inference/InferenceDeploymentDetailPage.tsx",
    ),
    route("/admin/nodes", "pages/admin/nodes/NodeFleetPage.tsx"),
    route("/admin/nodes/profiles", "pages/admin/nodes/NodeProfilesPage.tsx"),
    route("/admin/nodes/:id", "pages/admin/nodes/NodeDetailPage.tsx"),
    route("/admin/scheduler", "pages/admin/SchedulerPage.tsx"),
    // Checking content — guarded by the provenance module
    layout("routes/provenance-guard.tsx", [
      route("/admin/check-content", "pages/admin/provenance/AdminCheckContentPage.tsx"),
    ]),
    route("/admin/llm/agent-trace", "pages/admin/llm/LlmCallsPage.tsx"),
    route("/admin/llm/endpoint", "pages/admin/agents/ApiDocsPage.tsx"),
    // PII routes — guarded by module status
    layout("routes/pii-guard.tsx", [
      route("/admin/pii/dashboard", "pages/admin/pii/PIIDashboardPage.tsx"),
      route("/admin/pii/activity", "pages/admin/pii/PIIActivityLogPage.tsx"),
      route("/admin/pii/policies", "pages/admin/pii/PIITenantPoliciesPage.tsx"),
    ]),
    // Security map
    route("/admin/security-map", "pages/admin/SecurityMapPage.tsx"),
    // The server's certificate authority, to install on devices
    route("/admin/server-certificate", "pages/admin/ServerCertificatePage.tsx"),
    // Observability dashboard (cost, usage, performance)
    route("/admin/observability", "pages/admin/observability/ObservabilityPage.tsx"),
    // Usage for teams, agents, models and providers (usage:read)
    route("/admin/usage", "pages/admin/usage/UsagePage.tsx"),
    // Budgets per team, agent, person or the organisation (while the server offers `budgets`)
    route("/admin/budgets", "pages/admin/budgets/BudgetsPage.tsx"),
    // User profile
    route("/admin/profile", "pages/admin/ProfilePage.tsx"),
    // Chat routes — guarded by the chat-guard layout that checks module status
    layout("routes/chat-guard.tsx", [
      route("/admin/chat/projects", "pages/admin/chat/ChatProjectsPage.tsx"),
      route("/admin/chat/sessions", "pages/admin/chat/ChatSessionsPage.tsx"),
      route(
        "/admin/chat/attachments",
        "pages/admin/chat/ChatAttachmentsPage.tsx",
      ),
    ]),
    // RAG routes — guarded by the rag-guard layout that checks module status
    layout("routes/rag-guard.tsx", [
      route("/admin/rag/runtime", "pages/admin/rag/RagRuntimeConfigPage.tsx"),
      route("/admin/rag/collectors", "pages/admin/rag/RagCollectorsPage.tsx"),
      route("/admin/rag/explorer", "pages/admin/rag/RagExplorerPage.tsx"),
      route("/admin/rag/publishes", "pages/admin/rag/RagPublishesPage.tsx"),
      route("/admin/rag/search", "pages/admin/rag/RagSearchPage.tsx"),
      // RAG Lite
      route(
        "/admin/rag/knowledge-base",
        "pages/admin/rag/RagLiteKnowledgeBasePage.tsx",
      ),
      route("/admin/rag/documents", "pages/admin/rag/RagLiteDocumentsPage.tsx"),
      route(
        "/admin/rag/collections",
        "pages/admin/rag/RagLiteCollectionsPage.tsx",
      ),
    ]),
    // MCP routes — guarded by module status
    layout("routes/mcp-guard.tsx", [
      route("/admin/mcp/servers", "pages/admin/mcp/MCPServersPage.tsx"),
      route(
        "/admin/mcp/servers/:id",
        "pages/admin/mcp/MCPServerDetailPage.tsx",
      ),
    ]),
    // Agents and the rules they (and every chat) are held to.
    route("/admin/agents", "pages/admin/agents/AgentsListPage.tsx"),
    route("/admin/agents/:slug", "pages/admin/agents/AgentDetailPage.tsx"),
    route("/admin/governance", "pages/admin/governance/GovernancePage.tsx"),
    // Skills routes — guarded by module status
    layout("routes/skills-guard.tsx", [
      route("/admin/skills", "pages/admin/skills/SkillsListPage.tsx"),
      route("/admin/skills/:id", "pages/admin/skills/SkillDetailPage.tsx"),
    ]),
  ]),
] satisfies RouteConfig;
