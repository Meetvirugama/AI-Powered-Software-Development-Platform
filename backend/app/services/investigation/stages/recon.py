"""Stage 1: Repository Reconnaissance (`recon`) resolving files & manifests in scope."""

from __future__ import annotations

from typing import Any
from sqlalchemy import select

from app.core.config import get_settings
from app.models.repository_file import RepositoryFile
from app.services.investigation.context import InvestigationContext
from app.services.investigation.models import StageResult, StageStatus


def run_recon_sync(ctx: InvestigationContext) -> dict[str, Any]:
    """Load scoped files from indexed RepositoryFile metadata."""
    settings = get_settings()
    max_files = int(getattr(settings, "investigation_max_files", 20_000))
    scope_kind = str(ctx.scope.get("kind") or "repository")

    with ctx.session_factory() as session:
        stmt = select(RepositoryFile).where(RepositoryFile.repository_id == ctx.repository_id)
        if scope_kind == "symbol" and ctx.scope.get("path"):
            stmt = stmt.where(RepositoryFile.path == str(ctx.scope["path"]))
        elif scope_kind == "paths" and ctx.scope.get("paths"):
            prefixes = [str(p).lstrip("/") for p in ctx.scope["paths"] if p]
            rows = list(session.scalars(stmt.order_by(RepositoryFile.path).limit(max_files)).all())
            rows = [r for r in rows if any(r.path.startswith(pref) or r.path == pref for pref in prefixes)]
        else:
            rows = list(session.scalars(stmt.order_by(RepositoryFile.path).limit(min(max_files, 500))).all())

        if scope_kind == "symbol" and ctx.scope.get("path"):
            rows = list(session.scalars(stmt).all())

        file_entries = [
            {
                "id": str(r.id),
                "path": r.path,
                "language": r.language or "text",
                "line_count": int(r.line_count or 0),
                "size_bytes": int(r.size_bytes or 0),
            }
            for r in rows
        ]
        manifests = [
            f["path"]
            for f in file_entries
            if f["path"].rsplit("/", 1)[-1].lower()
            in {"requirements.txt", "pyproject.toml", "package.json", "package-lock.json", "poetry.lock"}
        ]
        recon_payload = {
            "scope_kind": scope_kind,
            "file_count": len(file_entries),
            "files": file_entries,
            "manifests": manifests,
            "head_revision": ctx.head_revision,
        }
        return recon_payload


async def run_recon_stage(ctx: InvestigationContext) -> StageResult:
    """Resolve repository files in scope asynchronously via worker thread DB session."""
    import asyncio
    from app.models.bug_investigation import BugInvestigation

    recon_payload = await asyncio.to_thread(run_recon_sync, ctx)
    ctx.recon_data = recon_payload

    def _save_recon() -> None:
        with ctx.session_factory() as session:
            inv = session.get(BugInvestigation, ctx.investigation_id)
            if inv is not None:
                inv.recon = recon_payload
                session.commit()

    await asyncio.to_thread(_save_recon)
    return StageResult(
        status=StageStatus.SUCCEEDED,
        output={"file_count": recon_payload["file_count"], "manifests": len(recon_payload["manifests"])},
        metrics={"files_scanned": recon_payload["file_count"]},
    )
