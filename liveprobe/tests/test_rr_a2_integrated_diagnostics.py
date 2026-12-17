"""Integration acceptance for A1 plan admission and B's registered diagnostic reader."""
import pytest

from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_evidence import diagnostic_registration, exercise_diagnostic_loop

pytestmark = pytest.mark.autonomy


def test_real_diagnostic_approval_and_follow_up_with_deployed_write_flag_off(
        offline_store, monkeypatch, diagnostic_registration):
    exercise_diagnostic_loop(monkeypatch, diagnostic_registration, write_override=False)
