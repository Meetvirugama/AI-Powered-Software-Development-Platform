"""Hypothesis Engine: deterministic oracle templates + grounded optional LLM enrichment (§7.4)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from ai.llm.schemas import LLMRequest, Message
from ai.schemas.prompt_builder import _fence
from ai.services.bug_detection_engine import _quote_matches_source_lines
from app.repositories.investigation_repository import InvestigationRepository
from app.services.investigation.fingerprints import fingerprint, rule_family
from app.services.investigation.llm_policy import LLMBudgetGuard
from app.services.investigation.models import StageResult, StageStatus
from scanner.rule_registry import RuleRegistry

logger = logging.getLogger(__name__)

_DEFAULT_PLAN = [
    "collect_guards",
    "trace_callers",
    "run_existing_tests",
    "synthesize_reproduction",
    "differential_confirm",
]


@dataclass
class OracleSpec:
    kind: str  # EXCEPTION | SINK_CAPTURE | RETURN_PREDICATE | STATE_PREDICATE | NONE
    exception_types: list[str] = field(default_factory=list)
    sink: str | None = None
    tainted_marker: str | None = None
    predicate: str | None = None
    target_file: str = ""
    target_symbol: str | None = None
    target_lines: tuple[int, int] = (0, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "exception_types": self.exception_types,
            "sink": self.sink,
            "tainted_marker": self.tainted_marker,
            "predicate": self.predicate,
            "target_file": self.target_file,
            "target_symbol": self.target_symbol,
            "target_lines": list(self.target_lines),
        }


class _LLMOracleModel(BaseModel):
    kind: str = "EXCEPTION"
    exception_types: list[str] = Field(default_factory=list)


class LLMHypothesisItem(BaseModel):
    claim: str = Field(..., min_length=5, max_length=300)
    category: str = Field(default="logic_error")
    file_path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    quoted_code: str = Field(..., min_length=1)
    trigger_conditions: list[str] = Field(default_factory=list)
    oracle: _LLMOracleModel = Field(default_factory=_LLMOracleModel)
    counter_checks: list[str] = Field(default_factory=list)


class LLMHypothesisEnvelope(BaseModel):
    hypotheses: list[LLMHypothesisItem] = Field(default_factory=list)


def _build_deterministic_oracle(hyp: Any, registry: RuleRegistry) -> OracleSpec:
    prof = registry.get_rule_profile(hyp.rule_family, hyp.category)
    okind = prof["oracle_kind"]
    fam = (hyp.rule_family or "").lower()
    excs: list[str] = []
    sink: str | None = None
    if okind == "EXCEPTION":
        if "null" in fam or "none" in fam:
            excs = ["AttributeError", "TypeError"]
        elif "off_by_one" in fam or "boundary" in fam:
            excs = ["IndexError"]
        else:
            excs = ["Exception"]
    elif okind == "SINK_CAPTURE":
        sink = fam
    return OracleSpec(
        kind=okind,
        exception_types=excs,
        sink=sink,
        target_file=hyp.file_path,
        target_symbol=hyp.symbol_qualname,
        target_lines=(int(hyp.start_line), int(hyp.end_line)),
    )


class HypothesisEngine:
    """Attaches deterministic oracles/plans and runs grounded LLM enrichment when permitted."""

    def __init__(self, llm_guard: LLMBudgetGuard | None = None) -> None:
        self.llm_guard = llm_guard

    async def run(self, ctx: Any, policy: Any) -> StageResult:
        registry = RuleRegistry.get_instance()

        def _enrich_oracles() -> tuple[int, list[dict[str, Any]], dict[str, str]]:
            from app.models.code_chunk import CodeChunk
            from app.models.repository_file import RepositoryFile
            from indexer.chunker import reconstruct_file_from_chunks
            from sqlalchemy import select

            llm_candidates: list[dict[str, Any]] = []
            file_texts: dict[str, str] = {}

            with ctx.session_factory() as session:
                inv_repo = InvestigationRepository(session)
                hyps = inv_repo.list_hypotheses(ctx.investigation_id, include_refuted=True)
                for hyp in hyps:
                    oracle = _build_deterministic_oracle(hyp, registry)
                    hyp.oracle = oracle.to_dict()
                    hyp.plan = {"steps": list(_DEFAULT_PLAN)}

                    # V-12: check prior REFUTED with identical evidence_hash vs code change
                    prior = inv_repo.prior_refuted_by_fingerprint(ctx.repository_id, hyp.fingerprint, ctx.investigation_id)
                    if prior is not None and prior.evidence_hash and prior.evidence_hash == hyp.evidence_hash:
                        inv_repo.upsert_evidence(
                            hypothesis_id=hyp.id,
                            kind="HUMAN_FEEDBACK",
                            polarity="CONTRADICTS",
                            decisive=True,
                            deterministic=True,
                            static_approximation=True,
                            weight=0.0,
                            file_path=hyp.file_path,
                            start_line=hyp.start_line,
                            end_line=hyp.end_line,
                            revision=ctx.head_revision,
                            snippet=None,
                            producer="PriorRunRefutation",
                            payload={"verdict": "FALSE_POSITIVE", "carried_from": str(prior.id)},
                            dedup_key=f"prior-refute-{prior.id}",
                        )

                    needs_llm = oracle.kind == "NONE" or (hyp.category or "").lower() in ("logic_error", "race_condition")
                    if needs_llm and len(llm_candidates) < 5:
                        llm_candidates.append(
                            {
                                "id": str(hyp.id),
                                "claim": hyp.claim,
                                "file_path": hyp.file_path,
                                "start_line": hyp.start_line,
                                "end_line": hyp.end_line,
                                "category": hyp.category,
                            }
                        )
                        if hyp.file_path not in file_texts:
                            f_rec = session.execute(
                                select(RepositoryFile).where(
                                    RepositoryFile.repository_id == ctx.repository_id,
                                    RepositoryFile.path == hyp.file_path,
                                )
                            ).scalar_one_or_none()
                            if f_rec is not None:
                                chunks = list(
                                    session.scalars(
                                        select(CodeChunk).where(CodeChunk.file_id == f_rec.id).order_by(CodeChunk.start_line)
                                    ).all()
                                )
                                file_texts[hyp.file_path] = reconstruct_file_from_chunks(chunks) if chunks else ""
                session.commit()
                return len(hyps), llm_candidates, file_texts

        total_hyps, unresolved, file_texts = await asyncio.to_thread(_enrich_oracles)
        metrics: dict[str, int] = {"hypotheses": total_hyps, "llm_added": 0, "llm_rejected": 0}

        if policy.llm_enabled and self.llm_guard is not None and unresolved and file_texts:
            from app.core.config import get_settings

            first_path = next(iter(file_texts))
            raw_text = file_texts[first_path]
            numbered = "\n".join(f"{i:>5}| {ln}" for i, ln in enumerate(raw_text.splitlines()[:120], start=1))
            fenced_ctx = _fence(numbered)
            prompt = (
                "Return JSON {hypotheses: [{claim, category, file_path, start_line, end_line, quoted_code, "
                "trigger_conditions, oracle, counter_checks}]}. Use exact quoted_code from numbered lines.\n"
                f"File: {first_path}\n{fenced_ctx}\nUnresolved: {json.dumps(unresolved[:3])}"
            )
            req = LLMRequest(
                model=get_settings().active_chat_model,
                messages=[
                    Message(role="system", content="You output strict JSON bug hypotheses with exact quoted_code."),
                    Message(role="user", content=prompt),
                ],
                temperature=0.0,
                max_tokens=1200,
            )
            llm_res = await self.llm_guard.call(stage="hypotheses", request=req, est_tokens=900, ctx=ctx)
            if llm_res.status != "OK" or llm_res.response is None:
                ctx.scanner_notes.append(f"LLM hypothesis enrichment skipped: {llm_res.reason or llm_res.status}")
            else:
                try:
                    raw_json = (
                        llm_res.response.parse_json()
                        if hasattr(llm_res.response, "parse_json")
                        else json.loads(llm_res.response.content)
                    )
                    env = LLMHypothesisEnvelope.model_validate(raw_json)
                except Exception as exc:  # noqa: BLE001
                    metrics["llm_rejected"] += 1
                    ctx.scanner_notes.append(f"LLM hypothesis payload discarded (invalid schema): {exc}")
                else:
                    accepted: list[LLMHypothesisItem] = []
                    for item in env.hypotheses:
                        ftext = file_texts.get(item.file_path, "")
                        if not _quote_matches_source_lines(
                            item.quoted_code,
                            ftext,
                            start_line=item.start_line,
                            end_line=item.end_line,
                            base_line=1,
                        ):
                            metrics["llm_rejected"] += 1
                            continue
                        accepted.append(item)

                    if accepted:
                        def _persist_llm() -> int:
                            added = 0
                            with ctx.session_factory() as session:
                                inv_repo = InvestigationRepository(session)
                                for item in accepted:
                                    rf = rule_family("LLM", item.category)
                                    fp = fingerprint(ctx.repository_id, item.file_path, None, rf, item.quoted_code)
                                    hyp = inv_repo.upsert_hypothesis_from_finding(
                                        investigation_id=ctx.investigation_id,
                                        repository_id=ctx.repository_id,
                                        raw={
                                            "rule_id": "LLM",
                                            "category": item.category,
                                            "severity": "MEDIUM",
                                            "title": item.claim,
                                            "evidence": item.quoted_code,
                                            "source_type": "AI",
                                            "finding_class": "HYPOTHESIS",
                                            "file_path": item.file_path,
                                            "start_line": item.start_line,
                                            "end_line": item.end_line,
                                            "fingerprint": fp,
                                        },
                                    )
                                    hyp.oracle = OracleSpec(
                                        kind=item.oracle.kind,
                                        exception_types=item.oracle.exception_types,
                                        target_file=item.file_path,
                                        target_lines=(item.start_line, item.end_line),
                                    ).to_dict()
                                    hyp.plan = {"steps": list(_DEFAULT_PLAN)}
                                    added += 1
                                session.commit()
                            return added

                        metrics["llm_added"] = await asyncio.to_thread(_persist_llm)

        return StageResult(status=StageStatus.SUCCEEDED, output=metrics, metrics=metrics)
