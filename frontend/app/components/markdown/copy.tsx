/**
 * Copying out of an answer: the answer, a code block, a table.
 *
 * An answer and a table go to the clipboard twice: as text (the answer's Markdown as it is stored, the table
 * tab-separated for a spreadsheet) and as HTML for mail and documents. The HTML carries the mark that shows it as
 * AI-generated (EU AI Act Art. 50(2)): one element with `data-ai-generated`, the id of the answer's receipt, and a
 * `title`. The content check finds the receipt by that id. An answer without a receipt (marking off, stopped, from
 * before receipts, not signed) is marked without an id: `data-ai-generated="true"`. Code is exempt and goes as text.
 *
 * The HTML is written from the rendered answer, tag by tag, from a fixed list, its text escaped (ASVS 5.0 V1.2.1): no
 * class, script or picture of the page goes with it, and a link only to http, https or mailto.
 *
 * The SDKs' chat panels copy the same way. All of it is in this file, so a shared package can take its place.
 */
import {
  createContext,
  isValidElement,
  useContext,
  useEffect,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactNode,
} from "react";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import CheckIcon from "@mui/icons-material/Check";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { useTranslation } from "react-i18next";

// ── What is copied ───────────────────────────────────────────────────

/** Set on parts of a rendered answer that are the page's, not the answer's (the bar over a code block). */
const NOT_COPIED = "data-not-copied";

const KEPT_TAGS = new Set([
  "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "pre", "code", "strong", "em", "del", "sup",
  "table", "thead", "tbody", "tr", "th", "td",
]);
const ALIGNMENTS = new Set(["left", "center", "right"]);
/** How the provenance service writes a receipt's id. */
const RECEIPT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
}

/** A link's address when another program may have it: http, https or mailto, written out in full. */
function linkAddress(href: string | null): string | null {
  try {
    return href && /^(https?|mailto):$/.test(new URL(href).protocol) ? href : null;
  } catch {
    return null;
  }
}

function cleanNode(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return escapeHtml(node.textContent ?? "");
  if (!(node instanceof HTMLElement)) return "";
  const tag = node.tagName.toLowerCase();
  if (tag === "button" || node.hasAttribute(NOT_COPIED)) return "";
  if (tag === "br" || tag === "hr") return `<${tag}>`;
  if (tag === "img") return escapeHtml(node.getAttribute("alt") ? `[${node.getAttribute("alt")}]` : "");
  if (tag === "input") return (node as HTMLInputElement).checked ? "☑ " : "☐ ";
  const inner = cleanHtml(node);
  if (tag === "a") {
    const address = node.hasAttribute("data-remote-image") ? null : linkAddress(node.getAttribute("href"));
    return address ? `<a href="${escapeHtml(address)}">${inner}</a>` : inner;
  }
  if (!KEPT_TAGS.has(tag)) return inner;
  let attribute = "";
  if (tag === "th" || tag === "td") {
    const align = node.style.textAlign;
    if (ALIGNMENTS.has(align)) attribute = ` style="text-align:${align}"`;
  }
  if (tag === "ol") {
    const start = (node as HTMLOListElement).start;
    if (Number.isInteger(start) && start !== 1) attribute = ` start="${start}"`;
  }
  return `<${tag}${attribute}>${inner}</${tag}>`;
}

/** What *root* holds as HTML for another program: the tags an answer is made of, text escaped, nothing of the page's. */
export function cleanHtml(root: Node): string {
  return [...root.childNodes].map(cleanNode).join("");
}

/**
 * *html* in one element that marks it as AI-generated, with the receipt's id where there is one. One paragraph is
 * marked inside it: editors keep a `span` in a paragraph, and take a `div` around it away.
 */
export function markHtml(html: string, receiptId: string | null | undefined, label: string): string {
  const id = receiptId && RECEIPT_ID.test(receiptId) ? receiptId : null;
  const mark = `data-ai-generated="${id ?? "true"}" title="${escapeHtml(id ? `${label} ${id}` : label)}"`;
  const paragraph = /^\s*<p>([\s\S]*)<\/p>\s*$/.exec(html)?.[1];
  if (paragraph !== undefined && !paragraph.includes("</p>")) return `<p><span ${mark}>${paragraph}</span></p>`;
  return `<div ${mark}>${html}</div>`;
}

/** A table as tab-separated text, its header first: pasted into a spreadsheet, each cell lands in its own. */
export function tableText(table: HTMLTableElement): string {
  return [...table.rows]
    .map((row) => [...row.cells].map((cell) => (cell.textContent ?? "").replace(/[\t\r\n]+/g, " ").trim()).join("\t"))
    .join("\n");
}

// ── The clipboard ────────────────────────────────────────────────────

export interface CopyContent {
  text: string;
  html?: string;
}

/** `text`: the browser took the text but not the HTML, so nothing with formatting (or the mark) was copied. */
export type CopyResult = "copied" | "text" | "failed";

/** The browser's older way, which a page on plain HTTP has too: what its copy event hands over. */
function copyByEvent({ text, html }: CopyContent): boolean {
  let taken = false;
  const onCopy = (event: ClipboardEvent) => {
    if (!event.clipboardData) return;
    event.clipboardData.setData("text/plain", text);
    if (html !== undefined) event.clipboardData.setData("text/html", html);
    event.preventDefault();
    event.stopImmediatePropagation();
    taken = true;
  };
  // Some browsers copy only with something selected: a moment's selection, and the person's own back after it.
  const selection = document.getSelection();
  const before = selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null;
  const holder = document.createElement("span");
  holder.textContent = " ";
  holder.style.cssText = "position:fixed;top:0;white-space:pre;user-select:text";
  document.body.appendChild(holder);
  document.addEventListener("copy", onCopy, true);
  try {
    selection?.selectAllChildren(holder);
    return document.execCommand("copy") && taken;
  } catch {
    return false;
  } finally {
    document.removeEventListener("copy", onCopy, true);
    holder.remove();
    selection?.removeAllRanges();
    if (before) selection?.addRange(before);
  }
}

/** Puts *content* on the clipboard, and says what the browser took. */
export async function writeClipboard(content: CopyContent): Promise<CopyResult> {
  const { text, html } = content;
  // Not there on a page that came over plain HTTP.
  const clipboard = navigator.clipboard as Clipboard | undefined;
  try {
    if (html === undefined && clipboard) {
      await clipboard.writeText(text);
      return "copied";
    }
    if (html !== undefined && clipboard && typeof clipboard.write === "function" && typeof ClipboardItem !== "undefined") {
      await clipboard.write([
        new ClipboardItem({
          "text/plain": new Blob([text], { type: "text/plain" }),
          "text/html": new Blob([html], { type: "text/html" }),
        }),
      ]);
      return "copied";
    }
  } catch {
    // Refused: the older way may still work.
  }
  if (copyByEvent(content)) return "copied";
  if (html === undefined || !clipboard) return "failed";
  try {
    await clipboard.writeText(text);
    return "text";
  } catch {
    return "failed";
  }
}

// ── The buttons ──────────────────────────────────────────────────────

const COPIED_MS = 2000;
/** Longer: what did not work has to be read. */
const PROBLEM_MS = 8000;

/** Copies what *content* gives when it is pressed, and says beside it how that went. */
export function CopyButton({ label, content }: { label: string; content: () => CopyContent | null }) {
  const { t } = useTranslation();
  const [result, setResult] = useState<CopyResult | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);

  const copy = async () => {
    const what = content();
    const now = what ? await writeClipboard(what) : "failed";
    clearTimeout(timer.current);
    setResult(now);
    timer.current = setTimeout(() => setResult(null), now === "copied" ? COPIED_MS : PROBLEM_MS);
  };

  return (
    <Box component="span" {...{ [NOT_COPIED]: "" }} sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}>
      <Typography
        component="span"
        variant="caption"
        role="status"
        color={result === null || result === "copied" ? "text.secondary" : "error"}
        sx={{ fontSize: "0.7rem" }}
      >
        {result === "copied" && t("copied", { ns: "chat", defaultValue: "Copied" })}
        {result === "text" &&
          t("copied_text_only", { ns: "chat", defaultValue: "Copied as plain text only, without formatting" })}
        {result === "failed" && t("copy_failed", { ns: "chat", defaultValue: "Not copied: the browser refused" })}
      </Typography>
      <Tooltip title={label} arrow placement="top">
        <IconButton
          size="small"
          aria-label={label}
          onClick={() => void copy()}
          sx={{ opacity: 0.6, p: 0.25, "&:hover, &:focus-visible": { opacity: 1 } }}
        >
          {result === "copied" ? <CheckIcon sx={{ fontSize: 14 }} /> : <ContentCopyIcon sx={{ fontSize: 14 }} />}
        </IconButton>
      </Tooltip>
    </Box>
  );
}

/**
 * Around an answer: its receipt's id, or null without one. Its code blocks and tables then have a copy button.
 * Outside an answer (undefined) they have none: a person's own text needs no mark.
 */
const AnswerReceipt = createContext<string | null | undefined>(undefined);

export function CopyableAnswer({ receiptId, children }: { receiptId: string | null; children: ReactNode }) {
  return <AnswerReceipt.Provider value={receiptId}>{children}</AnswerReceipt.Provider>;
}

/** The words of the mark's title, the SDKs' in each language: their readers look for them. */
export function useMarkLabel(): string {
  const { t } = useTranslation();
  return t("ai_generated", { ns: "chat", defaultValue: "AI-generated" });
}

/** The language a code block names (```` ```python ````), as react-markdown leaves it on the `code` element. */
function languageOf(children: ReactNode): string {
  const className = isValidElement<{ className?: unknown }>(children) ? children.props.className : null;
  return (typeof className === "string" && /(?:^|\s)language-(\S+)/.exec(className)?.[1]) || "";
}

/** A code block: in an answer with its language and a copy button above it. */
export function CodeBlock({ node: _node, children, ...rest }: ComponentPropsWithoutRef<"pre"> & { node?: unknown }) {
  const { t } = useTranslation();
  const inAnswer = useContext(AnswerReceipt) !== undefined;
  const block = useRef<HTMLPreElement>(null);
  if (!inAnswer) return <pre {...rest}>{children}</pre>;
  return (
    <Box>
      <Box
        dir="ltr"
        {...{ [NOT_COPIED]: "" }}
        sx={{ display: "flex", alignItems: "center", justifyContent: "space-between", mt: 1, mb: -0.75, px: 0.5 }}
      >
        <Typography component="span" variant="caption" color="text.secondary">
          {languageOf(children)}
        </Typography>
        <CopyButton
          label={t("copy_code", { ns: "chat", defaultValue: "Copy code" })}
          // Without the last line's end: pasted into a terminal, the last command waits for the person.
          content={() => (block.current ? { text: (block.current.textContent ?? "").replace(/\n$/, "") } : null)}
        />
      </Box>
      <pre ref={block} {...rest}>
        {children}
      </pre>
    </Box>
  );
}

/** A table: in an answer with a copy button under it. */
export function TableBlock({ node: _node, children, ...rest }: ComponentPropsWithoutRef<"table"> & { node?: unknown }) {
  const { t } = useTranslation();
  const receiptId = useContext(AnswerReceipt);
  const label = useMarkLabel();
  const table = useRef<HTMLTableElement>(null);
  if (receiptId === undefined) return <table {...rest}>{children}</table>;
  return (
    <Box>
      <table ref={table} {...rest}>
        {children}
      </table>
      <Box {...{ [NOT_COPIED]: "" }} sx={{ display: "flex", justifyContent: "flex-end", mt: -0.75, mb: 1, px: 0.5 }}>
        <CopyButton
          label={t("copy_table", { ns: "chat", defaultValue: "Copy table" })}
          content={() =>
            table.current
              ? {
                  text: tableText(table.current),
                  html: markHtml(`<table>${cleanHtml(table.current)}</table>`, receiptId, label),
                }
              : null
          }
        />
      </Box>
    </Box>
  );
}
