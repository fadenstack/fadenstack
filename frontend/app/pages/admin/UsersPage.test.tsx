/**
 * An administrator suspends an account (after saying so) and lets it back in.
 * It could only be deleted from the console, with everything it owned.
 *
 * Roles and groups are picked as chips; the row keeps edit and rights in sight, the rest in a menu.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import * as admin from "~/api/admin";
import type { AdminUser, Group, RbacRole } from "~/api/admin";
import { renderPage } from "~/test/renderPage";

import UsersPage from "./UsersPage";

vi.mock("~/api/admin", async (importOriginal) => {
  const actual = await importOriginal<typeof import("~/api/admin")>();
  return {
    ...actual,
    adminUsers: {
      ...actual.adminUsers,
      list: vi.fn(),
      listRoles: vi.fn().mockResolvedValue([]),
      setActive: vi.fn(),
      setAdministrator: vi.fn(),
      handOver: vi.fn(),
      createResetLink: vi.fn(),
      setUserRoles: vi.fn(),
      setUsageGroup: vi.fn(),
      createUser: vi.fn(),
    },
    adminGroups: {
      ...actual.adminGroups,
      list: vi.fn().mockResolvedValue([]),
      addMembers: vi.fn(),
      removeMember: vi.fn(),
    },
  };
});

const users = vi.mocked(admin.adminUsers);
const groups = vi.mocked(admin.adminGroups);

function role(id: string, name: string, permissions: [string, string][] = []): RbacRole {
  return {
    id,
    name,
    description: null,
    is_builtin: false,
    created_at: "2026-10-01T00:00:00Z",
    permissions: permissions.map(([resource, action]) => ({ id: `${resource}:${action}`, resource, action })),
    user_count: 0,
  };
}

function team(id: string, overrides: Partial<Group> = {}): Group {
  return { id, name: id, description: null, created_at: "2026-10-01T00:00:00Z", roles: [], member_count: 0, ...overrides };
}

/** Open the row's menu of further actions. */
async function openMenu(container: HTMLElement, id = "u-1") {
  await userEvent.click(container.querySelector(`[data-user-more='${id}']`) as HTMLElement);
  return screen.findByRole("menu");
}

/** A menu entry, which lives outside the page's container. */
function entry(selector: string): HTMLElement | null {
  return document.querySelector(selector);
}

function person(overrides: Partial<AdminUser> = {}): AdminUser {
  return {
    id: "u-1",
    email: "pat@example.com",
    is_active: true,
    is_superuser: false,
    is_verified: true,
    usage_group_id: null,
    usage_group_name: null,
    developer_mode: false,
    developer_mode_until: null,
    roles: [],
    permissions: [],
    teams: [],
    ...overrides,
  } as AdminUser;
}

describe("suspending an account", () => {
  beforeEach(() => {
    users.setActive.mockReset().mockResolvedValue(person({ is_active: false }));
  });

  it("asks first, then suspends", async () => {
    users.list.mockResolvedValue([person()]);
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");

    await openMenu(container);
    await userEvent.click(entry("[data-user-suspend='u-1']") as HTMLElement);
    expect(users.setActive).not.toHaveBeenCalled();
    expect(screen.getByText(/Nothing of theirs is deleted/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Suspend" }));
    await waitFor(() => expect(users.setActive).toHaveBeenCalledWith("u-1", false));
  });

  it("lets a suspended account back in", async () => {
    users.list.mockResolvedValue([person({ is_active: false })]);
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");

    await openMenu(container);
    await userEvent.click(entry("[data-user-reactivate='u-1']") as HTMLElement);
    await waitFor(() => expect(users.setActive).toHaveBeenCalledWith("u-1", true));
  });
});

describe("rights: administrator and auditor", () => {
  beforeEach(() => {
    users.setAdministrator.mockReset().mockResolvedValue(person({ is_superuser: true }));
    users.handOver.mockReset().mockResolvedValue(person({ id: "u-2", is_superuser: true }));
  });

  it("grants the administrator right only with a reason", async () => {
    users.list.mockResolvedValue([person()]);
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");

    await userEvent.click(container.querySelector("[data-user-rights='u-1']") as HTMLElement);
    const grant = await screen.findByRole("button", { name: "Make administrator" });
    expect(grant).toBeDisabled();
    await userEvent.type(screen.getByLabelText(/Reason/), "Taking over the night shift");
    await userEvent.click(grant);
    await waitFor(() =>
      expect(users.setAdministrator).toHaveBeenCalledWith("u-1", true, "Taking over the night shift"),
    );
  });

  it("hands the administrator right to someone else in one step", async () => {
    users.list.mockResolvedValue([
      person({ is_superuser: true }),
      person({ id: "u-2", email: "sam@example.com" }),
    ]);
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("sam@example.com");

    await userEvent.click(container.querySelector("[data-user-rights='u-1']") as HTMLElement);
    await userEvent.type(await screen.findByLabelText(/Reason/), "Pat leaves the company");
    await userEvent.click(screen.getByLabelText("To"));
    await userEvent.click(await screen.findByRole("option", { name: "sam@example.com" }));
    await userEvent.click(screen.getByRole("button", { name: "Hand over" }));
    await waitFor(() =>
      expect(users.handOver).toHaveBeenCalledWith("u-1", "administrator", "u-2", "Pat leaves the company", false),
    );
  });
});

describe("a password reset link", () => {
  it("is made only with a reason, and shown once with the token in the fragment", async () => {
    users.list.mockResolvedValue([person()]);
    users.createResetLink.mockResolvedValue({ token: "the-token-0123456789", expires_at: "2026-10-25T21:00:00Z" });
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");
    await openMenu(container);
    await userEvent.click(entry("[data-user-reset-link='u-1']") as HTMLElement);
    expect(screen.getByRole("button", { name: "Create link" })).toBeDisabled();
    await userEvent.type(screen.getByLabelText(/^Reason/), "Pat lost the password");
    await userEvent.click(screen.getByRole("button", { name: "Create link" }));
    expect(users.createResetLink).toHaveBeenCalledWith("u-1", "Pat lost the password", 1);
    const url = (await screen.findByTestId("reset-link-url")) as HTMLInputElement;
    expect(url.value).toBe(`${window.location.origin}/reset-password#link=the-token-0123456789`);
    expect(screen.getByTestId("reset-link-made")).toHaveTextContent("works once");
  });

  it("says why the server refused it", async () => {
    users.list.mockResolvedValue([person()]);
    users.createResetLink.mockRejectedValue(new Error("Start Root Mode first: a password reset link is recorded with its reason."));
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");
    await openMenu(container);
    await userEvent.click(entry("[data-user-reset-link='u-1']") as HTMLElement);
    await userEvent.type(screen.getByLabelText(/^Reason/), "Pat lost the password");
    await userEvent.click(screen.getByRole("button", { name: "Create link" }));
    expect(await screen.findByText(/Start Root Mode first/)).toBeInTheDocument();
    expect(screen.queryByTestId("reset-link-url")).not.toBeInTheDocument();
  });

  it("is not offered for a suspended account", async () => {
    users.list.mockResolvedValue([person({ is_active: false })]);
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");
    await openMenu(container);
    expect(entry("[data-user-reset-link='u-1']")).toBeNull();
    expect(entry("[data-user-reactivate='u-1']")).not.toBeNull();
  });
});

describe("roles and groups as chips", () => {
  beforeEach(() => {
    users.listRoles.mockResolvedValue([
      role("r-viewer", "viewer", [["models", "read"]]),
      role("r-editor", "editor", [["models", "read"], ["models", "write"], ["agents", "write"]]),
    ]);
    groups.list.mockResolvedValue([team("Lab"), team("Sales"), team("Old", { archived_at: "2026-09-01T00:00:00Z" })]);
    users.setUserRoles.mockReset().mockResolvedValue(person());
    users.setUsageGroup.mockReset().mockResolvedValue(person());
    groups.addMembers.mockReset().mockResolvedValue(undefined);
    groups.removeMember.mockReset().mockResolvedValue(undefined);
  });

  it("shows the groups a person belongs to apart from their usage group", async () => {
    users.list.mockResolvedValue([
      person({
        teams: [{ id: "Lab", name: "Lab", source: null, archived: false }],
        usage_group_id: "Sales",
        usage_group_name: "Sales",
      }),
    ]);
    const { container } = renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");

    const cell = container.querySelector("[data-user-groups='u-1']") as HTMLElement;
    expect(within(cell).getByText("Lab")).toBeInTheDocument();
    expect(within(cell).queryByText("Sales")).toBeNull();
    expect(screen.getByText("Sales")).toBeInTheDocument();
  });

  it("edits roles and groups from an icon button, joining and leaving only what changed", async () => {
    users.list.mockResolvedValue([
      person({
        roles: [role("r-viewer", "viewer", [["models", "read"]])],
        teams: [{ id: "Lab", name: "Lab", source: null, archived: false }],
      }),
    ]);
    renderPage(<UsersPage />);
    await screen.findByText("pat@example.com");

    await userEvent.click(screen.getByRole("button", { name: "Edit roles and groups" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Edit pat@example.com")).toBeInTheDocument();

    // A role is added from the search list, with what it allows one click away.
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Roles" }));
    await userEvent.click(await screen.findByRole("option", { name: /^editor/ }));
    await userEvent.click(within(dialog).getByRole("button", { name: /What these roles allow \(3 permissions\)/ }));
    expect(within(dialog).getByText("agents")).toBeInTheDocument();

    // Lab is left, Sales joined; the archived group is not offered.
    const lab = within(dialog).getByRole("button", { name: "Lab" });
    await userEvent.click(within(lab).getByTestId("CancelIcon"));
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Groups" }));
    expect(screen.queryByRole("option", { name: /^Old/ })).toBeNull();
    await userEvent.click(await screen.findByRole("option", { name: /^Sales/ }));

    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(users.setUserRoles).toHaveBeenCalledWith("u-1", ["r-viewer", "r-editor"]));
    expect(groups.addMembers).toHaveBeenCalledWith("Sales", ["u-1"]);
    expect(groups.removeMember).toHaveBeenCalledWith("Lab", "u-1");
    expect(users.setUsageGroup).not.toHaveBeenCalled();
  });

  it("creates a user in one go: account, roles, groups and usage group", async () => {
    users.list.mockResolvedValue([]);
    users.createUser.mockResolvedValue(person({ id: "u-new", email: "new@example.com" }));
    renderPage(<UsersPage />);
    await screen.findByText("No users found.");

    await userEvent.click(screen.getByRole("button", { name: "Create User" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "Account" })).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: "Access" })).toBeInTheDocument();
    await userEvent.type(within(dialog).getByLabelText(/Email/), "new@example.com");
    await userEvent.type(within(dialog).getByLabelText(/Password/), "a-long-enough-password");
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Roles" }));
    await userEvent.click(await screen.findByRole("option", { name: /^viewer/ }));
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Groups" }));
    await userEvent.click(await screen.findByRole("option", { name: /^Lab/ }));
    await userEvent.keyboard("{Escape}");
    await userEvent.click(within(dialog).getByRole("combobox", { name: "Usage group" }));
    await userEvent.click(await screen.findByRole("option", { name: "Sales" }));

    await userEvent.click(within(dialog).getByRole("button", { name: "Create User" }));
    await waitFor(() =>
      expect(users.createUser).toHaveBeenCalledWith({
        email: "new@example.com",
        password: "a-long-enough-password",
        is_superuser: false,
        role_ids: ["r-viewer"],
      }),
    );
    await waitFor(() => expect(groups.addMembers).toHaveBeenCalledWith("Lab", ["u-new"]));
    await waitFor(() => expect(users.setUsageGroup).toHaveBeenCalledWith("u-new", "Sales"));
  });
});
