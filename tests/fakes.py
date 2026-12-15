"""Stand-ins for Bedrock calls in tests: deterministic embeddings and a
scripted Claude client."""
import hashlib
import math
import re
from types import SimpleNamespace


def fake_embed(text: str) -> list[float]:
    """Bag-of-words hashed into 1024 dims, L2-normalised: texts sharing words
    are close, unrelated texts are far."""
    vec = [0.0] * 1024
    for w in re.findall(r"\w+", text.lower()):
        vec[int(hashlib.md5(w.encode()).hexdigest(), 16) % 1024] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def tool_use(query, id="tu_1", name="search_history", **extra):
    args = {"episode_id": query} if name == "read_episode" else {"query": query, **extra}
    return SimpleNamespace(type="tool_use", id=id, name=name, input=args)


def response(content, stop_reason="end_turn"):
    usage = SimpleNamespace(input_tokens=100, output_tokens=10,
                            cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return SimpleNamespace(content=content, stop_reason=stop_reason, usage=usage)


class FakeClaude:
    """Returns scripted responses in order (repeating the last); records calls."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def with_options(self, **kw):
        return self

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r
