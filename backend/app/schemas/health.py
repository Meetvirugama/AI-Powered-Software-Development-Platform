"""Schemas for service-health responses."""

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = "1.0.0"


class LiveHealthResponse(HealthResponse):
    commit_sha: str | None = None


class ComponentHealth(BaseModel):
    status: str  # "healthy", "degraded", "unhealthy"
    message: str | None = None


class WorkerHeartbeatSummary(BaseModel):
    worker_id: str
    commit_sha: str | None = None
    state: str = "unknown"
    heartbeat_age_s: float
    current_job_id: str | None = None
    stage: str | None = None
    job_started_at: float | None = None
    job_age_s: float | None = None


class OperationalReadinessMetrics(BaseModel):
    app_commit_sha: str | None = None
    sync_worker_heartbeat_age_s: float | None = None
    worker_liveness_ok: bool = False
    worker_progress_ok: bool = True
    worker_versions: list[str] = Field(default_factory=list)
    active_workers: list[WorkerHeartbeatSummary] = Field(default_factory=list)
    queue_depth: int | None = None
    processing_depth: int | None = None
    dead_letter_depth: int | None = None
    oldest_running_job_age_s: float | None = None
    webhook_backlog: int | None = None
    scanner_availability: dict[str, bool] = Field(default_factory=dict)
    sandbox_backend_ok: bool = True
    gvisor_verified: bool | None = None
    workflow_worker_alive: bool | None = None
    workflow_queue_depth: int | None = None
    workflow_processing_depth: int | None = None
    workflow_retry_depth: int | None = None
    workflow_dead_letter_depth: int | None = None


class ReadinessResponse(BaseModel):
    status: str  # "ready", "degraded", "not_ready"
    version: str = "1.0.0"
    database: ComponentHealth
    redis: ComponentHealth
    llm_gateway: ComponentHealth
    rag_pipeline: ComponentHealth
    services: dict[str, str]
    operations: OperationalReadinessMetrics | None = None
