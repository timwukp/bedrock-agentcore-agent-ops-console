"""Run QA signs in through the broker's login handoff, so the model never sees the password (src/run_qa_spec.json
'handoff'; vendored src/qa_login_handoff_spec.json and src/qa_reset_broker_spec.json v2). Offline: all fakes.
Usage: python3 tests/test_run_qa_handoff.py [<worktree>]  (default: this repo). Exits 1 if any test fails."""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

WT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import FakeBroker, FakeClientError, FakeS3Lease  # noqa: E402

TARGET = "https://d0example.cloudfront.net"
os.environ.update({"ACCOUNT_ID": "123456789012", "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1",
                   "UI_HARNESS": "UITestAgentHarness-AAAAAAAAAA", "BUGFIX_HARNESS": "BugFixAgentHarness-BBBBBBBBBB",
                   "RUNS_TABLE": "AgentAdminRuns", "QA_BUCKET": "test-qa-bucket", "COGNITO_POOL_ID": "us-east-1_test",
                   "TARGET_REPO": "owner/repo", "AWS_LAMBDA_FUNCTION_NAME": "agent-cicd-admin",
                   "TARGET_URL": TARGET, "LOGIN_SECRET_ID": "app/login-creds-viewer"})
SPEC = json.loads((WT / "src/run_qa_spec.json").read_text())
LOCK = json.loads((WT / "src/harness_lock_spec.json").read_text())
BROKER = json.loads((WT / "src/qa_reset_broker_spec.json").read_text())
HO = json.loads((WT / "src/qa_login_handoff_spec.json").read_text())
HSPEC = SPEC["handoff"]
ROT = SPEC["rotation"]
for k in (SPEC["enable"]["env"], SPEC["qualifier"]["env"], ROT["env"], ROT["brokerFunctionEnv"], ROT["secretEnv"]):
    os.environ.pop(k, None)
spec = importlib.util.spec_from_file_location("lf", WT / "src/lambda_function.py")
lf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lf)
results = []


def test(fn):
    try:
        fn()
        results.append((fn.__name__, "PASS", ""))
    except Exception as e:  # noqa: BLE001
        results.append((fn.__name__, "FAIL", f"{type(e).__name__}: {e}"[:170]))
    finally:
        os.environ.pop(ROT["env"], None)
    return fn


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeTable:
    def __init__(self, items=None):
        self.items = {i["id"]: i for i in (items or [])}

    def update_item(self, **kw):
        item = self.items.setdefault(kw["Key"]["id"], {"id": kw["Key"]["id"]})
        vals = kw.get("ExpressionAttributeValues", {})
        if ":s" in vals:
            item["sessions"] = item.get("sessions", []) + vals[":s"]
        return {"Attributes": dict(item)} if kw.get("ReturnValues") == "ALL_NEW" else {}


# A harness stream that ended normally (run_qa_spec.json lease.normalEnd): only then is the lease released.
NORMAL_END = [{"messageStart": {"role": "assistant"}}, {"messageStop": {"stopReason": "end_turn"}},
              {"metadata": {"usage": {}}}]


class FakeData:
    def __init__(self, log, raise_exc=None, on_stream=None):
        self.invocations, self.log, self.raise_exc, self.on_stream = [], log, raise_exc, on_stream

    def invoke_harness(self, **kw):
        self.invocations.append(kw)
        self.log.append(("invoke",))
        if self.raise_exc:
            raise self.raise_exc

        def stream():
            if self.on_stream:
                self.on_stream()
            yield from NORMAL_END
        return {"stream": stream()}


def setup(answers=None, raise_exc=None, on_stream=None, preexisting=None, handoff=None, release=None):
    log = []
    s3 = FakeS3Lease()
    if preexisting is not None:
        s3.objects[LOCK["key"]] = (json.dumps(preexisting).encode(), '"e0"')
    orig_put, orig_del = s3.put_object, s3.delete_object

    def put(**kw):
        r = orig_put(**kw)
        log.append(("lease-put",))
        return r

    def delete(**kw):
        r = orig_del(**kw)
        log.append(("lease-delete",))
        return r
    s3.put_object, s3.delete_object = put, delete
    clock = Clock()
    lf.lock_s3, lf.broker_lambda, lf.LEASE_CLOCK = s3, FakeBroker(answers, log, handoff, release), clock
    lf.data = FakeData(log, raise_exc, on_stream)
    lf.runs_tbl = FakeTable([{"id": "b1", "concurrency": 1, "sessions": []}])
    return log, s3, clock


def run():
    lf.run_one_session("b1", 0, TARGET)
    return lf.runs_tbl.items["b1"]["sessions"][0]


def kinds(log):
    return [e[0] if e[0] != "rotate" else f"rotate:{'after' if e[1] else 'before'}" for e in log]


def lease_body(owner="ci:1", run_id="qa-ci-x", expires_in=600, clock=None):
    now = (clock or Clock())()
    f = lambda t: __import__("time").strftime(LOCK["timeFormat"], __import__("time").gmtime(int(t)))  # noqa: E731
    return {"owner": owner, "runId": run_id, "acquiredAt": f(now - 60), "expiresAt": f(now + expires_in)}



URL, KEY = FakeBroker.HANDOFF_URL, "handoff/0123456789abcdef0123456789abcdef.json"


def prompt_text():
    (call,) = lf.data.invocations
    return call["messages"][0]["content"][0]["text"]


@test
def the_vendored_template_is_the_pinned_one():
    assert hashlib.sha256(HO["template"].encode()).hexdigest() == HO["templateSha256"]
    assert set(BROKER["actions"]) >= {"rotate", HSPEC["action"], HSPEC["releaseAction"]}, BROKER["actions"]


@test
def a_drifted_template_stops_the_lambda_at_import():
    """The import-time pin, not just this file's own read: a copy whose template changed must not load at all."""
    import shutil
    import tempfile
    d = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
    for f in (WT / "src").iterdir():
        if f.is_file():
            shutil.copy(f, d / f.name)
    s = json.loads((d / "qa_login_handoff_spec.json").read_text())
    s["template"] = s["template"].replace("fetch(", "fetch( ", 1)  # sha256 no longer matches templateSha256
    (d / "qa_login_handoff_spec.json").write_text(json.dumps(s))
    sp = importlib.util.spec_from_file_location("lf_drift", d / "lambda_function.py")
    m = importlib.util.module_from_spec(sp)
    try:
        sp.loader.exec_module(m)
    except RuntimeError as e:
        assert "templateSha256" in str(e), e
    else:
        raise AssertionError("a drifted sign-in template loaded")


@test
def handoff_comes_after_rotate_before_and_release_before_rotate_after():
    log, s3, _ = setup()
    s = run()
    k = kinds(log)
    assert k == ["lease-put", "rotate:before", "handoff", "lease-put", "invoke", "release-handoff", "rotate:after",
                 "lease-delete"], k
    h = [r for r in lf.broker_lambda.requests if r["action"] == HSPEC["action"]]
    rel = [r for r in lf.broker_lambda.requests if r["action"] == HSPEC["releaseAction"]]
    assert h == [{"function": ROT["brokerFunctionDefault"], "action": "handoff", "secret": ROT["secretDefault"],
                  "runId": s["session"]}], h
    assert rel == [{"function": ROT["brokerFunctionDefault"], "action": "release-handoff", "key": KEY,
                    "runId": s["session"]}], rel
    assert s["status"] == "done" and s["harnessEnded"] is True, s


@test
def the_prompt_carries_the_exact_script_and_no_secret_store():
    setup()
    run()
    text = prompt_text()
    script = HO["template"].replace(HO["placeholder"], URL)
    assert script in text, "the fixed sign-in script is not in the prompt verbatim"
    low = text.lower()
    for word in HO["forbiddenInToolInput"] + ["secrets manager", os.environ["LOGIN_SECRET_ID"].lower()]:
        assert word.lower() not in low, word
    # the guard's match rule (qa_login_handoff_spec.json "match"): placeholder back in, sha equals the pin
    i = text.index(script)
    assert hashlib.sha256(text[i:i + len(script)].replace(URL, HO["placeholder"]).encode()).hexdigest() == HO["templateSha256"]


@test
def the_prompt_follows_v3_no_read_no_click_stop_on_false():
    setup()
    run()
    text = prompt_text()
    for needle in ("do not click Sign in", "no get_html, get_text", "submitted", "cleared", "STOP", "Do not run the script again"):
        assert needle in text, needle
    assert {"submitted", "cleared"} <= set(HO["returnKeys"]), HO["returnKeys"]
    assert "then click Sign in" not in text.lower()


def _ev(script):
    return {"tool": "browser", "input": {"browser_input": {"action": {"type": "evaluate", "script": script}}}}


SCRIPT = HO["template"].replace(HO["placeholder"], URL)


@test
def the_audit_exempts_the_exact_signin_script():
    a = lf.audit_actions([_ev(SCRIPT), _ev("document.title")])
    assert a["readonly"] == "ok" and a["violations"] == [], a


@test
def the_audit_still_flags_a_changed_or_wrapped_signin_script():
    changed = SCRIPT.replace("fetch(", "fetch( ", 1)
    wrapped = SCRIPT + "\n;document.querySelector('button.delete').click();"
    for bad in (changed, wrapped):
        a = lf.audit_actions([_ev(bad)])
        assert a["readonly"] == "violated", (len(bad), a)


@test
def the_audit_still_flags_the_template_with_a_url_outside_the_pattern():
    other = HO["template"].replace(HO["placeholder"], "https://evil.example.com/handoff/0123456789abcdef0123456789abcdef.json?X-Amz-Expires=300")
    assert lf.audit_actions([_ev(other)])["readonly"] == "violated"


@test
def other_write_scripts_are_still_flagged_next_to_the_signin_script():
    a = lf.audit_actions([_ev(SCRIPT), _ev("document.querySelector('#delete').click()")])
    assert a["readonly"] == "violated" and len(a["violations"]) == 1, a


NAV_CLICK = "document.querySelector('nav a[href=\"/settings\"], a[href=\"/settings\"]').click()"
FETCH_WRAP = "const of = window.fetch; window.fetch = function(...a){ return of.apply(this, a).catch(e => { window.__e = e; throw e; }); };"


@test
def a_js_method_call_next_to_a_nav_click_is_not_a_write():
    # batch 5fa67ae4dc65 call #08: Function.prototype.apply read as the "apply" control
    for js in (FETCH_WRAP, "const f = g.call(this, 1);", "const h = k.bind(this);"):
        a = lf.audit_actions([_ev(js + " " + NAV_CLICK)])
        assert a["readonly"] == "ok", (js, a)


@test
def the_audit_uses_the_guard_specs_jsMethodCall_pattern():
    # One source (VENDORED.json 'guard'): the console audit and qa_tool_guard strip the same method-call form.
    guard = json.loads((WT / "src/qa_tool_guard_spec.json").read_text())
    assert lf.JS_METHOD_CALL.pattern == guard["patterns"]["jsMethodCall"] == r"\.(?:apply|call|bind)\s*\(", lf.JS_METHOD_CALL
    assert lf.JS_METHOD_CALL.flags & re.I == 0, "case-sensitive, as in the guard"


@test
def a_real_apply_or_delete_click_is_still_a_write():
    for js in ("document.querySelector('#apply').click()",
               "document.querySelector('[aria-label=Apply]').click()",
               "x.call(this); document.querySelector('#delete').click()",
               FETCH_WRAP + " document.querySelector('button.apply-btn').click()",
               "apply(cfg); document.querySelector('nav a').click()"):
        assert lf.audit_actions([_ev(js)])["readonly"] == "violated", js


@test
def the_signin_script_with_params_is_still_audited():
    ev = _ev(SCRIPT)
    ev["input"]["browser_input"]["action"]["params"] = {"x": "fetch('/api/settings', {method: 'POST'})"}
    assert lf.audit_actions([ev])["readonly"] == "violated"


@test
def the_record_keeps_the_version_but_never_the_url_or_key():
    setup()
    s = run()
    blob = json.dumps(s, default=str) + json.dumps(lf.runs_tbl.items, default=str)
    assert URL not in blob and KEY not in blob and "X-Amz-Signature" not in blob, "a credential reached the record"
    assert s[HSPEC["recordField"]] == "v-handoff", s


@test
def a_refused_handoff_means_no_invoke_and_no_held_lease():
    log, s3, _ = setup(handoff=[{"ok": False, "error": "forbidden-secret"}])
    s = run()
    assert "invoke" not in kinds(log) and s3.lease() is None, kinds(log)
    assert s["status"].startswith(HSPEC["failedStatus"].split("{")[0]) and "forbidden-secret" in s["status"], s
    assert s["harnessEnded"] is True and s["rotation"]["after"] == "ok", s


@test
def an_unreachable_broker_on_handoff_means_no_invoke():
    log, s3, _ = setup(handoff=[RuntimeError("timeout")])
    s = run()
    assert "invoke" not in kinds(log) and s3.lease() is None and s["status"].startswith("error: login handoff"), s


@test
def a_url_outside_the_pattern_is_refused_before_the_model_sees_it():
    for bad in ["http://b.s3.amazonaws.com/handoff/0123456789abcdef0123456789abcdef.json?X-Amz-Expires=300",
                URL.replace("X-Amz-Expires=300", "X-Amz-Expires=3600"),
                URL + '"+alert(1)+"', URL.replace("handoff/", "other/"), URL + "\\"]:
        log, s3, _ = setup(handoff=[{"ok": True, "url": bad, "key": KEY, "versionId": "v"}])
        s = run()
        assert "invoke" not in kinds(log), (bad, kinds(log))
        assert s["status"].startswith("error: login handoff"), (bad, s["status"])


@test
def a_handoff_reply_without_a_key_is_refused():
    log, s3, _ = setup(handoff=[{"ok": True, "url": URL, "versionId": "v"}])
    s = run()
    assert "invoke" not in kinds(log) and s["status"].startswith("error: login handoff"), s


@test
def the_handoff_is_released_even_when_the_harness_call_raises():
    log, s3, _ = setup(raise_exc=RuntimeError("stream broke"))
    s = run()
    k = kinds(log)
    assert "release-handoff" in k and k.index("release-handoff") < k.index("rotate:after"), k


@test
def a_failed_release_is_recorded_and_does_not_mask_the_run():
    log, s3, _ = setup(release=[{"ok": False, "error": "lease-not-yours"}])
    s = run()
    assert s["status"] == "done" and s.get("handoffRelease", "").startswith("failed"), s


@test
def manual_rotation_still_signs_in_through_the_handoff():
    os.environ[ROT["env"]] = "manual"
    log, s3, _ = setup()
    s = run()
    k = kinds(log)
    assert "handoff" in k and not any(x.startswith("rotate") for x in k) and "invoke" in k, k
    assert HSPEC["requiredInManualRotation"] is True



w = max(len(n) for n, _, _ in results)
for n, r, why in results:
    print(f"  {r}  {n:<{w}}  {why}")
fails = sum(1 for _, r, _ in results if r == "FAIL")
print(f"{len(results) - fails}/{len(results)} passed")
sys.exit(1 if fails else 0)
