import importlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class NodecodeProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NODECODE_API_KEY", None)
            os.environ.pop("NODECODE_BASE_URL", None)
            import utils.generation_utils as generation_utils

            self.generation_utils = importlib.reload(generation_utils)

    def test_reinitialize_clients_uses_nodecode_defaults(self) -> None:
        with patch.dict(os.environ, {"NODECODE_API_KEY": "sk-nc-test-key"}):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://api.nodecode.ai/v1", api_key="sk-nc-test-key"
        )
        self.assertIn("Nodecode", initialized)

    def test_reinitialize_clients_respects_custom_base_url(self) -> None:
        with patch.dict(
            os.environ,
            {
                "NODECODE_API_KEY": "sk-nc-test-key",
                "NODECODE_BASE_URL": "https://api.nodecode.ai/v1/",
            },
        ):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://api.nodecode.ai/v1", api_key="sk-nc-test-key"
        )
        self.assertIn("Nodecode", initialized)

    async def test_nodecode_prefix_routes_without_leaking_prefix(self) -> None:
        client = SimpleNamespace()
        self.generation_utils.nodecode_client = client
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
                "nodecode/nodecode-cyber-v1",
                [{"type": "text", "text": "hello"}],
                config,
            )

        self.assertEqual(expected, result)
        self.assertEqual(
            "nodecode-cyber-v1", call.await_args.kwargs["model_name"]
        )
        self.assertIs(client, call.await_args.kwargs["client"])
        self.assertEqual("Nodecode", call.await_args.kwargs["provider_name"])

    async def test_nodecode_prefix_rejects_empty_model_id(self) -> None:
        self.generation_utils.nodecode_client = SimpleNamespace()
        for bad_name in ("nodecode/", "nodecode/   "):
            with self.assertRaisesRegex(ValueError, "Nodecode model id"):
                await self.generation_utils.call_model_with_retry_async(
                    bad_name,
                    [],
                    SimpleNamespace(),
                )

    async def test_nodecode_prefix_requires_credentials(self) -> None:
        self.generation_utils.nodecode_client = None
        with self.assertRaisesRegex(RuntimeError, "NODECODE_API_KEY"):
            await self.generation_utils.call_model_with_retry_async(
                "nodecode/nodecode-cyber-v1",
                [],
                SimpleNamespace(),
            )


if __name__ == "__main__":
    unittest.main()
