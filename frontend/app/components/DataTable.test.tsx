/**
 * A row's controls survive a reload (DataTable.tsx, cellContent). The pages that reload every few seconds while
 * jobs run (Scheduler, RAG collectors and publishes) pass new rows and a new columns array each time; the cells
 * used to be remounted then, and a keyboard user's focus on a row's button was lost.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import Button from "@mui/material/Button";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import { DataTable, type ColumnDef } from "./DataTable";

interface Job {
  id: string;
  name: string;
  status: string;
}

/** A row's menu, a component with its own state, as several pages have. */
function RowMenu({ job }: { job: Job }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  return (
    <>
      <Button onClick={(e) => setAnchor(e.currentTarget)}>More for {job.name}</Button>
      <Menu open={anchor !== null} anchorEl={anchor} onClose={() => setAnchor(null)}>
        <MenuItem>Retry {job.name}</MenuItem>
      </Menu>
    </>
  );
}

/** Like a polling page: each reload gives new rows and new columns. */
function Jobs({ reload, onCancel }: { reload: number; onCancel: (id: string) => void }) {
  const rows: Job[] = [
    { id: "j-1", name: "Nightly", status: `running (${reload})` },
    { id: "j-2", name: "Weekly", status: "queued" },
  ];
  const columns: ColumnDef<Job>[] = [
    { key: "name", label: "Name", render: (j) => j.name },
    { key: "status", label: "Status", render: (j) => j.status },
    {
      key: "actions",
      label: "Actions",
      render: (j) => (
        <>
          <Button onClick={() => onCancel(j.id)}>Cancel {j.name}</Button>
          <RowMenu job={j} />
        </>
      ),
    },
  ];
  return <DataTable rows={rows} columns={columns} rowKey={(j) => j.id} />;
}

describe("DataTable across a reload", () => {
  it("keeps the keyboard focus on a row's button", () => {
    const cancel = vi.fn();
    const { rerender } = render(<Jobs reload={1} onCancel={cancel} />);
    const button = screen.getByRole("button", { name: "Cancel Nightly" });
    button.focus();
    expect(button).toHaveFocus();

    rerender(<Jobs reload={2} onCancel={cancel} />);
    expect(screen.getByText("running (2)")).toBeInTheDocument();
    const after = screen.getByRole("button", { name: "Cancel Nightly" });
    expect(after).toBe(button);
    expect(after).toHaveFocus();
  });

  it("acts on a click on the button it had before the reload, once", () => {
    const cancel = vi.fn();
    const { rerender } = render(<Jobs reload={1} onCancel={cancel} />);
    const button = screen.getByRole("button", { name: "Cancel Weekly" });
    rerender(<Jobs reload={2} onCancel={cancel} />);
    fireEvent.click(button);
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(cancel).toHaveBeenCalledWith("j-2");
  });

  it("keeps a row's open menu open", async () => {
    const { rerender } = render(<Jobs reload={1} onCancel={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "More for Nightly" }));
    expect(await screen.findByRole("menuitem", { name: "Retry Nightly" })).toBeInTheDocument();

    rerender(<Jobs reload={2} onCancel={vi.fn()} />);
    expect(screen.getByRole("menuitem", { name: "Retry Nightly" })).toBeInTheDocument();
  });
});
