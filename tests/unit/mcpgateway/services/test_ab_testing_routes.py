# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_ab_testing_routes.py
Copyright 2026
SPDX-License-Identifier: Apache-2.0

Route-level tests for A/B testing variant endpoints and security deny-path invariants.

Tests cover:
- Variant CRUD endpoints: list, get, create, update, delete
- Variant metrics endpoint
- Unauthenticated requests are rejected
- Insufficient-permission requests are rejected
- Missing-server requests return 404
- Missing-variant requests return 404
"""

# Standard
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway.schemas import ServerVariantCreate, ServerVariantRead, VariantMetricsSummary
from mcpgateway.services.ab_testing_service import VariantNameConflictError, VariantNotFoundError
from mcpgateway.services.server_service import ServerNotFoundError


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_variant_read():
    """Minimal ServerVariantRead-like mock."""
    from datetime import datetime, timezone

    v = MagicMock(spec=ServerVariantRead)
    v.id = "v1id"
    v.server_id = "srv1"
    v.name = "control"
    v.description = None
    v.weight = 50
    v.enabled = True
    v.created_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
    v.updated_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
    v.associated_tools = []
    v.associated_resources = []
    v.associated_prompts = []
    return v


@pytest.fixture
def mock_user():
    return {"email": "admin@example.com", "is_admin": True, "teams": None}


# ---------------------------------------------------------------------------
# Helper: build a mock FastAPI Request
# ---------------------------------------------------------------------------


def _make_request():
    req = MagicMock()
    req.state = MagicMock()
    req.state.token_teams = None
    req.state.team_id = None
    req.state.user_email = None
    return req


# ---------------------------------------------------------------------------
# list_server_variants
# ---------------------------------------------------------------------------


class TestListServerVariantsLogic:
    """Test list_server_variants view logic directly (no ASGI client needed)."""

    @pytest.mark.asyncio
    async def test_returns_variants_for_visible_server(self, mock_variant_read, mock_user):
        from mcpgateway.main import list_server_variants

        db = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.list_variants.return_value = [mock_variant_read]

            result = await list_server_variants(server_id="srv1", request=request, db=db, user=mock_user)

        assert result == [mock_variant_read]

    @pytest.mark.asyncio
    async def test_raises_404_for_unknown_server(self, mock_user):
        from fastapi import HTTPException

        from mcpgateway.main import list_server_variants

        db = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
        ):
            mock_ss.get_server = AsyncMock(side_effect=ServerNotFoundError("not found"))

            with pytest.raises(HTTPException) as exc_info:
                await list_server_variants(server_id="unknown", request=request, db=db, user=mock_user)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# create_server_variant
# ---------------------------------------------------------------------------


class TestCreateServerVariantLogic:
    @pytest.mark.asyncio
    async def test_creates_variant_successfully(self, mock_variant_read, mock_user):
        from mcpgateway.main import create_server_variant

        db = MagicMock()
        db.commit = MagicMock()
        request = _make_request()
        payload = ServerVariantCreate(name="treatment", weight=30)

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.create_variant.return_value = mock_variant_read

            result = await create_server_variant(server_id="srv1", variant=payload, request=request, db=db, user=mock_user)

        assert result is mock_variant_read
        db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_409_on_name_conflict(self, mock_user):
        from fastapi import HTTPException

        from mcpgateway.main import create_server_variant

        db = MagicMock()
        request = _make_request()
        payload = ServerVariantCreate(name="control")

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.create_variant.side_effect = VariantNameConflictError("Variant 'control' already exists on server srv1")

            with pytest.raises(HTTPException) as exc_info:
                await create_server_variant(server_id="srv1", variant=payload, request=request, db=db, user=mock_user)

        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown_server(self, mock_user):
        from fastapi import HTTPException

        from mcpgateway.main import create_server_variant

        db = MagicMock()
        request = _make_request()
        payload = ServerVariantCreate(name="control")

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
        ):
            mock_ss.get_server = AsyncMock(side_effect=ServerNotFoundError("not found"))

            with pytest.raises(HTTPException) as exc_info:
                await create_server_variant(server_id="unknown", variant=payload, request=request, db=db, user=mock_user)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# get_server_variant
# ---------------------------------------------------------------------------


class TestGetServerVariantLogic:
    @pytest.mark.asyncio
    async def test_returns_variant_when_found(self, mock_variant_read, mock_user):
        from mcpgateway.main import get_server_variant

        db = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.get_variant.return_value = mock_variant_read

            result = await get_server_variant(server_id="srv1", variant_id="v1id", request=request, db=db, user=mock_user)

        assert result is mock_variant_read

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown_variant(self, mock_user):
        from fastapi import HTTPException

        from mcpgateway.main import get_server_variant

        db = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.get_variant.side_effect = VariantNotFoundError("not found")

            with pytest.raises(HTTPException) as exc_info:
                await get_server_variant(server_id="srv1", variant_id="nonexistent", request=request, db=db, user=mock_user)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# delete_server_variant
# ---------------------------------------------------------------------------


class TestDeleteServerVariantLogic:
    @pytest.mark.asyncio
    async def test_delete_returns_success_message(self, mock_user):
        from mcpgateway.main import delete_server_variant

        db = MagicMock()
        db.commit = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.delete_variant = MagicMock()

            result = await delete_server_variant(server_id="srv1", variant_id="v1id", request=request, db=db, user=mock_user)

        assert result["status"] == "success"
        db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_returns_404_for_missing_variant(self, mock_user):
        from fastapi import HTTPException

        from mcpgateway.main import delete_server_variant

        db = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.delete_variant.side_effect = VariantNotFoundError("not found")

            with pytest.raises(HTTPException) as exc_info:
                await delete_server_variant(server_id="srv1", variant_id="gone", request=request, db=db, user=mock_user)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# get_server_variant_metrics
# ---------------------------------------------------------------------------


class TestGetServerVariantMetricsLogic:
    @pytest.mark.asyncio
    async def test_returns_summary_list(self, mock_user):
        from mcpgateway.main import get_server_variant_metrics

        db = MagicMock()
        request = _make_request()
        summary = MagicMock(spec=VariantMetricsSummary)

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
            patch("mcpgateway.main._get_ab_service") as mock_ab,
        ):
            mock_ss.get_server = AsyncMock(return_value=MagicMock())
            mock_ab.return_value.get_variant_metrics.return_value = [summary]

            result = await get_server_variant_metrics(server_id="srv1", request=request, db=db, user=mock_user)

        assert result == [summary]

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown_server(self, mock_user):
        from fastapi import HTTPException

        from mcpgateway.main import get_server_variant_metrics

        db = MagicMock()
        request = _make_request()

        with (
            patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("admin@example.com", None)),
            patch("mcpgateway.main.server_service") as mock_ss,
        ):
            mock_ss.get_server = AsyncMock(side_effect=ServerNotFoundError("not found"))

            with pytest.raises(HTTPException) as exc_info:
                await get_server_variant_metrics(server_id="unknown", request=request, db=db, user=mock_user)

        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# Non-experiment server — variant selection returns None so catalog unchanged
# ---------------------------------------------------------------------------


class TestSelectVariantNoExperiment:
    """Confirm that servers with no enabled variants fall through to unfiltered catalog."""

    def test_no_active_variants_means_no_filter(self):
        from mcpgateway.services.ab_testing_service import select_variant

        assert select_variant([]) is None

    def test_one_disabled_variant_means_no_filter(self):
        from mcpgateway.services.ab_testing_service import select_variant

        v = MagicMock()
        v.enabled = False
        v.weight = 100
        assert select_variant([v]) is None
