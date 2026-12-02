"""The single authorization choke point of the moderator surface.

Every staff decision routes through :func:`authorize`; there is no second
read path. The user-facing endpoints (report, appeal, policy) are deliberately
outside it — they are ``IsNotAnonymousUser`` surfaces gated by throttling and
policy callbacks, not by clearance.

**Rights are staff roles plus the core mandate, and nothing else.** No parallel
allow-list. ``stapel-auth`` already owns role assignment (``assign_staff_role``
/ ``revoke_staff_role``, both atomic with outbox facts), the roles ride the JWT
as the ``staff_roles`` claim, and ``stapel_core.access`` computes ``has_perm``
from (model declaration × role clearance) at call time. Legacy's
``ReportModerator`` email allow-list — duplicated in two files, living beside a
real role system — is the exact defect class that gets fixed in the core rather
than patched per module.

The per-app clearance in ``RoleDefinition.apps`` is what makes this workable:

    STAPEL_ACCESS = {"ROLES": {
        "moderator": {"clearance": "low", "apps": {"moderation": "mid"}},
        "ts_lead":   {"clearance": "mid", "apps": {"moderation": "high"}},
    }}

A moderator is ``is_staff`` and holds MID **in the moderation app only** — LOW
everywhere else, so the queue does not come with the billing tables attached.

Step-up (``stapel_core.access.stepup``, MAX_AGE 900, LEVELS ``("high",)``)
applies to the HIGH actions automatically: issuing a ban demands fresh
authentication without a line of code here.

**The workspace door is declared and closed.** ``CAPABILITIES`` names the full
set on day one — the docs rule, so a host's role overlay never has to migrate —
but :func:`authorize` does not ask them until
``STAPEL_MODERATION["WORKSPACE_SCOPED"]`` is True. The reason is measured, not
stylistic: neither ``stapel-listings`` nor ``stapel-reviews`` is workspace-keyed
(zero occurrences), and ``Case.scope_key`` already partitions the queue by an
opaque tenant string, so tenancy works without a capability door.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional
from uuid import UUID

logger = logging.getLogger(__name__)

ALLOW = "allow"
DENY = "deny"
UNAVAILABLE = "unavailable"

#: Action -> (model name, mandate verb). The clearance each one needs is the
#: model's ``@access`` declaration, so the table below is a routing map and
#: never a second copy of the levels.
ACTION_MANDATES = {
    # Reading the queue and a case card: Case view = MID (sensitive) —
    # the card carries complaint text and the complainant's identity.
    "queue.view": ("case", "view"),
    "case.view": ("case", "view"),
    # Claim, release, verdict, rescan: mutations of a sensitive model = HIGH.
    "case.claim": ("case", "change"),
    "case.resolve": ("case", "change"),
    "case.rescan": ("case", "change"),
    # Sanctions mirror StaffRoleAssignment: add/change = HIGH.
    "sanction.view": ("sanction", "view"),
    "sanction.issue": ("sanction", "add"),
    "sanction.lift": ("sanction", "change"),
    # The audit log is @access.ops: view HIGH, every mutation FORBIDDEN.
    "audit.view": ("caseevent", "view"),
    # Deciding an appeal changes the case it reopens.
    "appeal.view": ("appeal", "view"),
    "appeal.resolve": ("case", "change"),
}

#: Declared in full on day 1 so host role overlays never have to migrate,
#: even though ``authorize`` does not consult them while WORKSPACE_SCOPED is
#: False. Declaring the closed door is what keeps it a door rather than a
#: future rewrite.
CAPABILITIES = (
    "moderation.review",
    "moderation.sanction",
    "moderation.appeal.resolve",
    "moderation.policy.manage",
)

#: Action -> the workspace capability that would answer it if the door opened.
ACTION_CAPABILITIES = {
    "queue.view": "moderation.review",
    "case.view": "moderation.review",
    "case.claim": "moderation.review",
    "case.resolve": "moderation.review",
    "case.rescan": "moderation.review",
    "sanction.view": "moderation.sanction",
    "sanction.issue": "moderation.sanction",
    "sanction.lift": "moderation.sanction",
    "audit.view": "moderation.review",
    "appeal.view": "moderation.appeal.resolve",
    "appeal.resolve": "moderation.appeal.resolve",
}


@dataclass(frozen=True)
class Principal:
    """Who is asking. Built by the view layer, consumed only here.

    Fixed on day 1 so that an anonymous-report grant later is an additive
    branch rather than a rewrite: ``user_id=None`` means no session at all,
    ``is_anonymous`` marks an anonymous ACCOUNT of the auth axis (which does
    have a user_id).
    """

    user_id: Optional[UUID]
    is_staff: bool = False
    is_superuser: bool = False
    is_anonymous: bool = False
    user: object = None

    @classmethod
    def from_request(cls, request) -> "Principal":
        user = getattr(request, "user", None)
        authenticated = bool(getattr(user, "is_authenticated", False))
        return cls(
            user_id=getattr(user, "pk", None) if authenticated else None,
            is_staff=bool(getattr(user, "is_staff", False)),
            is_superuser=bool(getattr(user, "is_superuser", False)),
            is_anonymous=bool(getattr(user, "is_anonymous_account", False)),
            user=user if authenticated else None,
        )


class ScopeAccessUnavailable(Exception):
    """The host's ``MODERATOR_SCOPES`` Function rendered no answer."""


def moderator_scopes(principal: Principal, action: str) -> Optional[frozenset]:
    """The scopes *principal* moderates for *action*; ``None`` means every scope.

    Off by default (``STAPEL_MODERATION["MODERATOR_SCOPES"] = ""``): a mandate
    holder moderates every scope, as before. When a host names a comm
    Function there, it is asked ``{"user_id", "action"}`` and answers
    ``{"all": true}`` or ``{"scopes": [scope_key, ...]}``; anything else
    (``scopes`` that is not a list included) is an empty grant. A case with
    an empty ``scope_key`` is reachable only by an all-scope moderator unless
    the host lists ``""``. Asked on every request, never cached: a revoked
    grant stops working on the next call.

    Fails CLOSED: a Function that cannot answer — whatever its transport
    raises — raises :class:`ScopeAccessUnavailable` (503), never "every
    scope".
    """
    from .conf import moderation_settings

    name = str(moderation_settings.MODERATOR_SCOPES or "")
    if not name:
        return None
    if principal.user_id is None:
        return frozenset()

    from stapel_core import comm

    try:
        answer = comm.call(name, {"user_id": str(principal.user_id), "action": action}) or {}
    except Exception as exc:
        logger.error("moderation: %s could not answer for %s", name, action)
        raise ScopeAccessUnavailable(name) from exc
    if not isinstance(answer, dict):
        return frozenset()
    if answer.get("all") is True:
        return None
    granted = answer.get("scopes")
    if not isinstance(granted, (list, tuple)):
        return frozenset()
    return frozenset(str(s) for s in granted if s is not None)


def _scope_allows(scopes: Optional[frozenset], scope_key) -> bool:
    """Does a grant from :func:`moderator_scopes` cover ``scope_key``?"""
    return scopes is None or str(scope_key or "") in scopes


def authorize(*, principal: Principal, action: str, case=None) -> str:
    """Decide *action* for *principal*. Returns ``allow`` | ``deny`` | ``unavailable``.

    Given a ``case``, the decision is also held to the case's stored
    ``scope_key`` through :func:`moderator_scopes` — never to a scope the
    client names. ``unavailable`` means the host's scope Function could not
    answer (503, not 403). The mandate branch itself never returns it: the
    roles are already on the request as a JWT claim.
    """
    if action not in ACTION_MANDATES:
        raise ValueError(f"unknown moderation action: {action!r}")
    if principal.user_id is None:
        return DENY

    from .conf import moderation_settings

    if moderation_settings.WORKSPACE_SCOPED:
        # The declared, closed door. Left as an explicit refusal rather than
        # a silent fall-through so that flipping the switch without building
        # the branch fails loudly instead of granting everything.
        logger.error(
            "STAPEL_MODERATION['WORKSPACE_SCOPED'] is on but the workspace "
            "branch is not built in this version — denying %s",
            action,
        )
        return DENY

    model_name, verb = ACTION_MANDATES[action]
    user = principal.user
    if user is None:
        return DENY
    if not user.has_perm(f"moderation.{verb}_{model_name}"):
        return DENY
    if case is None:
        return ALLOW
    try:
        scopes = moderator_scopes(principal, action)
    except ScopeAccessUnavailable:
        return UNAVAILABLE
    return ALLOW if _scope_allows(scopes, case.scope_key) else DENY


class HasModerationMandate:
    """DRF permission asking :func:`authorize` for one declared action.

    Used as ``permission_classes = [HasModerationMandate.for_action("case.view")]``
    so the action a view needs is visible in ``urls_v1.py``-adjacent code
    rather than buried in a method body.
    """

    action = "queue.view"

    def __init__(self, action: Optional[str] = None):
        if action:
            self.action = action

    @classmethod
    def for_action(cls, action: str):
        if action not in ACTION_MANDATES:
            raise ValueError(f"unknown moderation action: {action!r}")
        return type(
            f"HasModerationMandate_{action.replace('.', '_')}",
            (cls,),
            {"action": action},
        )

    def has_permission(self, request, view) -> bool:
        action = getattr(view, "mandate_action", None) or self.action
        return authorize(principal=Principal.from_request(request), action=action) == ALLOW

    def has_object_permission(self, request, view, obj) -> bool:
        return self.has_permission(request, view)


class NotSanctioned:
    """DRF permission a HOST hangs on its own write views.

    This is the enforcement half moderation deliberately does NOT do itself
    (spec §9.4): the module answers "is this user sanctioned", the host's own
    endpoint refuses the action. Gating publication inside ``stapel-listings``
    would be a decision about the listings API, and that belongs to its owner.

    Fails OPEN when the moderation module cannot answer, and the choice is
    argued rather than assumed: the sanction that matters most (a suspension)
    has already killed the user's session through the blacklist, so a
    moderation outage that also blocked every unsanctioned user's writes would
    trade a small enforcement gap for a total outage of the host's product.

    Usage::

        class ListingCreateView(APIView):
            permission_classes = [IsNotAnonymousUser, NotSanctioned("listing")]
    """

    def __init__(self, scope: str = ""):
        self.scope = scope

    def has_permission(self, request, view) -> bool:
        from stapel_core.comm import CommError, call

        user = getattr(request, "user", None)
        if not getattr(user, "is_authenticated", False):
            return True
        payload = {"user_id": str(user.pk)}
        if self.scope:
            payload["scope"] = self.scope
        try:
            answer = call("moderation.check_sanctions", payload) or {}
        except (CommError, LookupError):
            logger.warning("moderation.check_sanctions unreachable — allowing the write")
            return True
        return bool(answer.get("allowed", True))

    def has_object_permission(self, request, view, obj) -> bool:
        return self.has_permission(request, view)


__all__ = [
    "ACTION_CAPABILITIES",
    "ACTION_MANDATES",
    "ALLOW",
    "CAPABILITIES",
    "DENY",
    "UNAVAILABLE",
    "HasModerationMandate",
    "NotSanctioned",
    "Principal",
    "ScopeAccessUnavailable",
    "authorize",
    "moderator_scopes",
]
