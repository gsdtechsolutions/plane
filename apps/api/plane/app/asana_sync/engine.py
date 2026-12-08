# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Asana <-> Plane bidirectional sync engine.

One `AsanaSyncEngine` instance runs a single pass over one `AsanaProjectSync`.

Core rules
----------
- Identity: `AsanaTaskLink` rows are the only bridge; tasks without links are
  created (pull) or pushed (push direction), never guessed by name. Mirrored
  issues additionally carry external_source="asana" + external_id=<task gid>:
  a pass whose link is missing revives its soft-deleted link or adopts the
  issue by external_id instead of creating a duplicate, and the push side
  refuses to fork a remote task that an issue already mirrors.
- Loop prevention: after either direction writes, both cached timestamps
  (`asana_modified_at`, `plane_synced_at`) are aligned to the written content,
  so the mirror pass sees "nothing changed" and stops.
- Conflicts: if both sides changed since the last pass, the newer
  modification timestamp wins (last-write-wins) and the loser is recorded in
  `AsanaSyncLog` with status "conflict".
- Lazy provisioning: unmapped Asana sections/tags get a Plane state/label
  created on first sight and are registered back into the sync's maps. Unmapped
  Asana assignees get a person-label (named after the Asana user) so they stay
  visible in Plane; member: mappings assign the real Plane member instead.
- Echo suppression: pull-side writes run inside suppress_asana_sync() so the
  push signal receivers (signals.py) never mirror them back to Asana.
"""

# Python imports
import json
import logging
import traceback
from datetime import timedelta
from typing import Optional
from uuid import UUID

# Django imports
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

# Module imports
from plane.app.asana_sync import mapping
from plane.app.asana_sync.client import AsanaAPIError, AsanaAuthError, AsanaClient
from plane.app.asana_sync.signals import suppress_asana_sync
from plane.bgtasks.issue_activities_task import issue_activity
from plane.db.models import (
    AsanaCommentLink,
    AsanaProjectSync,
    AsanaSyncLog,
    AsanaTaskLink,
    CustomProperty,
    CustomPropertyValue,
    Issue,
    IssueActivity,
    IssueAssignee,
    IssueComment,
    IssueLabel,
    Label,
    ProjectMember,
    State,
    User,
)
from plane.utils.exception_logger import log_exception

logger = logging.getLogger(__name__)

PULL_WINDOW_DAYS = 30
LOG_RETENTION_DAYS = 30
# Stamp on every mirrored issue: the engine looks an Asana task up by
# Issue.external_id before creating anything, so creation is idempotent even
# after a link row is lost (prod 2026-09-29/30: soft-deleted links let pulls
# re-create FR items and pushes fork Asana tasks).
EXTERNAL_SOURCE = "asana"
# Auto-provisioned select property mirroring the Asana assignee. One option
# per entry in assignee_map (option id = the raw map value, "member:<uuid>"
# or "label:<label_id>"), so both Plane members and Asana-only people are
# assignable and the choice syncs with Asana in both directions.
ASSIGNEE_PROPERTY_NAME = "Asana Assignee"
ASSIGNEE_PROPERTY_DESCRIPTION = (
    "Mirrors the Asana assignee: pick anyone here to assign them in Asana; "
    "assignments made in Asana show up here."
)
MEMBER_OPTION_COLOR = "#3f76ff"
ASANA_PERSON_OPTION_COLOR = "#F06A6A"


def ensure_assignee_property(sync: AsanaProjectSync) -> Optional[CustomProperty]:
    """Return the sync's assignee mirror property, creating it on first use.

    Reuses an existing same-named property (case-insensitive) before creating.
    Returns None when the property exists but was deactivated by an admin —
    mirroring then stops without touching anything."""
    prop_id = sync.assignee_property_id
    if prop_id:
        prop = CustomProperty.objects.filter(
            project_id=sync.project_id, id=prop_id, deleted_at__isnull=True
        ).first()
        if prop is None:
            # Stale id (property deleted): fall through to reuse/create.
            sync.assignee_property_id = None
        else:
            return prop if prop.is_active else None
    prop = CustomProperty.objects.filter(
        project_id=sync.project_id,
        name__iexact=ASSIGNEE_PROPERTY_NAME,
        deleted_at__isnull=True,
    ).first()
    if prop is None:
        prop = CustomProperty.objects.create(
            project_id=sync.project_id,
            name=ASSIGNEE_PROPERTY_NAME,
            type="select",
            settings_json={"required": False, "description": ASSIGNEE_PROPERTY_DESCRIPTION},
            sort_order=0,
        )
    if str(sync.assignee_property_id or "") != str(prop.id):
        sync.assignee_property_id = prop.id
        sync.save(update_fields=["assignee_property_id", "updated_at"])
    return prop if prop.is_active else None


def assignee_option_name(raw: str) -> str:
    """Display name for a person option ("member:<uuid>" or "label:<id>")."""
    from uuid import UUID

    try:
        tail = UUID(raw.split(":", 1)[1])
    except (IndexError, ValueError, AttributeError):
        return "Asana user"
    if raw.startswith("member:"):
        user = User.objects.filter(id=tail).first()
        if user:
            return (user.display_name or user.email.split("@")[0] or "Plane member")[:255]
        return "Plane member"
    if raw.startswith("label:"):
        label = Label.objects.filter(id=tail, deleted_at__isnull=True).first()
        if label:
            return label.name
    return "Asana user"


def sync_assignee_property_options(sync: AsanaProjectSync, prop: CustomProperty) -> None:
    """Add one option per not-yet-known assignee_map entry.

    Deliberately add-only: existing options are never rewritten, so a name
    edited in the property settings UI survives every sync pass."""
    options = [o for o in (prop.settings_json or {}).get("options") or [] if isinstance(o, dict)]
    known = {o.get("id") for o in options}
    added = []
    for raw in (sync.assignee_map or {}).values():
        raw = str(raw or "")
        if not raw or raw in known:
            continue
        added.append({
            "id": raw,
            "name": assignee_option_name(raw),
            "color": MEMBER_OPTION_COLOR if raw.startswith("member:") else ASANA_PERSON_OPTION_COLOR,
        })
    if not added:
        return
    settings = dict(prop.settings_json or {})
    settings["options"] = options + added
    prop.settings_json = settings
    prop.save(update_fields=["settings_json", "updated_at"])


class AsanaSyncEngine:
    def __init__(self, sync: AsanaProjectSync, client: AsanaClient):
        self.sync = sync
        self.client = client
        self._states_by_id: dict[str, State] = {}
        self._labels_by_id: dict[str, Label] = {}
        self._members: set[str] = set()
        self._section_names: Optional[dict[str, str]] = None
        # Set when any entity of this pass failed; the delta cursor
        # (last_synced_at) must not advance past entities that never made it.
        self._pass_had_errors = False
        # Assignee mirror property cache (one ensure + one options sync per pass).
        self._assignee_property_checked = False
        self._assignee_property_cache: Optional[CustomProperty] = None
        self._assignee_options_synced = False
        self._assignee_options_seen: set[str] = set()

    def _section_name_lookup(self) -> dict[str, str]:
        """gid -> section name, fetched once per pass for provisioning."""
        if self._section_names is None:
            try:
                self._section_names = {
                    s["gid"]: (s.get("name") or "Asana section")
                    for s in self.client.sections(self.sync.asana_project_gid)
                }
            except AsanaAPIError:
                self._section_names = {}
        return self._section_names

    # ------------------------------------------------------------------ helpers

    def _log(
        self,
        direction: str,
        entity_type: str,
        entity_gid: str = "",
        issue_id: Optional[str] = None,
        status: str = "success",
        message: str = "",
        detail: Optional[dict] = None,
    ) -> None:
        try:
            AsanaSyncLog.objects.create(
                project=self.sync.project,
                sync=self.sync,
                direction=direction,
                entity_type=entity_type,
                entity_gid=entity_gid or "",
                issue_id=issue_id,
                status=status,
                message=message[:512],
                detail=detail or {},
            )
        except Exception:
            log_exception(traceback.format_exc())

    def _assignee_property(self) -> Optional[CustomProperty]:
        """The assignee mirror property for this sync (cached per pass)."""
        if not self._assignee_property_checked:
            self._assignee_property_checked = True
            self._assignee_property_cache = ensure_assignee_property(self.sync)
        return self._assignee_property_cache

    def _set_assignee_property(self, issue: Issue, raw: Optional[str]) -> None:
        """Mirror the Asana assignee into the property (pull side).

        ``raw`` is the assignee_map value for the task's assignee, or None to
        clear. Writes run suppressed so the change never echoes back as a push,
        and are skipped when the stored value already matches."""
        prop = self._assignee_property()
        if prop is None:
            return
        if not self._assignee_options_synced or (raw and raw not in self._assignee_options_seen):
            sync_assignee_property_options(self.sync, prop)
            self._assignee_options_synced = True
            if raw:
                self._assignee_options_seen.add(raw)
        row = CustomPropertyValue.objects.filter(
            property=prop, issue=issue, deleted_at__isnull=True
        ).first()
        desired = [raw] if raw else []
        current = list(row.value_option or []) if row else []
        if current == desired:
            return
        with suppress_asana_sync():
            if not desired:
                # Derived, replaceable data: hard delete (same as the values API).
                if row is not None:
                    row.delete(soft=False)
            elif row is None:
                CustomPropertyValue.objects.create(property=prop, issue=issue, value_option=desired)
            else:
                row.value_option = desired
                row.save(update_fields=["value_option", "updated_at"])

    def _assignee_gid_from_property(self, issue: Issue) -> Optional[str]:
        """Asana gid for the person picked in the assignee mirror property.

        Takes precedence over the native assignee field: the property is the
        explicit assign-to-anyone surface. Empty or unmapped values return None
        and the native-assignee logic applies instead."""
        prop = self._assignee_property()
        if prop is None:
            return None
        row = CustomPropertyValue.objects.filter(
            property=prop, issue=issue, deleted_at__isnull=True
        ).first()
        ids = list(row.value_option or []) if row else []
        raw = str(ids[0]) if ids else None
        if not raw:
            return None
        for gid, mapped in (self.sync.assignee_map or {}).items():
            if str(mapped) == raw:
                return gid
        return None

    def push_assignee_change(self, issue: Issue) -> bool:
        """Signal-driven push after an assignee-property edit. Property writes
        do not bump issue.updated_at, so the delta guard must not apply — this
        pushes the full linked payload with property-precedence assignment."""
        link = AsanaTaskLink.objects.filter(
            sync=self.sync, issue=issue, deleted_at__isnull=True
        ).select_related("issue").first()
        if link is None:
            return False
        return self._push_linked_issue(link)

    def _state(self, state_id) -> Optional[State]:
        key = str(state_id)
        if key not in self._states_by_id:
            self._states_by_id[key] = State.objects.filter(
                id=state_id, project_id=self.sync.project_id
            ).first()
        return self._states_by_id.get(key)

    def _label(self, label_id) -> Optional[Label]:
        key = str(label_id)
        if key not in self._labels_by_id:
            self._labels_by_id[key] = Label.objects.filter(
                id=label_id, project_id=self.sync.project_id
            ).first()
        return self._labels_by_id.get(key)

    def _known_member_ids(self) -> set[str]:
        if not self._members:
            self._members = set(
                str(mid)
                for mid in ProjectMember.objects.filter(
                    project_id=self.sync.project_id, is_active=True
                ).values_list("member_id", flat=True)
            )
        return self._members

    def _set_assignees(self, issue: Issue, assignee_ids) -> None:
        """Replace assignees via IssueAssignee through rows — plain
        assignees.set() fails because the through row carries NOT NULL
        project/workspace columns (see github_delivery._assign_issue)."""
        issue.assignees.clear()
        valid = list(dict.fromkeys(str(a) for a in (assignee_ids or []) if str(a) in self._known_member_ids()))
        if valid:
            IssueAssignee.objects.bulk_create(
                IssueAssignee(
                    assignee_id=mid,
                    issue=issue,
                    project_id=issue.project_id,
                    workspace_id=issue.workspace_id,
                )
                for mid in valid
            )

    def _set_labels(self, issue: Issue, label_ids) -> None:
        """Replace labels via IssueLabel through rows (same NOT NULL constraint)."""
        issue.labels.clear()
        valid = list(dict.fromkeys(str(l) for l in (label_ids or []) if self._label(l)))
        if valid:
            IssueLabel.objects.bulk_create(
                IssueLabel(
                    label_id=lid,
                    issue=issue,
                    project_id=issue.project_id,
                    workspace_id=issue.workspace_id,
                )
                for lid in valid
            )

    def _first_completed_state_id(self) -> Optional[str]:
        state = (
            State.objects.filter(
                project_id=self.sync.project_id, group__in=["completed", "cancelled"]
            )
            .order_by("sequence")
            .first()
        )
        return str(state.id) if state else None

    def _ensure_state_for_section(self, section_gid: str, section_name: Optional[str]) -> Optional[str]:
        """Resolve a section to a state id, lazily creating a state for unknown sections.

        A section whose name matches an existing project state (case-insensitive)
        reuses that state — provisioning a second "In progress" next to the
        project's own "In Progress" column is exactly the FR duplicate-column
        bug (prod 2026-09-30). Only genuinely unknown names get a new state."""
        state_map = dict(self.sync.state_map or {})
        entry = state_map.get(section_gid)
        if entry and entry.get("state_id") and self._state(entry["state_id"]):
            return str(entry["state_id"])

        section_label = (section_name or "Asana section").strip()[:255]
        # Reuse before create: exact name first, then case-insensitive.
        state = State.objects.filter(
            project_id=self.sync.project_id, name=section_label, deleted_at__isnull=True
        ).first() or State.objects.filter(
            project_id=self.sync.project_id, name__iexact=section_label, deleted_at__isnull=True
        ).first()
        created = state is None
        if state is None:
            state = State.objects.create(
                project_id=self.sync.project_id,
                name=section_label,
                color="#60646C",
                group="unstarted",
                sequence=25000,
                description=f"Synced from Asana section {section_gid}",
            )
        state_map[section_gid] = {"state_id": str(state.id), "name": state.name}
        self.sync.state_map = state_map
        self.sync.save(update_fields=["state_map", "updated_at"])
        if created:
            self._log("pull", "project", self.sync.asana_project_gid, status="success",
                      message=f"Provisioned state '{state.name}' for Asana section")
        else:
            self._log("pull", "project", self.sync.asana_project_gid, status="success",
                      message=f"Mapped Asana section to existing state '{state.name}'")
        return str(state.id)

    def _ensure_label_for_tag(self, tag_gid: str, tag_name: Optional[str]) -> Optional[str]:
        """Resolve an Asana tag to a label id, lazily creating a label for unknown tags."""
        label_map = dict(self.sync.label_map or {})
        label_id = label_map.get(tag_gid)
        if label_id and self._label(label_id):
            return str(label_id)

        tag_label = (tag_name or f"asana-{tag_gid[:8]}").strip()[:255]
        # Reuse before create (same rule as states): an Asana tag named like an
        # existing label must not spawn a case-variant duplicate.
        label = Label.objects.filter(
            project_id=self.sync.project_id, name=tag_label, deleted_at__isnull=True
        ).first() or Label.objects.filter(
            project_id=self.sync.project_id, name__iexact=tag_label, deleted_at__isnull=True
        ).first()
        created = label is None
        if label is None:
            label = Label.objects.create(
                project_id=self.sync.project_id,
                name=tag_label,
                color="#3f76ff",
                sort_order=65535,
            )
        label_map[tag_gid] = str(label.id)
        self.sync.label_map = label_map
        self.sync.save(update_fields=["label_map", "updated_at"])
        if created:
            self._log("pull", "project", tag_gid, status="success",
                      message=f"Provisioned label '{label.name}' for Asana tag")
        return str(label.id)

    def _resolve_state_for_task(self, task: dict) -> Optional[str]:
        section_gid = mapping.section_gid_of(task)
        state_id: Optional[str] = None
        if section_gid:
            entry = (self.sync.state_map or {}).get(section_gid) or {}
            section_name = entry.get("name") or self._section_name_lookup().get(section_gid)
            state_id = self._ensure_state_for_section(section_gid, section_name)
        if not state_id:
            state_id = str(self.sync.default_state_id) if self.sync.default_state_id else None
        if not state_id:
            default_state = State.objects.filter(
                project_id=self.sync.project_id, default=True
            ).first()
            state_id = str(default_state.id) if default_state else None

        # Completed Asana tasks land in a completed-group state, not just "Done" naming.
        if task.get("completed") and state_id:
            state = self._state(state_id)
            if state and state.group not in ("completed", "cancelled"):
                completed_state_id = self._first_completed_state_id()
                if completed_state_id:
                    state_id = completed_state_id
        return state_id

    def _assignee_gid_to_plane(self, task: dict) -> Optional[str]:
        """Asana assignee -> Plane member id (member: map values only)."""
        assignee = task.get("assignee")
        gid = assignee.get("gid") if isinstance(assignee, dict) else assignee
        if not gid:
            return None
        member_id = mapping.assignee_value_member_id((self.sync.assignee_map or {}).get(gid))
        if member_id and str(member_id) in self._known_member_ids():
            return str(member_id)
        return None

    def _assignee_plane_to_gid(self, issue: Issue) -> Optional[str]:
        member = issue.assignees.first()
        if member is None:
            return None
        for gid, raw in (self.sync.assignee_map or {}).items():
            member_id = mapping.assignee_value_member_id(raw)
            if member_id and str(member_id) == str(member.id):
                return gid
        return None

    def _ensure_person_label(self, assignee_gid: str, assignee_name: Optional[str]) -> Optional[str]:
        """Resolve an unmapped Asana assignee to a person-label id.

        Asana-only users (no Plane member mapping) become project labels named
        after the Asana user so they stay visible and filterable in Plane; the
        mapping is registered back as "label:<id>". An explicit "" value
        suppresses provisioning for that gid entirely.
        """
        raw = (self.sync.assignee_map or {}).get(assignee_gid)
        if raw is not None and str(raw) == "":
            return None  # admin disabled this person
        label_id = mapping.assignee_value_label_id(raw)
        if label_id and self._label(label_id):
            return str(label_id)
        if mapping.assignee_value_member_id(raw):
            return None  # mapped to a real member; no label wanted

        label, created = Label.objects.get_or_create(
            project_id=self.sync.project_id,
            name=(assignee_name or f"Asana user {assignee_gid[:8]}").strip()[:255],
            defaults={"color": "#F06A6A", "sort_order": 65535},
        )
        assignee_map = dict(self.sync.assignee_map or {})
        assignee_map[assignee_gid] = f"{mapping.ASSIGNEE_LABEL_PREFIX}{label.id}"
        self.sync.assignee_map = assignee_map
        self.sync.save(update_fields=["assignee_map", "updated_at"])
        if created:
            self._log("pull", "project", assignee_gid, status="success",
                      message=f"Provisioned person label '{label.name}' for Asana assignee")
        return str(label.id)

    # ------------------------------------------------------------------ pull

    def reconcile_states(self) -> int:
        """Repair state drift from Asana section moves.

        Moving a task between sections does not reliably bump its modified_at,
        so delta pulls (cursor = modified_since) never see the change and the
        issue keeps its old state. This sweep re-lists the whole project and
        aligns every linked issue's state with its task's current section.
        In bidirectional mode, a pending Plane edit must be pushed first.
        Failed pushes and edits made during a pass are never remote drift.
        """
        if not self.sync.connection.is_active or not self.sync.is_active:
            return 0
        if self.sync.direction == "push":
            return 0
        fixed = 0
        try:
            tasks = self.client.tasks(self.sync.asana_project_gid)
        except AsanaAPIError as exc:
            self._log("pull", "project", self.sync.asana_project_gid, status="error",
                      message=f"Reconcile listing failed: {exc}")
            return 0
        for task in tasks:
            # A listing may lag a successful section move from this same pass.
            if task.get("gid") in getattr(self, "_pushed_task_gids", set()):
                continue
            link = AsanaTaskLink.objects.filter(
                sync=self.sync, asana_task_gid=task.get("gid"), deleted_at__isnull=True
            ).select_related("issue").first()
            if link is None or link.issue is None or link.issue.deleted_at is not None:
                continue
            section_gid = mapping.section_gid_of(task)
            if not section_gid:
                continue
            entry = (self.sync.state_map or {}).get(section_gid) or {}
            want_state_id = entry.get("state_id")
            if not want_state_id or str(link.issue.state_id) == str(want_state_id):
                continue
            state = self._state(want_state_id)
            if state is None:
                continue
            with suppress_asana_sync(), transaction.atomic():
                # Re-read and lock: a human can edit while the Asana listing is in flight.
                issue = Issue.objects.select_for_update(of=("self",)).select_related("state").get(id=link.issue_id)
                link.refresh_from_db()
                if issue.deleted_at is not None or str(issue.state_id) == str(want_state_id):
                    continue
                if self.sync.direction == "bidirectional" and (
                    link.plane_synced_at is None or issue.updated_at > link.plane_synced_at
                ):
                    self._log("pull", "state", task.get("gid"), str(issue.id), status="conflict",
                              message="Pending Plane edit preserved; awaiting successful push")
                    continue
                old_state = issue.state
                issue.state = state
                issue.save(update_fields=["state", "updated_at"])
                link.asana_modified_at = mapping.asana_datetime(task.get("modified_at")) or link.asana_modified_at
                link.plane_synced_at = issue.updated_at
                link.save(update_fields=["asana_modified_at", "plane_synced_at", "updated_at"])
                # Explicit source; no human is falsely credited and no push echo is queued.
                IssueActivity.objects.create(
                    project=self.sync.project, issue=issue, actor=None, verb="updated", field="state",
                    old_value=old_state.name if old_state else None, new_value=state.name,
                    old_identifier=old_state.id if old_state else None, new_identifier=state.id,
                    comment="Asana sync updated the state to", epoch=timezone.now().timestamp(),
                )
                fixed += 1
            self._log("pull", "state", task.get("gid"), str(issue.id), status="success",
                      message=f"Reconciled state drift: aligned with section '{entry.get('name') or section_gid}'")
        return fixed

    def pull_full(self) -> int:
        """Full/delta pass: tasks changed since last_synced_at (first run: everything)."""
        if not self.sync.connection.is_active or not self.sync.is_active:
            return 0
        since = None
        if self.sync.initial_sync_done and self.sync.last_synced_at:
            since = (self.sync.last_synced_at - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        try:
            remote_tasks = self.client.tasks(self.sync.asana_project_gid, modified_since=since)
        except AsanaAuthError:
            self._log("pull", "project", self.sync.asana_project_gid, status="error",
                      message="Asana rejected credentials — reconnect required")
            return 0
        except AsanaAPIError as exc:
            self._log("pull", "project", self.sync.asana_project_gid, status="error",
                      message=f"Failed to list Asana tasks: {exc}")
            return 0

        parents = [t for t in remote_tasks if not t.get("parent")]
        subtasks = [t for t in remote_tasks if t.get("parent")]
        processed = 0
        for task in parents:
            if self._pull_task(task):
                processed += 1
        if self.sync.sync_subtasks:
            for task in subtasks:
                if self._pull_task(task):
                    processed += 1

        self.sync.initial_sync_done = True
        # A pass that lost entities keeps the delta window open so the next
        # pass re-fetches them; a clean pass closes it.
        if not self._pass_had_errors:
            self.sync.last_synced_at = timezone.now()
        self.sync.save(update_fields=["initial_sync_done", "last_synced_at", "updated_at"])
        return processed

    def pull_task_by_gid(self, task_gid: str) -> bool:
        """Webhook-triggered single-task pull."""
        if not self.sync.connection.is_active or not self.sync.is_active:
            return False
        try:
            task = self.client.task(task_gid)
        except AsanaAPIError as exc:
            self._log("pull", "task", task_gid, status="error", message=f"Fetch failed: {exc}")
            return False
        # Webhook fires for tasks that merely touched the project; if it moved out, ignore.
        if not self._task_in_project(task):
            return False
        return self._pull_task(task)

    def _task_in_project(self, task: dict) -> bool:
        for membership in task.get("memberships") or []:
            project = membership.get("project")
            gid = project.get("gid") if isinstance(project, dict) else project
            if gid == self.sync.asana_project_gid:
                return True
        return False

    def _revive_soft_link(self, task_gid: str) -> Optional[AsanaTaskLink]:
        """Un-soft-delete this sync's oldest link for the task gid (issue must
        be alive). Identity repair after a link was retired: without it the
        next pass would create a duplicate issue for a task Plane already
        mirrors (prod 2026-09-29, FR-23..26). Callers on the pull side only
        reach this for gids the Asana API just listed, so the task exists."""
        link = (
            AsanaTaskLink.all_objects.filter(
                sync=self.sync,
                asana_task_gid=task_gid,
                deleted_at__isnull=False,
                issue__deleted_at__isnull=True,
            )
            .select_related("issue")
            .order_by("created_at")
            .first()
        )
        if link is None:
            return None
        try:
            link.deleted_at = None
            link.save(update_fields=["deleted_at", "updated_at"])
        except IntegrityError:
            # Another issue already holds the active (sync, task_gid) link —
            # never fight the constraint; the pull must not duplicate either.
            log_exception(f"asana revive blocked, active link exists for {task_gid}")
            self._log(
                "pull", "task", task_gid, str(link.issue_id), status="skipped",
                message="Revive blocked: another issue already mirrors this task",
            )
            return None
        self._log(
            "pull", "task", task_gid, str(link.issue_id),
            message="Recovered soft-deleted link; existing issue reused (no duplicate created)",
        )
        return link

    def _adopt_issue_by_external_id(self, task_gid: str) -> Optional[AsanaTaskLink]:
        """Adopt an issue already stamped external_id=<gid> (backfilled
        mappings) instead of creating a second item for the same Asana task."""
        issue = (
            Issue.objects.filter(
                project_id=self.sync.project_id,
                external_source=EXTERNAL_SOURCE,
                external_id=task_gid,
                deleted_at__isnull=True,
            )
            .order_by("created_at")
            .first()
        )
        if issue is None:
            return None
        link = AsanaTaskLink.objects.create(
            project=self.sync.project,
            sync=self.sync,
            issue=issue,
            asana_task_gid=task_gid,
        )
        self._log(
            "pull", "task", task_gid, str(issue.id),
            message="Adopted issue via external_id; link rebuilt (no duplicate created)",
        )
        return link

    def _revive_link_if_remote_alive(self, task_gid: str) -> Optional[AsanaTaskLink]:
        """Push-side twin of _revive_soft_link: confirm the remote task still
        exists before restoring identity, so a genuinely deleted task keeps its
        legitimate re-push path."""
        try:
            self.client.task(task_gid)
        except AsanaAPIError:
            return None
        return self._revive_soft_link(task_gid)

    def _pull_task(self, task: dict) -> bool:
        task_gid = task.get("gid")
        if not task_gid:
            return False
        # Per-task lock: a webhook pull and a full pass (or two overlapping
        # passes) must not both create the issue for the same task gid.
        from plane.settings.redis import redis_instance

        task_lock = f"asana_task_lock:{self.sync.id}:{task_gid}"
        if not redis_instance().set(task_lock, "1", nx=True, ex=120):
            return False
        try:
            return self._pull_task_locked(task, task_gid)
        finally:
            try:
                redis_instance().delete(task_lock)
            except Exception:
                pass

    def _pull_task_locked(self, task: dict, task_gid: str) -> bool:
        try:
            link = AsanaTaskLink.objects.filter(
                sync=self.sync, asana_task_gid=task_gid, deleted_at__isnull=True
            ).first()
            if link is None:
                # A retired/lost link must not let this pass duplicate the
                # item: revive this sync's soft-deleted link, else adopt an
                # issue already stamped external_id=<gid>.
                link = self._revive_soft_link(task_gid) or self._adopt_issue_by_external_id(task_gid)

            remote_modified = mapping.asana_datetime(task.get("modified_at"))
            if link and remote_modified and link.asana_modified_at and remote_modified <= link.asana_modified_at:
                local_changed = link.issue_id and link.plane_synced_at and link.issue.updated_at and link.issue.updated_at > link.plane_synced_at
                if not local_changed or self.sync.direction == "pull":
                    return False

            # Concurrently-changed local issue wins if it is newer (LWW).
            if link and self.sync.direction != "push":
                issue = link.issue
                if (
                    issue
                    and link.plane_synced_at
                    and issue.updated_at
                    and issue.updated_at > link.plane_synced_at
                    and (not remote_modified or not link.asana_modified_at or issue.updated_at >= link.asana_modified_at)
                ):
                    self._log("pull", "task", task_gid, str(link.issue_id), status="conflict",
                              message="Local issue is newer; remote change superseded (LWW)")
                    self._push_linked_issue(link, task)
                    return True

            if self.sync.direction == "push":
                if link:
                    self._push_linked_issue(link, task)
                return False

            parent_gid = None
            parent_task = task.get("parent") if isinstance(task.get("parent"), dict) else None
            if parent_task:
                parent_gid = parent_task.get("gid")
            parent_issue_id = None
            if parent_gid:
                parent_link = AsanaTaskLink.objects.filter(
                    sync=self.sync, asana_task_gid=parent_gid, deleted_at__isnull=True
                ).first()
                parent_issue_id = str(parent_link.issue_id) if parent_link else None

            fields = mapping.build_issue_fields_from_task(
                task,
                state_id=self._resolve_state_for_task(task),
                assignee_map=self.sync.assignee_map or {},
                label_map=self.sync.label_map or {},
                known_tag_ids=set(),
                parent_issue_id=parent_issue_id,
            )
            fields.pop("label_ids", None)
            tag_label_ids: list[str] = []
            for tag in task.get("tags") or []:
                tag_gid = tag.get("gid") if isinstance(tag, dict) else tag
                tag_name = tag.get("name") if isinstance(tag, dict) else None
                if tag_gid:
                    label_id = self._ensure_label_for_tag(tag_gid, tag_name)
                    if label_id:
                        tag_label_ids.append(label_id)

            # Person label for the Asana assignee (Asana-only users without a
            # member mapping stay visible as labels).
            person_label_id: Optional[str] = None
            assignee = task.get("assignee")
            assignee_gid = assignee.get("gid") if isinstance(assignee, dict) else assignee
            if assignee_gid and not self._assignee_gid_to_plane(task):
                person_label_id = self._ensure_person_label(
                    str(assignee_gid),
                    assignee.get("name") if isinstance(assignee, dict) else None,
                )
            # Assignee mirror property value: the assignee_map entry for the
            # task's assignee (member:<uuid> / label:<id>), or None when the
            # task is unassigned or the person is disabled ("").
            assignee_raw = (self.sync.assignee_map or {}).get(str(assignee_gid)) if assignee_gid else None
            assignee_raw = str(assignee_raw) if assignee_raw else None
            desired = list(tag_label_ids)
            if person_label_id:
                desired.append(person_label_id)

            if link is None:
                if desired:
                    fields["label_ids"] = desired
            else:
                # Sync-managed labels (tag mappings + person labels) are
                # recomputed from Asana on every pull; labels outside the
                # sync's maps are never touched.
                managed = {str(v) for v in (self.sync.label_map or {}).values()}
                for raw in (self.sync.assignee_map or {}).values():
                    pid = mapping.assignee_value_label_id(raw)
                    if pid:
                        managed.add(str(pid))
                current_ids = [str(l) for l in link.issue.labels.values_list("id", flat=True)]
                kept = [x for x in current_ids if x not in managed]
                seen: set[str] = set()
                final = [x for x in kept + desired if not (x in seen or seen.add(x))]
                if final != current_ids:
                    fields["label_ids"] = final

            if link is None:
                # Fresh create: stamp identity so future passes (and the
                # backfill/adopt path) can always find this item by gid.
                fields["external_source"] = EXTERNAL_SOURCE
                fields["external_id"] = task_gid
                try:
                    with transaction.atomic():
                        issue = self._create_issue(fields, actor_id=self.sync.project.created_by_id)
                        link = AsanaTaskLink.objects.create(
                            project=self.sync.project,
                            sync=self.sync,
                            issue=issue,
                            asana_task_gid=task_gid,
                            asana_modified_at=remote_modified,
                            asana_name_hash=mapping.content_hash(task.get("name") or ""),
                        )
                except IntegrityError:
                    # Lost a create race (lock expired mid-pass): the unique
                    # (sync, task_gid) constraint handed identity to the
                    # concurrent winner — roll ours back and adopt its link.
                    link = AsanaTaskLink.objects.filter(
                        sync=self.sync, asana_task_gid=task_gid, deleted_at__isnull=True
                    ).first()
                    if link is None:
                        raise
                    issue = link.issue
                    self._log(
                        "pull", "task", task_gid, str(issue.id),
                        message="Concurrent pass already created the issue; adopted its link",
                    )
                else:
                    self._log("pull", "task", task_gid, str(issue.id), message="Created issue from Asana task")
            else:
                # Repair-stamp only when identity is missing or wrong; a
                # needless re-save would bump updated_at and trip the LWW
                # loop guard.
                if link.issue.external_source != EXTERNAL_SOURCE or link.issue.external_id != task_gid:
                    fields["external_source"] = EXTERNAL_SOURCE
                    fields["external_id"] = task_gid
                issue = self._update_issue(link.issue, fields, actor_id=self.sync.project.created_by_id)
                link.asana_modified_at = remote_modified
                link.asana_name_hash = mapping.content_hash(task.get("name") or "")
                self._log("pull", "task", task_gid, str(issue.id), message="Updated issue from Asana task")

            # Align loop-guard timestamps after the local write.
            issue.refresh_from_db(fields=["updated_at"])
            link.plane_synced_at = issue.updated_at
            link.save(update_fields=["asana_modified_at", "plane_synced_at", "asana_name_hash", "updated_at"])

            # Assignee mirror (pull): Asana's assignee lands in the property.
            self._set_assignee_property(issue, assignee_raw)

            self._pull_comments(link, task_gid)
            return True
        except AsanaAuthError:
            self._pass_had_errors = True
            self._log("pull", "task", task_gid, status="error", message="Asana rejected credentials")
            return False
        except Exception as exc:
            self._pass_had_errors = True
            log_exception(traceback.format_exc())
            self._log("pull", "task", task_gid, status="error", message=f"Pull failed: {exc}")
            return False

    # ------------------------------------------------------------------ push

    def push_full(self) -> int:
        """Push Plane issues (created/changed since last pass) that have no/changed link."""
        if not self.sync.connection.is_active or not self.sync.is_active:
            return 0
        if self.sync.direction == "pull":
            return 0

        queryset = Issue.objects.filter(
            project_id=self.sync.project_id, archived_at__isnull=True, is_draft=False
        ).select_related("state").prefetch_related("assignees", "labels")
        # The global pull cursor can advance even when an outbound write fails.
        # Use each link's aligned watermark so pending edits are retried on every pass.
        aligned_links = AsanaTaskLink.objects.filter(
            sync=self.sync, issue_id=OuterRef("pk"), deleted_at__isnull=True,
            plane_synced_at__gte=OuterRef("updated_at"),
        )
        queryset = queryset.annotate(asana_aligned=Exists(aligned_links)).filter(asana_aligned=False)

        pushed = 0
        for issue in queryset.order_by("created_at")[:500]:
            try:
                if self.push_issue(issue):
                    pushed += 1
            except AsanaAuthError:
                self._pass_had_errors = True
                self._log("push", "task", issue_id=str(issue.id), status="error",
                          message="Asana rejected credentials")
                break
            except Exception as exc:
                self._pass_had_errors = True
                log_exception(traceback.format_exc())
                self._log("push", "task", issue_id=str(issue.id), status="error", message=f"Push failed: {exc}")

        self.sync.initial_sync_done = True
        if not self._pass_had_errors:
            self.sync.last_synced_at = timezone.now()
        self.sync.save(update_fields=["initial_sync_done", "last_synced_at", "updated_at"])
        return pushed

    def push_issue(self, issue: Issue) -> bool:
        if issue.is_draft or issue.archived_at:
            return False
        link = AsanaTaskLink.objects.filter(
            sync=self.sync, issue=issue, deleted_at__isnull=True
        ).select_related("issue").first()
        if link:
            # Delta guard: skip when nothing changed since the last aligned push.
            if link.plane_synced_at and issue.updated_at and issue.updated_at <= link.plane_synced_at:
                return False
            return self._push_linked_issue(link)
        if self.sync.direction == "pull":
            return False

        # Asana-origin or previously-linked issue without an active link:
        # identity recovery is the pull side's job. Creating a fresh task here
        # forks the remote project (prod 2026-09-30: three link-less issues
        # were pushed as new Asana tasks at 18:33). Restore the link only when
        # the remote task is confirmed alive; if it is really gone, fall
        # through to a legitimate re-push.
        history_gid = issue.external_id if (
            str(issue.external_source or "") == EXTERNAL_SOURCE and issue.external_id
        ) else None
        if history_gid is None:
            prior = (
                AsanaTaskLink.all_objects.filter(
                    sync=self.sync, issue=issue, deleted_at__isnull=False
                )
                .order_by("created_at")
                .first()
            )
            history_gid = prior.asana_task_gid if prior else None
        if history_gid:
            revived = self._revive_link_if_remote_alive(history_gid)
            if revived is not None:
                if str(revived.issue_id) == str(issue.id):
                    return self._push_linked_issue(revived)
                self._log(
                    "push", "task", history_gid, str(issue.id), status="skipped",
                    message="Another issue already mirrors this Asana task; refusing to fork it",
                )
                return False
        return self._push_new_issue(issue)

    def _place_task(self, task_gid: str, issue: Issue) -> bool:
        """Add the task to the synced project, in the section mapped to the
        issue's state when one exists. Placement failures are non-fatal: the
        task itself is already created/updated, and a stale section must never
        destroy the link (prod incident 2026-09-29: section 404 was handled as
        'task gone' and every mapped-state push deleted its link)."""
        section_gid = self._section_for_state(issue)
        try:
            if section_gid:
                self.client.move_task_to_section(task_gid, self.sync.asana_project_gid, section_gid)
            else:
                self.client.add_task_to_project(task_gid, self.sync.asana_project_gid)
        except AsanaAPIError as exc:
            self._pass_had_errors = True
            self._log("push", "task", task_gid, str(issue.id), status="skipped",
                      message=f"Project/section placement failed (task saved): {exc}")
            return False
        return True

    def _push_new_issue(self, issue: Issue) -> bool:
        pushed_at = issue.updated_at
        payload = self._task_payload(issue)
        try:
            task = self._send_task(
                lambda p: self.client.create_task(self.sync.connection.asana_workspace_gid, p), payload, issue
            )
        except AsanaAPIError as exc:
            self._log("push", "task", str(issue.id), str(issue.id), status="error", message=f"Asana create failed: {exc}")
            return False
        placed = self._place_task(task["gid"], issue)

        link = AsanaTaskLink.objects.create(
            project=self.sync.project,
            sync=self.sync,
            issue=issue,
            asana_task_gid=task["gid"],
            asana_modified_at=mapping.asana_datetime(task.get("modified_at")),
        )
        # Identity stamp (queryset update: no signals, no updated_at bump —
        # the LWW guard must only react to content changes).
        Issue.objects.filter(id=issue.id).update(
            external_source=EXTERNAL_SOURCE, external_id=task["gid"]
        )
        if not placed:
            return False  # Keep the identity link; retry placement without duplicating the task.
        link.plane_synced_at = pushed_at
        link.save(update_fields=["plane_synced_at", "updated_at"])
        self._pushed_task_gids = getattr(self, "_pushed_task_gids", set()) | {task["gid"]}
        self._log("push", "task", task["gid"], str(issue.id), message="Created Asana task from issue")
        self._push_comments(link)
        return True

    def _push_linked_issue(self, link: AsanaTaskLink, remote_task: Optional[dict] = None) -> bool:
        issue = link.issue
        if issue is None or issue.deleted_at is not None:
            return False
        pushed_at = issue.updated_at
        payload = self._task_payload(issue)
        try:
            task = self._send_task(lambda p: self.client.update_task(link.asana_task_gid, p), payload, issue)
        except AsanaAPIError as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code == 404:
                # Retire the link only once a direct fetch confirms the task is
                # really gone — a 404 from a broken route or a blip must never
                # orphan a mapped issue (prod 2026-09-29: unconfirmed 404s let
                # four pull passes re-create the same FR items).
                try:
                    self.client.task(link.asana_task_gid)
                except AsanaAPIError:
                    link.delete()
                    self._log(
                        "push", "task", link.asana_task_gid, str(issue.id), status="skipped",
                        message="Asana task gone (confirmed by fetch); link removed (re-creates on next pass)",
                    )
                    return False
                self._log(
                    "push", "task", link.asana_task_gid, str(issue.id), status="skipped",
                    message="Update 404 not confirmed by task fetch; link kept",
                )
                return False
            self._pass_had_errors = True
            self._log("push", "task", link.asana_task_gid, str(issue.id), status="error",
                      message=f"Asana update failed: {exc}")
            return False
        if not self._place_task(link.asana_task_gid, issue):
            return False

        link.asana_modified_at = mapping.asana_datetime(task.get("modified_at"))
        link.plane_synced_at = pushed_at
        self._pushed_task_gids = getattr(self, "_pushed_task_gids", set()) | {link.asana_task_gid}
        link.save(update_fields=["asana_modified_at", "plane_synced_at", "updated_at"])
        self._log("push", "task", link.asana_task_gid, str(issue.id), message="Updated Asana task from issue")
        self._push_comments(link)
        return True

    def _task_payload(self, issue: Issue) -> dict:
        description = issue.description_html or "<p></p>"
        completed = False
        if issue.state and issue.state.group in ("completed", "cancelled"):
            completed = True
        elif issue.completed_at:
            completed = True
        tag_gids: list[str] = []
        for label_id in issue.labels.values_list("id", flat=True):
            for gid, mapped in (self.sync.label_map or {}).items():
                if str(mapped) == str(label_id):
                    tag_gids.append(gid)
                    break
        # Property first: an explicit pick in the assignee mirror property
        # (Plane member or Asana-only person) wins over the native field.
        assignee_gid = self._assignee_gid_from_property(issue)
        if assignee_gid is None:
            assignee_gid = self._assignee_plane_to_gid(issue)
        if assignee_gid is None:
            # Person-label fallback: an issue carrying the person label of an
            # Asana-only user pushes the assignment back to Asana.
            issue_label_ids = {str(l) for l in issue.labels.values_list("id", flat=True)}
            for gid, raw in (self.sync.assignee_map or {}).items():
                pid = mapping.assignee_value_label_id(raw)
                if pid and str(pid) in issue_label_ids:
                    assignee_gid = gid
                    break
        return mapping.build_task_payload_from_issue(
            issue,
            description_html=description,
            completed=completed,
            assignee_gid=assignee_gid,
            tag_gids=tag_gids,
        )

    def _send_task(self, send, payload: dict, issue: Issue) -> dict:
        """create/update a task payload; on Asana's xml_parsing_error for
        html_notes (the html-notes write feature is gated per deployment), retry
        once with plain `notes` text so description sync still works."""
        try:
            return send(payload)
        except AsanaAPIError as exc:
            if "html_notes" not in payload or "xml_parsing_error" not in str(exc):
                raise
            fallback = {k: v for k, v in payload.items() if k != "html_notes"}
            text = mapping.comment_text_for_asana(issue.description_html or "")
            if text:
                fallback["notes"] = text
            return send(fallback)

    def _section_for_state(self, issue: Issue) -> Optional[str]:
        state_id = str(issue.state_id) if issue.state_id else None
        if not state_id:
            return None
        for section_gid, entry in (self.sync.state_map or {}).items():
            if str(entry.get("state_id")) == state_id:
                return section_gid
        return None

    # ------------------------------------------------------------------ comments

    def _pull_comments(self, link: AsanaTaskLink, task_gid: str) -> None:
        if self.sync.comment_sync_direction not in (
            AsanaProjectSync.CommentSyncDirection.BOTH,
            AsanaProjectSync.CommentSyncDirection.ASANA_TO_PLANE,
        ):
            return
        try:
            stories = self.client.stories(task_gid)
        except AsanaAPIError as exc:
            self._log("pull", "comment", task_gid, str(link.issue_id), status="error",
                      message=f"Story fetch failed: {exc}")
            return
        for story in stories:
            if story.get("resource_subtype") != "comment_added":
                continue
            story_gid = story.get("gid")
            if not story_gid:
                continue
            exists = AsanaCommentLink.objects.filter(
                task_link=link, asana_story_gid=story_gid, deleted_at__isnull=True
            ).exists()
            if exists:
                continue
            comment_html = mapping.asana_story_to_comment_html(story.get("html_text") or story.get("text") or "")
            # Suppressed: mirrored writes must not re-trigger the push signals.
            with suppress_asana_sync(), transaction.atomic():
                comment = IssueComment.objects.create(
                    project=self.sync.project,
                    issue=link.issue,
                    actor=None,
                    comment_html=comment_html,
                    access="EXTERNAL",
                    external_source=f"asana:{self.sync.id}",
                    external_id=story_gid,
                )
                AsanaCommentLink.objects.create(
                    project=self.sync.project,
                    task_link=link,
                    issue_comment=comment,
                    asana_story_gid=story_gid,
                    direction="pull",
                )
            self._log("pull", "comment", story_gid, str(link.issue_id), message="Pulled Asana comment")

    def _push_comments(self, link: AsanaTaskLink) -> None:
        if self.sync.comment_sync_direction != AsanaProjectSync.CommentSyncDirection.BOTH:
            return
        comments = (
            IssueComment.objects.filter(issue=link.issue, deleted_at__isnull=True)
            .exclude(external_source__startswith="asana:")
            .order_by("created_at")
        )
        linked_comment_ids = set(
            AsanaCommentLink.objects.filter(task_link=link, issue_comment__isnull=False, deleted_at__isnull=True)
            .values_list("issue_comment_id", flat=True)
        )
        for comment in comments:
            if comment.id in linked_comment_ids:
                continue
            text = mapping.comment_text_for_asana(comment.comment_html)
            if not text:
                continue
            try:
                story = self.client.create_story(link.asana_task_gid, text)
            except AsanaAPIError as exc:
                self._log("push", "comment", str(comment.id), str(link.issue_id), status="error",
                          message=f"Asana story create failed: {exc}")
                continue
            AsanaCommentLink.objects.create(
                project=self.sync.project,
                task_link=link,
                issue_comment=comment,
                asana_story_gid=story.get("gid", ""),
                direction="push",
            )
            self._log("push", "comment", story.get("gid", ""), str(link.issue_id), message="Pushed comment to Asana")

    # ------------------------------------------------------------------ issue write helpers

    def _issue_activity(self, activity_type: str, current_instance: dict, actor_id: Optional[str], issue: Issue) -> None:
        """Mirror the bgtasks/issue_automation_task idiom; needs a real actor to attribute."""
        if not actor_id:
            return
        issue_activity.delay(
            type=activity_type,
            requested_data=json.dumps({"automation": True, "source": "asana_sync"}),
            actor_id=str(actor_id),
            issue_id=str(issue.id),
            project_id=str(self.sync.project_id),
            current_instance=json.dumps(current_instance),
            subscriber=False,
            epoch=int(timezone.now().timestamp()),
            notification=True,
        )

    def _create_issue(self, fields: dict, actor_id: Optional[str]) -> Issue:
        # Suppressed: mirrored writes must not re-trigger the push signals.
        with suppress_asana_sync(), transaction.atomic():
            issue = Issue.objects.create(
                project=self.sync.project,
                **{k: v for k, v in fields.items() if k not in ("assignee_ids", "label_ids")},
            )
            if fields.get("assignee_ids"):
                self._set_assignees(issue, fields["assignee_ids"])
            if fields.get("label_ids"):
                self._set_labels(issue, fields["label_ids"])
            self._issue_activity("issue.activity.created", {}, actor_id, issue)
        return issue

    def _update_issue(self, issue: Issue, fields: dict, actor_id: Optional[str]) -> Issue:
        current = {
            "name": issue.name,
            "description_html": issue.description_html,
            "state_id": str(issue.state_id) if issue.state_id else None,
            "target_date": str(issue.target_date) if issue.target_date else None,
            "start_date": str(issue.start_date) if issue.start_date else None,
        }
        # Suppressed: mirrored writes must not re-trigger the push signals.
        with suppress_asana_sync(), transaction.atomic():
            updatable = {
                k: v for k, v in fields.items()
                if k not in ("assignee_ids", "label_ids", "parent_id", "completed_at")
            }
            for key, value in updatable.items():
                setattr(issue, key, value)
            issue.save(update_fields=list(updatable.keys()) + ["updated_at"])
            if "assignee_ids" in fields:
                self._set_assignees(issue, fields["assignee_ids"])
            if "label_ids" in fields:
                self._set_labels(issue, fields["label_ids"])
            self._issue_activity("issue.activity.updated", current, actor_id, issue)
        return issue


def run_sync_pass(sync_id: UUID) -> dict:
    """Entry point used by celery tasks and the manual 'Run now' API."""
    sync = AsanaProjectSync.objects.select_related("connection", "project").filter(id=sync_id).first()
    if sync is None:
        return {"pulled": 0, "pushed": 0, "error": "sync not found"}
    if not sync.is_active or not sync.connection.is_active:
        return {"pulled": 0, "pushed": 0, "error": "sync inactive"}

    from plane.app.asana_sync.crypto import AsanaCryptoError, decrypt_token

    try:
        client = AsanaClient(decrypt_token(sync.connection.pat_encrypted))
    except AsanaCryptoError as exc:
        AsanaSyncLog.objects.create(
            project=sync.project, sync=sync, direction="pull", entity_type="project",
            entity_gid=sync.asana_project_gid, status="error", message=str(exc),
        )
        return {"pulled": 0, "pushed": 0, "error": str(exc)}

    engine = AsanaSyncEngine(sync, client)
    pulled = pushed = reconciled = 0
    try:
        if sync.direction in ("pull", "bidirectional"):
            pulled = engine.pull_full()
        if sync.direction in ("push", "bidirectional"):
            pushed = engine.push_full()
        if sync.direction in ("pull", "bidirectional"):
            # Section-only moves in Asana do not reliably bump the task's
            # modified_at, so the delta cursor never sees them; repair drift.
            reconciled = engine.reconcile_states()
    except AsanaAuthError:
        AsanaSyncLog.objects.create(
            project=sync.project, sync=sync, direction="pull", entity_type="project",
            entity_gid=sync.asana_project_gid, status="error",
            message="Asana rejected credentials — reconnect required",
        )
        return {"pulled": pulled, "pushed": pushed, "error": "auth"}
    except Exception as exc:
        log_exception(traceback.format_exc())
        return {"pulled": pulled, "pushed": pushed, "error": str(exc)}
    return {"pulled": pulled, "pushed": pushed, "reconciled": reconciled, "error": None}
