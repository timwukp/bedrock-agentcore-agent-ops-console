"""POST /api/limits caps timeoutSeconds at the CI lease hold (src/run_qa_spec.json "limits"). Offline: every AWS client
is a fake. Usage: python3 tests/test_update_limits.py [<worktree>]  (default: this repo). Exits 1 if any test fails."""
import importlib.util
import json
import os
import sys
from pathlib import Path

WT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
os.environ.update({"ACCOUNT_ID": "123456789012", "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1",
                   "UI_HARNESS": "UITestAgentHarness-AAAAAAAAAA", "BUGFIX_HARNESS": "BugFixAgentHarness-BBBBBBBBBB",
                   "RUNS_TABLE": "AgentAdminRuns", "QA_BUCKET": "test-qa-bucket", "COGNITO_POOL_ID": "us-east-1_test",
                   "TARGET_REPO": "owner/repo", "AWS_LAMBDA_FUNCTION_NAME": "agent-cicd-admin",
                   "TARGET_URL": "https://d0example.cloudfront.net", "LOGIN_SECRET_ID": "app/login-creds-viewer"})
_SPEC = json.loads((WT / "src/run_qa_spec.json").read_text())
LIM = dict(_SPEC["limits"], harnessTimeoutSeconds=_SPEC["lease"]["harnessTimeoutSeconds"])
spec = importlib.util.spec_from_file_location("lf", WT / "src/lambda_function.py")
lf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lf)
UI, BF = os.environ["UI_HARNESS"], os.environ["BUGFIX_HARNESS"]
results = []


def test(fn):
    try:
        fn()
        results.append((fn.__name__, "PASS", ""))
    except Exception as e:  # noqa: BLE001
        results.append((fn.__name__, "FAIL", f"{type(e).__name__}: {e}"[:200]))
    return fn


class FakeCtl:
    def __init__(self):
        self.updates = []

    def update_harness(self, **kw):
        self.updates.append(kw)


class FakeCognito:
    def get_user(self, AccessToken):
        if AccessToken != "good":
            raise Exception("bad token")
        return {"Username": "admin"}


def fresh():
    lf.ctl, lf.cognito = FakeCtl(), FakeCognito()
    return lf.ctl


def post(body):
    return lf.handler({"requestContext": {"http": {"method": "POST", "path": "/api/limits"}},
                       "headers": {"authorization": "Bearer good"}, "body": json.dumps(body)}, None)


@test
def the_cap_is_the_ci_lease_hold():
    assert LIM["harnessTimeoutSeconds"] == 3600 and LIM["timeoutSecondsMin"] == 1, LIM
    assert "harnessTimeoutSeconds" not in _SPEC["limits"], "one source: the cap is lease.harnessTimeoutSeconds"


@test
def the_cap_itself_is_accepted_for_both_harnesses():
    for hid in (UI, BF):
        ctl = fresh()
        assert lf.update_limits(hid, None, LIM["harnessTimeoutSeconds"]) == {"ok": True}
        assert ctl.updates[-1]["timeoutSeconds"] == LIM["harnessTimeoutSeconds"], ctl.updates


@test
def above_the_cap_is_refused_and_writes_nothing():
    for hid in (UI, BF):
        for bad in (LIM["harnessTimeoutSeconds"] + 1, 7200, 28800):
            ctl = fresh()
            r = lf.update_limits(hid, None, bad)
            assert r.get("httpStatus") == LIM["status"] and "error" in r, (hid, bad, r)
            assert not ctl.updates, (hid, bad)


@test
def below_the_floor_and_non_integers_are_refused():
    for bad in (0, -5, 3600.5, "3600.0", "abc", True, [3600], {"s": 1}):
        ctl = fresh()
        r = lf.update_limits(UI, None, bad)
        assert r.get("httpStatus") == LIM["status"], (bad, r)
        assert not ctl.updates, bad


@test
def a_digit_string_is_accepted():
    ctl = fresh()
    assert lf.update_limits(UI, None, "1800") == {"ok": True}
    assert ctl.updates[-1]["timeoutSeconds"] == 1800


@test
def a_bad_timeout_does_not_let_max_iterations_through_alone():
    ctl = fresh()
    r = lf.update_limits(UI, 50, 9999)
    assert "error" in r and not ctl.updates, r


@test
def a_valid_timeout_and_max_iterations_are_written_together():
    ctl = fresh()
    assert lf.update_limits(UI, 40, 1200) == {"ok": True}
    assert len(ctl.updates) == 1 and ctl.updates[0]["timeoutSeconds"] == 1200 and ctl.updates[0]["maxIterations"] == 40


@test
def the_route_returns_400_for_a_wrong_type():
    ctl = fresh()
    for bad in ("abc", 3600.5, True):
        assert post({"id": UI, "timeout": bad})["statusCode"] == LIM["status"], bad
    assert not ctl.updates


@test
def max_iterations_alone_is_unchanged_behaviour():
    ctl = fresh()
    assert lf.update_limits(UI, 50, None) == {"ok": True}
    assert ctl.updates[-1]["maxIterations"] == 50 and "timeoutSeconds" not in ctl.updates[-1]


@test
def an_unmanaged_harness_is_still_refused():
    ctl = fresh()
    r = lf.update_limits("OtherHarness-CCCCCCCCCC", None, 600)
    assert r.get("error") == "harness not managed by this console" and not ctl.updates, r


@test
def the_route_returns_400_for_over_the_cap_and_403_for_unmanaged():
    ctl = fresh()
    resp = post({"id": UI, "timeout": 7200})
    assert resp["statusCode"] == LIM["status"], resp
    body = json.loads(resp["body"])
    assert "httpStatus" not in body and str(LIM["harnessTimeoutSeconds"]) in body["error"], body
    assert post({"id": "OtherHarness-CCCCCCCCCC", "timeout": 600})["statusCode"] == 403
    assert post({"id": UI, "timeout": 3600})["statusCode"] == 200
    assert [u.get("timeoutSeconds") for u in ctl.updates] == [3600], ctl.updates


for name, verdict, detail in results:
    print(f"{verdict}  {name}" + (f"  — {detail}" if detail else ""))
failed = [r for r in results if r[1] != "PASS"]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
