"""
Session key policy for AI workflow sessions (see ADR 0013).

A session is identified by (user, profile, session_key). The key is
``<reach>:<value>``, where the reach says who shares the session.
"""
import uuid
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import models

SESSION_KEY_MAX_LENGTH = 512


class SessionReach(models.TextChoices):
    SINGLE = "single", "One conversation, not shared"
    BLOCK = "block", "Shared on one usage key"
    COURSE = "course", "Shared across the course"
    SCOPE = "scope", "Shared wherever the AIWorkflowScope applies"


# SCOPE needs a UI scope, so only an orchestrator default can produce it.
CALLER_REACHES = {SessionReach.SINGLE, SessionReach.BLOCK, SessionReach.COURSE}


@dataclass(frozen=True)
class SessionKey:
    """A resolved ``<reach>:<value>`` session key."""

    reach: SessionReach
    value: str

    def __str__(self):
        return f"{self.reach.value}:{self.value}"

    @classmethod
    def build(cls, reach, *, scope=None, course_id=None, location_id=None, value=None):
        """Build the key for ``reach`` from the running context."""
        try:
            reach = SessionReach(reach)
        except ValueError as exc:
            raise ValidationError(f"Unknown session reach '{reach}'.") from exc
        if value is not None and reach != SessionReach.SINGLE:
            raise ValidationError("A session_key value is only accepted with reach 'single'.")

        if reach == SessionReach.SINGLE:
            key = cls(reach, value or uuid.uuid4().hex)
        elif reach == SessionReach.BLOCK:
            key = cls(reach, str(_required(location_id, "location_id", reach)))
        elif reach == SessionReach.COURSE:
            key = cls(reach, str(_required(course_id, "course_id", reach)))
        else:
            scope_id = str(_required(scope, "AIWorkflowScope", reach).id)
            # A site-wide scope still keeps one session per course, as before ADR 0013.
            key = cls(reach, f"{scope_id}:{course_id}" if course_id else scope_id)

        if len(str(key)) > SESSION_KEY_MAX_LENGTH:
            raise ValidationError(f"session_key exceeds {SESSION_KEY_MAX_LENGTH} characters.")
        return key

    @classmethod
    def resolve(cls, orchestrator_cls, *, requested_reach=None, requested_value=None, **context):
        """Caller-requested reach wins over the orchestrator default."""
        if requested_reach is not None and requested_reach not in CALLER_REACHES:
            raise ValidationError(f"Reach '{requested_reach}' cannot be requested by a caller.")
        if requested_reach is not None:
            return cls.build(requested_reach, value=requested_value, **context)
        return cls.build(default_reach(orchestrator_cls.default_session_reach, **context), **context)


# Context each reach needs; a default reach whose context is missing widens to the next one.
_NEEDS = {SessionReach.BLOCK: "location_id", SessionReach.COURSE: "course_id", SessionReach.SCOPE: "scope"}
_WIDER = {SessionReach.BLOCK: SessionReach.COURSE, SessionReach.COURSE: SessionReach.SCOPE}


def default_reach(reach, **context):
    """Widen ``reach`` (block -> course -> scope) until the context has what it needs."""
    reach = SessionReach(reach)
    while reach in _WIDER and context.get(_NEEDS[reach]) is None:
        reach = _WIDER[reach]
    return reach


def _required(item, name, reach):
    if item is None:
        raise ValidationError(f"Reach '{reach.value}' requires {name}.")
    return item
