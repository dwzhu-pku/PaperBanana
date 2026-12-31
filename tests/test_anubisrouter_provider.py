import importlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class AnubisRouterProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANUBIS_ROUTER_API_KEY", None)
            os.environ.pop("ANUBIS_ROUTER_BASE_URL", None)
            import utils.generation_utils as generation_utils

            self.generation_utils = importlib.reload(generation_utils)

    def test_reinitialize_clients_uses_anubisrouter_defaults(self) -> None:
        with patch.dict(os.environ, {"ANUBIS_ROUTER_API_KEY": "test-key"}):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://api.anubisrouter.com/v1", api_key="test-key"
        )
        self.assertIn("Anubis Router", initialized)

    async def test_anubisrouter_prefix_routes_without_leaking_prefix(self) -> None:
        client = SimpleNamespace()
        self.generation_utils.anubisrouter_client = client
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
                "anubisrouter/deepseek/deepseek-v4.1-flash",
                [{"type": "text", "text": "hello"}],
                config,
            )

        self.assertEqual(expected, result)
        self.assertEqual(
            "deepseek/deepseek-v4.1-flash", call.await_args.kwargs["model_name"]
        )
        self.assertIs(client, call.await_args.kwargs["client"])
        self.assertEqual("Anubis Router", call.await_args.kwargs["provider_name"])

    async def test_anubisrouter_prefix_requires_credentials(self) -> None:
        self.generation_utils.anubisrouter_client = None
        with self.assertRaisesRegex(RuntimeError, "ANUBIS_ROUTER_API_KEY"):
            await self.generation_utils.call_model_with_retry_async(
                "anubisrouter/deepseek/deepseek-v4.1-flash",
                [],
                SimpleNamespace(),
            )

    async def test_anubisrouter_prefix_requires_a_model_id(self) -> None:
        self.generation_utils.anubisrouter_client = SimpleNamespace()
        with self.assertRaisesRegex(ValueError, "model id cannot be empty"):
            await self.generation_utils.call_model_with_retry_async(
                "anubisrouter/",
                [],
                SimpleNamespace(),
            )


if __name__ == "__main__":
    unittest.main()
