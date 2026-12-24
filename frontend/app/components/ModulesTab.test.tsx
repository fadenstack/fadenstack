/**
 * Settings > Modules: the provenance module shows what its engine says, and
 * switching it off asks for an acknowledgement of what is lost (EU AI Act
 * Art. 50(2)) before the request goes out with `confirm: true`. Other modules
 * keep the plain confirmation. With the Mail page, the mailer's card links
 * there instead of showing the mail server's settings one by one.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import * as provenance from "~/api/provenance";
import { servicesApi, type ServiceInfo } from "~/api/services";
import { systemSettingsApi, type SystemSettingSchemaItem } from "~/api/systemSettings";
import { useServices } from "~/lib/ServicesContext";

import ModulesTab from "./ModulesTab";

vi.mock("~/lib/ServicesContext", () => ({ useServices: vi.fn() }));
vi.mock("~/api/provenance", async (importOriginal) => ({
  ...(await importOriginal<typeof import("~/api/provenance")>()),
  fetchProvenanceStatus: vi.fn(),
}));

const services = vi.mocked(useServices);
const status = vi.mocked(provenance.fetchProvenanceStatus);

const PROVENANCE: ServiceInfo = {
  name: "provenance",
  display_name: "Provenance",
  description: "Marks AI-generated content as such.",
  configured: true,
  enabled: true,
  status: "healthy",
  module_type: "container",
  containers: [{ name: "faden-provenance", state: "running" }],
  disable_warning: "Generated content will no longer be marked as AI-generated.",
};

const SKILLS: ServiceInfo = {
  name: "skills",
  display_name: "Skills Registry",
  description: "Reusable instructions.",
  configured: true,
  enabled: true,
  status: "healthy",
  module_type: "container",
  containers: [{ name: "faden-skills", state: "running" }],
  disable_warning: null,
};

const RUNNING: provenance.ProvenanceStatus = {
  enabled: true,
  state: "running",
  contract: "provenance/v1",
  expected_contract: "provenance/v1",
  contract_supported: true,
  engine_version: "0.5.0",
  capabilities: { images: false, receipts: true, records: false, detect: false },
  plugins: [],
};

const refresh = vi.fn(async () => {});

beforeEach(() => {
  vi.clearAllMocks();
  services.mockReturnValue({
    services: [PROVENANCE, SKILLS],
    loading: false,
    error: null,
    isModuleEnabled: () => true,
    getModule: (name: string) => [PROVENANCE, SKILLS].find((s) => s.name === name),
    refresh,
  });
  vi.spyOn(systemSettingsApi, "schema").mockResolvedValue([]);
  vi.spyOn(systemSettingsApi, "values").mockResolvedValue({ items: {} });
  status.mockResolvedValue(RUNNING);
});

function done(module: string, action: "enable" | "disable") {
  return { module, action, errors: [] as string[] };
}

describe("ModulesTab: provenance", () => {
  it("shows the module with the contract and capabilities its engine reports", async () => {
    render(<ModulesTab />);

    expect(screen.getByText("Provenance")).toBeInTheDocument();
    expect(screen.getByText(/EU AI Act, Art\. 50\(2\)/)).toBeInTheDocument();
    expect(await screen.findByTestId("provenance-contract")).toHaveTextContent(
      "Contract: provenance/v1",
    );
    expect(screen.getByText("Version 0.5.0")).toBeInTheDocument();
    expect(screen.getByTestId("provenance-capability-receipts")).toHaveTextContent(
      "Receipts: available",
    );
    expect(screen.getByTestId("provenance-capability-images")).toHaveTextContent(
      "Pictures: not available yet",
    );
    expect(screen.getByTestId("provenance-plugins")).toHaveTextContent("No plugins loaded");
  });

  it("shows an engine that does not answer as not running", async () => {
    status.mockResolvedValue({
      ...RUNNING,
      state: "not_running",
      contract: null,
      contract_supported: false,
      engine_version: null,
      capabilities: {},
    });
    render(<ModulesTab />);

    const notice = await screen.findByTestId("provenance-not-running");
    expect(notice).toHaveTextContent("Not running");
    expect(notice).toHaveTextContent("Content cannot be marked while the engine is not running.");
  });

  it("switches off only after the warning is acknowledged, and sends the confirmation", async () => {
    const disable = vi
      .spyOn(servicesApi, "disable")
      .mockResolvedValue(done("provenance", "disable"));
    render(<ModulesTab />);

    await userEvent.click(screen.getByRole("switch", { name: "Toggle Provenance" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByTestId("module-disable-warning")).toHaveTextContent(
      "EU AI Act (Art. 50(2))",
    );
    expect(dialog).toHaveTextContent("recorded in the audit log");

    const confirm = within(dialog).getByTestId("module-confirm-action");
    expect(confirm).toHaveTextContent("Switch off");
    expect(confirm).toBeDisabled();
    await userEvent.click(within(dialog).getByTestId("module-disable-ack"));
    expect(confirm).toBeEnabled();
    await userEvent.click(confirm);

    await waitFor(() =>
      expect(disable).toHaveBeenCalledWith("provenance", { confirm: true }),
    );
    expect(refresh).toHaveBeenCalled();
  });

  it("asks again the next time: the acknowledgement is not kept", async () => {
    const disable = vi.spyOn(servicesApi, "disable");
    render(<ModulesTab />);

    await userEvent.click(screen.getByRole("switch", { name: "Toggle Provenance" }));
    let dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByTestId("module-disable-ack"));
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());

    await userEvent.click(screen.getByRole("switch", { name: "Toggle Provenance" }));
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByTestId("module-confirm-action")).toBeDisabled();
    expect(disable).not.toHaveBeenCalled();
  });

  it("carries the public check page's settings in its card", async () => {
    render(<ModulesTab />);

    await userEvent.click(screen.getByRole("button", { name: "Module settings" }));
    expect(
      await screen.findByRole("switch", { name: "Offer a public check page" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Contact for text checks" })).toBeInTheDocument();
  });

  it("shows the server's refusal when it asks for the confirmation", async () => {
    vi.spyOn(servicesApi, "disable").mockRejectedValue(
      new Error("To switch it off, confirm it (send confirm: true)."),
    );
    render(<ModulesTab />);

    await userEvent.click(screen.getByRole("switch", { name: "Toggle Provenance" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByTestId("module-disable-ack"));
    await userEvent.click(within(dialog).getByTestId("module-confirm-action"));

    expect(await screen.findByText(/confirm it \(send confirm: true\)/)).toBeInTheDocument();
  });
});

describe("ModulesTab: mailer", () => {
  const MAILER: ServiceInfo = {
    name: "mailer",
    display_name: "Mailer",
    description: "Mail.",
    configured: true,
    enabled: true,
    status: "healthy",
    module_type: "container",
    containers: [{ name: "faden-mailer", state: "running" }],
    disable_warning: null,
  };

  const setting = (key: string, label: string): SystemSettingSchemaItem => ({
    key, type: "string", category: "notifications", group: "smtp", label, description: "", is_secret: false,
    default: "", apply_scope: "live_reload", service_targets: [], protected: false, enum_values: [],
  });

  beforeEach(() => {
    services.mockReturnValue({
      services: [MAILER],
      loading: false,
      error: null,
      isModuleEnabled: () => true,
      getModule: () => MAILER,
      refresh,
    });
    vi.spyOn(systemSettingsApi, "schema").mockResolvedValue([
      setting("faden_mailer.smtp.host", "SMTP Host"),
      setting("faden_mailer.admin_recipients", "Admin Alert Recipients"),
      setting("faden_mailer.alert_cooldown_minutes", "Alert Cooldown"),
    ]);
  });

  it("links to Settings > Mail instead of the mail server's raw fields, keeping the rest and start/stop", async () => {
    const openMail = vi.fn();
    render(<ModulesTab onOpenMail={openMail} />);

    const moved = await screen.findByTestId("mailer-settings-moved");
    expect(moved).toHaveTextContent("are set under Settings → Mail");
    await userEvent.click(within(moved).getByRole("button", { name: "Open mail settings" }));
    expect(openMail).toHaveBeenCalledTimes(1);

    await userEvent.click(await screen.findByRole("button", { name: "Module settings" }));
    expect(await screen.findByRole("textbox", { name: "Alert Cooldown" })).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "SMTP Host" })).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Admin Alert Recipients" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled();
  });

  it("says that changing a protected setting needs root mode", async () => {
    vi.spyOn(systemSettingsApi, "schema").mockResolvedValue([
      { ...setting("faden_mailer.service_url", "Mail Service URL"), description: "Where the mail service runs.",
        protected: true },
      { ...setting("faden_mailer.alert_cooldown_minutes", "Alert Cooldown"), description: "Minutes between alerts." },
    ]);
    render(<ModulesTab onOpenMail={() => {}} />);

    await userEvent.click(await screen.findByRole("button", { name: "Module settings" }));
    expect(await screen.findByRole("textbox", { name: "Mail Service URL" })).toHaveAccessibleDescription(
      "Where the mail service runs. Changing it needs root mode: switch it on in the top bar.",
    );
    expect(screen.getByRole("textbox", { name: "Alert Cooldown" })).toHaveAccessibleDescription("Minutes between alerts.");
  });

  it("shows the raw fields where the server offers no Mail page", async () => {
    render(<ModulesTab />);

    await userEvent.click(await screen.findByRole("button", { name: "Module settings" }));
    expect(await screen.findByRole("textbox", { name: "SMTP Host" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Admin Alert Recipients" })).toBeInTheDocument();
    expect(screen.queryByTestId("mailer-settings-moved")).not.toBeInTheDocument();
  });
});

describe("ModulesTab: other modules", () => {
  it("keep the plain confirmation, without the acknowledgement", async () => {
    const disable = vi
      .spyOn(servicesApi, "disable")
      .mockResolvedValue(done("skills", "disable"));
    render(<ModulesTab />);

    await userEvent.click(screen.getByRole("switch", { name: "Toggle Skills Registry" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByTestId("module-disable-warning")).not.toBeInTheDocument();
    expect(within(dialog).queryByTestId("module-disable-ack")).not.toBeInTheDocument();
    const confirm = within(dialog).getByTestId("module-confirm-action");
    expect(confirm).toHaveTextContent("Stop");
    await userEvent.click(confirm);

    await waitFor(() =>
      expect(disable).toHaveBeenCalledWith("skills", { confirm: false }),
    );
  });

  it("do not ask the provenance engine", async () => {
    services.mockReturnValue({
      services: [SKILLS],
      loading: false,
      error: null,
      isModuleEnabled: () => true,
      getModule: () => SKILLS,
      refresh,
    });
    render(<ModulesTab />);

    expect(await screen.findByText("Skills Registry")).toBeInTheDocument();
    expect(status).not.toHaveBeenCalled();
  });
});

describe("ModulesTab: RAG Lite", () => {
  const RAG_LITE: ServiceInfo = {
    name: "rag_lite",
    display_name: "RAG Lite",
    description: "Embedded RAG.",
    configured: true,
    enabled: true,
    status: "healthy",
    module_type: "plugin",
    containers: [],
    disable_warning: null,
  };
  const setting = (
    key: string,
    label: string,
    type: SystemSettingSchemaItem["type"] = "string",
  ): SystemSettingSchemaItem => ({
    key, type, category: "modules", group: "rag_lite", label, description: "", is_secret: false,
    default: "", apply_scope: "live_reload", service_targets: [], protected: false, enum_values: [],
  });

  it("shows the registry's rag_lite settings, leaving the enable flag to the card's switch", async () => {
    services.mockReturnValue({
      services: [RAG_LITE],
      loading: false,
      error: null,
      isModuleEnabled: () => true,
      getModule: () => RAG_LITE,
      refresh,
    });
    vi.spyOn(systemSettingsApi, "schema").mockResolvedValue([
      setting("rag_lite.enabled", "RAG Lite Enabled", "bool"),
      setting("rag_lite.embedding_model", "Embedding Model"),
      setting("rag_lite.file_store_root", "File Store Root Path"),
    ]);
    render(<ModulesTab />);

    await userEvent.click(await screen.findByRole("button", { name: "Module settings" }));
    expect(await screen.findByRole("textbox", { name: "Embedding Model" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "File Store Root Path" })).toBeInTheDocument();
    expect(screen.queryByText("RAG Lite Enabled")).not.toBeInTheDocument();
  });
});
