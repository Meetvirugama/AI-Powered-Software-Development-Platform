"""Grounding validator tests."""

from __future__ import annotations

from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import uuid4
import pytest
from ai.schemas.output import RepositoryAnswer
from ai.schemas.output import SourceReference
from ai.schemas.grounding import (
    GroundingResult,
    GroundingValidator,
    _EvidenceIndex,
    citation_paths_match,
    is_unsafe_citation_path,
    normalize_citation_path,
    spans_overlap,
)

from types import SimpleNamespace


# Unit tests for Dev Day 3 — GroundingValidator.

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _source(file: str, start: int = 1, end: int = 10, symbol: str | None = None) -> SourceReference:
    return SourceReference(file=file, start_line=start, end_line=end, symbol=symbol)


def _answer(sources: list[SourceReference], confidence: str = "high") -> RepositoryAnswer:
    return RepositoryAnswer(
        answer="Authentication is handled in auth.py",
        sources=sources,
        confidence=confidence,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Fixture — GroundingValidator with a fake DB session
# ---------------------------------------------------------------------------

@pytest.fixture()
def repo_id():
    return uuid4()


def _make_validator_with_mock_check(grounding_results: list[GroundingResult]) -> GroundingValidator:
    """
    Build a GroundingValidator whose _check_source is mocked to return
    the given GroundingResult objects in order.
    """
    validator = GroundingValidator(db_session=MagicMock())  # non-None db triggers real path
    # Mock the internal _check_source to return our canned results
    call_iter = iter(grounding_results)
    validator._check_source = AsyncMock(side_effect=lambda src, repo_id: next(call_iter))
    return validator


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestCitationPathAndSpanPrimitives:
    def test_normalize_citation_path_handles_separators_and_redundant_segments(self):
        assert normalize_citation_path("./src//auth/./service.py") == "src/auth/service.py"
        assert normalize_citation_path("src\\auth\\service.py") == "src/auth/service.py"
        assert normalize_citation_path("  src/auth/service.py  ") == "src/auth/service.py"
        assert normalize_citation_path("./") == ""
        assert normalize_citation_path(None) == ""

    def test_is_unsafe_citation_path_detects_traversal_and_absolute_paths(self):
        assert is_unsafe_citation_path("../secret.py") is True
        assert is_unsafe_citation_path("src/../../etc/passwd") is True
        assert is_unsafe_citation_path("/etc/passwd") is True
        assert is_unsafe_citation_path("\\Windows\\System32\\cmd.exe") is True
        assert is_unsafe_citation_path("C:\\secret\\file.py") is True
        assert is_unsafe_citation_path("./src/auth.py") is False
        assert is_unsafe_citation_path("src/auth..py") is False

    def test_citation_paths_match_respects_segment_boundaries(self):
        assert citation_paths_match("src/auth.py", "src/auth.py") is True
        assert citation_paths_match("my-repo/src/auth.py", "src/auth.py") is True
        assert citation_paths_match("__init__.py", "src/__init__.py") is True
        assert citation_paths_match("init.py", "src/__init__.py") is False
        assert citation_paths_match("", "src/auth.py") is False

    def test_spans_overlap_inclusive_interval_semantics(self):
        assert spans_overlap(5, 10, 1, 15) is True
        assert spans_overlap(1, 15, 1, 15) is True
        assert spans_overlap(10, 20, 1, 15) is True
        assert spans_overlap(15, 25, 1, 15) is True
        assert spans_overlap(16, 25, 1, 15) is False
        assert spans_overlap(1, 5, 6, 15) is False
        assert spans_overlap(0, 5, 1, 15) is False
        assert spans_overlap(10, 5, 1, 15) is False

    def test_evidence_index_handles_multiple_chunks_and_equivalent_paths(self):
        chunks = [
            SimpleNamespace(file_path=".\\src\\auth.py", start_line=1, end_line=15),
            SimpleNamespace(file_path="src//auth.py", start_line=40, end_line=60),
            SimpleNamespace(file_path="src/models.py", start_line=10, end_line=20),
        ]
        index = _EvidenceIndex.from_chunks(chunks)

        assert index.match("src/auth.py", 5, 10)[:2] == (True, True)
        assert index.match("src/auth.py", 45, 55)[:2] == (True, True)
        assert index.match("src/auth.py", 20, 35)[:2] == (True, False)
        assert index.match("src/other.py", 1, 10)[:2] == (False, False)


class TestGroundingValidator:

    @pytest.mark.asyncio
    async def test_empty_sources_completed_answer_fails_closed(self, repo_id):
        """Completed answer with no sources fails closed instead of passing unsupported prose."""
        validator = GroundingValidator()  # no db needed
        answer = _answer(sources=[])

        result = await validator.validate_sources(answer, repo_id)

        assert result.answer != answer.answer
        assert result.sources == []
        assert result.confidence == "low"
        assert result.status == "no_match"

    @pytest.mark.asyncio
    async def test_all_sources_grounded_kept(self, repo_id):
        """All sources exist and have valid line ranges — all kept, confidence unchanged."""
        src1 = _source("src/auth.py", 1, 20)
        src2 = _source("src/models.py", 5, 30)

        results = [
            GroundingResult(source=src1, grounded=True, reason="ok"),
            GroundingResult(source=src2, grounded=True, reason="ok"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([src1, src2], confidence="high")

        result = await validator.validate_sources(answer, repo_id)

        assert len(result.sources) == 2
        assert result.confidence == "high"

    @pytest.mark.asyncio
    async def test_file_not_found_source_removed(self, repo_id):
        """A source citing a non-existent file is removed from the answer."""
        real_src = _source("src/auth.py", 1, 20)
        fake_src = _source("src/does_not_exist.py", 5, 10)

        results = [
            GroundingResult(source=real_src, grounded=True, reason="ok"),
            GroundingResult(source=fake_src, grounded=False, reason="file_not_found"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([real_src, fake_src], confidence="high")

        result = await validator.validate_sources(answer, repo_id)

        assert len(result.sources) == 1
        assert result.sources[0].file == "src/auth.py"

    @pytest.mark.asyncio
    async def test_line_range_beyond_file_length_removed(self, repo_id):
        """A source with end_line > file.line_count is removed."""
        valid_src = _source("src/auth.py", 1, 20)
        bad_range_src = _source("src/auth.py", 100, 999)  # file only has 50 lines

        results = [
            GroundingResult(source=valid_src, grounded=True, reason="ok"),
            GroundingResult(source=bad_range_src, grounded=False, reason="line_range_invalid"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([valid_src, bad_range_src])

        result = await validator.validate_sources(answer, repo_id)

        assert len(result.sources) == 1
        assert result.sources[0].start_line == 1

    @pytest.mark.asyncio
    async def test_majority_ungrounded_downgrades_confidence_to_low(self, repo_id):
        """More than 50% ungrounded sources → confidence downgraded to 'low'."""
        src1 = _source("real.py")
        src2 = _source("fake1.py")
        src3 = _source("fake2.py")

        results = [
            GroundingResult(source=src1, grounded=True, reason="ok"),
            GroundingResult(source=src2, grounded=False, reason="file_not_found"),
            GroundingResult(source=src3, grounded=False, reason="file_not_found"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([src1, src2, src3], confidence="high")

        result = await validator.validate_sources(answer, repo_id)

        assert result.confidence == "low", (
            "Confidence must be downgraded to 'low' when >50% of citations are ungrounded."
        )
        assert len(result.sources) == 1

    @pytest.mark.asyncio
    async def test_minority_ungrounded_keeps_original_confidence(self, repo_id):
        """50% or fewer ungrounded sources → original confidence kept."""
        src1 = _source("real1.py")
        src2 = _source("real2.py")
        src3 = _source("fake.py")

        results = [
            GroundingResult(source=src1, grounded=True, reason="ok"),
            GroundingResult(source=src2, grounded=True, reason="ok"),
            GroundingResult(source=src3, grounded=False, reason="file_not_found"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([src1, src2, src3], confidence="medium")

        result = await validator.validate_sources(answer, repo_id)

        # 1/3 ≈ 33% ungrounded — below the 50% threshold
        assert result.confidence == "medium"
        assert len(result.sources) == 2

    @pytest.mark.asyncio
    async def test_original_answer_not_mutated(self, repo_id):
        """validate_sources must return a NEW RepositoryAnswer, not mutate the original."""
        src1 = _source("real.py")
        src2 = _source("fake.py")

        results = [
            GroundingResult(source=src1, grounded=True, reason="ok"),
            GroundingResult(source=src2, grounded=False, reason="file_not_found"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([src1, src2], confidence="high")
        original_source_count = len(answer.sources)

        result = await validator.validate_sources(answer, repo_id)

        # Original must not be modified
        assert len(answer.sources) == original_source_count, (
            "validate_sources must not mutate the original RepositoryAnswer."
        )
        assert result is not answer

    @pytest.mark.asyncio
    async def test_all_sources_ungrounded_returns_empty_low(self, repo_id):
        """All sources hallucinated → empty sources list + confidence='low'."""
        src1 = _source("hallucinated1.py")
        src2 = _source("hallucinated2.py")

        results = [
            GroundingResult(source=src1, grounded=False, reason="file_not_found"),
            GroundingResult(source=src2, grounded=False, reason="file_not_found"),
        ]
        validator = _make_validator_with_mock_check(results)
        answer = _answer([src1, src2], confidence="high")

        result = await validator.validate_sources(answer, repo_id)

        assert result.sources == []
        assert result.confidence == "low"
        assert result.status == "no_match"
        assert result.answer != answer.answer


# Unit tests for Dev Day 4 — GroundingValidator DB integration.

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _db_source(file: str, start: int = 1, end: int = 10, symbol: str | None = None) -> SourceReference:
    return SourceReference(file=file, start_line=start, end_line=end, symbol=symbol)


def _db_answer(sources: list[SourceReference], confidence: str = "high") -> RepositoryAnswer:
    return RepositoryAnswer(
        answer="Authentication is handled in auth.py",
        sources=sources,
        confidence=confidence,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def db_repo_id():
    return uuid4()


@pytest.fixture()
def grounding_db_session():
    # A fake SQLAlchemy Session
    return MagicMock()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@patch("app.repositories.repository_files.get_file_by_path")
async def test_hallucinated_file_is_removed_from_sources(mock_get_file, db_repo_id, grounding_db_session):
    """
    Test Day 4 Check 1:
    If the LLM cites a file that doesn't exist in Om's DB, it is removed.
    """
    # Arrange: The database returns None (file not found)
    mock_get_file.return_value = None

    validator = GroundingValidator(db_session=grounding_db_session)
    hallucinated_source = _db_source("src/auth/fake_file.py")
    answer = _db_answer([hallucinated_source])

    # Act
    result = await validator.validate_sources(answer, db_repo_id)

    # Assert
    assert len(result.sources) == 0  # The fake citation was deleted!
    assert result.confidence == "low"  # 100% of citations were fake, so confidence drops

    # Verify we actually called Om's function
    mock_get_file.assert_called_once_with(
        db=grounding_db_session,
        repository_id=db_repo_id,
        path="src/auth/fake_file.py"
    )

@pytest.mark.asyncio
@patch("app.repositories.repository_files.get_file_by_path")
async def test_hallucinated_line_range_is_removed_from_sources(mock_get_file, db_repo_id, grounding_db_session):
    """
    Test Day 4 Check 2:
    If the LLM cites lines 40-50, but the file only has 35 lines, it is removed.
    """
    # Arrange: The database returns a file with only 35 lines
    mock_get_file.return_value = SimpleNamespace(line_count=35)

    validator = GroundingValidator(db_session=grounding_db_session)

    # The LLM hallucinates that the answer is on lines 40-50
    hallucinated_source = _db_source("src/auth/service.py", start=40, end=50)
    answer = _db_answer([hallucinated_source])

    # Act
    result = await validator.validate_sources(answer, db_repo_id)

    # Assert
    assert len(result.sources) == 0  # The fake citation was deleted!
    assert result.confidence == "low"


@pytest.mark.asyncio
@patch("app.repositories.repository_files.get_file_by_path")
async def test_database_error_fails_closed_and_downgrades(mock_get_file, db_repo_id, grounding_db_session):
    """
    Critical requirement: When database access fails with an exception,
    the citation must NOT be accepted as verified. It must fail closed and downgrade to low.
    """
    mock_get_file.side_effect = RuntimeError("Database connection pool exhausted")
    validator = GroundingValidator(db_session=grounding_db_session)
    source = _db_source("src/auth/service.py", start=1, end=10)
    answer = _db_answer([source], confidence="high")

    result = await validator.validate_sources(answer, db_repo_id)

    assert len(result.sources) == 0, "Unverified citation must be removed when DB access fails"
    assert result.confidence == "low", "Confidence must be downgraded to low on DB failure"


@pytest.mark.asyncio
async def test_no_db_session_fails_closed_and_downgrades(db_repo_id):
    """
    When GroundingValidator is constructed with no DB session, citations cannot
    be verified and must be rejected rather than passed through as verified.
    """
    validator = GroundingValidator(db_session=None)
    source = _db_source("src/auth/service.py", start=1, end=10)
    answer = _db_answer([source], confidence="high")

    result = await validator.validate_sources(answer, db_repo_id)

    assert len(result.sources) == 0, "Citations must not pass through without DB verification"
    assert result.confidence == "low"


@pytest.mark.asyncio
async def test_path_traversal_citation_rejected(db_repo_id, grounding_db_session):
    """Citations containing path traversal ('..') or absolute paths are rejected."""
    validator = GroundingValidator(db_session=grounding_db_session)
    source = _db_source("../../etc/passwd", start=1, end=5)
    answer = _db_answer([source], confidence="high")

    result = await validator.validate_sources(answer, db_repo_id)

    assert len(result.sources) == 0
    assert result.confidence == "low"


@pytest.mark.asyncio
async def test_inverted_line_range_citation_rejected(db_repo_id, grounding_db_session):
    """Citations with start_line > end_line are rejected."""
    validator = GroundingValidator(db_session=grounding_db_session)
    source = _db_source("src/auth/service.py", start=25, end=10)
    answer = _db_answer([source], confidence="high")

    result = await validator.validate_sources(answer, db_repo_id)

    assert len(result.sources) == 0
    assert result.confidence == "low"



def _chunk(file_path: str, start_line: int, end_line: int, metadata: dict | None = None):
    return SimpleNamespace(
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        metadata=metadata,
    )


class TestChunkSpanValidation:
    @pytest.mark.asyncio
    async def test_citation_contained_and_exact_boundary_accepted(self, db_repo_id, grounding_db_session):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 15)]
        contained = _db_source("src/auth.py", start=5, end=10)
        exact = _db_source("src/auth.py", start=1, end=15)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            res_contained = await validator.validate_citation(contained, db_repo_id, retrieved_chunks=chunks)
            res_exact = await validator.validate_citation(exact, db_repo_id, retrieved_chunks=chunks)

        assert res_contained.grounded is True
        assert res_exact.grounded is True

    @pytest.mark.asyncio
    async def test_citation_partially_overlapping_chunk_accepted_under_overlap_rule(
        self, db_repo_id, grounding_db_session
    ):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 15)]
        partial = _db_source("src/auth.py", start=10, end=20)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            res = await validator.validate_citation(partial, db_repo_id, retrieved_chunks=chunks)

        assert res.grounded is True

    @pytest.mark.asyncio
    async def test_citation_outside_retrieved_span_but_inside_file_rejected(
        self, db_repo_id, grounding_db_session
    ):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 15)]
        spoofed = _db_source("src/auth.py", start=40, end=45)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            res = await validator.validate_citation(spoofed, db_repo_id, retrieved_chunks=chunks)

        assert res.grounded is False
        assert res.reason == "line_range_not_in_retrieved_context"

    @pytest.mark.asyncio
    async def test_citation_outside_full_file_rejected(self, db_repo_id, grounding_db_session):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 15)]
        beyond_file = _db_source("src/auth.py", start=10, end=120)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=50)):
            res = await validator.validate_citation(beyond_file, db_repo_id, retrieved_chunks=chunks)

        assert res.grounded is False
        assert res.reason == "line_range_invalid"

    @pytest.mark.asyncio
    async def test_citation_incorrect_path_rejected(self, db_repo_id, grounding_db_session):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 15)]
        wrong_file = _db_source("src/other.py", start=1, end=10)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            res = await validator.validate_citation(wrong_file, db_repo_id, retrieved_chunks=chunks)

        assert res.grounded is False
        assert res.reason == "not_in_retrieved_context"

    @pytest.mark.asyncio
    async def test_citation_with_equivalent_normalized_paths_accepted(self, db_repo_id, grounding_db_session):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth/service.py", 1, 20)]
        variants = [
            _db_source("./src//auth/./service.py", start=5, end=10),
            _db_source("src\\auth\\service.py", start=5, end=10),
            _db_source("my-repo/src/auth/service.py", start=5, end=10),
        ]

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            results = await validator.validate_answer(
                db_repo_id, _db_answer(variants), retrieved_chunks=chunks
            )

        assert all(r.grounded for r in results)

    @pytest.mark.asyncio
    async def test_multiple_chunks_same_file_and_adjacent_span(self, db_repo_id, grounding_db_session):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [
            _chunk("src/auth.py", 1, 15),
            _chunk("src/auth.py", 16, 30),
            _chunk("src/auth.py", 60, 80),
        ]
        in_first = _db_source("src/auth.py", start=2, end=8)
        in_third = _db_source("src/auth.py", start=65, end=75)
        spanning_adjacent = _db_source("src/auth.py", start=12, end=20)
        in_gap = _db_source("src/auth.py", start=35, end=50)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            results = await validator.validate_answer(
                db_repo_id,
                _db_answer([in_first, in_third, spanning_adjacent, in_gap]),
                retrieved_chunks=chunks,
            )

        assert [r.grounded for r in results] == [True, True, True, False]
        assert results[3].reason == "line_range_not_in_retrieved_context"

    @pytest.mark.asyncio
    async def test_mixed_valid_and_invalid_citations_filtered_independently(
        self, db_repo_id, grounding_db_session
    ):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 15), _chunk("src/models.py", 10, 30)]
        valid_src = _db_source("src/auth.py", start=3, end=12)
        bad_span = _db_source("src/auth.py", start=40, end=50)
        bad_path = _db_source("src/routes.py", start=1, end=5)
        answer = _db_answer([valid_src, bad_span, bad_path], confidence="high")

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            validated = await validator.validate_sources(answer, db_repo_id, retrieved_chunks=chunks)

        assert validated.sources == [valid_src]
        assert validated.confidence == "low"

    @pytest.mark.asyncio
    async def test_github_fallback_chunk_also_enforces_span_overlap(self, db_repo_id, grounding_db_session):
        validator = GroundingValidator(db_session=grounding_db_session)
        gh_chunk = _chunk(
            "src/unindexed.py",
            1,
            15,
            metadata={"retrieval_source": "github_fallback", "total_file_lines": 80},
        )
        valid_gh = _db_source("src/unindexed.py", start=5, end=12)
        spoof_gh = _db_source("src/unindexed.py", start=40, end=50)

        with patch("app.repositories.repository_files.get_file_by_path", return_value=None):
            res_ok = await validator.validate_citation(valid_gh, db_repo_id, retrieved_chunks=[gh_chunk])
            res_bad = await validator.validate_citation(spoof_gh, db_repo_id, retrieved_chunks=[gh_chunk])

        assert res_ok.grounded is True
        assert res_ok.reason == "ok_github_fallback"
        assert res_bad.grounded is False
        assert res_bad.reason == "line_range_not_in_retrieved_context"



class TestFailClosedPolicy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        ["no_match", "index_not_ready", "retrieval_degraded", "invalid_output", "timeout"],
    )
    async def test_deterministic_non_completed_no_evidence_responses_preserved(self, repo_id, status):
        validator = GroundingValidator()
        answer = RepositoryAnswer(
            answer="Deterministic system no-evidence response.",
            sources=[],
            confidence="low",
            status=status,
            agent_metadata={"mode": "agentic"},
        )

        result = await validator.validate_sources(answer, repo_id)

        assert result.answer == answer.answer
        assert result.sources == []
        assert result.confidence == "low"
        assert result.status == status
        assert result.agent_metadata == {"mode": "agentic"}

    @pytest.mark.asyncio
    async def test_all_citations_outside_retrieved_span_discard_prose_and_fail_closed(
        self, db_repo_id, grounding_db_session
    ):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 10)]
        answer = RepositoryAnswer(
            answer="The verify_token function sets up RS256 verification on lines 40-50.",
            sources=[_db_source("src/auth.py", start=40, end=50)],
            confidence="high",
            status="completed",
        )

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            result = await validator.validate_sources(answer, db_repo_id, retrieved_chunks=chunks)

        assert result.sources == []
        assert result.confidence == "low"
        assert result.status == "no_match"
        assert "verify_token" not in result.answer

    @pytest.mark.asyncio
    async def test_missing_repository_fails_closed_for_completed_answer(self, db_repo_id):
        validator = GroundingValidator(db_session=None)
        validator._db = object()  # non-Mock object whose _repository_exists returns False
        answer = RepositoryAnswer(
            answer="Claimed repository code behavior.",
            sources=[_db_source("src/auth.py", start=1, end=10)],
            confidence="high",
            status="completed",
        )

        result = await validator.validate_sources(answer, db_repo_id)

        assert result.sources == []
        assert result.confidence == "low"
        assert result.status == "no_match"
        assert "Claimed repository code behavior" not in result.answer

    @pytest.mark.asyncio
    async def test_mixed_valid_and_invalid_citations_keeps_completed_answer_and_valid_sources(
        self, db_repo_id, grounding_db_session
    ):
        validator = GroundingValidator(db_session=grounding_db_session)
        chunks = [_chunk("src/auth.py", 1, 20)]
        valid = _db_source("src/auth.py", start=5, end=15)
        invalid = _db_source("src/auth.py", start=40, end=50)
        answer = RepositoryAnswer(
            answer="Authentication logic is in src/auth.py.",
            sources=[valid, invalid],
            confidence="high",
            status="completed",
        )

        with patch("app.repositories.repository_files.get_file_by_path", return_value=SimpleNamespace(line_count=100)):
            result = await validator.validate_sources(answer, db_repo_id, retrieved_chunks=chunks)

        assert result.status == "completed"
        assert result.sources == [valid]
        assert result.confidence == "medium"
        assert result.answer == answer.answer
