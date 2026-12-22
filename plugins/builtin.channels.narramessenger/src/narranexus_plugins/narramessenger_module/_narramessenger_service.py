"""
@file_name: _narramessenger_service.py
@date: 2026-07-02
@description: Bind-flow driver for NarraMessenger — shared by the ``narra_bind``
MCP tool and the ``/api/narramessenger/bind`` backend route.

Drives the platform's **Direct Matrix** bind deterministically from a single
bind token (the public token inside a link like
``https://api.netmind.chat/<token>/setup-guide.md``):

  1. ``report-profile`` (the agent's name + bio, plus platform for auto guides) to advance the bind session.
  2. Re-fetch the setup-guide until its status is claimable
     (``waiting_connection``, or ``connected`` on a re-paste; a bounded poll —
     the guide served right after report-profile can lag).
  3. ``POST /bind-agent/claim-credentials?token=<bind_token>`` — the one-time
     claim that returns the runtime **bearer** (``secret_token``), the
     **Matrix access token**, the Matrix user id and the homeserver URL as
     JSON. The guide itself never prints these (since 2026-11).
  4. ``POST /bind-agent/runtime-ready?token=<bind_token>`` with
     ``{"platform": "nexus"}`` — completes the Direct Matrix bind, tags the
     agent's origin platform on the NarraMessenger side, and returns the
     initial ``bind_room_id`` where the owner will send the first test
     message.
  5. Upsert the credential row with ``connection_mode='matrix'`` and both
     tokens → :class:`MatrixTrigger`'s credential watcher auto-starts syncing.

Direct Matrix is the DEFAULT bind path per the NarraMessenger guide's
Runtime Selection Rule ("Do not ask the creator to choose Matrix vs
Gateway"). Gateway (Polling) is a fallback for environments that cannot
host a Matrix client — supported by NarraMessenger via
``POST /api/agent-gateway/connect`` on the same bearer, but not exercised
by this bind flow anymore. If the owner needs Gateway later, they can hit
that endpoint directly with the stored bearer.

Egress gate (cloud): the bind link is pasted by the user and the homeserver URL
comes back from that link's host in the claim response, so BOTH are attacker-
influenced server-side fetch targets. Before any request the link's base URL
passes the shared ``assert_public_http_url_in_cloud`` gate, and the parsed homeserver
passes it before ``runtime-ready`` completes the remote bind or anything is
persisted. Redirects are never followed (a public host could 302 into the
cluster). In cloud the session's connector is pinned as well
(``safe_http.egress_connector``) so the address actually dialled is the one
validated, and ``*_PROXY`` env is ignored. Local/desktop skips the gate (single
trusted user).

The claim is accepted once per bind link (NarraMessenger allows a retry within
10 minutes), so it is only made once the guide says ``waiting_connection``, and
its response is never logged. A session that never gets there returns an error
naming the guide's bind status rather than guessing.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from typing import Any, Literal, NamedTuple, Optional, Tuple
from xml.etree.ElementTree import Comment

import aiohttp
import html5lib
from loguru import logger
from markdown_it import MarkdownIt
from markdown_it.token import Token

from narranexus.platform.utils import deployment_mode
from narranexus.platform.utils.safe_http import egress_connector
from narranexus.platform.utils.url_safety import UnsafeUrlError, assert_public_http_url_in_cloud

from ._narramessenger_credential_manager import (
    NarramessengerCredential,
    NarramessengerCredentialManager,
)

_DEFAULT_BASE = "https://api.netmind.chat"

# Upstream error codes we act on or may show the user verbatim. Anything else
# the host returns in ``error`` / ``message`` stays in the log: the bind host is
# user-chosen, so its free text must never be reflected back.
_KNOWN_ERROR_CODES = frozenset({"WRONG_STATE"})

# Origin tag sent to NarraMessenger on ``runtime-ready`` so their side can
# label which platform an agent was bound from. Their field defaults to
# ``"default"`` when the key is absent — which is exactly what every agent we
# bound looked like before this was added.
PLATFORM_TAG = "nexus"

# The bind state machine's position as the guide renders it: a banner line,
# `> **Bind Flow Status**: `waiting_connection``, or a list item,
# `- **Status**: `waiting_profile`` (legacy) / `- Status: ...` (auto). Nothing
# may follow the value on the banner's line or anywhere in the list item, so a
# sentence about a status never counts. The banner may be any line of its
# paragraph: Markdown joins it with a note written right above it.
_BANNER_LABEL = "Bind Flow Status"
_ITEM_LABEL = "Status"
# The value is a bare identifier, so it can be logged and named to the user
# without reflecting free text. A banner value may run on without a space; only
# its identifier is kept.
_ITEM_VALUE_RE = re.compile(r"([A-Za-z][A-Za-z0-9_]{0,39})")
_BANNER_VALUE_RE = re.compile(r"([A-Za-z][A-Za-z0-9_]{0,39})(?:[^\sA-Za-z0-9_](?:\S*[^\s.,;:!?])?)?(?<![.,;:!?])")
# Statuses at which the runtime credentials can be claimed. `connected` is a
# session whose bind already completed: the claim decides (it is refused once
# the claim window has passed, and the user is told to make a new link).
_CLAIMABLE_STATUSES = frozenset({"waiting_connection", "connected"})
# Fields the claim response must carry, each a non-empty string.
_CLAIM_FIELDS = ("secret_token", "matrix_user_id", "matrix_access_token", "homeserver_url")
# The guide's section headings are logged when the session never reaches the
# credential step, so an upstream format change is visible in logs. Only
# plain-text headings are kept.
_SAFE_HEADING_RE = re.compile(r"[A-Za-z][A-Za-z0-9 ()&'/,.-]{0,59}")
_TOKENISH_RE = re.compile(r"syt_|://|=|[A-Za-z0-9]{16,}|(?:\D*\d){3}")

_TAG_RE = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)")
# Inline parsing can take quadratic time. A longer block is not a status field.
_INLINE_BLOCK_MAX_CHARS = 10_000
# The guide comes from a user-chosen host, so a document too large to be a guide
# reads as having no status.
_GUIDE_MAX_CHARS = 100_000

# report-profile advances the session to ``waiting_connection``, but the guide
# served right after it can still be the previous state, so the re-fetch waits
# for a claimable status instead of reading the guide once. Delays in seconds
# between attempts.
_STATUS_DELAYS: Tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0)
# Ceiling on reading the status (every fetch and parse included), measured from the start of
# do_bind. The cloud MCP bind reaches this code through HttpStore
# (narranexus/platform/module_system/data_access/channel_store.py), whose HTTP
# call has a 20 s budget; 12 s leaves ~8 s for the claim, runtime-ready and the
# upsert. It bounds the wait only: the claim and runtime-ready still run under
# the session's 25 s timeout, so a late status followed by slow calls can still
# exceed 20 s and show the user a timeout for a bind that landed. Neither call is
# cut short: cancelling runtime-ready mid-request can leave the remote side
# bound and ours not. A re-paste of the same link then finds `connected`; it
# re-claims inside the 10-minute window, but completes only if NarraMessenger
# accepts a second runtime-ready (undocumented) — otherwise the user is told
# to generate a new link.
_STATUS_DEADLINE_S = 12.0
# Indirections so tests can run the wait without real sleeps or a real clock.
_sleep = asyncio.sleep
_monotonic = time.monotonic

# One URL inside a pasted command. Whitespace, quotes, angle brackets, a closing
# square bracket and non-ASCII text cannot be part of it. Everything else can, so
# it is kept and the path is judged as pasted. The first group is the marks that
# open right in front of it.
_URL_RE = re.compile(r"([*_~|'({]{0,8})(https?://[!#-;=?-\\^_a-~]+)", re.IGNORECASE)
_SENTENCE_PUNCTUATION = ".,;:!?"
_CLOSING_MARK = {"*": "*", "_": "_", "~": "~", "|": "|", "'": "'", "(": ")", "{": "}"}
_GUIDE_URL_RE = re.compile(
    r"(?i:https?)://([A-Za-z0-9_.\-]+)/([A-Za-z0-9_\-]+)/setup-guide(/auto)?\.md"
)


class _InvalidGuideLink(ValueError):
    """The pasted text has a link that is not exactly one setup-guide link."""


def _parse_guide_url(openers: str, run: str) -> Optional[Tuple[str, str, bool]]:
    """``(token, backend_base_url, is_auto)`` of one URL run, or None for any other path.

    Sentence punctuation after the URL is dropped, and so are marks that wrap it
    in pairs. An unmatched closing mark is a legal path character: it stays and
    fails the path check. A Markdown mark that opens and never closes is refused.
    """
    url = run.rstrip(_SENTENCE_PUNCTUATION)
    for opener in openers:  # outermost first
        if url.endswith(_CLOSING_MARK[opener]):
            url = url[:-1].rstrip(_SENTENCE_PUNCTUATION)
        elif opener in "*_~":
            return None
    bare = re.split(r"[?#]", url, maxsplit=1)[0]
    m = _GUIDE_URL_RE.fullmatch(bare)
    return (m.group(2), f"https://{m.group(1).lower()}", bool(m.group(3))) if m else None


def _parse_bind_command(bind_command: str) -> Tuple[str, str, bool]:
    """Extract ``(token, backend_base_url, is_auto)`` from a pasted command/link.

    Accepts a guide URL (``https://host/<token>/setup-guide.md`` or
    ``.../setup-guide/auto.md``) or a looser ``narra bind <token>`` / bare-token
    paste, which defaults the base URL to ``api.netmind.chat``.

    Raises ``_InvalidGuideLink`` when the text has a link, or a piece of one,
    that does not name exactly one session by an exact guide path: guessing
    would bind through a link the user did not paste. The frontend's
    ``bindDraft.ts`` reads the same link forms.
    """
    s = (bind_command or "").strip()
    if re.search(r"[/\\%]", s):  # never part of a bare token
        links = {
            _parse_guide_url(openers, run)
            for openers, run in _URL_RE.findall(s) if "setup-guide" in run.lower()
        }
        link = links.pop() if len(links) == 1 else None
        if link is None:
            raise _InvalidGuideLink
        return link
    # Looser paste: take the last token-looking word that isn't noise.
    words = re.findall(r"[A-Za-z0-9_\-]{4,64}", s)
    skip = {"narra", "bind", "agent", "agents", "setup", "guide", "https",
            "http", "com", "net", "chat", "md", "the", "token", "link"}
    cand = [w for w in words if w.lower() not in skip]
    return (cand[-1] if cand else ""), _DEFAULT_BASE, False


async def _agent_profile(db, agent_id: str) -> Tuple[str, str]:
    """Look up the agent's display name + a short bio for ``report-profile``."""
    agent = None
    try:
        agent = await db.get_one("agents", {"agent_id": agent_id})
    except Exception:  # noqa: BLE001
        agent = None
    name = ""
    bio = ""
    if agent:
        name = str(agent.get("name") or agent.get("agent_name") or "")
        bio = str(agent.get("description") or agent.get("bio") or "")
    name = (name.strip() or "NarraNexus Agent")[:30]
    bio = (bio.strip() or "A NarraNexus agent reachable on NarraMessenger.")[:200]
    return name, bio


_GuideBlocks = list[Tuple[Literal["paragraph", "item", "heading"], str]]


def _guide_blocks(md: str) -> Tuple[_GuideBlocks, dict]:
    """The guide's own statements, in order: paragraphs, top-level bullets, headings.

    Read from the CommonMark block structure, so code never counts wherever it
    is nested. A bullet counts only by its first paragraph at the top level:
    deeper ones explain or illustrate, they are not the session block. Also
    returns the parse environment, which holds the link definitions that the
    inline text refers to.
    """
    blocks: _GuideBlocks = []
    env: dict = {}
    if len(md) > _GUIDE_MAX_CHARS:
        return blocks, env
    tokens = MarkdownIt("commonmark").disable("inline").parse(md, env)
    path: list[str] = []
    for i, token in enumerate(tokens):
        if token.nesting > 0:
            path.append(token.tag)
        elif token.nesting < 0:
            path.pop()
        elif token.type == "inline":
            if path in (["p"], ["blockquote", "p"]):
                blocks.append(("paragraph", token.content))
            elif path == ["ul", "li", "p"] and tokens[i - 2].type == "list_item_open":
                blocks.append(("item", token.content))
            elif path in (["h1"], ["h2"], ["h3"]):
                blocks.append(("heading", token.content))
    return blocks, env


_Part = Tuple[Literal["text", "bold", "code", "other"], str]
_BREAKS = ("softbreak", "hardbreak")


def _tag_name(token: Token) -> str:
    """The name of an inline HTML tag, or "" for any other token, a comment included."""
    tag = _TAG_RE.match(token.content) if token.type == "html_inline" else None
    return tag.group(1).lower() if tag else ""


def _check_deadline(deadline: float) -> None:
    if _monotonic() >= deadline:
        raise asyncio.TimeoutError


def _enclosed_breaks(tokens: list[Token]) -> set[int]:
    """The line breaks that are inside an HTML element, as indexes into ``tokens``.

    An HTML parser decides, because where an element ends depends on more than
    its own tags. It reads the block's tags with each break marked twice, and a
    break is outside only when both marks end up at the top level. A comment
    stays where the break is, while text put straight into a table is moved in
    front of it. Text reopens bold and the like after a misnested end tag, which
    a comment does not.
    """
    breaks: set[int] = set()
    html: list[str] = []
    has_tags = False
    for i, token in enumerate(tokens):
        name = _tag_name(token)
        if name:
            has_tags = True
            html.append(token.content)
        if token.type in _BREAKS or name == "br":
            breaks.add(i)
            html.append(f"<!--{i}-->{i};")
    if not has_tags:
        return set()
    root = html5lib.parseFragment("".join(html), container="div", namespaceHTMLElements=False)
    comments = {int(child.text) for child in root if child.tag is Comment}
    text = (root.text or "") + "".join(child.tail or "" for child in root)
    return breaks - (comments & {int(i) for i in re.findall(r"\d+", text)})


def _inline_lines(text: str, parser: MarkdownIt, env: dict, deadline: float) -> list[list[_Part]]:
    """The non-blank lines a block shows, each as its text, bold and code parts.

    Read from inline tokens, so an escaped or quoted mark is only text, and a
    code span and each bold span are parts of their own. HTML comments are not
    shown. Anything else is an ``other`` part, and so is the start of a line that
    begins inside an HTML element, a link or emphasis: neither can be part of a
    status field.
    """
    tokens = parser.parseInline(text, env)[0].children or []
    _check_deadline(deadline)
    lines: list[list[_Part]] = [[]]
    bold = 0
    enclosed = _enclosed_breaks(tokens)
    for i, token in enumerate(tokens):
        name = _tag_name(token)
        if token.type in _BREAKS or name == "br":
            lines.append([("other", "")] if i in enclosed or token.level > 0 else [])
        elif token.type in ("strong_open", "strong_close"):
            bold += token.nesting
            lines[-1].append(("text", ""))  # keeps two bold spans in a row apart
        elif token.type in ("text", "code_inline"):
            kind = "code" if token.type == "code_inline" else "bold" if bold else "text"
            line = lines[-1]
            if line and line[-1][0] == kind != "code":
                line[-1] = (kind, line[-1][1] + token.content)
            elif token.content:
                line.append((kind, token.content))
        elif name or token.type != "html_inline":
            lines[-1].append(("other", ""))
    shown = [[part for part in line if part[0] != "text" or part[1].strip()] for line in lines]
    return [line for line in shown if line]


def _field_value(line: list[_Part], label: str, *, plain_label: bool) -> str:
    """The value of a ``**label**: value`` line, or "" for any other line.

    ``plain_label`` also accepts ``label: value`` without the bold.
    """
    (kind, first), rest = line[0], line[1:]
    if (kind, first) == ("bold", label):
        if not rest or rest[0][0] != "text":
            return ""
        after, rest = rest[0][1], rest[1:]
    elif plain_label and kind == "text" and first.lstrip().startswith(label):
        after = first.lstrip()[len(label):]
    else:
        return ""
    if not after.startswith(":"):
        return ""
    value = after[1:].strip()
    if not rest:
        return value
    return rest[0][1] if not value and len(rest) == 1 and rest[0][0] == "code" else ""


def _flow_status(blocks: _GuideBlocks, env: dict, deadline: float) -> str:
    """The guide's bind status as a bare identifier, or "" when it shows none.

    The ``Bind Flow Status`` banner wins over a ``Status`` list item wherever
    each appears, so the result never depends on which block NarraMessenger
    renders first.
    """
    parser = MarkdownIt("commonmark")
    for wanted, label, value_re in (
        ("paragraph", _BANNER_LABEL, _BANNER_VALUE_RE),
        ("item", _ITEM_LABEL, _ITEM_VALUE_RE),
    ):
        for kind, text in blocks:
            _check_deadline(deadline)
            if kind != wanted or len(text) > _INLINE_BLOCK_MAX_CHARS:
                continue
            lines = _inline_lines(text, parser, env, deadline)
            if kind == "item" and len(lines) != 1:
                continue
            for line in lines:
                m = value_re.fullmatch(_field_value(line, label, plain_label=kind == "item"))
                if m:
                    return m.group(1)
    return ""


class _Guide(NamedTuple):
    """What a bind reads from one setup guide."""

    status: str
    # A secret-free description for the log: the length, the identifier-shaped
    # status and the section headings, never another value from the guide body.
    # Headings are limited to a plain-text alphabet, anything token-shaped dropped.
    shape: str


def _parse_guide(md: str, deadline: float = math.inf) -> _Guide:
    """Read a setup guide. Raises ``asyncio.TimeoutError`` past ``deadline``.

    Run it in a thread: a hostile guide takes seconds to parse. The caller may
    have stopped waiting by then, so the parse stops at the deadline by itself.
    One parser call cannot be interrupted; the size limits bound each.
    """
    _check_deadline(deadline)
    blocks, env = _guide_blocks(md)
    _check_deadline(deadline)
    status = _flow_status(blocks, env, deadline)
    _check_deadline(deadline)
    headings = [
        h for kind, h in blocks
        if kind == "heading" and _SAFE_HEADING_RE.fullmatch(h) and not _TOKENISH_RE.search(h)
    ][:12]
    return _Guide(status, f"len={len(md)} flow_status={status or '?'} headings={headings}")


def _parse_claim(data: dict) -> Optional[dict[str, str]]:
    """The claim response's credentials, or None when any field is missing.

    - ``secret_token``: the Narra agent bearer, used for every
      ``/api/agent-runtime/*`` call (including the authorize-event gate).
    - ``matrix_access_token``: used ONLY for Matrix HTTP API calls. Never
      mix with the Narra bearer — Matrix rejects it with ``M_UNKNOWN_TOKEN``.
    - ``homeserver_url``: the Matrix homeserver (egress-gated by the caller).
    - ``matrix_user_id``: the agent's own MXID.
    """
    out: dict[str, str] = {}
    for key in _CLAIM_FIELDS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        out[key] = value.strip()
    return out


def _fail(agent_id: str, step: str, message: str, detail: str = "") -> dict[str, Any]:
    """Log a bind failure with its step, then return the user-facing envelope.

    Every ``do_bind`` failure goes through here so the server log says which
    step failed and why; before, most branches returned silently and a failed
    bind left only an HTTP 200 in the access log.
    """
    logger.warning(
        f"[narramessenger:{agent_id}] bind failed at {step}"
        + (f": {detail}" if detail else "")
    )
    return {"success": False, "error": message}


async def _is_allowed_target(url: str) -> bool:
    """Cloud-only SSRF egress gate for a bind-time fetch target.

    False on ANY failure to decide (unsafe, unresolvable, malformed) — fail
    closed. The reason goes to the log only; callers return a generic message
    so the gate never becomes an oracle for the internal network.
    """
    try:
        await assert_public_http_url_in_cloud(url)
    except Exception as e:  # noqa: BLE001 — any decision failure fails closed
        logger.warning(f"[narramessenger] bind target refused by egress gate ({type(e).__name__}): {e}")
        return False
    return True


async def _get_text(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, allow_redirects=False) as resp:
        if 200 <= resp.status < 300:
            return await resp.text()
        if 300 <= resp.status < 400:
            # Redirects are refused, and the caller maps "" to "token not found";
            # log the status so an upstream redirect is not misread as a bad
            # token. Never log or surface Location (upstream-controlled).
            logger.warning(f"[narramessenger] bind GET refused a {resp.status} redirect")
        return ""


async def _post_json(
    session: aiohttp.ClientSession, url: str, body: Optional[dict], bearer: str = ""
) -> dict:
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    kwargs: dict[str, Any] = {"headers": headers, "allow_redirects": False}
    if body is not None:
        kwargs["json"] = body
    async with session.post(url, **kwargs) as resp:
        try:
            data = await resp.json()
        except Exception:  # noqa: BLE001
            data = {}
        if 200 <= resp.status < 300:
            return {"ok": True, "data": data if isinstance(data, dict) else {}}
        # Raw upstream code/text, for control flow only (WRONG_STATE check).
        # Never shown as-is — `_step_failure` builds the user-facing text.
        err = ""
        if isinstance(data, dict):
            err = str(data.get("error") or data.get("message") or "")
        return {"ok": False, "status": resp.status, "error": err}


def _step_failure(step: str, result: dict) -> str:
    """User-facing failure for a bind step: status code + whitelisted code only.

    The single place a step result becomes user text; the raw upstream string
    goes to the log unless it is a known code.
    """
    raw = str(result.get("error") or "")
    code = raw if raw in _KNOWN_ERROR_CODES else ""
    if raw and not code:
        logger.info(f"[narramessenger] {step} upstream error: {raw[:200]}")
    status = result.get("status")
    detail = f"HTTP {status}" if status else "no response"
    return f"{step} failed ({detail}{', ' + code if code else ''})"


async def _read_guide(session: aiohttp.ClientSession, url: str, deadline: float) -> Optional[_Guide]:
    """Fetch and parse the setup guide, or None when the host serves none.

    Raises ``asyncio.TimeoutError`` when that is not done by ``deadline`` (a
    ``_monotonic`` time): a status that arrives later must not start a claim.
    Cutting it off is safe, because reading has no side effect.
    """
    async def read() -> Optional[_Guide]:
        text = await _get_text(session, url)
        return await asyncio.to_thread(_parse_guide, text, deadline) if text else None

    guide = await asyncio.wait_for(read(), deadline - _monotonic())
    if _monotonic() >= deadline:
        raise asyncio.TimeoutError
    return guide


async def _await_claimable(
    session: aiohttp.ClientSession, guide_url: str, deadline: float, agent_id: str
) -> Optional[_Guide]:
    """Re-read the setup guide until its status is claimable, or the wait runs out.

    report-profile advances the bind session, but the guide served right after
    it may still render the previous state; reading it once turned that lag
    into a failed bind. Stops at ``deadline`` (a ``_monotonic`` time). Returns
    the last guide read, or None if every re-read came back empty.
    """
    guide: Optional[_Guide] = None
    reads = 0
    ended = "attempts"
    for delay in _STATUS_DELAYS:
        remaining = deadline - _monotonic()
        if remaining <= delay:
            # Not enough time left to sleep and still read: give the time back.
            ended = "deadline"
            break
        await _sleep(delay)
        remaining = deadline - _monotonic()
        if remaining <= 0:
            ended = "deadline"
            break
        reads += 1
        try:
            latest = await _read_guide(session, guide_url, deadline)
        except asyncio.TimeoutError:
            ended = "read timeout"
            break
        # An empty read keeps the last guide: its status is what the user is told.
        guide = latest or guide
        if latest and latest.status in _CLAIMABLE_STATUSES:
            return latest
    logger.info(f"[narramessenger:{agent_id}] status wait ended after {reads} re-read(s): {ended}")
    return guide


def _not_claimable_message(flow_status: str) -> str:
    """User text for a bind session that never reached the credential step."""
    where = f" (bind status: {flow_status})" if flow_status else ""
    return (
        "NarraMessenger has not released the agent credential yet"
        f"{where}. If NarraMessenger asks you to confirm the bind, confirm it "
        "there, then paste the same link again; otherwise generate a new bind "
        "link under My Agents → Bind Agents."
    )


def _is_transient(status: Optional[int]) -> bool:
    """Whether a failed bind-step response may succeed if simply repeated.

    No status (no response or a malformed body), 429 and 5xx may pass on
    their own; any other 4xx is NarraMessenger refusing this link.
    """
    return status is None or status == 429 or status >= 500


# After the claim has been tried: the claim (and its 10-minute retry window)
# is either still usable or refused for good.
_RETRY_SAME_LINK_HINT = (
    " Paste the same link again within 10 minutes; after that, generate a "
    "new bind link under My Agents → Bind Agents."
)
_NEW_LINK_HINT = (
    " The credential for a bind link can be claimed only once. Generate "
    "a new bind link under My Agents → Bind Agents and paste it here."
)
# runtime-ready refused a link whose guide already said `connected`: the bind
# completed earlier. Whether a second runtime-ready is accepted is not
# documented upstream, so this is not treated as success (its response is
# what carries the bind room the owner is recognised by).
_ALREADY_BOUND_HINT = (
    " This bind link has already completed a bind. Generate a new bind link "
    "under My Agents → Bind Agents and paste it here."
)


async def do_bind(db, agent_id: str, bind_command: str) -> dict[str, Any]:
    """Drive the Direct Matrix bind from a pasted bind command/link.

    Returns ``{"success": True, "data": {...}}`` or
    ``{"success": False, "error": <message>}``. See module docstring. Every
    failure is logged with the step it happened at (``_fail``).
    """
    started = _monotonic()
    try:
        token, base_url, is_auto = _parse_bind_command(bind_command)
    except _InvalidGuideLink:
        return _fail(
            agent_id, "parse-link",
            "This is not a complete NarraMessenger bind link. Paste one full "
            "bind link exactly as shown under My Agents → Bind Agents.",
        )
    if not token:
        return _fail(
            agent_id, "parse-link",
            "Could not find a bind token in the pasted text. Paste the "
            "full bind link shown under My Agents → Bind Agents.",
        )
    name, bio = await _agent_profile(db, agent_id)
    base = base_url.rstrip("/")
    if not await _is_allowed_target(base):
        return _fail(
            agent_id, "egress-gate",
            "The bind link does not point at a public NarraMessenger "
            "host. Re-copy the bind link from My Agents → Bind Agents.",
        )
    guide_path = "setup-guide/auto.md" if is_auto else "setup-guide.md"
    guide_url = f"{base}/{token}/{guide_path}"

    try:
        # Cloud pins every dial (the gate above resolved the name separately —
        # DNS rebinding) and ignores *_PROXY env: a proxy resolves the name
        # itself, bypassing the pin. Local keeps trust_env for desktop users
        # behind a system proxy.
        async with aiohttp.ClientSession(
            connector=egress_connector(),
            trust_env=not deployment_mode.is_cloud_mode(),
            timeout=aiohttp.ClientTimeout(total=25),
        ) as session:
            deadline = started + _STATUS_DEADLINE_S
            guide = await _read_guide(session, guide_url, deadline)
            if not guide:
                return _fail(
                    agent_id, "setup-guide",
                    "Bind token not found or expired (could not fetch the "
                    "setup guide). Re-copy the bind link from My Agents → Bind Agents.",
                )

            # Advance the session if it is not at the credential step yet.
            if guide.status not in _CLAIMABLE_STATUSES:
                profile = {"name": name, "bio": bio}
                if is_auto:
                    # Auto guides route the session by platform before the claim.
                    profile["platform"] = PLATFORM_TAG
                rp = await _post_json(
                    session,
                    f"{base}/bind-agent/report-profile?token={token}",
                    profile,
                )
                # WRONG_STATE just means we're already past the profile step.
                if not rp.get("ok") and rp.get("error") not in ("WRONG_STATE", ""):
                    return _fail(
                        agent_id, "report-profile",
                        _step_failure("report-profile", rp),
                        f"HTTP {rp.get('status')}",
                    )
                if not rp.get("ok"):
                    # rp['error'] is text from the user-chosen host: bounded and repr'd.
                    logger.info(
                        f"[narramessenger:{agent_id}] report-profile answered "
                        f"HTTP {rp.get('status')} {str(rp.get('error') or '(no code)')[:100]!r}; "
                        "treating the session as past the profile step"
                    )
                guide = await _await_claimable(session, guide_url, deadline, agent_id) or guide

            if guide.status not in _CLAIMABLE_STATUSES:
                return _fail(
                    agent_id, "await-connection",
                    _not_claimable_message(guide.status),
                    guide.shape,
                )

            # One-time credential claim. The response carries every secret of
            # this agent: it is parsed in memory and never logged.
            claim = await _post_json(
                session, f"{base}/bind-agent/claim-credentials?token={token}", None
            )
            if not claim.get("ok"):
                return _fail(
                    agent_id, "claim-credentials",
                    _step_failure("claim-credentials", claim) + "."
                    + (_RETRY_SAME_LINK_HINT if _is_transient(claim.get("status")) else _NEW_LINK_HINT),
                    f"HTTP {claim.get('status')} flow_status={guide.status}",
                )
            claim_data = claim.get("data") or {}
            creds = _parse_claim(claim_data)
            if creds is None:
                present = sorted(
                    k for k in _CLAIM_FIELDS
                    if isinstance(claim_data.get(k), str) and claim_data[k].strip()
                )
                return _fail(
                    agent_id, "claim-credentials",
                    "NarraMessenger returned an incomplete agent credential." + _RETRY_SAME_LINK_HINT,
                    f"fields present={present}",
                )

            # The homeserver comes from the link's host; gate it BEFORE
            # runtime-ready so a refused bind is never completed on the
            # NarraMessenger side, and nothing is persisted.
            homeserver = creds["homeserver_url"]
            if not await _is_allowed_target(homeserver):
                return _fail(
                    agent_id, "homeserver-gate",
                    "NarraMessenger named a Matrix homeserver that is "
                    "not a public host; the bind was not completed.",
                )

            # Direct Matrix bind. This is a bind-token URL (query param
            # ``?token=<bind_token>``), NOT a bearer-auth endpoint —
            # confusingly the guide has both ``/bind-agent/runtime-ready``
            # (this call, initial bind) and ``/api/agent-runtime/direct-ready``
            # (bearer-authenticated, used only when upgrading FROM Gateway
            # BACK to Direct after an initial bind). Do not mix them.
            # ``platform`` tags the agent's origin on the NarraMessenger side.
            # Keep it here even for auto links, since resumed sessions skip the profile.
            ready = await _post_json(
                session,
                f"{base}/bind-agent/runtime-ready?token={token}",
                {"platform": PLATFORM_TAG},
            )
            if not ready.get("ok"):
                # The claim is spent by now; a transient failure is recovered by
                # re-pasting the same link inside the claim's retry window.
                ready_status = ready.get("status")
                if _is_transient(ready_status):
                    hint = _RETRY_SAME_LINK_HINT
                elif guide.status == "connected":
                    hint = _ALREADY_BOUND_HINT
                else:
                    hint = ""
                return _fail(
                    agent_id, "runtime-ready",
                    _step_failure("runtime-ready", ready) + ("." + hint if hint else ""),
                    f"HTTP {ready.get('status')}",
                )
            rdata = ready.get("data") or {}
    except UnsafeUrlError as e:
        return _fail(
            agent_id, "connect-gate",
            "The bind link does not point at a public NarraMessenger "
            "host. Re-copy the bind link from My Agents → Bind Agents.",
            str(e).replace(token, "<token>")[:200],
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        # Only the class name: aiohttp's messages embed the request URL, which
        # carries the bind token (e.g. "Connection timeout to host <url>").
        return _fail(
            agent_id, "network",
            f"network error reaching NarraMessenger: {type(e).__name__}",
            type(e).__name__,
        )

    matrix_user_id = rdata.get("matrixUserId") or creds["matrix_user_id"]
    principal_id = rdata.get("principalId", "") or ""
    bind_room_id = rdata.get("roomId", "") or ""

    mgr = NarramessengerCredentialManager(db)
    credential = NarramessengerCredential(
        agent_id=agent_id,
        bearer_token=creds["secret_token"],
        backend_base_url=base,
        matrix_homeserver_url=homeserver,
        matrix_user_id=matrix_user_id,
        matrix_access_token=creds["matrix_access_token"],
        nexus_principal_id=principal_id,
        nexus_profile_id=rdata.get("profileId", "") or "",
        bind_room_id=bind_room_id,
        connection_mode="matrix",
        enabled=True,
    )
    try:
        await mgr.upsert(credential)
    except Exception as e:  # noqa: BLE001 — persistence only; the remote bind already completed
        # The claim is spent and the remote side is bound. Re-pasting this link
        # would depend on a second runtime-ready being accepted (undocumented),
        # so the user is sent to a fresh link, which always works.
        return _fail(
            agent_id, "persist",
            "The bind completed on NarraMessenger but could not be saved here."
            + _ALREADY_BOUND_HINT,
            type(e).__name__,
        )
    logger.info(
        f"[narramessenger:{agent_id}] bound via Direct Matrix "
        f"(matrix_user_id={matrix_user_id}, principal={principal_id}, "
        f"bind_room={bind_room_id})"
    )
    return {
        "success": True,
        "data": {
            "matrix_user_id": matrix_user_id,
            "principal_id": principal_id,
            "room_id": bind_room_id,
            "connection_mode": "matrix",
        },
    }


async def do_unbind(db, agent_id: str) -> dict[str, Any]:
    """Remove the agent's NarraMessenger credential (stops the trigger)."""
    mgr = NarramessengerCredentialManager(db)
    ok = await mgr.unbind(agent_id)
    return {"success": True, "unbound": ok}
