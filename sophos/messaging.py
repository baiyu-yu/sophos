"""Unified message delivery service used by agents, commands, and fallbacks."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from sophos import observability, runtime_config
from sophos.adapter_router import AdapterRouter
from sophos.message_store import MessageStore
from sophos.platform import (
    AdapterSendRequest,
    Capability,
    CapabilityUnavailableError,
    SendMessageRequest,
    SentMessage,
)
from sophos.platform_store import PlatformStore

logger = logging.getLogger(__name__)

# 文本里出现换页符时拆成多条消息（多个气泡）；"\f" 不参与渲染。
TEXT_BUBBLE_SEPARATOR = "\f"

# 模型偶尔会把换页符写成两个字面字符（反斜杠 + f），这里一并识别为分隔符。
# 前后要求不是 ASCII 字母/数字，避免把 "C:\foo" 这类路径误拆。
_LITERAL_BUBBLE_SEPARATOR = re.compile(r"(?<![A-Za-z0-9])\\f(?![A-Za-z0-9])")


def split_text_bubbles(text: str) -> list[str]:
    """按 ``\\f`` 把文本拆成多条气泡；没有分隔符时原样返回单条。"""
    if not text:
        return []
    normalized = _LITERAL_BUBBLE_SEPARATOR.sub(TEXT_BUBBLE_SEPARATOR, text)
    if TEXT_BUBBLE_SEPARATOR not in normalized:
        return [normalized]
    parts = [part.strip() for part in normalized.split(TEXT_BUBBLE_SEPARATOR)]
    bubbles = [part for part in parts if part]
    return bubbles or [text]


_filter_cache: tuple[tuple[str, ...], list[re.Pattern[str]]] | None = None


def _filter_patterns() -> list[re.Pattern[str]]:
    """编译并缓存「响应过滤正则」。"""
    global _filter_cache
    raw = runtime_config.get("response_filter_regexes") or []
    key = tuple(str(item) for item in raw)
    if _filter_cache is not None and _filter_cache[0] == key:
        return _filter_cache[1]
    compiled: list[re.Pattern[str]] = []
    for pattern in key:
        try:
            compiled.append(re.compile(pattern))
        except re.error:
            logger.warning("忽略无效的响应过滤正则: %r", pattern)
    _filter_cache = (key, compiled)
    return compiled


def invalidate_filter_cache() -> None:
    """配置变更后清空正则缓存（测试与热更新用）。"""
    global _filter_cache
    _filter_cache = None


def filter_text_bubbles(bubbles: list[str]) -> tuple[list[str], list[str]]:
    """丢弃命中响应过滤正则的气泡；返回 (保留, 命中说明)。"""
    patterns = _filter_patterns()
    if not patterns:
        return bubbles, []
    kept: list[str] = []
    blocked: list[str] = []
    for bubble in bubbles:
        hit = next((pattern.pattern for pattern in patterns if pattern.search(bubble)), None)
        if hit is None:
            kept.append(bubble)
        else:
            blocked.append(f"{hit} -> {bubble[:40]}")
    return kept, blocked


if TYPE_CHECKING:
    from sophos.file_store import FileStore


class MessageService:
    def __init__(
        self,
        store: MessageStore,
        platform_store: PlatformStore,
        router: AdapterRouter,
        file_store: FileStore | None = None,
    ):
        self.store = store
        self.platform_store = platform_store
        self.router = router
        self.file_store = file_store

    async def send_message(self, request: SendMessageRequest) -> SentMessage:
        conversation = await self.platform_store.get_conversation(request.conversation_id)
        if conversation is None:
            raise ValueError(f"unknown conversation_id: {request.conversation_id}")
        adapter = self.router.for_account(conversation.account_id, Capability.MESSAGE_SEND)

        # 0 / 负数来自模型「不回复」的占位值，等价于不指定回复目标。
        reply_to_message_id = request.reply_to_message_id
        if reply_to_message_id is not None and int(reply_to_message_id) <= 0:
            reply_to_message_id = None

        parts = split_text_bubbles(request.text)
        blocked: list[str] = []
        if parts:
            parts, blocked = filter_text_bubbles(parts)
            if blocked:
                logger.info(
                    "响应命中过滤正则，丢弃 %d 条气泡 conversation=%s：%s",
                    len(blocked),
                    conversation.conversation_id,
                    blocked,
                )
        if not parts:
            if not request.inline_media and not request.attachment_ids:
                if blocked:
                    logger.info("响应全部被过滤，未发送 conversation=%s", conversation.conversation_id)
                    return SentMessage(
                        message_id=0,
                        conversation_id=conversation.conversation_id,
                        external_message_id="",
                    )
                raise ValueError("message content cannot be empty")
            parts = [""]

        metadata: dict[str, Any] = dict(request.metadata)
        cached_image_infos: list[dict[str, Any]] = []
        file_uploads: list[tuple[Any, str]] = []
        extra_segments: list[tuple[dict[str, Any], dict[str, Any]]] = []
        filenames_map = metadata.get("filenames") if isinstance(metadata.get("filenames"), dict) else {}
        if request.attachment_ids:
            self._require_optional_capability(adapter, Capability.MESSAGE_ATTACHMENT)
            if self.file_store is None:
                raise RuntimeError("MessageService requires file_store to send attachments")
            is_sticker = bool(metadata.get("is_sticker"))
            for raw_file_id in request.attachment_ids:
                file_id = int(raw_file_id)
                stored = await self.file_store.get(file_id)
                if stored is None:
                    raise ValueError(f"unknown file_id: {file_id}")
                if stored.kind == "image":
                    self._require_optional_capability(adapter, Capability.MESSAGE_IMAGE)
                    seg_data: dict[str, Any] = {"file_id": stored.id}
                    if is_sticker:
                        seg_data["is_sticker"] = True
                    extra_segments.append(
                        (
                            {"type": "image", "data": seg_data},
                            {"kind": "image", "mime_type": stored.mime_type, "file_id": stored.id},
                        )
                    )
                    if "images" not in metadata:
                        desc = ""
                        if stored.phash:
                            desc = (
                                await self.store.pool.fetchval(
                                    "SELECT description FROM image_cache WHERE hash = $1",
                                    stored.phash,
                                )
                                or ""
                            )
                        info: dict[str, Any] = {"file_id": stored.id, "status": "completed"}
                        if stored.phash:
                            info["hash"] = stored.phash
                        if desc:
                            info["description"] = desc
                        if metadata.get("sticker_id") is not None:
                            info["sticker_id"] = metadata["sticker_id"]
                        cached_image_infos.append(info)
                else:
                    self._require_optional_capability(adapter, Capability.FILE_UPLOAD)
                    fname = str(filenames_map.get(str(stored.id)) or filenames_map.get(stored.id) or "").strip()
                    if not fname:
                        db_fname = await self.store.pool.fetchval(
                            "SELECT filename FROM attachments WHERE file_id = $1 AND filename IS NOT NULL LIMIT 1",
                            stored.id,
                        )
                        fname = str(db_fname or f"file_{stored.id}")
                    file_uploads.append((stored, fname))
            if cached_image_infos and "images" not in metadata:
                metadata["images"] = cached_image_infos

        if request.inline_media:
            self._require_optional_capability(adapter, Capability.MESSAGE_IMAGE)
            for media in request.inline_media:
                data = media.get("data") if isinstance(media, dict) else None
                info = {"kind": str(media.get("type") or "image")}
                if isinstance(data, dict) and data.get("file_id") is not None:
                    info["file_id"] = int(data["file_id"])
                extra_segments.append((media, info))

        last_sent: SentMessage | None = None
        for index, part in enumerate(parts):
            first = index == 0
            last = index == len(parts) - 1
            segments: list[dict[str, Any]] = []
            if first and reply_to_message_id is not None:
                self._require_optional_capability(adapter, Capability.MESSAGE_REPLY)
                locator = await self.store.get_delivery_locator(reply_to_message_id)
                if locator is None:
                    raise ValueError(f"unknown or undelivered reply_to_message_id: {reply_to_message_id}")
                binding_id, reply_conversation_id, external_message_id = locator
                if reply_conversation_id != conversation.conversation_id:
                    raise ValueError("reply target belongs to another conversation")
                if binding_id != adapter.binding_id:
                    raise ValueError(
                        f"message {reply_to_message_id} was delivered through a previous protocol "
                        "endpoint and cannot be quoted; send without reply_to_message_id"
                    )
                segments.append({"type": "reply", "data": {"external_message_id": external_message_id}})
            if first:
                for user_id in request.mention_user_ids:
                    self._require_optional_capability(adapter, Capability.MESSAGE_MENTION)
                    segments.append({"type": "mention", "data": {"user_id": user_id}})
            if part:
                segments.append({"type": "text", "data": {"text": part}})
            attachments: list[dict[str, Any]] = []
            if last:
                for segment, info in extra_segments:
                    seg_index = len(segments)
                    segments.append(segment)
                    att = {"segment_index": seg_index, **info}
                    attachments.append(att)
            last_sent = await self._deliver(
                conversation=conversation,
                adapter=adapter,
                segments=segments,
                reply_to_message_id=reply_to_message_id if first else None,
                metadata=metadata if last else dict(request.metadata),
                attachments=attachments,
            )

        for stored, fname in file_uploads:
            upload_fn = getattr(adapter, "upload_file", None)
            if not callable(upload_fn):
                raise CapabilityUnavailableError("adapter does not implement upload_file")
            try:
                delivered = await upload_fn(conversation, file_id=stored.id, filename=fname)
            except Exception as exc:
                with observability.scope(conversation_id=request.conversation_id):
                    await observability.record_error("upload_file", exc)
                raise
            observability.message_sent(conversation.conversation_id)
            file_segs = [
                {
                    "type": "file",
                    "data": {"file_id": stored.id, "name": fname, "size": stored.size_bytes},
                }
            ]
            file_msg_id = await self.store.save_outbound_message(
                adapter_binding_id=adapter.binding_id,
                conversation_id=conversation.conversation_id,
                sender_identity_id=adapter.self_identity.identity_id,
                external_message_id=delivered.external_message_id,
                segments=file_segs,
                occurred_at=delivered.occurred_at,
                metadata={},
                raw_payload=delivered.raw_payload,
            )
            await self.store.save_attachments(
                file_msg_id,
                [
                    {
                        "segment_index": 0,
                        "kind": "file",
                        "mime_type": stored.mime_type,
                        "filename": fname,
                        "file_id": stored.id,
                    }
                ],
            )
            last_sent = SentMessage(
                message_id=file_msg_id,
                conversation_id=conversation.conversation_id,
                external_message_id=delivered.external_message_id,
            )

        assert last_sent is not None
        return last_sent

    async def _deliver(
        self,
        *,
        conversation,
        adapter,
        segments: list[dict[str, Any]],
        reply_to_message_id: int | None,
        metadata: dict[str, Any],
        attachments: list[dict[str, Any]] | None = None,
    ) -> SentMessage:
        try:
            delivered = await adapter.send_message(AdapterSendRequest(conversation=conversation, segments=segments))
        except Exception as exc:
            with observability.scope(conversation_id=conversation.conversation_id):
                await observability.record_error("send_message", exc)
            raise
        observability.message_sent(conversation.conversation_id)
        internal_id = await self.store.save_outbound_message(
            adapter_binding_id=adapter.binding_id,
            conversation_id=conversation.conversation_id,
            sender_identity_id=adapter.self_identity.identity_id,
            external_message_id=delivered.external_message_id,
            segments=segments,
            reply_to_message_id=reply_to_message_id,
            occurred_at=delivered.occurred_at,
            metadata=metadata,
            raw_payload=delivered.raw_payload,
        )
        if attachments:
            await self.store.save_attachments(internal_id, attachments)
        logger.info(
            "已发送消息 conversation=%s internal_id=%s external_id=%s reply_to=%s",
            conversation.conversation_id,
            internal_id,
            delivered.external_message_id,
            reply_to_message_id,
        )
        return SentMessage(
            message_id=internal_id,
            conversation_id=conversation.conversation_id,
            external_message_id=delivered.external_message_id,
        )

    @staticmethod
    def _require_optional_capability(adapter: object, capability: Capability) -> None:
        capabilities = getattr(adapter, "capabilities", frozenset())
        if capability not in capabilities:
            binding_id = getattr(adapter, "binding_id", "unknown")
            raise CapabilityUnavailableError(f"adapter binding {binding_id} does not support {capability.value}")

    async def recall_message(self, message_id: int) -> None:
        locator = await self.store.get_delivery_locator(message_id)
        if locator is None:
            raise ValueError(f"unknown or undelivered message_id: {message_id}")
        binding_id, conversation_id, external_message_id = locator
        conversation = await self.platform_store.get_conversation(conversation_id)
        if conversation is None:
            raise ValueError(f"unknown conversation_id: {conversation_id}")
        adapter = self.router.for_binding(binding_id, Capability.MESSAGE_RECALL)
        await adapter.recall_message(conversation, external_message_id)
