"""A case's scope is the content's, and every moderator action is held to it.

``Case.scope_key`` partitions the queue by an opaque tenant string. It used to
be whatever the reporting client sent, so a reporter could file a complaint
about scope A's content into scope B's queue, and B's moderators then decided
content outside their scope. The target's content reader is the authority on
where the content lives; when it answers a ``scope_key``, that is the case's
scope. A verdict fact carries the scope, so a consumer can check that the
verdict belongs to the content it is about to change.
"""
import pytest
from stapel_core.comm import function, mutate_and_emit

from stapel_moderation import services
from stapel_moderation.models import AppealState, Case, CaseState, VerdictDecision

pytestmark = pytest.mark.django_db

BASE = "/moderation/api/v1"


@pytest.fixture
def scoped_content(content_double):
    """The listing double, living in scope ``alpha``."""
    content_double["scope_key"] = "alpha"
    return content_double


def _report(client, **extra):
    body = {"target_type": "listing", "target_key": "42", "reason_code": "spam"}
    body.update(extra)
    return client.post(f"{BASE}/reports/", body, format="json")


# ── Intake: the scope comes from the content ─────────────────────────


def test_a_report_naming_a_foreign_scope_is_refused(
    scoped_content, llm_double, auth_client
):
    response = _report(auth_client, scope_key="beta")
    assert response.status_code == 400, response.data
    assert response.data["localizable_error"] == "error.400.moderation_scope_mismatch"
    assert not Case.objects.filter(scope_key="beta").exists()
    assert Case.objects.count() == 0


def test_a_report_without_a_scope_takes_the_contents(
    scoped_content, llm_double, auth_client
):
    assert _report(auth_client).status_code == 201
    assert Case.objects.get().scope_key == "alpha"


def test_a_report_naming_the_right_scope_is_accepted(
    scoped_content, llm_double, auth_client
):
    assert _report(auth_client, scope_key="alpha").status_code == 201
    assert Case.objects.get().scope_key == "alpha"


def test_a_target_that_answers_no_scope_keeps_the_clients(
    content_double, llm_double, auth_client
):
    """The documented fallback: a reader that returns no ``scope_key`` leaves
    the scope to the reporter, as before."""
    assert "scope_key" not in content_double
    assert _report(auth_client, scope_key="beta").status_code == 201
    assert Case.objects.get().scope_key == "beta"


def test_the_service_layer_refuses_a_foreign_scope_too(
    scoped_content, llm_double, user
):
    with pytest.raises(services.ScopeMismatch):
        services.submit_report(
            target_type="listing",
            target_key="42",
            reporter_id=user.pk,
            reason_code="spam",
            scope_key="beta",
        )


# ── Verdict facts carry the scope ────────────────────────────────────


def _queued_case(llm_double, scope="alpha", key="42"):
    llm_double["envelope"]["result"]["decision"] = "needs_review"
    with mutate_and_emit() as emit_event:
        case, _ = services.open_case(
            "listing", key, origin="submission", scope_key=scope, emit_event=emit_event
        )
        services.start_screening(case, emit_event=emit_event)
    case.refresh_from_db()
    return case


def test_moderation_completed_carries_the_case_scope(
    scoped_content, llm_double, ts_lead, captured_events
):
    case = _queued_case(llm_double)
    services.claim_case(case, actor_id=ts_lead.pk)
    services.resolve_case(
        case, decision=VerdictDecision.REJECTED, reason_code="spam", actor_id=ts_lead.pk
    )
    completed = [e for e in captured_events if e.event_type == "moderation.completed"]
    assert completed and completed[-1].payload["scope_key"] == "alpha"


def test_report_reviewed_and_appeal_resolved_carry_the_scope(
    scoped_content, llm_double, ts_lead, moderator, user, author_user, captured_events,
    settings,
):
    llm_double["envelope"]["result"]["decision"] = "needs_review"
    report, case = services.submit_report(
        target_type="listing", target_key="42", reporter_id=user.pk, reason_code="spam"
    )
    case.refresh_from_db()
    services.claim_case(case, actor_id=ts_lead.pk)
    services.resolve_case(
        case, decision=VerdictDecision.REJECTED, reason_code="spam", actor_id=ts_lead.pk
    )
    reviewed = [e for e in captured_events if e.event_type == "moderation.report.reviewed"]
    assert reviewed and reviewed[-1].payload["scope_key"] == "alpha"

    case.refresh_from_db()
    appeal = services.open_appeal(case, appellant_id=author_user.pk, body="Not spam.")
    services.resolve_appeal(appeal, outcome=AppealState.UPHELD, actor_id=moderator.pk)
    resolved = [e for e in captured_events if e.event_type == "moderation.appeal.resolved"]
    assert resolved and resolved[-1].payload["scope_key"] == "alpha"


# ── Moderators are held to the case's scope ──────────────────────────

#: user pk -> the scopes that moderator works. ``None`` = every scope.
_GRANTS: dict = {}


@pytest.fixture
def scope_gate(settings):
    """Register a host's ``MODERATOR_SCOPES`` Function and switch it on."""
    _GRANTS.clear()

    @function("host.moderator_scopes")
    def _scopes(payload):
        held = _GRANTS.get(str(payload["user_id"]), [])
        if held is None:
            return {"all": True}
        return {"scopes": list(held)}

    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.moderator_scopes"}
    return _GRANTS


@pytest.fixture
def two_cases(content_double, llm_double, author_user):
    """One queued case in ``alpha`` and one in ``beta``, of a target type
    whose reader serves any key and names its scope."""
    from stapel_moderation.registry import register_target_type

    homes = {"42": "alpha", "43": "beta"}

    @function("notes.moderation_content")
    def _content(payload):
        key = payload["note_id"]
        if key not in homes:
            raise LookupError(key)
        return {"text": "A note.", "author_id": str(author_user.pk), "scope_key": homes[key]}

    register_target_type(
        "note",
        {"id_field": "note_id", "content_function": "notes.moderation_content"},
    )
    llm_double["envelope"]["result"]["decision"] = "needs_review"
    cases = []
    for key, scope in homes.items():
        with mutate_and_emit() as emit_event:
            case, _ = services.open_case(
                "note", key, origin="submission", scope_key=scope, emit_event=emit_event
            )
            services.start_screening(case, emit_event=emit_event)
        case.refresh_from_db()
        assert case.state == CaseState.QUEUED
        cases.append(case)
    return tuple(cases)


def _case_calls(client, case):
    """Every per-case moderator endpoint, as (name, response)."""
    base = f"{BASE}/cases/{case.id}"
    return [
        ("detail", client.get(f"{base}")),
        ("events", client.get(f"{base}/events")),
        ("claim", client.post(f"{base}/claim", format="json")),
        ("release", client.post(f"{base}/release", format="json")),
        ("rescan", client.post(f"{base}/rescan", format="json")),
        (
            "verdict",
            client.post(
                f"{base}/verdict",
                {"decision": "rejected", "reason_code": "spam"},
                format="json",
            ),
        ),
    ]


def test_a_moderator_of_one_scope_cannot_see_or_decide_anothers_case(
    scope_gate, two_cases, ts_lead, client_for
):
    ours, theirs = two_cases
    scope_gate[str(ts_lead.pk)] = ["alpha"]
    client = client_for(ts_lead)

    listed = client.get(f"{BASE}/cases")
    assert listed.status_code == 200
    assert [row["id"] for row in listed.data] == [str(ours.id)]
    # Asking for the other scope by name is a filter, not a grant.
    assert client.get(f"{BASE}/cases", {"scope_key": "beta"}).data == []
    assert client.get(f"{BASE}/stats").data["by_state"] == {"queued": 1}

    verdicts_before = theirs.verdicts.count()
    for name, response in _case_calls(client, theirs):
        assert response.status_code == 404, (name, response.status_code, response.data)
    theirs.refresh_from_db()
    assert theirs.state == CaseState.QUEUED
    assert theirs.claimed_by is None
    assert theirs.verdicts.count() == verdicts_before

    # The same moderator works their own scope normally.
    assert client.get(f"{BASE}/cases/{ours.id}").status_code == 200
    assert client.post(f"{BASE}/cases/{ours.id}/claim", format="json").status_code == 200
    decided = client.post(
        f"{BASE}/cases/{ours.id}/verdict",
        {"decision": "rejected", "reason_code": "spam"},
        format="json",
    )
    assert decided.status_code == 201, decided.data


def test_inversion_without_the_gate_the_same_moderator_reaches_every_scope(
    two_cases, ts_lead, client_for
):
    """Today's default, kept: a mandate holder moderates every scope. The
    matrix above is the gate's doing, not an accident of the fixtures."""
    _ours, theirs = two_cases
    client = client_for(ts_lead)
    assert len(client.get(f"{BASE}/cases").data) == 2
    assert client.get(f"{BASE}/cases/{theirs.id}").status_code == 200
    assert client.post(f"{BASE}/cases/{theirs.id}/claim", format="json").status_code == 200


def test_a_moderator_granted_every_scope_sees_both(
    scope_gate, two_cases, ts_lead, client_for
):
    scope_gate[str(ts_lead.pk)] = None
    assert len(client_for(ts_lead).get(f"{BASE}/cases").data) == 2


def test_a_moderator_with_no_scope_sees_nothing(scope_gate, two_cases, ts_lead, client_for):
    client = client_for(ts_lead)
    assert client.get(f"{BASE}/cases").data == []
    assert client.get(f"{BASE}/cases/{two_cases[0].id}").status_code == 404


def test_an_unreachable_scope_function_is_503_never_everything(
    settings, two_cases, ts_lead, client_for
):
    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.nobody_serves_this"}
    client = client_for(ts_lead)
    response = client.get(f"{BASE}/cases")
    assert response.status_code == 503
    assert response.data["localizable_error"] == "error.503.moderation_scope_unavailable"
    assert client.get(f"{BASE}/cases/{two_cases[0].id}").status_code == 503


def test_appeals_are_held_to_the_scope_of_their_case(
    scope_gate, two_cases, ts_lead, moderator, author_user, client_for
):
    ours, theirs = two_cases
    appeals = {}
    for case in (ours, theirs):
        services.claim_case(case, actor_id=ts_lead.pk)
        services.resolve_case(
            case, decision=VerdictDecision.REJECTED, reason_code="spam", actor_id=ts_lead.pk
        )
        case.refresh_from_db()
        appeals[case.scope_key] = services.open_appeal(
            case, appellant_id=author_user.pk, body="Please look again."
        )
    scope_gate[str(moderator.pk)] = ["alpha"]
    moderator.staff_roles = ["ts_lead"]
    client = client_for(moderator)

    listed = client.get(f"{BASE}/appeals/queue")
    assert listed.status_code == 200, listed.data
    assert [row["id"] for row in listed.data] == [str(appeals["alpha"].id)]
    refused = client.post(
        f"{BASE}/appeals/{appeals['beta'].id}/resolve",
        {"outcome": "upheld"},
        format="json",
    )
    assert refused.status_code == 404
    allowed = client.post(
        f"{BASE}/appeals/{appeals['alpha'].id}/resolve",
        {"outcome": "upheld"},
        format="json",
    )
    assert allowed.status_code == 200, allowed.data


def test_w011_names_evidence_types_beside_per_scope_moderators(db, settings):
    from stapel_moderation.checks import check_scoped_evidence_types
    from stapel_moderation.registry import register_target_type

    register_target_type("story", {"evidence": True})
    assert check_scoped_evidence_types(None) == []
    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.moderator_scopes"}
    found = check_scoped_evidence_types(None)
    assert [w.id for w in found] == ["stapel_moderation.W011"]
    assert "story" in found[0].msg


def test_an_evidence_scope_is_never_read_as_the_contents(db, user, author_user):
    """The evidence blob is the reporter's word, scope included."""
    from stapel_moderation.registry import register_target_type

    register_target_type("story", {"evidence": True})
    _report, case = services.submit_report(
        target_type="story",
        target_key="s1",
        reporter_id=user.pk,
        reason_code="spam",
        scope_key="beta",
        evidence={"text": "x", "author_id": str(author_user.pk), "scope_key": "alpha"},
    )
    assert case.scope_key == "beta"
