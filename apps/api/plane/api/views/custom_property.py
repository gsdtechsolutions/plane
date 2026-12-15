# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from uuid import UUID

from rest_framework import status
from rest_framework.response import Response

from plane.api.views.base import BaseAPIView
from plane.app.customproperties.api import active_properties
from plane.app.customproperties.serializers import CustomPropertySerializer, read_value
from plane.app.permissions import ProjectEntityPermission
from plane.db.models import CustomPropertyValue, Issue


class CustomPropertyValuesAPIEndpoint(BaseAPIView):
    permission_classes = [ProjectEntityPermission]

    def get(self, request, slug, project_id):
        raw_ids = request.query_params.get("work_item_ids", "").split(",")
        if len(raw_ids) > 100:
            return Response(
                {"error": "Provide between 1 and 100 work item UUIDs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            work_item_ids = [UUID(item_id) for item_id in raw_ids]
        except ValueError:
            return Response(
                {"error": "work_item_ids must be comma-separated UUIDs."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        properties = active_properties(slug, project_id)
        issue_ids = list(
            Issue.objects.filter(
                id__in=work_item_ids,
                project_id=project_id,
                workspace__slug=slug,
                deleted_at__isnull=True,
            ).values_list("id", flat=True)
        )
        rows = {
            (row.issue_id, row.property_id): row
            for row in CustomPropertyValue.objects.filter(
                issue_id__in=issue_ids,
                property__in=[prop.id for prop in properties],
                deleted_at__isnull=True,
            )
        }
        return Response(
            {
                "properties": CustomPropertySerializer(properties, many=True).data,
                "values": {
                    str(issue_id): {
                        str(prop.id): read_value(prop, rows.get((issue_id, prop.id)))
                        for prop in properties
                    }
                    for issue_id in issue_ids
                },
            },
            status=status.HTTP_200_OK,
        )
