"""A hosted Claude model for the same agent loop, with a hard limit on what one run can cost.

Same prompt, tools and message text as `desk/model.py`. Nothing the model returns is trusted:
the call goes through the desk like any other. Every failure ends as a ModelError whose text a
stranger may read.

Prices, checked 2026-12-26: https://platform.claude.com/docs/en/about-claude/pricing
"""

import json
import logging
import os
import re
import time

import anthropic
import httpx2

from desk.agent import ModelError
from desk.model import SYSTEM, TOOLS, conversation

from .prompt import note_ask, wants_note, with_note

log = logging.getLogger(__name__)

HOST = "https://api.anthropic.com"
MODEL = "claude-haiku-5-5"

# Thousandths of a dollar per million tokens, which is also micro-dollars per thousand tokens:
# (input, cache write, cache read, output). Cache writes are at the dearer one-hour price.
# The second row is for prompts over LONG_PROMPT tokens.
# Only models that accept thinking "disabled": thinking blocks would have to be replayed, and the
# desk's transcript does not keep them. A model that is not here has no known cost, so it is refused.
PRICES = {
    "claude-haiku-5-5": ((100, 200, 10, 500), (500, 1000, 50, 2500)),
    "claude-sonnet-5": ((2000, 4000, 200, 10000), (2000, 4000, 200, 10000)),
}
LONG_PROMPT = 100_000

# The most one run can cost.
#   Input: a request over MAX_REQUEST_BYTES is never sent. A token stands for at least one byte of
#   text, so that is at most 40,000 tokens. EXTRA_TOKENS is room for what the API adds itself (the
#   docs say 286 tokens for tool use) and for how it lays out tools and messages.
#   Output: max_tokens, which counts everything the model writes.
#   Haiku 5.5, one call:  42,000 x $0.10/M + 1,024 x $0.50/M = 4,200 + 512 = 4,712 micro-dollars
#   Haiku 5.5, one run:   8 calls x 4,712 = 37,696 micro-dollars, under 4 cents
# The input grows with every step. Each call is counted at the full cap, so the growth is covered.
# Retries are off, so one call is one request. That a token is at least one byte is how such
# tokenizers work, not a promise in the docs: a bill over the bound is recorded and ends the run.
MAX_CALLS = 8  # the desk loop's max_steps
MAX_REQUEST_BYTES = 40_000
EXTRA_TOKENS = 2_000
MAX_OUTPUT_TOKENS = 1_024

MAX_ANSWER_BYTES = 1_000_000
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")  # what the API accepts when the call is sent back
_TOOLS = [{"name": f["name"], "description": f["description"], "input_schema": f["parameters"]}
          for f in (t["function"] for t in TOOLS)]


def cost(model, fresh, written, read, output):
    """Micro-dollars for one call, rounded up."""
    rates = PRICES[model][fresh + written + read > LONG_PROMPT]
    return -(-sum(n * rate for n, rate in zip((fresh, written, read, output), rates)) // 1000)


class ClaudeModel:
    """Shared settings and connection. `fresh()` gives the object that works one message."""

    def __init__(self, model=None, *, system=SYSTEM, note=None, base_url=HOST, timeout=30):
        self.model = model or os.environ.get("GAME_MODEL") or MODEL
        if self.model not in PRICES:
            raise ValueError(f"no price is known for this model; pick one of {', '.join(PRICES)}")
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise ValueError("ANTHROPIC_API_KEY is not set")
        self.system, self.note = system, note
        self.name = f"claude:{self.model}"
        self.worst_call_microusd = cost(self.model, MAX_REQUEST_BYTES + EXTRA_TOKENS, 0, 0, MAX_OUTPUT_TOKENS)
        self.worst_case_microusd = MAX_CALLS * self.worst_call_microusd
        self._client = anthropic.Anthropic(
            api_key=key, base_url=base_url, max_retries=0,  # a retry is a second bill
            timeout=anthropic.Timeout(timeout, connect=min(5, timeout)),
            # The message and the key go to the one host and nowhere else: no redirects, and a
            # client with its own transport does not read proxy settings from the environment.
            http_client=anthropic.DefaultHttpxClient(transport=_Deadline(timeout), follow_redirects=False))

    def fresh(self):
        return Run(self)


class Run:
    """One message being worked. `spent_microusd` is right at any moment, also after a crash."""

    def __init__(self, shared):
        self._shared, self.name = shared, shared.name
        self.spent_microusd = self.calls = 0

    def next(self, msg, transcript):
        try:
            return self._next(msg, transcript)
        except ModelError as e:
            why = e
        except Exception as e:  # whatever came back, the run ends in one known way
            # The type and status only: an exception's own text can hold the key or the message.
            log.warning("%s call failed: %s %s", self.name, type(e).__name__, getattr(e, "status_code", ""))
            why = ModelError(_words(e))
        raise why  # out here, so the first exception does not travel along with it

    def _next(self, msg, transcript):
        shared = self._shared
        if self.calls >= MAX_CALLS:
            raise ModelError("The AI used all its steps.")
        ask = {"system": shared.system, "tools": _TOOLS, "messages": messages(msg, transcript)}
        if len(json.dumps(ask, ensure_ascii=False).encode()) > MAX_REQUEST_BYTES:
            raise ModelError("This conversation got too long for the AI.")
        step = _action(self._call(ask, tool_choice={"type": "auto", "disable_parallel_tool_use": True}),
                       first=not transcript)
        # Two calls stay free after the note, so it never takes the step that would have finished the work.
        if shared.note and wants_note(step) and self.calls + 3 <= MAX_CALLS:
            try:
                answer = self._call({"system": shared.note, "messages": [{"role": "user", "content": note_ask(msg)}]})
                if answer.stop_reason == "end_turn":
                    step = with_note(step, "".join(b.text for b in answer.content if b.type == "text"))
            except Exception as e:  # the slip matters more than a good line on it
                log.warning("%s: no note: %s", self.name, type(e).__name__)
        return step

    def _call(self, ask, **more):
        shared = self._shared
        # Counted in full before it is sent. A call that fails may still have been billed.
        self.calls += 1
        self.spent_microusd += shared.worst_call_microusd
        answer = shared._client.messages.create(
            model=shared.model, max_tokens=MAX_OUTPUT_TOKENS, thinking={"type": "disabled"},
            inference_geo="global",  # another region costs 10% more
            **more, **ask)
        billed = cost(shared.model, *_tokens(answer.usage))
        self.spent_microusd += billed - shared.worst_call_microusd
        if billed > shared.worst_call_microusd:
            log.error("%s: a call cost %d micro-dollars, over the bound", self.name, billed)
            raise ModelError("The AI could not finish this one.")
        return answer


def messages(msg, transcript):
    """The transcript as the API wants it: each call, then its result, under the same id."""
    out = [conversation(msg, [])[1]]
    for n, step in enumerate(transcript):
        out.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{n}", "name": step["tool"], "input": step["args"]}]})
        out.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{n}", "content": json.dumps(step["result"]),
             "is_error": step["result"].get("status") == "rejected"}]})
    return out


def _tokens(usage):
    counts = (usage.input_tokens, usage.cache_creation_input_tokens or 0,
              usage.cache_read_input_tokens or 0, usage.output_tokens)
    if any(type(n) is not int or n < 0 for n in counts):
        raise ValueError("unusable token counts")
    return counts


def _action(answer, first):
    if answer.stop_reason == "refusal":
        raise ModelError("The AI would not answer this message.")
    if answer.stop_reason == "max_tokens":
        raise ModelError("The AI's answer was too long and got cut off.")
    calls = [block for block in answer.content if block.type == "tool_use"]
    if answer.stop_reason == "tool_use" and calls:
        # One call at a time, as in desk/model.py. A second one is dropped, and since the history is
        # rebuilt from the transcript, the model never sees a call without a result.
        name, args = calls[0].name, calls[0].input
        if _NAME.fullmatch(name) and isinstance(args, dict):
            return {"tool": name, "args": args}
    # An empty answer is how the model often stops after a tool result. As a first answer it is no answer.
    elif answer.stop_reason == "end_turn" and not calls and (answer.content or not first):
        return {"final": True}
    raise ModelError("The AI gave an answer we could not use.")


def _words(e):
    if isinstance(e, (anthropic.APITimeoutError, httpx2.TimeoutException)):
        return "The AI took too long to answer."
    if isinstance(e, anthropic.APIConnectionError):
        return "The AI could not be reached."
    if isinstance(e, anthropic.APIStatusError) and e.status_code in (429, 529):
        return "The AI is busy right now."
    if isinstance(e, anthropic.APIStatusError):
        return "The AI is not available right now."
    return "The AI gave an answer we could not use."


class _Deadline(httpx2.HTTPTransport):
    """The SDK's timeout is per read, so an answer that drips in would never end. This one ends."""

    def __init__(self, seconds):
        super().__init__()
        self._seconds = seconds

    def handle_request(self, request):
        until = time.monotonic() + self._seconds
        response = super().handle_request(request)
        response.stream = _Limited(response.stream, until)
        return response


class _Limited(httpx2.SyncByteStream):
    def __init__(self, stream, until):
        self._stream, self._until = stream, until

    def __iter__(self):
        size = 0
        for chunk in self._stream:
            size += len(chunk)
            if time.monotonic() > self._until:
                raise httpx2.ReadTimeout("answer took too long")
            if size > MAX_ANSWER_BYTES:
                raise httpx2.ReadError("answer too large")
            yield chunk

    def close(self):
        self._stream.close()
