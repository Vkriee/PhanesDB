# @role: 跨图集多话系列自动关联引擎包入口，导出分桶器、LLM 关联器与任务调度器
"""跨图集多话系列自动关联引擎（粗分桶、LLM 严格关联、异步任务调度）。"""

from __future__ import annotations

from .bucketer import (
    BucketingResult,
    CandidateBucket,
    ExistingSeriesSummary,
    WorkTextProfile,
    build_candidate_buckets,
    build_work_text_profile,
    normalize_series_title_core,
)
from .job_manager import (
    SeriesAutoLinkConflictError,
    SeriesAutoLinkJobManager,
    SeriesAutoLinkJobState,
)
from .llm_linker import (
    AppendSeriesDecision,
    BucketLinkResult,
    BucketValidationError,
    NewSeriesDecision,
    ValidatedBucketPlan,
    link_bucket,
    validate_linker_output,
)

__all__ = [
    "AppendSeriesDecision",
    "BucketLinkResult",
    "BucketValidationError",
    "BucketingResult",
    "CandidateBucket",
    "ExistingSeriesSummary",
    "NewSeriesDecision",
    "SeriesAutoLinkConflictError",
    "SeriesAutoLinkJobManager",
    "SeriesAutoLinkJobState",
    "ValidatedBucketPlan",
    "WorkTextProfile",
    "build_candidate_buckets",
    "build_work_text_profile",
    "link_bucket",
    "normalize_series_title_core",
    "validate_linker_output",
]
