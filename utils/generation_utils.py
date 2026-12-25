# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Utility functions for interacting with Gemini and Claude APIs, image processing, and PDF handling.
"""

import json
import asyncio
import base64
from io import BytesIO
from functools import partial
from ast import literal_eval
from types import SimpleNamespace
from typing import List, Dict, Any

import httpx
import aiofiles
from PIL import Image
from google import genai
from google.genai import types
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

import os

import yaml
from pathlib import Path

# Load config
config_path = Path(__file__).parent.parent / "configs" / "model_config.yaml"
model_config = {}
if config_path.exists():
    with open(config_path, "r", encoding="utf-8-sig") as f:
        model_config = yaml.safe_load(f) or {}

def get_config_val(section, key, env_var, default=""):
    val = os.getenv(env_var)
    if not val and section in model_config:
        val = model_config[section].get(key)
    return val or default

# Initialize clients lazily or with robust defaults
gemini_client = None
anthropic_client = None
openai_client = None
openrouter_client = None
openrouter_api_key = ""
orcarouter_client = None
orcarouter_api_key = ""
atlascloud_client = None
api_route_client = None
runcrate_client = None
cloudgpu_client = None
teamorouter_client = None
llmtr_client = None
martllm_client = None
morse_client = None
aimlapi_client = None
worldrouter_client = None
nodecode_client = None
atlara_client = None
hopscotch_client = None
local_openai_client = None
ollama_client = None

OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434/v1"
_LOCAL_TEXT_PREFIXES = ("local/", "ollama/")


def _split_local_text_prefix(model_name: str):
    """Return (kind, model_id) for local/ or ollama/ names, else None."""
    stripped = (model_name or "").strip()
    lower = stripped.lower()
    for prefix in _LOCAL_TEXT_PREFIXES:
        if lower.startswith(prefix):
            return prefix[:-1], stripped[len(prefix) :].strip()
    return None


def is_local_openai_model_name(model_name: str) -> bool:
    """Return whether a model name targets a local text-only route."""
    return _split_local_text_prefix(model_name) is not None


def assert_not_local_openai_image_model(
    model_name: str, route_name: str = "image generation"
) -> None:
    """Reject local OpenAI-compatible text routes before image-provider dispatch."""
    if is_local_openai_model_name(model_name):
        raise ValueError(
            f"{model_name!r} uses a local OpenAI-compatible text route. "
            f"local/ and ollama/ prefixes are text-only and cannot be used for {route_name}. "
            "Set image_gen_model_name to a supported image-capable model."
        )


def _make_local_text_client(kind: str, *, require_base_url: bool):
    """Build an OpenAI-compatible client for a local text route.

    Startup only creates a client when a base URL is configured. ollama/ calls
    fall back to the local Ollama server when no override is set.
    """
    if kind == "ollama":
        base_url = get_config_val("base_urls", "ollama_base_url", "OLLAMA_BASE_URL", "")
        if not base_url:
            if not require_base_url:
                return None
            base_url = OLLAMA_DEFAULT_BASE_URL
        api_key = get_config_val("api_keys", "ollama_api_key", "OLLAMA_API_KEY", "") or "ollama"
    else:
        base_url = get_config_val(
            "base_urls", "local_openai_base_url", "LOCAL_OPENAI_BASE_URL", ""
        )
        if not base_url:
            if not require_base_url:
                return None
            raise RuntimeError(
                "Local OpenAI-compatible client is not initialized: missing base URL. "
                "Set LOCAL_OPENAI_BASE_URL or base_urls.local_openai_base_url "
                "in configs/model_config.yaml."
            )
        api_key = (
            get_config_val("api_keys", "local_openai_api_key", "LOCAL_OPENAI_API_KEY", "")
            or "local"
        )
    return AsyncOpenAI(base_url=base_url.rstrip("/"), api_key=api_key)


def _client_for_local_text(kind: str):
    """Reuse the initialized client, or build one for this text call."""
    global local_openai_client, ollama_client
    current = ollama_client if kind == "ollama" else local_openai_client
    if current is not None:
        return current
    client = _make_local_text_client(kind, require_base_url=True)
    if kind == "ollama":
        ollama_client = client
    else:
        local_openai_client = client
    return client


LITELLM_PREFIX = "litellm/"
# LiteLLM is optional and installed separately: it caps openai below 3.x, which
# would otherwise move every install off the openai release requirements.txt resolves.
LITELLM_REQUIREMENT = "litellm>=1.97.0,<1.106.0"
_LITELLM_DOWNLOAD_MAX_BYTES = 32 * 1024 * 1024
# LiteLLM exceptions that a retry cannot fix (bad key, bad request, unknown model).
_LITELLM_NON_RETRYABLE_ERRORS = frozenset(
    {
        "AuthenticationError",
        "BadRequestError",
        "ContentPolicyViolationError",
        "NotFoundError",
        "PermissionDeniedError",
        "UnsupportedParamsError",
    }
)


def _split_litellm_prefix(model_name: str):
    """Return the LiteLLM model id for litellm/<provider>/<model>, else None."""
    stripped = (model_name or "").strip()
    if not stripped.lower().startswith(LITELLM_PREFIX):
        return None
    actual_model = stripped[len(LITELLM_PREFIX) :].strip()
    if not actual_model:
        raise ValueError("LiteLLM model id cannot be empty")
    return actual_model


def _import_litellm():
    try:
        import litellm
    except ImportError as exc:
        raise RuntimeError(
            "litellm/ models need the LiteLLM SDK. Install it with "
            f'pip install "{LITELLM_REQUIREMENT}".'
        ) from exc
    # Failures are reported through the retry loops; keep LiteLLM's help banner out of the logs.
    litellm.suppress_debug_info = True
    return litellm


def _litellm_request_kwargs():
    """Optional key and base URL for every litellm/ call.

    Left unset, LiteLLM reads the upstream provider's own credentials from the
    environment (e.g. VERTEXAI_PROJECT, AWS_ACCESS_KEY_ID, AZURE_API_KEY).
    """
    kwargs = {"drop_params": True}
    api_key = get_config_val("api_keys", "litellm_api_key", "LITELLM_API_KEY", "")
    if api_key:
        kwargs["api_key"] = api_key
    base_url = get_config_val("base_urls", "litellm_base_url", "LITELLM_BASE_URL", "")
    if base_url:
        kwargs["api_base"] = base_url.rstrip("/")
    return kwargs


class _LiteLLMChatCompletions:
    def __init__(self, litellm_module):
        self._litellm = litellm_module

    async def create(self, **kwargs):
        return await self._litellm.acompletion(**kwargs, **_litellm_request_kwargs())


class _LiteLLMChatClient:
    """Exposes litellm.acompletion as client.chat.completions.create.

    This lets litellm/ text models reuse the shared OpenAI-compatible retry loop
    while LiteLLM translates the request for the upstream provider.
    """

    def __init__(self, litellm_module):
        self.chat = SimpleNamespace(completions=_LiteLLMChatCompletions(litellm_module))


def reinitialize_clients():
    """(Re)build all API clients from current env vars / config file.

    Called once at module load and can be called again at runtime
    (e.g. after the user sets new API keys via the Gradio UI).

    Returns a list of client names that were successfully initialized.
    """
    global gemini_client, anthropic_client, openai_client
    global openrouter_client, openrouter_api_key
    global orcarouter_client, orcarouter_api_key
    global atlascloud_client, api_route_client, runcrate_client, cloudgpu_client
    global teamorouter_client, llmtr_client, martllm_client, morse_client, aimlapi_client
    global worldrouter_client, nodecode_client, atlara_client, hopscotch_client
    global local_openai_client, ollama_client

    initialized = []

    api_key = get_config_val("api_keys", "google_api_key", "GOOGLE_API_KEY", "")
    if api_key:
        gemini_client = genai.Client(api_key=api_key)
        print("Initialized Gemini Client with API Key")
        initialized.append("Gemini")
    else:
        gemini_client = None

    key = get_config_val("api_keys", "anthropic_api_key", "ANTHROPIC_API_KEY", "")
    if key:
        anthropic_client = AsyncAnthropic(api_key=key)
        print("Initialized Anthropic Client with API Key")
        initialized.append("Anthropic")
    else:
        anthropic_client = None

    key = get_config_val("api_keys", "openai_api_key", "OPENAI_API_KEY", "")
    if key:
        openai_client = AsyncOpenAI(api_key=key)
        print("Initialized OpenAI Client with API Key")
        initialized.append("OpenAI")
    else:
        openai_client = None

    openrouter_api_key = get_config_val("api_keys", "openrouter_api_key", "OPENROUTER_API_KEY", "")
    if openrouter_api_key:
        openrouter_client = AsyncOpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=openrouter_api_key,
        )
        print("Initialized OpenRouter Client with API Key")
        initialized.append("OpenRouter")
    else:
        openrouter_client = None

    orcarouter_api_key = get_config_val("api_keys", "orcarouter_api_key", "ORCAROUTER_API_KEY", "")
    if orcarouter_api_key:
        orcarouter_client = AsyncOpenAI(
            base_url="https://api.orcarouter.ai/v1",
            api_key=orcarouter_api_key,
        )
        print("Initialized OrcaRouter Client with API Key")
        initialized.append("OrcaRouter")
    else:
        orcarouter_client = None

    atlascloud_api_key = get_config_val(
        "api_keys", "atlascloud_api_key", "ATLASCLOUD_API_KEY", ""
    )
    if atlascloud_api_key:
        atlascloud_base_url = get_config_val(
            "base_urls",
            "atlascloud_base_url",
            "ATLASCLOUD_BASE_URL",
            "https://api.atlascloud.ai/v1",
        )
        atlascloud_client = AsyncOpenAI(
            base_url=atlascloud_base_url.rstrip("/"),
            api_key=atlascloud_api_key,
        )
        print("Initialized Atlas Cloud Client with API Key")
        initialized.append("Atlas Cloud")
    else:
        atlascloud_client = None

    api_route_api_key = get_config_val(
        "api_keys", "api_route_api_key", "API_ROUTE_API_KEY", ""
    )
    if api_route_api_key:
        api_route_base_url = get_config_val(
            "base_urls",
            "api_route_base_url",
            "API_ROUTE_BASE_URL",
            "https://global.api-route.com/v1",
        )
        api_route_client = AsyncOpenAI(
            base_url=api_route_base_url.rstrip("/"),
            api_key=api_route_api_key,
        )
        print("Initialized API Route Client with API Key")
        initialized.append("API Route")
    else:
        api_route_client = None

    runcrate_api_key = get_config_val(
        "api_keys", "runcrate_api_key", "RUNCRATE_API_KEY", ""
    )
    if runcrate_api_key:
        runcrate_base_url = get_config_val(
            "base_urls",
            "runcrate_base_url",
            "RUNCRATE_BASE_URL",
            "https://api.runcrate.ai/v1",
        )
        runcrate_client = AsyncOpenAI(
            base_url=runcrate_base_url.rstrip("/"),
            api_key=runcrate_api_key,
        )
        print("Initialized Runcrate Client with API Key")
        initialized.append("Runcrate")
    else:
        runcrate_client = None

    cloudgpu_api_key = get_config_val(
        "api_keys", "cloudgpu_api_key", "CLOUDGPU_API_KEY", ""
    )
    if cloudgpu_api_key:
        cloudgpu_base_url = get_config_val(
            "base_urls",
            "cloudgpu_base_url",
            "CLOUDGPU_BASE_URL",
            "https://cloudgpu.app/v1",
        )
        cloudgpu_client = AsyncOpenAI(
            base_url=cloudgpu_base_url.rstrip("/"),
            api_key=cloudgpu_api_key,
        )
        print("Initialized CloudGPU Client with API Key")
        initialized.append("CloudGPU")
    else:
        cloudgpu_client = None

    teamorouter_api_key = get_config_val(
        "api_keys", "teamorouter_api_key", "TEAMOROUTER_API_KEY", ""
    )
    if teamorouter_api_key:
        teamorouter_base_url = get_config_val(
            "base_urls",
            "teamorouter_base_url",
            "TEAMOROUTER_BASE_URL",
            "https://api.teamorouter.com/v1",
        )
        teamorouter_client = AsyncOpenAI(
            base_url=teamorouter_base_url.rstrip("/"),
            api_key=teamorouter_api_key,
        )
        print("Initialized TeamoRouter Client with API Key")
        initialized.append("TeamoRouter")
    else:
        teamorouter_client = None

    llmtr_api_key = get_config_val(
        "api_keys", "llmtr_api_key", "LLMTR_API_KEY", ""
    )
    if llmtr_api_key:
        llmtr_base_url = get_config_val(
            "base_urls",
            "llmtr_base_url",
            "LLMTR_BASE_URL",
            "https://llmtr.com/v1",
        )
        llmtr_client = AsyncOpenAI(
            base_url=llmtr_base_url.rstrip("/"),
            api_key=llmtr_api_key,
        )
        print("Initialized LLMTR Client with API Key")
        initialized.append("LLMTR")
    else:
        llmtr_client = None

    martllm_api_key = get_config_val(
        "api_keys", "martllm_api_key", "MARTLLM_API_KEY", ""
    )
    if martllm_api_key:
        martllm_base_url = get_config_val(
            "base_urls",
            "martllm_base_url",
            "MARTLLM_BASE_URL",
            "https://api.martllm.com/v1",
        )
        martllm_client = AsyncOpenAI(
            base_url=martllm_base_url.rstrip("/"),
            api_key=martllm_api_key,
        )
        print("Initialized MartLLM Client with API Key")
        initialized.append("MartLLM")
    else:
        martllm_client = None

    morse_api_key = get_config_val(
        "api_keys", "morse_api_key", "MORSE_API_KEY", ""
    )
    if morse_api_key:
        morse_base_url = get_config_val(
            "base_urls",
            "morse_base_url",
            "MORSE_BASE_URL",
            "https://inference.trymorse.ai/v1",
        )
        morse_client = AsyncOpenAI(
            base_url=morse_base_url.rstrip("/"),
            api_key=morse_api_key,
        )
        print("Initialized Morse Client with API Key")
        initialized.append("Morse")
    else:
        morse_client = None

    aimlapi_api_key = get_config_val(
        "api_keys", "aimlapi_api_key", "AIMLAPI_API_KEY", ""
    )
    if aimlapi_api_key:
        aimlapi_base_url = get_config_val(
            "base_urls",
            "aimlapi_base_url",
            "AIMLAPI_BASE_URL",
            "https://api.aimlapi.com/v1",
        )
        aimlapi_client = AsyncOpenAI(
            base_url=aimlapi_base_url.rstrip("/"),
            api_key=aimlapi_api_key,
        )
        print("Initialized AI/ML API Client with API Key")
        initialized.append("AI/ML API")
    else:
        aimlapi_client = None

    worldrouter_api_key = get_config_val(
        "api_keys", "worldrouter_api_key", "WORLDROUTER_API_KEY", ""
    )
    if worldrouter_api_key:
        worldrouter_base_url = get_config_val(
            "base_urls",
            "worldrouter_base_url",
            "WORLDROUTER_BASE_URL",
            "https://inference-api.worldrouter.ai/v1",
        )
        worldrouter_client = AsyncOpenAI(
            base_url=worldrouter_base_url.rstrip("/"),
            api_key=worldrouter_api_key,
        )
        print("Initialized WorldRouter Client with API Key")
        initialized.append("WorldRouter")
    else:
        worldrouter_client = None

    nodecode_api_key = get_config_val(
        "api_keys", "nodecode_api_key", "NODECODE_API_KEY", ""
    )
    if nodecode_api_key:
        nodecode_base_url = get_config_val(
            "base_urls",
            "nodecode_base_url",
            "NODECODE_BASE_URL",
            "https://api.nodecode.ai/v1",
        )
        nodecode_client = AsyncOpenAI(
            base_url=nodecode_base_url.rstrip("/"),
            api_key=nodecode_api_key,
        )
        print("Initialized Nodecode Client with API Key")
        initialized.append("Nodecode")
    else:
        nodecode_client = None

    atlara_api_key = get_config_val(
        "api_keys", "atlara_api_key", "ATLARA_API_KEY", ""
    )
    if atlara_api_key:
        atlara_base_url = get_config_val(
            "base_urls",
            "atlara_base_url",
            "ATLARA_BASE_URL",
            "https://api.atlara.ai/v1",
        )
        atlara_client = AsyncOpenAI(
            base_url=atlara_base_url.rstrip("/"),
            api_key=atlara_api_key,
        )
        print("Initialized Atlara Client with API Key")
        initialized.append("Atlara")
    else:
        atlara_client = None

    hopscotch_api_key = get_config_val(
        "api_keys", "hopscotch_api_key", "HOPSCOTCH_API_KEY", ""
    )
    if hopscotch_api_key:
        hopscotch_base_url = get_config_val(
            "base_urls",
            "hopscotch_base_url",
            "HOPSCOTCH_BASE_URL",
            "https://api.hopscotchlabs.ai/v1",
        )
        hopscotch_client = AsyncOpenAI(
            base_url=hopscotch_base_url.rstrip("/"),
            api_key=hopscotch_api_key,
        )
        print("Initialized Hopscotch Client with API Key")
        initialized.append("Hopscotch")
    else:
        hopscotch_client = None

    local_openai_client = _make_local_text_client("local", require_base_url=False)
    if local_openai_client is not None:
        print("Initialized Local OpenAI-compatible Client")
        initialized.append("Local OpenAI-compatible")

    ollama_client = _make_local_text_client("ollama", require_base_url=False)
    if ollama_client is not None:
        print("Initialized Ollama Client")
        initialized.append("Ollama")

    return initialized


# Run once at import time (preserves original behaviour)
reinitialize_clients()



def _convert_to_gemini_parts(contents: List[Dict[str, Any]]) -> List[types.Part]:
    """
    Convert a generic content list to a list of Gemini's genai.types.Part objects.
    """
    gemini_parts = []
    for item in contents:
        if item.get("type") == "text":
            gemini_parts.append(types.Part.from_text(text=item["text"]))
        elif item.get("type") == "image":
            source = item.get("source", {})
            if source.get("type") == "base64":
                gemini_parts.append(
                    types.Part.from_bytes(
                        data=base64.b64decode(source["data"]),
                        mime_type=source["media_type"],
                    )
                )
            elif "image_base64" in item:
                # Shorthand format used by planner_agent
                gemini_parts.append(
                    types.Part.from_bytes(
                        data=base64.b64decode(item["image_base64"]),
                        mime_type="image/jpeg",
                    )
                )
    return gemini_parts


async def call_gemini_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=5, error_context=""
):
    """
    ASYNC: Call Gemini API with asynchronous retry logic.
    """
    if gemini_client is None:
        raise RuntimeError(
            "Gemini client was not initialized: missing Google API key. "
            "Please set GOOGLE_API_KEY in environment, or configure api_keys.google_api_key in configs/model_config.yaml."
        )

    result_list = []
    target_candidate_count = config.candidate_count
    # Gemini API max candidate count is 8. We will call multiple times if needed.
    if config.candidate_count > 8:
        config.candidate_count = 8

    current_contents = contents
    for attempt in range(max_attempts):
        try:
            # Use global client
            client = gemini_client

            # Convert generic content list to Gemini's format right before the API call
            gemini_contents = _convert_to_gemini_parts(current_contents)
            response = await client.aio.models.generate_content(
                model=model_name, contents=gemini_contents, config=config
            )

            # If we are using Image Generation models to generate images
            if (
                "nanoviz" in model_name
                or "image" in model_name
            ):
                raw_response_list = []
                if not response.candidates or not response.candidates[0].content.parts:
                    print(
                        f"[Warning]: Failed to generate image, retrying in {retry_delay} seconds..."
                    )
                    await asyncio.sleep(retry_delay)
                    continue

                # In this mode, we can only have one candidate
                for part in response.candidates[0].content.parts:
                    if part.inline_data:
                        # Append base64 encoded image data to raw_response_list
                        raw_response_list.append(
                            base64.b64encode(part.inline_data.data).decode("utf-8")
                        )
                        break

            # Otherwise, for text generation models
            else:
                raw_response_list = [
                    part.text
                    for candidate in response.candidates
                    for part in candidate.content.parts
                    if part.text is not None
                ]
            result_list.extend([r for r in raw_response_list if r and r.strip() != ""])
            if len(result_list) >= target_candidate_count:
                result_list = result_list[:target_candidate_count]
                break

        except Exception as e:
            context_msg = f" for {error_context}" if error_context else ""
            
            # Exponential backoff (capped at 30s)
            current_delay = min(retry_delay * (2 ** attempt), 30)
            
            print(
                f"Attempt {attempt + 1} for model {model_name} failed{context_msg}: {e}. Retrying in {current_delay} seconds..."
            )

            if attempt < max_attempts - 1:
                await asyncio.sleep(current_delay)
            else:
                print(f"Error: All {max_attempts} attempts failed{context_msg}")
                result_list = ["Error"] * target_candidate_count

    if len(result_list) < target_candidate_count:
        result_list.extend(["Error"] * (target_candidate_count - len(result_list)))
    return result_list

def _convert_to_claude_format(contents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Converts the generic content list to Claude's API format.
    Currently, the formats are identical, so this acts as a pass-through
    for architectural consistency and future-proofing.

    Claude API's format:
    [
        {"type": "text", "text": "some text"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "..."}},
        ...
    ]
    """
    return contents


def _convert_to_openai_format(contents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Converts the generic content list (Claude format) to OpenAI's API format.
    
    Claude format:
    [
        {"type": "text", "text": "some text"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "..."}},
        ...
    ]
    
    OpenAI format:
    [
        {"type": "text", "text": "some text"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}},
        ...
    ]
    """
    openai_contents = []
    for item in contents:
        if item.get("type") == "text":
            openai_contents.append({"type": "text", "text": item["text"]})
        elif item.get("type") == "image":
            source = item.get("source", {})
            if source.get("type") == "base64":
                media_type = source.get("media_type", "image/jpeg")
                data = source.get("data", "")
                data_url = f"data:{media_type};base64,{data}"
                openai_contents.append({
                    "type": "image_url",
                    "image_url": {"url": data_url}
                })
            elif "image_base64" in item:
                # Shorthand format used by planner_agent
                data_url = f"data:image/jpeg;base64,{item['image_base64']}"
                openai_contents.append({
                    "type": "image_url",
                    "image_url": {"url": data_url}
                })
    return openai_contents


async def call_claude_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Call Claude API with asynchronous retry logic.
    This version efficiently handles input size errors by validating and modifying
    the content list once before generating all candidates.
    """
    system_prompt = config["system_prompt"]
    temperature = config["temperature"]
    candidate_num = config["candidate_num"]
    max_output_tokens = config["max_output_tokens"]
    response_text_list = []

    # --- Preparation Phase ---
    # Convert to the Claude-specific format and perform an initial optimistic resize.
    current_contents = contents

    # --- Validation and Remediation Phase ---
    # We loop until we get a single successful response, proving the input is valid.
    # Note that this check is required because Claude only has 128k / 256k context windows.
    # For Gemini series that support 1M, we do not need this step.
    is_input_valid = False
    for attempt in range(max_attempts):
        try:
            claude_contents = _convert_to_claude_format(current_contents)
            # Attempt to generate the very first candidate.
            first_response = await anthropic_client.messages.create(
                model=model_name,
                max_tokens=max_output_tokens,
                temperature=temperature,
                messages=[{"role": "user", "content": claude_contents}],
                system=system_prompt,
            )
            response_text_list.append(first_response.content[0].text)
            is_input_valid = True
            break

        except Exception as e:
            error_str = str(e).lower()
            context_msg = f" for {error_context}" if error_context else ""
            print(
                f"Validation attempt {attempt + 1} failed{context_msg}: {error_str}. Retrying in {retry_delay} seconds..."
            )
            if attempt < max_attempts - 1:
                await asyncio.sleep(retry_delay)

    # --- Sampling Phase ---
    if not is_input_valid:
        print(
            f"Error: All {max_attempts} attempts failed to validate the input{context_msg}. Returning errors."
        )
        return ["Error"] * candidate_num

    # We already have 1 successful candidate, now generate the rest.
    remaining_candidates = candidate_num - 1
    if remaining_candidates > 0:
        print(
            f"Input validated. Now generating remaining {remaining_candidates} candidates..."
        )
        valid_claude_contents = _convert_to_claude_format(current_contents)
        tasks = [
            anthropic_client.messages.create(
                model=model_name,
                max_tokens=max_output_tokens,
                temperature=temperature,
                messages=[
                    {"role": "user", "content": valid_claude_contents}
                ],
                system=system_prompt,
            )
            for _ in range(remaining_candidates)
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                print(f"Error generating a subsequent candidate: {res}")
                response_text_list.append("Error")
            else:
                response_text_list.append(res.content[0].text)

    return response_text_list


async def _openai_compatible_chat_with_retry(
    *,
    client,
    provider_name,
    model_name,
    contents,
    config,
    max_attempts,
    retry_delay,
    error_context,
    token_param,
    log_style,
):
    """Shared chat.completions retry loop for OpenAI-compatible providers.

    ``log_style="validation"`` matches the original OpenAI function (fixed
    delay, validation wording). ``log_style="provider"`` matches OpenRouter
    and OrcaRouter (exponential backoff capped at 60s, provider wording).
    Empty-content retries stay on the fixed delay for both styles.
    """
    system_prompt = config["system_prompt"]
    temperature = config["temperature"]
    candidate_num = config["candidate_num"]
    token_limit = config["max_completion_tokens"]
    response_text_list = []

    is_input_valid = False
    for attempt in range(max_attempts):
        try:
            openai_contents = _convert_to_openai_format(contents)
            first_response = await client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": openai_contents},
                ],
                temperature=temperature,
                **{token_param: token_limit},
            )
            content = first_response.choices[0].message.content or ""
            if not content.strip():
                print(f"{provider_name} returned empty content, retrying...")
                if attempt < max_attempts - 1:
                    await asyncio.sleep(retry_delay)
                continue
            response_text_list.append(content)
            is_input_valid = True
            break

        except Exception as e:
            error_str = str(e).lower()
            context_msg = f" for {error_context}" if error_context else ""
            if log_style == "provider":
                current_delay = min(retry_delay * (2 ** attempt), 60)
                print(
                    f"{provider_name} attempt {attempt + 1} failed{context_msg}: {error_str}. "
                    f"Retrying in {current_delay}s..."
                )
                if attempt < max_attempts - 1:
                    await asyncio.sleep(current_delay)
            else:
                print(
                    f"Validation attempt {attempt + 1} failed{context_msg}: {error_str}. Retrying in {retry_delay} seconds..."
                )
                if attempt < max_attempts - 1:
                    await asyncio.sleep(retry_delay)

    if not is_input_valid:
        if log_style == "provider":
            context_msg = f" for {error_context}" if error_context else ""
            print(f"Error: All {max_attempts} {provider_name} attempts failed{context_msg}.")
        else:
            # context_msg is set only on the exception path, matching the
            # previous OpenAI function when every attempt failed that way.
            print(
                f"Error: All {max_attempts} attempts failed to validate the input{context_msg}. Returning errors."
            )
        return ["Error"] * candidate_num

    remaining_candidates = candidate_num - 1
    if remaining_candidates > 0:
        if log_style != "provider":
            print(
                f"Input validated. Now generating remaining {remaining_candidates} candidates..."
            )
        valid_openai_contents = _convert_to_openai_format(contents)
        tasks = [
            client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": valid_openai_contents},
                ],
                temperature=temperature,
                **{token_param: token_limit},
            )
            for _ in range(remaining_candidates)
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                if log_style == "provider":
                    print(f"Error generating a subsequent {provider_name} candidate: {res}")
                else:
                    print(f"Error generating a subsequent candidate: {res}")
                response_text_list.append("Error")
            else:
                response_text_list.append(res.choices[0].message.content or "Error")

    return response_text_list


async def call_openai_with_retry_async(
    model_name,
    contents,
    config,
    max_attempts=5,
    retry_delay=30,
    error_context="",
    client=None,
    provider_name="OpenAI",
):
    """
    ASYNC: Call OpenAI API with asynchronous retry logic.
    This follows the same pattern as Claude's implementation.
    """
    client = client or openai_client
    if client is None:
        raise RuntimeError(f"{provider_name} client is not initialized")

    # Ollama's OpenAI-compatible API ignores max_completion_tokens.
    token_param = (
        "max_tokens"
        if provider_name in ("Local OpenAI-compatible", "Ollama")
        else "max_completion_tokens"
    )
    return await _openai_compatible_chat_with_retry(
        client=client,
        provider_name=provider_name,
        model_name=model_name,
        contents=contents,
        config=config,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
        token_param=token_param,
        log_style="validation",
    )


async def call_openai_image_generation_with_retry_async(
    model_name, prompt, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Call OpenAI Image Generation API (GPT-Image) with asynchronous retry logic.
    """
    size = config.get("size", "1536x1024")
    quality = config.get("quality", "high")
    background = config.get("background", "opaque")
    output_format = config.get("output_format", "png")
    
    # Base parameters for all models
    gen_params = {
        "model": model_name,
        "prompt": prompt,
        "n": 1,
        "size": size,
    }
    
    # Add GPT-Image specific parameters
    gen_params.update({
        "quality": quality,
        "background": background,
        "output_format": output_format,
    })

    for attempt in range(max_attempts):
        try:
            response = await openai_client.images.generate(**gen_params)
            
            # OpenAI images.generate returns a list of images in response.data
            if response.data and response.data[0].b64_json:
                return [response.data[0].b64_json]
            else:
                print(f"[Warning]: Failed to generate image via OpenAI, no data returned.")
                if attempt < max_attempts - 1:
                    await asyncio.sleep(retry_delay)
                continue

        except Exception as e:
            context_msg = f" for {error_context}" if error_context else ""
            print(
                f"Attempt {attempt + 1} for OpenAI image generation model {model_name} failed{context_msg}: {e}. Retrying in {retry_delay} seconds..."
            )

            if attempt < max_attempts - 1:
                await asyncio.sleep(retry_delay)
            else:
                print(f"Error: All {max_attempts} attempts failed{context_msg}")
                return ["Error"]

    return ["Error"]


def _qualify_slash_model_id(model_name: str) -> str:
    """Prefix bare Gemini model names with ``google/``.

    Router-style APIs require ids like ``google/gemini-3-pro-preview``.
    Names that already contain ``/`` are left alone, as are non-Gemini names.
    """
    if "/" in model_name:
        return model_name
    if model_name.startswith("gemini"):
        return f"google/{model_name}"
    return model_name


def _to_orcarouter_model_id(model_name: str) -> str:
    """Convert a bare model name to OrcaRouter format (provider/model).

    OrcaRouter requires model IDs like 'google/gemini-3-pro-preview'.
    If the name already contains '/', assume it's already qualified.
    Otherwise, prefix with 'google/' for Gemini models.
    """
    return _qualify_slash_model_id(model_name)


def _to_openrouter_model_id(model_name: str) -> str:
    """Convert a bare model name to OpenRouter format (provider/model).

    OpenRouter requires model IDs like 'google/gemini-3-pro-preview'.
    If the name already contains '/', assume it's already qualified.
    Otherwise, prefix with 'google/' for Gemini models.
    """
    return _qualify_slash_model_id(model_name)


async def _call_router_text_with_retry_async(
    *,
    provider_name,
    client,
    missing_key_message,
    qualify_model_id,
    model_name,
    contents,
    config,
    max_attempts,
    retry_delay,
    error_context,
):
    if client is None:
        raise RuntimeError(missing_key_message)
    return await _openai_compatible_chat_with_retry(
        client=client,
        provider_name=provider_name,
        model_name=qualify_model_id(model_name),
        contents=contents,
        config=config,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
        token_param="max_completion_tokens",
        log_style="provider",
    )


async def call_openrouter_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Call OpenRouter API (OpenAI-compatible) with asynchronous retry logic.
    """
    return await _call_router_text_with_retry_async(
        provider_name="OpenRouter",
        client=openrouter_client,
        missing_key_message=(
            "OpenRouter client was not initialized: missing API key. "
            "Please set OPENROUTER_API_KEY in environment, or configure "
            "api_keys.openrouter_api_key in configs/model_config.yaml."
        ),
        qualify_model_id=_to_openrouter_model_id,
        model_name=model_name,
        contents=contents,
        config=config,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
    )


async def call_orcarouter_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Call OrcaRouter API (OpenAI-compatible) with asynchronous retry logic.
    """
    return await _call_router_text_with_retry_async(
        provider_name="OrcaRouter",
        client=orcarouter_client,
        missing_key_message=(
            "OrcaRouter client was not initialized: missing API key. "
            "Please set ORCAROUTER_API_KEY in environment, or configure "
            "api_keys.orcarouter_api_key in configs/model_config.yaml."
        ),
        qualify_model_id=_to_orcarouter_model_id,
        model_name=model_name,
        contents=contents,
        config=config,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
    )


def _image_b64_from_router_message(message: Dict[str, Any]):
    """Pull the first base64 image out of a router chat response message."""
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and "inline_data" in part:
                b64_data = part["inline_data"].get("data", "")
                if b64_data:
                    return b64_data

    images = message.get("images")
    if images and len(images) > 0:
        img_item = images[0]
        if isinstance(img_item, dict):
            data_url = img_item.get("image_url", {}).get("url", "")
        else:
            data_url = str(img_item)
        if "," in data_url:
            b64_data = data_url.split(",", 1)[1]
        else:
            b64_data = data_url
        if b64_data:
            return b64_data

    if isinstance(content, str) and content.startswith("data:image"):
        if "," in content:
            b64_data = content.split(",", 1)[1]
            if b64_data:
                return b64_data
    return None


async def _router_image_generation_with_retry(
    *,
    provider_name,
    api_key,
    endpoint,
    model_name,
    contents,
    config,
    max_attempts,
    retry_delay,
    error_context,
):
    """POST a router-style image chat completion and return base64 images.

    OpenRouter and OrcaRouter share this path, including the direct httpx POST
    (the OpenAI SDK's extra_body handling drops the model field).
    """
    system_prompt = config.get("system_prompt", "")
    temperature = config.get("temperature", 1.0)
    aspect_ratio = config.get("aspect_ratio", "1:1")
    image_size = config.get("image_size", "1k")
    openai_contents = _convert_to_openai_format(contents)

    image_config = {}
    if aspect_ratio:
        image_config["aspect_ratio"] = aspect_ratio
    if image_size:
        image_config["image_size"] = image_size

    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": openai_contents},
        ],
        "temperature": temperature,
        "modalities": ["image", "text"],
    }
    if image_config:
        payload["image_config"] = image_config

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    for attempt in range(max_attempts):
        try:
            async with httpx.AsyncClient(timeout=300) as client:
                resp = await client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

            choices = data.get("choices", [])
            if not choices:
                print(
                    f"[Warning]: {provider_name} image generation returned no choices, retrying..."
                )
                if attempt < max_attempts - 1:
                    await asyncio.sleep(retry_delay)
                continue

            b64_data = _image_b64_from_router_message(choices[0].get("message", {}))
            if b64_data:
                return [b64_data]

            print(
                f"[Warning]: {provider_name} image generation returned no images, retrying..."
            )
            if attempt < max_attempts - 1:
                await asyncio.sleep(retry_delay)
            continue

        except httpx.HTTPStatusError as e:
            context_msg = f" for {error_context}" if error_context else ""
            current_delay = min(retry_delay * (2 ** attempt), 60)
            print(
                f"{provider_name} image gen attempt {attempt + 1} failed{context_msg}: "
                f"HTTP {e.response.status_code} - {e.response.text}. "
                f"Retrying in {current_delay}s..."
            )
            if attempt < max_attempts - 1:
                await asyncio.sleep(current_delay)
            else:
                print(f"Error: All {max_attempts} attempts failed{context_msg}")
                return ["Error"]
        except Exception as e:
            context_msg = f" for {error_context}" if error_context else ""
            current_delay = min(retry_delay * (2 ** attempt), 60)
            print(
                f"{provider_name} image gen attempt {attempt + 1} failed{context_msg}: {e}. "
                f"Retrying in {current_delay}s..."
            )
            if attempt < max_attempts - 1:
                await asyncio.sleep(current_delay)
            else:
                print(f"Error: All {max_attempts} attempts failed{context_msg}")
                return ["Error"]

    return ["Error"]


async def call_openrouter_image_generation_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Call OpenRouter image generation via direct httpx POST to avoid
    openai SDK issues with extra_body dropping the model field.
    Images are returned in choices[0].message.content as inline_data or
    in choices[0].message.images as data URLs.
    """
    if not openrouter_api_key:
        raise RuntimeError(
            "OpenRouter client was not initialized: missing API key."
        )
    return await _router_image_generation_with_retry(
        provider_name="OpenRouter",
        api_key=openrouter_api_key,
        endpoint="https://openrouter.ai/api/v1/chat/completions",
        model_name=_to_openrouter_model_id(model_name),
        contents=contents,
        config=config,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
    )


async def call_orcarouter_image_generation_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Call OrcaRouter image generation via direct httpx POST to avoid
    openai SDK issues with extra_body dropping the model field.
    Images are returned in choices[0].message.content as inline_data or
    in choices[0].message.images as data URLs.
    """
    if not orcarouter_api_key:
        raise RuntimeError(
            "OrcaRouter client was not initialized: missing API key."
        )
    return await _router_image_generation_with_retry(
        provider_name="OrcaRouter",
        api_key=orcarouter_api_key,
        endpoint="https://api.orcarouter.ai/v1/chat/completions",
        model_name=_to_orcarouter_model_id(model_name),
        contents=contents,
        config=config,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
    )


MARTLLM_PREFIX = "martllm/"
# A request MartLLM refuses (bad model id, unknown option, no key, no balance)
# fails the same way on every retry, so it is not retried.
_MARTLLM_NON_RETRYABLE_STATUS = frozenset({400, 401, 402, 403, 404, 422})


def _split_martllm_image_model(model_name: str):
    """Return the MartLLM model id for martllm/<maker>/<model>, else None."""
    stripped = (model_name or "").strip()
    if not stripped.lower().startswith(MARTLLM_PREFIX):
        return None
    actual_model = stripped[len(MARTLLM_PREFIX) :].strip()
    if not actual_model:
        raise ValueError("MartLLM model id cannot be empty")
    return actual_model


def _martllm_image_request(model_name, contents, config):
    """Build one POST /v1/images/generations body from the shared content list.

    Text parts become the prompt (after the system prompt, as the router path
    sends both); base64 pictures go in ``input_images`` as data URIs, so the
    polish step edits the picture it was given.
    """
    texts = []
    pictures = []
    for part in _convert_to_openai_format(contents or []):
        if part.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
        elif part.get("type") == "image_url":
            url = part.get("image_url", {}).get("url")
            if url:
                pictures.append(url)
    prompt = "\n\n".join(texts) or config.get("prompt", "")
    system_prompt = config.get("system_prompt", "")
    if system_prompt:
        prompt = f"{system_prompt}\n\n{prompt}" if prompt else system_prompt

    body = {
        "model": model_name,
        "prompt": prompt,
        "n": 1,
        "response_format": "b64_json",
    }
    if config.get("aspect_ratio"):
        body["aspect_ratio"] = config["aspect_ratio"]
    if config.get("image_size"):
        body["resolution"] = str(config["image_size"]).upper()
    if pictures:
        body["input_images"] = pictures
    return body


async def _martllm_image_b64(item, client):
    """Return the picture of one ``data`` item as base64."""
    b64_data = getattr(item, "b64_json", None)
    if b64_data:
        return b64_data
    url = getattr(item, "url", None) or ""
    if url.startswith("data:image"):
        return url.split(",", 1)[1] if "," in url else None
    if not url.startswith("https://"):
        return None
    # Finished-file links on the API host need the key; never send it elsewhere.
    headers = {}
    if httpx.URL(url).host == httpx.URL(str(client.base_url)).host:
        headers["Authorization"] = f"Bearer {client.api_key}"
    async with httpx.AsyncClient(timeout=300, follow_redirects=True) as http:
        resp = await http.get(url, headers=headers)
    resp.raise_for_status()
    return base64.b64encode(resp.content).decode("ascii")


async def call_martllm_image_generation_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Make one picture with MartLLM's POST /v1/images/generations.

    ``model_name`` is the MartLLM model id without the ``martllm/`` prefix,
    e.g. ``venice/nano-banana-pro``. ``aspect_ratio`` and ``image_size``
    (1k/2k/4k) are sent as the model's ``aspect_ratio`` and ``resolution``.
    """
    if martllm_client is None:
        raise RuntimeError(
            "MartLLM client is not initialized. Set MARTLLM_API_KEY "
            "or configure api_keys.martllm_api_key."
        )
    body = _martllm_image_request(model_name, contents, config)
    extra_body = {k: v for k, v in body.items() if k not in ("model", "prompt", "n", "response_format")}
    context_msg = f" for {error_context}" if error_context else ""

    for attempt in range(max_attempts):
        try:
            response = await martllm_client.images.generate(
                model=body["model"],
                prompt=body["prompt"],
                n=1,
                response_format="b64_json",
                extra_body=extra_body,
            )
            if response.data:
                b64_data = await _martllm_image_b64(response.data[0], martllm_client)
                if b64_data:
                    return [b64_data]
            print(f"[Warning]: MartLLM image generation returned no image{context_msg}, retrying...")
        except Exception as e:
            status = getattr(e, "status_code", None)
            if status in _MARTLLM_NON_RETRYABLE_STATUS:
                print(f"Error: MartLLM refused image model {model_name}{context_msg}: {e}")
                return ["Error"]
            print(
                f"MartLLM image gen attempt {attempt + 1} for {model_name} failed{context_msg}: {e}."
            )
        if attempt < max_attempts - 1:
            await asyncio.sleep(min(retry_delay * (2 ** attempt), 60))

    print(f"Error: All {max_attempts} attempts failed{context_msg}")
    return ["Error"]


def _litellm_is_gemini_image_model(model_name: str) -> bool:
    """Gemini image models (AI Studio or Vertex AI) take a native imageConfig.

    Mirrors LiteLLM's own check, which looks for "gemini" in the model id after
    the provider prefix.
    """
    return "gemini" in model_name.split("/", 1)[-1].lower()


def _openai_image_size_for_ratio(aspect_ratio: str) -> str:
    """Closest OpenAI-style size (GPT Image accepts these three) for a W:H ratio."""
    try:
        width, height = (float(part) for part in str(aspect_ratio).split(":", 1))
        ratio = width / height
    except (TypeError, ValueError, ZeroDivisionError):
        return "1024x1024"
    if ratio > 1.1:
        return "1536x1024"
    if ratio < 0.9:
        return "1024x1536"
    return "1024x1024"


def _split_image_contents(contents: List[Dict[str, Any]]):
    """Return (prompt text, list of input image bytes) from a generic content list."""
    texts = []
    images = []
    for item in contents:
        if item.get("type") == "text":
            texts.append(item.get("text", ""))
        elif item.get("type") == "image":
            source = item.get("source", {})
            data = source.get("data") if source.get("type") == "base64" else item.get("image_base64")
            if data:
                images.append(base64.b64decode(data))
    return "\n\n".join(text for text in texts if text), images


async def _litellm_image_b64(item) -> str | None:
    """Base64 image from one LiteLLM ImageResponse item (b64_json or URL)."""
    b64_data = getattr(item, "b64_json", None)
    if b64_data:
        return b64_data
    url = getattr(item, "url", None)
    if not url:
        return None
    if url.startswith("data:image"):
        return url.split(",", 1)[1] if "," in url else None
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            buffer = bytearray()
            async for chunk in resp.aiter_bytes():
                buffer.extend(chunk)
                if len(buffer) > _LITELLM_DOWNLOAD_MAX_BYTES:
                    raise RuntimeError(
                        f"LiteLLM image exceeds the {_LITELLM_DOWNLOAD_MAX_BYTES} byte limit"
                    )
    return base64.b64encode(bytes(buffer)).decode("utf-8")


async def call_litellm_image_generation_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=30, error_context=""
):
    """
    ASYNC: Generate one image through the LiteLLM SDK for litellm/<provider>/<model>.

    Text-only contents use litellm.aimage_generation; contents with an input
    image (polish, refine) use litellm.aimage_edit. Gemini image models get the
    aspect ratio and resolution tier as a native imageConfig; other models get
    the closest OpenAI-style size. Errors a retry cannot fix fail fast.
    """
    litellm = _import_litellm()
    actual_model = _split_litellm_prefix(model_name) or model_name
    prompt, images = _split_image_contents(contents)
    system_prompt = config.get("system_prompt", "")
    if system_prompt:
        prompt = f"{system_prompt}\n\n{prompt}" if prompt else system_prompt

    # No "n": one image is every provider's default, and some (Gemini image edits) reject the field.
    request = {"model": actual_model, "prompt": prompt, **_litellm_request_kwargs()}
    aspect_ratio = config.get("aspect_ratio")
    image_size = config.get("image_size")
    if _litellm_is_gemini_image_model(actual_model):
        image_config = {}
        if aspect_ratio:
            image_config["aspectRatio"] = aspect_ratio
        if image_size:
            image_config["imageSize"] = str(image_size).upper()
        if image_config:
            request["imageConfig"] = image_config
    else:
        request["size"] = _openai_image_size_for_ratio(aspect_ratio or "1:1")

    context_msg = f" for {error_context}" if error_context else ""
    for attempt in range(max_attempts):
        try:
            if images:
                response = await litellm.aimage_edit(
                    image=images if len(images) > 1 else images[0], **request
                )
            else:
                response = await litellm.aimage_generation(**request)

            for item in getattr(response, "data", None) or []:
                b64_data = await _litellm_image_b64(item)
                if b64_data:
                    return [b64_data]

            print(f"[Warning]: LiteLLM image generation returned no images{context_msg}, retrying...")
            if attempt < max_attempts - 1:
                await asyncio.sleep(retry_delay)

        except Exception as e:
            if type(e).__name__ in _LITELLM_NON_RETRYABLE_ERRORS:
                print(f"LiteLLM image generation failed{context_msg}: {e}. Not retrying.")
                return ["Error"]
            current_delay = min(retry_delay * (2 ** attempt), 60)
            print(
                f"LiteLLM image gen attempt {attempt + 1} failed{context_msg}: {e}. "
                f"Retrying in {current_delay}s..."
            )
            if attempt < max_attempts - 1:
                await asyncio.sleep(current_delay)

    print(f"Error: All {max_attempts} LiteLLM image attempts failed{context_msg}")
    return ["Error"]


async def refine_image_with_litellm(image_model, image_b64, edit_prompt, aspect_ratio, image_size):
    """Refine path shared by app.py and demo.py for a litellm/ image model.

    Returns (image_bytes, message), or (None, error message) on failure.
    """
    contents = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64}},
        {"type": "text", "text": edit_prompt},
    ]
    config = {"system_prompt": "", "aspect_ratio": aspect_ratio, "image_size": image_size}
    try:
        result = await call_litellm_image_generation_with_retry_async(
            model_name=image_model,
            contents=contents,
            config=config,
            max_attempts=3,
            retry_delay=10,
            error_context="refine_image",
        )
    except Exception as e:
        return None, f"Error: LiteLLM refine failed: {e}"
    if result and result[0] != "Error":
        return base64.b64decode(result[0]), "Image refined successfully! (via LiteLLM)"
    return None, "Error: LiteLLM refine returned no image."

async def dispatch_image_generation(
    model_name,
    *,
    prompt,
    contents,
    system_prompt,
    temperature,
    aspect_ratio,
    image_size,
    gemini_config_args,
    include_gpt_image=True,
    include_orcarouter=True,
    gpt_image_prompt_limit=None,
    max_attempts=5,
    retry_delay=30,
):
    """Dispatch one image generation the way the diagram agents do.

    Priority when enabled: a ``gpt-image`` model name, then an initialized
    OpenRouter client, then an initialized OrcaRouter client, then Gemini.
    Callers keep ``assert_not_local_openai_image_model`` so the text-only
    rejection stays at the agent boundary. Polish leaves out gpt-image and
    OrcaRouter because it historically only chose OpenRouter or Gemini.
    An explicit ``litellm/`` model goes through the LiteLLM SDK first, so
    ``litellm/openai/gpt-image-1`` is not mistaken for the OpenAI client path.
    An explicit ``martllm/`` model (e.g. ``martllm/venice/nano-banana-pro``)
    goes to MartLLM's image endpoint the same way, whatever else is configured.
    """
    martllm_model = _split_martllm_image_model(model_name)
    if martllm_model is not None:
        return await call_martllm_image_generation_with_retry_async(
            model_name=martllm_model,
            contents=contents,
            config={
                "prompt": prompt,
                "system_prompt": system_prompt,
                "aspect_ratio": aspect_ratio,
                "image_size": image_size,
            },
            max_attempts=max_attempts,
            retry_delay=retry_delay,
        )

    if _split_litellm_prefix(model_name) is not None:
        return await call_litellm_image_generation_with_retry_async(
            model_name=model_name,
            contents=contents,
            config={
                "system_prompt": system_prompt,
                "aspect_ratio": aspect_ratio,
                "image_size": image_size,
            },
            max_attempts=max_attempts,
            retry_delay=retry_delay,
        )

    if include_gpt_image and "gpt-image" in model_name:
        image_prompt = prompt
        if gpt_image_prompt_limit is not None:
            image_prompt = prompt[:gpt_image_prompt_limit]
        return await call_openai_image_generation_with_retry_async(
            model_name=model_name,
            prompt=image_prompt,
            config={
                "size": "1536x1024",
                "quality": "high",
                "background": "opaque",
                "output_format": "png",
            },
            max_attempts=max_attempts,
            retry_delay=retry_delay,
        )

    router_config = {
        "system_prompt": system_prompt,
        "temperature": temperature,
        "aspect_ratio": aspect_ratio,
        "image_size": image_size,
    }
    if openrouter_client is not None:
        return await call_openrouter_image_generation_with_retry_async(
            model_name=model_name,
            contents=contents,
            config=router_config,
            max_attempts=max_attempts,
            retry_delay=retry_delay,
        )
    if include_orcarouter and orcarouter_client is not None:
        return await call_orcarouter_image_generation_with_retry_async(
            model_name=model_name,
            contents=contents,
            config=router_config,
            max_attempts=max_attempts,
            retry_delay=retry_delay,
        )

    gemini_config_args["response_modalities"] = ["IMAGE"]
    gemini_config_args["image_config"] = types.ImageConfig(
        aspect_ratio=aspect_ratio,
        image_size=image_size,
    )
    return await call_gemini_with_retry_async(
        model_name=model_name,
        contents=contents,
        config=types.GenerateContentConfig(**gemini_config_args),
        max_attempts=max_attempts,
        retry_delay=retry_delay,
    )


async def call_model_with_retry_async(
    model_name, contents, config, max_attempts=5, retry_delay=5, error_context=""
):
    """
    Unified router that dispatches to the correct provider based on model_name.

    Routing rules:
      1. Explicit prefix overrides: "atlas/" -> Atlas Cloud, "api-route/" -> API Route,
         "runcrate/" -> Runcrate, "cloudgpu/" -> CloudGPU,
         "teamorouter/" -> TeamoRouter, "llmtr/" -> LLMTR,
         "martllm/" -> MartLLM, "morse/" -> Morse,
         "aimlapi/" -> AI/ML API, "worldrouter/" -> WorldRouter,
         "nodecode/" -> Nodecode, "atlara/" -> Atlara,
         "hopscotch/" -> Hopscotch, "litellm/" -> LiteLLM SDK,
         "local/" and "ollama/" -> local OpenAI-compatible text endpoints,
         "openrouter/" -> OpenRouter, "orcarouter/" -> OrcaRouter,
         "claude-" -> Anthropic,
         "gpt-"/"o1-"/"o3-"/"o4-" -> OpenAI
      2. No prefix: auto-detect based on which API key is configured.
         Priority: OpenRouter > OrcaRouter > Gemini > Anthropic > OpenAI
    """
    # Explicit provider prefix overrides auto-detection
    local_text = _split_local_text_prefix(model_name)
    local_text_client = None
    local_text_name = ""
    litellm_model = _split_litellm_prefix(model_name)
    if litellm_model is not None:
        provider = "litellm"
        actual_model = litellm_model
    elif model_name.startswith("atlas/"):
        provider = "atlascloud"
        actual_model = model_name[len("atlas/") :]
        if not actual_model:
            raise ValueError("Atlas Cloud model id cannot be empty")
        if atlascloud_client is None:
            raise RuntimeError(
                "Atlas Cloud client is not initialized. Set ATLASCLOUD_API_KEY "
                "or configure api_keys.atlascloud_api_key."
            )
    elif model_name.startswith("api-route/"):
        provider = "api_route"
        actual_model = model_name[len("api-route/") :].strip()
        if not actual_model:
            raise ValueError("API Route model id cannot be empty")
        if api_route_client is None:
            raise RuntimeError(
                "API Route client is not initialized. Set API_ROUTE_API_KEY "
                "or configure api_keys.api_route_api_key."
            )
    elif model_name.startswith("runcrate/"):
        provider = "runcrate"
        actual_model = model_name[len("runcrate/") :]
        if not actual_model:
            raise ValueError("Runcrate model id cannot be empty")
        if runcrate_client is None:
            raise RuntimeError(
                "Runcrate client is not initialized. Set RUNCRATE_API_KEY "
                "or configure api_keys.runcrate_api_key."
            )
    elif model_name.startswith("cloudgpu/"):
        provider = "cloudgpu"
        actual_model = model_name[len("cloudgpu/") :]
        if not actual_model:
            raise ValueError("CloudGPU model id cannot be empty")
        if cloudgpu_client is None:
            raise RuntimeError(
                "CloudGPU client is not initialized. Set CLOUDGPU_API_KEY "
                "or configure api_keys.cloudgpu_api_key."
            )
    elif model_name.startswith("teamorouter/"):
        provider = "teamorouter"
        actual_model = model_name[len("teamorouter/") :]
        if not actual_model:
            raise ValueError("TeamoRouter model id cannot be empty")
        if teamorouter_client is None:
            raise RuntimeError(
                "TeamoRouter client is not initialized. Set TEAMOROUTER_API_KEY "
                "or configure api_keys.teamorouter_api_key."
            )
    elif model_name.startswith("llmtr/"):
        provider = "llmtr"
        actual_model = model_name[len("llmtr/") :]
        if not actual_model:
            raise ValueError("LLMTR model id cannot be empty")
        if llmtr_client is None:
            raise RuntimeError(
                "LLMTR client is not initialized. Set LLMTR_API_KEY "
                "or configure api_keys.llmtr_api_key."
            )
    elif model_name.startswith("martllm/"):
        provider = "martllm"
        actual_model = model_name[len("martllm/") :]
        if not actual_model:
            raise ValueError("MartLLM model id cannot be empty")
        if martllm_client is None:
            raise RuntimeError(
                "MartLLM client is not initialized. Set MARTLLM_API_KEY "
                "or configure api_keys.martllm_api_key."
            )
    elif model_name.startswith("morse/"):
        provider = "morse"
        actual_model = model_name[len("morse/") :]
        if not actual_model:
            raise ValueError("Morse model id cannot be empty")
        if morse_client is None:
            raise RuntimeError(
                "Morse client is not initialized. Set MORSE_API_KEY "
                "or configure api_keys.morse_api_key."
            )
    elif model_name.startswith("aimlapi/"):
        provider = "aimlapi"
        actual_model = model_name[len("aimlapi/") :]
        if not actual_model:
            raise ValueError("AI/ML API model id cannot be empty")
        if aimlapi_client is None:
            raise RuntimeError(
                "AI/ML API client is not initialized. Set AIMLAPI_API_KEY "
                "or configure api_keys.aimlapi_api_key."
            )
    elif model_name.startswith("worldrouter/"):
        provider = "worldrouter"
        actual_model = model_name[len("worldrouter/") :]
        if not actual_model:
            raise ValueError("WorldRouter model id cannot be empty")
        if worldrouter_client is None:
            raise RuntimeError(
                "WorldRouter client is not initialized. Set WORLDROUTER_API_KEY "
                "or configure api_keys.worldrouter_api_key."
            )
    elif model_name.startswith("nodecode/"):
        provider = "nodecode"
        actual_model = model_name[len("nodecode/") :].strip()
        if not actual_model:
            raise ValueError("Nodecode model id cannot be empty")
        if nodecode_client is None:
            raise RuntimeError(
                "Nodecode client is not initialized. Set NODECODE_API_KEY "
                "or configure api_keys.nodecode_api_key."
            )
    elif model_name.startswith("atlara/"):
        provider = "atlara"
        actual_model = model_name[len("atlara/") :]
        if not actual_model:
            raise ValueError("Atlara model id cannot be empty")
        if atlara_client is None:
            raise RuntimeError(
                "Atlara client is not initialized. Set ATLARA_API_KEY "
                "or configure api_keys.atlara_api_key."
            )
    elif model_name.startswith("hopscotch/"):
        provider = "hopscotch"
        actual_model = model_name[len("hopscotch/") :]
        if not actual_model:
            raise ValueError("Hopscotch model id cannot be empty")
        if hopscotch_client is None:
            raise RuntimeError(
                "Hopscotch client is not initialized. Set HOPSCOTCH_API_KEY "
                "or configure api_keys.hopscotch_api_key."
            )
    elif local_text is not None:
        kind, actual_model = local_text
        if not actual_model:
            raise ValueError(f"{kind} model id cannot be empty")
        provider = "local_text"
        local_text_client = _client_for_local_text(kind)
        local_text_name = "Ollama" if kind == "ollama" else "Local OpenAI-compatible"
    elif model_name.startswith("openrouter/"):
        provider = "openrouter"
        actual_model = model_name[len("openrouter/"):]
    elif model_name.startswith("orcarouter/"):
        provider = "orcarouter"
        actual_model = model_name[len("orcarouter/"):]
    elif model_name.startswith("claude-"):
        provider = "anthropic"
        actual_model = model_name
    elif any(model_name.startswith(p) for p in ("gpt-", "o1-", "o3-", "o4-")):
        provider = "openai"
        actual_model = model_name
    else:
        # Auto-detect provider based on which API key is configured
        actual_model = model_name
        if openrouter_client is not None:
            provider = "openrouter"
            actual_model = _to_openrouter_model_id(model_name)
        elif orcarouter_client is not None:
            provider = "orcarouter"
            actual_model = _to_orcarouter_model_id(model_name)
        elif gemini_client is not None:
            provider = "gemini"
        elif anthropic_client is not None:
            provider = "anthropic"
        elif openai_client is not None:
            provider = "openai"
        else:
            raise RuntimeError(
                "No API client available. Please configure at least one API key "
                "in configs/model_config.yaml or via environment variables."
            )

    if provider == "gemini":
        return await call_gemini_with_retry_async(
            model_name=actual_model,
            contents=contents,
            config=config,
            max_attempts=max_attempts,
            retry_delay=retry_delay,
            error_context=error_context,
        )

    # Convert Gemini GenerateContentConfig -> dict for OpenAI/Claude/OpenRouter
    cfg_dict = {
        "system_prompt": config.system_instruction if hasattr(config, "system_instruction") else "",
        "temperature": config.temperature if hasattr(config, "temperature") else 1.0,
        "candidate_num": config.candidate_count if hasattr(config, "candidate_count") else 1,
        "max_completion_tokens": config.max_output_tokens if hasattr(config, "max_output_tokens") else 50000,
    }

    if provider == "litellm":
        return await call_openai_with_retry_async(
            model_name=actual_model,
            contents=contents,
            config=cfg_dict,
            max_attempts=max_attempts,
            retry_delay=retry_delay,
            error_context=error_context,
            client=_LiteLLMChatClient(_import_litellm()),
            provider_name="LiteLLM",
        )

    if provider in (
        "atlascloud", "api_route", "runcrate", "cloudgpu", "teamorouter",
        "llmtr", "martllm", "morse", "aimlapi", "worldrouter",
        "nodecode", "atlara", "hopscotch", "local_text",
    ):
        compatible_client, compatible_name = {
            "atlascloud": (atlascloud_client, "Atlas Cloud"),
            "api_route": (api_route_client, "API Route"),
            "runcrate": (runcrate_client, "Runcrate"),
            "cloudgpu": (cloudgpu_client, "CloudGPU"),
            "teamorouter": (teamorouter_client, "TeamoRouter"),
            "llmtr": (llmtr_client, "LLMTR"),
            "martllm": (martllm_client, "MartLLM"),
            "morse": (morse_client, "Morse"),
            "aimlapi": (aimlapi_client, "AI/ML API"),
            "worldrouter": (worldrouter_client, "WorldRouter"),
            "nodecode": (nodecode_client, "Nodecode"),
            "atlara": (atlara_client, "Atlara"),
            "hopscotch": (hopscotch_client, "Hopscotch"),
            "local_text": (local_text_client, local_text_name),
        }[provider]
        return await call_openai_with_retry_async(
            model_name=actual_model,
            contents=contents,
            config=cfg_dict,
            max_attempts=max_attempts,
            retry_delay=retry_delay,
            error_context=error_context,
            client=compatible_client,
            provider_name=compatible_name,
        )

    call_fn = {
        "openrouter": call_openrouter_with_retry_async,
        "orcarouter": call_orcarouter_with_retry_async,
        "anthropic": call_claude_with_retry_async,
        "openai": call_openai_with_retry_async,
    }[provider]

    return await call_fn(
        model_name=actual_model,
        contents=contents,
        config=cfg_dict,
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        error_context=error_context,
    )
