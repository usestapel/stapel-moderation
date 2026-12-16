"""Evidence media is claimed, so the CDN's unclaimed-upload sweep never reaps it.

A complaint about content nobody serves (a chat message, a story) carries the
reporter's snapshot, media included; a verdict records the media it judged.
The source releases that media the moment its owner deletes the thing, and the
report or verdict is then the only holder. Every test drives the module's own
service path against the real CDN sweep a TTL plus an hour ahead
(``stapel_cdn.testing.sweep_survival``). Before 0.10.0 nothing registered the
evidence, so it was destroyed 48 h after upload, while the case was still open.
"""
import pytest
from django.utils import timezone

from stapel_moderation import services
from stapel_moderation.models import Case, Report, Verdict
from stapel_moderation.registry import register_target_type

pytestmark = pytest.mark.django_db

CHAT_POLICY = {
    "gate": "post",
    "evidence": True,
    "verdict_event": None,
    "screen": False,
    "media": False,
}


def _report(user, author, key, media, **extra):
    register_target_type("chat_message", CHAT_POLICY)
    report, case = services.submit_report(
        target_type="chat_message",
        target_key=key,
        reporter_id=user.pk,
        reason_code="spam",
        evidence={"text": "see attached", "author_id": str(author.pk), "media": media, **extra},
    )
    return report, case


def _holders(ref):
    from stapel_cdn.models import Image

    return Image.objects.get(file_hash=ref.split("/")[1]).refs


def test_the_claim_keys_are_frozen():
    """Hosts that backfill from these rows hold claims under these keys."""
    from stapel_core.django.cdn.claims import claim_key, claim_refs

    ref = f"post/{'a' * 64}"
    report = Report(pk="6f0f0f0f-0000-4000-8000-000000000001", evidence={"media": [ref, "https://x.test/a.png", 5]})
    verdict = Verdict(pk="6f0f0f0f-0000-4000-8000-000000000002", evidence={"media_refs": [ref], "media": ["post/" + "b" * 64]})
    assert claim_key(report) == ("moderation", "report", str(report.pk))
    assert claim_key(verdict) == ("moderation", "verdict", str(verdict.pk))
    # only the documented key is read, and only the ref shape is claimed
    assert claim_refs(report) == {ref}
    assert claim_refs(verdict) == {ref}
    assert claim_refs(Report(evidence={})) == frozenset()
    assert claim_refs(Report(evidence={"media": "post/" + "c" * 64})) == frozenset()


def test_report_evidence_media_survives_sweep_while_the_case_is_open(user, author_user):
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        first, second = media.upload_image(user, kind="post"), media.upload_image(user, kind="post")
        report, case = _report(user, author_user, "m-1", [first, second])
        media.assert_survives(first)
        media.assert_survives(second)
        assert _holders(first) == [f"moderation/report/{report.pk}"]
        # the case is still open a long time later: the claim does not expire
        media.assert_survives(first)
        assert Case.objects.get(pk=case.pk).state != "resolved"


def test_a_second_report_on_the_same_media_holds_it_until_the_last_goes(user, other_user, author_user):
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        ref = media.upload_image(user, kind="post")
        first, case = _report(user, author_user, "m-2", [ref])
        register_target_type("chat_message", CHAT_POLICY)
        second, _ = services.submit_report(
            target_type="chat_message", target_key="m-2", reporter_id=other_user.pk,
            reason_code="spam",
            evidence={"text": "same", "author_id": str(author_user.pk), "media": [ref]},
        )
        assert second.case_id == case.id
        first.delete()
        media.assert_survives(ref)
        second.delete()
        media.assert_reaped(ref)


def test_verdict_evidence_media_survives_sweep(user, author_user, ts_lead):
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        ref = media.upload_image(user, kind="post")
        _, case = _report(user, author_user, "m-3", [])
        verdict = services.resolve_case(
            case, decision="rejected", actor_id=ts_lead.pk,
            evidence={"excerpt": "x", "media_refs": [ref], "matched_rules": []},
        )
        media.assert_survives(ref)
        assert _holders(ref) == [f"moderation/verdict/{verdict.pk}"]


def test_the_retention_purge_releases_the_evidence(user, author_user, ts_lead):
    from stapel_cdn.testing import sweep_survival

    from stapel_moderation.tasks import purge_expired_cases

    with sweep_survival() as media:
        reported, judged = media.upload_image(user, kind="post"), media.upload_image(user, kind="post")
        report, case = _report(user, author_user, "m-4", [reported])
        services.resolve_case(
            case, decision="rejected", actor_id=ts_lead.pk,
            evidence={"media_refs": [judged]},
        )
        # resolved but inside retention: still held
        assert purge_expired_cases()["cases"] == 0
        media.assert_survives(reported)
        media.assert_survives(judged)

        Case.objects.filter(pk=case.pk).update(resolved_at=timezone.now() - timezone.timedelta(days=400))
        assert purge_expired_cases()["cases"] == 1
        media.assert_reaped(reported)
        assert media.resolve(judged) is None


def test_reporter_erasure_keeps_the_evidence_claim(user, author_user):
    """The complaint survives GDPR erasure (the platform's own record), so does its media."""
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        ref = media.upload_image(user, kind="post")
        _report(user, author_user, "m-5", [ref])
        assert services.erase_user_reports(user.pk) == 1
        media.assert_survives(ref)


def test_a_duplicate_report_dropped_by_a_user_merge_releases_its_media(user, other_user, author_user):
    from stapel_cdn.testing import sweep_survival

    from stapel_moderation.actions import _drop_duplicate_reports

    with sweep_survival() as media:
        keep, drop = media.upload_image(user, kind="post"), media.upload_image(user, kind="post")
        register_target_type("chat_message", CHAT_POLICY)
        for who, ref in ((user, keep), (other_user, drop)):
            services.submit_report(
                target_type="chat_message", target_key="m-6", reporter_id=who.pk,
                reason_code="spam",
                evidence={"text": "t", "author_id": str(author_user.pk), "media": [ref]},
            )
        assert _drop_duplicate_reports(other_user.pk, user.pk) == 1
        media.assert_reaped(drop)
        media.assert_survives(keep)


def test_a_bare_update_of_the_evidence_is_refused(user, author_user):
    from stapel_core.django.cdn.claims import UntrackedCdnRefWrite

    report, _ = _report(user, author_user, "m-7", [])
    with pytest.raises(UntrackedCdnRefWrite):
        Report.objects.filter(pk=report.pk).update(evidence={"media": [f"post/{'d' * 64}"]})


def test_the_migration_state_is_unchanged():
    """No field changed shape: the evidence columns are still JSON, no migration."""
    from django.core.management import call_command

    call_command("makemigrations", "moderation", check=True, dry_run=True, verbosity=0)
