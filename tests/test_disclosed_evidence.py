"""Synthetic fixtures: preserve salary and requirement evidence already present in ATS list responses."""

import csv
import io
import json
import xml.etree.ElementTree as ET
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from jobos import live_index, seo, server
from jobos.saas.routes import Runtime
from jobos.scanner import parse_jobs_from_response
from storage_fixtures import live_env as live_env

INTRO = "Synthetic team builds reliable payment rails for merchants. " * 9


def _ashby(**job):
    base = {"title": "Synthetic Engineer", "location": "Remote", "jobUrl": "https://jobs.ashbyhq.com/synthetic/1"}
    return parse_jobs_from_response("ashby", {}, {"jobs": [{**base, **job}]}, 200)[0]


def _lever(**job):
    base = {"text": "Synthetic Engineer", "hostedUrl": "https://jobs.lever.co/synthetic/1", "categories": {}}
    return parse_jobs_from_response("lever", {}, json.dumps([{**base, **job}]), 200)[0]


def _component(kind, interval="1 YEAR", currency="USD", low=81000, high=87000):
    return {"compensationType": kind, "interval": interval, "currencyCode": currency, "minValue": low, "maxValue": high}


def test_ashby_annual_salary_keeps_noncash_context():
    comp = {"compensationTierSummary": "$81K – $87K • Offers Equity",
            "summaryComponents": [_component("Salary"), _component("EquityPercentage", currency=None, low=0.1, high=0.2)]}
    assert _ashby(compensation=comp)["salary_text"] == "USD 81000-87000 per year + equity"


@pytest.mark.parametrize("parts", [
    [_component("Salary", interval="1 HOUR", low=40, high=55)],
    [_component("Salary"), _component("Salary", currency="EUR", low=70000, high=76000)],
    [_component("Salary", low=87000, high=81000)],
    [_component("Salary", low=None)],
    [_component("Salary", currency="dollars")],
])
def test_ashby_non_annual_or_ambiguous_salary_is_not_normalized(parts):
    comp = {"compensationTierSummary": "Employer summary", "summaryComponents": parts}
    assert _ashby(compensation=comp)["salary_text"] == "Employer summary"
    assert _ashby(compensation={"summaryComponents": parts})["salary_text"] == ""


def test_lever_salary_range_only_when_explicitly_annual():
    annual = {"currency": "INR", "interval": "per-year-salary", "min": 1200000, "max": 1800000}
    assert _lever(salaryRange=annual)["salary_text"] == "INR 1200000-1800000 per year"
    assert _lever(salaryRange={**annual, "interval": "per-month-salary"})["salary_text"] == ""
    assert _lever(salaryRange={**annual, "max": None})["salary_text"] == ""
    assert _lever()["salary_text"] == ""


@pytest.mark.parametrize("amount", [10**15, 10**400, float("inf"), float("nan"), True])
def test_unsupported_salary_amounts_are_withheld(amount):
    comp = {"compensationTierSummary": "Employer summary", "summaryComponents": [_component("Salary", high=amount)]}
    assert _ashby(compensation=comp)["salary_text"] == "Employer summary"
    annual = {"currency": "USD", "interval": "per-year-salary", "min": 81000, "max": amount}
    assert _lever(salaryRange=annual)["salary_text"] == ""
    assert _lever(salaryRange={**annual, "max": 10**15 - 1})["salary_text"] == "USD 81000-999999999999999 per year"


def test_ashby_requirements_past_intro_are_kept_with_context():
    description = (f"{INTRO}\nResponsibilities\nShip payment features with 10 teams.\nRequirements\n"
                   "• 3+ years of experience building backend services\n• Fluent Python and PostgreSQL\n"
                   "Nice to have\n• Experience: 2 years with Kafka\nBenefits\n• Synthetic perk.")
    snippet = _ashby(descriptionPlain=description)["description_snippet"]
    assert len(snippet) <= 480
    assert snippet.startswith("Synthetic team builds")
    assert "Required: 3+ years of experience building backend services; Fluent Python and PostgreSQL." in snippet
    assert "Preferred: Experience: 2 years with Kafka." in snippet
    assert "10 teams" not in snippet and "perk" not in snippet


def test_lever_lists_and_yoe_keep_required_versus_preferred():
    lists = [
        {"text": "Qualifications", "content": "<li>4–6 YOE in distributed systems</li><li>Go &amp; Rust</li>"},
        {"text": "Preferred qualifications", "content": "<li>Payments domain knowledge</li>"},
        {"text": "What you'll do", "content": "<li>Own the ledger roadmap</li>"},
    ]
    snippet = _lever(descriptionPlain=INTRO, lists=lists)["description_snippet"]
    assert len(snippet) <= 480
    assert "Required: 4–6 YOE in distributed systems; Go & Rust. Preferred: Payments domain knowledge." in snippet
    assert "ledger roadmap" not in snippet


def test_short_or_evidence_free_descriptions_are_unchanged():
    assert _lever(descriptionPlain="Synthetic Python platform fixture")["description_snippet"] == "Synthetic Python platform fixture"
    assert _ashby(descriptionPlain=INTRO)["description_snippet"] == INTRO.strip()[:480]
    assert _ashby()["description_snippet"] == ""


def index_disclosed_jobs():
    board = {"name": "Quasar Fixture", "slug": "quasar", "ats_type": "ashby",
             "url": "https://api.ashbyhq.com/posting-api/job-board/quasar"}
    live_index.ensure_catalog_companies([board])

    def listing(number, label, requirements, *components):
        identifier = f"00000000-0000-4000-8000-{number:012d}"
        return {
            "id": identifier, "title": f"Software Engineer, {label}", "location": "Remote",
            "jobUrl": f"https://jobs.ashbyhq.com/quasar/{identifier}",
            "descriptionPlain": f"{INTRO}\n{requirements}",
            "compensation": {"summaryComponents": components},
        }

    required = "Requirements\n2+ years of experience building services\nPython and SQL\nPreferred\nKubernetes\nTerraform"
    payload = {"jobs": [
        listing(1, "Ledger", required, _component("Salary")),
        listing(2, "Payments", required, _component("Salary"), _component("EquityPercentage"), _component("Bonus")),
        listing(3, "Senior", "Requirements\n6+ years of experience", _component("Salary", low=87000)),
        listing(4, "Optional", "Preferred qualifications\nExperience: 2 years with Python", _component("Salary")),
        listing(5, "Other currency", required, _component("Salary", currency="EUR")),
        listing(6, "No disclosure", required),
    ]}
    jobs = parse_jobs_from_response("ashby", board, json.dumps(payload), 200, strict=True)
    assert live_index._persist_batch_results([(board, jobs, True)]) == (1, 0, 6, 6)
    seo.rebuild_seo_snapshot()
    return jobs


@pytest.mark.parametrize(("experience", "expected"), [
    ("2-4", {0: "USD 81000-87000 per year", 1: "USD 81000-87000 per year + equity + bonus"}),
    ("6+", {2: "USD 87000 per year"}),
])
def test_disclosed_filters_across_search_export_and_feed(live_env, monkeypatch, experience, expected):
    monkeypatch.setattr(server.saas, "RUNTIME", Runtime())
    monkeypatch.setattr(seo, "_SNAPSHOT", None)
    jobs = index_disclosed_jobs()
    amounts = {jobs[i]["url"]: amount for i, amount in expected.items()}
    params = {"experience": experience, "salary_min": "81000", "salary_max": "87000", "salary_currency": "USD"}
    with closing(TestClient(server.app)) as client:
        response = client.get("/api/jobs", params=params)
        export = client.get("/api/export/csv", params={**params, "min_score": 0})
        feed = client.get("/api/feed.xml", params=params)
    assert response.status_code == export.status_code == feed.status_code == 200
    result = response.json()
    assert result["total"] == len(result["items"]) == len(amounts)
    assert {job["url"]: job["salary_text"] for job in result["items"]} == amounts
    rows = list(csv.DictReader(io.StringIO(export.text)))
    assert len(rows) == len(amounts) and {row["url"] for row in rows} == amounts.keys()
    root = ET.fromstring(feed.content)
    items = root.findall("./channel/item")
    assert len(items) == len(amounts) and {item.findtext("link") for item in items} == amounts.keys()
    for item in items:
        assert amounts[item.findtext("link")] in item.findtext("description")
        assert item.find("pubDate") is None
    link = root.find("./channel/{http://www.w3.org/2005/Atom}link").attrib["href"]
    assert parse_qs(urlsplit(link).query) == {key: [value] for key, value in {**params, "freshness": "no_ghost"}.items()}
    if experience == "6+":
        assert "experience=6%2B" in link
