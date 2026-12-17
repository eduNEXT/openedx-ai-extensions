"""
The ``ai_extensions.v1`` XBlock runtime service (ADR 0014).

The XBlock runtime instantiates this class as
``AIExtensionsService(runtime=runtime, xblock=block)`` for a block that declared
``@XBlock.needs("ai_extensions.v1")`` / ``@XBlock.wants("ai_extensions.v1")``.
The block must also declare ``@XBlock.needs("user")``: the service runs as the runtime's user.

This module must not import ``xblock``: the provider contract is only "a class
instantiable with ``runtime=`` and ``xblock=`` keyword arguments".
"""
import hashlib
import json
import logging

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from opaque_keys.edx.keys import CourseKey

from openedx_ai_extensions.utils import (
    STREAMING_FAILED_MESSAGE,
    is_generator,
    restore_sensitive_config,
    strip_sensitive_config,
)
from openedx_ai_extensions.workflows.models import AIWorkflowProfile, AIWorkflowScope
from openedx_ai_extensions.workflows.orchestrators import BaseOrchestrator
from openedx_ai_extensions.workflows.template_utils import validate_workflow_config

from .errors import (
    AIExtensionsError,
    InvalidConfigurationError,
    InvalidSessionError,
    LLMError,
    ProfileNotFoundError,
    UnsupportedActionError,
)

logger = logging.getLogger(__name__)

INLINE_BASE_TEMPLATE = "base/inline.json"
# The profile schema requires UI components; an XBlock never uses them through this API.
EMPTY_ACTUATORS = {"UIComponents": {"request": {}, "response": {}}}


class AIExtensionsService:
    """Lets an XBlock run AI workflow profiles, stored or inline, bound to that block."""

    def __init__(self, **kwargs):
        self.runtime = kwargs.get("runtime")
        self.xblock = kwargs.get("xblock")

    def get_profiles(self):
        """
        List the stored profiles, to learn the slug ``run_profile`` takes.

        Returns ``[{"slug", "description", "config"}, ...]`` ordered by slug. ``config`` has every sensitive key
        removed. Inline profiles are not listed.
        """
        return [
            {
                "slug": profile.slug,
                "description": profile.description,
                "config": strip_sensitive_config(profile.config),
            }
            for profile in AIWorkflowProfile.objects.filter(is_inline=False).order_by("slug")
        ]

    # pylint: disable=redefined-builtin
    def run_profile(self, profile_slug, input=None, *, action="run", session_reach="single", session_key=None):
        """
        Run a profile stored in the database.

        Returns ``{"result": ..., "session_key": ..., "session_id": ...}``.
        """
        try:
            profile = AIWorkflowProfile.objects.get(slug=profile_slug)
        except AIWorkflowProfile.DoesNotExist as exc:
            raise ProfileNotFoundError(f"No profile with slug '{profile_slug}'.") from exc
        return self._run(profile, input, action=action, session_reach=session_reach, session_key=session_key)

    # pylint: disable=redefined-builtin
    def run_config(
        self, config, input=None, *, action="run", session_reach="single", session_key=None, base_profile=None,
    ):
        """
        Run a profile defined by the caller.

        The configuration is stored without its secrets as an inline profile, which only provides the
        session identity. The run itself uses ``config`` as received, secrets included.

        ``base_profile`` is the slug of the stored profile ``config`` was copied from (``get_profiles`` hands
        configs out without their secrets): the secrets ``config`` lacks are taken from it.
        """
        if base_profile is not None:
            try:
                source = AIWorkflowProfile.objects.get(slug=base_profile, is_inline=False).config
            except AIWorkflowProfile.DoesNotExist as exc:
                raise ProfileNotFoundError(f"No profile with slug '{base_profile}'.") from exc
            config = restore_sensitive_config(config, source)
        full = _normalize(config)
        stored = _normalize(strip_sensitive_config(config))
        if action == "run_async" and stored != full:
            raise InvalidConfigurationError("An inline configuration with secrets cannot run asynchronously.")
        is_valid, errors = validate_workflow_config(full)
        if not is_valid:
            raise InvalidConfigurationError("; ".join(errors))

        content = json.dumps(stored, sort_keys=True)
        slug = f"inline-{hashlib.sha256(content.encode()).hexdigest()}"
        try:
            profile, _ = AIWorkflowProfile.objects.get_or_create(
                slug=slug,
                defaults={
                    "base_filepath": INLINE_BASE_TEMPLATE,
                    "content_patch": content,
                    "is_inline": True,
                    "description": "Created through the ai_extensions.v1 service.",
                },
            )
        except ValidationError as exc:
            # save() runs full_clean(), so a concurrent insert of the same slug fails validation, not the insert.
            profile = AIWorkflowProfile.objects.filter(slug=slug).first()
            if profile is None:
                raise InvalidConfigurationError("; ".join(exc.messages)) from exc
        profile.config = full  # cached_property: this call runs with the secrets the row never stored
        return self._run(profile, input, action=action, session_reach=session_reach, session_key=session_key)

    def _run(self, profile, input, *, action, session_reach, session_key):  # pylint: disable=redefined-builtin
        """Run ``action`` on the orchestrator of ``profile``; the path shared by both entry points."""
        # Never a UI scope: the unsaved one only carries the profile, so sessions are stored with scope=None.
        workflow = AIWorkflowScope(profile=profile)
        workflow.action = action
        if isinstance(session_key, str):
            session_key = session_key.removeprefix("single:")  # accept the key exactly as a call returned it

        try:
            orchestrator = BaseOrchestrator.get_orchestrator(
                workflow=workflow,
                user=self._user(),
                context=self._context(),
                session_reach=session_reach,
                session_key=session_key,
            )
        except ValidationError as exc:
            raise InvalidSessionError("; ".join(exc.messages)) from exc
        except (AttributeError, ImportError, TypeError) as exc:
            raise InvalidConfigurationError(f"Cannot build the orchestrator: {exc}") from exc

        method = getattr(orchestrator, action, None)
        if action.startswith("_") or not callable(method):
            raise UnsupportedActionError(f"The orchestrator does not implement action '{action}'.")

        # Read before the call: an action like clear_session deletes the row.
        session = getattr(orchestrator, "session", None)
        envelope = {
            "session_key": session.session_key if session else None,
            "session_id": str(session.id) if session else None,
        }

        try:
            result = method(input)
            if is_generator(result):
                result = _consume(result)
        except AIExtensionsError:
            raise
        except Exception as exc:
            # LiteLLM raises many types (BadRequestError, BudgetExceededError, ...); XBlocks only see LLMError.
            logger.exception("The %s action of profile %s failed", action, profile.slug)
            raise LLMError(str(exc)) from exc
        if isinstance(result, dict) and "error" in result:
            raise LLMError(str(result["error"]))
        return {"result": result, **envelope}

    def _context(self):
        """Course and location of the bound block; callers cannot ask for another block's."""
        usage_key = getattr(getattr(self.xblock, "scope_ids", None), "usage_id", None)
        context_key = getattr(usage_key, "context_key", None)
        return {
            # A content library block has a library key here, which is no course.
            "course_id": str(context_key) if isinstance(context_key, CourseKey) else None,
            "location_id": str(usage_key) if usage_key else None,
        }

    def _user(self):
        """The authenticated user of the runtime's ``user`` service."""
        try:
            current = self.runtime.service(self.xblock, "user").get_current_user()
        except Exception as exc:
            # e.g. NoSuchServiceError; this module must not import xblock to name it.
            raise AIExtensionsError(
                "The service needs the runtime 'user' service: declare @XBlock.needs('user') on the block."
            ) from exc
        user_id = current.opt_attrs.get("edx-platform.user_id") if current else None
        if user_id is None:
            raise AIExtensionsError("The service requires an authenticated user.")
        try:
            return get_user_model().objects.get(id=user_id)
        except get_user_model().DoesNotExist as exc:
            raise AIExtensionsError(f"No user with id {user_id}.") from exc


def _normalize(config):
    """Fill the defaults and sort the keys, so equal configurations are byte-equal."""
    if not isinstance(config, dict):
        raise InvalidConfigurationError("The configuration must be a dict.")
    try:
        full = {"actuator_config": EMPTY_ACTUATORS, "schema_version": "1.0", **config}
        return json.loads(json.dumps(full, sort_keys=True))
    except TypeError as exc:
        raise InvalidConfigurationError(f"The configuration must be JSON-serializable: {exc}") from exc


def _consume(stream):
    """XBlock handlers are request/response: collect a streamed answer into the complete text."""
    text = "".join(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk) for chunk in stream)
    if '||{"error_in_stream":' in text:
        raise LLMError(STREAMING_FAILED_MESSAGE)
    return text
