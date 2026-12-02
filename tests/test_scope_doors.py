"""The doors around the per-scope gate: sanctions, the admin, the intake edges.

``test_scope.py`` holds the case surface to the case's stored scope. These
are the paths that reach the same rows without going through a case card: a
sanction (issued, listed, lifted), the Django admin a moderator is staff in,
a reader that answers an EMPTY scope, a reader that answers none, a report
joining a case filed under a stale scope, and a scope Function that answers
in a shape nobody expected.
"""
import pytest
from stapel_core.comm import function, mutate_and_emit

from stapel_moderation import services
from stapel_moderation.models import Case, Sanction, SanctionState

pytestmark = pytest.mark.django_db

BASE = "/moderation/api/v1"


def _sanction_in(case, ts_lead, subject):
    return services.issue_sanction(
        case=case, subject_user_id=subject, kind="warning", issued_by=ts_lead.pk
    )


# ── Sanctions ────────────────────────────────────────────────────────


def test_a_scoped_lead_cannot_issue_a_sanction_without_a_case(
    scope_gate, two_cases, ts_lead, user, client_for
):
    scope_gate[str(ts_lead.pk)] = ["alpha"]
    response = client_for(ts_lead).post(
        f"{BASE}/sanctions",
        {"subject_user_id": str(user.pk), "kind": "suspended"},
        format="json",
    )
    assert response.status_code == 403, response.data
    assert not Sanction.objects.filter(subject_user_id=user.pk).exists()


def test_a_scoped_lead_cannot_attach_a_sanction_to_anothers_case_by_target(
    scope_gate, two_cases, ts_lead, author_user, client_for
):
    """``target_type``/``target_key`` without ``case_id`` joins the target's
    OPEN case — the other scope's."""
    _ours, theirs = two_cases
    scope_gate[str(ts_lead.pk)] = ["alpha"]
    response = client_for(ts_lead).post(
        f"{BASE}/sanctions",
        {
            "subject_user_id": str(author_user.pk),
            "kind": "warning",
            "target_type": "note",
            "target_key": theirs.target_key,
        },
        format="json",
    )
    assert response.status_code == 403, response.data
    assert not theirs.sanctions.exists()


def test_a_sanction_tied_to_a_case_must_be_on_its_subject(
    scope_gate, two_cases, ts_lead, user, client_for
):
    ours, _theirs = two_cases
    scope_gate[str(ts_lead.pk)] = ["alpha"]
    response = client_for(ts_lead).post(
        f"{BASE}/sanctions",
        {"subject_user_id": str(user.pk), "kind": "suspended", "case_id": str(ours.id)},
        format="json",
    )
    assert response.status_code == 403, response.data
    assert not Sanction.objects.filter(subject_user_id=user.pk).exists()


def test_a_scoped_lead_sanctions_the_subject_of_a_case_in_scope(
    scope_gate, two_cases, ts_lead, author_user, client_for
):
    ours, _theirs = two_cases
    Case.objects.filter(pk=ours.pk).update(subject_user_id=author_user.pk)
    scope_gate[str(ts_lead.pk)] = ["alpha"]
    response = client_for(ts_lead).post(
        f"{BASE}/sanctions",
        {"subject_user_id": str(author_user.pk), "kind": "warning", "case_id": str(ours.id)},
        format="json",
    )
    assert response.status_code == 201, response.data


def test_scoped_sanction_list_and_lift_stay_in_scope(
    scope_gate, two_cases, ts_lead, author_user, client_for
):
    ours, theirs = two_cases
    mine = _sanction_in(ours, ts_lead, author_user.pk)
    foreign = _sanction_in(theirs, ts_lead, author_user.pk)
    scope_gate[str(ts_lead.pk)] = ["alpha"]
    client = client_for(ts_lead)

    listed = client.get(f"{BASE}/sanctions")
    assert listed.status_code == 200
    assert [row["id"] for row in listed.data] == [str(mine.id)]

    refused = client.post(f"{BASE}/sanctions/{foreign.id}/lift", {}, format="json")
    assert refused.status_code == 404, refused.data
    foreign.refresh_from_db()
    assert foreign.state == SanctionState.ACTIVE
    assert client.post(f"{BASE}/sanctions/{mine.id}/lift", {}, format="json").status_code == 200


def test_an_all_scope_lead_keeps_every_sanction_door(
    scope_gate, two_cases, ts_lead, user, client_for
):
    scope_gate[str(ts_lead.pk)] = None
    client = client_for(ts_lead)
    issued = client.post(
        f"{BASE}/sanctions", {"subject_user_id": str(user.pk), "kind": "warning"}, format="json"
    )
    assert issued.status_code == 201, issued.data
    assert len(client.get(f"{BASE}/sanctions").data) == 1


def test_without_the_gate_sanctions_behave_as_before(two_cases, ts_lead, user, client_for):
    ours, _theirs = two_cases
    client = client_for(ts_lead)
    response = client.post(
        f"{BASE}/sanctions",
        {"subject_user_id": str(user.pk), "kind": "warning", "case_id": str(ours.id)},
        format="json",
    )
    assert response.status_code == 201, response.data


# ── The Django admin ─────────────────────────────────────────────────


def _admin_rows(model, user):
    from django.contrib import admin
    from django.test import RequestFactory

    request = RequestFactory().get("/admin/")
    request.user = user
    return list(admin.site._registry[model].get_queryset(request))


def test_the_admin_is_held_to_the_grant(scope_gate, two_cases, moderator):
    ours, _theirs = two_cases
    scope_gate[str(moderator.pk)] = ["alpha"]
    assert [c.id for c in _admin_rows(Case, moderator)] == [ours.id]


def test_the_admin_shows_nothing_when_the_grant_cannot_be_read(
    settings, two_cases, moderator
):
    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.nobody_serves_this"}
    assert _admin_rows(Case, moderator) == []


def test_the_admin_without_the_gate_shows_every_case(two_cases, moderator):
    assert len(_admin_rows(Case, moderator)) == 2


# ── Intake edges ─────────────────────────────────────────────────────


def test_a_reader_answering_an_empty_scope_is_authoritative(
    content_double, llm_double, auth_client
):
    """A posts-shaped reader always answers ``scope_key``, ``""`` for an
    unscoped target. That is an answer, not a silence: a client naming a
    scope for it is routing the complaint."""
    content_double["scope_key"] = ""
    response = auth_client.post(
        f"{BASE}/reports/",
        {"target_type": "listing", "target_key": "42", "reason_code": "spam",
         "scope_key": "beta"},
        format="json",
    )
    assert response.status_code == 400, response.data
    assert response.data["localizable_error"] == "error.400.moderation_scope_mismatch"
    assert not Case.objects.exists()


def test_with_the_gate_on_a_silent_reader_never_takes_the_clients_scope(
    scope_gate, content_double, llm_double, auth_client
):
    assert "scope_key" not in content_double
    response = auth_client.post(
        f"{BASE}/reports/",
        {"target_type": "listing", "target_key": "42", "reason_code": "spam",
         "scope_key": "beta"},
        format="json",
    )
    assert response.status_code == 201, response.data
    assert Case.objects.get().scope_key == ""


def test_a_report_rescopes_an_open_case_filed_under_a_stale_scope(
    content_double, llm_double, auth_client
):
    content_double["scope_key"] = "alpha"
    llm_double["envelope"]["result"]["decision"] = "needs_review"
    with mutate_and_emit() as emit_event:
        stale, _ = services.open_case(
            "listing", "42", origin="submission", scope_key="beta", emit_event=emit_event
        )
    response = auth_client.post(
        f"{BASE}/reports/",
        {"target_type": "listing", "target_key": "42", "reason_code": "spam"},
        format="json",
    )
    assert response.status_code == 201, response.data
    stale.refresh_from_db()
    assert stale.scope_key == "alpha"
    assert stale.events.filter(kind="reported", payload__rescoped_from="beta").exists()


# ── The scope Function's answer ──────────────────────────────────────


def test_a_string_where_a_list_belongs_is_an_empty_grant(settings, two_cases, ts_lead, client_for):
    @function("host.sloppy_scopes")
    def _scopes(payload):
        return {"scopes": "alpha"}

    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.sloppy_scopes"}
    from stapel_moderation.authz import Principal, moderator_scopes

    assert moderator_scopes(Principal(user_id=ts_lead.pk), "queue.view") == frozenset()


def test_any_failure_of_the_scope_call_is_unavailable(
    settings, monkeypatch, two_cases, ts_lead, client_for
):
    """A custom transport may raise anything; the answer is still 503."""
    import stapel_core.comm as comm

    def _boom(*args, **kwargs):
        raise TimeoutError("transport")

    monkeypatch.setattr(comm, "call", _boom)
    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.moderator_scopes"}
    assert client_for(ts_lead).get(f"{BASE}/cases").status_code == 503


def test_an_outage_does_not_tell_an_existing_case_from_a_missing_one(
    settings, two_cases, ts_lead, client_for
):
    import uuid

    settings.STAPEL_MODERATION = {"MODERATOR_SCOPES": "host.nobody_serves_this"}
    client = client_for(ts_lead)
    existing = client.get(f"{BASE}/cases/{two_cases[1].id}").status_code
    missing = client.get(f"{BASE}/cases/{uuid.uuid4()}").status_code
    assert existing == missing == 503
