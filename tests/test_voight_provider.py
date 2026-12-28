import importlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class VoightProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VOIGHT_API_KEY", None)
            os.environ.pop("VOIGHT_BASE_URL", None)
            import utils.generation_utils as generation_utils

            self.generation_utils = importlib.reload(generation_utils)

    def test_reinitialize_clients_uses_voight_defaults(self) -> None:
        with patch.dict(os.environ, {"VOIGHT_API_KEY": "test-key"}):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://gateway.voight.xyz/v1", api_key="test-key"
        )
        self.assertIn("Voight", initialized)

    async def test_voight_prefix_routes_without_leaking_prefix(self) -> None:
        client = SimpleNamespace()
        self.generation_utils.voight_client = client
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
                "voight/qwen/qwen3.8-27b",
                [{"type": "text", "text": "hello"}],
                config,
            )

        self.assertEqual(expected, result)
        self.assertEqual(
            "qwen/qwen3.8-27b", call.await_args.kwargs["model_name"]
        )
        self.assertIs(client, call.await_args.kwargs["client"])
        self.assertEqual("Voight", call.await_args.kwargs["provider_name"])

    async def test_voight_prefix_requires_credentials(self) -> None:
        self.generation_utils.voight_client = None
        with self.assertRaisesRegex(RuntimeError, "VOIGHT_API_KEY"):
            await self.generation_utils.call_model_with_retry_async(
                "voight/qwen/qwen3.8-27b",
                [],
                SimpleNamespace(),
            )


if __name__ == "__main__":
    unittest.main()
