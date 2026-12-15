/**
 * MessageBubble — renders a single chat message with markdown, avatar, and token badge.
 *
 * On a phone the avatars go and the reply takes the full width: beside two
 * 32 px avatars and a 75 % cap, a code block had a third of the screen.
 */
import { useRef } from "react";
import Avatar from "@mui/material/Avatar";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { useTheme } from "@mui/material/styles";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";
import PersonIcon from "@mui/icons-material/Person";
import ReplayIcon from "@mui/icons-material/Replay";
import TimelineOutlinedIcon from "@mui/icons-material/TimelineOutlined";
import AgentAvatar from "~/components/AgentAvatar";
import { cleanHtml, CopyableAnswer, CopyButton, markHtml, useMarkLabel } from "~/components/markdown/copy";
import Markdown, { markdownSx } from "~/components/markdown/Markdown";
import { useTranslation } from "react-i18next";

import type { ContextUse, TokenUsage, TurnStatus } from "~/api/chatTypes";
import type { MessagePicture } from "../messagePictures";
import ThinkingBlock from "./ThinkingBlock";
import ContextFigure from "./ContextFigure";
import TokenUsageBadge from "./TokenUsageBadge";

interface Props {
  role: "user" | "assistant" | "system";
  content: string;
  modelAlias?: string | null;
  usage?: TokenUsage | null;
  /** The reply's own size, shown when its request's usage is not known. */
  replyTokens?: number | null;
  responseMs?: number | null;
  streaming?: boolean;
  /** The reply's provenance receipt, which a copy of it names; none for a reply that has none. */
  receiptId?: string | null;
  traceId?: string | null;
  canDebug?: boolean;
  onDebugClick?: (traceId: string) => void;
  /** What a reasoning model thought before this reply, folded above it. */
  reasoning?: string | null;
  reasoningMs?: number | null;
  /** A refused or failed turn (see ChatMessage.status). */
  status?: TurnStatus;
  /** What the user was told about a refused message; shown in its place. */
  notice?: string | null;
  /** Files of the chat not sent with this reply's request, and why; shown under it. */
  notes?: string[];
  /** A reply the user stopped: it says so. */
  stopped?: boolean;
  /** Tries the reply again (the chat's last one, stopped). */
  onRetry?: () => void;
  /** Puts the text of a person's own message back in the message box, to be sent as a new one. */
  onUseAgain?: () => void;
  /** Pictures sent with this message, shown as thumbnails above its text. */
  pictures?: MessagePicture[];
  /** What the turn said about its context (the chat's latest reply only). */
  context?: ContextUse | null;
}

export default function MessageBubble({
  role,
  content,
  modelAlias,
  usage,
  replyTokens,
  responseMs,
  streaming = false,
  receiptId = null,
  traceId,
  canDebug = false,
  onDebugClick,
  reasoning = null,
  reasoningMs = null,
  status = "complete",
  notice = null,
  notes,
  stopped = false,
  onRetry,
  onUseAgain,
  pictures,
  context = null,
}: Props) {
  const theme = useTheme();
  const { t } = useTranslation();
  const markLabel = useMarkLabel();
  const answerRef = useRef<HTMLDivElement>(null);
  const isUser = role === "user";
  // A refused message has no text: its notice shows, as information, not as an error.
  const blocked = status === "blocked_input" || status === "blocked_output";
  const tinted = isUser && !blocked;

  return (
    <Box
      // Identifies whose turn this is.  Without it, "the reply contains X"
      // cannot be told apart from "the prompt contains X".
      data-message-role={role}
      sx={{
        display: "flex",
        flexDirection: isUser ? "row-reverse" : "row",
        alignItems: "flex-start",
        gap: 1,
        mb: 1.5,
        px: { xs: 0.5, sm: 1 },
      }}
    >
      {/* Avatar: a circle for the user, the agent's own face for replies */}
      {isUser ? (
        <Avatar
          sx={{
            display: { xs: "none", sm: "flex" },
            width: 32,
            height: 32,
            mt: 0.5,
            bgcolor: theme.palette.primary.main,
          }}
        >
          <PersonIcon sx={{ fontSize: 18 }} />
        </Avatar>
      ) : (
        <Box sx={{ display: { xs: "none", sm: "block" }, mt: 0.5 }}>
          <AgentAvatar size={32} />
        </Box>
      )}

      <Box
        sx={{
          maxWidth: { xs: isUser ? "85%" : "100%", sm: "75%" },
          minWidth: 60,
          px: { xs: 1.5, sm: 2 },
          py: 1.5,
          // Chat-style radius: flat on the side closest to the avatar
          borderRadius: isUser ? "12px 4px 12px 12px" : "4px 12px 12px 12px",
          bgcolor: tinted
            ? theme.palette.primary.main
            : theme.palette.mode === "dark"
              ? theme.palette.grey[900]
              : theme.palette.grey[100],
          border: tinted
            ? "none"
            : `1px ${blocked ? "dashed" : "solid"} ${blocked ? theme.palette.info.main : theme.palette.divider}`,
          color: tinted
            ? theme.palette.primary.contrastText
            : theme.palette.text.primary,
          position: "relative",
        }}
      >
        {/* Content */}
        <Box
          sx={{
            ...markdownSx(theme, { linkColor: isUser ? "inherit" : undefined }),
            fontSize: "0.925rem",
            lineHeight: 1.65,
            wordBreak: "break-word",
          }}
        >
          {reasoning && !isUser && <ThinkingBlock text={reasoning} ms={reasoningMs} />}
          {pictures && pictures.length > 0 && !blocked && (
            <Box data-testid="message-pictures" sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, mb: content ? 1 : 0 }}>
              {pictures.map((picture, i) => (
                <Box
                  key={i}
                  component="img"
                  src={picture.url}
                  alt={
                    picture.name
                      ? t("chat.picture_attached", { name: picture.name })
                      : t("chat.picture_attached_unnamed")
                  }
                  sx={{
                    maxWidth: 160,
                    maxHeight: 160,
                    borderRadius: 1,
                    objectFit: "cover",
                    display: "block",
                    bgcolor: "background.paper",
                  }}
                />
              ))}
            </Box>
          )}
          {blocked ? (
            <Box data-message-status={status} sx={{ display: "flex", gap: 1, alignItems: "flex-start" }}>
              <InfoOutlinedIcon sx={{ fontSize: 18, mt: 0.25, color: "info.main" }} />
              <Box>
                <Typography variant="caption" sx={{ fontWeight: 600, display: "block", color: "info.main" }}>
                  {status === "blocked_input"
                    ? t("blocked_prompt", { ns: "chat", defaultValue: "Not sent" })
                    : t("blocked_answer", { ns: "chat", defaultValue: "Answer withheld" })}
                </Typography>
                <Typography variant="body2">
                  {notice ||
                    t("blocked_default", {
                      ns: "chat",
                      defaultValue: "This was stopped by your organisation's policy.",
                    })}
                </Typography>
              </Box>
            </Box>
          ) : isUser ? (
            <Markdown streaming={streaming}>{content}</Markdown>
          ) : (
            <Box ref={answerRef} sx={{ display: "contents" }}>
              <CopyableAnswer receiptId={receiptId}>
                <Markdown streaming={streaming}>{content}</Markdown>
              </CopyableAnswer>
            </Box>
          )}
          {/* A question whose request failed before its reply was kept (the API's whole answers). */}
          {isUser && status === "failed" && (
            <Typography
              variant="caption"
              data-message-status="failed"
              sx={{ display: "block", mt: 0.5, opacity: 0.8 }}
            >
              {t("turn_failed", { ns: "chat", defaultValue: "The reply failed." })}
            </Typography>
          )}

          {/* Blinking cursor for streaming */}
          {streaming && (
            <Box
              component="span"
              sx={{
                display: "inline-block",
                width: 8,
                height: 16,
                bgcolor: "text.primary",
                ml: 0.25,
                animation: "blink 1s step-end infinite",
                "@keyframes blink": {
                  "50%": { opacity: 0 },
                },
              }}
            />
          )}
        </Box>

        {/* What was left out of the request: a picture the model cannot see */}
        {notes && notes.length > 0 && (
          <Box data-testid="reply-notes" sx={{ mt: 1, display: "flex", flexDirection: "column", gap: 0.25 }}>
            {notes.map((note, i) => (
              <Box key={i} sx={{ display: "flex", gap: 0.5, alignItems: "flex-start" }}>
                <InfoOutlinedIcon sx={{ fontSize: 14, mt: "2px", color: "info.main" }} />
                <Typography variant="caption" color="text.secondary">
                  {note}
                </Typography>
              </Box>
            ))}
          </Box>
        )}

        {/* Footer: info tooltip + response time + token usage */}
        {/* While the reply streams, its steps can be watched live (chat.debug:read). */}
        {!isUser && streaming && canDebug && traceId && onDebugClick && (
          <Box sx={{ display: "flex", justifyContent: "flex-end", mt: 0.5 }}>
            <Tooltip title={t("observability.live.open")} arrow placement="top">
              <IconButton
                size="small"
                aria-label={t("observability.live.open")}
                onClick={() => onDebugClick(traceId)}
                sx={{ opacity: 0.6, p: 0.25, "&:hover": { opacity: 1 } }}
              >
                <TimelineOutlinedIcon sx={{ fontSize: 14 }} />
              </IconButton>
            </Tooltip>
          </Box>
        )}
        {!isUser && !streaming && !blocked && (
          <Box
            sx={{
              display: "flex",
              justifyContent: "flex-end",
              gap: 0.5,
              mt: 0.5,
              alignItems: "center",
            }}
          >
            {stopped && (
              <Typography
                variant="caption"
                data-testid="reply-stopped"
                sx={{ fontSize: "0.7rem", opacity: 0.7, mr: "auto" }}
              >
                {t("turn_stopped", { ns: "chat", defaultValue: "Stopped" })}
              </Typography>
            )}
            {content && (
              <CopyButton
                label={t("copy", { ns: "chat", defaultValue: "Copy" })}
                content={() =>
                  answerRef.current
                    ? { text: content, html: markHtml(cleanHtml(answerRef.current), receiptId, markLabel) }
                    : null
                }
              />
            )}
            {onRetry && (
              <Tooltip title={t("retry", { ns: "chat", defaultValue: "Retry" })} arrow placement="top">
                <IconButton size="small" onClick={onRetry} sx={{ opacity: 0.6, p: 0.25, "&:hover": { opacity: 1 } }}>
                  <ReplayIcon sx={{ fontSize: 14 }} />
                </IconButton>
              </Tooltip>
            )}
            {responseMs != null && (
              <Typography
                variant="caption"
                sx={{ fontSize: "0.7rem", opacity: 0.6 }}
              >
                {responseMs >= 1000
                  ? `${(responseMs / 1000).toFixed(1)}s`
                  : `${responseMs}ms`}
              </Typography>
            )}
            {context && <ContextFigure context={context} />}
            {usage ? (
              <TokenUsageBadge usage={usage} />
            ) : (
              replyTokens != null && <TokenUsageBadge replyTokens={replyTokens} />
            )}
            {/* Info icon with model details */}
            <Tooltip
              title={
                modelAlias ||
                t("unknown_model", {
                  ns: "chat",
                  defaultValue: "Unknown model",
                })
              }
              arrow
              placement="top"
            >
              <IconButton
                size="small"
                sx={{ opacity: 0.4, p: 0.25, "&:hover": { opacity: 0.8 } }}
                onClick={
                  canDebug && traceId && onDebugClick
                    ? () => onDebugClick(traceId)
                    : undefined
                }
              >
                <InfoOutlinedIcon sx={{ fontSize: 14 }} />
              </IconButton>
            </Tooltip>
          </Box>
        )}
      </Box>

      {isUser && !blocked && content && onUseAgain && (
        <Tooltip title={t("use_again", { ns: "chat", defaultValue: "Use again" })} arrow placement="top">
          <IconButton
            size="small"
            aria-label={t("use_again", { ns: "chat", defaultValue: "Use again" })}
            onClick={onUseAgain}
            sx={{ alignSelf: "flex-end", opacity: 0.6, p: 0.5, "&:hover, &:focus-visible": { opacity: 1 } }}
          >
            <EditOutlinedIcon sx={{ fontSize: 16 }} />
          </IconButton>
        </Tooltip>
      )}
    </Box>
  );
}
