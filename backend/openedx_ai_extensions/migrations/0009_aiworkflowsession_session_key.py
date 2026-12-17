"""
Identify sessions by (user, profile, session_key). See ADR 0013.
"""
from collections import defaultdict
from datetime import datetime, timezone

from django.db import migrations, models

from openedx_ai_extensions.workflows.template_utils import get_effective_config, parse_json5_string

# Orchestrators whose default reach is not ``block``, at the time of this migration.
REACH_BY_ORCHESTRATOR = {
    "EducatorAssistantOrchestrator": "course",
    "FlashCardsOrchestrator": "scope",
    "ContentSuggestionsOrchestrator": "course",
}
_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)


def _profile_reach(profile):
    try:
        patch = parse_json5_string(profile.content_patch) if (profile.content_patch or "").strip() else {}
        name = (get_effective_config(profile.base_filepath, patch) or {}).get("orchestrator_class") or ""
    except Exception:  # pylint: disable=broad-exception-caught
        name = ""
    return REACH_BY_ORCHESTRATOR.get(name.rsplit(".", 1)[-1], "block")


def _key(session, reach):
    """Same widening as SessionKey.resolve: block -> course -> scope, scope keyed per course."""
    if reach == "block" and session.location_id is None:
        reach = "course"
    if reach == "course" and session.course_id is None:
        reach = "scope"
    value = {"block": session.location_id, "course": session.course_id, "scope": session.scope_id}[reach]
    if value is None:  # nothing left to key on: no request can resolve this row by default
        return f"single:legacy-{session.id}"
    if reach == "scope" and session.course_id is not None:
        value = f"{value}:{session.course_id}"
    return f"{reach}:{value}"


def backfill_session_keys(apps, schema_editor):
    """Fill session_key from each row's profile, then demote colliding rows to ``single:legacy-<id>``."""
    AIWorkflowSession = apps.get_model("openedx_ai_extensions", "AIWorkflowSession")
    AIWorkflowProfile = apps.get_model("openedx_ai_extensions", "AIWorkflowProfile")
    reach_by_profile = {p.id: _profile_reach(p) for p in AIWorkflowProfile.objects.all()}

    groups = defaultdict(list)
    for session in AIWorkflowSession.objects.all().iterator():
        session.session_key = _key(session, reach_by_profile.get(session.profile_id, "block"))
        groups[(session.user_id, session.profile_id, session.session_key)].append(session)

    to_update = []
    for (_, _, key), sessions in groups.items():
        if len(sessions) > 1:
            if key.startswith("course:"):
                # Oldest wins: the row CourseSessionOrchestrator returned (NULLs sort first in MySQL).
                keeper = min(sessions, key=lambda s: (s.created_at is not None, s.created_at or _MIN_DT, str(s.id)))
            else:
                keeper = max(sessions, key=lambda s: (s.updated_at or _MIN_DT, str(s.id)))
            for session in sessions:
                if session is not keeper:
                    session.session_key = f"single:legacy-{session.id}"
        to_update.extend(sessions)

    AIWorkflowSession.objects.bulk_update(to_update, ["session_key"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('openedx_ai_extensions', '0008_aiworkflowsession_timestamps'),
    ]

    operations = [
        migrations.AddField(
            model_name='aiworkflowsession',
            name='session_key',
            field=models.CharField(max_length=512, null=True),
        ),
        migrations.AlterUniqueTogether(
            name='aiworkflowsession',
            unique_together=set(),
        ),
        migrations.AlterField(
            model_name='aiworkflowsession',
            name='scope',
            field=models.ForeignKey(
                blank=True,
                help_text='AI workflow scope this session was created from (descriptive, not part of identity)',
                null=True,
                on_delete=models.deletion.SET_NULL,
                to='openedx_ai_extensions.aiworkflowscope',
            ),
        ),
        migrations.RunPython(backfill_session_keys, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='aiworkflowsession',
            name='session_key',
            field=models.CharField(
                help_text="'<reach>:<value>' key that, with user and profile, identifies the session (ADR 0013)",
                max_length=512,
            ),
        ),
        migrations.AddConstraint(
            model_name='aiworkflowsession',
            constraint=models.UniqueConstraint(fields=('user', 'profile', 'session_key'), name='unique_session_key'),
        ),
    ]
