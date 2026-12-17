"""Unit tests for ML Test Prioritizer, Baseline, and APFD Metric Calculation."""

import pytest
import pandas as pd
from ml.prioritization.prioritizer import XGBoostTestPrioritizer
from ml.prioritization.baseline import HeuristicPrioritizerBaseline
from ml.common.metrics import compute_apfd, compute_ndcg_at_k
from ml.common.schemas import RankingStrategy


def test_apfd_metric_calculation():
    ordered = ["tc_1", "tc_2", "tc_3", "tc_4", "tc_5"]
    faults = ["tc_1", "tc_3"]

    # Faults detected at position 1 and 3 out of 5 tests (2 faults total)
    # APFD = 1 - ( (1 + 3) / (5 * 2) ) + (1 / (2 * 5)) = 1 - 0.4 + 0.1 = 0.7
    apfd = compute_apfd(ordered, faults)
    assert pytest.approx(apfd, 0.01) == 0.7


def test_heuristic_baseline_ranking():
    df = pd.DataFrame([
        {"test_case_id": "tc_low", "recent_failure_rate_5runs": 0.0, "historical_failure_rate_prev": 0.0, "category_severity_weight": 0.3, "avg_latency_prev_ms": 100.0},
        {"test_case_id": "tc_high", "recent_failure_rate_5runs": 0.8, "historical_failure_rate_prev": 0.9, "category_severity_weight": 1.0, "avg_latency_prev_ms": 50.0},
    ])

    rankings = HeuristicPrioritizerBaseline.rank_heuristic(df, strategy=RankingStrategy.RISK_FIRST.value)
    assert len(rankings) == 2
    assert rankings[0].test_case_id == "tc_high"
    assert rankings[0].rank_order == 1
    assert rankings[1].test_case_id == "tc_low"


def test_xgboost_prioritizer_train_and_predict(tmp_path):
    rows = []
    for i in range(20):
        rows.append({
            "sample_id": f"s_{i}",
            "project_id": "proj_1",
            "test_case_id": f"tc_{i % 5}",
            "test_run_id": f"run_{i}",
            "commit_sha": "abc",
            "historical_failure_rate_prev": (i % 5) / 5.0,
            "recent_failure_rate_5runs": (i % 5) / 5.0,
            "transition_entropy_prev": 0.2,
            "avg_latency_prev_ms": 100.0 + (i * 10),
            "latency_std_prev_ms": 10.0,
            "category_severity_weight": 0.8,
            "code_churn_score": 0.1,
            "target_failed": 1 if (i % 5) >= 3 else 0,
        })
    df = pd.DataFrame(rows)

    prioritizer = XGBoostTestPrioritizer(model_dir=str(tmp_path))
    train_res = prioritizer.train(df)

    assert train_res["status"] == "TRAINED"
    assert prioritizer.is_trained is True

    # Save & Load (UUID project_id required)
    proj_uuid = "11111111-1111-4111-8111-111111111111"
    file_path = prioritizer.save_model(proj_uuid, version="v1.0")
    assert prioritizer.load_model(proj_uuid, version="v1.0") is True

    # Predict
    test_df = df.iloc[:5].copy()
    items = prioritizer.predict_priorities(test_df)
    assert len(items) == 5
    assert items[0].rank_order == 1


def test_apfd_distinct_faults_mapping():
    """Verify distinct fault APFD calculation when tests detect multiple or shared faults."""
    from ml.common.metrics import compute_apfd_distinct_faults

    # 4 tests: tc_1 detects BUG_A; tc_2 detects BUG_A and BUG_B; tc_3 detects BUG_C; tc_4 detects nothing
    test_fault_map = {
        "tc_1": {"BUG_A"},
        "tc_2": {"BUG_A", "BUG_B"},
        "tc_3": {"BUG_C"},
        "tc_4": set(),
    }

    # Ordering 1: [tc_1, tc_2, tc_3, tc_4]
    # BUG_A at pos 1; BUG_B at pos 2; BUG_C at pos 3
    # APFD = 1 - (1 + 2 + 3) / (4 * 3) + 1 / (2 * 4) = 1 - 6/12 + 1/8 = 0.5 + 0.125 = 0.625
    res1 = compute_apfd_distinct_faults(["tc_1", "tc_2", "tc_3", "tc_4"], test_fault_map)
    assert res1["apfd"] == 0.625
    assert res1["distinct_faults_count"] == 3

    # Ordering 2 (Better: tc_2 first): [tc_2, tc_3, tc_1, tc_4]
    # BUG_A at pos 1; BUG_B at pos 1; BUG_C at pos 2
    # APFD = 1 - (1 + 1 + 2) / (4 * 3) + 1 / (2 * 4) = 1 - 4/12 + 1/8 = 1 - 0.3333 + 0.125 = 0.7917
    res2 = compute_apfd_distinct_faults(["tc_2", "tc_3", "tc_1", "tc_4"], test_fault_map)
    assert res2["apfd"] == 0.7917


def test_feature_extractor_no_cold_start_lookahead_leakage():
    """Verify FeatureExtractor does not leak current execution time or post-failure category into features."""
    from ml.features.feature_extractor import FeatureExtractor

    history = [
        {
            "test_case_id": "tc_leak_test",
            "test_run_id": "run_0",
            "outcome": "FAIL",
            "execution_time_ms": 999.0,  # Execution latency of the first run
            "category": "SERVER_CRASH",    # Post-failure triage classification
            "created_at": "2026-01-01T00:00:00",
        },
        {
            "test_case_id": "tc_leak_test",
            "test_run_id": "run_1",
            "outcome": "PASS",
            "execution_time_ms": 150.0,
            "created_at": "2026-01-02T00:00:00",
        }
    ]

    features_df = FeatureExtractor.extract_features_from_history(history)
    assert len(features_df) == 2

    row_0 = features_df.iloc[0]
    # For run_0 (cold start), latency MUST NOT equal the future run's 999.0 ms
    assert row_0["avg_latency_prev_ms"] == 100.0, f"Expected 100.0ms static cold start default, got {row_0['avg_latency_prev_ms']}"
    # For run_0, category must NOT be the post-failure SERVER_CRASH (1.0 weight), must be default
    assert row_0["category_severity_weight"] != 1.0, "Leaked post-failure category into cold-start feature vector!"

    row_1 = features_df.iloc[1]
    # For run_1, historical failure rate must reflect run_0
    assert row_1["historical_failure_rate_prev"] == 1.0
    assert row_1["avg_latency_prev_ms"] == 999.0
    # For run_1, historical failure category was SERVER_CRASH from prior run_0 (now legitimate historical feature)
    assert row_1["category_severity_weight"] == 1.0


def test_feature_extractor_temporal_isolation():
    """Verify that changing cycle k's outcome, execution time, and category does NOT alter cycle k's input features."""
    from ml.features.feature_extractor import FeatureExtractor

    # 5-cycle history for a single test case
    base_history = [
        {"test_case_id": "tc_iso", "cycle_id": 1, "test_run_id": "run_1", "outcome": "PASS", "execution_time_ms": 40.0, "created_at": "2026-01-01T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 2, "test_run_id": "run_2", "outcome": "FAIL", "execution_time_ms": 60.0, "category": "NETWORK_TIMEOUT", "created_at": "2026-01-02T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 3, "test_run_id": "run_3", "outcome": "PASS", "execution_time_ms": 45.0, "created_at": "2026-01-03T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 4, "test_run_id": "run_4", "outcome": "FAIL", "execution_time_ms": 55.0, "category": "DATABASE_ERROR", "created_at": "2026-01-04T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 5, "test_run_id": "run_5", "outcome": "PASS", "execution_time_ms": 50.0, "created_at": "2026-01-05T00:00:00"},
    ]

    # Mutated history: 5th cycle is mutated to FAIL, 9999ms latency, and SERVER_CRASH category
    mutated_history = [
        {"test_case_id": "tc_iso", "cycle_id": 1, "test_run_id": "run_1", "outcome": "PASS", "execution_time_ms": 40.0, "created_at": "2026-01-01T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 2, "test_run_id": "run_2", "outcome": "FAIL", "execution_time_ms": 60.0, "category": "NETWORK_TIMEOUT", "created_at": "2026-01-02T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 3, "test_run_id": "run_3", "outcome": "PASS", "execution_time_ms": 45.0, "created_at": "2026-01-03T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 4, "test_run_id": "run_4", "outcome": "FAIL", "execution_time_ms": 55.0, "category": "DATABASE_ERROR", "created_at": "2026-01-04T00:00:00"},
        {"test_case_id": "tc_iso", "cycle_id": 5, "test_run_id": "run_5", "outcome": "FAIL", "execution_time_ms": 9999.0, "category": "SERVER_CRASH", "created_at": "2026-01-05T00:00:00"},
    ]

    features_base = FeatureExtractor.extract_features_from_history(base_history)
    features_mutated = FeatureExtractor.extract_features_from_history(mutated_history)

    assert len(features_base) == 5
    assert len(features_mutated) == 5

    # Check cycle 5 (index 4)
    row_base = features_base.iloc[4]
    row_mutated = features_mutated.iloc[4]

    # Pre-execution feature columns that must remain bitwise identical
    feature_cols = [
        "historical_failure_rate_prev",
        "recent_failure_rate_5runs",
        "transition_entropy_prev",
        "avg_latency_prev_ms",
        "latency_std_prev_ms",
        "category_severity_weight",
        "code_churn_score",
    ]

    for col in feature_cols:
        assert row_base[col] == pytest.approx(row_mutated[col]), f"Temporal leakage detected in feature '{col}': {row_base[col]} != {row_mutated[col]}"

    # The training target 'target_failed' should differ because it reflects the ground truth label of that cycle
    assert row_base["target_failed"] == 0
    assert row_mutated["target_failed"] == 1

