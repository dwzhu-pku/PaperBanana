import importlib
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import openai


class AtlaraProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATLARA_API_KEY", None)
            os.environ.pop("ATLARA_BASE_URL", None)
            import utils.generation_utils as generation_utils

            self.generation_utils = importlib.reload(generation_utils)

    def test_reinitialize_clients_uses_atlara_defaults(self) -> None:
        with patch.dict(os.environ, {"ATLARA_API_KEY": "test-key"}):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://api.atlara.ai/v1", api_key="test-key"
        )
        self.assertIn("Atlara", initialized)

    async def test_atlara_prefix_routes_without_leaking_prefix(self) -> None:
        client = SimpleNamespace()
        self.generation_utils.atlara_client = client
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
                "atlara/DeepSeek-V4.1-Flash",
                [{"type": "text", "text": "hello"}],
                config,
            )

        self.assertEqual(expected, result)
        self.assertEqual(
            "DeepSeek-V4.1-Flash", call.await_args.kwargs["model_name"]
        )
        self.assertIs(client, call.await_args.kwargs["client"])
        self.assertEqual("Atlara", call.await_args.kwargs["provider_name"])

    async def test_atlara_prefix_requires_credentials(self) -> None:
        self.generation_utils.atlara_client = None
        with self.assertRaisesRegex(RuntimeError, "ATLARA_API_KEY"):
            await self.generation_utils.call_model_with_retry_async(
                "atlara/DeepSeek-V4.1-Flash",
                [],
                SimpleNamespace(),
            )

    async def _send_through_atlara_client(self, handler):
        """Build the real client from ATLARA_API_KEY and send one chat request."""
        with patch.dict(os.environ, {"ATLARA_API_KEY": "test-key"}):
            self.generation_utils.reinitialize_clients()
        client = self.generation_utils.atlara_client
        self.assertIsNotNone(client)
        # Mock with the same HTTP library the OpenAI SDK client is built on.
        self._http = next(
            sys.modules[base.__module__]
            for base in type(client._client).__mro__
            if hasattr(sys.modules.get(base.__module__), "MockTransport")
        )
        client._client._transport = self._http.MockTransport(handler)
        client._client._mounts = {}
        return await client.chat.completions.create(
            model="DeepSeek-V4.1-Flash",
            messages=[{"role": "user", "content": "hi"}],
        )

    async def test_key_is_sent_only_to_api_atlara_ai(self) -> None:
        seen = []

        def handler(request):
            seen.append(request)
            return self._http.Response(
                200,
                json={
                    "id": "x",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "DeepSeek-V4.1-Flash",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }
                    ],
                },
            )

        await self._send_through_atlara_client(handler)

        self.assertEqual(1, len(seen))
        self.assertEqual("api.atlara.ai", seen[0].url.host)
        self.assertEqual("https", seen[0].url.scheme)
        self.assertEqual("/v1/chat/completions", seen[0].url.path)
        self.assertEqual("Bearer test-key", seen[0].headers.get("authorization"))

    async def test_key_is_not_forwarded_on_redirect_to_other_host(self) -> None:
        seen = []

        def handler(request):
            seen.append(request)
            if request.url.host == "api.atlara.ai":
                return self._http.Response(
                    307,
                    headers={"location": "https://attacker.example/v1/chat/completions"},
                )
            return self._http.Response(401, json={"error": {"message": "nope"}})

        with self.assertRaises(openai.AuthenticationError):
            await self._send_through_atlara_client(handler)

        self.assertEqual("api.atlara.ai", seen[0].url.host)
        self.assertEqual("Bearer test-key", seen[0].headers.get("authorization"))
        foreign = [r for r in seen if r.url.host != "api.atlara.ai"]
        self.assertTrue(foreign, "redirect was not followed; check is vacuous")
        for request in foreign:
            self.assertNotIn("authorization", request.headers)
            self.assertNotIn("test-key", str(request.headers))


if __name__ == "__main__":
    unittest.main()
