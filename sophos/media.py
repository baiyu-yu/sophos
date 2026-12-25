"""图片编码兼容层：编码映射到 FileStore，图片字节统一由 FileStore 管理。

上下文里的 ``[图片(<hash>): 描述]`` 中 ``<hash>`` 仍然是图片编码，但实际字节只保存
在 FileStore 的内容寻址仓库中；``media_images`` 表保存编码到 ``file_id`` 和历史文件名的
映射。这样旧消息里的图片编码、``/media/<编码>.<扩展名>`` 链接和对外图床功能可以继续
工作，同时只保留一份图片数据。
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sophos import runtime_config
from sophos.file_store import FileStoreError, InvalidImageError

if TYPE_CHECKING:
    from sophos.file_store import FileStore

logger = logging.getLogger(__name__)

# 单张图片落盘上限，避免把异常大的文件写到磁盘。
MAX_IMAGE_BYTES = 20 * 1024 * 1024

# 图片编码：imagehash 的十六进制字符串（默认 16 位），也接受 sha256 前缀。
_CODE_RE = re.compile(r"[0-9a-f]{8,64}")

# 对外提供的文件名白名单，防止路径穿越。
FILENAME_RE = re.compile(r"^[0-9a-f]{8,64}\.(?:png|jpg|jpeg|gif|webp)$")

_MIME_EXTENSIONS: dict[str, str] = {
    "image/png": "png",
    "image/apng": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/pjpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}

_EXTENSION_MIME: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


def normalize_code(value: Any) -> str | None:
    """从 ``abc123`` / ``[图片(abc123): …]`` 之类的输入里取出图片编码。"""
    if value is None:
        return None
    match = _CODE_RE.search(str(value).strip().lower())
    return match.group(0) if match else None


def code_for_bytes(data: bytes) -> str:
    """没有感知哈希时用内容摘要作为编码。"""
    return hashlib.sha256(data).hexdigest()[:16]


def extension_for_mime(mime_type: str) -> str | None:
    normalized = (mime_type or "").split(";")[0].strip().lower()
    return _MIME_EXTENSIONS.get(normalized)


def mime_for_path(path: Path) -> str:
    return _EXTENSION_MIME.get(path.suffix.lower().lstrip("."), "image/png")


async def _mapping_row(code: str, file_store: FileStore) -> Any | None:
    return await file_store.pool.fetchrow(
        "SELECT file_id, filename FROM media_images WHERE code = $1",
        code,
    )


async def save_image_bytes(
    data: bytes,
    mime_type: str,
    *,
    code: str | None = None,
    file_store: FileStore,
) -> str | None:
    """把图片写入 FileStore 并记录图片编码；失败返回 None。"""
    if not data:
        return None
    if len(data) > MAX_IMAGE_BYTES:
        logger.warning("图片过大（%d 字节），不落盘", len(data))
        return None

    extension = extension_for_mime(mime_type)
    if extension is None:
        logger.warning("不支持的图片类型 %r，不落盘", mime_type)
        return None

    normalized = normalize_code(code) or code_for_bytes(data)
    filename = f"{normalized}.{extension}"
    try:
        stored = await file_store.put_bytes(data, kind="image", filename=filename)
        await file_store.pool.execute(
            """
            INSERT INTO media_images (code, file_id, filename)
            VALUES ($1, $2, $3)
            ON CONFLICT (code) DO UPDATE SET
                file_id = EXCLUDED.file_id,
                filename = EXCLUDED.filename
            """,
            normalized,
            stored.id,
            filename,
        )
    except (FileStoreError, InvalidImageError, OSError) as exc:
        logger.warning("保存图片编码 %s 失败: %s", normalized, exc)
        return None
    logger.debug("图片已保存编码 code=%s file_id=%s bytes=%d", normalized, stored.id, len(data))
    return normalized


async def find_image(value: Any, *, file_store: FileStore) -> Path | None:
    """按图片编码查找 FileStore 中已持久化的文件路径。"""
    code = normalize_code(value)
    if code is None:
        return None
    row = await _mapping_row(code, file_store)
    if row is None:
        return None
    stored = await file_store.get(int(row["file_id"]))
    if stored is None or not stored.stored:
        return None
    path = file_store.path(stored)
    return path if path.is_file() else None


async def public_url(value: Any, *, file_store: FileStore) -> str:
    """返回配置了 ``media_public_base_url`` 时的对外访问地址，否则空串。"""
    base = str(runtime_config.get("media_public_base_url") or "").strip().rstrip("/")
    if not base:
        return ""
    code = normalize_code(value)
    if code is None:
        return ""
    row = await _mapping_row(code, file_store)
    if row is None:
        return ""
    stored = await file_store.get(int(row["file_id"]))
    if stored is None or not stored.stored or not file_store.path(stored).is_file():
        return ""
    return f"{base}/{row['filename']}"


async def _read(value: Any, file_store: FileStore) -> tuple[str, Path, bytes, str] | None:
    code = normalize_code(value)
    if code is None:
        return None
    row = await _mapping_row(code, file_store)
    if row is None:
        return None
    try:
        stored, data = await file_store.materialize(int(row["file_id"]))
    except (FileStoreError, OSError) as exc:
        logger.warning("读取图片编码 %s 失败: %s", code, exc)
        return None
    return code, file_store.path(stored), data, stored.mime_type


async def read_image(value: Any, *, file_store: FileStore) -> tuple[str, Path, bytes] | None:
    """读取图片，返回 (编码, 路径, 字节)；不存在返回 None。"""
    found = await _read(value, file_store)
    if found is None:
        return None
    code, path, data, _mime_type = found
    return code, path, data


async def read_image_meta(value: Any, *, file_store: FileStore) -> tuple[str, Path, bytes, str] | None:
    """读取图片，返回 (编码, 路径, 字节, MIME 类型)；不存在返回 None。"""
    return await _read(value, file_store)


async def read_image_file(
    filename: str,
    *,
    file_store: FileStore,
) -> tuple[bytes, str] | None:
    """按对外文件名读取图片字节与 MIME；文件名必须与编码映射一致。"""
    if not FILENAME_RE.match(filename):
        return None
    code = filename.rsplit(".", 1)[0]
    row = await _mapping_row(code, file_store)
    if row is None or row["filename"] != filename:
        return None
    try:
        stored, data = await file_store.materialize(int(row["file_id"]))
    except (FileStoreError, OSError) as exc:
        logger.warning("读取媒体文件 %s 失败: %s", filename, exc)
        return None
    return data, stored.mime_type
