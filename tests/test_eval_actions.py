"""Evaluations and Optimizations actions (src/eval_actions_spec.json): score recent QA sessions, insights report,
system-prompt recommendation. Offline: every AWS client is a fake, and the bedrock-agentcore fake validates each
request against botocore's own service model (required members, types, lengths, and the name/id patterns that
botocore does not check client-side).
Usage: python3 tests/test_eval_actions.py [<worktree>]  (default: this repo). Exits 1 if any test fails."""
import copy
import datetime as dt
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import botocore.session
from botocore.validate import ParamValidator

WT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
os.environ.update({"ACCOUNT_ID": "123456789012", "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1",
                   "UI_HARNESS": "UITestAgentHarness-AAAAAAAAAA", "BUGFIX_HARNESS": "BugFixAgentHarness-BBBBBBBBBB",
                   "RUNS_TABLE": "AgentAdminRuns", "QA_BUCKET": "test-qa-bucket", "COGNITO_POOL_ID": "us-east-1_test",
                   "TARGET_REPO": "owner/repo", "AWS_LAMBDA_FUNCTION_NAME": "agent-cicd-admin",
                   "TARGET_URL": "https://d0example.cloudfront.net", "LOGIN_SECRET_ID": "app/login-creds-viewer"})
SPEC = json.loads((WT / "src/eval_actions_spec.json").read_text())
spec = importlib.util.spec_from_file_location("lf", WT / "src/lambda_function.py")
lf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lf)
MODEL = botocore.session.get_session().get_service_model("bedrock-agentcore")
RUNTIME_ID, RUNTIME_NAME = "harness_UITestAgentHarness-RRRRRRRRRR", "harness_UITestAgentHarness"
LOG_GROUP = f"/aws/bedrock-agentcore/runtimes/{RUNTIME_ID}-DEFAULT"
SERVICE = f"{RUNTIME_NAME}.DEFAULT"
LIVE_PROMPT = "You are a read-only UI tester. " * 10
NOW = dt.datetime(2026, 11, 29, 3, 0, tzinfo=dt.timezone.utc)
results = []


def test(fn):
    try:
        fn()
        results.append((fn.__name__, "PASS", ""))
    except Exception as e:  # noqa: BLE001
        results.append((fn.__name__, "FAIL", f"{type(e).__name__}: {e}"[:200]))
    return fn


def _patterns(shape, value, path, errs):
    """botocore validates required/type/min/max; the service also enforces `pattern`. Check it here."""
    pat = shape.metadata.get("pattern")
    if pat and isinstance(value, str) and not re.fullmatch(pat, value):
        errs.append(f"{path}={value!r} !~ {pat}")
    if shape.type_name == "structure" and isinstance(value, dict):
        for k, v in value.items():
            if k in shape.members:
                _patterns(shape.members[k], v, f"{path}.{k}", errs)
    elif shape.type_name == "list" and isinstance(value, list):
        for i, v in enumerate(value):
            _patterns(shape.member, v, f"{path}[{i}]", errs)


class FakeData:
    """bedrock-agentcore data plane. `missing` simulates an SDK without these operations."""

    def __init__(self, batches=(), recs=(), gets=None, missing=False):
        self.calls, self.batches, self.recs, self.gets = [], list(batches), list(recs), dict(gets or {})
        if missing:
            for m in ("start_batch_evaluation", "start_recommendation", "list_batch_evaluations",
                      "get_batch_evaluation", "list_recommendations", "get_recommendation"):
                setattr(self, m, None)

    def _check(self, op, params):
        shape = MODEL.operation_model(op).input_shape
        report = ParamValidator().validate(params, shape)
        errs = [report.generate_report()] if report.has_errors() else []
        _patterns(shape, params, op, errs)
        if errs:
            raise AssertionError(f"{op} request invalid: {errs}")
        self.calls.append((op, copy.deepcopy(params)))

    def start_batch_evaluation(self, **kw):
        self._check("StartBatchEvaluation", kw)
        return {"batchEvaluationId": kw["batchEvaluationName"] + "-abcdef1234", "batchEvaluationArn": "arn:x",
                "batchEvaluationName": kw["batchEvaluationName"], "status": "PENDING", "createdAt": NOW}

    def start_recommendation(self, **kw):
        self._check("StartRecommendation", kw)
        return {"recommendationId": kw["name"] + "-ABCDEF1234", "recommendationArn": "arn:x", "name": kw["name"],
                "type": kw["type"], "recommendationConfig": kw["recommendationConfig"], "status": "PENDING",
                "createdAt": NOW, "updatedAt": NOW}

    def list_batch_evaluations(self, **kw):
        self._check("ListBatchEvaluations", kw)
        return {"batchEvaluations": self.batches}

    def list_recommendations(self, **kw):
        self._check("ListRecommendations", kw)
        return {"recommendationSummaries": self.recs}

    def get_batch_evaluation(self, **kw):
        self._check("GetBatchEvaluation", kw)
        return self.gets[kw["batchEvaluationId"]]

    def get_recommendation(self, **kw):
        self._check("GetRecommendation", kw)
        return self.gets[kw["recommendationId"]]

    def ops(self, op):
        return [p for o, p in self.calls if o == op]


class FakeCtl:
    def __init__(self):
        self.updates = []

    def get_harness(self, harnessId):
        assert harnessId == os.environ["UI_HARNESS"], harnessId
        return {"harness": {"harnessId": harnessId, "systemPrompt": [{"text": LIVE_PROMPT}],
                            "environment": {"agentCoreRuntimeEnvironment": {
                                "agentRuntimeId": RUNTIME_ID, "agentRuntimeName": RUNTIME_NAME}}}}

    def update_harness(self, **kw):
        self.updates.append(kw)


class FakeLogs:
    class exceptions:
        ResourceNotFoundException = type("ResourceNotFoundException", (Exception,), {})

    def __init__(self, sids, spans=None):
        """sids: sessions in the runtime log group. spans: sessions with an ended root agent span in aws/spans
        (default: all of them). Each query answers from the log group it names."""
        self.sids, self.spans, self.queries = list(sids), list(sids if spans is None else spans), []

    def start_query(self, **kw):
        self.queries.append(kw)
        return {"queryId": str(len(self.queries) - 1)}

    def get_query_results(self, queryId):
        q = self.queries[int(queryId)]
        rows = self.spans if q["logGroupName"] == SPEC["sessions"]["scoreableLogGroup"] else self.sids
        return {"status": "Complete",
                "results": [[{"field": "sid", "value": s}, {"field": "first", "value": "2026-11-28 10:00:00.000"}]
                            for s in rows]}


QA_SIDS = ["admin-qa-f85f2e78b221-0-aa3908966d163498", "qa-ci-bd395df8797882ab78f5ef7b9f1c9e2c-admin",
           "qa-ci-bd395df8797882ab78f5ef7b9f1c9e2c", "iam-probe-2593b9aa0e1e4767", "qa-verify-step0-shell-4e87",
           "68f5028d-8c70-4612-ac54-6d71787e3297", "qa-ci-83ea013850b850de851b6b14dddc3ba7"]
WANT_SIDS = [s for s in QA_SIDS if re.match(SPEC["sessions"]["idPattern"], s)]


def setup(sids=QA_SIDS, spans=None, **data_kw):
    lf.data, lf.ctl, lf.logsc = FakeData(**data_kw), FakeCtl(), FakeLogs(sids, spans)
    lf._EVAL_NOW = lambda: NOW
    return lf.data


# ── item 9: score recent QA sessions ────────────────────────────────────────────────────────────────────────────
@test
def score_starts_a_valid_batch_evaluation_over_recent_qa_sessions_only():
    d = setup()
    r = lf.start_batch_eval()
    (req,) = d.ops("StartBatchEvaluation")
    assert req["batchEvaluationName"].startswith(SPEC["score"]["namePrefix"]), req["batchEvaluationName"]
    assert [e["evaluatorId"] for e in req["evaluators"]] == SPEC["score"]["evaluators"]
    assert "insights" not in req
    cw = req["dataSourceConfig"]["cloudWatchLogs"]
    assert cw["logGroupNames"] == [LOG_GROUP] and cw["serviceNames"] == [SERVICE], cw
    assert cw["filterConfig"]["sessionIds"] == WANT_SIDS, cw["filterConfig"]
    assert r == {"id": req["batchEvaluationName"] + "-abcdef1234", "status": "PENDING", "sessions": len(WANT_SIDS)}, r


@test
def score_caps_sessions_at_max_newest_first():
    many = [f"qa-ci-{i:032x}" for i in range(25)]
    d = setup(sids=many)
    lf.start_batch_eval()
    (req,) = d.ops("StartBatchEvaluation")
    assert req["dataSourceConfig"]["cloudWatchLogs"]["filterConfig"]["sessionIds"] == many[:SPEC["sessions"]["maxSessions"]]


@test
def score_session_query_is_bounded_to_the_lookback_window():
    setup()
    lf.start_batch_eval()
    (q,) = lf.logsc.queries
    assert q["logGroupName"] == SPEC["sessions"]["scoreableLogGroup"], q
    assert q["endTime"] - q["startTime"] == SPEC["sessions"]["lookbackHours"] * 3600, q
    assert q["endTime"] == int(NOW.timestamp()), q


@test
def score_selects_only_sessions_with_an_ended_root_agent_span():
    """A session cut off mid-run has no root agent span and is rejected by the evaluator ('no spans to evaluate')."""
    truncated = "admin-qa-f85f2e78b221-0-aa3908966d163498"
    assert truncated in WANT_SIDS, "the fixture must offer the truncated session as a QA id"
    ended = [s for s in WANT_SIDS if s != truncated]
    d = setup(sids=WANT_SIDS, spans=ended)
    r = lf.start_batch_eval()
    (req,) = d.ops("StartBatchEvaluation")
    sids = req["dataSourceConfig"]["cloudWatchLogs"]["filterConfig"]["sessionIds"]
    assert truncated not in sids and sids == ended, sids
    assert r["sessions"] == len(ended), r
    (q,) = lf.logsc.queries
    assert 'gen_ai.operation.name = "invoke_agent"' in q["queryString"], q["queryString"]
    assert f'service.name = "{SERVICE}"' in q["queryString"], q["queryString"]


@test
def insights_use_the_same_scoreable_sessions():
    truncated = "admin-qa-f85f2e78b221-0-aa3908966d163498"
    d = setup(sids=WANT_SIDS, spans=[s for s in WANT_SIDS if s != truncated])
    lf.start_insights_report()
    (req,) = d.ops("StartBatchEvaluation")
    assert truncated not in req["dataSourceConfig"]["cloudWatchLogs"]["filterConfig"]["sessionIds"]


@test
def no_scoreable_session_refuses_and_starts_nothing():
    d = setup(sids=WANT_SIDS, spans=[])
    r = lf.start_batch_eval()
    assert r.get("httpStatus") == 400 and "error" in r, r
    assert not d.ops("StartBatchEvaluation")


@test
def a_service_name_that_could_break_the_query_is_refused():
    d = setup()
    lf.ctl.get_harness = lambda harnessId: {"harness": {"harnessId": harnessId, "systemPrompt": [{"text": LIVE_PROMPT}],
        "environment": {"agentCoreRuntimeEnvironment": {"agentRuntimeId": RUNTIME_ID, 'agentRuntimeName': 'x" or 1=1 or "'}}}}
    try:
        r = lf.start_batch_eval()
    except Exception as e:  # noqa: BLE001 - refusing by raising is acceptable too, as long as nothing is queried
        r = {"error": str(e)}
    assert "error" in r, r
    assert not lf.logsc.queries and not d.ops("StartBatchEvaluation"), lf.logsc.queries


@test
def recommendation_window_still_counts_the_runtime_log_group():
    setup()
    lf.start_native_recommendation(NOW.isoformat())
    assert [q["logGroupName"] for q in lf.logsc.queries] == [LOG_GROUP], lf.logsc.queries


@test
def score_with_no_qa_sessions_refuses_and_starts_nothing():
    d = setup(sids=["iam-probe-1", "qa-verify-x"])
    r = lf.start_batch_eval()
    assert "error" in r and r.get("httpStatus") == 400, r
    assert not d.ops("StartBatchEvaluation")


@test
def score_refuses_while_one_of_ours_is_still_running():
    d = setup(batches=[{"batchEvaluationId": "ops_console_score_aaaaaa-abcdef1234", "batchEvaluationArn": "a",
                        "batchEvaluationName": "ops_console_score_aaaaaa", "status": "IN_PROGRESS", "createdAt": NOW}])
    r = lf.start_batch_eval()
    assert "error" in r and r.get("httpStatus") == 409, r
    assert not d.ops("StartBatchEvaluation")


@test
def score_listing_shows_only_ours_in_the_frontend_shape():
    done = {"batchEvaluationId": "ops_console_score_bbbbbb-abcdef1234", "batchEvaluationArn": "a",
            "batchEvaluationName": "ops_console_score_bbbbbb", "status": "COMPLETED", "createdAt": NOW}
    other = {"batchEvaluationId": "llmops_be_deploy_00cf4a-abcdef1234", "batchEvaluationArn": "a",
             "batchEvaluationName": "llmops_be_deploy_00cf4a", "status": "FAILED", "createdAt": NOW}
    ins = {"batchEvaluationId": "ops_console_insights_cccccc-abcdef1234", "batchEvaluationArn": "a",
           "batchEvaluationName": "ops_console_insights_cccccc", "status": "COMPLETED", "createdAt": NOW}
    get = dict(done, evaluationResults={"totalNumberOfSessions": 4, "numberOfSessionsCompleted": 3,
                                        "numberOfSessionsFailed": 1, "evaluatorSummaries": [
                                            {"evaluatorId": "Builtin.GoalSuccessRate", "statistics": {"averageScore": 0.75},
                                             "totalEvaluated": 3, "totalFailed": 0}]})
    setup(batches=[done, other, ins], gets={done["batchEvaluationId"]: get})  # live list rows carry no results
    out = lf.list_batch_evaluations()
    assert [b["name"] for b in out] == ["ops_console_score_bbbbbb"], out
    b = out[0]
    assert b["id"] == done["batchEvaluationId"] and b["status"] == "COMPLETED"
    assert b["sessions"] == {"total": 4, "completed": 3, "failed": 1}, b
    assert b["evaluatorSummaries"] == [{"evaluator": "GoalSuccessRate", "avg": 0.75, "evaluated": 3, "failed": 0}], b


@test
def score_listing_reads_details_for_the_shown_rows_only():
    rows = [{"batchEvaluationId": f"ops_console_score_{i:06x}-abcdef1234", "batchEvaluationArn": "a",
             "batchEvaluationName": f"ops_console_score_{i:06x}", "status": "COMPLETED",
             "createdAt": NOW - dt.timedelta(minutes=i)} for i in range(12)]
    d = setup(batches=rows, gets={r["batchEvaluationId"]: dict(r, evaluationResults={}) for r in rows})
    out = lf.list_batch_evaluations()
    n = SPEC["listing"]["scoreDetailMax"]
    assert len(out) == n and len(d.ops("GetBatchEvaluation")) == n, (len(out), len(d.ops("GetBatchEvaluation")))


# ── item 10: insights report ────────────────────────────────────────────────────────────────────────────────────
@test
def insights_starts_a_valid_batch_evaluation_with_insights_and_no_evaluators():
    d = setup()
    r = lf.start_insights_report()
    (req,) = d.ops("StartBatchEvaluation")
    assert req["batchEvaluationName"].startswith(SPEC["insights"]["namePrefix"]), req
    assert [i["insightId"] for i in req["insights"]] == SPEC["insights"]["insights"], req
    assert not req.get("evaluators"), req
    assert req["dataSourceConfig"]["cloudWatchLogs"]["filterConfig"]["sessionIds"] == WANT_SIDS
    assert r["id"] and r["sessions"] == len(WANT_SIDS), r


@test
def insights_report_maps_the_three_result_kinds():
    bid = "ops_console_insights_dddddd-abcdef1234"
    get = {"batchEvaluationId": bid, "batchEvaluationArn": "a", "batchEvaluationName": "ops_console_insights_dddddd",
           "status": "COMPLETED", "createdAt": NOW,
           "failureAnalysisResult": {"failures": [{"clusterId": 1, "name": "f", "description": "d", "affectedSessionCount": 2, "subCategories": []}]},
           "userIntentResult": {"userIntents": [{"clusterId": 1, "name": "u", "description": "d", "affectedSessionCount": 1, "affectedSessions": []}]},
           "executionSummaryResult": {"executionSummaries": [{"clusterId": 1, "name": "e", "description": "d", "affectedSessionCount": 3, "affectedSessions": []}]}}
    setup(gets={bid: get})
    r = lf.get_insights_report(bid)
    assert r["status"] == "COMPLETED" and [x["name"] for x in r["failures"]] == ["f"], r
    assert [x["name"] for x in r["intents"]] == ["u"] and [x["name"] for x in r["summaries"]] == ["e"], r


@test
def insights_report_returns_only_the_fields_the_page_shows():
    """The route is public. Per-session detail (userMessages = the QA prompts, approachTaken, finalOutcome,
    root causes with session ids) must not leave the Lambda."""
    bid = "ops_console_insights_dddddd-abcdef1234"
    sess = [{"sessionId": "qa-ci-1", "userMessages": ["SECRET PROMPT"], "approachTaken": "a", "finalOutcome": "o",
             "explanation": "x", "fixType": "f", "recommendation": "r", "failureSpans": []}]
    get = {"batchEvaluationId": bid, "batchEvaluationArn": "a", "batchEvaluationName": "ops_console_insights_dddddd",
           "status": "COMPLETED", "createdAt": NOW,
           "failureAnalysisResult": {"failures": [{"clusterId": 1, "name": "f", "description": "d", "affectedSessionCount": 2,
                                                   "subCategories": [{"clusterId": 2, "name": "s", "description": "d",
                                                                      "affectedSessionCount": 1, "rootCauses": [{"affectedSessions": sess}]}]}]},
           "userIntentResult": {"userIntents": [{"clusterId": 1, "name": "u", "description": "d", "affectedSessionCount": 1, "affectedSessions": sess}]},
           "executionSummaryResult": {"executionSummaries": [{"clusterId": 1, "name": "e", "description": "d", "affectedSessionCount": 3, "affectedSessions": sess}]}}
    setup(gets={bid: get})
    r = lf.get_insights_report(bid)
    for k in ("failures", "intents", "summaries"):
        for x in r[k]:
            assert set(x) == {"name", "description", "affectedSessionCount"}, (k, x)
    assert "SECRET PROMPT" not in json.dumps(r) and "qa-ci-1" not in json.dumps(r), r


@test
def insights_report_get_refuses_ids_that_are_not_ours():
    d = setup()
    r = lf.get_insights_report("llmops_be_data_prep_22b745-0df3414b61")
    assert "error" in r, r
    assert not d.ops("GetBatchEvaluation"), "read a batch evaluation the console does not own"


@test
def insights_listing_shows_only_insights_runs():
    rows = [{"batchEvaluationId": f"{n}-abcdef1234", "batchEvaluationArn": "a", "batchEvaluationName": n, "status": "COMPLETED",
             "createdAt": NOW - dt.timedelta(minutes=i)} for i, n in enumerate(
                 ["ops_console_insights_eeeeee", "ops_console_score_ffffff", "llmops_be_x", "ui_qa_insights_abc123"])]
    setup(batches=rows)
    assert [r["name"] for r in lf.list_insights_reports()] == ["ops_console_insights_eeeeee", "ui_qa_insights_abc123"]


# ── item 11: system-prompt recommendation ───────────────────────────────────────────────────────────────────────
@test
def recommendation_starts_a_valid_request_from_the_live_prompt_and_runtime_traces():
    d = setup()
    r = lf.start_native_recommendation(NOW.isoformat())
    (req,) = d.ops("StartRecommendation")
    assert req["name"].startswith(SPEC["recommendation"]["namePrefix"]) and req["type"] == SPEC["recommendation"]["type"]
    sp = req["recommendationConfig"]["systemPromptRecommendationConfig"]
    assert sp["systemPrompt"] == {"text": LIVE_PROMPT}, sp["systemPrompt"]
    cw = sp["agentTraces"]["cloudwatchLogs"]
    assert cw["logGroupArns"] == [f"arn:aws:logs:us-east-1:123456789012:log-group:{LOG_GROUP}"], cw
    assert cw["serviceNames"] == [SERVICE], cw
    assert cw["endTime"] == NOW and cw["endTime"] - cw["startTime"] == dt.timedelta(hours=SPEC["recommendation"]["lookbackHours"]), cw
    assert sp["evaluationConfig"] == {"evaluators": [{"evaluatorArn": SPEC["recommendation"]["evaluatorArn"]}]}
    assert r == {"id": req["name"] + "-ABCDEF1234", "status": "PENDING", "sessionsInWindow": len(QA_SIDS)}, r


@test
def recommendation_refuses_when_the_window_holds_too_many_sessions():
    d = setup(sids=[f"s{i}" for i in range(SPEC["recommendation"]["maxSessionsInWindow"] + 1)])
    r = lf.start_native_recommendation(NOW.isoformat())
    assert "error" in r and r.get("httpStatus") == 400, r
    assert not d.ops("StartRecommendation")


@test
def recommendation_refuses_with_an_empty_window():
    d = setup(sids=[])
    r = lf.start_native_recommendation(NOW.isoformat())
    assert "error" in r and r.get("httpStatus") == 400, r
    assert not d.ops("StartRecommendation")


@test
def recommendation_listing_shows_only_ours_without_an_apply_handle():
    rec = {"recommendationId": "ops_console_rec_aaaaaa-ABCDEF1234", "recommendationArn": "a", "name": "ops_console_rec_aaaaaa",
           "type": "SYSTEM_PROMPT_RECOMMENDATION", "status": "COMPLETED", "createdAt": NOW, "updatedAt": NOW}
    other = dict(rec, recommendationId="llmops_rec_10ceb9-ABCDEF1234", name="llmops_rec_10ceb9")
    get = dict(rec, recommendationConfig={}, recommendationResult={"systemPromptRecommendationResult": {
        "recommendedSystemPrompt": "NEW PROMPT", "explanation": "because"}})
    setup(recs=[rec, other], gets={rec["recommendationId"]: get})
    out = lf.list_native_recommendations()
    assert [n["name"] for n in out] == ["ops_console_rec_aaaaaa"], out
    assert out[0]["explanation"] == "because" and out[0]["recommendedPromptChars"] == len("NEW PROMPT"), out
    assert "recommendedPrompt" not in out[0], "the frontend shows an apply button when recommendedPrompt is present"


@test
def apply_is_refused_and_never_writes_the_harness():
    setup()
    r = lf.apply_native_recommendation("ops_console_rec_aaaaaa-ABCDEF1234", NOW.isoformat())
    assert r.get("error") == SPEC["apply"]["error"] and r.get("httpStatus") == 403, r
    assert not lf.ctl.updates


# ── shared ──────────────────────────────────────────────────────────────────────────────────────────────────────
@test
def an_sdk_without_the_operations_says_so_honestly():
    d = setup(missing=True)
    for fn in (lf.start_batch_eval, lf.start_insights_report, lambda: lf.start_native_recommendation(NOW.isoformat())):
        r = fn()
        assert r.get("httpStatus") == 503 and "boto3" in r.get("error", ""), r
    assert not d.calls


@test
def the_old_stub_claim_is_gone_from_the_source():
    src = (WT / "src/lambda_function.py").read_text()
    assert "not available in the current SDK version" not in src
    for call in ("data.start_batch_evaluation(", "data.start_recommendation(", "insights="):
        assert call in src, call


@test
def routes_return_the_function_status_and_require_sign_in():
    setup(sids=[])
    lf.cognito = type("C", (), {"get_user": lambda self, AccessToken: {"Username": "admin"} if AccessToken == "good" else (_ for _ in ()).throw(Exception("bad"))})()
    ev = lambda path, tok=None: {"requestContext": {"http": {"method": "POST", "path": path}},
                                 "headers": ({"authorization": f"Bearer {tok}"} if tok else {}), "body": "{}"}
    for path in ("/api/batch-eval", "/api/insights-report", "/api/native-rec", "/api/native-rec/apply"):
        assert lf.handler(ev(path), None)["statusCode"] == 401, path
    assert lf.handler(ev("/api/batch-eval", "good"), None)["statusCode"] == 400  # no QA sessions
    resp = lf.handler(ev("/api/native-rec/apply", "good"), None)
    assert resp["statusCode"] == 403 and "httpStatus" not in json.loads(resp["body"]), resp


@test
def insights_page_shows_reports_completed_with_errors():
    html = lf.FRONTEND_HTML
    i = html.index("async function loadInsightsReports(")
    body = html[i:html.index("\n}\n", i)]
    assert 'rs.find(r=>String(r.status).startsWith("COMPLETED"))' in body, "COMPLETED_WITH_ERRORS reports are never shown"


@test
def deploy_ships_every_spec_the_lambda_reads_at_import():
    src = (WT / "src/lambda_function.py").read_text()
    deploy = (WT / "deploy/deploy.sh").read_text()
    read = set(re.findall(r'"([a-z_]+_spec\.json)"', src))
    assert "eval_actions_spec.json" in read, read
    missing = [f for f in sorted(read) if f'src/{f}" "$BUILD/"' not in deploy]
    assert not missing, f"deploy.sh does not copy {missing}"
    stack = (WT / "cdk/stack.py").read_text()
    cp = re.search(r'"cp ([^"]+) /asset-output/"', stack)
    assert cp, "cdk/stack.py bundling no longer copies files with one cp"
    missing = [f for f in sorted(read) if f not in cp.group(1).split()]
    assert not missing, f"cdk/stack.py bundling does not copy {missing}"


for name, verdict, detail in results:
    print(f"{verdict}  {name}" + (f"  — {detail}" if detail else ""))
failed = [r for r in results if r[1] != "PASS"]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
