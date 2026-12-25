import importlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class MartLLMProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MARTLLM_API_KEY", None)
            os.environ.pop("MARTLLM_BASE_URL", None)
            import utils.generation_utils as generation_utils

            self.generation_utils = importlib.reload(generation_utils)

    def test_reinitialize_clients_uses_martllm_defaults(self) -> None:
        with patch.dict(os.environ, {"MARTLLM_API_KEY": "test-key"}):
            with patch.object(self.generation_utils, "AsyncOpenAI") as client_cls:
                initialized = self.generation_utils.reinitialize_clients()

        client_cls.assert_any_call(
            base_url="https://api.martllm.com/v1", api_key="test-key"
        )
        self.assertIn("MartLLM", initialized)

    async def test_martllm_prefix_routes_without_leaking_prefix(self) -> None:
        client = SimpleNamespace()
        self.generation_utils.martllm_client = client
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
                "martllm/deepseek/deepseek-v4-flash",
                [{"type": "text", "text": "hello"}],
                config,
            )

        self.assertEqual(expected, result)
        self.assertEqual(
            "deepseek/deepseek-v4-flash", call.await_args.kwargs["model_name"]
        )
        self.assertIs(client, call.await_args.kwargs["client"])
        self.assertEqual("MartLLM", call.await_args.kwargs["provider_name"])

    async def test_martllm_prefix_requires_credentials(self) -> None:
        self.generation_utils.martllm_client = None
        with self.assertRaisesRegex(RuntimeError, "MARTLLM_API_KEY"):
            await self.generation_utils.call_model_with_retry_async(
                "martllm/deepseek/deepseek-v4-flash",
                [],
                SimpleNamespace(),
            )


    async def test_martllm_image_prefix_routes_to_images_endpoint(self) -> None:
        generate = AsyncMock(
            return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="aW1n", url=None)])
        )
        self.generation_utils.martllm_client = SimpleNamespace(
            images=SimpleNamespace(generate=generate)
        )
        # An explicit martllm/ model wins over a configured OpenRouter client.
        self.generation_utils.openrouter_client = SimpleNamespace()

        result = await self.generation_utils.dispatch_image_generation(
            "martllm/venice/nano-banana-pro",
            prompt="unused when contents carry text",
            contents=[
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}},
                {"type": "text", "text": "Make the arrows thicker"},
            ],
            system_prompt="You draw academic figures.",
            temperature=1.0,
            aspect_ratio="21:9",
            image_size="2k",
            gemini_config_args={},
            max_attempts=1,
            retry_delay=0,
        )

        self.assertEqual(["aW1n"], result)
        kwargs = generate.await_args.kwargs
        self.assertEqual("venice/nano-banana-pro", kwargs["model"])
        self.assertEqual("You draw academic figures.\n\nMake the arrows thicker", kwargs["prompt"])
        self.assertEqual("b64_json", kwargs["response_format"])
        self.assertEqual(
            {
                "aspect_ratio": "21:9",
                "resolution": "2K",
                "input_images": ["data:image/jpeg;base64,QUJD"],
            },
            kwargs["extra_body"],
        )

    async def test_martllm_image_refusal_is_not_retried(self) -> None:
        refusal = Exception("model not found")
        refusal.status_code = 404
        generate = AsyncMock(side_effect=refusal)
        self.generation_utils.martllm_client = SimpleNamespace(
            images=SimpleNamespace(generate=generate)
        )

        result = await self.generation_utils.call_martllm_image_generation_with_retry_async(
            "venice/no-such-model",
            [{"type": "text", "text": "a diagram"}],
            {"aspect_ratio": "1:1", "image_size": "1k"},
            max_attempts=5,
            retry_delay=0,
        )

        self.assertEqual(["Error"], result)
        self.assertEqual(1, generate.await_count)

    async def test_martllm_image_prefix_requires_credentials(self) -> None:
        self.generation_utils.martllm_client = None
        with self.assertRaisesRegex(RuntimeError, "MARTLLM_API_KEY"):
            await self.generation_utils.dispatch_image_generation(
                "martllm/venice/nano-banana-pro",
                prompt="a diagram",
                contents=[],
                system_prompt="",
                temperature=1.0,
                aspect_ratio="1:1",
                image_size="1k",
                gemini_config_args={},
            )

if __name__ == "__main__":
    unittest.main()
