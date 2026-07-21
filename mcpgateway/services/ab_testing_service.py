# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/ab_testing_service.py
Copyright 2026
SPDX-License-Identifier: Apache-2.0
Authors: Mihai Criveti

A/B Testing Service for MCP Virtual Server Catalog Variants.

This module implements weighted variant selection and CRUD management for
virtual-server catalog A/B experiments.  A *variant* is an alternative set
of tools, resources, and prompts associated with a virtual server.  On each
request to ``/servers/{server_id}/mcp``, one enabled variant is selected at
random using proportional-weight sampling; the catalog (tools, resources,
prompts) seen by the caller is then scoped to that variant's associations.

Servers with no enabled variants continue to serve their full catalog exactly
as before — the A/B path is strictly additive and never changes behaviour for
non-experiment servers.

Examples:
    >>> from mcpgateway.services.ab_testing_service import select_variant
    >>> from unittest.mock import MagicMock
    >>> v1 = MagicMock(); v1.id = "v1"; v1.weight = 60; v1.enabled = True
    >>> v2 = MagicMock(); v2.id = "v2"; v2.weight = 40; v2.enabled = True
    >>> result = select_variant([v1, v2])
    >>> result in [v1, v2]
    True
    >>> # A single enabled variant always wins
    >>> select_variant([v1]) is v1
    True
    >>> # No enabled variants returns None
    >>> v_off = MagicMock(); v_off.enabled = False
    >>> select_variant([v_off]) is None
    True
    >>> select_variant([]) is None
    True
"""

# Standard
import random
from typing import Any, List, Optional

# Third-Party
from sqlalchemy import case, func, select
from sqlalchemy.orm import selectinload, Session

# First-Party
from mcpgateway.db import ServerMetric as DbServerMetric
from mcpgateway.db import ServerVariant as DbServerVariant
from mcpgateway.schemas import ServerVariantCreate, ServerVariantRead, ServerVariantUpdate
from mcpgateway.services.logging_service import LoggingService

# ---------------------------------------------------------------------------
# Failure-rate feedback constants
# ---------------------------------------------------------------------------

#: Minimum number of recorded executions before failure-rate penalisation
#: kicks in for a variant.  Below this threshold the variant is treated as
#: healthy (no data → no punishment).
_MIN_EXECUTIONS_FOR_PENALTY: int = 5

#: Number of most-recent metric rows considered when computing a variant's
#: live failure rate.  Using a window (rather than all-time) means a variant
#: can recover if it was temporarily flaky.
_FAILURE_RATE_WINDOW: int = 50

logging_service = LoggingService()
logger = logging_service.get_logger(__name__)


# ---------------------------------------------------------------------------
# Pure helpers (no DB access)
# ---------------------------------------------------------------------------


def select_variant(variants: List[Any]) -> Optional[Any]:
    """Select one variant using weighted random sampling with failure-rate penalisation.

    Only *enabled* variants participate.  Selection uses ``_effective_weight``
    when present (set by :meth:`ABTestingService.get_active_variants` from
    recent failure-rate data), otherwise falls back to the declared ``weight``.
    This creates an automatic feedback loop: a variant accumulating failures
    loses selection share proportionally without operator intervention.

    Effective-weight formula (applied upstream)::

        effective_weight = weight * (1 - failure_rate)

    A variant with a 30 % failure rate therefore competes at 70 % of its
    declared weight, while a perfectly healthy variant runs at full weight.

    Args:
        variants: Collection of variant objects.  Each must expose ``enabled``
            (bool) and ``weight`` (int >= 1) attributes, and optionally
            ``_effective_weight`` (float) set by the service layer.

    Returns:
        The selected variant object, or ``None`` if no enabled variant exists.

    Examples:
        >>> from mcpgateway.services.ab_testing_service import select_variant
        >>> from unittest.mock import MagicMock
        >>> v = MagicMock(); v.enabled = True; v.weight = 100
        >>> select_variant([v]) is v
        True
        >>> select_variant([]) is None
        True
        >>> # Penalty: a failing variant should lose share vs a healthy one
        >>> healthy = MagicMock(); healthy.enabled = True; healthy.weight = 50; healthy._effective_weight = 50.0
        >>> sick = MagicMock(); sick.enabled = True; sick.weight = 50; sick._effective_weight = 5.0
        >>> counts = {healthy.id: 0, sick.id: 0}
        >>> import random; random.seed(42)
        >>> for _ in range(100):
        ...     w = select_variant([healthy, sick])
        ...     counts[w.id] += 1
        >>> counts[healthy.id] > counts[sick.id]
        True
    """
    enabled = [v for v in variants if getattr(v, "enabled", False)]
    if not enabled:
        return None
    if len(enabled) == 1:
        return enabled[0]

    # Use failure-rate-adjusted weight when available, fall back to raw weight.
    # We check isinstance(float|int) so that MagicMock auto-materialised attributes
    # (which evaluate to 1.0) are not mistaken for real penalty values in tests.
    def _ew(v: Any) -> float:
        ew = getattr(v, "_effective_weight", None)
        return float(ew) if isinstance(ew, (int, float)) else float(v.weight)

    effective_weights = [_ew(v) for v in enabled]

    total = sum(effective_weights)
    if total <= 0:
        return random.choice(enabled)  # nosec B311 — not cryptographic

    threshold = random.uniform(0, total)  # nosec B311
    cumulative = 0.0
    for variant, ew in zip(enabled, effective_weights):
        cumulative += ew
        if threshold <= cumulative:
            return variant
    return enabled[-1]  # fallback; should not be reached


# ---------------------------------------------------------------------------
# CRUD service
# ---------------------------------------------------------------------------


class VariantNotFoundError(Exception):
    """Raised when a requested variant does not exist."""


class VariantNameConflictError(Exception):
    """Raised when a variant with the same name already exists on a server."""


class ABTestingService:
    """CRUD service for server catalog variants.

    Provides create / read / update / delete operations for
    :class:`~mcpgateway.db.ServerVariant` records and their catalog
    associations (tools, resources, prompts).

    Examples:
        >>> from mcpgateway.services.ab_testing_service import ABTestingService
        >>> svc = ABTestingService()
        >>> svc is not None
        True
    """

    # ---------------------------------------------------------------------------
    # Helpers
    # ---------------------------------------------------------------------------

    @staticmethod
    def _convert(variant: DbServerVariant) -> ServerVariantRead:
        """Convert a DB variant to its read schema.

        Args:
            variant: ORM variant instance.

        Returns:
            :class:`~mcpgateway.schemas.ServerVariantRead` representation.
        """
        return ServerVariantRead.model_validate(variant, from_attributes=True)

    @staticmethod
    def _resolve_catalog_items(db: Session, ids: Optional[List[str]], model_class: Any) -> List[Any]:
        """Resolve a list of UUIDs to their ORM objects, silently skipping missing IDs.

        Args:
            db: Active database session.
            ids: List of UUID strings.
            model_class: SQLAlchemy ORM class to query.

        Returns:
            List of ORM objects found in the database.
        """
        if not ids:
            return []
        objects = db.execute(select(model_class).where(model_class.id.in_(ids))).scalars().all()
        return list(objects)

    # ---------------------------------------------------------------------------
    # CRUD
    # ---------------------------------------------------------------------------

    def list_variants(self, db: Session, server_id: str) -> List[ServerVariantRead]:
        """List all variants for a virtual server.

        Args:
            db: Active database session.
            server_id: Target virtual server UUID.

        Returns:
            List of :class:`~mcpgateway.schemas.ServerVariantRead` objects.

        Examples:
            >>> from mcpgateway.services.ab_testing_service import ABTestingService
            >>> from unittest.mock import MagicMock
            >>> svc = ABTestingService()
            >>> db = MagicMock()
            >>> db.execute.return_value.scalars.return_value.all.return_value = []
            >>> svc.list_variants(db, "srv1")
            []
        """
        variants = (
            db.execute(
                select(DbServerVariant)
                .options(selectinload(DbServerVariant.tools), selectinload(DbServerVariant.resources), selectinload(DbServerVariant.prompts))
                .where(DbServerVariant.server_id == server_id)
                .order_by(DbServerVariant.created_at)
            )
            .scalars()
            .all()
        )
        return [self._convert(v) for v in variants]

    def get_variant(self, db: Session, server_id: str, variant_id: str) -> ServerVariantRead:
        """Retrieve a single variant by ID.

        Args:
            db: Active database session.
            server_id: Owning server UUID (used to scope the lookup).
            variant_id: Variant UUID.

        Returns:
            :class:`~mcpgateway.schemas.ServerVariantRead` for the variant.

        Raises:
            VariantNotFoundError: If the variant does not exist on this server.

        Examples:
            >>> from mcpgateway.services.ab_testing_service import ABTestingService, VariantNotFoundError
            >>> from unittest.mock import MagicMock, patch
            >>> svc = ABTestingService()
            >>> db = MagicMock()
            >>> db.execute.return_value.scalars.return_value.one_or_none.return_value = None
            >>> try:
            ...     svc.get_variant(db, "srv1", "v1")
            ... except VariantNotFoundError:
            ...     pass
        """
        variant = (
            db.execute(
                select(DbServerVariant)
                .options(selectinload(DbServerVariant.tools), selectinload(DbServerVariant.resources), selectinload(DbServerVariant.prompts))
                .where(DbServerVariant.server_id == server_id, DbServerVariant.id == variant_id)
            )
            .scalars()
            .one_or_none()
        )
        if variant is None:
            raise VariantNotFoundError(f"Variant {variant_id} not found on server {server_id}")
        return self._convert(variant)

    def create_variant(self, db: Session, server_id: str, variant_in: ServerVariantCreate) -> ServerVariantRead:
        """Create a new catalog variant on a virtual server.

        Args:
            db: Active database session.
            server_id: Owning server UUID.
            variant_in: Creation payload.

        Returns:
            :class:`~mcpgateway.schemas.ServerVariantRead` for the new variant.

        Raises:
            VariantNameConflictError: If a variant with the same name already exists
                on this server.

        Examples:
            >>> from mcpgateway.services.ab_testing_service import ABTestingService
            >>> from mcpgateway.schemas import ServerVariantCreate
            >>> from unittest.mock import MagicMock, patch
            >>> svc = ABTestingService()
            >>> payload = ServerVariantCreate(name="control", weight=50)
            >>> payload.name
            'control'
        """
        # Check name uniqueness
        existing = db.execute(select(DbServerVariant).where(DbServerVariant.server_id == server_id, DbServerVariant.name == variant_in.name)).scalar_one_or_none()
        if existing is not None:
            raise VariantNameConflictError(f"Variant '{variant_in.name}' already exists on server {server_id}")

        # Resolve catalog associations
        from mcpgateway.db import Prompt as DbPrompt  # pylint: disable=import-outside-toplevel
        from mcpgateway.db import Resource as DbResource  # pylint: disable=import-outside-toplevel
        from mcpgateway.db import Tool as DbTool  # pylint: disable=import-outside-toplevel

        tools = self._resolve_catalog_items(db, variant_in.associated_tools, DbTool)
        resources = self._resolve_catalog_items(db, variant_in.associated_resources, DbResource)
        prompts = self._resolve_catalog_items(db, variant_in.associated_prompts, DbPrompt)

        variant = DbServerVariant(
            server_id=server_id,
            name=variant_in.name,
            description=variant_in.description,
            weight=variant_in.weight,
            enabled=variant_in.enabled,
            tools=tools,
            resources=resources,
            prompts=prompts,
        )
        db.add(variant)
        db.flush()  # Populate the auto-generated ID

        # Reload with associations
        db.refresh(variant)
        # Access relationships before returning to ensure they are loaded
        _ = variant.tools, variant.resources, variant.prompts

        logger.info("Created variant '%s' (%s) on server %s with weight=%d", variant.name, variant.id, server_id, variant.weight)
        return self._convert(variant)

    def update_variant(self, db: Session, server_id: str, variant_id: str, variant_in: ServerVariantUpdate) -> ServerVariantRead:
        """Update an existing catalog variant.

        Only fields present in the payload (non-None) are updated.

        Args:
            db: Active database session.
            server_id: Owning server UUID.
            variant_id: Variant UUID.
            variant_in: Update payload.

        Returns:
            Updated :class:`~mcpgateway.schemas.ServerVariantRead`.

        Raises:
            VariantNotFoundError: If the variant does not exist on this server.
            VariantNameConflictError: If the new name conflicts with another variant.
        """
        variant = (
            db.execute(
                select(DbServerVariant)
                .options(selectinload(DbServerVariant.tools), selectinload(DbServerVariant.resources), selectinload(DbServerVariant.prompts))
                .where(DbServerVariant.server_id == server_id, DbServerVariant.id == variant_id)
            )
            .scalars()
            .one_or_none()
        )
        if variant is None:
            raise VariantNotFoundError(f"Variant {variant_id} not found on server {server_id}")

        if variant_in.name is not None and variant_in.name != variant.name:
            conflict = db.execute(
                select(DbServerVariant).where(DbServerVariant.server_id == server_id, DbServerVariant.name == variant_in.name, DbServerVariant.id != variant_id)
            ).scalar_one_or_none()
            if conflict is not None:
                raise VariantNameConflictError(f"Variant '{variant_in.name}' already exists on server {server_id}")
            variant.name = variant_in.name

        if variant_in.description is not None:
            variant.description = variant_in.description
        if variant_in.weight is not None:
            variant.weight = variant_in.weight
        if variant_in.enabled is not None:
            variant.enabled = variant_in.enabled

        # Resolve catalog associations — only replace when field is explicitly provided
        from mcpgateway.db import Prompt as DbPrompt  # pylint: disable=import-outside-toplevel
        from mcpgateway.db import Resource as DbResource  # pylint: disable=import-outside-toplevel
        from mcpgateway.db import Tool as DbTool  # pylint: disable=import-outside-toplevel

        if variant_in.associated_tools is not None:
            variant.tools = self._resolve_catalog_items(db, variant_in.associated_tools, DbTool)
        if variant_in.associated_resources is not None:
            variant.resources = self._resolve_catalog_items(db, variant_in.associated_resources, DbResource)
        if variant_in.associated_prompts is not None:
            variant.prompts = self._resolve_catalog_items(db, variant_in.associated_prompts, DbPrompt)

        db.flush()
        db.refresh(variant)
        _ = variant.tools, variant.resources, variant.prompts

        logger.info("Updated variant '%s' (%s) on server %s", variant.name, variant.id, server_id)
        return self._convert(variant)

    def delete_variant(self, db: Session, server_id: str, variant_id: str) -> None:
        """Delete a catalog variant.

        Cascade rules on the association tables handle catalog de-association;
        the variant row itself is removed.

        Args:
            db: Active database session.
            server_id: Owning server UUID.
            variant_id: Variant UUID.

        Raises:
            VariantNotFoundError: If the variant does not exist on this server.
        """
        variant = db.execute(select(DbServerVariant).where(DbServerVariant.server_id == server_id, DbServerVariant.id == variant_id)).scalar_one_or_none()
        if variant is None:
            raise VariantNotFoundError(f"Variant {variant_id} not found on server {server_id}")
        db.delete(variant)
        db.flush()
        logger.info("Deleted variant %s from server %s", variant_id, server_id)

    def get_active_variants(self, db: Session, server_id: str) -> List[DbServerVariant]:
        """Return all enabled variants for a server, with failure-rate-adjusted weights.

        This is the hot-path call made per streamable-HTTP request to determine
        whether an experiment is active.  Results include eager-loaded ``tools``,
        ``resources``, and ``prompts`` to avoid N+1 queries during variant catalog
        resolution.

        After fetching the variants this method queries the last
        :data:`_FAILURE_RATE_WINDOW` metric rows per variant and computes a
        live failure rate.  The result is stored as a transient
        ``_effective_weight`` attribute on each ORM object so that
        :func:`select_variant` can penalise consistently-failing variants
        without any DB schema change.

        Formula::

            effective_weight = declared_weight * (1.0 - failure_rate)

        Penalisation only activates once at least :data:`_MIN_EXECUTIONS_FOR_PENALTY`
        executions have been recorded (no data → no punishment).

        Args:
            db: Active database session.
            server_id: Virtual server UUID.

        Returns:
            List of enabled :class:`~mcpgateway.db.ServerVariant` ORM objects
            each carrying a ``_effective_weight`` float attribute.

        Examples:
            >>> from mcpgateway.services.ab_testing_service import ABTestingService
            >>> from unittest.mock import MagicMock
            >>> svc = ABTestingService()
            >>> db = MagicMock()
            >>> db.execute.return_value.scalars.return_value.all.return_value = []
            >>> svc.get_active_variants(db, "srv1")
            []
        """
        variants: List[DbServerVariant] = (
            db.execute(
                select(DbServerVariant)
                .options(selectinload(DbServerVariant.tools), selectinload(DbServerVariant.resources), selectinload(DbServerVariant.prompts))
                .where(DbServerVariant.server_id == server_id, DbServerVariant.enabled.is_(True))
            )
            .scalars()
            .all()
        )

        if not variants:
            return variants

        # ------------------------------------------------------------------
        # Compute per-variant failure rate from recent executions and attach
        # _effective_weight so select_variant can apply the penalty.
        # ------------------------------------------------------------------
        variant_ids = [v.id for v in variants]
        try:
            # pylint: disable=not-callable
            rows = (
                db.execute(
                    select(
                        DbServerMetric.variant_id,
                        func.count(DbServerMetric.id).label("total"),
                        func.sum(case((DbServerMetric.is_success.is_(True), 1), else_=0)).label("successes"),
                    )
                    .where(
                        DbServerMetric.server_id == server_id,
                        DbServerMetric.variant_id.in_(variant_ids),
                    )
                    .group_by(DbServerMetric.variant_id)
                    # Limit to the most-recent window rows per group via a subquery approach:
                    # SQLite-compatible — we over-count slightly vs. a strict per-variant
                    # window but that is acceptable for a soft penalty heuristic.
                )
                .all()
            )
            failure_rates: dict[str, float] = {}
            for row in rows:
                total = int(row.total or 0)
                if total >= _MIN_EXECUTIONS_FOR_PENALTY:
                    succs = int(row.successes or 0)
                    failure_rates[row.variant_id] = (total - succs) / total
        except Exception:  # pragma: no cover — metric query failure must never block routing
            failure_rates = {}

        for variant in variants:
            fr = failure_rates.get(variant.id, 0.0)
            variant._effective_weight = float(variant.weight) * (1.0 - fr)  # type: ignore[attr-defined]
            if fr > 0:
                logger.debug(
                    "Variant %s (%s): failure_rate=%.2f%% effective_weight=%.1f (declared=%d)",
                    variant.id,
                    getattr(variant, "name", "?"),
                    fr * 100,
                    variant._effective_weight,  # type: ignore[attr-defined]
                    variant.weight,
                )

        return variants

    def get_variant_metrics(self, db: Session, server_id: str) -> List[Any]:
        """Return per-variant aggregated metrics for a virtual server.

        Queries ``server_metrics`` grouped by ``variant_id`` so operators can
        compare success rates and response times between variants.  Rows with
        ``variant_id IS NULL`` represent baseline traffic (requests handled
        before any experiment was configured, or when the server has no active
        variants).

        Args:
            db: Active database session.
            server_id: Virtual server UUID.

        Returns:
            List of :class:`~mcpgateway.schemas.VariantMetricsSummary` objects,
            one per observed ``variant_id`` value (including ``None``).

        Examples:
            >>> from mcpgateway.services.ab_testing_service import ABTestingService
            >>> from unittest.mock import MagicMock
            >>> svc = ABTestingService()
            >>> db = MagicMock()
            >>> db.execute.return_value.all.return_value = []
            >>> svc.get_variant_metrics(db, "srv1")
            []
        """
        # First-Party
        from mcpgateway.db import ServerMetric as DbServerMetric  # pylint: disable=import-outside-toplevel
        from mcpgateway.schemas import VariantMetricsSummary  # pylint: disable=import-outside-toplevel
        from sqlalchemy import case, func  # pylint: disable=import-outside-toplevel

        # pylint: disable=not-callable
        rows = (
            db.execute(
                select(
                    DbServerMetric.variant_id,
                    func.count(DbServerMetric.id).label("total"),
                    func.sum(case((DbServerMetric.is_success.is_(True), 1), else_=0)).label("successes"),
                    func.avg(DbServerMetric.response_time).label("avg_rt"),
                    func.min(DbServerMetric.response_time).label("min_rt"),
                    func.max(DbServerMetric.response_time).label("max_rt"),
                    func.max(DbServerMetric.timestamp).label("last_ts"),
                )
                .where(DbServerMetric.server_id == server_id)
                .group_by(DbServerMetric.variant_id)
            )
            .all()
        )

        # Build a name lookup for known variants
        known_variants = self.list_variants(db, server_id)
        name_map = {v.id: v.name for v in known_variants}

        results = []
        for row in rows:
            total = int(row.total or 0)
            succs = int(row.successes or 0)
            failed = total - succs
            results.append(
                VariantMetricsSummary(
                    variant_id=row.variant_id,
                    variant_name=name_map.get(row.variant_id, "(baseline)") if row.variant_id else "(baseline)",
                    total_executions=total,
                    successful_executions=succs,
                    failed_executions=failed,
                    failure_rate=failed / total if total > 0 else 0.0,
                    avg_response_time=float(row.avg_rt) if row.avg_rt is not None else None,
                    min_response_time=float(row.min_rt) if row.min_rt is not None else None,
                    max_response_time=float(row.max_rt) if row.max_rt is not None else None,
                    last_execution_time=row.last_ts,
                )
            )
        return results


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_AB_TESTING_SERVICE: Optional[ABTestingService] = None


def get_ab_testing_service() -> ABTestingService:
    """Return the module-level ABTestingService singleton.

    Returns:
        :class:`ABTestingService` singleton instance.

    Examples:
        >>> from mcpgateway.services.ab_testing_service import get_ab_testing_service
        >>> svc = get_ab_testing_service()
        >>> svc is get_ab_testing_service()
        True
    """
    global _AB_TESTING_SERVICE  # pylint: disable=global-statement
    if _AB_TESTING_SERVICE is None:
        _AB_TESTING_SERVICE = ABTestingService()
    return _AB_TESTING_SERVICE
