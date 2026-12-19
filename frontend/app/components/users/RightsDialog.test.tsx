/** Rights dialog: taking the administrator right takes the `admin` role too, unless the box is ticked. */
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { adminUsers, type AdminUser, type RbacRole } from "~/api/admin";
import { renderPage } from "~/test/renderPage";

import { RightsDialog } from "./RightsDialog";

const role = (name: string) => ({ id: `r-${name}`, name }) as unknown as RbacRole;
const person = (id: string, over: Partial<AdminUser> = {}): AdminUser =>
  ({
    id, email: `${id}@example.com`, is_active: true, is_superuser: false, is_verified: true,
    usage_group_id: null, usage_group_name: null, roles: [], permissions: [], developer_mode: false,
    developer_mode_until: null, ...over,
  }) as AdminUser;

const holder = person("pat", { is_superuser: true, roles: [role("admin")] });
const other = person("sam");
const REASON = "Pat moves to another team";

function open(user: AdminUser) {
  renderPage(<RightsDialog user={user} users={[user, other]} onClose={() => {}} onChanged={() => {}} />);
  fireEvent.change(screen.getByLabelText(/^Reason/), { target: { value: REASON } });
}

afterEach(() => vi.restoreAllMocks());

describe("the admin role in the rights dialog", () => {
  it("is taken by default: the box is off and the request says so", async () => {
    const set = vi.spyOn(adminUsers, "setAdministrator").mockResolvedValue(holder);
    open(holder);
    const box = screen.getByRole("checkbox", { name: "Keep the admin role" });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/the admin role still opens the Usage and Logs pages/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove administrator right" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith("pat", false, REASON, false));
  });

  it("is kept when the box is ticked, on removing the right", async () => {
    const set = vi.spyOn(adminUsers, "setAdministrator").mockResolvedValue(holder);
    open(holder);
    fireEvent.click(screen.getByRole("checkbox", { name: "Keep the admin role" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove administrator right" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith("pat", false, REASON, true));
  });

  it("is kept when the box is ticked, on handing the right over", async () => {
    const hand = vi.spyOn(adminUsers, "handOver").mockResolvedValue(other);
    open(holder);
    fireEvent.click(screen.getByRole("checkbox", { name: "Keep the admin role" }));
    fireEvent.mouseDown(screen.getByLabelText("To"));
    fireEvent.click(await screen.findByRole("option", { name: "sam@example.com" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Hand over" }).at(-1)!);
    await waitFor(() => expect(hand).toHaveBeenCalledWith("pat", "administrator", "sam", REASON, true));
  });

  it("is not offered to someone without the role", () => {
    open(person("lee", { is_superuser: true }));
    expect(screen.queryByRole("checkbox", { name: "Keep the admin role" })).toBeNull();
  });
});
