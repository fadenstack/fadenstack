/**
 * A table's search box speaks the reader's language when the page passes no placeholder of its own
 * (DataTable.tsx, `common.search_placeholder`). It said "Search…" in every language: eight tables pass
 * none, among them the governance tables, the agent's panels and My tool rules.
 */
import { render, screen } from "@testing-library/react";
import i18n from "i18next";
import { afterEach, describe, expect, it } from "vitest";

import de from "../../../backend/i18n/de/common.json";
import es from "../../../backend/i18n/es/common.json";
import fr from "../../../backend/i18n/fr/common.json";
import zh from "../../../backend/i18n/zh/common.json";

import { DataTable, type ColumnDef } from "./DataTable";

interface Rule {
  id: string;
  pattern: string;
}

const columns: ColumnDef<Rule>[] = [
  { key: "pattern", label: "Tool", searchValue: (r) => r.pattern, render: (r) => r.pattern },
];
const rows: Rule[] = [{ id: "r-1", pattern: "web_search" }];

afterEach(async () => {
  await i18n.changeLanguage("en");
});

describe("DataTable's search box", () => {
  it("says Search… in English when the page gives no placeholder", () => {
    render(<DataTable rows={rows} columns={columns} rowKey={(r) => r.id} />);
    expect(screen.getByPlaceholderText("Search…")).toBeInTheDocument();
  });

  it("says it in the reader's language", async () => {
    const expected: Array<[string, object, string]> = [
      ["de", de, "Suchen…"],
      ["es", es, "Buscar…"],
      ["fr", fr, "Rechercher…"],
      ["zh", zh, "搜索…"],
    ];
    for (const [lang, bundle, text] of expected) {
      i18n.addResourceBundle(lang, "common", bundle, true, true);
      await i18n.changeLanguage(lang);
      const { unmount } = render(<DataTable rows={rows} columns={columns} rowKey={(r) => r.id} />);
      expect(screen.getByPlaceholderText(text)).toBeInTheDocument();
      unmount();
    }
  });

  it("keeps the page's own placeholder", async () => {
    i18n.addResourceBundle("de", "common", de, true, true);
    await i18n.changeLanguage("de");
    render(
      <DataTable rows={rows} columns={columns} rowKey={(r) => r.id} searchPlaceholder="Nach Benutzern suchen..." />,
    );
    expect(screen.getByPlaceholderText("Nach Benutzern suchen...")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Suchen…")).toBeNull();
  });
});
