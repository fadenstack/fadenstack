/** Notices above every admin page (AdminNotices.tsx): worded from their codes, errors not to be hidden. */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import * as admin from "~/api/admin";

import { AdminNotices } from "./AdminNotices";

let list: MockInstance<typeof admin.adminNotices.list>;

beforeEach(() => {
  sessionStorage.clear();
  list = vi.spyOn(admin.adminNotices, "list");
});

describe("admin notices", () => {
  it("words the licence's countdown, with its day and date", async () => {
    list.mockResolvedValue([
      { code: "licence_expiring", severity: "warning", params: { days: 12, date: "2026-11-05" } },
      { code: "licence_seats_over", severity: "warning", params: { used: 12, seats: 10 } },
    ]);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-licence_expiring")).toHaveTextContent(
      "The Enterprise licence expires in 12 days, on Nov 5, 2026.",
    );
    expect(screen.getByTestId("admin-notice-licence_seats_over")).toHaveTextContent("12 active accounts");
  });

  it("says when old request records will be deleted, and where to change it", async () => {
    list.mockResolvedValue([
      { code: "usage_purge_pending", severity: "warning", params: { days: 90, date: "2026-11-04" } },
    ]);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-usage_purge_pending")).toHaveTextContent(
      "Request records older than 90 days will be deleted from Nov 4, 2026. Change the retention under Settings → Usage and privacy.",
    );
  });

  it("words a budget's threshold, its period in the reader's words, and names no person", async () => {
    list.mockResolvedValue([
      { code: "budget_threshold", severity: "warning", params: { name: "Sales per month", threshold: 80, period: "month" } },
    ]);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-budget_threshold")).toHaveTextContent(
      "The budget Sales per month has used 80 % of its amount this month.",
    );
  });

  it("counts one day as one", async () => {
    list.mockResolvedValue([{ code: "licence_grace", severity: "error", params: { days: 1, date: "2026-11-20" } }]);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-licence_grace")).toHaveTextContent("stop in 1 day,");
  });

  it("hides a warning until the browser is closed, never an error", async () => {
    list.mockResolvedValue([
      { code: "licence_expired", severity: "error", params: { date: "2026-10-23" } },
      { code: "licence_missing", severity: "warning", params: {} },
    ]);
    render(<AdminNotices isSuperuser />);
    const warning = await screen.findByTestId("admin-notice-licence_missing");
    const error = screen.getByTestId("admin-notice-licence_expired");
    expect(error.querySelector("button")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Hide until the browser is closed" }));
    await waitFor(() => expect(warning).not.toBeInTheDocument());
    expect(screen.getByTestId("admin-notice-licence_expired")).toBeInTheDocument();
    expect(sessionStorage.getItem("faden.notices.hidden")).toContain("licence_missing");
  });

  it("shows a hidden countdown again once it moves on", async () => {
    sessionStorage.setItem("faden.notices.hidden", JSON.stringify(['licence_expiring:{"days":12,"date":"2026-11-05"}']));
    list.mockResolvedValue([{ code: "licence_expiring", severity: "warning", params: { days: 11, date: "2026-11-05" } }]);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-licence_expiring")).toHaveTextContent("11 days");
  });

  it("sends failing mail to Settings > Mail without blaming the mail server", async () => {
    list.mockResolvedValue([{ code: "mail_failing", severity: "error", params: { code: "mailer_unreachable" } }]);
    render(<AdminNotices isSuperuser />);
    const notice = await screen.findByTestId("admin-notice-mail_failing");
    expect(notice).toHaveTextContent("Mail is failing (mailer_unreachable): Settings → Mail shows why and what to do.");
    expect(notice).not.toHaveTextContent("mail server said");
  });

  it("says that requests to cloud models go out unmasked while PII is off, and cannot be hidden", async () => {
    list.mockResolvedValue([{ code: "pii_off_cloud", severity: "error", params: { date: "2026-10-30" } }]);
    render(<AdminNotices isSuperuser />);
    const notice = await screen.findByTestId("admin-notice-pii_off_cloud");
    expect(notice).toHaveTextContent(
      "PII is off: requests to cloud models go out with personal data unmasked (PII was last on Oct 30, 2026). " +
        "Switch the PII module on again: faden module enable pii.",
    );
    expect(notice.querySelector("button")).toBeNull();
  });

  it("says something for a code it has no words for", async () => {
    list.mockResolvedValue([{ code: "brand_new", severity: "info", params: {} }]);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-brand_new")).toHaveTextContent("A notice for administrators: brand_new");
  });

  it("asks nothing for someone who is not a superuser, and shows nothing when the request fails", async () => {
    const { container } = render(<AdminNotices isSuperuser={false} />);
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(list).not.toHaveBeenCalled();

    list.mockRejectedValue(new Error("403"));
    const other = render(<AdminNotices isSuperuser />);
    await waitFor(() => expect(list).toHaveBeenCalled());
    expect(other.container).toBeEmptyDOMElement();
  });

  it("lifts a restriction nothing enforces from its notice, after a confirmation", async () => {
    list
      .mockResolvedValueOnce([
        { code: "restriction_tool_mode_ceilings", severity: "warning", params: { name: "tool_mode_ceilings" } },
      ])
      .mockResolvedValue([]);
    const lift = vi.spyOn(admin.adminNotices, "liftRestriction").mockResolvedValue(undefined);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-restriction_tool_mode_ceilings")).toHaveTextContent(
      "Tool mode limits need Fadenstack Enterprise: until it is back, tools in every chat are read-only.",
    );

    fireEvent.click(screen.getByRole("button", { name: "Lift" }));
    expect(await screen.findByText(/Tools in every chat go back to the mode each person picks/)).toBeInTheDocument();
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Lift" }));
    await waitFor(() => expect(lift).toHaveBeenCalledWith("tool_mode_ceilings"));
    await waitFor(() => expect(screen.queryByTestId("admin-notice-restriction_tool_mode_ceilings")).toBeNull());
  });

  it("words the admin role without the right, and marks the accounts reviewed from its notice", async () => {
    const names = "amy@example.com, zed@example.com";
    list
      .mockResolvedValueOnce([{ code: "admin_role_without_right", severity: "warning", params: { names } }])
      .mockResolvedValue([]);
    const reviewed = vi.spyOn(admin.adminNotices, "reviewAdminRole").mockResolvedValue(undefined);
    render(<AdminNotices isSuperuser />);
    expect(await screen.findByTestId("admin-notice-admin_role_without_right")).toHaveTextContent(
      `These accounts hold the admin role without the administrator right, directly or through a group: ${names}.`,
    );
    fireEvent.click(screen.getByRole("button", { name: "Reviewed" }));
    await waitFor(() => expect(reviewed).toHaveBeenCalledWith(names));
    await waitFor(() => expect(screen.queryByTestId("admin-notice-admin_role_without_right")).toBeNull());
  });

  it("offers lifting only on restrictions", async () => {
    list.mockResolvedValue([{ code: "licence_expiring", severity: "warning", params: { days: 3, date: "2026-11-05" } }]);
    render(<AdminNotices isSuperuser />);
    await screen.findByTestId("admin-notice-licence_expiring");
    expect(screen.queryByRole("button", { name: "Lift" })).toBeNull();
  });
});
