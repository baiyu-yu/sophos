"""媒体文件访问：把 FileStore 中带图片编码的文件暴露为长期可用的静态资源。"""

from __future__ import annotations

from aiohttp import web

from sophos import media
from sophos.file_store import FileStore

routes = web.RouteTableDef()


@routes.get("/media/{filename}")
async def get_media(request: web.Request) -> web.StreamResponse:
    """返回图片编码对应的图片。文件名必须是 ``<图片编码>.<扩展名>``。"""
    filename = request.match_info["filename"]
    if not media.FILENAME_RE.match(filename):
        raise web.HTTPNotFound(reason="media not found")
    file_store: FileStore | None = request.app.get("file_store")
    if file_store is None:
        raise web.HTTPNotFound(reason="media not found")
    image = await media.read_image_file(filename, file_store=file_store)
    if image is None:
        raise web.HTTPNotFound(reason="media not found")
    data, mime_type = image
    return web.Response(
        body=data,
        content_type=mime_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
