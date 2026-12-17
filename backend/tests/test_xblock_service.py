"""
Tests for the ``ai_extensions.v1`` XBlock runtime service (ADR 0014).

The service is exercised the way the XBlock runtime does: instantiated with ``runtime=`` and ``xblock=``.
"""
# pylint: disable=redefined-outer-name,unused-argument
import copy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from opaque_keys.edx.keys import UsageKey

from openedx_ai_extensions.workflows.models import AIWorkflowProfile, AIWorkflowScope, AIWorkflowSession
from openedx_ai_extensions.workflows.orchestrators.session_based_orchestrator import _execute_orchestrator_async
from openedx_ai_extensions.workflows.orchestrators.threaded_orchestrator import ThreadedLLMResponse
from openedx_ai_extensions.xblock_service import (
    AIExtensionsError,
    AIExtensionsService,
    InvalidConfigurationError,
    InvalidSessionError,
    LLMError,
    ProfileNotFoundError,
    UnsupportedActionError,
)

COURSE = "course-v1:edX+DemoX+Demo_Course"
UNIT = "block-v1:edX+DemoX+Demo_Course+type@problem+block@p1"
CONFIG = {
    "orchestrator_class": "ThreadedLLMResponse",
    "processor_config": {"LLMProcessor": {"function": "chat_with_context", "provider": "default", "api_key": "sk-1"}},
}
RUN = "openedx_ai_extensions.workflows.orchestrators.threaded_orchestrator.ThreadedLLMResponse.run"


@pytest.fixture
def user(db):
    return get_user_model().objects.create_user(username="svc-user", password="x")


def make_service(user_id, usage_key=UNIT):
    """Build the service bound to a fake block, with a runtime offering the ``user`` service."""
    usage = UsageKey.from_string(usage_key)
    block = SimpleNamespace(scope_ids=SimpleNamespace(usage_id=usage))
    current = SimpleNamespace(opt_attrs={"edx-platform.user_id": user_id})
    runtime = SimpleNamespace(service=lambda _block, name: SimpleNamespace(get_current_user=lambda: current))
    return AIExtensionsService(runtime=runtime, xblock=block)


@pytest.fixture
def service(user):
    return make_service(user.id)


@pytest.fixture
def stored_profile(db):
    return AIWorkflowProfile.objects.create(slug="svc-chat", base_filepath="examples/openai/chat.json")


# ---------------------------------------------------------------------------
# get_profiles
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_get_profiles_lists_stored_profiles_without_sensitive_keys(service):
    AIWorkflowProfile.objects.create(
        slug="b-secret", description="has a key", base_filepath="examples/openai/chat.json",
        content_patch='{"processor_config": {"LLMProcessor": {"api_key": "sk-hidden", "options": {"token": "t"}}}}',
    )
    AIWorkflowProfile.objects.create(slug="a-plain", base_filepath="examples/openai/chat.json")
    with patch(RUN, return_value={}):
        service.run_config(CONFIG)  # creates an inline profile

    profiles = service.get_profiles()

    assert [p["slug"] for p in profiles] == ["a-plain", "b-secret"]  # ordered, inline not listed
    assert profiles[1]["description"] == "has a key"
    llm = profiles[1]["config"]["processor_config"]["LLMProcessor"]
    assert "api_key" not in llm and "token" not in llm["options"]
    assert "sk-hidden" not in str(profiles)
    assert profiles[1]["config"]["orchestrator_class"]  # the rest of the config is intact


@pytest.mark.django_db
def test_get_profiles_slug_works_with_run_profile(service):
    AIWorkflowProfile.objects.create(slug="chat", base_filepath="examples/openai/chat.json")
    slug = service.get_profiles()[0]["slug"]
    with patch(RUN, return_value={}):
        assert service.run_profile(slug)["session_id"]


# ---------------------------------------------------------------------------
# run_profile, sessions and the envelope
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_run_profile_unknown_slug(service):
    with pytest.raises(ProfileNotFoundError):
        service.run_profile("nope")


@pytest.mark.django_db
def test_run_profile_wraps_result_and_creates_scopeless_single_session(
    service, stored_profile,
):
    with patch(RUN, return_value={"status": "completed", "response": "hi"}) as run:
        out = service.run_profile("svc-chat", {"text": "hello"})
    run.assert_called_once()
    assert out["result"] == {"status": "completed", "response": "hi"}
    assert out["session_key"].startswith("single:")
    session = AIWorkflowSession.objects.get(id=out["session_id"])
    assert session.scope is None and session.profile == stored_profile
    assert str(session.location_id) == UNIT and str(session.course_id) == COURSE


@pytest.mark.django_db
def test_session_reaches(service, stored_profile):
    with patch(RUN, return_value={}):
        first = service.run_profile("svc-chat")
        other = service.run_profile("svc-chat")
        resumed = service.run_profile("svc-chat", session_key=first["session_key"])  # key as returned
        block = service.run_profile("svc-chat", session_reach="block")
        course = service.run_profile("svc-chat", session_reach="course")
    assert first["session_id"] != other["session_id"]
    assert resumed["session_id"] == first["session_id"]
    assert block["session_key"] == f"block:{UNIT}"
    assert course["session_key"] == f"course:{COURSE}"


@pytest.mark.django_db
@pytest.mark.parametrize("kwargs", [
    {"session_reach": "scope"},
    {"session_reach": "block", "session_key": "x"},
    {"session_reach": "bogus"},
])
def test_invalid_session_options(service, stored_profile, kwargs):
    with pytest.raises(InvalidSessionError):
        service.run_profile("svc-chat", **kwargs)


@pytest.mark.django_db
def test_unsupported_and_private_actions(service, stored_profile):
    for action in ("nope", "_get_submission_processor"):
        with pytest.raises(UnsupportedActionError):
            service.run_profile("svc-chat", action=action)


@pytest.mark.django_db
def test_clear_session_still_returns_session_ids(service, stored_profile):
    out = service.run_profile("svc-chat", action="clear_session")
    assert out["result"]["status"] == "session_cleared"
    assert out["session_id"] and not AIWorkflowSession.objects.filter(id=out["session_id"]).exists()


@pytest.mark.django_db
def test_requires_authenticated_user(stored_profile):
    with pytest.raises(AIExtensionsError):
        make_service(None).run_profile("svc-chat")


# ---------------------------------------------------------------------------
# Results and errors
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_generator_is_consumed_into_complete_text(service, stored_profile):
    with patch(RUN, return_value=(chunk for chunk in (b"Hel", b"lo"))):
        assert service.run_profile("svc-chat")["result"] == "Hello"


@pytest.mark.django_db
def test_stream_error_marker_and_error_dicts_raise_llm_error(service, stored_profile):
    with patch(RUN, return_value=(c for c in (b'||{"error_in_stream": true}||',))), pytest.raises(LLMError):
        service.run_profile("svc-chat")
    with patch(RUN, return_value={"error": "boom"}), pytest.raises(LLMError):
        service.run_profile("svc-chat")


@pytest.mark.django_db
def test_provider_exception_is_wrapped(service, stored_profile):
    from litellm.exceptions import Timeout  # pylint: disable=import-outside-toplevel
    with patch(RUN, side_effect=Timeout("slow", model="m", llm_provider="p")), pytest.raises(LLMError):
        service.run_profile("svc-chat")


@pytest.mark.django_db
def test_orchestrator_without_sessions_returns_null_session_ids(service):
    config = {"orchestrator_class": "MockResponse", "processor_config": {"LLMProcessor": {"function": "x"}}}
    out = service.run_config(config)
    assert out["session_key"] is None and out["session_id"] is None
    assert out["result"]["status"]


# ---------------------------------------------------------------------------
# run_config: inline profiles
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_inline_profile_is_stored_without_secrets_and_runs_with_them(service):
    seen = {}

    def capture(orchestrator, _input):
        seen["config"] = orchestrator.profile.processor_config
        return {}

    with patch(RUN, autospec=True, side_effect=capture):
        out = service.run_config(CONFIG)

    profile = AIWorkflowSession.objects.get(id=out["session_id"]).profile
    assert profile.is_inline and profile.slug.startswith("inline-")
    assert "api_key" not in profile.content_patch
    assert "api_key" not in profile.config["processor_config"]["LLMProcessor"]
    assert profile.config["orchestrator_class"] == "ThreadedLLMResponse"
    assert seen["config"]["LLMProcessor"]["api_key"] == "sk-1"  # the call used what the caller sent


@pytest.mark.django_db
def test_configs_differing_only_in_secrets_share_profile_and_sessions(service):
    other = copy.deepcopy(CONFIG)
    other["processor_config"]["LLMProcessor"]["api_key"] = "sk-2"
    with patch(RUN, return_value={}):
        first = service.run_config(CONFIG, session_reach="block")
        second = service.run_config(other, session_reach="block")
    assert first["session_id"] == second["session_id"]
    assert AIWorkflowProfile.objects.filter(is_inline=True).count() == 1


@pytest.mark.django_db
def test_invalid_inline_config(service):
    for config in ("nope", {"orchestrator_class": ""}, {"orchestrator_class": "X", "processor_config": {1, 2}},
                   {**CONFIG, "actuator_config": {}}):
        with pytest.raises(InvalidConfigurationError):
            service.run_config(config)


@pytest.mark.django_db
def test_async_is_rejected_for_inline_secrets_and_allowed_without(service):
    with pytest.raises(InvalidConfigurationError):
        service.run_config(CONFIG, action="run_async")
    keyless = copy.deepcopy(CONFIG)
    del keyless["processor_config"]["LLMProcessor"]["api_key"]
    with patch(
        "openedx_ai_extensions.workflows.orchestrators.session_based_orchestrator._execute_orchestrator_async"
    ) as task:
        task.delay.return_value = SimpleNamespace(id="t1")
        out = service.run_config(keyless, action="run_async")
    assert out["result"]["status"] == "processing"
    assert out["session_key"].startswith("single:")


@pytest.mark.django_db
def test_async_task_runs_scopeless_session(service):
    keyless = copy.deepcopy(CONFIG)
    del keyless["processor_config"]["LLMProcessor"]["api_key"]
    with patch(RUN, return_value={}):
        session = AIWorkflowSession.objects.get(id=service.run_config(keyless)["session_id"])
    assert session.scope is None
    with patch.object(ThreadedLLMResponse, "run", autospec=True, return_value={"ok": True}) as run:
        _execute_orchestrator_async.apply(kwargs={
            "session_id": session.id, "action": "run",
            "params": {"input_data": "hi", "course_id": COURSE, "location_id": UNIT},
        }).get()
    assert run.call_args.args[0].session.id == session.id


@pytest.mark.django_db
def test_inline_profile_cannot_be_assigned_to_a_scope(service):
    with patch(RUN, return_value={}):
        out = service.run_config(CONFIG)
    inline = AIWorkflowSession.objects.get(id=out["session_id"]).profile
    with pytest.raises(ValidationError):
        AIWorkflowScope.objects.create(service_variant="lms", profile=inline, ui_slot_selector_id="x")


@pytest.mark.django_db
def test_inline_profile_admin_form_renders_read_only(service):
    """The admin opens an inline profile read-only, without the editable fields the form customizes."""
    from django.contrib.admin import AdminSite  # pylint: disable=import-outside-toplevel
    from django.contrib.admin.utils import flatten_fieldsets  # pylint: disable=import-outside-toplevel
    from django.test import RequestFactory  # pylint: disable=import-outside-toplevel

    from openedx_ai_extensions.admin import AIWorkflowProfileAdmin  # pylint: disable=import-outside-toplevel

    with patch(RUN, return_value={}):
        out = service.run_config(CONFIG)
    profile = AIWorkflowSession.objects.get(id=out["session_id"]).profile
    model_admin = AIWorkflowProfileAdmin(AIWorkflowProfile, AdminSite())
    request = RequestFactory().get("/")
    request.user = get_user_model().objects.create_superuser(username="admin", password="x")

    # The same calls Django's change view makes.
    fields = flatten_fieldsets(model_admin.get_fieldsets(request, profile))
    form = model_admin.get_form(request, profile, change=True, fields=fields)(instance=profile)

    assert "base_filepath" not in form.fields


# ---------------------------------------------------------------------------
# Code review fixes
# ---------------------------------------------------------------------------

def test_strip_sensitive_config_catches_litellm_credentials_and_keeps_schema_fields():
    from openedx_ai_extensions.utils import strip_sensitive_config  # pylint: disable=import-outside-toplevel
    options = {
        "aws_secret_access_key": "s", "vertex_credentials": "c", "azure_ad_token": "t", "client_secret": "x",
        "OPENAI_API_KEY": "k", "extra_headers": {"Authorization": "Bearer b"}, "max_tokens": 10,
        "text": {"format": {"schema": {"properties": {"token": {"type": "string"}}, "required": ["token"]}}},
    }
    stripped = strip_sensitive_config({"options": options})["options"]
    assert stripped == {
        "extra_headers": {}, "max_tokens": 10,
        "text": {"format": {"schema": {"properties": {"token": {"type": "string"}}, "required": ["token"]}}},
    }


@pytest.mark.django_db
def test_any_action_exception_is_wrapped(service, stored_profile):
    from litellm.exceptions import BadRequestError  # pylint: disable=import-outside-toplevel
    for exc in (BadRequestError("bad model", model="m", llm_provider="p"), RuntimeError("boom")):
        with patch(RUN, side_effect=exc), pytest.raises(LLMError):
            service.run_profile("svc-chat")


@pytest.mark.django_db
def test_concurrent_inline_insert_reuses_the_row_and_bad_stored_config_is_invalid(service):
    with patch(RUN, return_value={}):
        profile_id = AIWorkflowSession.objects.get(id=service.run_config(CONFIG)["session_id"]).profile_id
        with patch.object(AIWorkflowProfile.objects, "get_or_create", side_effect=ValidationError("dup")):
            out = service.run_config(CONFIG)
    assert AIWorkflowSession.objects.get(id=out["session_id"]).profile_id == profile_id
    other = {**CONFIG, "orchestrator_class": "MockResponse"}
    with patch.object(AIWorkflowProfile.objects, "get_or_create", side_effect=ValidationError("bad")), \
            pytest.raises(InvalidConfigurationError):
        service.run_config(other)


@pytest.mark.django_db
def test_missing_user_service_or_user_raises_service_error(user, stored_profile):
    def no_user_service(_block, _name):
        raise LookupError("Service 'user' was not requested.")

    service = make_service(user.id)
    service.runtime = SimpleNamespace(service=no_user_service)
    with pytest.raises(AIExtensionsError, match="needs"):
        service.run_profile("svc-chat")
    with pytest.raises(AIExtensionsError, match="No user"):
        make_service(user.id + 1000).run_profile("svc-chat")


@pytest.mark.django_db
def test_library_block_has_no_course_id(user, stored_profile):
    service = make_service(user.id, usage_key="lb:edX:lib1:problem:p1")
    with patch(RUN, return_value={}):
        session = AIWorkflowSession.objects.get(id=service.run_profile("svc-chat")["session_id"])
    assert session.course_id is None
    assert str(session.location_id) == "lb:edX:lib1:problem:p1"


@pytest.mark.django_db
def test_run_config_restores_secrets_from_base_profile(service):
    AIWorkflowProfile.objects.create(
        slug="grader", base_filepath="examples/openai/chat.json",
        content_patch='{"processor_config": {"LLMProcessor": {"options": {"api_key": "sk-stored"}}}}',
    )
    config = next(p["config"] for p in service.get_profiles() if p["slug"] == "grader")
    config["processor_config"]["LLMProcessor"]["prompt"] = "edited"
    seen = {}

    def capture(orchestrator, _input):
        seen["config"] = orchestrator.profile.processor_config["LLMProcessor"]
        return {}

    with patch(RUN, autospec=True, side_effect=capture):
        service.run_config({**config, "orchestrator_class": "ThreadedLLMResponse"}, base_profile="grader")
    assert seen["config"]["options"]["api_key"] == "sk-stored" and seen["config"]["prompt"] == "edited"
    with pytest.raises(ProfileNotFoundError):
        service.run_config(config, base_profile="missing")
