"""Sync SQLAlchemy repository for durable BugInvestigation persistence & checkpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.analysis_finding import AnalysisFinding
from app.models.analysis_run import AnalysisFeature, AnalysisRun, AnalysisRunStatus
from app.models.bug_investigation import (
    BugEvidence,
    BugHypothesis,
    BugHypothesisTransition,
    BugInvestigation,
    BugInvestigationStage,
)
from app.services.investigation.fingerprints import evidence_hash, fingerprint, rule_family
from app.services.investigation.models import InvestigationCheckpoint
from app.services.investigation.stages.verification import legacy_evidence_level


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def compute_scope_hash(scope: dict[str, Any]) -> str:
    canonical = json.dumps(scope, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class InvestigationRepository:
    """Sync DB repository methods executed directly in workers or via `run_db` in FastAPI."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def count_user_runs_today(self, user_id: UUID) -> int:
        day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return int(
            self.session.scalar(
                select(func.count(BugInvestigation.id)).where(
                    BugInvestigation.user_id == user_id,
                    BugInvestigation.created_at >= day_start,
                )
            )
            or 0
        )

    def user_tokens_used_today(self, user_id: UUID) -> int:
        day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return int(
            self.session.scalar(
                select(func.coalesce(func.sum(BugInvestigation.tokens_used), 0)).where(
                    BugInvestigation.user_id == user_id,
                    BugInvestigation.created_at >= day_start,
                )
            )
            or 0
        )

    def create_or_get_existing(
        self,
        *,
        repository_id: UUID,
        user_id: UUID | None,
        mode: str,
        scope: dict[str, Any],
        base_revision: str | None,
        head_revision: str,
        policy: dict[str, Any],
        idempotency_key: str | None = None,
        max_attempts: int = 4,
    ) -> tuple[BugInvestigation, bool]:
        """Return `(investigation, created)`. Dedupes idempotency keys and active same-scope runs."""
        scope_hash = compute_scope_hash(scope)

        if idempotency_key and user_id is not None:
            existing_idem = self.session.execute(
                select(BugInvestigation).where(
                    BugInvestigation.user_id == user_id,
                    BugInvestigation.idempotency_key == idempotency_key,
                )
            ).scalar_one_or_none()
            if existing_idem is not None:
                return existing_idem, False

        active_statuses = ("QUEUED", "RUNNING", "RETRY", "CANCEL_REQUESTED")
        existing_active = self.session.execute(
            select(BugInvestigation).where(
                BugInvestigation.repository_id == repository_id,
                BugInvestigation.head_revision == head_revision,
                BugInvestigation.scope_hash == scope_hash,
                BugInvestigation.mode == mode,
                BugInvestigation.status.in_(active_statuses),
            )
        ).scalar_one_or_none()
        if existing_active is not None:
            return existing_active, False

        target_path = (
            scope.get("path")
            or (scope.get("paths") or ["<repository>"])[0]
            if scope.get("kind") != "repository"
            else "<repository>"
        )
        run = AnalysisRun(
            id=uuid4(),
            repository_id=repository_id,
            user_id=user_id,
            feature_type=AnalysisFeature.BUG_INVESTIGATION.value,
            status=AnalysisRunStatus.PENDING.value,
            target_path=str(target_path)[:1024],
            target_symbol=scope.get("symbol"),
            start_line=scope.get("start_line"),
            end_line=scope.get("end_line"),
            source_revision=head_revision,
            findings_count=0,
        )
        self.session.add(run)
        self.session.flush()

        inv = BugInvestigation(
            id=uuid4(),
            analysis_run_id=run.id,
            repository_id=repository_id,
            user_id=user_id,
            mode=mode,
            scope=scope,
            scope_hash=scope_hash,
            base_revision=base_revision,
            head_revision=head_revision,
            status="QUEUED",
            policy=policy,
            checkpoint=InvestigationCheckpoint().model_dump(mode="json"),
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            available_at=utcnow(),
        )
        self.session.add(inv)
        try:
            self.session.commit()
            self.session.refresh(inv)
            return inv, True
        except IntegrityError:
            self.session.rollback()
            if idempotency_key and user_id is not None:
                existing = self.session.execute(
                    select(BugInvestigation).where(
                        BugInvestigation.user_id == user_id,
                        BugInvestigation.idempotency_key == idempotency_key,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False
            existing = self.session.execute(
                select(BugInvestigation).where(
                    BugInvestigation.repository_id == repository_id,
                    BugInvestigation.head_revision == head_revision,
                    BugInvestigation.scope_hash == scope_hash,
                    BugInvestigation.mode == mode,
                    BugInvestigation.status.in_(active_statuses),
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing, False
            raise

    def load(self, inv_id: UUID) -> BugInvestigation | None:
        return self.session.get(BugInvestigation, inv_id)

    def list_for_repo(
        self,
        repository_id: UUID,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[BugInvestigation], int]:
        total = int(
            self.session.scalar(
                select(func.count(BugInvestigation.id)).where(
                    BugInvestigation.repository_id == repository_id
                )
            )
            or 0
        )
        items = list(
            self.session.scalars(
                select(BugInvestigation)
                .where(BugInvestigation.repository_id == repository_id)
                .order_by(BugInvestigation.created_at.desc())
                .offset(offset)
                .limit(limit)
            ).all()
        )
        return items, total

    def cancel_requested(self, inv_id: UUID) -> bool:
        inv = self.session.get(BugInvestigation, inv_id)
        return bool(inv and (inv.cancel_requested or inv.status in ("CANCEL_REQUESTED", "CANCELLED")))

    def mark_stage(
        self,
        inv_id: UUID,
        stage: str,
        status: str,
        *,
        iteration: int = 0,
        reason: str | None = None,
    ) -> BugInvestigationStage:
        now = utcnow()
        inv = self.session.get(BugInvestigation, inv_id)
        if inv is not None:
            inv.current_stage = stage
            if inv.status == "QUEUED":
                inv.status = "RUNNING"
                inv.started_at = inv.started_at or now
            run = self.session.get(AnalysisRun, inv.analysis_run_id)
            if run is not None and run.status == AnalysisRunStatus.PENDING.value:
                run.status = AnalysisRunStatus.RUNNING.value

        row = self.session.execute(
            select(BugInvestigationStage).where(
                BugInvestigationStage.investigation_id == inv_id,
                BugInvestigationStage.stage == stage,
                BugInvestigationStage.iteration == iteration,
            )
        ).scalar_one_or_none()
        if row is None:
            row = BugInvestigationStage(
                id=uuid4(),
                investigation_id=inv_id,
                stage=stage,
                iteration=iteration,
                status=status,
                reason=reason,
                attempt=1,
                started_at=now if status == "RUNNING" else None,
                finished_at=now if status in ("SUCCEEDED", "SKIPPED", "FAILED", "TIMED_OUT") else None,
            )
            self.session.add(row)
        else:
            row.status = status
            row.reason = reason
            row.attempt = int(row.attempt or 0) + (1 if status == "RUNNING" else 0)
            row.started_at = now if status == "RUNNING" else row.started_at
            if status in ("SUCCEEDED", "SKIPPED", "FAILED", "TIMED_OUT"):
                row.finished_at = now
        self.session.commit()
        self.session.refresh(row)
        return row

    def complete_stage(
        self,
        inv_id: UUID,
        stage: str,
        status: str,
        *,
        iteration: int = 0,
        output: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        reason: str | None = None,
        checkpoint: InvestigationCheckpoint | None = None,
    ) -> None:
        now = utcnow()
        row = self.session.execute(
            select(BugInvestigationStage).where(
                BugInvestigationStage.investigation_id == inv_id,
                BugInvestigationStage.stage == stage,
                BugInvestigationStage.iteration == iteration,
            )
        ).scalar_one_or_none()
        if row is None:
            row = BugInvestigationStage(
                id=uuid4(),
                investigation_id=inv_id,
                stage=stage,
                iteration=iteration,
                status=status,
                reason=reason,
                output=output,
                metrics=metrics,
                started_at=now,
                finished_at=now,
            )
            self.session.add(row)
        else:
            row.status = status
            row.reason = reason
            row.output = output
            row.metrics = metrics
            row.finished_at = now

        if checkpoint is not None:
            inv = self.session.get(BugInvestigation, inv_id)
            if inv is not None:
                inv.checkpoint = checkpoint.model_dump(mode="json")
                inv.tokens_used = checkpoint.tokens_used
                inv.llm_calls = checkpoint.llm_calls
                inv.runner_seconds = checkpoint.runner_seconds
        self.session.commit()

    def any_stage_failed(self, inv_id: UUID) -> bool:
        cnt = self.session.scalar(
            select(func.count(BugInvestigationStage.id)).where(
                BugInvestigationStage.investigation_id == inv_id,
                BugInvestigationStage.status.in_(("FAILED", "TIMED_OUT")),
            )
        )
        return int(cnt or 0) > 0

    def list_stages(self, inv_id: UUID) -> list[BugInvestigationStage]:
        return list(
            self.session.scalars(
                select(BugInvestigationStage)
                .where(BugInvestigationStage.investigation_id == inv_id)
                .order_by(BugInvestigationStage.iteration.asc(), BugInvestigationStage.started_at.asc())
            ).all()
        )

    def upsert_hypothesis_from_finding(
        self,
        *,
        investigation_id: UUID,
        repository_id: UUID,
        raw: dict[str, Any],
    ) -> BugHypothesis:
        src_ref = raw.get("source_reference") or {}
        file_path = str(src_ref.get("file_path") or raw.get("file_path") or "unknown")
        start_line = int(src_ref.get("start_line") or raw.get("start_line") or 1)
        end_line = int(src_ref.get("end_line") or raw.get("end_line") or start_line)
        rule_id = raw.get("rule_id")
        category = str(raw.get("category") or "general")
        fam = rule_family(rule_id, category)
        sym = src_ref.get("symbol_name")
        ev_text = str(raw.get("evidence") or raw.get("description") or raw.get("title") or "")
        fp = raw.get("fingerprint") or fingerprint(repository_id, file_path, sym, fam, ev_text)
        from scanner.rule_registry import RuleRegistry
        r_prof = RuleRegistry.get_instance().get_rule_profile(rule_id, category)
        ev_hash = raw.get("evidence_hash") or evidence_hash(ev_text)

        existing = self.session.execute(
            select(BugHypothesis).where(
                BugHypothesis.investigation_id == investigation_id,
                BugHypothesis.fingerprint == fp,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        origin_raw = str(raw.get("source_type") or "STATIC").upper()
        origin = "LLM" if origin_raw == "AI" else ("MERGED" if origin_raw == "COMBINED" else "RULE")
        state = str(raw.get("verification_state") or "DETECTED")
        finding_cls = str(raw.get("finding_class") or ("HYPOTHESIS" if origin == "LLM" else "STATIC_VULN"))
        sev = str(raw.get("severity") or "MEDIUM").upper()
        conf_str = str(raw.get("confidence") or "medium").lower()
        conf_val = {"high": 0.85, "medium": 0.55, "low": 0.25}.get(conf_str, 0.55)

        hyp = BugHypothesis(
            id=uuid4(),
            investigation_id=investigation_id,
            repository_id=repository_id,
            fingerprint=fp,
            rule_family=fam,
            category=category,
            severity=sev,
            finding_class=finding_cls,
            state=state,
            claim=str(raw.get("title") or raw.get("description") or "Defect candidate")[:1000],
            file_path=file_path[:1024],
            start_line=start_line,
            end_line=end_line,
            symbol_qualname=sym[:512] if isinstance(sym, str) else None,
            confidence=conf_val,
            priority_score=raw.get("priority_score"),
            evidence_hash=ev_hash,
            origin=origin,
        )
        self.session.add(hyp)
        self.session.flush()

        dedup_k = hashlib.sha256(f"{fp}|{rule_id}|{start_line}".encode("utf-8")).hexdigest()
        ev = BugEvidence(
            id=uuid4(),
            hypothesis_id=hyp.id,
            kind="STATIC_RULE_MATCH" if origin != "LLM" else "LLM_ASSESSMENT",
            polarity="SUPPORTS" if origin != "LLM" else "NEUTRAL",
            decisive=False,
            deterministic=origin != "LLM",
            static_approximation=True,
            weight=0.5 if origin != "LLM" else 0.0,
            file_path=file_path[:1024],
            start_line=start_line,
            end_line=end_line,
            snippet=ev_text[:2000],
            producer=str(rule_id or raw.get("provenance") or "StaticAnalysis"),
            payload={
                "rule_id": rule_id,
                "precision_tier": r_prof["precision_tier"],
                "message": str(raw.get("description") or "")[:500],
            },
            dedup_key=dedup_k,
        )
        self.session.add(ev)
        self.session.commit()
        return hyp

    def list_hypotheses(self, inv_id: UUID, *, include_refuted: bool = False) -> list[BugHypothesis]:
        stmt = select(BugHypothesis).where(BugHypothesis.investigation_id == inv_id)
        if not include_refuted:
            stmt = stmt.where(BugHypothesis.state != "REFUTED")
        items = list(self.session.scalars(stmt).all())
        state_rank = {
            "VERIFIED": 0,
            "REPRODUCED": 1,
            "SUPPORTED": 2,
            "NEEDS_CONTEXT": 3,
            "DETECTED": 4,
            "INCONCLUSIVE": 5,
            "INVESTIGATING": 6,
            "REFUTED": 7,
        }
        sev_rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
        return sorted(
            items,
            key=lambda h: (
                state_rank.get(h.state, 9),
                -(int(h.priority_score) if h.priority_score is not None else 0),
                sev_rank.get((h.severity or "MEDIUM").upper(), 3),
                h.created_at,
            ),
        )

    def load_hypothesis(self, inv_id: UUID, hyp_id: UUID) -> BugHypothesis | None:
        return self.session.execute(
            select(BugHypothesis).where(
                BugHypothesis.investigation_id == inv_id,
                BugHypothesis.id == hyp_id,
            )
        ).scalar_one_or_none()

    def upsert_evidence(
        self,
        *,
        hypothesis_id: UUID,
        kind: str,
        polarity: str,
        decisive: bool,
        deterministic: bool,
        static_approximation: bool,
        weight: float,
        file_path: str | None,
        start_line: int | None,
        end_line: int | None,
        revision: str | None,
        snippet: str | None,
        producer: str,
        payload: dict[str, Any],
        dedup_key: str,
    ) -> BugEvidence:
        existing = self.session.execute(
            select(BugEvidence).where(
                BugEvidence.hypothesis_id == hypothesis_id,
                BugEvidence.dedup_key == dedup_key,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        ev = BugEvidence(
            id=uuid4(),
            hypothesis_id=hypothesis_id,
            kind=kind,
            polarity=polarity,
            decisive=decisive,
            deterministic=deterministic,
            static_approximation=static_approximation,
            weight=weight,
            file_path=file_path[:1024] if file_path else None,
            start_line=start_line,
            end_line=end_line,
            revision=revision[:64] if revision else None,
            snippet=snippet[:2000] if snippet else None,
            producer=producer[:128],
            payload=payload,
            dedup_key=dedup_key[:64],
        )
        self.session.add(ev)
        self.session.commit()
        return ev

    def list_evidence(self, hypothesis_id: UUID) -> list[BugEvidence]:
        return list(
            self.session.scalars(
                select(BugEvidence)
                .where(BugEvidence.hypothesis_id == hypothesis_id)
                .order_by(BugEvidence.created_at.asc())
            ).all()
        )

    def record_transition(
        self,
        *,
        hypothesis_id: UUID,
        from_state: str,
        to_state: str,
        rule_id: str,
        evidence_ids: list[str],
        actor: str = "engine",
    ) -> BugHypothesisTransition:
        tr = BugHypothesisTransition(
            id=uuid4(),
            hypothesis_id=hypothesis_id,
            from_state=from_state,
            to_state=to_state,
            rule_id=rule_id,
            evidence_ids=evidence_ids,
            actor=actor,
        )
        self.session.add(tr)
        self.session.flush()
        return tr

    def list_transitions(self, hypothesis_id: UUID) -> list[BugHypothesisTransition]:
        return list(
            self.session.scalars(
                select(BugHypothesisTransition)
                .where(BugHypothesisTransition.hypothesis_id == hypothesis_id)
                .order_by(BugHypothesisTransition.created_at.asc())
            ).all()
        )

    def prior_refuted_by_fingerprint(
        self,
        repository_id: UUID,
        fp: str,
        current_inv_id: UUID,
    ) -> BugHypothesis | None:
        return self.session.execute(
            select(BugHypothesis)
            .where(
                BugHypothesis.repository_id == repository_id,
                BugHypothesis.fingerprint == fp,
                BugHypothesis.investigation_id != current_inv_id,
                BugHypothesis.state == "REFUTED",
            )
            .order_by(BugHypothesis.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def counts_by_state(self, inv_id: UUID) -> dict[str, int]:
        rows = self.session.execute(
            select(BugHypothesis.state, func.count(BugHypothesis.id))
            .where(BugHypothesis.investigation_id == inv_id)
            .group_by(BugHypothesis.state)
        ).all()
        counts = {
            "VERIFIED": 0,
            "REPRODUCED": 0,
            "SUPPORTED": 0,
            "DETECTED": 0,
            "NEEDS_CONTEXT": 0,
            "INCONCLUSIVE": 0,
            "REFUTED": 0,
        }
        for state, cnt in rows:
            counts[str(state)] = int(cnt)
        return counts

    def finalize_investigation(
        self,
        inv_id: UUID,
        *,
        status: str,
        completeness: float | None = None,
        summary: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> BugInvestigation | None:
        inv = self.session.get(BugInvestigation, inv_id)
        if inv is None:
            return None
        now = utcnow()
        inv.status = status
        inv.completeness = completeness
        inv.summary = summary
        inv.error_message = error_message[:1000] if error_message else None
        inv.finished_at = now
        inv.lease_owner = None
        inv.lease_expires_at = None
        inv.current_stage = None

        run = self.session.get(AnalysisRun, inv.analysis_run_id)
        if run is not None:
            run_status = (
                AnalysisRunStatus.COMPLETED.value
                if status in ("COMPLETED", "COMPLETED_PARTIAL")
                else status
            )
            run.status = run_status if run_status in ("COMPLETED", "FAILED", "CANCELLED") else AnalysisRunStatus.COMPLETED.value
            run.completed_at = now
            run.error_message = inv.error_message
            run.result_payload = summary
        self.session.commit()
        self.session.refresh(inv)
        return inv

    def materialize_findings(self, inv_id: UUID) -> int:
        """Persist non-refuted hypotheses into AnalysisFinding linked to the parent AnalysisRun."""
        inv = self.session.get(BugInvestigation, inv_id)
        if inv is None:
            return 0
        hyps = self.list_hypotheses(inv_id, include_refuted=False)
        existing_cnt = int(
            self.session.scalar(
                select(func.count(AnalysisFinding.id)).where(
                    AnalysisFinding.analysis_run_id == inv.analysis_run_id
                )
            )
            or 0
        )
        if existing_cnt > 0:
            return existing_cnt

        written = 0
        for hyp in hyps:
            finding_id = uuid4()
            hyp.finding_id = finding_id
            af = AnalysisFinding(
                id=finding_id,
                analysis_run_id=inv.analysis_run_id,
                repository_id=inv.repository_id,
                category=hyp.category,
                severity=hyp.severity,
                title=hyp.claim[:512],
                description=hyp.claim,
                file_path=hyp.file_path,
                start_line=hyp.start_line,
                end_line=hyp.end_line,
                source_revision=inv.head_revision,
                symbol_name=hyp.symbol_qualname,
                evidence=hyp.claim,
                confidence="high" if hyp.confidence >= 0.75 else ("medium" if hyp.confidence >= 0.45 else "low"),
                source_type="AI" if hyp.origin == "LLM" else ("COMBINED" if hyp.origin == "MERGED" else "STATIC"),
                verification_state=hyp.state,
                finding_class=hyp.finding_class,
                evidence_level=legacy_evidence_level(hyp.state),
                priority_score=hyp.priority_score,
                fingerprint=hyp.fingerprint,
                finding_metadata={"investigation_id": str(inv.id), "hypothesis_id": str(hyp.id)},
            )
            self.session.add(af)
            written += 1

        run = self.session.get(AnalysisRun, inv.analysis_run_id)
        if run is not None:
            run.findings_count = written
        self.session.commit()
        return written

    def request_cancel(self, inv_id: UUID) -> BugInvestigation | None:
        inv = self.session.get(BugInvestigation, inv_id)
        if inv is None:
            return None
        if inv.status in ("COMPLETED", "COMPLETED_PARTIAL", "FAILED", "CANCELLED"):
            return inv
        if inv.status == "QUEUED":
            inv.status = "CANCELLED"
            inv.cancel_requested = True
            inv.finished_at = utcnow()
        else:
            inv.cancel_requested = True
            inv.status = "CANCEL_REQUESTED"
        self.session.commit()
        self.session.refresh(inv)
        return inv

    def request_resume(self, inv_id: UUID) -> tuple[BugInvestigation | None, list[str]]:
        inv = self.session.get(BugInvestigation, inv_id)
        if inv is None:
            return None, []
        if inv.status not in ("COMPLETED_PARTIAL", "FAILED", "CANCELLED"):
            return inv, []
        ckpt = InvestigationCheckpoint.model_validate(inv.checkpoint or {})
        all_stages = list((inv.policy or {}).get("stages") or [])
        stages_to_rerun = [s for s in all_stages if s not in ckpt.completed_stages]
        inv.status = "QUEUED"
        inv.cancel_requested = False
        inv.available_at = utcnow()
        inv.finished_at = None
        inv.error_message = None
        inv.attempts = 0
        self.session.commit()
        self.session.refresh(inv)
        return inv, stages_to_rerun

    def requeue_dead_letter(self, inv_id: UUID) -> BugInvestigation | None:
        inv = self.session.get(BugInvestigation, inv_id)
        if inv is None or inv.status != "DEAD_LETTER":
            return inv
        inv.status = "QUEUED"
        inv.attempts = 0
        inv.available_at = utcnow()
        inv.lease_owner = None
        inv.lease_expires_at = None
        inv.error_message = None
        inv.finished_at = None
        self.session.commit()
        self.session.refresh(inv)
        return inv
