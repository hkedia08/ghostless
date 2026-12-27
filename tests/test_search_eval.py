"""Offline, fixed-label release gate. Run with -s to print the quality and latency measurements."""

import math
import statistics
from contextlib import closing
from time import perf_counter

from fastapi.testclient import TestClient

from eval_fixtures import CORPUS, SEARCH, STUDENTS
from jobos.db import get_conn, init_db
from jobos.scanner import search_match, search_terms
from jobos.server import app

# Frozen before the first proposal on 1f310d5. Do not trade a regression for a higher mean.
BASELINE = (
    .232261, .883870, 1, 0, .337352, .787155, .337352, .212845, .337352, .787155,
    0, 0, 0, 1, 1, 1, 1, 1, .850156, 1, 0, 1, 1, 1, 1, 1, .337352, 1, .232261, 1,
)


def test_language_search_terms_require_boundaries_without_losing_substring_search():
    assert search_terms("Go Golang Java JavaScript") == ["go", "go", "java", "javascript"]
    assert not search_match("java", "JavaScript Engineer")
    assert search_match("java", "Java Engineer")
    assert not search_match("go", "Django Engineer")
    assert search_match("go", "Go Engineer")
    assert search_match("go", "Golang Engineer")
    assert search_match("engineer", "Engineering Manager")


def _dcg(grades):
    return sum((2**grade - 1) / math.log2(rank + 2) for rank, grade in enumerate(grades[:10]))


def test_frozen_search_and_student_quality(tmp_path, monkeypatch):
    assert len(SEARCH) + len(STUDENTS) == 50
    monkeypatch.setenv("JOBOS_DB_PATH", str(tmp_path / "eval.db"))
    monkeypatch.setenv("JOBOS_LIVE_INDEX", "1")
    monkeypatch.setenv("JOBOS_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SAAS_ENABLED", "0")
    init_db()
    with closing(get_conn()) as conn, conn:
        conn.execute("INSERT INTO companies(name,norm_name,tier,check_status,last_checked_at) "
                     "VALUES('Fixture','fixture','Test','complete','2026-01-01T00:00:00Z')")
        conn.executemany(
            "INSERT INTO jobs(job_hash,company_name,tier,title,location,days_open,date_known,freshness_tier,"
            "fit_score,url,first_seen_at,last_seen_at) VALUES(?,'Fixture','Test',?,?,?,?,?,?,?,'2026-01-01','2026-01-01T00:00:00Z')",
            [(key, title, city, days, int(days is not None), tier, 95 if key in "qrst" else 70,
              f"https://jobs.example.test/{key}") for key, title, city, days, tier in CORPUS],
        )
        predicted = [bool(conn.execute("SELECT student_role(?)", (title,)).fetchone()[0]) for title, _ in STUDENTS]
    truth = [label for _, label in STUDENTS]
    tp = sum(a and b for a, b in zip(predicted, truth, strict=True))
    precision = tp / max(1, sum(predicted))
    recall = tp / sum(truth)
    timings, scores = [], []
    with TestClient(app) as client:
        for query, freshness, labels in SEARCH:
            start = perf_counter()
            response = client.get("/api/jobs", params={"q": query, "freshness": freshness, "sort": "freshest", "page_size": 10})
            timings.append(1000 * (perf_counter() - start))
            assert response.status_code == 200
            retrieved = [labels.get(item["job_hash"], 0) for item in response.json()["items"]]
            scores.append(_dcg(retrieved) / _dcg(sorted(labels.values(), reverse=True)))
    ndcg = statistics.mean(scores)
    p95 = sorted(timings)[math.ceil(0.95 * len(timings)) - 1]
    print(f"NDCG@10={ndcg:.6f} precision={precision:.6f} recall={recall:.6f} p95={p95:.2f}ms")
    regressions = [case[0] for case, score, previous in zip(SEARCH, scores, BASELINE, strict=True)
                   if round(score, 6) < previous]
    assert not regressions, regressions
    assert ndcg >= .95 and precision >= .95 and recall >= .95
    assert recall == 1, "No loss of the original student positives"
    assert p95 < 150
