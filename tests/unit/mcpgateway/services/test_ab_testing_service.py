# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_ab_testing_service.py
Copyright 2026
SPDX-License-Identifier: Apache-2.0

Tests for the A/B testing service — weighted variant selection, CRUD operations,
metric attribution, and security/deny-path invariants.
"""

# Standard
from unittest.mock import MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway.schemas import ServerVariantCreate, ServerVariantRead, ServerVariantUpdate
from mcpgateway.services.ab_testing_service import (
    ABTestingService,
    get_ab_testing_service,
    select_variant,
    VariantNameConflictError,
    VariantNotFoundError,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_variant(vid: str, weight: int, enabled: bool = True) -> MagicMock:
    """Create a lightweight mock variant with id, weight, and enabled attributes."""
    v = MagicMock()
    v.id = vid
    v.weight = weight
    v.enabled = enabled
    v.tools = []
    v.resources = []
    v.prompts = []
    v.name = f"variant-{vid}"
    v.description = None
    v.server_id = "server1"
    return v


@pytest.fixture
def service() -> ABTestingService:
    return ABTestingService()


# ---------------------------------------------------------------------------
# select_variant — pure weighted selection
# ---------------------------------------------------------------------------


class TestSelectVariant:
    """Tests for the stateless select_variant() helper."""

    def test_empty_list_returns_none(self):
        assert select_variant([]) is None

    def test_single_disabled_returns_none(self):
        v = _make_variant("v1", 50, enabled=False)
        assert select_variant([v]) is None

    def test_single_enabled_always_wins(self):
        v = _make_variant("v1", 100)
        for _ in range(20):
            assert select_variant([v]) is v

    def test_all_disabled_returns_none(self):
        variants = [_make_variant(f"v{i}", 50, enabled=False) for i in range(5)]
        assert select_variant(variants) is None

    def test_two_equal_weight_variants_each_selected(self):
        """Both variants should be chosen at least once across many trials."""
        v1 = _make_variant("v1", 50)
        v2 = _make_variant("v2", 50)
        selected_ids = {select_variant([v1, v2]).id for _ in range(200)}
        assert "v1" in selected_ids
        assert "v2" in selected_ids

    def test_skewed_weights_favour_heavy_variant(self):
        """A 90:10 split should strongly favour the heavier variant."""
        heavy = _make_variant("heavy", 90)
        light = _make_variant("light", 10)
        counts = {"heavy": 0, "light": 0}
        for _ in range(1000):
            winner = select_variant([heavy, light])
            counts[winner.id] += 1
        # Expect > 70% for heavy variant with overwhelming probability
        assert counts["heavy"] > 700

    def test_disabled_variant_never_selected(self):
        """A disabled variant must never be selected even when it is the only non-disabled one."""
        enabled = _make_variant("on", 100)
        disabled = _make_variant("off", 100, enabled=False)
        for _ in range(50):
            assert select_variant([enabled, disabled]) is enabled

    def test_only_enabled_variants_compete(self):
        """Disabled variants must be excluded from the pool."""
        a = _make_variant("a", 1)
        b = _make_variant("b", 99, enabled=False)
        for _ in range(30):
            assert select_variant([a, b]) is a

    def test_zero_total_weight_falls_back_to_random_choice(self):
        """When all enabled variants have weight 0, random.choice is used (no crash)."""
        v1 = _make_variant("v1", 0)
        v2 = _make_variant("v2", 0)
        # Should not raise and should return one of the two
        for _ in range(20):
            result = select_variant([v1, v2])
            assert result in (v1, v2)

    def test_effective_weight_overrides_raw_weight(self):
        """_effective_weight, when set, replaces raw weight in selection."""
        # healthy: declared=50, no penalty → effective=50
        healthy = _make_variant("healthy", 50)
        healthy._effective_weight = 50.0
        # sick: declared=50 but 90% failure rate → effective=5
        sick = _make_variant("sick", 50)
        sick._effective_weight = 5.0

        counts = {"healthy": 0, "sick": 0}
        for _ in range(500):
            winner = select_variant([healthy, sick])
            counts[winner.id] += 1
        # healthy should win overwhelmingly (effective 50 vs 5)
        assert counts["healthy"] > 350

    def test_fully_penalised_variant_approaches_zero_selection(self):
        """A variant with effective_weight=0.0 should almost never be picked."""
        good = _make_variant("good", 50)
        good._effective_weight = 50.0
        bad = _make_variant("bad", 50)
        bad._effective_weight = 0.0  # 100% failure rate

        selections = [select_variant([good, bad]).id for _ in range(100)]
        # bad may win a handful via the random.choice fallback branch, but
        # with total=50.0 the threshold will always pick good.
        assert selections.count("bad") == 0

    def test_no_effective_weight_falls_back_to_raw_weight(self):
        """Variants without _effective_weight still use their declared weight."""
        heavy = _make_variant("heavy", 90)
        light = _make_variant("light", 10)
        # No _effective_weight set — falls back to raw weight
        counts = {"heavy": 0, "light": 0}
        for _ in range(500):
            winner = select_variant([heavy, light])
            counts[winner.id] += 1
        assert counts["heavy"] > 350


# ---------------------------------------------------------------------------
# ServerVariantCreate schema validation
# ---------------------------------------------------------------------------


class TestServerVariantCreateSchema:
    def test_valid_minimal(self):
        v = ServerVariantCreate(name="control")
        assert v.name == "control"
        assert v.weight == 50
        assert v.enabled is True

    def test_valid_full(self):
        v = ServerVariantCreate(
            name="treatment",
            description="New feature branch",
            weight=30,
            enabled=False,
        )
        assert v.weight == 30
        assert v.enabled is False

    def test_weight_below_minimum_raises(self):
        with pytest.raises(Exception):
            ServerVariantCreate(name="x", weight=0)

    def test_weight_above_maximum_raises(self):
        with pytest.raises(Exception):
            ServerVariantCreate(name="x", weight=101)

    def test_empty_name_raises(self):
        with pytest.raises(Exception):
            ServerVariantCreate(name="")

    def test_uuid_association_ids_are_normalized(self):
        v = ServerVariantCreate(
            name="v",
            associated_tools=["550e8400-e29b-41d4-a716-446655440000"],
        )
        assert v.associated_tools == ["550e8400e29b41d4a716446655440000"]

    def test_invalid_uuid_association_raises(self):
        with pytest.raises(Exception):
            ServerVariantCreate(name="v", associated_tools=["not-a-uuid"])


# ---------------------------------------------------------------------------
# ServerVariantUpdate schema validation
# ---------------------------------------------------------------------------


class TestServerVariantUpdateSchema:
    def test_empty_update_is_valid(self):
        """All fields optional."""
        u = ServerVariantUpdate()
        assert u.name is None
        assert u.weight is None

    def test_partial_update_valid(self):
        u = ServerVariantUpdate(weight=75, enabled=False)
        assert u.weight == 75
        assert u.name is None

    def test_invalid_weight_raises(self):
        with pytest.raises(Exception):
            ServerVariantUpdate(weight=0)


# ---------------------------------------------------------------------------
# ABTestingService CRUD — using mocked DB sessions
# ---------------------------------------------------------------------------


class TestABTestingServiceListVariants:
    def test_list_returns_empty_when_no_variants(self, service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        result = service.list_variants(db, "server1")
        assert result == []

    def test_list_converts_orm_objects(self, service):
        db = MagicMock()
        orm_v = MagicMock()
        orm_v.id = "v1"
        orm_v.server_id = "server1"
        orm_v.name = "control"
        orm_v.description = None
        orm_v.weight = 50
        orm_v.enabled = True
        from datetime import datetime, timezone

        orm_v.created_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        orm_v.updated_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        orm_v.tools = []
        orm_v.resources = []
        orm_v.prompts = []
        db.execute.return_value.scalars.return_value.all.return_value = [orm_v]

        with patch.object(service, "_convert", return_value=MagicMock(spec=ServerVariantRead)) as mock_convert:
            result = service.list_variants(db, "server1")
            mock_convert.assert_called_once_with(orm_v)
            assert len(result) == 1


class TestABTestingServiceGetVariant:
    def test_not_found_raises(self, service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.one_or_none.return_value = None
        with pytest.raises(VariantNotFoundError):
            service.get_variant(db, "server1", "nonexistent")

    def test_found_returns_converted(self, service):
        db = MagicMock()
        orm_v = _make_variant("v1", 50)
        orm_v.server_id = "server1"
        from datetime import datetime, timezone

        orm_v.created_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        orm_v.updated_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        db.execute.return_value.scalars.return_value.one_or_none.return_value = orm_v
        with patch.object(service, "_convert", return_value=MagicMock(spec=ServerVariantRead)) as mock_convert:
            result = service.get_variant(db, "server1", "v1")
            mock_convert.assert_called_once_with(orm_v)
            assert result is mock_convert.return_value


class TestABTestingServiceCreateVariant:
    def test_name_conflict_raises(self, service):
        db = MagicMock()
        # existing variant returned by uniqueness check
        existing = _make_variant("existing", 50)
        db.execute.return_value.scalar_one_or_none.return_value = existing
        payload = ServerVariantCreate(name="control")
        with pytest.raises(VariantNameConflictError):
            service.create_variant(db, "server1", payload)

    def test_successful_create(self, service):
        db = MagicMock()
        # No existing name conflict
        db.execute.return_value.scalar_one_or_none.return_value = None
        db.execute.return_value.scalars.return_value.all.return_value = []

        payload = ServerVariantCreate(name="control", weight=60)

        captured_variant = {}

        def mock_add(obj):
            captured_variant["obj"] = obj
            # Simulate DB populating the id
            obj.id = "new-variant-id"
            obj.tools = []
            obj.resources = []
            obj.prompts = []

        db.add.side_effect = mock_add
        db.flush = MagicMock()
        db.refresh = MagicMock()

        with patch.object(service, "_convert", return_value=MagicMock(spec=ServerVariantRead)) as mock_convert:
            result = service.create_variant(db, "server1", payload)
            db.add.assert_called_once()
            db.flush.assert_called()
            assert result is mock_convert.return_value


class TestABTestingServiceDeleteVariant:
    def test_not_found_raises(self, service):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with pytest.raises(VariantNotFoundError):
            service.delete_variant(db, "server1", "nonexistent")

    def test_successful_delete(self, service):
        db = MagicMock()
        orm_v = _make_variant("v1", 50)
        db.execute.return_value.scalar_one_or_none.return_value = orm_v
        db.delete = MagicMock()
        db.flush = MagicMock()
        service.delete_variant(db, "server1", "v1")
        db.delete.assert_called_once_with(orm_v)
        db.flush.assert_called()


class TestABTestingServiceGetActiveVariants:
    def test_returns_empty_list_when_none_enabled(self, service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        result = service.get_active_variants(db, "server1")
        assert result == []

    def test_effective_weight_set_when_sufficient_executions(self, service):
        """_effective_weight is applied when failure data meets the minimum threshold."""
        db = MagicMock()

        variant = _make_variant("v1", 50)
        variant.server_id = "server1"

        # First execute() call → variants query (scalars path)
        # Second execute() call → metrics query (all path)
        scalars_result = MagicMock()
        scalars_result.scalars.return_value.all.return_value = [variant]

        metric_row = MagicMock()
        metric_row.variant_id = "v1"
        metric_row.total = 10
        metric_row.successes = 7  # 30% failure rate

        metrics_result = MagicMock()
        metrics_result.all.return_value = [metric_row]

        db.execute.side_effect = [scalars_result, metrics_result]

        result = service.get_active_variants(db, "server1")

        assert len(result) == 1
        # effective_weight = 50 * (1 - 0.3) = 35.0
        assert abs(result[0]._effective_weight - 35.0) < 0.01

    def test_effective_weight_not_penalised_below_min_executions(self, service):
        """Variants with fewer than _MIN_EXECUTIONS_FOR_PENALTY executions are not penalised."""
        db = MagicMock()

        variant = _make_variant("v1", 50)
        variant.server_id = "server1"

        scalars_result = MagicMock()
        scalars_result.scalars.return_value.all.return_value = [variant]

        metric_row = MagicMock()
        metric_row.variant_id = "v1"
        metric_row.total = 3  # below _MIN_EXECUTIONS_FOR_PENALTY=5
        metric_row.successes = 0

        metrics_result = MagicMock()
        metrics_result.all.return_value = [metric_row]

        db.execute.side_effect = [scalars_result, metrics_result]

        result = service.get_active_variants(db, "server1")
        # No penalty applied → effective_weight equals declared weight
        assert result[0]._effective_weight == 50.0

    def test_effective_weight_unaffected_by_metrics_query_error(self, service):
        """A failure in the metrics query must not block routing; defaults to full weight."""
        db = MagicMock()

        variant = _make_variant("v1", 50)
        variant.server_id = "server1"

        scalars_result = MagicMock()
        scalars_result.scalars.return_value.all.return_value = [variant]

        db.execute.side_effect = [scalars_result, Exception("DB error")]

        result = service.get_active_variants(db, "server1")
        # Fallback: no penalty, full weight
        assert result[0]._effective_weight == 50.0


# ---------------------------------------------------------------------------
# get_ab_testing_service — singleton behaviour
# ---------------------------------------------------------------------------


class TestGetAbTestingServiceSingleton:
    def test_same_instance_returned(self):
        svc1 = get_ab_testing_service()
        svc2 = get_ab_testing_service()
        assert svc1 is svc2


# ---------------------------------------------------------------------------
# Variant metrics aggregation
# ---------------------------------------------------------------------------


class TestGetVariantMetrics:
    def test_empty_metrics_returns_empty_list(self, service):
        db = MagicMock()
        # No metric rows
        db.execute.return_value.all.return_value = []
        # list_variants returns empty
        with patch.object(service, "list_variants", return_value=[]):
            result = service.get_variant_metrics(db, "server1")
        assert result == []

    def test_builds_summary_from_rows(self, service):
        from datetime import datetime, timezone

        db = MagicMock()

        row = MagicMock()
        row.variant_id = "v1"
        row.total = 100
        row.successes = 90
        row.avg_rt = 0.05
        row.min_rt = 0.01
        row.max_rt = 0.10
        row.last_ts = datetime(2025, 6, 1, tzinfo=timezone.utc)

        db.execute.return_value.all.return_value = [row]

        fake_variant = MagicMock()
        fake_variant.id = "v1"
        fake_variant.name = "treatment"

        with patch.object(service, "list_variants", return_value=[fake_variant]):
            results = service.get_variant_metrics(db, "server1")

        assert len(results) == 1
        summary = results[0]
        assert summary.variant_id == "v1"
        assert summary.variant_name == "treatment"
        assert summary.total_executions == 100
        assert summary.successful_executions == 90
        assert summary.failed_executions == 10
        assert abs(summary.failure_rate - 0.1) < 1e-6
        assert summary.avg_response_time == pytest.approx(0.05)

    def test_null_variant_id_labelled_baseline(self, service):
        from datetime import datetime, timezone

        db = MagicMock()
        row = MagicMock()
        row.variant_id = None
        row.total = 50
        row.successes = 50
        row.avg_rt = 0.02
        row.min_rt = 0.01
        row.max_rt = 0.03
        row.last_ts = datetime(2025, 6, 1, tzinfo=timezone.utc)
        db.execute.return_value.all.return_value = [row]

        with patch.object(service, "list_variants", return_value=[]):
            results = service.get_variant_metrics(db, "server1")

        assert len(results) == 1
        assert results[0].variant_name == "(baseline)"
        assert results[0].variant_id is None
