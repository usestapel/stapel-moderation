"""Django system checks for stapel-moderation configuration.

Policy (docs/library-standard.md §3.7): E-level for configuration the service
cannot run with; W-level for entries that degrade lazily.

Several of the warnings here are **confessions rather than diagnostics**. A
deployment that auto-approves whatever the LLM could not screen, or that
auto-resolves cases no human reached, looks identical at runtime to one that
does neither — which is exactly why each gets a check instead of a paragraph
in a README. Legacy had both behaviours and neither was written down anywhere.
"""
from django.core import checks


@checks.register(checks.Tags.compatibility)
def check_target_types(app_configs, **kwargs):
    """E001-E006: the target-type registry must be answerable."""
    from .conf import moderation_settings
    from .registry import get_reasons, get_target_types

    errors = []
    try:
        configured = moderation_settings.TARGET_TYPES
    except Exception as exc:  # noqa: BLE001
        return [checks.Error(
            f"STAPEL_MODERATION['TARGET_TYPES'] cannot be read: {exc}",
            id="stapel_moderation.E001",
        )]
    if configured is not None and not isinstance(configured, dict):
        return [checks.Error(
            "STAPEL_MODERATION['TARGET_TYPES'] must be a dict of "
            "{target_type: policy dict or None}.",
            id="stapel_moderation.E001",
        )]

    for name, policy in (configured or {}).items():
        if policy is None:
            # A None entry is the documented removal marker, not a mistake.
            continue
        if not isinstance(policy, dict):
            errors.append(checks.Error(
                f"STAPEL_MODERATION['TARGET_TYPES'][{name!r}] must be a dict "
                f"or None, got {type(policy).__name__}.",
                id="stapel_moderation.E002",
            ))
            continue
        gate = policy.get("gate", "post")
        if gate not in ("pre", "post"):
            errors.append(checks.Error(
                f"Target type {name!r} declares gate={gate!r}; only 'pre' and "
                f"'post' exist.",
                id="stapel_moderation.E003",
            ))
        if not policy.get("content_function") and not policy.get("evidence"):
            errors.append(checks.Error(
                f"Target type {name!r} declares no 'content_function'. The "
                f"module never stores or receives target content — without "
                f"the callback, a screener has nothing to screen and a "
                f"moderator gets an empty card.",
                hint="Add \"content_function\": \"<module>.moderation_content\" "
                     "to the policy (listings.moderation_content, "
                     "reviews.moderation_content) — or declare "
                     "\"evidence\": True if this target's content is served "
                     "by nobody and a report must carry the reporter's own "
                     "snapshot of it.",
                id="stapel_moderation.E004",
            ))
        if policy.get("evidence") and policy.get("content_function"):
            errors.append(checks.Error(
                f"Target type {name!r} declares BOTH a 'content_function' and "
                f"'evidence': True. One target has one source of truth — an "
                f"owner that answers, or a reporter's attestation because no "
                f"owner exists. Two would let a case card show the live "
                f"content while the verdict was screened on the snapshot.",
                hint="Drop 'evidence' if the owner serves the content; drop "
                     "'content_function' if it does not.",
                id="stapel_moderation.E007",
            ))

    known_reasons = set(get_reasons())
    for name, policy in get_target_types().items():
        reasons = list((policy or {}).get("reasons") or ["*"])
        unknown = [code for code in reasons if code != "*" and code not in known_reasons]
        if unknown:
            errors.append(checks.Error(
                f"Target type {name!r} allows reason codes nobody registered: "
                f"{sorted(unknown)}. A reason the taxonomy does not have is a "
                f"complaint form option that always answers 400.",
                hint="Register them in STAPEL_MODERATION['REASONS'] or drop "
                     "them from the policy's 'reasons' list.",
                id="stapel_moderation.E006",
            ))
    return errors


@checks.register(checks.Tags.compatibility)
def check_notification_types(app_configs, **kwargs):
    """E005: a policy naming a notification type nobody registered.

    Only checkable when stapel-notifications is co-installed; in a split
    topology the registry lives in another process and the check stays silent
    rather than guessing.
    """
    from .registry import get_target_types

    try:
        from stapel_notifications.routing import registered_types
    except ImportError:
        return []
    try:
        known = set(registered_types())
    except Exception:  # noqa: BLE001 — a settings error there is theirs to report
        return []

    errors = []
    for name, policy in get_target_types().items():
        for slot, notification_type in ((policy or {}).get("notification_types") or {}).items():
            if notification_type and notification_type not in known:
                errors.append(checks.Error(
                    f"Target type {name!r} maps {slot!r} to notification type "
                    f"{notification_type!r}, which is not registered.",
                    hint="Register it in STAPEL_NOTIFICATIONS['TYPES'] or fix "
                         "the policy. A type nobody routes is a letter that is "
                         "never sent and never reported as missing.",
                    id="stapel_moderation.E005",
                ))
    return errors


@checks.register(checks.Tags.security)
def check_screening_failure_policy(app_configs, **kwargs):
    """W001: this deployment publishes what it could not screen.

    The confession switch. ``ON_SCREENING_FAILURE="approve"`` is a legitimate
    choice for a low-risk vertical, and the alternative to naming it here is
    forcing an owner to patch the module — but legacy's version of this
    behaviour was invisible, and invisible is what made it a defect.
    """
    from .conf import moderation_settings

    policy = str(moderation_settings.ON_SCREENING_FAILURE or "hold").lower()
    if policy not in ("hold", "approve", "reject"):
        return [checks.Error(
            f"STAPEL_MODERATION['ON_SCREENING_FAILURE'] is {policy!r}; only "
            f"'hold', 'approve' and 'reject' exist.",
            id="stapel_moderation.E007",
        )]
    if policy == "hold":
        return []
    if policy == "approve":
        return [checks.Warning(
            "STAPEL_MODERATION['ON_SCREENING_FAILURE'] = 'approve' — when the "
            "automatic screener is unavailable, content is published WITHOUT "
            "any moderation decision. This deployment has chosen availability "
            "over safety.",
            hint="'hold' sends those cases to the human queue instead. If the "
                 "choice is deliberate, re-screen the auto-approved cases when "
                 "the screener returns (POST .../rescan).",
            id="stapel_moderation.W001",
        )]
    return [checks.Warning(
        "STAPEL_MODERATION['ON_SCREENING_FAILURE'] = 'reject' — when the "
        "automatic screener is unavailable, content is REJECTED without a "
        "decision. This deployment has chosen safety over availability.",
        hint="'hold' sends those cases to the human queue instead.",
        id="stapel_moderation.W001",
    )]


@checks.register(checks.Tags.security)
def check_auto_resolve(app_configs, **kwargs):
    """W002: the queue resolves itself on a clock.

    The setting exists mainly so that "we do not do this" is readable. Legacy
    swept both ``pending`` and ``needs_review`` into auto-approval every five
    minutes, which meant human review was on the org chart and nowhere else.
    """
    from .conf import moderation_settings

    auto = moderation_settings.AUTO_RESOLVE_STALE_QUEUE
    if not auto:
        return []
    return [checks.Warning(
        f"STAPEL_MODERATION['AUTO_RESOLVE_STALE_QUEUE'] = {auto} — cases "
        f"nobody reviewed are auto-APPROVED after {auto} seconds. Human "
        f"review becomes optional in practice.",
        hint="Set it to None (the default) so a queued case is only ever "
             "resolved by a person.",
        id="stapel_moderation.W002",
    )]


@checks.register(checks.Tags.compatibility)
def check_media_unavailable_policy(app_configs, **kwargs):
    """E010/W010: where a case nobody could screen the photos of is sent.

    Neither branch writes a verdict — that part is not configurable, and it is
    the whole ruling of 2026-09-06. What the host chooses is who SEES the
    parked case, and the choice has a cost either way, so it is a confession
    like W001 and W002 rather than a diagnostic.
    """
    from .conf import moderation_settings

    value = str(moderation_settings.ON_MEDIA_UNAVAILABLE or "").lower()
    if value not in ("dlq", "review"):
        return [checks.Error(
            f"STAPEL_MODERATION['ON_MEDIA_UNAVAILABLE'] = "
            f"{moderation_settings.ON_MEDIA_UNAVAILABLE!r}; only 'dlq' and "
            f"'review' exist.",
            hint="'dlq' parks the case out of the moderator queue (the "
                 "default); 'review' leaves it queued, marked as unscreenable.",
            id="stapel_moderation.E010",
        )]
    if value == "dlq":
        return []
    return [checks.Warning(
        "STAPEL_MODERATION['ON_MEDIA_UNAVAILABLE'] = 'review' — a case whose "
        "photos could not be fetched stays in the MODERATOR queue, marked "
        "unscreenable (dlq_at set, no verdict). A moderator can rarely load "
        "those photos either, so the queue fills with rows nobody can work; "
        "on a client stand that shape made the queue 94% cases about deleted "
        "content.",
        hint="Set it to 'dlq' (the default) to park these for an engineer, "
             "or keep 'review' knowingly and render dlq_at as \"could not "
             "screen\" so it never reads as an AI verdict.",
        id="stapel_moderation.W010",
    )]


@checks.register(checks.Tags.security)
def check_anonymous_reports(app_configs, **kwargs):
    """W003: anonymous intake is open without a captcha behind it."""
    from .conf import moderation_settings

    if not moderation_settings.ALLOW_ANONYMOUS_REPORTS:
        return []
    from stapel_core.captcha import NoopVerifier
    from stapel_core.django.captcha import get_verifier

    try:
        verifier = get_verifier()
    except Exception:  # noqa: BLE001 - a broken backend is core's stapel_captcha check
        return []
    if not isinstance(verifier, NoopVerifier):
        return []
    return [checks.Warning(
        "STAPEL_MODERATION['ALLOW_ANONYMOUS_REPORTS'] is on but no captcha "
        "verifier is configured (STAPEL_CAPTCHA['BACKEND'] and ['SECRET']), "
        "so guest reports are not challenged — the report endpoint accepts "
        "every bot that finds it, and a flood of anonymous complaints is a "
        "denial-of-service against the moderation queue itself.",
        hint="Configure a captcha backend, or close the switch again.",
        id="stapel_moderation.W003",
    )]


@checks.register(checks.Tags.compatibility)
def check_beat_schedule(app_configs, **kwargs):
    """W004: no beat schedule, or one missing some of this module's jobs.

    Retention that nobody schedules is a promise, not a mechanism (the DOCS-02
    lesson). Worse here: without ``rearm_active_sanctions`` every suspension
    silently stops being enforced after ``BLACKLIST_TTL_SECONDS``, while the
    row still says "active".
    """
    from django.conf import settings

    from .beat import BEAT_TASK_NAMES, REARM_TASK_NAME

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    scheduled = {
        entry.get("task")
        for entry in schedule.values()
        if isinstance(entry, dict)
    }
    missing = [name for name in BEAT_TASK_NAMES if name not in scheduled]
    if not missing:
        return []
    if schedule:
        head = "CELERY_BEAT_SCHEDULE has no entry for: "
    else:
        # No schedule at all is the generated-app default, not a cron
        # deployment's choice: say it, and say how a cron deployment opts out.
        head = "CELERY_BEAT_SCHEDULE is not set, so none of these jobs run: "
    warnings = [checks.Warning(
        head + ", ".join(missing),
        hint="CELERY_BEAT_SCHEDULE = {**get_moderation_beat_schedule(), ...} "
             "(stapel_moderation.beat — NOT .tasks, which cannot be imported "
             "from a settings module). If cron or a systemd timer runs these "
             "callables instead, add 'stapel_moderation.W004' to "
             "SILENCED_SYSTEM_CHECKS.",
        id="stapel_moderation.W004",
    )]
    if REARM_TASK_NAME in missing:
        warnings.append(checks.Warning(
            "Without stapel_moderation.tasks.rearm_active_sanctions, every "
            "suspension and ban stops being enforced once the blacklist cache "
            "key expires (STAPEL_MODERATION['BLACKLIST_TTL_SECONDS']), while "
            "the Sanction row still reads 'active'.",
            hint="Schedule it well inside the TTL — the shipped cadence is "
                 "every 30 minutes against a 2-hour TTL.",
            id="stapel_moderation.W004",
        ))
    return warnings


@checks.register(checks.Tags.compatibility)
def check_media_transport(app_configs, **kwargs):
    """W007: media screening that silently screens no media.

    The exact misconfiguration a live stand ran for its whole life.
    ``cdn.describe`` answers RELATIVE variant URLs by design, the ``"url"``
    transport hands them to a completion provider, and a provider answers a
    bare path with ``invalid_image_url`` — so every case carrying a real
    photo failed screening three times out of three and parked on a
    ``policy_default`` verdict, while the cases that "passed" were the ones
    whose media ref did not resolve at all and were screened on text alone.

    There is no runtime symptom to read: the queue looks busy, the verdicts
    look screened, and the one true sentence — this deployment has never
    shown a photo to the screener — is nowhere. So it is said at boot.
    """
    from .conf import moderation_settings
    from .registry import get_target_types

    transport = str(moderation_settings.MEDIA_TRANSPORT or "url").lower()
    if transport not in ("url", "data_b64"):
        return [checks.Error(
            f"STAPEL_MODERATION['MEDIA_TRANSPORT'] is {transport!r}; only "
            f"'url' and 'data_b64' exist.",
            id="stapel_moderation.E008",
        )]
    if str(moderation_settings.MEDIA_BASE_URL or "").strip():
        return []
    if not moderation_settings.SCREEN_ENABLED:
        return []
    from .registry import resolve_policy

    with_media = sorted(
        name
        for name in get_target_types()
        if resolve_policy(name)["screen"] and resolve_policy(name)["media"]
    )
    if not with_media:
        return []
    if transport == "url":
        return [checks.Warning(
            "STAPEL_MODERATION['MEDIA_TRANSPORT'] = 'url' with an empty "
            "MEDIA_BASE_URL, while these target types screen media: "
            + ", ".join(with_media)
            + ". cdn.describe answers RELATIVE variant URLs, and a completion "
            "provider handed a bare path answers invalid_image_url — so every "
            "photo is dropped from every screening and only the text is "
            "judged, with nothing at runtime saying so.",
            hint="Set STAPEL_MODERATION['MEDIA_BASE_URL'] to the origin those "
                 "paths hang off (\"https://cdn.example.com\"), or switch "
                 "MEDIA_TRANSPORT to 'data_b64' — which needs the same origin "
                 "to fetch from, but reaches it from the fleet rather than "
                 "from the provider. A target type that has no images to "
                 "screen sets \"media\": False in its policy.",
            id="stapel_moderation.W007",
        )]
    return [checks.Warning(
        "STAPEL_MODERATION['MEDIA_TRANSPORT'] = 'data_b64' with an empty "
        "MEDIA_BASE_URL, while these target types screen media: "
        + ", ".join(with_media)
        + ". A relative cdn.describe URL has no origin to be fetched from, so "
        "the bytes are never read and the image is skipped.",
        hint="Set STAPEL_MODERATION['MEDIA_BASE_URL'] to the origin this "
             "process reaches the CDN at — for this transport it may be an "
             "internal address, since the provider never fetches anything.",
        id="stapel_moderation.W007",
    )]


@checks.register(checks.Tags.compatibility)
def check_gdpr_declaration(app_configs, **kwargs):
    """W005: the module holds PII the host has not declared to stapel-gdpr."""
    from django.conf import settings

    gdpr = getattr(settings, "STAPEL_GDPR", None)
    if gdpr is None:
        return []
    owners = gdpr.get("DATA_OWNERS") or []
    names = {o if isinstance(o, str) else (o or {}).get("name") for o in owners}
    if "moderation" in names:
        return []
    return [checks.Warning(
        "stapel-moderation stores complaint text and complainant identities "
        'but "moderation" is not in STAPEL_GDPR["DATA_OWNERS"] — the erasure '
        "closure will never complete for this data (gdpr.E002 raises this to "
        "an error on that side).",
        hint='Add "moderation" to STAPEL_GDPR["DATA_OWNERS"] and bump '
             "DATA_OWNERS_VERSION.",
        id="stapel_moderation.W005",
    )]


@checks.register(checks.Tags.compatibility)
def check_verdict_consumers(app_configs, **kwargs):
    """W006: a target type declared and not wired to anything.

    A policy whose ``verdict_event`` is a topic and whose ``content_function``
    is a name nobody provides is "declared but not connected" — the class of
    defect the fleet gate exists to catch. Only checkable in a co-located
    process; in a split topology the provider is in another service and the
    check stays quiet rather than crying wolf.
    """
    from stapel_core.comm import function_unreachable_reason

    from .registry import get_target_types

    warnings = []
    for name, policy in get_target_types().items():
        content_function = (policy or {}).get("content_function")
        # No content function: either E004 already covers it, or the type is
        # evidence-based — and an evidence-based type HAS its content source
        # (the report), so there is nothing unreachable to probe.
        reason = function_unreachable_reason(content_function) if content_function else ""
        if reason:
            warnings.append(checks.Warning(
                f"Target type {name!r} names content_function "
                f"{content_function!r}, which cannot be called here: {reason}. "
                f"Every case of this type will open with an unreadable card.",
                hint="Install the owning module in this process, or configure "
                     "the function route for the split topology.",
                id="stapel_moderation.W006",
            ))
        if (policy or {}).get("verdict_event") is None:
            warnings.append(checks.Warning(
                f"Target type {name!r} declares verdict_event=None — a verdict "
                f"about it notifies and sanctions but never reaches the "
                f"target. This is a valid statement; the check exists so it is "
                f"a deliberate one.",
                hint="Set verdict_event to the topic the target module "
                     "consumes (default \"moderation.completed\"), or leave "
                     "None knowingly.",
                id="stapel_moderation.W006",
            ))
    return warnings



@checks.register("stapel_moderation")
def check_screen_draft_timeout(app_configs, **kwargs):
    """W008: the comm timeout is shorter than the screen it has to wait for.

    ``moderation.screen_draft`` is the one Function in this module a caller
    sits and waits on, and its whole point is to answer BEFORE a draft is
    published. Screening a photo against a real provider takes seconds;
    core's default ``FUNCTION_TIMEOUT`` is 5.0.

    What makes that worth a check rather than a paragraph is the shape of
    the failure. Every caller's answer to a timeout is its fail-open branch
    — a screener that cannot answer must never block a seller, which is the
    right policy — so a timeout does not surface as an error anywhere. It
    silently converts "screen this draft" into "do not screen this draft"
    while the endpoint returns 200 and the deploy gate stays green. That is
    a gate defeated by its own guard rail, and the only place it is visible
    is here, at boot, where the two numbers can be compared.

    The remedy is one line and is named in the hint:
    ``STAPEL_COMM["FUNCTION_TIMEOUTS"]`` (stapel-core 0.58.0), which lets a
    slow Function be given the time it needs without slowing every other
    call in the fleet down to match. On older core the same fix is a raised
    global ``FUNCTION_TIMEOUT``, which the check accepts too.
    """
    from stapel_core.comm.config import comm_setting

    from .conf import moderation_settings

    if not moderation_settings.SCREEN_ENABLED:
        return []

    needed = float(moderation_settings.SCREEN_TIMEOUT_SECONDS)
    name = "moderation.screen_draft"
    try:
        from stapel_core.comm.functions import resolve_timeout

        effective = float(resolve_timeout(name, None))
    except ImportError:
        # stapel-core before 0.58.0 has no per-function map, so the global
        # number is the whole answer. Read it the same way core does rather
        # than guessing at its default.
        effective = float(comm_setting("FUNCTION_TIMEOUT", 5.0))

    if effective >= needed:
        return []
    return [
        checks.Warning(
            f"A caller of {name!r} that passes no timeout gets "
            f"{effective:g}s, but SCREEN_TIMEOUT_SECONDS allows the screen "
            f"itself {needed:g}s. The call is cut short before the screener "
            "answers, and because a screener that cannot answer must not "
            "block a seller, every caller then takes its fail-open branch: "
            "the draft is let through unscreened, at HTTP 200, with nothing "
            "anywhere saying it was never looked at.",
            hint=f"Set STAPEL_COMM['FUNCTION_TIMEOUTS'] = {{'{name}': "
                 f"{needed:g}}} (stapel-core 0.58.0+), or raise "
                 "STAPEL_COMM['FUNCTION_TIMEOUT'] to at least that. Callers "
                 "that pass an explicit timeout are unaffected either way.",
            id="stapel_moderation.W008",
        )
    ]


@checks.register(checks.Tags.compatibility)
def check_llm_provider(app_configs, **kwargs):
    """E009/W009: screening routed to a provider nobody gave credentials to.

    ``llm.complete`` is called by NAME over comm and executes wherever the
    agent lives — on a fleet, in a different container, reading a different
    settings file. So there are two places a provider can be named: the
    agent's own ``DEFAULT_PROVIDER``, and ``STAPEL_MODERATION['LLM_PROVIDER']``
    here, which overrides it per call. When those disagree, screening routes
    to a provider whose credentials are configured for nobody, the agent
    answers ``{"status": "failure", "reason": "<X> API key not configured"}``,
    and this module — correctly, and uselessly — turns that into a retry.

    Measured on a client stand: eight screenings failed with *"Anthropic API
    key not configured — set STAPEL_AGENT['ANTHROPIC_API_KEY']"* while the
    fleet was configured for an OpenAI-compatible endpoint. The failure was
    perfectly logged and perfectly invisible: it looked exactly like the
    provider outage running next to it.

    **One config or none.** The shipped value is ``""`` — do not name a
    provider here, and screening goes wherever the agent is already
    configured to go, which is a single source of truth by construction.
    Naming one is a deliberate second source and gets W009.

    E009 is the case this process can actually PROVE: the agent runs in this
    same service, its settings are readable, and the provider named here has
    no credentials in them. Where the agent is a separate service — the
    normal fleet shape — nothing here can see its keys, which is precisely
    why not naming a provider is the recommendation rather than a preference.
    """
    from .conf import moderation_settings

    named = str(moderation_settings.LLM_PROVIDER or "").strip()
    if not named:
        return []

    from django.conf import settings as django_settings

    agent = getattr(django_settings, "STAPEL_AGENT", None)
    if not isinstance(agent, dict):
        return [checks.Warning(
            f"STAPEL_MODERATION['LLM_PROVIDER'] = {named!r} is sent on every "
            "llm.complete call and overrides whatever provider the agent "
            "service is configured with. The agent does not run in this "
            "process, so nothing here can check that provider has "
            "credentials — if it does not, every screening fails with a "
            "'not configured' envelope that reads exactly like an outage.",
            hint="Leave STAPEL_MODERATION['LLM_PROVIDER'] empty (the shipped "
                 "default) so the agent's own DEFAULT_PROVIDER decides, and "
                 "the fleet has one place a provider is named.",
            id="stapel_moderation.W009",
        )]

    default = str(agent.get("DEFAULT_PROVIDER") or "").strip()
    key_names = {
        "anthropic": "ANTHROPIC_API_KEY",
        "openai-compat": "OPENAI_COMPAT_API_KEY",
    }
    key_name = key_names.get(named)
    if key_name and not str(agent.get(key_name) or "").strip():
        return [checks.Error(
            f"STAPEL_MODERATION['LLM_PROVIDER'] = {named!r}, but "
            f"STAPEL_AGENT['{key_name}'] is empty in this same service. Every "
            "screening will fail with a 'not configured' envelope, be retried "
            "to exhaustion and be dead-lettered — the agent's own W016 will "
            f"NOT catch it, because its DEFAULT_PROVIDER is {default!r} and "
            "that is not the provider screening asks for.",
            hint=f"Either give {named!r} its key, or drop "
                 "STAPEL_MODERATION['LLM_PROVIDER'] so screening follows "
                 "STAPEL_AGENT['DEFAULT_PROVIDER'].",
            id="stapel_moderation.E009",
        )]
    if default and default != named:
        return [checks.Warning(
            f"STAPEL_MODERATION['LLM_PROVIDER'] = {named!r} disagrees with "
            f"STAPEL_AGENT['DEFAULT_PROVIDER'] = {default!r}. Screening will "
            "route somewhere nothing else in this service routes, which is a "
            "second provider to keep credentialed, priced and reachable.",
            hint="Leave STAPEL_MODERATION['LLM_PROVIDER'] empty unless the "
                 "split is deliberate.",
            id="stapel_moderation.W009",
        )]
    return []


@checks.register(checks.Tags.security)
def check_scoped_evidence_types(app_configs, **kwargs):
    """W011: per-scope moderators beside targets whose scope nobody can confirm.

    With ``MODERATOR_SCOPES`` on, a case's scope decides which moderators see
    it, and the scope comes from the target's content reader. An evidence
    type has no reader: its content and its scope are the reporter's word, so
    a reporter still chooses which scope's queue the complaint lands in.
    """
    from .conf import moderation_settings
    from .registry import get_target_types, resolve_policy

    if not str(moderation_settings.MODERATOR_SCOPES or ""):
        return []
    evidence_types = sorted(
        name for name in get_target_types() if resolve_policy(name)["evidence"]
    )
    if not evidence_types:
        return []
    return [checks.Warning(
        "STAPEL_MODERATION['MODERATOR_SCOPES'] holds moderators to a case's "
        "scope, but these evidence-based target types have no content reader "
        "to name one, so the reporter's scope_key is used unverified: "
        + ", ".join(evidence_types) + ".",
        hint="Narrow who may report such a target with its can_report "
             "callback, or serve the content (content_function answering "
             "scope_key) instead of taking evidence.",
        id="stapel_moderation.W011",
    )]


__all__ = [
    "check_anonymous_reports",
    "check_auto_resolve",
    "check_beat_schedule",
    "check_gdpr_declaration",
    "check_llm_provider",
    "check_media_transport",
    "check_screen_draft_timeout",
    "check_notification_types",
    "check_screening_failure_policy",
    "check_scoped_evidence_types",
    "check_target_types",
    "check_verdict_consumers",
]
