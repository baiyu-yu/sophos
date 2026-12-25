"""联网工具：搜索 / 网页提取（按工具管理中选择的服务商）+ 图片查看。"""

import logging
from typing import Any

import aiohttp

from sophos import observability, runtime_config, search_providers
from sophos.tools.base import Tool

logger = logging.getLogger(__name__)

_IMAGE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
_URL_HINT = (
    "如果这张图片来自聊天上下文，请改用 image_code（上下文 [图片(编码): …] 里的编码，图片已存在本地）；"
    "不要构造、拼接或猜测图片 URL。"
)


def _scope(context: dict):
    values = {"conversation_id": context["conversation_id"]} if "conversation_id" in context else {}
    return observability.scope(**values)


class WebSearchTool(Tool):
    """联网搜索。"""

    @property
    def group(self) -> str:
        return "web"

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def description(self) -> str:
        return (
            "联网搜索。返回搜索结果列表，部分服务商附带摘要。"
            "search_depth 可选 basic（快速）或 advanced（更详细，仅部分服务商支持，消耗更多额度）。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
                "search_depth": {
                    "type": "string",
                    "enum": ["basic", "advanced"],
                    "description": "搜索深度，默认 basic",
                },
            },
            "required": ["query"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> Any:
        provider = search_providers.resolve(self.name)
        if provider is None:
            return {"error": "未配置可用的搜索服务商"}
        with _scope(context):
            return await search_providers.search(
                self.name, provider, params["query"],
                max_results=runtime_config.get("web_search_max_results"),
                depth=params.get("search_depth", "basic"),
            )


class WebFetchTool(Tool):
    """网页内容提取。"""

    @property
    def group(self) -> str:
        return "web"

    @property
    def name(self) -> str:
        return "web_fetch"

    @property
    def description(self) -> str:
        return "获取网页正文内容。传入 URL 列表（最多 5 个），返回各页面的提取文本。"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要提取内容的 URL 列表，最多 5 个",
                },
            },
            "required": ["urls"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> Any:
        provider = search_providers.resolve(self.name)
        if provider is None:
            return {"error": "未配置可用的网页提取服务商"}
        with _scope(context):
            return await search_providers.fetch(self.name, provider, params["urls"][:5])


class ViewImageTool(Tool):
    """通过 VLM 查看本地 file_id 或网络图片。"""

    @property
    def group(self) -> str:
        return "vision"

    @property
    def name(self) -> str:
        return "view_image"

    @property
    def description(self) -> str:
        return (
            "查看图片并返回视觉描述。支持传本地 file_id（如上下文 #f123、素材或草稿图）、"
            "网络图片 URL 或聊天上下文的 image_code（[图片(编码): …]）；"
            "传入 URL 时会同时登记为 file_id 返回供后续生图/保存复用。"
            "url 只用于你在网页或搜索结果里实际看到的图片链接，"
            "不要自己构造、拼接或猜测图片 URL。"
            "如果上下文里还没有编码（显示 [图片识别中]），等识别完成或直接依据已有描述回答，不要猜 URL。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file_id": {"type": "integer", "description": "本地文件 ID（与 url / image_code 三选一）"},
                "url": {
                    "type": "string",
                    "description": "网页/搜索结果里的图片链接；聊天里的图片请改用 image_code/file_id，不要自己拼 URL",
                },
                "image_code": {
                    "type": "string",
                    "description": "聊天上下文 [图片(编码): …] 里的编码（本地已保存，可直接查看）",
                },
            },
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> Any:
        vision_provider = context.get("vision_provider")
        if not vision_provider:
            return {"error": "vision provider 未配置"}
        from sophos.vision import describe_image, maybe_gif_to_grid

        code = ""
        path: str | None = None
        url = str(params.get("url") or "").strip()
        image_code = str(params.get("image_code") or "").strip()
        file_store = context.get("file_store")
        file_id = params.get("file_id")
        resolved_file_id: int | None = None

        if image_code:
            from sophos import media

            if file_store is None:
                return {"error": "文件存储未初始化，无法按图片编码读取图片"}
            found = await media.read_image_meta(image_code, file_store=file_store)
            if found is None:
                return {
                    "error": "图片编码不存在或尚未保存到本地",
                    "hint": "编码必须是上下文 [图片(编码): …] 里的那串十六进制；不要自己构造编码。",
                }
            code, _path, data, mime_type = found
            path = str(_path)
        elif file_id is not None:
            if file_store is None:
                return {"error": "文件存储未初始化，无法按 file_id 读取图片"}
            try:
                stored, data = await file_store.materialize(int(file_id))
            except Exception as e:
                return {"error": f"读取图片失败: {e}"}
            if stored.kind != "image":
                return {"error": f"文件 #{stored.id} 不是图片（kind={stored.kind}）"}
            mime_type = stored.mime_type
            resolved_file_id = stored.id
        elif url:
            if file_store is not None:
                try:
                    stored, data = await file_store.download_with_bytes(
                        url,
                        kind="image",
                        persist=False,
                        max_bytes=_IMAGE_MAX_BYTES,
                    )
                except Exception as e:
                    return {"error": f"抓取失败: {e}"}
                mime_type = stored.mime_type
                resolved_file_id = stored.id
                # 保留 fork 的 image_code 工作流：把查看过的网络图片也登记为可再次发送的图片编码。
                if stored.phash:
                    from sophos import media

                    try:
                        saved = await media.save_image_bytes(
                            data,
                            stored.mime_type,
                            code=stored.phash,
                            file_store=file_store,
                        )
                        if saved:
                            code = saved
                            found_path = await media.find_image(saved, file_store=file_store)
                            path = str(found_path) if found_path else None
                    except Exception as exc:
                        logger.warning("view_image 登记图片编码失败: %s", exc)
            else:
                try:
                    async with (
                        aiohttp.ClientSession() as session,
                        session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp,
                    ):
                        if resp.status != 200:
                            return {"error": f"HTTP {resp.status}", "hint": _URL_HINT}
                        ct = resp.content_type or ""
                        if not ct.startswith("image/"):
                            return {"error": f"非图片类型: {ct}", "hint": _URL_HINT}
                        data = await resp.read()
                        if len(data) > _IMAGE_MAX_BYTES:
                            return {"error": "图片过大（>10MB）", "hint": _URL_HINT}
                except Exception as e:
                    logger.warning("view_image 抓取失败 url=%s: %s", url, e)
                    return {"error": f"抓取失败: {e}", "hint": _URL_HINT}
                mime_type = ct.split(";")[0].strip()
        else:
            return {
                "error": "必须提供 file_id、url 或 image_code",
                "hint": "聊天里的图片请用 image_code 或 file_id。",
            }
        try:
            vlm_data, vlm_mime = await maybe_gif_to_grid(data, mime_type)
            desc = await describe_image(vision_provider, vlm_data, vlm_mime)
        except Exception as e:
            logger.warning("VLM describe_image failed: %s", e)
            return {"error": f"VLM 描述失败: {e}"}
        out: dict[str, Any] = {"description": desc}
        if resolved_file_id is not None:
            out["file_id"] = resolved_file_id
        if code:
            out["code"] = code
            if path:
                out["saved_path"] = path
        return out


WEB_TOOLS: list[Tool] = [
    WebSearchTool(),
    WebFetchTool(),
    ViewImageTool(),
]
