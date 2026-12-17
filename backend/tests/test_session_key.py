"""
Tests for the explicit session key (ADR 0013).
"""
import importlib
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey

from openedx_ai_extensions.workflows.models import AIWorkflowProfile, AIWorkflowScope, AIWorkflowSession
from openedx_ai_extensions.workflows.orchestrators.direct_orchestrator import EducatorAssistantOrchestrator
from openedx_ai_extensions.workflows.orchestrators.flashcards_orchestrator import FlashCardsOrchestrator
from openedx_ai_extensions.workflows.orchestrators.session_based_orchestrator import _execute_orchestrator_async
from openedx_ai_extensions.workflows.orchestrators.threaded_orchestrator import ThreadedLLMResponse
from openedx_ai_extensions.workflows.session_key import SessionKey, SessionReach

COURSE = "course-v1:edX+DemoX+Demo_Course"
UNIT = "block-v1:edX+DemoX+Demo_Course+type@vertical+block@unit1"


class _Scope:
    id = 12


class _Orchestrator:
    default_session_reach = SessionReach.BLOCK


# ---------------------------------------------------------------------------
# SessionKey.build / resolve
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reach, expected", [
    ("block", f"block:{UNIT}"),
    ("course", f"course:{COURSE}"),
    ("scope", f"scope:12:{COURSE}"),
])
def test_build_deterministic_reaches(reach, expected):
    assert str(SessionKey.build(reach, scope=_Scope(), course_id=COURSE, location_id=UNIT)) == expected


def test_build_scope_without_course():
    assert str(SessionKey.build("scope", scope=_Scope())) == "scope:12"


@pytest.mark.parametrize("context, expected", [
    ({"course_id": COURSE, "scope": _Scope()}, f"course:{COURSE}"),  # block -> course
    ({"scope": _Scope()}, "scope:12"),                                 # block -> course -> scope
])
def test_resolve_default_reach_widens_when_context_missing(context, expected):
    assert str(SessionKey.resolve(_Orchestrator, **context)) == expected


def test_resolve_requested_reach_does_not_widen():
    with pytest.raises(ValidationError):
        SessionKey.resolve(_Orchestrator, requested_reach="block", course_id=COURSE)


def test_build_single_uses_value_or_generates_one():
    assert str(SessionKey.build("single", value="attempt-2")) == "single:attempt-2"
    generated = str(SessionKey.build("single"))
    assert generated.startswith("single:") and len(generated) == len("single:") + 32
    assert generated != str(SessionKey.build("single"))


@pytest.mark.parametrize("kwargs", [
    {"reach": "block"},                                 # missing location_id
    {"reach": "course"},                                # missing course_id
    {"reach": "scope"},                                 # missing scope, no silent fallback
    {"reach": "block", "location_id": UNIT, "value": "x"},  # value only with single
    {"reach": "single", "value": "x" * 512},           # too long with prefix
    {"reach": "nope"},                                  # unknown reach
])
def test_build_rejects_invalid(kwargs):
    with pytest.raises(ValidationError):
        SessionKey.build(**kwargs)


def test_resolve_caller_reach_overrides_default():
    key = SessionKey.resolve(_Orchestrator, requested_reach="course", course_id=COURSE, location_id=UNIT)
    assert str(key) == f"course:{COURSE}"
    assert str(SessionKey.resolve(_Orchestrator, location_id=UNIT)) == f"block:{UNIT}"


def test_resolve_rejects_scope_from_caller():
    with pytest.raises(ValidationError):
        SessionKey.resolve(_Orchestrator, requested_reach="scope", scope=_Scope())


# ---------------------------------------------------------------------------
# Orchestrator + async task
# ---------------------------------------------------------------------------

@pytest.fixture
def user(db):  # pylint: disable=unused-argument
    return get_user_model().objects.create_user(username="sk-user", password="x")


def _profile(slug, base_filepath):
    return AIWorkflowProfile.objects.create(slug=slug, base_filepath=base_filepath, content_patch="{}")


def _scope(profile, slot="slot"):
    return AIWorkflowScope.objects.create(
        course_id=CourseKey.from_string(COURSE), service_variant="lms", profile=profile,
        enabled=True, ui_slot_selector_id=slot,
    )


@pytest.mark.django_db
def test_two_scopes_same_profile_share_block_session(user):  # pylint: disable=redefined-outer-name
    profile = _profile("sk-chat", "examples/openai/chat.json")
    context = {"course_id": COURSE, "location_id": UNIT}
    first = ThreadedLLMResponse(workflow=_scope(profile, "a"), user=user, context=context).session
    second = ThreadedLLMResponse(workflow=_scope(profile, "b"), user=user, context=context).session
    assert first.id == second.id


@pytest.mark.django_db
def test_educator_assistant_shares_one_course_session_without_location(user):  # pylint: disable=redefined-outer-name
    scope = _scope(_profile("sk-educator", "base/library_questions_creator.json"))
    outline = EducatorAssistantOrchestrator(workflow=scope, user=user, context={"course_id": COURSE}).session
    unit = EducatorAssistantOrchestrator(
        workflow=scope, user=user, context={"course_id": COURSE, "location_id": UNIT},
    ).session
    assert outline.id == unit.id
    assert outline.session_key == f"course:{COURSE}"


@pytest.mark.django_db
def test_single_reach_creates_then_resumes(user):  # pylint: disable=redefined-outer-name
    scope = _scope(_profile("sk-chat", "examples/openai/chat.json"))
    context = {"course_id": COURSE, "location_id": UNIT}
    first = ThreadedLLMResponse(workflow=scope, user=user, context=context, session_reach="single").session
    again = ThreadedLLMResponse(workflow=scope, user=user, context=context, session_reach="single").session
    resumed = ThreadedLLMResponse(
        workflow=scope, user=user, context=context,
        session_reach="single", session_key=first.session_key.split(":", 1)[1],
    ).session
    assert first.id != again.id
    assert resumed.id == first.id


@pytest.mark.django_db
def test_async_task_reuses_session_and_gets_location_from_params(user):  # pylint: disable=redefined-outer-name
    scope = _scope(_profile("sk-chat", "examples/openai/chat.json"))
    session = ThreadedLLMResponse(
        workflow=scope, user=user, context={"course_id": COURSE, "location_id": UNIT}, session_reach="single",
    ).session
    other_unit = UNIT.replace("unit1", "unit2")

    with patch.object(ThreadedLLMResponse, "run", autospec=True, return_value={"status": "completed"}) as run:
        _execute_orchestrator_async.apply(kwargs={
            "session_id": session.id, "action": "run",
            "params": {"input_data": "hi", "course_id": COURSE, "location_id": other_unit},
        }).get()

    orchestrator = run.call_args.args[0]
    assert run.call_args.kwargs == {"input_data": "hi"}
    assert orchestrator.session.id == session.id
    assert orchestrator.location_id == other_unit
    assert AIWorkflowSession.objects.filter(user=user).count() == 1


# ---------------------------------------------------------------------------
# Migration backfill
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_backfill_session_keys(user):  # pylint: disable=redefined-outer-name
    migration = importlib.import_module("openedx_ai_extensions.migrations.0009_aiworkflowsession_session_key")
    educator = _profile("sk-educator", "base/library_questions_creator.json")
    chat, cards, suggest = (
        _profile("sk-chat", "examples/openai/chat.json"),
        _profile("sk-cards", "experimental/flashcards.json"),
        _profile("sk-suggest", "experimental/content_suggestions.json"),
    )
    scope_a, scope_b = _scope(cards, "a"), _scope(suggest, "b")
    now = timezone.now()

    def make(n, profile, scope, location=None, *, created=None, updated=None):
        row = AIWorkflowSession.objects.create(
            user=user, profile=profile, scope=scope, course_id=CourseKey.from_string(COURSE),
            location_id=location, session_key=f"tmp-{n}",
        )
        AIWorkflowSession.objects.filter(id=row.id).update(created_at=created or now, updated_at=updated or now)
        return row

    chat_old = make(1, chat, scope_a, UNIT, updated=now - timedelta(days=1))
    chat_new = make(2, chat, scope_b, UNIT)
    chat_no_location = make(3, chat, scope_a)
    card = make(4, cards, scope_a)
    suggest_old = make(5, suggest, scope_a, created=now - timedelta(days=1))
    suggest_new = make(6, suggest, scope_b)
    educator_row = make(7, educator, scope_a, UNIT)

    migration.backfill_session_keys(apps, None)

    def key(row):
        return AIWorkflowSession.objects.get(id=row.id).session_key

    assert key(chat_new) == f"block:{UNIT}"
    assert key(chat_old) == f"single:legacy-{chat_old.id}"
    assert key(chat_no_location) == f"course:{COURSE}"
    assert key(card) == f"scope:{scope_a.id}:{COURSE}"
    assert key(suggest_old) == f"course:{COURSE}"
    assert key(suggest_new) == f"single:legacy-{suggest_new.id}"
    assert key(educator_row) == f"course:{COURSE}"


@pytest.mark.django_db
def test_async_task_runs_session_profile_when_scope_is_gone(user):  # pylint: disable=redefined-outer-name
    profile = _profile("sk-chat", "examples/openai/chat.json")
    session = ThreadedLLMResponse(
        workflow=_scope(profile), user=user, context={"course_id": COURSE, "location_id": UNIT},
    ).session
    session.scope.delete()  # SET_NULL keeps the session
    session.refresh_from_db()
    assert session.scope is None

    with patch.object(ThreadedLLMResponse, "run", autospec=True, return_value={"status": "completed"}) as run:
        _execute_orchestrator_async.apply(kwargs={
            "session_id": session.id, "action": "run",
            "params": {"input_data": "hi", "course_id": COURSE, "location_id": UNIT, "scope_id": None},
        }).get()

    orchestrator = run.call_args.args[0]
    assert orchestrator.session.id == session.id
    assert orchestrator.profile == profile


@pytest.mark.django_db
def test_scope_reach_keeps_one_session_per_course(user):  # pylint: disable=redefined-outer-name
    scope = _scope(_profile("sk-cards", "experimental/flashcards.json"))
    other = "course-v1:edX+Other+Run"
    a = FlashCardsOrchestrator(workflow=scope, user=user, context={"course_id": COURSE}).session
    b = FlashCardsOrchestrator(workflow=scope, user=user, context={"course_id": other}).session
    assert a.id != b.id
    assert b.session_key == f"scope:{scope.id}:{other}"
