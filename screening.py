"""The automatic screening stages: deterministic rules, then the LLM.

Three stages exist (spec §5.6): ``rules`` (synchronous, explainable, free),
``llm`` (schema-constrained, paid), ``human`` (the queue). Only the first two
are here — the third is the absence of a decision.

The whole file exists behind one seam. ``STAPEL_MODERATION["SCREENER"]`` is a
dotted path to ``(case, content, *, reports) -> ScreeningResult``; a host with
its own classifier plugs in there rather than forking the module, and
:func:`default_screener` below is simply the implementation that ships.

**The one rule that makes retries possible.** ``llm.complete`` never raises on
behalf of a provider — it returns ``{"status": "failure", "reason": ...}``. A
handler that returned such an envelope as a result would have its comm-Task
marked DONE, and the retry ladder would never run: the failure would look
exactly like a successful screening that happened to decide nothing. So every
non-``ok`` envelope, every ``CommError`` and every malformed ``result`` raises
:class:`ScreeningUnavailable` — the three-level check
``stapel-recordings/vector/qa.py`` established.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import Optional

from .models import VerdictDecision, VerdictSource
from .registry import REASON_LOW_CONFIDENCE, REASON_MEDIA_UNAVAILABLE

logger = logging.getLogger(__name__)


class ScreeningUnavailable(Exception):
    """The automatic screener could not render a verdict.

    Raised, never returned. Raising is what makes the comm-Task retry; a
    returned value would be a success and the case would sit forever holding a
    decision nobody made.
    """


class MediaUnresolvable(Exception):
    """The case declares media and NOT ONE ref could be resolved.

    Deliberately **not** a :class:`ScreeningUnavailable` subclass, and the
    difference is the whole point. ``ScreeningUnavailable`` means *try again* —
    a provider blinked, a proxy was down — and it climbs the retry ladder. A
    ref that ``cdn.describe`` does not know will not become known on the second
    attempt, so this one must never reach the ladder.

    It is a raise rather than a returned ``ScreeningResult`` because the
    alternative is minting ``policy_default / needs_review /
    media_unavailable``: a machine verdict saying "a person must look", issued
    by a code path where no machine looked at anything. That is the sentence
    0.7.0 removed for ``screening_unavailable``, and this is the other half of
    it. ``tasks.screen_case`` catches this and parks the case with no verdict,
    under ``ON_MEDIA_UNAVAILABLE``.

    ``refs`` is the evidence: without the names of the refs that failed,
    nobody can repair the seam the park is reporting.

    ``causes`` maps a ref to why it failed, one of :data:`MEDIA_CAUSES`.
    :attr:`cause` folds them into the one answer an operator needs: is this
    deployment's CONFIGURATION keeping the photos from the screener (fix the
    setting, re-screen, and every parked case passes), or are the photos
    themselves gone (no setting brings them back; a person decides)?
    """

    def __init__(self, refs=(), message: str = "", causes=None):
        self.refs = tuple(str(ref) for ref in refs)
        self.causes = {str(k): str(v) for k, v in (causes or {}).items()}
        super().__init__(message or self._describe())

    @property
    def cause(self) -> str:
        values = set(self.causes.values())
        if MEDIA_CAUSE_CONFIGURATION in values:
            return MEDIA_CAUSE_CONFIGURATION
        if values and values <= {MEDIA_CAUSE_GONE}:
            return MEDIA_CAUSE_GONE
        if values and values <= {MEDIA_CAUSE_GONE, MEDIA_CAUSE_UNSUPPORTED}:
            return MEDIA_CAUSE_UNSUPPORTED
        return MEDIA_CAUSE_UNREACHABLE

    @property
    def error_class(self) -> str:
        """The ``Case.last_error_class`` this park is filed under."""
        if self.cause == MEDIA_CAUSE_CONFIGURATION:
            return "MediaMisconfigured"
        return "MediaUnavailable"

    @property
    def rejected_by_policy(self) -> bool:
        """Whether ``ON_SCREENING_FAILURE = "reject"`` covers this failure.

        Only when bytes arrived and were no supported image: a photo that could
        not be fetched is governed by ``ON_MEDIA_UNAVAILABLE`` alone.
        """
        from .conf import moderation_settings

        policy = str(moderation_settings.ON_SCREENING_FAILURE or "hold").lower()
        return policy == "reject" and MEDIA_CAUSE_UNSUPPORTED in self.causes.values()

    def _describe(self) -> str:
        refs = ", ".join(self.refs)
        if self.cause == MEDIA_CAUSE_CONFIGURATION:
            return (
                f"{len(self.refs)} media ref(s) not reachable because of "
                f"configuration: cdn.describe answers relative URLs and "
                f"STAPEL_MODERATION['MEDIA_BASE_URL'] is empty "
                f"(stapel_moderation.W007): {refs}"
            )
        if self.cause == MEDIA_CAUSE_GONE:
            return f"{len(self.refs)} media ref(s) gone (unknown to cdn.describe): {refs}"
        if self.cause == MEDIA_CAUSE_UNSUPPORTED:
            return (
                f"{len(self.refs)} media ref(s) unusable, bytes not one of "
                f"{', '.join(ACCEPTED_IMAGE_TYPES)}: {refs}"
            )
        return f"{len(self.refs)} media ref(s) unresolved: {refs}"


#: Why one media ref produced no image.
#: ``configuration`` — it resolved to a relative URL and no origin is set;
#: ``gone`` — ``cdn.describe`` does not know the ref, or it has no variant;
#: ``unreachable`` — the CDN or the bytes could not be reached right now, or the
#: request that carried the ref failed, whatever the reason;
#: ``unsupported`` — the bytes arrived and are not an accepted image type.
MEDIA_CAUSE_CONFIGURATION = "configuration"
MEDIA_CAUSE_GONE = "gone"
MEDIA_CAUSE_UNREACHABLE = "unreachable"
MEDIA_CAUSE_UNSUPPORTED = "unsupported"
MEDIA_CAUSES = (
    MEDIA_CAUSE_CONFIGURATION,
    MEDIA_CAUSE_GONE,
    MEDIA_CAUSE_UNREACHABLE,
    MEDIA_CAUSE_UNSUPPORTED,
)

#: The image types this screener inlines: the set vision APIs commonly take.
ACCEPTED_IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")


@dataclass
class ScreeningResult:
    """One automatic verdict, before it becomes a :class:`Verdict` row."""

    decision: str
    source: str = VerdictSource.LLM
    reason_code: str = ""
    rationale: str = ""
    confidence: Optional[float] = None
    media_flags: tuple = ()
    matched_rules: tuple = ()
    model: str = ""
    usage: dict = field(default_factory=dict)
    #: ``{ref: cause}`` of the photos this verdict was reached WITHOUT.
    skipped_media: dict = field(default_factory=dict)

    def evidence(self, content, *, excerpt_chars: int) -> dict:
        """The stored evidence bundle (never emitted; see spec §5.2)."""
        text = (content.title + "\n" + content.text).strip() if content.title else content.text
        return {
            "excerpt": (text or "")[:excerpt_chars],
            "media_refs": list(self.media_flags),
            "matched_rules": list(self.matched_rules),
        }


# ── Stage 1: deterministic rules ─────────────────────────────────────


def run_rules(case, content) -> Optional[ScreeningResult]:
    """First hit wins, in stable rule-code order. ``None`` = nothing matched.

    A rule hit is a verdict without an LLM call: cheap, deterministic and
    explainable, which is exactly why it runs first and why the disclosure
    endpoint can enumerate it.
    """
    from .registry import rules_for_target

    haystack = "\n".join(
        part for part in (content.title, content.text) if part
    )
    for rule in rules_for_target(case.target_type):
        pattern = rule["pattern"]
        if not pattern:
            continue
        try:
            hit = re.search(pattern, haystack, re.IGNORECASE | re.MULTILINE)
        except re.error:
            logger.error(
                "moderation: rule %r has an invalid pattern and was skipped",
                rule["code"],
            )
            continue
        if hit:
            return ScreeningResult(
                decision=rule["decision"],
                source=VerdictSource.RULE,
                reason_code=rule["reason_code"],
                rationale=f"matched rule {rule['code']}",
                matched_rules=(rule["code"],),
            )
    return None


# ── Stage 2: the LLM ─────────────────────────────────────────────────


def _sanitize(text: str) -> str:
    """Strip injection markers before the text re-enters a model's context.

    ``stapel-agent`` is imported LAZILY and is deliberately NOT a dependency
    of this package: the LLM is reached by the string name ``llm.complete``
    over comm, and a deployment with no agent at all must still boot (its
    ``ON_SCREENING_UNAVAILABLE`` policy sends everything to humans). The
    laziness is a consequence of the screener being a replaceable seam, not a
    workaround for a circular import.
    """
    if not text:
        return ""
    try:
        from stapel_agent.safety.markers import sanitize_for_rag
    except ImportError:
        # No stapel-agent in this process. The text still goes to a model
        # through comm, so say so once rather than pretending it was cleaned.
        logger.warning(
            "moderation: stapel-agent is not installed, screening content is "
            "sent to llm.complete without marker sanitization"
        )
        return text
    return sanitize_for_rag(text)


def _absolute_url(url: str) -> str:
    """Resolve one ``cdn.describe`` variant URL against ``MEDIA_BASE_URL``.

    ``cdn.describe`` answers RELATIVE variant URLs on purpose — it is
    host-agnostic and leaves the origin to whoever renders the page — so what
    it hands back is ``/media/cdn/<ref>/<tier>.webp``, a path with no scheme
    and no host. Forwarding that to a completion provider is not a degraded
    image, it is a 400 (``invalid_image_url``) on all three attempts of the
    retry ladder, and a case parked on a ``policy_default`` verdict.

    Returns ``""`` when the URL is relative and no origin is configured. The
    caller skips such an image rather than sending it, which is the same
    posture the unresolvable-ref branch already takes: one photo nobody could
    resolve is not a reason to abandon the text next to it.
    """
    from urllib.parse import urljoin, urlsplit

    from .conf import moderation_settings

    if urlsplit(url).scheme in ("http", "https"):
        return url
    base = str(moderation_settings.MEDIA_BASE_URL or "").strip()
    if not base:
        return ""
    return urljoin(base if base.endswith("/") else base + "/", url.lstrip("/"))


def sniff_image_type(body: bytes) -> str:
    """The image type the signature of *body* declares; ``""`` when unknown.

    AVIF and HEIC are recognised although :data:`ACCEPTED_IMAGE_TYPES` leaves
    them out, so that the log can name what was skipped.
    """
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    if body[4:8] == b"ftyp":
        brand = body[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "image/heic"
    return ""


def _inline_image(entry: dict) -> dict:
    """One caller-supplied image, relabelled when its bytes contradict its mime.

    Only a recognised, accepted signature overrides the caller. Anything else,
    undecodable data included, goes out exactly as it was handed over.
    """
    import base64

    try:
        # 64 base64 characters are 48 bytes, more than any signature.
        head = base64.b64decode(entry["data_b64"][:64], validate=True)
    except (TypeError, ValueError):
        head = b""
    sniffed = sniff_image_type(head)
    mime = sniffed if sniffed in ACCEPTED_IMAGE_TYPES else entry["mime"]
    return {"data_b64": entry["data_b64"], "mime": mime}


def _fetch_image(url: str) -> Optional[tuple]:
    """Fetch one variant's bytes for the ``data_b64`` transport.

    Returns ``(bytes, mime)`` or ``None``; ``None`` is always a skip, never a
    raise, for the same reason as everywhere else in this file — an image the
    fleet could not hand over is not a reason to lose the text screening, and
    it is emphatically not a reason to burn a retry attempt.

    Bounded twice, both bounds being settings rather than constants:
    ``MEDIA_FETCH_TIMEOUT_SECONDS`` (a hanging CDN must not hold the
    screening Task open until its deadline) and ``MEDIA_FETCH_MAX_BYTES``,
    measured on the bytes actually read — a ``Content-Length`` is a claim by
    the other end, and one byte over the cap is a skip rather than a
    truncation, because half a JPEG is not a picture.
    """
    import urllib.request
    from http.client import HTTPException
    from urllib.error import URLError

    from .conf import moderation_settings

    max_bytes = int(moderation_settings.MEDIA_FETCH_MAX_BYTES)
    timeout = float(moderation_settings.MEDIA_FETCH_TIMEOUT_SECONDS)
    request = urllib.request.Request(url, headers={"User-Agent": "stapel-moderation"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            # One byte over the cap is enough to know it is over the cap.
            body = response.read(max_bytes + 1)
            # A sized read returns a cut-off body without raising; what is left
            # of Content-Length is the only sign.
            missing = getattr(response, "length", None) or 0
            declared = ""
            headers = getattr(response, "headers", None)
            if headers is not None:
                declared = str(headers.get("Content-Type") or "").split(";")[0].strip()
    except (URLError, OSError, ValueError, HTTPException) as exc:  # noqa: BLE001 — a skip, not a failure
        logger.info("moderation: could not fetch media bytes from %s: %s", url, exc)
        return None
    if not body:
        logger.info("moderation: media fetch from %s returned no bytes", url)
        return None
    if len(body) > max_bytes:
        logger.info(
            "moderation: media at %s is over MEDIA_FETCH_MAX_BYTES (%s), skipped",
            url,
            max_bytes,
        )
        return None
    if missing:
        logger.info(
            "moderation: media fetch from %s ended %s byte(s) short, skipped", url, missing
        )
        return None
    return body, declared


def _media_images(
    content, failures: Optional[dict] = None, sent_refs: Optional[list] = None
) -> list:
    """Resolve the target's media refs into ``llm.complete`` image entries.

    Two transports, and ``MEDIA_TRANSPORT`` finally decides between them:

    ``"url"``
        the provider fetches the image itself, which needs an address the
        provider can actually reach — a relative CDN path absolutized against
        ``MEDIA_BASE_URL``, or nothing at all.

    ``"data_b64"``
        the bytes ride in the payload. This is the transport that works when
        the provider cannot reach the fleet inbound, which behind a proxy or
        on a private network is the ordinary case rather than the exotic one.

    Before either of them come ``content.extra["inline_images"]``. Those are
    bytes a caller HANDED us — a draft holds photos before any upload has
    settled into a ref, so there is nothing for ``cdn.describe`` to resolve and
    nothing to fetch. They arrive already
    validated and bounded (``services._normalize_inline_images``) and go to
    the model as they are, except that a recognised signature corrects a wrong
    ``mime``; an unsupported or unrecognised image is not withheld here.

    ``MAX_MEDIA_PER_CASE`` covers both kinds together. Inline images fill it
    first, since nobody has seen them yet; refs take what is left, in order.

    Every branch that cannot produce a usable image LOGS and continues. A
    silent drop is what let a live stand screen text only for its entire
    lifetime while every case said "screened".

    ``failures``, when given, is filled with ``{ref: cause}`` for every ref
    that produced no image (see :data:`MEDIA_CAUSES`). ``sent_refs``, when given,
    collects the ref of every image that did not come inline, one entry per
    image, by URL or by bytes. Inline images always come first in the result.
    """
    import base64

    from stapel_core.comm import CommError, call

    from .conf import moderation_settings

    inline = list((content.extra or {}).get("inline_images") or ())
    images = [_inline_image(entry) for entry in inline]

    room = max(0, int(moderation_settings.MAX_MEDIA_PER_CASE) - len(images))
    refs = list(content.media or ())[:room]
    if not refs:
        return images
    tier = int(moderation_settings.MEDIA_SCREEN_TIER)
    transport = str(moderation_settings.MEDIA_TRANSPORT or "url").lower()
    for ref in refs:

        def _note(cause, ref=ref):
            if failures is not None:
                failures[str(ref)] = cause

        try:
            # "clean": signed links to the unwatermarked copies (stapel-cdn
            # 0.27+); an older CDN ignores the flag.
            described = call("cdn.describe", {"ref": str(ref), "clean": True}) or {}
        except (CommError, LookupError) as exc:
            # A media reference we cannot resolve is not a reason to abandon
            # the screening of the text next to it.
            logger.info("moderation: could not describe media ref %s", ref)
            from .services import _is_not_found

            gone = isinstance(exc, LookupError) or _is_not_found(exc)
            _note(MEDIA_CAUSE_GONE if gone else MEDIA_CAUSE_UNREACHABLE)
            continue
        variants = described.get("variants") or []
        best = None
        for variant in variants:
            width = int(variant.get("width") or 0)
            url = variant.get("url")
            if not url or width > tier:
                continue
            if best is None or width > int(best.get("width") or 0):
                best = variant
        if best is None and variants:
            best = variants[0]
        if not best or not best.get("url"):
            _note(MEDIA_CAUSE_GONE)
            continue

        # A watermarked rendition carries its clean copy (a short-lived signed
        # link): the model judges the photo, not the brand mark drawn on it.
        url = _absolute_url(str(best.get("clean_url") or best["url"]))
        if not url:
            logger.warning(
                "moderation: media ref %s resolves to the relative URL %s and "
                "STAPEL_MODERATION['MEDIA_BASE_URL'] is empty — the image is "
                "SKIPPED; the text is still screened (see moderation.W007)",
                ref,
                best["url"],
            )
            _note(MEDIA_CAUSE_CONFIGURATION)
            continue

        if transport != "data_b64":
            images.append({"url": url})
            if sent_refs is not None:
                sent_refs.append(str(ref))
            continue

        fetched = _fetch_image(url)
        if fetched is None:
            _note(MEDIA_CAUSE_UNREACHABLE)
            continue
        body, declared = fetched
        # Only the bytes say what they are: the ref's own mime describes the
        # ORIGINAL, not the resized variant fetched here, and a provider
        # refuses a request whose label contradicts the image.
        mime = sniff_image_type(body)
        if mime not in ACCEPTED_IMAGE_TYPES:
            logger.warning(
                "moderation: media ref %s is not one of %s "
                "(signature %s, Content-Type %s), skipped",
                ref,
                ", ".join(ACCEPTED_IMAGE_TYPES),
                mime or "unknown",
                declared or "absent",
            )
            _note(MEDIA_CAUSE_UNSUPPORTED)
            continue
        images.append(
            {"data_b64": base64.b64encode(body).decode("ascii"), "mime": mime}
        )
        if sent_refs is not None:
            sent_refs.append(str(ref))
    return images


def _ask(payload: dict, usage: dict) -> tuple:
    """One ``llm.complete`` call: ``(envelope, result, decision, confidence)``.

    Raises :class:`ScreeningUnavailable` on all three failure shapes. What the
    answer cost is added to ``usage`` first, so an unusable one is still billed.
    """
    from stapel_core.comm import CommError, call

    from .conf import moderation_settings

    # Level 1: the transport itself.
    try:
        envelope = call(
            "llm.complete",
            payload,
            timeout=float(moderation_settings.SCREEN_TIMEOUT_SECONDS),
        )
    except CommError as exc:
        raise ScreeningUnavailable(f"llm.complete unreachable: {exc}") from exc

    # Level 2: the envelope. THE line that makes retries happen at all.
    if not isinstance(envelope, dict) or envelope.get("status") != "ok":
        reason = (envelope or {}).get("reason") if isinstance(envelope, dict) else envelope
        raise ScreeningUnavailable(f"llm.complete returned failure: {reason!r}")

    spent = envelope.get("usage")
    for key, value in (spent if isinstance(spent, dict) else {}).items():
        both = isinstance(value, (int, float)) and isinstance(usage.get(key), (int, float))
        usage[key] = usage[key] + value if both else value

    # Level 3: the shape of the result.
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise ScreeningUnavailable(f"llm.complete result is not an object: {result!r}")
    decision = result.get("decision")
    if decision not in ("approved", "rejected", "needs_review"):
        raise ScreeningUnavailable(f"llm.complete returned decision {decision!r}")
    try:
        confidence = float(result.get("confidence"))
    except (TypeError, ValueError) as exc:
        raise ScreeningUnavailable("llm.complete returned no usable confidence") from exc
    return envelope, result, decision, confidence


def run_llm(case, content, *, reports=()) -> ScreeningResult:
    """Ask ``llm.complete`` for a schema-constrained verdict.

    Raises :class:`ScreeningUnavailable` on all three failure shapes. The
    prompt cache is disabled by the agent for schema and image requests, so
    every call here is paid in full — which is why ``MAX_MEDIA_PER_CASE`` and
    ``policy["media"]`` exist. A failed request that carried refs beside inline
    images, on either transport, is asked once more without the refs, which then
    count as skipped.
    """
    from . import metrics, prompts
    from .conf import moderation_settings
    from .registry import reasons_for_target, resolve_policy

    policy = resolve_policy(case.target_type)
    sanitized = replace(
        content, text=_sanitize(content.text), title=_sanitize(content.title)
    )
    payload = {
        "prompt": prompts.build_user_prompt(
            target_type=case.target_type,
            content=sanitized,
            reason_codes=list(reasons_for_target(case.target_type)),
            reports=reports,
        ),
        "system_prompt": prompts.SYSTEM_PROMPT,
        "model": moderation_settings.LLM_MODEL,
        "schema": prompts.OUTPUT_SCHEMA,
    }
    provider = moderation_settings.LLM_PROVIDER
    if provider:
        payload["provider"] = provider
    failures: dict = {}
    sent_refs: list = []
    if policy["media"]:
        images = _media_images(content, failures, sent_refs)
        if images:
            payload["images"] = images
        elif content.media:
            # The target HAS photos and not one of them could be turned into
            # something a model can look at. W007 catches the deployment that
            # could never resolve a variant URL; this is the row-level half,
            # and it was still live on a stand where W007 was satisfied — the
            # refs themselves did not resolve (`cdn.describe` answered
            # LookupError for every one), `_media_images` returned `[]`, the
            # `if images:` above quietly omitted the key, and the model
            # approved a listing on the strength of its title.
            #
            # Dropping ONE ref of several is still right: the text and the
            # other photos are real, and a partial view is a view. Dropping
            # ALL of them is a different sentence — this screening did not
            # happen — and a screener that cannot see what it was asked about
            # must abstain rather than answer.
            #
            # Until 0.8.0 that abstention was WRITTEN DOWN as `policy_default /
            # needs_review / media_unavailable` and the case joined the human
            # queue. The retry reasoning was right and the outcome was wrong:
            # not retrying is correct (an unknown ref stays unknown), but the
            # thing to do instead is park the case, not mint a verdict no
            # machine produced. `MediaUnresolvable` carries the refs and never
            # touches the ladder; `tasks.screen_case` decides where it lands.
            refs = tuple(str(ref) for ref in content.media)
            logger.warning(
                "moderation: case %s declares %s media ref(s) and none could be "
                "resolved for screening (%s) — parking rather than judging the "
                "text alone",
                case.id,
                len(refs),
                ", ".join(refs),
            )
            raise MediaUnresolvable(refs, causes=failures)

    usage: dict = {}
    dropped: list = []
    try:
        envelope, result, decision, confidence = _ask(payload, usage)
    except ScreeningUnavailable as exc:
        images = payload.get("images") or []
        inline = images[: len(images) - len(sent_refs)]
        if not (inline and sent_refs):
            raise
        # One ref the provider cannot fetch, or whose bytes it refuses, fails the
        # whole request, inline photos included. No failure says reliably that
        # this was why, so any of them earns one attempt without the refs: a ref
        # must not decide what happens to a photo the caller handed over.
        logger.warning(
            "moderation: case %s failed with %s ref(s) beside inline images (%s) — "
            "asking once more without the refs",
            case.id,
            len(sent_refs),
            exc,
        )
        dropped = sent_refs
        failures.update(dict.fromkeys(dropped, MEDIA_CAUSE_UNREACHABLE))
        envelope, result, decision, confidence = _ask(
            {**payload, "images": inline}, usage
        )
        # A rescued failure is still a failure of the provider. One that is not
        # rescued is counted by the caller, like any other.
        metrics.record_screen_failure(case.target_type, exc)

    reason_code = str(result.get("reason_code") or "")
    floor = float(moderation_settings.LLM_CONFIDENCE_FLOOR or 0)
    if confidence < floor:
        # A confident-sounding guess is still a guess. Below the floor the
        # decision is a person's to make, whatever the model said.
        decision = VerdictDecision.NEEDS_REVIEW
        reason_code = REASON_LOW_CONFIDENCE

    rationale = str(result.get("rationale") or "")
    if failures and decision != VerdictDecision.REJECTED:
        # Skipped is not checked: a photo the model never saw cannot be approved
        # on the strength of the ones it did. The note leads with it because
        # that is what the case card shows a moderator.
        if decision == VerdictDecision.APPROVED:
            decision = VerdictDecision.NEEDS_REVIEW
            reason_code = REASON_MEDIA_UNAVAILABLE
        unseen = ", ".join(
            f"{ref} ({'the request carrying it failed' if ref in dropped else cause})"
            for ref, cause in failures.items()
        )
        rationale = f"{len(failures)} photo(s) not screened: {unseen}. {rationale}"

    return ScreeningResult(
        decision=decision,
        source=VerdictSource.LLM,
        reason_code=reason_code,
        rationale=rationale[:500],
        confidence=confidence,
        # The prompt names every ref, so the model can cite one it was not shown.
        # Those known to be skipped are dropped; a ref past MAX_MEDIA_PER_CASE is
        # not recorded as skipped and can still be cited.
        media_flags=tuple(
            flag for flag in result.get("media_flags") or () if str(flag) not in failures
        ),
        # The prompt version rides along with the provider/size so a
        # verdict stays attributable after the prompt is rewritten.
        model=f"{envelope.get('model') or moderation_settings.LLM_MODEL}"
        f"@prompt{prompts.PROMPT_VERSION}",
        usage=usage,
        skipped_media=failures,
    )


# ── The shipped screener ─────────────────────────────────────────────


def default_screener(case, content, *, reports=()) -> ScreeningResult:
    """Rules first, then the LLM. The value of ``SCREENER`` by default."""
    hit = run_rules(case, content)
    if hit is not None:
        return hit
    return run_llm(case, content, reports=reports)


def get_screener():
    """The configured screener callable (``import_strings`` resolves it)."""
    from .conf import moderation_settings

    return moderation_settings.SCREENER


__all__ = [
    "ACCEPTED_IMAGE_TYPES",
    "MEDIA_CAUSES",
    "MEDIA_CAUSE_CONFIGURATION",
    "MEDIA_CAUSE_GONE",
    "MEDIA_CAUSE_UNREACHABLE",
    "MEDIA_CAUSE_UNSUPPORTED",
    "MediaUnresolvable",
    "ScreeningResult",
    "ScreeningUnavailable",
    "default_screener",
    "get_screener",
    "run_llm",
    "run_rules",
    "sniff_image_type",
]
