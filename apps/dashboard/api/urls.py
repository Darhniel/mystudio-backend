"""URL routes for Dashboard, mounted under /api/v1/dashboard/."""

from django.urls import path

from apps.dashboard.api.views import (
    DashboardRevenueAPIView,
    DashboardSummaryAPIView,
)

app_name = "dashboard"

urlpatterns = [
    path("summary/", DashboardSummaryAPIView.as_view(), name="summary"),
    path("revenue/", DashboardRevenueAPIView.as_view(), name="revenue"),
]
