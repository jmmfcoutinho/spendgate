"""What each way to end says about the deployment (ADR-0043): total, and never by accident."""

import pytest

from spendgate.core.failures import AttemptError, StopReason
from spendgate.core.outcomes import Outcome
from spendgate.core.verdicts import (
    ATTEMPT_VERDICTS,
    Verdict,
    of_answer,
    of_error,
    of_status,
    of_stream,
)


def test_every_attempt_error_has_a_verdict() -> None:
    assert set(ATTEMPT_VERDICTS) == set(AttemptError)


def test_t_brk_02_only_our_own_and_the_callers_causes_are_silent() -> None:
    silent = {code for code, verdict in ATTEMPT_VERDICTS.items() if verdict is Verdict.SILENT}
    assert silent == {
        AttemptError.POOL_TIMEOUT, AttemptError.RESPONSE_TOO_LARGE,
        AttemptError.STREAM_LIMIT_EXCEEDED, AttemptError.RELAY_ERROR, AttemptError.ADAPTER_ERROR,
    }  # fmt: skip
    assert Verdict.WORKING not in ATTEMPT_VERDICTS.values()  # an error is never good news


@pytest.mark.parametrize("status", range(100, 600))
def test_a_status_counts_only_when_it_would_fail_for_every_caller(status: int) -> None:
    broken = status < 200 or 300 <= status < 400 or status >= 500 or status in {401, 408}
    assert of_status(status) is (Verdict.BROKEN if broken else Verdict.WORKING)
    for loose in (False, True):
        assert of_answer(status, deployment_fault=True, by_code_only=loose) is Verdict.BROKEN
        alone = of_answer(status, deployment_fault=False, by_code_only=loose)
        assert alone is (Verdict.WORKING if loose and status == 401 else of_status(status))


def test_t_prv_01_a_401_by_code_only_counts_by_its_code_alone() -> None:
    assert of_status(401, by_code_only=True) is Verdict.WORKING
    assert of_answer(401, deployment_fault=False, by_code_only=True) is Verdict.WORKING
    assert of_answer(401, deployment_fault=True, by_code_only=True) is Verdict.BROKEN
    for status in (408, 500, 503):
        assert of_status(status, by_code_only=True) is Verdict.BROKEN


def test_a_broken_status_outweighs_a_body_we_could_not_take() -> None:
    for code in (AttemptError.RESPONSE_TOO_LARGE, AttemptError.ADAPTER_ERROR):
        for loose in (False, True):
            assert of_error(code, 500, by_code_only=loose) is Verdict.BROKEN
            for status in (200, 400, None):
                assert of_error(code, status, by_code_only=loose) is Verdict.SILENT
        assert of_error(code, 401, by_code_only=False) is Verdict.BROKEN


def test_t_prv_01_a_401_whose_body_we_could_not_take_says_nothing_by_code_only() -> None:
    """Its code was never read, and the 401 alone may be about one request (ADR-0048)."""
    for code in (AttemptError.RESPONSE_TOO_LARGE, AttemptError.ADAPTER_ERROR):
        assert of_error(code, 401, by_code_only=True) is Verdict.SILENT
    assert of_error(AttemptError.READ_ERROR, 401, by_code_only=True) is Verdict.BROKEN


@pytest.mark.parametrize("reason", StopReason)
def test_t_brk_03_a_stream_we_or_its_client_stopped_keeps_what_its_head_said(
    reason: StopReason,
) -> None:
    assert of_stream(reason) is Verdict.SILENT


@pytest.mark.parametrize("code", AttemptError)
def test_t_brk_03_a_stream_takes_its_head_back_only_when_the_provider_broke_it(
    code: AttemptError,
) -> None:
    assert of_stream(code) is ATTEMPT_VERDICTS[code]


def test_a_normal_end_and_an_unknown_one_add_nothing_to_the_head() -> None:
    assert of_stream(None) is Verdict.SILENT
    assert of_stream(Outcome.INTERNAL_ERROR) is Verdict.SILENT
