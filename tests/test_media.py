"""图片编码兼容层、FileStore 落盘与图片工具测试。"""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sophos import image_host, media, runtime_config
from sophos.file_store import FileStore
from sophos.platform import SentMessage
from sophos.tools.media import SaveImageTool, SendImageTool
from sophos.tools.web import ViewImageTool
from tests.test_file_store import _FakeFilePool, _make_png

_PNG_BYTES = _make_png()


class MediaStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.pool = _FakeFilePool()
        self.store = FileStore(self.pool, data_dir=self.root / "data")
        patcher = patch.dict(
            runtime_config._cache,
            {"media_public_base_url": "https://cdn.example.com/media"},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_save_and_find_image(self) -> None:
        code = await media.save_image_bytes(
            _PNG_BYTES,
            "image/png",
            code="abcdef0123456789",
            file_store=self.store,
        )
        self.assertEqual(code, "abcdef0123456789")
        path = await media.find_image("abcdef0123456789", file_store=self.store)
        self.assertIsNotNone(path)
        self.assertEqual(path.read_bytes(), _PNG_BYTES)
        self.assertEqual(
            await media.public_url(code, file_store=self.store),
            "https://cdn.example.com/media/abcdef0123456789.png",
        )
        read = await media.read_image_file(
            "abcdef0123456789.png",
            file_store=self.store,
        )
        self.assertIsNotNone(read)
        assert read is not None
        self.assertEqual(read[0], _PNG_BYTES)
        self.assertEqual(read[1], "image/png")

    def test_normalize_code_accepts_context_snippet(self) -> None:
        self.assertEqual(media.normalize_code("[图片(abcdef0123456789): 一只猫]"), "abcdef0123456789")
        self.assertEqual(media.normalize_code("ABCDEF0123456789"), "abcdef0123456789")
        self.assertIsNone(media.normalize_code("not-a-code"))

    async def test_unsupported_mime_is_not_saved(self) -> None:
        self.assertIsNone(
            await media.save_image_bytes(
                _PNG_BYTES,
                "application/pdf",
                file_store=self.store,
            )
        )

    async def test_invalid_image_is_not_saved(self) -> None:
        self.assertIsNone(
            await media.save_image_bytes(
                b"not-an-image",
                "image/png",
                file_store=self.store,
            )
        )

    def test_filename_whitelist_blocks_traversal(self) -> None:
        self.assertTrue(media.FILENAME_RE.match("abcdef0123456789.png"))
        self.assertFalse(media.FILENAME_RE.match("../etc/passwd"))
        self.assertFalse(media.FILENAME_RE.match("abcdef0123456789.svg"))

    async def test_missing_code_returns_none(self) -> None:
        self.assertIsNone(await media.find_image("deadbeefdeadbeef", file_store=self.store))
        self.assertIsNone(await media.read_image("deadbeefdeadbeef", file_store=self.store))


class SendImageToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(_FakeFilePool(), data_dir=self._tmp.name)

    async def test_sends_stored_image_as_inline_base64(self) -> None:
        code = await media.save_image_bytes(
            _PNG_BYTES,
            "image/png",
            code="abcdef0123456789",
            file_store=self.store,
        )
        service = AsyncMock()
        service.send_message.return_value = SentMessage(
            message_id=12, conversation_id=3, external_message_id="99"
        )
        result = await SendImageTool().execute(
            {"image_code": code, "text": "看图"},
            {
                "conversation_id": 3,
                "message_service": service,
                "file_store": self.store,
            },
        )
        self.assertEqual(result["status"], "ok")
        request = service.send_message.await_args.args[0]
        self.assertEqual(request.conversation_id, 3)
        self.assertEqual(request.text, "看图")
        self.assertEqual(len(request.inline_media), 1)
        payload = request.inline_media[0]
        self.assertEqual(payload["type"], "image")
        self.assertEqual(base64.b64decode(payload["data"]["base64"]), _PNG_BYTES)

    async def test_missing_image_returns_hint(self) -> None:
        result = await SendImageTool().execute(
            {"image_code": "deadbeefdeadbeef"},
            {
                "conversation_id": 3,
                "message_service": AsyncMock(),
                "file_store": self.store,
            },
        )
        self.assertIn("error", result)


class SaveImageToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(_FakeFilePool(), data_dir=self._tmp.name)

    async def test_local_only_returns_path(self) -> None:
        with patch.dict(runtime_config._cache, {"media_public_base_url": ""}):
            code = await media.save_image_bytes(
                _PNG_BYTES,
                "image/png",
                code="abcdef0123456789",
                file_store=self.store,
            )
            result = await SaveImageTool().execute(
                {"image_code": code},
                {"file_store": self.store},
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["image_code"], code)
        self.assertTrue(Path(result["path"]).is_file())
        self.assertEqual(Path(result["path"]).read_bytes(), _PNG_BYTES)
        self.assertEqual(result["url"], "")

    async def test_upload_requires_configured_host(self) -> None:
        with patch.dict(
            runtime_config._cache,
            {"image_host_url": "", "media_public_base_url": ""},
        ):
            code = await media.save_image_bytes(
                _PNG_BYTES,
                "image/png",
                code="abcdef0123456789",
                file_store=self.store,
            )
            result = await SaveImageTool().execute(
                {"image_code": code, "upload": True},
                {"file_store": self.store},
            )
        self.assertIn("图床", result["error"])

    async def test_upload_returns_url(self) -> None:
        with patch.dict(
            runtime_config._cache,
            {
                "image_host_url": "https://img.example.com/upload",
                "media_public_base_url": "",
            },
        ):
            code = await media.save_image_bytes(
                _PNG_BYTES,
                "image/png",
                code="abcdef0123456789",
                file_store=self.store,
            )
            with patch.object(
                image_host,
                "upload_image",
                new=AsyncMock(return_value="https://img.example.com/i/abcdef.png"),
            ):
                result = await SaveImageTool().execute(
                    {"image_code": code, "upload": True},
                    {"file_store": self.store},
                )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["url"], "https://img.example.com/i/abcdef.png")


class ViewImageToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = FileStore(_FakeFilePool(), data_dir=self._tmp.name)
        self.tool = ViewImageTool()

    def test_description_tells_model_not_to_build_urls(self) -> None:
        text = self.tool.description
        self.assertIn("image_code", text)
        self.assertIn("不要自己构造", text)

    async def test_unreachable_url_returns_image_code_hint(self) -> None:
        result = await self.tool.execute(
            {"url": "http://127.0.0.1:9/pic.png"}, {"vision_provider": object()}
        )
        self.assertIn("抓取失败", result["error"])
        self.assertIn("image_code", result["hint"])

    async def test_unknown_code_returns_hint(self) -> None:
        result = await self.tool.execute(
            {"image_code": "ffffffffffffffff"},
            {"vision_provider": object(), "file_store": self.store},
        )
        self.assertIn("尚未保存", result["error"])
        self.assertIn("不要自己构造编码", result["hint"])


class ImageHostPayloadTests(unittest.TestCase):
    def test_extracts_url_from_common_shapes(self) -> None:
        self.assertEqual(image_host._url_from_payload({"url": "https://a/1.png"}), "https://a/1.png")
        self.assertEqual(
            image_host._url_from_payload({"data": {"links": {"url": "https://a/2.png"}}}),
            "https://a/2.png",
        )
        self.assertEqual(
            image_host._url_from_payload({"data": [{"url": "https://a/3.png"}]}),
            "https://a/3.png",
        )
        self.assertIsNone(image_host._url_from_payload({"ok": True}))


if __name__ == "__main__":
    unittest.main()
