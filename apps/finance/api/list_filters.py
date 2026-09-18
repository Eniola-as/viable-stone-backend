"""Validated query-parameter filters for finance-app list endpoints.

Same rationale as ``apps.sales.api.list_filters``: DRF's built-in filter
backends silently drop any query param they do not own, so an unsupported
filter used to be ignored rather than rejected. This backend validates its
params (standard ``validation_error`` envelope on bad input, never a silent
ignore or a 500) and only narrows the ``list`` action.
"""

from __future__ import annotations

from rest_framework import serializers
from rest_framework.filters import BaseFilterBackend


class _ExpenseDateRangeParams(serializers.Serializer):
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)


class ExpenseDateRangeFilterBackend(BaseFilterBackend):
    """``?date_from=`` ``?date_to=`` — inclusive range on ``expense_date``."""

    def filter_queryset(self, request, queryset, view):
        params = _ExpenseDateRangeParams(data=request.query_params)
        params.is_valid(raise_exception=True)
        if getattr(view, "action", None) != "list":
            return queryset
        clean = params.validated_data
        if "date_from" in clean:
            queryset = queryset.filter(expense_date__gte=clean["date_from"])
        if "date_to" in clean:
            queryset = queryset.filter(expense_date__lte=clean["date_to"])
        return queryset

    def get_schema_operation_parameters(self, view):
        return [
            {
                "name": "date_from",
                "required": False,
                "in": "query",
                "description": "Only expenses on or after this date (inclusive).",
                "schema": {"type": "string", "format": "date"},
            },
            {
                "name": "date_to",
                "required": False,
                "in": "query",
                "description": "Only expenses on or before this date (inclusive).",
                "schema": {"type": "string", "format": "date"},
            },
        ]
