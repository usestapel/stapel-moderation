"""Draft screening: a refusal at the composer, and it has to be appealable.

Every other entry into this module is asynchronous — a case is opened, a
comm-Task screens it, the verdict lands later — which is the right shape for
content that is already live. It is the wrong shape for the moment a person
presses Publish: an obviously non-compliant photo goes out and is taken down
afterwards, and the author learns about the rules from a takedown letter.

``services.screen_draft`` is the synchronous half, and the whole weight of
this file is on the two properties that make it honest rather than a
convenience wrapper:

1. **A refusal is a real, appealable decision.** Not a boolean the composer
   invented — a persisted ``Case`` with a ``Verdict``, resolved, carrying the
   appeal address DSA Art. 17 requires, and accepted by the existing
   ``open_appeal`` unchanged.
2. **An approval persists nothing.** Every draft of every user would
   otherwise become a row in the human queue, and a queue nobody can work is
   a queue nobody works.

And the one that is not a property but a scar: a screener that could not
answer never returns ``allowed=True``.
"""
import pytest
from stapel_core.comm import CommError

from stapel_moderation import services
from stapel_moderation.models import (
    Case,
    CaseState,
    Verdict,
    VerdictDecision,
    VerdictSource,
)

pytestmark = pytest.mark.django_db


def _draft(**kwargs):
    return services.TargetContent(
        title=kwargs.pop("title", "A bicycle"),
        text=kwargs.pop("text", "Barely used, good condition."),
        language="en",
        media=tuple(kwargs.pop("media", ())),
        author_id=kwargs.pop("author_id", ""),
    )


# ── The approved half: allowed, and nothing is written down ──────────


def test_an_approved_draft_is_allowed_and_persists_no_case(
    content_double, llm_double, author_user
):
    result = services.screen_draft(
        target_type="listing",
        content=_draft(author_id=str(author_user.pk)),
        subject_user_id=author_user.pk,
    )

    assert result.allowed is True
    assert result.decision == VerdictDecision.APPROVED
    assert result.case_id is None
    assert result.appeal_url == ""
    assert Case.objects.count() == 0


# ── The refused half: a real case, and a real appeal ─────────────────


def test_a_rejected_draft_persists_a_resolved_case_with_a_verdict(
    content_double, llm_double, author_user
):
    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "illegal",
        "rationale": "Depicts a prohibited item.",
        "confidence": 0.96,
    }

    result = services.screen_draft(
        target_type="listing",
        content=_draft(author_id=str(author_user.pk)),
        subject_user_id=author_user.pk,
    )

    assert result.allowed is False
    assert result.decision == VerdictDecision.REJECTED
    assert result.reason_code == "illegal"
    assert result.rationale == "Depicts a prohibited item."
    assert result.case_id

    case = Case.objects.get(pk=result.case_id)
    assert case.state == CaseState.RESOLVED
    assert case.origin == "draft"
    assert str(case.subject_user_id) == str(author_user.pk)
    verdict = case.verdicts.get()
    assert verdict.decision == VerdictDecision.REJECTED
    assert verdict.source == VerdictSource.LLM


def test_a_refused_draft_can_be_appealed_through_the_existing_flow(
    content_double, llm_double, author_user
):
    """The hard requirement. An inline refusal that cannot be appealed is a
    silent moderation decision, which is the thing DSA Art. 20 forbids."""
    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "illegal",
        "rationale": "Depicts a prohibited item.",
        "confidence": 0.96,
    }

    result = services.screen_draft(
        target_type="listing",
        content=_draft(author_id=str(author_user.pk)),
        subject_user_id=author_user.pk,
    )
    case = Case.objects.get(pk=result.case_id)

    appeal = services.open_appeal(
        case, appellant_id=author_user.pk, body="The photo is of a toy."
    )

    assert appeal.case_id == case.id


def test_the_appeal_url_is_the_configured_template(
    content_double, llm_double, author_user, settings
):
    settings.STAPEL_MODERATION = {
        "APPEAL_URL_TEMPLATE": "https://example.test/appeals/{case_id}"
    }
    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "adult",
        "rationale": "Adult content.",
        "confidence": 0.91,
    }

    result = services.screen_draft(
        target_type="listing", content=_draft(), subject_user_id=author_user.pk
    )

    assert result.appeal_url == f"https://example.test/appeals/{result.case_id}"


def test_a_rules_hit_refuses_a_draft_without_paying_for_a_completion(
    content_double, llm_double, author_user
):
    from stapel_moderation.registry import register_rule

    register_rule(
        "weapons",
        {
            "pattern": r"\b(rifle|handgun)\b",
            "decision": "rejected",
            "severity": 4,
            "reason_code": "illegal",
        },
    )

    result = services.screen_draft(
        target_type="listing",
        content=_draft(text="Selling a hunting rifle, barely used."),
        subject_user_id=author_user.pk,
    )

    assert result.allowed is False
    assert llm_double["calls"] == []
    assert Case.objects.get(pk=result.case_id).verdicts.get().source == VerdictSource.RULE


# ── Unavailability never becomes permission ──────────────────────────


def test_an_unavailable_screener_never_allows_the_draft(
    content_double, llm_double, author_user
):
    """The failure that made this module exist, at the new entry point.

    ``llm.complete`` answers a provider outage with a 200 and a failure
    envelope. A draft entry that read that as "nothing objectionable found"
    would publish exactly what nobody screened, inline and instantly.
    """
    llm_double["envelope"] = {"status": "failure", "reason": "provider down"}

    result = services.screen_draft(
        target_type="listing", content=_draft(), subject_user_id=author_user.pk
    )

    assert result.allowed is False
    assert result.decision == VerdictDecision.NEEDS_REVIEW
    assert result.reason_code == "screening_unavailable"
    # And NOTHING is written down (0.7.0). The caller still hears "no", which
    # is the assertion this test exists for; what it must not do is mint a
    # case carrying a machine verdict nobody rendered, against a synthetic
    # key nothing can ever re-read. That combination produced 69 undecidable
    # queue rows on a client stand and 207 screening failures retrying them.
    assert not result.case_id
    assert Case.objects.count() == 0
    assert Verdict.objects.count() == 0


def test_screening_disabled_holds_the_draft_rather_than_clearing_it(
    content_double, settings, author_user
):
    """No automatic screener at all is ``ON_SCREENING_UNAVAILABLE``, and its
    shipped value holds."""
    settings.STAPEL_MODERATION = {"SCREEN_ENABLED": False}

    result = services.screen_draft(
        target_type="listing", content=_draft(), subject_user_id=author_user.pk
    )

    assert result.allowed is False
    assert result.reason_code == "screening_unavailable"


def test_the_confession_switch_is_honoured_for_drafts_too(
    content_double, llm_double, settings, author_user
):
    """``ON_SCREENING_FAILURE="approve"`` trades safety for availability, and
    it is entitled to do that here as well — loudly, through the same setting
    and the same W001 warning, never through a quiet default."""
    settings.STAPEL_MODERATION = {"ON_SCREENING_FAILURE": "approve"}
    llm_double["envelope"] = {"status": "failure", "reason": "provider down"}

    result = services.screen_draft(
        target_type="listing", content=_draft(), subject_user_id=author_user.pk
    )

    assert result.allowed is True
    assert Case.objects.count() == 0


# ── The comm Function ────────────────────────────────────────────────


def test_the_comm_function_screens_a_draft_that_has_no_stored_target(
    content_double, llm_double, author_user
):
    """There is no target to fetch content from — the payload IS the content."""
    from stapel_core.comm import call

    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "adult",
        "rationale": "Adult content.",
        "confidence": 0.93,
    }

    answer = call(
        "moderation.screen_draft",
        {
            "target_type": "listing",
            "title": "A bicycle",
            "text": "Barely used, good condition.",
            "language": "en",
            "media": [],
            "author_id": str(author_user.pk),
        },
    )

    assert answer["allowed"] is False
    assert answer["decision"] == VerdictDecision.REJECTED
    assert answer["reason_code"] == "adult"
    assert answer["case_id"]
    assert Case.objects.get(pk=answer["case_id"]).state == CaseState.RESOLVED


def test_the_comm_function_approves_without_touching_the_queue(
    content_double, llm_double, author_user
):
    from stapel_core.comm import call

    answer = call(
        "moderation.screen_draft",
        {
            "target_type": "listing",
            "title": "A bicycle",
            "text": "Barely used, good condition.",
            "author_id": str(author_user.pk),
        },
    )

    assert answer["allowed"] is True
    assert answer["case_id"] is None
    assert Case.objects.count() == 0


def test_a_draft_verdict_does_not_announce_a_target_that_does_not_exist(
    content_double, llm_double, author_user, captured_events
):
    """No ``moderation.completed`` for a draft.

    The topic is an INSTRUCTION to the target module — stapel-listings applies
    it to the listing named by target_key — and a draft has no listing. An
    announcement about a key nobody owns is, on this bus, either a permanent
    "unknown listing" log line or a payload redelivered forever.
    """
    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "illegal",
        "rationale": "Prohibited.",
        "confidence": 0.95,
    }

    services.screen_draft(
        target_type="listing", content=_draft(), subject_user_id=author_user.pk
    )

    assert not [e for e in captured_events if e.event_type == "moderation.completed"]


# ── Inline image bytes: a draft has bytes and no ref ─────────────────


def _blob(size: int = 32) -> str:
    import base64

    return base64.b64encode(b"\xff\xd8\xff" + b"x" * size).decode("ascii")


@pytest.fixture
def hostile_cdn():
    """A ``cdn.describe`` that fails the test if anything calls it.

    Inline bytes have no ref to describe. Reaching for the CDN here would not
    merely be wasteful — it would fail, and a failed image resolution is a
    dropped image, which is how a screener answers "nothing objectionable"
    about a photo it never saw.
    """
    from stapel_core.comm import function

    @function("cdn.describe")
    def _describe(payload):
        raise AssertionError(
            f"cdn.describe was called for an inline draft image: {payload!r}"
        )

    return _describe


def test_inline_image_bytes_reach_the_model_without_the_cdn(
    content_double, llm_double, hostile_cdn, author_user
):
    """A draft holds raw photo bytes before any CDN upload has settled: there
    is no ref for ``cdn.describe`` to resolve, and waiting for one would mean
    the composer cannot be answered."""
    blob = _blob()

    result = services.screen_draft(
        target_type="listing",
        content=_draft(),
        subject_user_id=author_user.pk,
        images=[{"data_b64": blob, "mime": "image/jpeg"}],
    )

    assert result.allowed is True
    assert llm_double["calls"][0]["images"] == [
        {"data_b64": blob, "mime": "image/jpeg"}
    ]


def test_a_mislabelled_inline_image_is_sent_as_what_it_is(
    content_double, llm_double, hostile_cdn, author_user
):
    """The caller's label is a claim; the signature of the bytes is the fact."""
    import base64

    blob = base64.b64encode(b"RIFF\x1a\x00\x00\x00WEBPVP8 " + b"x" * 80).decode("ascii")

    services.screen_draft(
        target_type="listing",
        content=_draft(),
        subject_user_id=author_user.pk,
        images=[{"data_b64": blob, "mime": "image/jpeg"}],
    )

    assert llm_double["calls"][0]["images"] == [{"data_b64": blob, "mime": "image/webp"}]


@pytest.mark.parametrize(
    "body",
    [b"\x00\x00\x00\x18ftypheic" + b"x" * 80, b"not an image at all" * 4],
    ids=["heic", "unknown"],
)
def test_an_unsupported_inline_image_keeps_the_callers_label(
    content_double, llm_double, hostile_cdn, author_user, body
):
    import base64

    entry = {"data_b64": base64.b64encode(body).decode("ascii"), "mime": "image/jpeg"}

    services.screen_draft(
        target_type="listing",
        content=_draft(),
        subject_user_id=author_user.pk,
        images=[entry],
    )

    assert llm_double["calls"][0]["images"] == [entry]


@pytest.mark.parametrize(
    "data_b64",
    ["data:image/png;base64,iVBORw0KGgo=", "UklG\nRhoA\nAABX", "abcde", ""],
    ids=["data-uri", "wrapped", "bad-padding", "empty"],
)
def test_undecodable_inline_bytes_never_break_the_screener(data_b64):
    """A host ``content_function`` can fill ``inline_images`` past validation."""
    from stapel_moderation.screening import _media_images

    entry = {"data_b64": data_b64, "mime": "image/jpeg"}
    content = services.TargetContent(text="x", extra={"inline_images": (entry,)})

    assert _media_images(content) == [entry]


@pytest.mark.parametrize("second", [b"<html>", b"\xff\xd8\xff\xe0"], ids=["bad", "good"])
def test_a_draft_with_a_photo_nobody_saw_is_not_allowed(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user, second
):
    from stapel_moderation import screening

    settings.STAPEL_MODERATION = {
        "MEDIA_TRANSPORT": "data_b64",
        "MEDIA_BASE_URL": "https://cdn.internal.test",
    }
    cdn_double["snapshots"]["product/second"] = {
        "ref": "product/second",
        "variants": [{"url": "/media/second", "width": 500}],
    }
    monkeypatch.setattr(
        screening,
        "_fetch_image",
        lambda url: (second if "second" in url else b"\xff\xd8\xff\xe0", "image/jpeg"),
    )

    result = services.screen_draft(
        target_type="listing",
        content=_draft(media=["product/802d669", "product/second"]),
        subject_user_id=author_user.pk,
    )

    if second == b"<html>":
        assert result.allowed is False
        assert result.decision == "needs_review"
        assert result.reason_code == "media_unavailable"
        assert "product/second" in result.rationale
        assert result.case_id
    else:
        assert result.allowed is True
        assert result.case_id is None


@pytest.mark.parametrize("ref", ["product/never-uploaded", "product/802d669"])
@pytest.mark.parametrize("policy", ["hold", "approve", "reject"])
def test_a_draft_with_no_usable_photo_is_answered_not_raised(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user, ref, policy
):
    """A caller that gets an exception instead of an answer may publish anyway."""
    from stapel_moderation import screening

    settings.STAPEL_MODERATION = {
        "MEDIA_TRANSPORT": "data_b64",
        "MEDIA_BASE_URL": "https://cdn.internal.test",
        "ON_SCREENING_FAILURE": policy,
    }
    monkeypatch.setattr(screening, "_fetch_image", lambda url: (b"<html>", "text/html"))

    result = services.screen_draft(
        target_type="listing",
        content=_draft(media=[ref]),
        subject_user_id=author_user.pk,
    )

    assert llm_double["calls"] == []
    assert result.allowed is False
    if policy == "reject" and ref == "product/802d669":
        assert result.decision == "rejected"
        assert result.case_id, "a rejection is appealable"
    else:
        assert result.decision == "needs_review"
        assert result.reason_code == "media_unavailable"
        assert result.case_id is None


def test_a_non_image_mime_is_refused_loudly(content_double, llm_double, author_user):
    """Refused, not skipped. A dropped image would come back as allowed=True
    about content nobody screened — the very failure this release fixes."""
    with pytest.raises(services.InvalidDraftImage):
        services.screen_draft(
            target_type="listing",
            content=_draft(),
            images=[{"data_b64": _blob(), "mime": "application/pdf"}],
        )
    assert llm_double["calls"] == []


def test_undecodable_bytes_are_refused_loudly(content_double, llm_double, author_user):
    with pytest.raises(services.InvalidDraftImage):
        services.screen_draft(
            target_type="listing",
            content=_draft(),
            images=[{"data_b64": "not base64 at all!!", "mime": "image/png"}],
        )


def test_more_inline_images_than_the_cap_is_refused(
    content_double, llm_double, settings, author_user
):
    """Truncating to the cap would screen four photos out of ten and answer
    about all ten."""
    settings.STAPEL_MODERATION = {"MAX_MEDIA_PER_CASE": 1}

    with pytest.raises(services.InvalidDraftImage):
        services.screen_draft(
            target_type="listing",
            content=_draft(),
            images=[
                {"data_b64": _blob(), "mime": "image/jpeg"},
                {"data_b64": _blob(), "mime": "image/jpeg"},
            ],
        )


def test_inline_images_over_the_total_byte_cap_are_refused(
    content_double, llm_double, settings, author_user
):
    settings.STAPEL_MODERATION = {"MAX_INLINE_IMAGE_BYTES": 16}

    with pytest.raises(services.InvalidDraftImage):
        services.screen_draft(
            target_type="listing",
            content=_draft(),
            images=[{"data_b64": _blob(4096), "mime": "image/jpeg"}],
        )


def test_cdn_refs_still_work_for_a_draft_that_has_them(
    content_double, cdn_double, llm_double, settings, author_user
):
    """Both doors stay open: a draft has bytes and no ref, a published listing
    has a ref and no bytes, and both must be screened."""
    settings.STAPEL_MODERATION = {"MEDIA_BASE_URL": "https://cdn.example.test"}

    services.screen_draft(
        target_type="listing",
        content=_draft(media=["product/802d669"]),
        subject_user_id=author_user.pk,
    )

    assert llm_double["calls"][0]["images"] == [
        {"url": "https://cdn.example.test/media/cdn/product/802d669/1080w.webp"}
    ]


# ── Both doors in one request ────────────────────────────────────────


REF_IMAGE = {"url": "https://cdn.example.test/media/cdn/product/802d669/1080w.webp"}


def _both_doors(settings, author_user, *, inline, media, **conf):
    """Screen one draft that carries inline bytes AND refs; returns the inline
    entries beside the answer."""
    settings.STAPEL_MODERATION = {"MEDIA_BASE_URL": "https://cdn.example.test", **conf}
    entries = [{"data_b64": _blob(32 + n), "mime": "image/jpeg"} for n in range(inline)]
    result = services.screen_draft(
        target_type="listing",
        content=_draft(media=media),
        subject_user_id=author_user.pk,
        images=entries,
    )
    return entries, result


def test_a_draft_with_both_inline_images_and_refs_is_screened_on_both(
    content_double, cdn_double, llm_double, settings, author_user
):
    entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"]
    )

    assert [c["ref"] for c in cdn_double["calls"]] == ["product/802d669"]
    assert llm_double["calls"][0]["images"] == [*entries, REF_IMAGE]
    assert result.allowed is True


def test_an_unusable_ref_beside_a_usable_inline_image_is_not_allowed(
    content_double, cdn_double, llm_double, settings, author_user
):
    entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/never-uploaded"]
    )

    assert [c["ref"] for c in cdn_double["calls"]] == ["product/never-uploaded"]
    assert llm_double["calls"][0]["images"] == entries
    assert result.allowed is False
    assert result.decision == "needs_review"
    assert result.reason_code == "media_unavailable"
    assert "product/never-uploaded (gone)" in result.rationale


@pytest.mark.parametrize(
    ("inline", "described"),
    [(1, ["product/802d669", "product/second"]), (2, ["product/802d669"]), (3, [])],
)
def test_inline_images_fill_the_limit_before_refs(
    content_double, cdn_double, llm_double, settings, author_user, inline, described
):
    """``MAX_MEDIA_PER_CASE`` covers both doors together: inline first, then the
    refs in their own order. Refs past the limit are not requested."""
    cdn_double["snapshots"]["product/second"] = cdn_double["snapshots"]["product/802d669"]

    entries, _result = _both_doors(
        settings, author_user, inline=inline,
        media=["product/802d669", "product/second"], MAX_MEDIA_PER_CASE=3,
    )

    assert [c["ref"] for c in cdn_double["calls"]] == described
    assert llm_double["calls"][0]["images"] == [*entries, *[REF_IMAGE] * len(described)]


APPROVES = {"decision": "approved", "reason_code": "", "rationale": "Fine.", "confidence": 0.95}
REJECTS = {"decision": "rejected", "reason_code": "adult", "rationale": "Adult.", "confidence": 0.95}
FAILS = {"status": "failure", "reason": "could not download image"}
POLICIES = ["hold", "approve", "reject"]
TRANSPORTS = ["url", "data_b64"]
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 16


def _ref_image(transport):
    """What the ref becomes in the request."""
    import base64

    if transport == "url":
        return REF_IMAGE
    return {"data_b64": base64.b64encode(JPEG).decode("ascii"), "mime": "image/jpeg"}


@pytest.fixture
def ref_bytes(monkeypatch):
    from stapel_moderation import screening

    monkeypatch.setattr(screening, "_fetch_image", lambda url: (JPEG, "image/jpeg"))


def _provider(monkeypatch, llm_double, inline_answer, *, with_refs=FAILS):
    """A provider that refuses a whole request over the ref's image, by URL or by
    bytes. ``inline_answer`` is what it says without it; ``None`` fails that too.
    ``with_refs`` is the failure itself: an envelope, or an exception to raise."""
    from stapel_core import comm

    real = comm.call

    def _call(name, payload, **kwargs):
        if name == "llm.complete":
            refs = [_ref_image(transport) for transport in TRANSPORTS]
            dead = any(image in refs for image in payload.get("images") or ())
            ok = {"status": "ok", "result": inline_answer, "usage": {"input_tokens": 10}}
            if dead and isinstance(with_refs, Exception):
                llm_double["calls"].append(payload)
                raise with_refs
            failed = with_refs if dead else FAILS
            llm_double["envelope"] = failed if dead or inline_answer is None else ok
        return real(name, payload, **kwargs)

    monkeypatch.setattr(comm, "call", _call)


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    ("answer", "decision", "reason"),
    [(REJECTS, "rejected", "adult"), (APPROVES, "needs_review", "media_unavailable")],
    ids=["violating", "clean"],
)
def test_a_ref_that_fails_the_request_does_not_hide_the_inline_photo(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user,
    ref_bytes, transport, policy, answer, decision, reason,
):
    """The inline photo is judged on its own, whatever the failure policy."""
    from stapel_moderation.models import Case, CaseEvent, CaseEventKind

    _provider(monkeypatch, llm_double, answer)

    entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"],
        ON_SCREENING_FAILURE=policy, MEDIA_TRANSPORT=transport,
    )

    assert (result.allowed, result.decision, result.reason_code) == (False, decision, reason)
    assert [c["images"] for c in llm_double["calls"]] == [
        [*entries, _ref_image(transport)], entries,
    ]
    row = CaseEvent.objects.get(
        case=Case.objects.get(pk=result.case_id), kind=CaseEventKind.VERDICT
    )
    assert row.payload["skipped_media"] == {"product/802d669": "unreachable"}


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    ("inline", "calls"),
    [(1, 2), (0, 1)],
    ids=["one retry, never a loop", "refs only, nothing to fall back to"],
)
@pytest.mark.parametrize(
    ("policy", "allowed", "decision", "has_case"),
    [
        ("hold", False, "needs_review", False),
        ("approve", True, "approved", False),
        ("reject", False, "rejected", True),
    ],
)
def test_with_no_inline_answer_the_policy_decides(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user,
    ref_bytes, transport, inline, calls, policy, allowed, decision, has_case,
):
    _provider(monkeypatch, llm_double, None)

    _entries, result = _both_doors(
        settings, author_user, inline=inline, media=["product/802d669"],
        ON_SCREENING_FAILURE=policy, MEDIA_TRANSPORT=transport,
    )

    assert len(llm_double["calls"]) == calls
    assert (result.allowed, result.decision) == (allowed, decision)
    assert result.reason_code == "screening_unavailable"
    assert bool(result.case_id) is has_case


UNUSABLE = {
    "status": "ok",
    "result": {"decision": "maybe"},
    "usage": {"input_tokens": 100, "output_tokens": 20},
}


@pytest.mark.parametrize(
    ("with_refs", "usage"),
    [
        (CommError("connection reset"), {"input_tokens": 10}),
        (UNUSABLE, {"input_tokens": 110, "output_tokens": 20}),
    ],
    ids=["transport-error", "unusable-result"],
)
def test_any_failure_of_the_first_request_earns_the_retry(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user,
    with_refs, usage,
):
    """...and an answer that was paid for is on the bill even when unusable."""
    from stapel_moderation.models import Case

    _provider(monkeypatch, llm_double, REJECTS, with_refs=with_refs)

    _entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"]
    )

    assert len(llm_double["calls"]) == 2
    assert (result.decision, result.reason_code) == ("rejected", "adult")
    assert Case.objects.get(pk=result.case_id).last_verdict.usage == usage


def test_an_unsure_retry_is_a_low_confidence_review(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user
):
    _provider(monkeypatch, llm_double, {**REJECTS, "confidence": 0.1})

    _entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"]
    )

    assert len(llm_double["calls"]) == 2
    assert (result.allowed, result.decision, result.reason_code) == (
        False, "needs_review", "low_confidence",
    )


@pytest.mark.parametrize("inline_answer", [REJECTS, None], ids=["rescued", "not-rescued"])
def test_a_first_failure_is_counted_once_rescued_or_not(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user,
    inline_answer,
):
    from stapel_moderation import metrics

    counted = []
    monkeypatch.setattr(
        metrics,
        "record_screen_failure",
        lambda target_type, error: counted.append((target_type, type(error).__name__)),
    )
    _provider(monkeypatch, llm_double, inline_answer)

    _both_doors(settings, author_user, inline=1, media=["product/802d669"])

    assert counted == [("listing", "ScreeningUnavailable")]


def test_the_note_blames_the_failed_request_not_the_photo_host(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user
):
    _provider(monkeypatch, llm_double, APPROVES)

    _entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"]
    )

    assert result.rationale == (
        "1 photo(s) not screened: product/802d669 "
        "(the request carrying it failed). Fine."
    )


def test_evidence_never_cites_a_photo_nobody_saw(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user
):
    from stapel_moderation.models import Case

    _provider(
        monkeypatch, llm_double, {**REJECTS, "media_flags": ["product/802d669", "image 1"]}
    )

    _entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"]
    )

    verdict = Case.objects.get(pk=result.case_id).last_verdict
    assert verdict.evidence["media_refs"] == ["image 1"]


def test_inline_images_alone_are_not_asked_twice(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user
):
    _provider(monkeypatch, llm_double, None)

    _both_doors(settings, author_user, inline=1, media=[])

    assert len(llm_double["calls"]) == 1


@pytest.mark.parametrize("broken_first", [True, False])
def test_the_retry_keeps_every_inline_image_whatever_was_skipped_before(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user,
    broken_first,
):
    """A ref skipped before sending took no place in the request."""
    from stapel_moderation import screening
    from stapel_moderation.models import Case, CaseEvent, CaseEventKind

    snapshot = cdn_double["snapshots"]["product/802d669"]
    cdn_double["snapshots"]["product/broken"] = {
        **snapshot,
        "ref": "product/broken",
        "variants": [{**snapshot["variants"][0], "url": "/media/cdn/broken.webp"}],
    }
    monkeypatch.setattr(
        screening,
        "_fetch_image",
        lambda url: (b"<html>" if "broken" in url else JPEG, "image/jpeg"),
    )
    _provider(monkeypatch, llm_double, REJECTS)

    media = ["product/broken", "product/802d669"]
    entries, result = _both_doors(
        settings, author_user, inline=2, media=media if broken_first else media[::-1],
        MEDIA_TRANSPORT="data_b64",
    )

    assert [c["images"] for c in llm_double["calls"]] == [
        [*entries, _ref_image("data_b64")], entries,
    ]
    row = CaseEvent.objects.get(
        case=Case.objects.get(pk=result.case_id), kind=CaseEventKind.VERDICT
    )
    assert row.payload["skipped_media"] == {
        "product/broken": "unsupported",
        "product/802d669": "unreachable",
    }


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    ("answer", "decision", "state"),
    [(REJECTS, "rejected", "resolved"), (APPROVES, "needs_review", "queued")],
    ids=["violating", "clean"],
)
def test_a_listing_with_inline_images_takes_the_same_path(
    content_double, llm_double, cdn_double, settings, monkeypatch,
    ref_bytes, transport, policy, answer, decision, state,
):
    """A ``content_function`` may hand over ``inline_images`` of its own."""
    from stapel_core.comm import mutate_and_emit

    settings.STAPEL_MODERATION = {
        "MEDIA_BASE_URL": "https://cdn.example.test",
        "ON_SCREENING_FAILURE": policy,
        "MEDIA_TRANSPORT": transport,
    }
    entry = {"data_b64": _blob(), "mime": "image/jpeg"}
    monkeypatch.setattr(
        services,
        "fetch_content",
        lambda *args, **kwargs: services.TargetContent(
            text="A bicycle", media=("product/802d669",), extra={"inline_images": [entry]}
        ),
    )
    _provider(monkeypatch, llm_double, answer)

    with mutate_and_emit() as emit_event:
        case, _created = services.open_case(
            "listing", "42", origin="submission", emit_event=emit_event
        )
    with mutate_and_emit() as emit_event:
        services.start_screening(case, emit_event=emit_event)

    case.refresh_from_db()
    assert [c["images"] for c in llm_double["calls"]] == [
        [entry, _ref_image(transport)], [entry],
    ]
    assert case.screen_attempts == 1
    assert (case.state, case.last_verdict.decision) == (state, decision)


def test_both_doors_over_data_b64_send_only_bytes(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user
):
    import base64

    from stapel_moderation import screening

    monkeypatch.setattr(screening, "_fetch_image", lambda url: (JPEG, "image/webp"))

    entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"],
        MEDIA_TRANSPORT="data_b64",
    )

    fetched = {"data_b64": base64.b64encode(JPEG).decode("ascii"), "mime": "image/jpeg"}
    assert llm_double["calls"][0]["images"] == [*entries, fetched]
    assert result.allowed is True


@pytest.mark.parametrize(
    ("cause", "fetched", "base"),
    [
        ("unsupported", (b"<html>", "text/html"), "https://cdn.example.test"),
        ("unreachable", None, "https://cdn.example.test"),
        ("configuration", (JPEG, "image/jpeg"), ""),
    ],
)
def test_every_cause_beside_a_usable_inline_image_is_not_allowed(
    content_double, cdn_double, llm_double, settings, monkeypatch, author_user,
    cause, fetched, base,
):
    from stapel_moderation import screening

    monkeypatch.setattr(screening, "_fetch_image", lambda url: fetched)

    entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"],
        MEDIA_TRANSPORT="data_b64", MEDIA_BASE_URL=base,
    )

    assert llm_double["calls"][0]["images"] == entries
    assert result.allowed is False
    assert result.reason_code == "media_unavailable"
    assert f"product/802d669 ({cause})" in result.rationale


@pytest.fixture(
    params=[
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n\xff\xd8\xff",
        b"HTTP/1.1 200 OK\r\nContent-Length: 4000\r\n\r\n\xff\xd8\xff",
        b"not http at all\r\n\r\n",
    ],
    ids=["truncated-chunk", "short-body", "garbage-status-line"],
)
def broken_origin(request, monkeypatch):
    """A real HTTP origin that answers wrongly and hangs up."""
    import socketserver
    import threading

    class _Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)
            self.request.sendall(request.param)

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_address[1]}"
        server.shutdown()
        thread.join()


def test_a_broken_origin_does_not_lose_the_answer_about_the_inline_image(
    content_double, cdn_double, llm_double, settings, author_user, broken_origin
):
    """The model rejects the inline photo; the ref's origin breaks mid-answer."""
    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "adult",
        "rationale": "Adult content.",
        "confidence": 0.94,
    }

    entries, result = _both_doors(
        settings, author_user, inline=1, media=["product/802d669"],
        MEDIA_TRANSPORT="data_b64", MEDIA_BASE_URL=broken_origin,
    )

    assert llm_double["calls"][0]["images"][0] == entries[0]
    assert result.decision == "rejected"
    assert result.reason_code == "adult"


def test_a_broken_origin_leaves_a_refs_only_draft_answered(
    content_double, cdn_double, llm_double, settings, author_user, broken_origin
):
    _entries, result = _both_doors(
        settings, author_user, inline=0, media=["product/802d669"],
        MEDIA_TRANSPORT="data_b64", MEDIA_BASE_URL=broken_origin,
    )

    assert result.allowed is False


def test_the_comm_function_carries_inline_images(
    content_double, llm_double, hostile_cdn, author_user
):
    from stapel_core.comm import call

    blob = _blob()
    llm_double["envelope"]["result"] = {
        "decision": "rejected",
        "reason_code": "adult",
        "rationale": "Adult content.",
        "confidence": 0.94,
    }

    answer = call(
        "moderation.screen_draft",
        {
            "target_type": "listing",
            "title": "A bicycle",
            "text": "Barely used.",
            "language": "ru",
            "author_id": str(author_user.pk),
            "images": [{"data_b64": blob, "mime": "image/jpeg"}],
        },
    )

    assert set(answer) >= {
        "allowed",
        "decision",
        "reason_code",
        "rationale",
        "confidence",
        "case_id",
        "appeal_url",
    }
    assert answer["allowed"] is False
    assert llm_double["calls"][0]["images"] == [{"data_b64": blob, "mime": "image/jpeg"}]


# --- W008: the comm timeout a synchronous screen needs ---------------------


def test_a_comm_timeout_below_the_screen_timeout_is_named(settings):
    """The defect this closes is a timeout that DEFEATS a gate.

    `moderation.screen_draft` is the one Function in this module a caller
    waits on, and a live screening measured ~3s. Under core's 5s default
    FUNCTION_TIMEOUT it is one slow model away from a TimeoutError — and
    every caller's answer to a timeout is its fail-open branch, because a
    screener that cannot answer must never block a seller. So the timeout
    silently converts "screen this draft" into "do not screen this draft",
    while both the endpoint and the gate keep reporting success.

    A warning rather than an error: a deployment that never calls the
    Function synchronously is entitled to core's default.
    """
    from stapel_moderation.checks import check_screen_draft_timeout

    settings.STAPEL_COMM = {"FUNCTION_TIMEOUT": 5.0}
    settings.STAPEL_MODERATION = {"SCREEN_TIMEOUT_SECONDS": 60}
    findings = check_screen_draft_timeout(None)
    assert [f.id for f in findings] == ["stapel_moderation.W008"]
    assert "5" in str(findings[0]) and "60" in str(findings[0])


def test_a_named_timeout_silences_it(settings):
    """The fix the check points at, in the form core 0.58.0 gives it."""
    from stapel_moderation.checks import check_screen_draft_timeout

    settings.STAPEL_COMM = {
        "FUNCTION_TIMEOUT": 5.0,
        "FUNCTION_TIMEOUTS": {"moderation.screen_draft": 60.0},
    }
    settings.STAPEL_MODERATION = {"SCREEN_TIMEOUT_SECONDS": 60}
    assert check_screen_draft_timeout(None) == []


def test_a_prefix_entry_silences_it_too(settings):
    from stapel_moderation.checks import check_screen_draft_timeout

    settings.STAPEL_COMM = {
        "FUNCTION_TIMEOUT": 5.0,
        "FUNCTION_TIMEOUTS": {"moderation.": 90.0},
    }
    settings.STAPEL_MODERATION = {"SCREEN_TIMEOUT_SECONDS": 60}
    assert check_screen_draft_timeout(None) == []


def test_a_generous_global_timeout_silences_it(settings):
    """A deployment that raised the global number has already answered."""
    from stapel_moderation.checks import check_screen_draft_timeout

    settings.STAPEL_COMM = {"FUNCTION_TIMEOUT": 90.0}
    settings.STAPEL_MODERATION = {"SCREEN_TIMEOUT_SECONDS": 60}
    assert check_screen_draft_timeout(None) == []


def test_screening_switched_off_is_silent(settings):
    """Nothing waits on the Function, so nothing can be cut short by it."""
    from stapel_moderation.checks import check_screen_draft_timeout

    settings.STAPEL_COMM = {"FUNCTION_TIMEOUT": 5.0}
    settings.STAPEL_MODERATION = {"SCREEN_ENABLED": False, "SCREEN_TIMEOUT_SECONDS": 60}
    assert check_screen_draft_timeout(None) == []

