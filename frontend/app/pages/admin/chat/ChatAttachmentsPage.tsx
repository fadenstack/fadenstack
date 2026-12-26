import { useState, useCallback } from "react";
import { useTranslation } from "react-i18next";
import { chatAdmin, type ChatAttachment, type ChatStats } from "~/api/chat";
import { StatGrid, StatTile } from "~/components/dashboard/kit";
import { DataTable, type ColumnDef } from "~/components/DataTable";
import { ConfirmDialog } from "~/components/ConfirmDialog";
import { LIST_REFRESH_MS, useAsyncData } from "~/lib/useAsyncData";

import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import DeleteIcon from "@mui/icons-material/Delete";

function formatBytes(bytes: number): string {
  if (bytes === 0) return "0 B";
  const k = 1024;
  const sizes = ["B", "KB", "MB", "GB"];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${(bytes / Math.pow(k, i)).toFixed(1)} ${sizes[i]}`;
}

export default function ChatAttachmentsPage() {
  const { t, i18n } = useTranslation();

  // The table and the summary cards are separate questions and answered by
  // separate queries -- the cards aggregate across every project and session,
  // the table lists one page of files. Gathered together the table waited for
  // the aggregate, which is the slower of the two and the less urgent.
  const {
    data: attachments,
    loading,
    error,
    refresh: reloadAttachments,
    setError,
  } = useAsyncData(() => chatAdmin.listAttachments(), [], {
    initialValue: [] as ChatAttachment[],
    refreshMs: LIST_REFRESH_MS,
  });

  // Starts as null, not as zeros. A card reading "0 projects" while the count
  // is still on its way is a wrong answer stated confidently; a dash is an
  // honest one.
  const statsLoad = useAsyncData(() => chatAdmin.stats(), [], {
    initialValue: null as ChatStats | null,
    refreshMs: LIST_REFRESH_MS,
  });
  const stats = statsLoad.data;

  const load = useCallback(async () => {
    await Promise.all([reloadAttachments(), statsLoad.refresh()]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const [deleteTarget, setDeleteTarget] = useState<ChatAttachment | null>(null);
  const [deleting, setDeleting] = useState(false);

  async function handleDelete() {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await chatAdmin.deleteAttachment(deleteTarget.id);
      setDeleteTarget(null);
      await load();
    } catch (err: unknown) {
      setError(
        err instanceof Error ? err.message : t("common.error_unexpected"),
      );
    } finally {
      setDeleting(false);
    }
  }

  const statusColor = (s: string) => {
    if (s === "completed") return "success";
    if (s === "failed") return "error";
    if (s === "skipped") return "default";
    return "warning";
  };

  const extractionStatusLabel = (status: string) =>
    t(`chat_admin.extraction_${status}`, { defaultValue: status });

  const scopeLabel = (scope: string) =>
    t(`chat_admin.scope_${scope}`, { defaultValue: scope });

  const columns: ColumnDef<ChatAttachment>[] = [
    {
      key: "id",
      label: t("chat_admin.col_attachment"),
      searchValue: (r) => r.id,
      render: (r) => (
        <Tooltip title={t("chat_admin.attachment_id_hint", { id: r.id })}>
          <span>{r.id.slice(0, 8)}</span>
        </Tooltip>
      ),
    },
    {
      key: "user_id",
      label: t("chat_admin.col_user"),
      sortable: true,
      sortValue: (r) => r.user_id,
      searchValue: (r) => r.user_id,
      render: (r) => r.user_id,
    },
    {
      key: "size",
      label: t("chat_admin.col_size"),
      sortable: true,
      sortValue: (r) => r.size_bytes,
      align: "right",
      render: (r) => formatBytes(r.size_bytes),
    },
    {
      key: "content_type",
      label: t("chat_admin.col_type"),
      searchValue: (r) => r.content_type,
      render: (r) => r.content_type,
    },
    {
      key: "extraction_status",
      label: t("chat_admin.col_extraction"),
      sortable: true,
      sortValue: (r) => r.extraction_status,
      render: (r) => (
        <Chip
          label={extractionStatusLabel(r.extraction_status)}
          color={
            statusColor(r.extraction_status) as
              | "success"
              | "error"
              | "default"
              | "warning"
          }
          size="small"
          variant="outlined"
        />
      ),
    },
    {
      key: "scope",
      label: t("chat_admin.col_scope"),
      render: (r) => scopeLabel(r.scope),
    },
    {
      key: "created_at",
      label: t("chat_admin.col_created"),
      sortable: true,
      sortValue: (r) => r.created_at,
      render: (r) => new Date(r.created_at).toLocaleString(),
    },
    {
      key: "actions",
      label: "",
      align: "right",
      render: (r) => (
        <Tooltip title={t("common.delete")}>
          <IconButton size="small" onClick={() => setDeleteTarget(r)}>
            <DeleteIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      ),
    },
  ];

  // The dashboard's tiles: two to a row on a phone, where four cards in a
  // row ran off the screen.
  const num = new Intl.NumberFormat(i18n.language);
  const statCards = [
    { label: t("chat_admin.stat_projects"), value: stats ? num.format(stats.total_projects) : null },
    { label: t("chat_admin.stat_sessions"), value: stats ? num.format(stats.total_sessions) : null },
    { label: t("chat_admin.stat_attachments"), value: stats ? num.format(stats.total_attachments) : null },
    { label: t("chat_admin.stat_storage"), value: stats ? formatBytes(stats.total_attachment_bytes) : null },
  ];

  return (
    <>
      <Box sx={{ mb: 3 }}>
        <StatGrid>
          {statCards.map((card) => (
            <StatTile key={card.label} label={card.label} value={card.value} loading={statsLoad.loading} />
          ))}
        </StatGrid>
      </Box>

      <DataTable
        columns={columns}
        rows={attachments}
        rowKey={(r) => r.id}
        loading={loading}
        error={error}
        onRefresh={load}
        searchPlaceholder={t("chat_admin.search_attachments")}
        pagination
      />

      <ConfirmDialog
        open={!!deleteTarget}
        title={t("chat_admin.delete_attachment_title")}
        message={t("chat_admin.delete_attachment_message", {
          name: deleteTarget?.id.slice(0, 8),
        })}
        confirmLabel={t("common.delete")}
        confirmColor="error"
        loading={deleting}
        onConfirm={handleDelete}
        onClose={() => setDeleteTarget(null)}
      />
    </>
  );
}
