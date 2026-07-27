from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from tests._known_failing import KNOWN_FAILING_TESTS, LEGACY_ACCEPTANCE_DEBT


BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
AUDIT_REPORT = REPO_ROOT / "audit-runs" / "20260720-legacy-acceptance-denominator.md"


def test_ci_has_no_silent_known_failure_exemptions() -> None:
    """已收集测试必须真实通过，不能再被 non-strict xfail 悄悄放行。"""

    assert KNOWN_FAILING_TESTS == frozenset()


def test_deleted_legacy_tests_remain_a_machine_checked_acceptance_denominator() -> None:
    """被删测试可以重建，但其业务意图不得因不再收集而消失。"""

    assert len(LEGACY_ACCEPTANCE_DEBT) == 74
    assert Counter(nodeid.split("::", 1)[0] for nodeid in LEGACY_ACCEPTANCE_DEBT) == {
        "tests/test_api_smoke.py": 64,
        "tests/test_ai_template_fill.py": 7,
        "tests/test_knowledge_v2.py": 2,
        "tests/test_local_model_optimizer.py": 1,
    }

    # 这些 nodeid 必须明确属于“被删除的验收债务”，不能再次混入 xfail 清单。
    assert all(not (BACKEND_ROOT / nodeid.split("::", 1)[0]).exists() for nodeid in LEGACY_ACCEPTANCE_DEBT)
    assert LEGACY_ACCEPTANCE_DEBT.isdisjoint(KNOWN_FAILING_TESTS)

    report = AUDIT_REPORT.read_text(encoding="utf-8")
    classified = re.findall(r"^- \[([ABCD])\] `([^`]+)`", report, flags=re.MULTILINE)
    assert len(classified) == 80
    assert Counter(category for category, _ in classified) == {"A": 11, "B": 27, "C": 39, "D": 3}

    reported_test_names = {name.rsplit("::", 1)[-1] for _, name in classified}
    debt_test_names = {nodeid.rsplit("::", 1)[-1] for nodeid in LEGACY_ACCEPTANCE_DEBT}
    assert debt_test_names <= reported_test_names
