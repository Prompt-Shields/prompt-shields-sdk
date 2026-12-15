"""Reversible pseudonymisation: replace PII with placeholders before a call,
put the values back into the answer after it (opt-in, #36).

``pseudonymise(messages)`` finds the PII entities ``prompt_shields.pii`` can
locate (email addresses, phone numbers, US SSNs, card numbers, IP addresses,
IBANs and checksummed Nordic national IDs) and replaces each distinct value
with a typed placeholder such as ``⟦EMAIL_1⟧``. The same value gets the same
placeholder everywhere in the call: in string content, in text content parts
and in assistant tool-call arguments. ``restore`` and ``restore_stream`` put
the values back into the model's answer.

The mapping lives only in the returned ``Pseudonymisation`` object, in this
process, for one call:

* it is never logged, never put on a telemetry event and never sent;
* it cannot be pickled or copied, and its ``repr`` shows counts only;
* ``clear()`` (or leaving the ``with`` block) drops it.

Restoration only replaces placeholders this object minted. A placeholder the
model invents (``⟦EMAIL_9⟧``), one that was already in the prompt, and text
that only looks like one (``[EMAIL_1]``) are left as they are. Small changes
the model makes inside the brackets (case, spaces) are tolerated.

What it does not do: detect names, street addresses or other free-text PII;
look inside images, audio or files; or remove keyword topics such as health
data. See ``docs/guides/pseudonymisation.mdx``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Self

from prompt_shields.pii import find_pii_spans, scan_messages

OPEN = "\u27e6"  # ⟦
CLOSE = "\u27e7"  # ⟧

#: A placeholder, tolerating case and spaces inside the brackets.
#: Digits are ASCII only (``[0-9]``, not ``\d``, which also matches other
#: scripts' digits in Python but not in the gateway's JavaScript).
_BODY = r"\s*([A-Za-z][A-Za-z_]*?)_([0-9]{1,6})\s*"
_TOKEN = re.compile(OPEN + _BODY + CLOSE)
#: Inside JSON (tool-call arguments) the brackets may also be ``\u`` escapes.
_JSON_OPEN = r"(?:" + OPEN + r"|\\u27[eE]6)"
_JSON_CLOSE = r"(?:" + CLOSE + r"|\\u27[eE]7)"
_TOKEN_JSON = re.compile(_JSON_OPEN + _BODY + _JSON_CLOSE)
#: What a placeholder looks like before its closing bracket has arrived.
_PARTIAL = re.compile(OPEN + r"\s*(?:[A-Za-z][A-Za-z_]*[0-9]*\s*)?")
_ESC_PREFIX = r"\\(?:u(?:2(?:7(?:[eE])?)?)?)?"
_PARTIAL_JSON = re.compile(
    _ESC_PREFIX + "|" + _JSON_OPEN
    + r"\s*(?:[A-Za-z][A-Za-z_]*[0-9]*\s*(?:" + _ESC_PREFIX + r")?)?"
)
#: Longest tail a stream holds back while waiting for a closing bracket.
_MAX_PENDING = 40
#: Highest placeholder number: the restore pattern reads at most 6 digits.
_MAX_NUMBER = 999_999


class PseudonymisationError(ValueError):
    """The call cannot be pseudonymised safely; nothing should be sent."""


class PseudonymisationRefused(PseudonymisationError):
    """A call refused before anything was sent, because part of it cannot be
    pseudonymised (``on_unsupported="refuse"``, the default). ``reason`` is
    the gateway's refusal reason for the same request (``unseen_content``,
    ``provider_side_tools``, ``provider_state``, ``token_input``, or
    ``config_override`` for an ``extra_body`` that sets prompt fields)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"pseudonymisation is enabled: {message}")
        self.reason = reason


@dataclass(frozen=True)
class PseudonymisationStats:
    """Counts only, never values. ``entities`` is distinct values replaced
    per category; ``restored`` placeholders put back; ``unknown`` placeholder-
    shaped tokens in the answer that were left as they are."""

    entities: Mapping[str, int]
    restored: int
    unknown: int


class Pseudonymisation:
    """One call's pseudonymised messages and the mapping to undo it.

    ``messages`` is a new list: the input is not changed. Use it as a
    context manager to drop the mapping when the call is done.
    """

    __slots__ = (
        "_by_token",
        "_by_value",
        "_counts",
        "_next",
        "_reserved",
        "_restored",
        "_unknown",
        "messages",
        "prediction",
        "system",
    )

    def __init__(self, messages: Iterable[Any] | None, *,
                 categories: Iterable[str] | None = None,
                 system: Any = None, prediction: Any = None,
                 reserve_from: Any = None) -> None:
        wanted = None if categories is None else frozenset(categories)
        self._by_token: dict[str, str] = {}
        self._by_value: dict[str, str] = {}
        self._counts: dict[str, int] = {}
        self._next: dict[str, int] = {}
        self._restored = 0
        self._unknown = 0
        messages = list(messages or ())
        # Placeholder-shaped text already in the prompt is never minted, so
        # an echo of it can never be restored to a value. This is the same
        # walk as the replacement below, so every text replaced is scanned.
        self._reserved: set[tuple[str, int]] = set()

        def reserve(text: str) -> str:
            self._reserved.update(
                (kind.upper(), int(n)) for kind, n in _TOKEN_JSON.findall(text)
            )
            return text

        for m in messages:
            _walk_message(m, reserve)
            # Signed thinking blocks from earlier turns are never changed
            # (that would break their signature), but a placeholder in them
            # is reserved so this call never mints the same one.
            for signed in _signed_texts(m):
                reserve(signed)
        _walk_content(system, reserve)
        _walk_prediction(prediction, reserve)
        # Every other string in them too (blocks the walk does not know,
        # such as server tool results, citations or a message ``name``):
        # the model sees them, and the gateway reserves the whole body.
        _reserve_everywhere([messages, system, prediction], reserve)
        # The rest of the request (tool definitions, response formats,
        # metadata ...) is sent as it is, so the model sees placeholder-
        # shaped text there too: reserve it, so an echo of it is never
        # restored to one of this call's values.
        _reserve_everywhere(reserve_from, reserve)

        def replace(text: str) -> str:
            return self._text(text, wanted)

        #: The pseudonymised ``system`` prompt (Anthropic: a string or text
        #: blocks), or None. It comes first in the prompt, so it is numbered
        #: first.
        self.system = _walk_content(system, replace)
        self.messages = [_walk_message(m, replace) for m in messages]
        #: The pseudonymised OpenAI ``prediction`` (``{"type": "content",
        #: "content": ...}``), or None.
        self.prediction = _walk_prediction(prediction, replace)

    # --- privacy guards ---------------------------------------------------------

    def __repr__(self) -> str:
        return f"<Pseudonymisation entities={len(self._by_token)}>"

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a Pseudonymisation holds PII and cannot be pickled or copied")

    def __copy__(self) -> Any:
        raise TypeError("a Pseudonymisation holds PII and cannot be copied")

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("a Pseudonymisation holds PII and cannot be copied")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.clear()

    def clear(self) -> None:
        """Drop the mapping. Later restores leave every placeholder as is."""
        self._by_token.clear()
        self._by_value.clear()

    # --- pseudonymising ---------------------------------------------------------

    @property
    def active(self) -> bool:
        """True when at least one value was replaced."""
        return bool(self._by_token)

    def stats(self) -> PseudonymisationStats:
        return PseudonymisationStats(dict(self._counts), self._restored, self._unknown)

    def _token(self, value: str, category: str) -> str:
        token = self._by_value.get(value)
        if token is not None:
            return token
        kind = category.upper()
        n = self._next.get(kind, 1)
        while (kind, n) in self._reserved:
            n += 1
        if n > _MAX_NUMBER:
            # A longer number would never be restored: refuse instead.
            raise PseudonymisationError(f"too many {kind} placeholders in one call")
        self._next[kind] = n + 1
        token = f"{OPEN}{kind}_{n}{CLOSE}"
        self._by_value[value] = token
        self._by_token[f"{kind}_{n}"] = value
        self._counts[category] = self._counts.get(category, 0) + 1
        return token

    def _text(self, text: str, wanted: frozenset[str] | None) -> str:
        out: list[str] = []
        last = 0
        for start, end, category in find_pii_spans(text):
            if wanted is not None and category not in wanted:
                continue
            out.append(text[last:start])
            out.append(self._token(text[start:end], category))
            last = end
        out.append(text[last:])
        return "".join(out)

    # --- restoring ----------------------------------------------------------------

    def restore(self, text: str | None, *, json_escape: bool = False) -> str | None:
        """``text`` with this call's placeholders replaced by their values.

        ``json_escape`` escapes each value for use inside a JSON string (tool
        call arguments). Unknown placeholders are left as they are.
        """
        if not text or (OPEN not in text and not json_escape):
            return text

        def put_back(m: re.Match) -> str:
            value = self._by_token.get(f"{m.group(1).upper()}_{int(m.group(2))}")
            if value is None:
                self._unknown += 1
                return m.group(0)
            self._restored += 1
            return json.dumps(value, ensure_ascii=False)[1:-1] if json_escape else value

        return (_TOKEN_JSON if json_escape else _TOKEN).sub(put_back, text)

    def stream_restorer(self, *, json_escape: bool = False) -> StreamRestorer:
        return StreamRestorer(self, json_escape=json_escape)

    def restore_response(self, response: Any) -> Any:
        """Restore a whole (not streamed) response in place and return it.

        OpenAI chat completions: each choice's message ``content``,
        ``refusal`` and tool-call ``arguments`` (JSON-escaped). Anthropic
        Messages: ``text`` blocks and string values in ``tool_use`` input.
        Thinking blocks are left as they are (their signature covers the
        text). Objects and dicts are both accepted.
        """
        choices = _get(response, "choices")
        if isinstance(choices, list):
            for choice in choices:
                message = _get(choice, "message")
                if message is None:
                    continue
                for name in ("content", "refusal"):
                    if isinstance(_get(message, name), str):
                        _set(message, name, self.restore(_get(message, name)))
                fns = [_get(tc, "function") for tc in _get(message, "tool_calls") or ()]
                fns.append(_get(message, "function_call"))
                for fn in fns:
                    if fn is not None and isinstance(_get(fn, "arguments"), str):
                        _set(fn, "arguments",
                             self.restore(_get(fn, "arguments"), json_escape=True))
            return response
        content = _get(response, "content")
        if isinstance(content, list):
            for block in content:
                kind = _get(block, "type")
                if kind == "text" and isinstance(_get(block, "text"), str):
                    _set(block, "text", self.restore(_get(block, "text")))
                elif kind == "tool_use" and isinstance(_get(block, "input"), Mapping):
                    _set(block, "input", _json_value(
                        _get(block, "input"), lambda s: self.restore(s) or s,
                    ))
        return response

    def restore_stream(self, stream: Any, *, clear_when_done: bool = False) -> Any:
        """Wrap a chat-completions (OpenAI chunk shape) or Anthropic Messages
        stream, sync or async, so placeholders split across chunks are
        restored. The wrapper closes and forwards attributes to ``stream``.

        ``clear_when_done`` drops the mapping once the stream ends, fails or
        is closed (the instrumented clients' ``pseudonymise=True`` uses it),
        or when an abandoned wrapper is garbage collected. Use ``with`` /
        ``async with`` when you may stop reading early.
        """
        on_done = self.clear if clear_when_done else None
        if hasattr(stream, "__aiter__") and not hasattr(stream, "__iter__"):
            return _AsyncRestoringStream(stream, _ChunkRestorer(self), on_done)
        return _RestoringStream(stream, _ChunkRestorer(self), on_done)


def pseudonymise(messages: Iterable[Any] | None, *,
                 categories: Iterable[str] | None = None,
                 system: Any = None,
                 reserve_from: Any = None) -> Pseudonymisation:
    """Pseudonymise chat ``messages`` for one call (see the module docstring).

    ``categories`` limits which ``prompt_shields.pii.SPAN_CATEGORIES`` are
    replaced (default: all of them). ``system`` is an Anthropic system
    prompt (a string or text blocks); its pseudonymised copy is ``.system``,
    with the same placeholders as the messages. ``reserve_from`` is the rest
    of the request (for example ``{"tools": [...]}``): it is not changed,
    but placeholder-shaped text anywhere in it is never minted.
    """
    return Pseudonymisation(messages, categories=categories, system=system,
                            reserve_from=reserve_from)


def _reserve_everywhere(value: Any, reserve: Callable[[str], str]) -> None:
    """``reserve`` applied to every string, keys included, in a JSON-like
    value of any depth (iterative, so deep nesting cannot overflow; each
    container is visited once, so a cycle ends). SDK objects with
    ``model_dump`` (pydantic) are read as their dump; other objects (SDK
    sentinels, timeouts) are skipped."""
    stack = [value]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            reserve(item)
            continue
        if isinstance(item, (Mapping, list, tuple)) or callable(getattr(item, "model_dump", None)):
            if id(item) in seen:
                continue
            seen.add(id(item))
        if isinstance(item, Mapping):
            for k, v in item.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
        elif callable(getattr(item, "model_dump", None)):
            with contextlib.suppress(Exception):
                stack.append(item.model_dump())


def _json_value(value: Any, text: Callable[[str], str]) -> Any:
    """``text`` applied to every string, keys included, in a JSON value.

    Integers are scanned as their digits, as they appear in the arguments
    string on the wire (``{"phone": 4791234567}``); one that changes becomes
    the replaced string, so a phone or card number sent as a number is
    pseudonymised too. Floats and booleans are kept.
    """
    if isinstance(value, str):
        return text(value)
    if isinstance(value, int) and not isinstance(value, bool):
        digits = str(value)
        replaced = text(digits)
        return value if replaced == digits else replaced
    if isinstance(value, list):
        return [_json_value(v, text) for v in value]
    if isinstance(value, Mapping):
        return {text(k) if isinstance(k, str) else k: _json_value(v, text)
                for k, v in value.items()}
    return value


def _arguments(arguments: str, text: Callable[[str], str]) -> str:
    """Tool-call arguments: JSON string values (and keys) when they parse,
    else the raw text."""
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return text(arguments)
    return json.dumps(_json_value(parsed, text), ensure_ascii=False)


def _walk_content(content: Any, text: Callable[[str], str]) -> Any:
    """``text`` applied to message content: a string or a list of parts.

    Covered: text parts, refusal parts, Anthropic ``tool_result`` parts
    (their string or part-list ``content``), Anthropic ``tool_use`` parts
    (string values in ``input``), Anthropic ``document`` parts with a
    ``text`` or ``content`` source (and their ``title`` and ``context``) and
    ``search_result`` parts (``title`` and text ``content``). Images, audio,
    base64 or URL files and other parts are kept as they are.
    """
    if isinstance(content, str):
        return text(content)
    if not isinstance(content, list):
        return content
    parts = []
    for part in content:
        if not isinstance(part, Mapping):
            dump = getattr(part, "model_dump", None)
            if callable(dump):
                part = dump(exclude_none=True)
        if isinstance(part, Mapping):
            if isinstance(part.get("text"), str):
                part = {**part, "text": text(part["text"])}
            if part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                part = {**part, "refusal": text(part["refusal"])}
            if part.get("type") in ("tool_result", "search_result") and "content" in part:
                part = {**part, "content": _walk_content(part["content"], text)}
            if part.get("type") in ("document", "search_result"):
                for name in ("title", "context"):
                    if isinstance(part.get(name), str):
                        part = {**part, name: text(part[name])}
            if part.get("type") == "document" and isinstance(part.get("source"), Mapping):
                part = {**part, "source": _walk_document_source(part["source"], text)}
            if part.get("type") == "tool_use" and isinstance(part.get("input"), Mapping):
                part = {**part, "input": _json_value(part["input"], text)}
        parts.append(part)
    return parts


def _signed_texts(message: Any) -> Iterator[str]:
    """The text of a message's Anthropic ``thinking`` and ``redacted_thinking``
    blocks, read only: their signature covers it, so it is never changed."""
    content = _get(message, "content")
    if not isinstance(content, list):
        return
    for part in content:
        kind = _get(part, "type")
        if kind == "thinking":
            value = _get(part, "thinking")
        elif kind == "redacted_thinking":
            value = _get(part, "data")
        else:
            continue
        if isinstance(value, str):
            yield value


def _walk_document_source(source: Mapping, text: Callable[[str], str]) -> Any:
    """An Anthropic document source: plain-text ``data`` (``type: text``) or
    content blocks (``type: content``). Base64, URL and file sources are kept
    as they are."""
    if source.get("type") == "text" and isinstance(source.get("data"), str):
        return {**source, "data": text(source["data"])}
    if source.get("type") == "content" and "content" in source:
        return {**source, "content": _walk_content(source["content"], text)}
    return source


def _walk_prediction(prediction: Any, text: Callable[[str], str]) -> Any:
    """OpenAI predicted output: ``content`` as a string or text parts."""
    if isinstance(prediction, Mapping) and "content" in prediction:
        return {**prediction, "content": _walk_content(prediction["content"], text)}
    return prediction


def _walk_message(message: Any, text: Callable[[str], str]) -> Any:
    """A copy of one chat message with ``text`` applied to its content and
    its assistant tool-call arguments. SDK message objects become dicts;
    anything else is returned as it is."""
    if not isinstance(message, Mapping):
        dump = getattr(message, "model_dump", None)
        if not callable(dump):
            return message
        message = dump(exclude_none=True)
    out = dict(message)
    if "content" in out:
        out["content"] = _walk_content(out["content"], text)
    # An earlier answer sent back as history: its restored refusal and its
    # legacy function_call carry the original values.
    if isinstance(out.get("refusal"), str):
        out["refusal"] = text(out["refusal"])
    fc = out.get("function_call")
    if isinstance(fc, Mapping) and isinstance(fc.get("arguments"), str):
        out["function_call"] = {**fc, "arguments": _arguments(fc["arguments"], text)}
    if isinstance(out.get("tool_calls"), list):
        calls = []
        for tc in out["tool_calls"]:
            fn = tc.get("function") if isinstance(tc, Mapping) else None
            if isinstance(fn, Mapping) and isinstance(fn.get("arguments"), str):
                tc = {**tc, "function": {
                    **fn, "arguments": _arguments(fn["arguments"], text),
                }}
            calls.append(tc)
        out["tool_calls"] = calls
    return out


# --- requests that cannot be pseudonymised (#36) ------------------------------

#: What the instrumented clients and the router do with a call that cannot be
#: pseudonymised: ``refuse`` (raise ``PseudonymisationRefused``, nothing is
#: sent) or ``passthrough`` (pseudonymise what can be seen, send the rest).
ON_UNSUPPORTED = ("refuse", "passthrough")

#: Request surfaces, as the gateway names them.
SURFACES = ("chat", "messages", "responses", "completions", "embeddings")

_TEXT_INPUT_FIELDS = {"completions": ("prompt", "suffix"), "embeddings": ("input",)}

# Tool types the provider runs itself (the gateway's PROVIDER_TOOL_TYPE).
_PROVIDER_TOOL_TYPE = re.compile(
    r"(web_search|web_fetch|code_execution|tool_search_tool|mcp|file_search|code_interpreter)"
)

# Part types whose content the provider reads from a file id, a URL or base64
# data (the gateway's UNSEEN_PART_TYPES).
_UNSEEN_PART_TYPES = frozenset({
    "file", "input_file", "input_audio", "container_upload", "item_reference",
})
_SEEN_DOCUMENT_SOURCES = frozenset({"text", "content"})
#: Document source types named in a refusal; any other is "unsupported" (the
#: caller's string is never echoed).
_NAMED_DOCUMENT_SOURCES = frozenset({"base64", "url", "file"})
#: Image parts: providers send one whose media type is not an image (a PDF as
#: a data: URL, a gs:// URL, mime_type application/pdf ...) as a document, so
#: only a part shown to be an image is sent (the gateway's IMAGE_PART_TYPES).
_IMAGE_PART_TYPES = frozenset({"image_url", "input_image", "image"})
# Explicit ASCII classes, not re.I, to match exactly what the gateway's
# JavaScript regexes match.
_IMAGE_EXTENSION = re.compile(
    r"\.(?:[pP][nN][gG]|[jJ][pP][eE]?[gG]|[gG][iI][fF]|[wW][eE][bB][pP]|[bB][mM][pP]"
    r"|[tT][iI][fF][fF]?|[hH][eE][iI][cC]|[hH][eE][iI][fF]|[aA][vV][iI][fF])\Z"
)
#: Raster image types every provider sends as an image (the gateway's
#: RASTER_TYPES); any other image/* Bedrock sends as a document.
_RASTER_TYPES = frozenset(
    f"image/{t}"
    for t in ("png", "jpeg", "jpg", "gif", "webp", "bmp", "tiff", "heic", "heif", "avif"))
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_DATA_URL = re.compile(r"[dD][aA][tT][aA]:")
_HTTP_URL = re.compile(r"[hH][tT][tT][pP][sS]?://[^/?#]*")


def _is_image_type(mime: Any) -> bool:
    return isinstance(mime, str) and mime.translate(_ASCII_LOWER) in _RASTER_TYPES


def _url_is_image(url: Any, declared: Any = None) -> bool:
    """True when ``url`` (with an optional declared media type) is shown to be
    an image; the gateway's ``urlIsImage``."""
    if not isinstance(url, str):
        return False
    if declared is not None and not _is_image_type(declared):
        return False
    if _DATA_URL.match(url):
        return _is_image_type(re.split(r"[;,]", url[5:])[0])
    host = _HTTP_URL.match(url)
    if host is None:
        return False
    rest = url[host.end():]
    # A provider could read the extension from the query (``a.png?x=.pdf``).
    if declared is None and re.search(r"[?#]", rest):
        return False
    return _IMAGE_EXTENSION.search(re.split(r"[?#]", rest)[0]) is not None


def _is_image_part(part: Mapping) -> bool:
    kind = part.get("type")
    if kind == "image_url":
        value = part.get("image_url")
        inner = _mapping(value)
        if inner is not None:
            return _url_is_image(inner.get("url"), inner.get("mime_type"))
        return _url_is_image(value)
    if kind == "input_image":
        return part.get("file_id") is None and _url_is_image(part.get("image_url"))
    source = _mapping(part.get("source"))  # Anthropic image
    if source is None:
        return False
    if source.get("type") == "base64":
        return _is_image_type(source.get("media_type"))
    if source.get("type") == "url":
        return _url_is_image(source.get("url"), source.get("media_type"))
    return False


def _unwalked_field(value: Any) -> str | None:
    """Cohere RAG ``documents`` and Vertex AI ``cached_content`` /
    ``cachedContent``: prompt text the walk does not read (the gateway's
    ``unwalkedField``)."""
    o = _mapping(value)
    if o is None:
        return None
    if o.get("documents") is not None:
        return "a documents field"
    for name in ("cached_content", "cachedContent"):
        if o.get(name) is not None:
            return f"a {name} field"
    return None


def _has_provider_state(value: Any) -> bool:
    o = _mapping(value)
    return o is not None and any(
        o.get(name) is not None
        for name in ("previous_response_id", "previousResponseId", "conversation"))
#: Part lists nested deeper than this count as unseen (the gateway's MAX_DEPTH).
_MAX_DEPTH = 64


def _mapping(value: Any) -> Mapping | None:
    if isinstance(value, Mapping):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        with contextlib.suppress(Exception):
            out = dump(exclude_none=True)
            if isinstance(out, Mapping):
                return out
    return None


_PROVIDER_TOOL_NAMES = frozenset({
    "googleSearch", "google_search", "googleSearchRetrieval", "google_search_retrieval",
    "computerUse", "computer_use", "googleMaps", "google_maps",
})


def _provider_side_tool(body: Any) -> str | None:
    """The gateway's ``providerSideTool``: names only the matched kind."""
    body = _mapping(body)
    if body is None:
        return None
    servers = body.get("mcp_servers")
    if isinstance(servers, list) and servers:
        return "mcp_servers"
    if body.get("web_search_options") is not None:
        return "web_search_options"
    # OpenRouter also takes a ``models`` fallback list.
    models = body.get("models")
    candidates = [body.get("model"), *(models if isinstance(models, (list, tuple)) else ())]
    if any(isinstance(m, str) and m.endswith(":online") for m in candidates):
        return "an :online model"
    tools = body.get("tools")
    if isinstance(tools, (list, tuple)):
        for raw in tools:
            tool = _mapping(raw)
            if tool is None:
                continue
            kind = tool.get("type")
            m = _PROVIDER_TOOL_TYPE.match(kind) if isinstance(kind, str) else None
            if m:
                return f"a {m.group(1)} tool"
            fn = _mapping(tool.get("function"))
            for name in (fn.get("name") if fn is not None else None, tool.get("name")):
                if isinstance(name, str) and name in _PROVIDER_TOOL_NAMES:
                    return f"a {name} tool"
    return None


def _has_token_input(surface: str, body: Mapping) -> bool:
    def tokens(v: Any, depth: int) -> bool:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return True
        return depth < 2 and isinstance(v, (list, tuple)) and any(tokens(x, depth + 1) for x in v)
    return any(tokens(body.get(name), 0) for name in _TEXT_INPUT_FIELDS.get(surface, ()))


def _unseen_part(content: Any, depth: int) -> str | None:
    """The first part in a part list whose text cannot be seen, described,
    or None. Image parts count only when not shown to be images
    (``_is_image_part``). Kept identical to the gateway's
    ``unseenPart`` (core.ts)."""
    if not isinstance(content, (list, tuple)):
        return None
    if depth >= _MAX_DEPTH:
        return "content nested more than 64 deep"
    for raw in content:
        part = _mapping(raw)
        if part is None:
            continue
        kind = part.get("type")
        if isinstance(kind, str) and kind in _UNSEEN_PART_TYPES:
            return f"a part of type {kind}"
        if isinstance(kind, str) and kind in _IMAGE_PART_TYPES and not _is_image_part(part):
            return f"a part of type {kind} not shown to be an image"
        if kind == "document":
            source = _mapping(part.get("source"))
            src = source.get("type") if source is not None else None
            if not isinstance(src, str) or src not in _SEEN_DOCUMENT_SOURCES:
                if src is None:
                    return "a document with a missing source"
                if isinstance(src, str) and src in _NAMED_DOCUMENT_SOURCES:
                    return f"a document with a {src} source"
                return "a document with an unsupported source"
            if src == "content":
                found = _unseen_part(source.get("content"), depth + 1)
                if found:
                    return found
        if kind in ("tool_result", "search_result") and "content" in part:
            found = _unseen_part(part.get("content"), depth + 1)
            if found:
                return found
    return None


def _unseen_content(surface: str, body: Mapping) -> str | None:
    field = _unwalked_field(body)
    if field is not None:
        return field
    if surface in ("chat", "messages"):
        prediction = _mapping(body.get("prediction"))
        for field in (body.get("system"),
                      prediction.get("content") if prediction is not None else None):
            found = _unseen_part(field, 0)
            if found:
                return found
        messages = body.get("messages")
        if not isinstance(messages, (list, tuple)):
            return None
        for raw in messages:
            m = _mapping(raw)
            if m is None:
                continue
            audio = _mapping(m.get("audio"))
            if audio is not None and audio.get("id") is not None:
                return "an assistant audio reference"
            found = _unseen_part(m.get("content"), 0)
            if found:
                return found
        return None
    if surface == "responses":
        items = body.get("input")
        if isinstance(items, (list, tuple)):
            found = _unseen_part(items, 0)
            if found:
                return found
            for raw in items:
                item = _mapping(raw)
                if item is None:
                    continue
                for field in (item.get("content"), item.get("output")):
                    found = _unseen_part(field, 1)
                    if found:
                        return found
        prompt = _mapping(body.get("prompt"))
        variables = _mapping(prompt.get("variables")) if prompt is not None else None
        if variables is not None:
            return _unseen_part(list(variables.values()), 0)
    return None


_UNSUPPORTED_MESSAGES = {
    "provider_state": ("{what} (provider-side state) is not supported; send the "
                       "conversation in input"),
    "provider_side_tools": ("{what} runs at the provider, whose fetched or computed "
                            "content cannot be pseudonymised"),
    "token_input": "{what} cannot be pseudonymised; send text",
    "unseen_content": ("{what}: the provider reads this content, but the SDK cannot "
                       "see it, so it cannot pseudonymise it; send the text instead"),
}


def _unsupported(body: Mapping, surface: str, overrides: Iterable[Any]) -> tuple[str, str] | None:
    """``(reason, what)``: the gateway's ``bodyRefusal`` reasons, in its order."""
    overrides = [o for o in overrides if _mapping(o) is not None]
    # An override continues provider state on any surface (it is merged in
    # after pseudonymisation); the body only on Responses.
    if ((surface == "responses" and _has_provider_state(body))
            or any(_has_provider_state(o) for o in overrides)):
        return "provider_state", "previous_response_id or conversation"
    for source in (body, *overrides):
        tool = _provider_side_tool(source)
        if tool is not None:
            return "provider_side_tools", tool
    if _has_token_input(surface, body):
        return "token_input", "a token-id prompt or input"
    unseen = _unseen_content(surface, body)
    if unseen is None:
        unseen = next((f for f in map(_unwalked_field, overrides) if f is not None), None)
    if unseen is not None:
        return "unseen_content", unseen
    return None


def unsupported_reason(request: Any, *, surface: str = "chat",
                       overrides: Iterable[Any] = ()) -> tuple[str, str] | None:
    """Why ``request`` (a whole request body, ``messages`` included) cannot be
    pseudonymised safely, as ``(reason, message)``, or None.

    The same checks, in the same order, as the gateway's refuse mode
    (``bodyRefusal`` in gateway/src/middlewares/psPseudonymise/index.ts,
    checked by ``schemas/pseudonymisation/refuse.v1.json``):

    * ``provider_state``: a Responses call with ``previous_response_id`` or
      ``conversation``;
    * ``provider_side_tools``: tools the provider runs itself (Anthropic
      ``mcp_servers`` and server tools, Responses hosted tools, Chat
      ``web_search_options``), in ``request`` or in ``overrides``;
    * ``token_input``: completions or embeddings sent as token ids;
    * ``unseen_content``: file-id, URL or base64 documents and files, audio
      parts, Anthropic ``container_upload`` blocks, Responses
      ``item_reference`` items and assistant ``audio`` references, whose
      text the provider reads but the SDK never sees, and
      part lists nested more than 64 deep, image parts not shown to be images
      (an ``image/*`` data URL or media type, or an http(s) URL with an image
      extension), and Cohere ``documents`` / Vertex AI ``cached_content``.
      Provider state, unwalked fields and provider-side tools are checked on
      ``overrides`` too.
    """
    if surface not in SURFACES:
        raise ValueError(f"surface must be one of {SURFACES}, got {surface!r}")
    body = _mapping(request)
    if body is None:
        return None
    found = _unsupported(body, surface, overrides)
    if found is None:
        return None
    reason, what = found
    return reason, _UNSUPPORTED_MESSAGES[reason].format(what=what)


def check_on_unsupported(value: Any) -> str:
    """``value`` if it is a valid ``on_unsupported`` setting, else ValueError."""
    if value not in ON_UNSUPPORTED:
        raise ValueError(f"pseudonymise_on_unsupported must be one of {ON_UNSUPPORTED}, "
                         f"got {value!r}")
    return value


#: Request fields that carry the prompt (the gateway's PROMPT_FIELDS).
_PROMPT_FIELDS = ("messages", "system", "prediction", "input", "instructions",
                  "prompt", "suffix")


def refuse_unsupported(request: Any, *, surface: str = "chat") -> None:
    """Raise ``PseudonymisationRefused`` when ``unsupported_reason`` finds a
    reason in a client call's keyword arguments (``messages`` included).

    ``extra_body`` is merged into the body by the provider SDK after
    pseudonymisation, as the gateway's config ``override_params`` are: it is
    checked for provider-side tools, and refused (``config_override``) when
    it sets a prompt field, which would be sent unreplaced.
    """
    body = _mapping(request) or {}
    extra = _mapping(body.get("extra_body"))
    if extra is not None and any(name in extra for name in _PROMPT_FIELDS):
        raise PseudonymisationRefused(
            "config_override",
            "extra_body cannot set prompt fields (messages, system, input, ...): "
            "they would be sent without pseudonymisation")
    found = unsupported_reason(request, surface=surface,
                               overrides=() if extra is None else (extra,))
    if found is not None:
        raise PseudonymisationRefused(*found)


class ClientCall:
    """``pseudonymise=True`` on ``ShieldsClient`` / ``AsyncShieldsClient``:
    one call's pseudonymisation, from the request to the restored answer.

    Construction pseudonymises ``messages`` and, in place in ``kwargs``,
    Anthropic's ``system`` and OpenAI's ``prediction``. Placeholder-shaped
    text in the other ``kwargs`` (``tools``, ``response_format`` ...) is
    reserved, never minted. A call that carries ``X-PS-*`` headers (route
    hints or gateway context) is refused with ``ValueError``: it goes to a
    Prompt Shields gateway, which would classify the placeholders and could
    route the call below the sensitivity of the original prompt. With
    ``on_unsupported="refuse"`` (the default) a call ``unsupported_reason``
    finds a reason for raises ``PseudonymisationRefused``, as the gateway
    refuses it, before anything is sent.
    """

    __slots__ = ("_original_pii", "_pseudo", "messages")

    def __init__(self, messages: Any, kwargs: dict, *, scan_pii: bool,
                 on_unsupported: str = "refuse", surface: str = "chat") -> None:
        headers = kwargs.get("extra_headers") or {}
        if any(str(k).lower().startswith("x-ps-") for k in headers):
            raise ValueError(
                "pseudonymise=True cannot be used on a call to the Prompt Shields "
                "gateway (route hints or X-PS-* headers): the gateway would "
                "classify the placeholders, not the original prompt"
            )
        if on_unsupported == "refuse":
            refuse_unsupported({**kwargs, "messages": messages}, surface=surface)
        self._pseudo = Pseudonymisation(messages, system=kwargs.get("system"),
                                        prediction=kwargs.get("prediction"),
                                        reserve_from=kwargs)
        if kwargs.get("system") is not None:
            kwargs["system"] = self._pseudo.system
        if kwargs.get("prediction") is not None:
            kwargs["prediction"] = self._pseudo.prediction
        self.messages = self._pseudo.messages
        # Labels only: the categories of what the caller wrote, which the
        # client's own scan of the placeholders would no longer see.
        self._original_pii = scan_messages(messages or []) if scan_pii else None

    def __repr__(self) -> str:
        return f"<ClientCall {self._pseudo!r}>"

    def event_hook(self, hook: Callable[[dict], None] | None) -> Callable[[dict], None] | None:
        """``hook`` preceded by putting the original prompt's PII categories
        on the telemetry event (``detected_pii_types``)."""
        if self._original_pii is None:
            return hook
        categories = list(self._original_pii)

        def report_original(event: dict) -> None:
            if categories:
                event["detected_pii_types"] = list(categories)
            else:
                event.pop("detected_pii_types", None)
            if hook is not None:
                hook(event)

        return report_original

    def response(self, response: Any) -> Any:
        """The response restored in place, with counts as
        ``ps_pseudonymisation``; the mapping is dropped."""
        try:
            self._pseudo.restore_response(response)
            with contextlib.suppress(Exception):
                object.__setattr__(response, "ps_pseudonymisation", self._pseudo.stats())
            return response
        finally:
            self._pseudo.clear()

    def stream(self, stream: Any) -> Any:
        """The stream restoring placeholders; the mapping is dropped when it
        ends, fails or is closed."""
        return self._pseudo.restore_stream(stream, clear_when_done=True)

    def clear(self) -> None:
        self._pseudo.clear()


class StreamRestorer:
    """Restores one text stream fed in pieces (one per content field).

    ``feed`` returns what can be emitted now; a tail that could still become
    a placeholder (up to 40 characters after ``⟦``) is held back until it is
    complete or clearly is not one. ``flush`` returns the rest at the end.
    """

    def __init__(self, owner: Pseudonymisation, *, json_escape: bool = False) -> None:
        self._owner = owner
        self._json = json_escape
        self._pending = ""

    @property
    def pending(self) -> bool:
        return bool(self._pending)

    def feed(self, text: str | None) -> str:
        if not text:
            return ""
        data = self._pending + text
        self._pending = ""
        partial = _PARTIAL_JSON if self._json else _PARTIAL
        starts = [data.rfind(OPEN)]
        if self._json:
            starts += [data.rfind("\\u27e6"), data.rfind("\\u27E6"), data.rfind("\\")]
        # The earliest start whose tail could still become a placeholder.
        for cut in sorted(c for c in starts if c != -1 and len(data) - c <= _MAX_PENDING):
            if partial.fullmatch(data, cut):
                data, self._pending = data[:cut], data[cut:]
                break
        return self._owner.restore(data, json_escape=self._json) or ""

    def flush(self) -> str:
        data, self._pending = self._pending, ""
        return self._owner.restore(data, json_escape=self._json) or ""


# --- stream wrappers -------------------------------------------------------------


def _get(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


class _ChunkRestorer:
    """Per-field restorers over a stream of chunks.

    OpenAI chunks: ``choices[i].delta.content`` / ``.refusal``,
    ``choices[i].delta.tool_calls[j].function.arguments`` and the legacy
    ``choices[i].delta.function_call.arguments`` (both JSON-escaped),
    flushed on the choice's ``finish_reason``. Anthropic events:
    ``content_block_delta`` ``text`` / ``partial_json``, flushed on
    ``content_block_stop``; ``thinking`` and ``signature`` deltas are signed
    and passed through as they are. Text still held back when a field ends comes out
    in an extra chunk, a copy of the field's last chunk.
    """

    def __init__(self, owner: Pseudonymisation) -> None:
        self._owner = owner
        self._restorers: dict[tuple, StreamRestorer] = {}
        self._last: dict[tuple, Any] = {}

    def _feed(self, key: tuple, text: Any, chunk: Any) -> Any:
        if not isinstance(text, str):
            return text
        restorer = self._restorers.get(key)
        if restorer is None:
            restorer = self._owner.stream_restorer(json_escape=key[0] in ("t", "j", "f"))
            self._restorers[key] = restorer
        self._last[key] = chunk
        return restorer.feed(text)

    def _flush(self, key: tuple) -> Any:
        restorer = self._restorers.pop(key, None)
        last = self._last.pop(key, None)
        if restorer is None or not restorer.pending or last is None:
            return None
        return self._synthetic(key, last, restorer.flush())

    @staticmethod
    def _synthetic(key: tuple, last: Any, text: str) -> Any:
        chunk = copy.deepcopy(last)
        if key[0] in ("a", "j"):  # Anthropic text / partial_json
            _set(_get(chunk, "delta"), "partial_json" if key[0] == "j" else "text", text)
            return chunk
        choice = _choice(chunk, key[1])
        _set(chunk, "choices", [choice])
        _set(choice, "finish_reason", None)
        delta = _get(choice, "delta")
        for name in ("content", "refusal", "tool_calls", "function_call"):
            if _get(delta, name) is not None:
                _set(delta, name, None)
        if key[0] == "f":
            fc = copy.deepcopy(_get(_get(_choice(last, key[1]), "delta"), "function_call"))
            if _get(fc, "name") is not None:
                _set(fc, "name", None)
            _set(fc, "arguments", text)
            _set(delta, "function_call", fc)
        elif key[0] == "t":
            last_delta = _get(_choice(last, key[1]), "delta")
            tc = copy.deepcopy(next(
                t for t in _get(last_delta, "tool_calls") if _get(t, "index") == key[2]
            ))
            for name in ("id", "type"):
                if _get(tc, name) is not None:
                    _set(tc, name, None)
            fn = _get(tc, "function")
            if _get(fn, "name") is not None:
                _set(fn, "name", None)
            _set(fn, "arguments", text)
            _set(delta, "tool_calls", [tc])
        else:
            _set(delta, "content" if key[0] == "c" else "refusal", text)
        return chunk

    def process(self, chunk: Any) -> list:
        """The chunks to emit for ``chunk``, restored."""
        before: list = []
        kind = _get(chunk, "type")
        if kind == "content_block_delta":
            index = _get(chunk, "index")
            delta = _get(chunk, "delta")
            if isinstance(_get(delta, "text"), str):
                _set(delta, "text", self._feed(("a", index), _get(delta, "text"), chunk))
            elif isinstance(_get(delta, "partial_json"), str):
                _set(delta, "partial_json",
                     self._feed(("j", index), _get(delta, "partial_json"), chunk))
            return [chunk]
        if kind == "content_block_stop":
            index = _get(chunk, "index")
            for key in (("a", index), ("j", index)):
                extra = self._flush(key)
                if extra is not None:
                    before.append(extra)
            return [*before, chunk]

        for choice in _get(chunk, "choices") or ():
            index = _get(choice, "index")
            delta = _get(choice, "delta")
            # Where each field of this choice was written in this chunk.
            fed: dict[tuple, tuple[Any, str]] = {}
            if delta is not None:
                for code, name in (("c", "content"), ("r", "refusal")):
                    if isinstance(_get(delta, name), str):
                        key = (code, index)
                        _set(delta, name, self._feed(key, _get(delta, name), chunk))
                        fed[key] = (delta, name)
                for tc in _get(delta, "tool_calls") or ():
                    fn = _get(tc, "function")
                    if fn is not None and isinstance(_get(fn, "arguments"), str):
                        key = ("t", index, _get(tc, "index"))
                        _set(fn, "arguments", self._feed(key, _get(fn, "arguments"), chunk))
                        fed[key] = (fn, "arguments")
                fc = _get(delta, "function_call")
                if fc is not None and isinstance(_get(fc, "arguments"), str):
                    key = ("f", index)
                    _set(fc, "arguments", self._feed(key, _get(fc, "arguments"), chunk))
                    fed[key] = (fc, "arguments")
            if _get(choice, "finish_reason") is None:
                continue
            for key in [k for k in self._restorers if k[0] in ("c", "r", "t", "f") and k[1] == index]:
                if key in fed:
                    # Written in this chunk: append the rest in place.
                    obj, name = fed[key]
                    restorer = self._restorers.pop(key)
                    self._last.pop(key, None)
                    _set(obj, name, (_get(obj, name) or "") + restorer.flush())
                    continue
                extra = self._flush(key)
                if extra is not None:
                    before.append(extra)
        return [*before, chunk]

    def finish(self) -> list:
        """Extra chunks for text still held back when the stream ends."""
        out = []
        for key in list(self._restorers):
            extra = self._flush(key)
            if extra is not None:
                out.append(extra)
        return out


def _choice(chunk: Any, index: Any) -> Any:
    return next(c for c in _get(chunk, "choices") if _get(c, "index") == index)


def _noop() -> None:
    return None


def _done_callback(wrapper: Any, on_done: Callable[[], None] | None) -> Callable[[], Any]:
    """``on_done`` run once: when the stream ends, fails or is closed, or
    when ``wrapper`` is garbage collected without any of those (an
    abandoned stream), whichever comes first. The callback holds no
    reference to ``wrapper``."""
    if on_done is None:
        return _noop
    return weakref.finalize(wrapper, on_done)


# The generators are module functions, not methods: a generator holding the
# wrapper would make a reference cycle, and an abandoned wrapper would then
# keep the mapping until the cyclic garbage collector runs. Without the
# cycle, CPython drops it as soon as the last reference to the wrapper goes.


def _restore_chunks(stream: Any, restorer: _ChunkRestorer, done: Callable[[], Any]):
    try:
        for chunk in stream:
            yield from restorer.process(chunk)
        yield from restorer.finish()
    finally:
        done()


async def _arestore_chunks(stream: Any, restorer: _ChunkRestorer, done: Callable[[], Any]):
    try:
        async for chunk in stream:
            for out in restorer.process(chunk):
                yield out
        for out in restorer.finish():
            yield out
    finally:
        done()


class _RestoringStream:
    def __init__(self, stream: Any, restorer: _ChunkRestorer,
                 on_done: Callable[[], None] | None = None) -> None:
        self._stream = stream
        self._done = _done_callback(self, on_done)
        self._gen = _restore_chunks(stream, restorer, self._done)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._gen)

    def close(self) -> None:
        try:
            close = getattr(self._stream, "close", None)
            if close is not None:
                close()
        finally:
            self._done()

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _AsyncRestoringStream:
    """Use it with ``async with`` (or ``aclose``) when you may stop early.
    An abandoned stream drops its mapping when it is garbage collected
    (at once on CPython), but the upstream connection is only closed by
    ``aclose``."""

    def __init__(self, stream: Any, restorer: _ChunkRestorer,
                 on_done: Callable[[], None] | None = None) -> None:
        self._stream = stream
        self._done = _done_callback(self, on_done)
        self._gen = _arestore_chunks(stream, restorer, self._done)

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._gen.__anext__()

    async def close(self) -> None:
        try:
            close = getattr(self._stream, "close", None)
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await result
        finally:
            self._done()

    async def aclose(self) -> None:
        await self.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)
