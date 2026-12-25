import unittest
from unittest.mock import AsyncMock, patch

from sophos import search_providers
from sophos.search_providers import Key, Provider


def provider(kind: str, *, enabled: bool = True) -> Provider:
    return Provider(1, "test", kind, [Key(1, "test-key")], enabled=enabled)


class SearchProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_kinds_include_ai_search_apis(self) -> None:
        kinds = {item["kind"]: item for item in search_providers.kinds_info()}
        self.assertEqual(sorted(kinds["deepseek"]["capabilities"]), ["fetch", "search"])
        self.assertEqual(sorted(kinds["kimi"]["capabilities"]), ["fetch", "search"])
        self.assertEqual(kinds["perplexity"]["capabilities"], ["search"])

    async def test_deepseek_search(self) -> None:
        calls = []

        async def fake_send(tool, provider, method, url, auth, *, body=None, params=None, inspect=None):
            calls.append((tool, method, url, body))
            return {
                "results": [
                    {"title": "标题", "url": "https://example.com", "summary": "摘要", "snippet": "片段"},
                ],
            }

        with patch.object(search_providers, "_send", fake_send):
            result = await search_providers.search(
                "web_search", provider("deepseek"), "查询", max_results=7, depth="basic",
            )

        self.assertEqual(calls, [(
            "web_search", "POST", "https://api.deepseek.com/v1/tools/search",
            {"query": "查询", "count": 7, "need_content": False},
        )])
        self.assertEqual(result, {"results": [
            {"title": "标题", "url": "https://example.com", "content": "摘要"},
        ]})

    async def test_kimi_search(self) -> None:
        calls = []

        async def fake_send(tool, provider, method, url, auth, *, body=None, params=None, inspect=None):
            calls.append((method, url, body))
            return {
                "search_results": [
                    {"title": "Kimi", "url": "https://example.com/kimi", "snippet": "片段", "text": "正文"},
                ],
            }

        with patch.object(search_providers, "_send", fake_send):
            result = await search_providers.search(
                "web_search", provider("kimi"), "查询", max_results=4, depth="basic",
            )

        self.assertEqual(calls, [(
            "POST", "https://api.moonshot.cn/v1/tools/search",
            {"text_query": "查询", "limit": 4, "timeout_seconds": 20, "include_content": False},
        )])
        self.assertEqual(result["results"], [
            {"title": "Kimi", "url": "https://example.com/kimi", "content": "片段"},
        ])

    async def test_perplexity_search(self) -> None:
        calls = []

        async def fake_send(tool, provider, method, url, auth, *, body=None, params=None, inspect=None):
            calls.append((method, url, body))
            return {
                "results": [
                    {"title": "Perplexity", "url": "https://example.com/pplx", "snippet": "片段"},
                ],
            }

        with patch.object(search_providers, "_send", fake_send):
            result = await search_providers.search(
                "web_search", provider("perplexity"), "查询", max_results=6, depth="basic",
            )

        self.assertEqual(calls, [(
            "POST", "https://api.perplexity.ai/search", {"query": "查询", "max_results": 6},
        )])
        self.assertEqual(result["results"], [
            {"title": "Perplexity", "url": "https://example.com/pplx", "content": "片段"},
        ])

    async def test_disabled_provider_is_not_auto_selected(self) -> None:
        disabled = Provider(1, "off", "tavily", [Key(1, "k")], enabled=False)
        enabled = Provider(2, "on", "tavily", [Key(2, "k")], enabled=True)
        with (
            patch.dict(search_providers._providers, {"off": disabled, "on": enabled}, clear=True),
            patch.dict(search_providers._selections, {"web_search": None}, clear=True),
        ):
            self.assertIs(search_providers.resolve("web_search"), enabled)

    async def test_disabling_provider_selected_by_tool_is_rejected(self) -> None:
        selected = provider("tavily")
        with (
            patch.dict(search_providers._providers, {"test": selected}, clear=True),
            patch.dict(search_providers._selections, {"web_search": "test"}, clear=True),
        ):
            with self.assertRaisesRegex(ValueError, "无法禁用服务商 'test'.*web_search"):
                await search_providers.set_enabled("test", False)

    async def test_set_enabled_persists_and_reloads(self) -> None:
        pool = AsyncMock()
        with (
            patch.dict(
                search_providers._providers,
                {"test": provider("tavily", enabled=False)},
                clear=True,
            ),
            patch.object(search_providers, "_require_pool", return_value=pool),
            patch.object(search_providers, "reload", AsyncMock()) as reload_mock,
        ):
            await search_providers.set_enabled("test", True)

        pool.execute.assert_awaited_once_with(
            "UPDATE search_providers SET enabled = $2 WHERE alias = $1", "test", True,
        )
        reload_mock.assert_awaited_once()

    async def test_disabled_provider_cannot_be_selected_for_tool(self) -> None:
        with patch.dict(
            search_providers._providers,
            {"test": provider("tavily", enabled=False)},
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "已禁用"):
                search_providers.validate_selection("web_search", "test")

    async def test_deepseek_fetch_reports_failed_url(self) -> None:
        calls = []

        async def fake_send(tool, provider, method, url, auth, *, body=None, params=None, inspect=None):
            calls.append(body["url"])
            if body["url"].endswith("/bad"):
                return {"error": "DeepSeek 请求失败（HTTP 404）"}
            return {"title": "页面", "content": "# 正文"}

        with patch.object(search_providers, "_send", fake_send):
            result = await search_providers.fetch(
                "web_fetch", provider("deepseek"), ["https://example.com/good", "https://example.com/bad"],
            )

        self.assertEqual(calls, ["https://example.com/good", "https://example.com/bad"])
        self.assertEqual(result["results"], [{"url": "https://example.com/good", "content": "# 正文"}])
        self.assertEqual(result["failed"], [
            {"url": "https://example.com/bad", "error": "DeepSeek 请求失败（HTTP 404）"},
        ])

    async def test_kimi_fetch_uses_markdown(self) -> None:
        calls = []

        async def fake_send(tool, provider, method, url, auth, *, body=None, params=None, inspect=None):
            calls.append((url, body))
            if body["url"].endswith("/empty"):
                return {"url": body["url"], "title": "", "markdown": ""}
            return {"url": body["url"], "title": "页面", "markdown": "正文"}

        with patch.object(search_providers, "_send", fake_send):
            result = await search_providers.fetch(
                "web_fetch", provider("kimi"), ["https://example.com/good", "https://example.com/empty"],
            )

        self.assertEqual(calls, [
            ("https://api.moonshot.cn/v1/tools/fetch", {"url": "https://example.com/good"}),
            ("https://api.moonshot.cn/v1/tools/fetch", {"url": "https://example.com/empty"}),
        ])
        self.assertEqual(result["results"], [{"url": "https://example.com/good", "content": "正文"}])
        self.assertEqual(result["failed"], [{"url": "https://example.com/empty", "error": "提取失败"}])


if __name__ == "__main__":
    unittest.main()
