import asyncio
from types import SimpleNamespace

import pytest

from base_server.config import Settings


class ScriptedLlm:
    def __init__(self, outputs, *, delay=0):
        self.outputs = iter(outputs)
        self.delay = delay
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def __call__(self, _settings, _profile):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def create(self, **options):
        self.calls.append(options)
        if self.delay:
            await asyncio.sleep(self.delay)
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=output, refusal=None))],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=4),
        )


@pytest.fixture
def scripted_llm():
    return ScriptedLlm


@pytest.fixture
def settings():
    return Settings(llm_api_base="http://local.test/v1", llm_model_name="test-model", db_name="test", db_user="reader")
