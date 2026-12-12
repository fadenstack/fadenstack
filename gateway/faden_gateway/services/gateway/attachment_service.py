"""Service layer for chat file attachment upload, extraction and management."""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Any

from faden_gateway.db.dao.session_dao import SessionDAO
from faden_gateway.db.models.gateway import AttachmentScope, ExtractionStatus
from faden_gateway.services.gateway import extraction
from faden_gateway.services.gateway.docling_client import ChatDoclingClient
from faden_gateway.services.gateway.document_process import (
    DocumentBusyError,
    DocumentRefusedError,
    DocumentUnreadableError,
    Limits,
    check_document,
    read_document,
)
from faden_gateway.services.gateway.file_store import FileStore
from faden_gateway.settings import settings

logger = logging.getLogger(__name__)

# Extensions that can be read as plain UTF-8 text, without any extractor.
_PLAINTEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".html"}

# Extensions treated as images (no text extraction).
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

_MB = 1024 * 1024

#: What reading one attached document may take: its size unpacked, and the time. Waiting and reading
#: together stay below the five minutes after which the console's way to the gateway gives up.
DOCUMENT_LIMITS = Limits(unpacked_mb=200, part_mb=150, seconds=120, wait_seconds=120)


class AttachmentError(Exception):
    """Application-level error for attachment operations."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _refusal(exc: DocumentRefusedError) -> AttachmentError:
    return AttachmentError(str(exc), status_code=503 if isinstance(exc, DocumentBusyError) else 413)


class ChatAttachmentService:
    """Handles upload, text extraction, storage and cleanup of chat attachments."""

    def __init__(
        self,
        *,
        dao: SessionDAO,
        file_store: FileStore,
        docling_client: ChatDoclingClient | None = None,
    ) -> None:
        self.dao = dao
        self.file_store = file_store
        self.docling = docling_client

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------

    async def upload(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        content_type: str,
        tenant_id: str,
        user_id: str,
        session_id: uuid.UUID | None = None,
        project_id: uuid.UUID | None = None,
        scope: AttachmentScope = AttachmentScope.SESSION,
    ) -> dict[str, Any]:
        """Validate, store, extract and persist a chat attachment.

        Returns ``{attachment, extracted_text_length, token_estimate}``.
        """
        ext = os.path.splitext(filename)[1].lower()
        allowed = {
            e.strip()
            for e in settings.chat_upload_allowed_extensions.split(",")
            if e.strip()
        }
        if ext not in allowed:
            raise AttachmentError(
                f"File type '{ext}' is not allowed. Allowed: {', '.join(sorted(allowed))}",
            )

        size_bytes = len(file_bytes)
        max_bytes = settings.chat_upload_max_file_mb * _MB
        if size_bytes > max_bytes:
            raise AttachmentError(
                f"File exceeds maximum size of {settings.chat_upload_max_file_mb} MB.",
                status_code=413,
            )

        # Check per-session attachment count limit
        if session_id is not None:
            existing = await self.dao.list_attachments_for_session(
                session_id=session_id,
            )
            if len(existing) >= settings.chat_max_attachments_per_session:
                raise AttachmentError(
                    f"Maximum of {settings.chat_max_attachments_per_session} "
                    "attachments per session reached.",
                )

        # Check total storage limit for tenant+user
        stats = await self.dao.attachment_stats(
            tenant_id=tenant_id, user_id=user_id,
        )
        total_mb = (stats["total_bytes"] + size_bytes) / _MB
        if total_mb > settings.chat_max_total_attachment_mb:
            raise AttachmentError(
                f"Total attachment storage would exceed {settings.chat_max_total_attachment_mb} MB.",
                status_code=413,
            )

        # Refuse what nothing here can read before storing anything.
        self._check_readable(ext)

        # Extract text. Before the file is stored: one that goes past the limits is refused and not kept.
        extracted_text: str | None = None
        extraction_status = ExtractionStatus.PENDING
        page_count: int | None = None
        truncated = False

        if ext in _IMAGE_EXTENSIONS:
            extraction_status = ExtractionStatus.SKIPPED
        elif ext in _PLAINTEXT_EXTENSIONS:
            try:
                extracted_text = file_bytes.decode("utf-8")
                extraction_status = ExtractionStatus.COMPLETED
            except UnicodeDecodeError:
                extraction_status = ExtractionStatus.FAILED
        else:
            result = await self._extract(file_bytes, filename, ext)
            if result is None:
                extraction_status = ExtractionStatus.FAILED
            else:
                extracted_text = result.get("content", "")
                metadata = result.get("metadata", {})
                page_count = metadata.get("page_count")
                if page_count and page_count > settings.chat_attachment_max_pages:
                    truncated = True
                    extracted_text += (
                        f"\n\n[Note: Only the first {settings.chat_attachment_max_pages} "
                        f"of {page_count} pages were processed. For full-document "
                        "search, upload to a Knowledge Base.]"
                    )
                extraction_status = ExtractionStatus.COMPLETED

        # Store file
        scope_id = str(session_id or project_id or "unscoped")
        file_id = uuid.uuid4().hex
        # No file name in the path: the name is sealed in the database, and the folder is readable to whoever
        # holds the server. Files stored before keep their path.
        storage_key = f"{tenant_id}/{scope_id}/{file_id}"
        await self.file_store.put_bytes(storage_key, file_bytes)

        attachment = await self.dao.create_attachment(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            project_id=project_id,
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            storage_key=storage_key,
            extracted_text=extracted_text,
            extraction_status=extraction_status,
            scope=scope,
            page_count=page_count,
            truncated=truncated,
        )

        text_len = len(extracted_text) if extracted_text else 0
        token_est = max(1, text_len // 4) if text_len else 0

        return {
            "attachment": attachment,
            "extracted_text_length": text_len,
            "token_estimate": token_est,
        }

    def _check_readable(self, ext: str) -> None:
        """Refuse a file type that neither Docling nor the local extractor reads."""
        readable = (
            ext in _IMAGE_EXTENSIONS
            or ext in _PLAINTEXT_EXTENSIONS
            or ext in extraction.SUPPORTED_EXTENSIONS
            or self.docling is not None
        )
        if not readable:
            raise AttachmentError(
                f"Cannot extract text from '{ext}' files. "
                "The document conversion service (Docling) is not configured.",
            )

    async def _extract(
        self,
        file_bytes: bytes,
        filename: str,
        ext: str,
    ) -> dict[str, Any] | None:
        """The text of a document, from Docling or else the local extractor.

        Docling when it is configured and answers; the local extractor when
        Docling is not configured, fails or cannot be reached. ``None`` when
        neither produced any text -- a scanned PDF without Docling's OCR, a
        broken file -- so the attachment is marked failed instead of being
        stored as an empty document. A file that goes past the limits for
        reading one document is refused, with or without Docling.
        """
        max_pages = settings.chat_attachment_max_pages
        if self.docling is not None:
            try:
                await check_document(file_bytes, filename, DOCUMENT_LIMITS)
            except DocumentRefusedError as exc:
                raise _refusal(exc) from exc
            except DocumentUnreadableError as exc:
                logger.info("%s is not a file Docling is given: %s", filename, exc)
                return None
            try:
                return await self.docling.convert(
                    file_bytes,
                    filename,
                    max_pages=max_pages,
                )
            except Exception:
                logger.warning(
                    "Docling extraction failed for %s; trying the local extractor",
                    filename,
                    exc_info=True,
                )
        if ext not in extraction.SUPPORTED_EXTENSIONS:
            return None
        try:
            local = await read_document(
                Path(extraction.__file__),
                file_bytes,
                filename,
                DOCUMENT_LIMITS,
                max_pages=max_pages,
            )
        except DocumentRefusedError as exc:
            raise _refusal(exc) from exc
        except DocumentUnreadableError as exc:
            logger.warning("Local extraction failed for %s: %s", filename, exc)
            return None
        if not local["content"].strip():
            logger.info("The local extractor found no text in %s", filename)
            return None
        return local

    # ------------------------------------------------------------------
    # Read / List / Delete
    # ------------------------------------------------------------------

    async def get_attachment(
        self,
        *,
        attachment_id: uuid.UUID,
        tenant_id: str,
        user_id: str,
    ) -> Any | None:
        return await self.dao.get_attachment(
            attachment_id=attachment_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )

    async def list_for_session(self, *, session_id: uuid.UUID) -> list[Any]:
        return await self.dao.list_attachments_for_session(session_id=session_id)

    async def list_for_project(self, *, project_id: uuid.UUID) -> list[Any]:
        return await self.dao.list_attachments_for_project(project_id=project_id)

    async def delete_attachment(
        self,
        *,
        attachment_id: uuid.UUID,
        tenant_id: str,
        user_id: str,
    ) -> bool:
        att = await self.dao.get_attachment(
            attachment_id=attachment_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )
        if not att:
            return False
        await self.file_store.delete(att.storage_key)
        return await self.dao.delete_attachment(attachment_id=attachment_id)

    async def get_file_bytes(self, storage_key: str) -> bytes:
        return await self.file_store.get_bytes(storage_key)

    async def cleanup_session_attachments(
        self,
        *,
        session_id: uuid.UUID,
    ) -> int:
        """Delete all files and DB records for a session's attachments."""
        attachments = await self.dao.list_attachments_for_session(
            session_id=session_id,
        )
        for att in attachments:
            try:
                await self.file_store.delete(att.storage_key)
            except Exception:
                logger.warning(
                    "Failed to delete file %s for attachment %s",
                    att.storage_key, att.id,
                )
        return await self.dao.delete_attachments_for_session(
            session_id=session_id,
        )

    async def stats(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
    ) -> dict[str, int]:
        return await self.dao.attachment_stats(
            tenant_id=tenant_id, user_id=user_id,
        )
