import importlib
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class FlatkeyProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLATKEY_API_KEY", None)
            os.environ.pop("FLATKEY_BASE_URL", None)
            import utils.generation_utils as generation_utils

            self.generation_utils = importlib.reload(generation_utils)

    def test_reinitialize_clients_uses_flatkey_defaults(self) -> None:
        with patch.dict(os.environ, {"FLATKEY_API_KEY": "test-key"}):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://router.flatkey.ai/v1", api_key="test-key"
        )
        self.assertIn("Flatkey", initialized)

    async def test_flatkey_prefix_routes_without_leaking_prefix(self) -> None:
        client = SimpleNamespace()
        self.generation_utils.flatkey_client = client
        expected = ["generated"]
        config = SimpleNamespace(
            system_instruction="system",
            temperature=0.2,
            candidate_count=1,
            max_output_tokens=512,
        )

        with patch.object(
            self.generation_utils,
            "call_openai_with_retry_async",
            new=AsyncMock(return_value=expected),
        ) as call:
            result = await self.generation_utils.call_model_with_retry_async(
                "flatkey/deepseek-v4-1-flash-1214",
                [{"type": "text", "text": "hello"}],
                config,
            )

        self.assertEqual(expected, result)
        self.assertEqual(
            "deepseek-v4-1-flash-1214", call.await_args.kwargs["model_name"]
        )
        self.assertIs(client, call.await_args.kwargs["client"])
        self.assertEqual("Flatkey", call.await_args.kwargs["provider_name"])

    async def test_flatkey_prefix_requires_credentials(self) -> None:
        self.generation_utils.flatkey_client = None
        with self.assertRaisesRegex(RuntimeError, "FLATKEY_API_KEY"):
            await self.generation_utils.call_model_with_retry_async(
                "flatkey/deepseek-v4-1-flash-1214",
                [],
                SimpleNamespace(),
            )

    async def test_key_and_image_reach_only_flatkey(self) -> None:
        """Send one request through the real client and look at what leaves."""
        with patch.dict(os.environ, {"FLATKEY_API_KEY": "test-key"}):
            self.generation_utils.reinitialize_clients()
        client = self.generation_utils.flatkey_client
        # Mock with the same HTTP library the OpenAI SDK client is built on.
        http = next(
            sys.modules[base.__module__]
            for base in type(client._client).__mro__
            if hasattr(sys.modules.get(base.__module__), "MockTransport")
        )
        seen = []

        def handler(request):
            seen.append(request)
            return http.Response(
                200,
                json={
                    "id": "x",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "deepseek-v4-1-flash-1214",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }
                    ],
                },
            )

        client._client._transport = http.MockTransport(handler)
        client._client._mounts = {}
        source = {"type": "base64", "media_type": "image/png", "data": "aGk="}

        result = await self.generation_utils.call_model_with_retry_async(
            "flatkey/deepseek-v4-1-flash-1214",
            [{"type": "text", "text": "hello"}, {"type": "image", "source": source}],
            SimpleNamespace(
                system_instruction="system",
                temperature=0.2,
                candidate_count=1,
                max_output_tokens=512,
            ),
        )

        self.assertEqual(["ok"], result)
        self.assertEqual(1, len(seen))
        self.assertEqual(
            "https://router.flatkey.ai/v1/chat/completions", str(seen[0].url)
        )
        self.assertEqual("Bearer test-key", seen[0].headers.get("authorization"))
        self.assertIn(b"data:image/png;base64,aGk=", seen[0].content)


if __name__ == "__main__":
    unittest.main()
