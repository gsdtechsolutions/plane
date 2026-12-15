# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from plane.db.models import CustomProperty, CustomPropertyValue, Issue, Project, ProjectMember

pytestmark = [pytest.mark.contract, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def isolate_bg():
    with patch("celery.app.task.Task.apply_async"):
        yield


@pytest.fixture
def setup(workspace, create_user):
    project = Project.objects.create(name="Custom fields", identifier="CF", workspace=workspace)
    ProjectMember.objects.create(project=project, member=create_user, role=20)
    issue = Issue.objects.create(name="Assigned", project=project, workspace=workspace)
    unset_issue = Issue.objects.create(name="Unassigned", project=project, workspace=workspace)
    option_id = f"member:{create_user.id}"
    prop = CustomProperty.objects.create(
        name="Asana Assignee",
        type="select",
        project=project,
        workspace=workspace,
        sort_order=1,
        settings_json={"options": [{"id": option_id, "name": "Owner", "color": "#3f76ff"}]},
    )
    text_prop = CustomProperty.objects.create(
        name="Notes", type="text", project=project, workspace=workspace, sort_order=0
    )
    CustomPropertyValue.objects.create(property=prop, issue=issue, value_option=[option_id, "removed-option"])
    url = f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/custom-property-values/"
    return SimpleNamespace(
        project=project,
        issue=issue,
        unset_issue=unset_issue,
        prop=prop,
        text_prop=text_prop,
        option_id=option_id,
        url=url,
    )


def test_member_reads_select_ids_and_unset_values(api_key_client, setup):
    response = api_key_client.get(setup.url, {"work_item_ids": f"{setup.issue.id},{setup.unset_issue.id}"})

    assert response.status_code == 200
    body = response.json()
    assert [prop["id"] for prop in body["properties"]] == [str(setup.text_prop.id), str(setup.prop.id)]
    assert body["properties"][1]["settings_json"]["options"][0]["id"] == setup.option_id
    assert body["values"] == {
        str(setup.issue.id): {str(setup.text_prop.id): None, str(setup.prop.id): [setup.option_id]},
        str(setup.unset_issue.id): {str(setup.text_prop.id): None, str(setup.prop.id): None},
    }


def test_foreign_unknown_and_deleted_items_are_omitted(api_key_client, setup, workspace):
    other = Project.objects.create(name="Other", identifier="OTH", workspace=workspace)
    foreign = Issue.objects.create(name="Foreign", project=other, workspace=workspace)
    CustomPropertyValue.objects.create(property=setup.prop, issue=foreign, value_option=[setup.option_id])
    Issue.objects.filter(id=setup.unset_issue.id).update(deleted_at=timezone.now())
    ids = f"{setup.issue.id},{foreign.id},{setup.unset_issue.id},{uuid4()}"

    response = api_key_client.get(setup.url, {"work_item_ids": ids})

    assert response.status_code == 200
    assert set(response.json()["values"]) == {str(setup.issue.id)}


def test_inactive_and_deleted_properties_and_values_are_omitted(api_key_client, setup, workspace):
    CustomProperty.objects.create(
        name="Inactive", type="text", project=setup.project, workspace=workspace, is_active=False
    )
    deleted = CustomProperty.objects.create(
        name="Deleted", type="text", project=setup.project, workspace=workspace
    )
    CustomProperty.objects.filter(id=deleted.id).update(deleted_at=timezone.now())
    CustomPropertyValue.objects.filter(issue=setup.issue).update(deleted_at=timezone.now())

    response = api_key_client.get(setup.url, {"work_item_ids": str(setup.issue.id)})

    assert response.status_code == 200
    assert len(response.json()["properties"]) == 2
    assert response.json()["values"] == {
        str(setup.issue.id): {str(setup.text_prop.id): None, str(setup.prop.id): None}
    }


@pytest.mark.parametrize("membership", ["missing", "inactive"])
def test_non_member_cannot_read_values(api_key_client, setup, membership):
    members = ProjectMember.objects.filter(project=setup.project)
    if membership == "missing":
        members.delete()
    else:
        members.update(is_active=False)

    response = api_key_client.get(setup.url, {"work_item_ids": str(setup.issue.id)})

    assert response.status_code in (403, 404)


@pytest.mark.parametrize(
    "ids",
    [None, "", "not-a-uuid", f"{uuid4()},", ",", ",".join(str(uuid4()) for _ in range(101))],
)
def test_invalid_work_item_ids_are_rejected(api_key_client, setup, ids):
    response = api_key_client.get(setup.url, {} if ids is None else {"work_item_ids": ids})

    assert response.status_code == 400
    assert response.json()


def test_accepts_100_ids_and_omits_unknown_items(api_key_client, setup):
    ids = [str(setup.issue.id), *(str(uuid4()) for _ in range(99))]

    response = api_key_client.get(setup.url, {"work_item_ids": ",".join(ids)})

    assert response.status_code == 200
    assert set(response.json()["values"]) == {str(setup.issue.id)}


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete", "head", "options"])
def test_write_methods_are_not_allowed(api_key_client, setup, method):
    response = getattr(api_key_client, method)(setup.url)

    assert response.status_code == 405


def test_bulk_read_has_three_data_queries(api_key_client, setup):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        response = api_key_client.get(
            setup.url, {"work_item_ids": f"{setup.issue.id},{setup.unset_issue.id}"}
        )

    assert response.status_code == 200
    assert len(response.json()["values"]) == 2
    data_tables = (CustomProperty._meta.db_table, Issue._meta.db_table, CustomPropertyValue._meta.db_table)
    data_queries = [
        query["sql"]
        for query in queries
        if any(f'FROM "{table}"' in query["sql"] for table in data_tables)
    ]
    assert len(data_queries) == 3, data_queries


def test_no_properties_returns_empty_item_map(api_key_client, setup):
    CustomProperty.objects.filter(project=setup.project).update(is_active=False)

    response = api_key_client.get(setup.url, {"work_item_ids": str(setup.issue.id)})

    assert response.status_code == 200
    assert response.json() == {"properties": [], "values": {str(setup.issue.id): {}}}


def test_unknown_items_return_properties_without_values(api_key_client, setup):
    response = api_key_client.get(setup.url, {"work_item_ids": str(uuid4())})

    assert response.status_code == 200
    assert [prop["id"] for prop in response.json()["properties"]] == [str(setup.text_prop.id), str(setup.prop.id)]
    assert response.json()["values"] == {}


def test_api_key_is_required(api_client, setup):
    response = api_client.get(setup.url, {"work_item_ids": str(setup.issue.id)})

    assert response.status_code == 401


def test_app_value_get_and_replace_are_unchanged(api_client, setup, workspace, create_user):
    api_client.force_authenticate(user=create_user)
    url = (
        f"/api/workspaces/{workspace.slug}/projects/{setup.project.id}/"
        f"issues/{setup.issue.id}/custom-property-values/"
    )

    response = api_client.get(url)

    assert response.status_code == 200
    body = response.json()
    assert [prop["id"] for prop in body["properties"]] == [str(setup.text_prop.id), str(setup.prop.id)]
    assert body["property_values"] == {str(setup.text_prop.id): None, str(setup.prop.id): [setup.option_id]}

    response = api_client.put(url, {"property_values": {str(setup.text_prop.id): "Updated"}}, format="json")

    assert response.status_code == 200
    assert response.json()["property_values"] == {str(setup.text_prop.id): "Updated", str(setup.prop.id): None}
    assert api_client.get(url).json() == response.json()
