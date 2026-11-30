"""Run QA never releases the lease while its harness session may still run, and its harness client does not give up
on botocore's 60 s default read timeout (src/run_qa_spec.json 'harnessClient', 'lease.extendAtInvoke',
'lease.release', 'lease.normalEnd'). Offline: all fakes.
Usage: python3 tests/test_run_qa_deadline.py [<worktree>]  (default: this repo). Exits 1 if any test fails."""
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

WT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import FakeBroker, FakeClientError, FakeS3Lease  # noqa: E402

TARGET = "https://d0example.cloudfront.net"
os.environ.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",  # offline: CI has no credentials, and no test may reach a real account
                   "ACCOUNT_ID": "123456789012", "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1",
                   "UI_HARNESS": "UITestAgentHarness-AAAAAAAAAA", "BUGFIX_HARNESS": "BugFixAgentHarness-BBBBBBBBBB",
                   "RUNS_TABLE": "AgentAdminRuns", "QA_BUCKET": "test-qa-bucket", "COGNITO_POOL_ID": "us-east-1_test",
                   "TARGET_REPO": "owner/repo", "AWS_LAMBDA_FUNCTION_NAME": "agent-cicd-admin",
                   "TARGET_URL": TARGET, "LOGIN_SECRET_ID": "app/login-creds-viewer"})
SPEC = json.loads((WT / "src/run_qa_spec.json").read_text())
LOCK = json.loads((WT / "src/harness_lock_spec.json").read_text())
LEASE = SPEC["lease"]
ROT = SPEC["rotation"]
for k in (SPEC["enable"]["env"], SPEC["qualifier"]["env"], ROT["env"], ROT["brokerFunctionEnv"], ROT["secretEnv"]):
    os.environ.pop(k, None)
spec = importlib.util.spec_from_file_location("lf", WT / "src/lambda_function.py")
lf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lf)
REAL_DATA = lf.data  # the client the module built, before any test replaces it
results = []
LAMBDA_TIMEOUT = 900  # the Lambda maximum; deploy.sh and cdk/stack.py must both ship it


def test(fn):
    try:
        fn()
        results.append((fn.__name__, "PASS", ""))
    except Exception as e:  # noqa: BLE001
        results.append((fn.__name__, "FAIL", f"{type(e).__name__}: {e}"[:170]))
    return fn


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeTable:
    """Applies the session append (:s) and the harnessEnded marker (#he = :he). `fail_marker` makes the marker write
    raise, like a throttled or refused DynamoDB call."""
    def __init__(self, fail_marker=False):
        self.items = {"b1": {"id": "b1", "concurrency": 1, "sessions": []}}
        self.fail_marker = fail_marker

    def update_item(self, **kw):
        item = self.items.setdefault(kw["Key"]["id"], {"id": kw["Key"]["id"]})
        vals, names = kw.get("ExpressionAttributeValues", {}), kw.get("ExpressionAttributeNames", {})
        if ":he" in vals and ":s" not in vals and self.fail_marker:
            raise FakeClientError("ProvisionedThroughputExceededException", 400)
        if ":he" in vals:
            item[names["#he"]] = vals[":he"]
        if ":s" in vals:
            item["sessions"] = item.get("sessions", []) + vals[":s"]
        return {"Attributes": dict(item)} if kw.get("ReturnValues") == "ALL_NEW" else {}


def read_timeout():
    from botocore.exceptions import ReadTimeoutError
    return ReadTimeoutError(endpoint_url="https://bedrock-agentcore.us-east-1.amazonaws.com/harnesses/invoke")


class FakeData:
    """invoke_harness answers a stream of `events`; an Exception in the list is raised at that point (a read timeout
    mid-stream). `invoke_exc` is raised by invoke_harness itself. `on_invoke` runs when the call is made."""
    def __init__(self, log, events, invoke_exc=None, on_invoke=None, on_stream=None):
        self.invocations, self.log, self.events = [], log, list(events)
        self.invoke_exc, self.on_invoke, self.on_stream = invoke_exc, on_invoke, on_stream

    def invoke_harness(self, **kw):
        self.invocations.append(kw)
        self.log.append(("invoke",))
        if self.on_invoke:
            self.on_invoke()
        if self.invoke_exc:
            raise self.invoke_exc

        def stream():
            for ev in self.events:
                if self.on_stream:
                    self.on_stream(ev)
                if isinstance(ev, BaseException):
                    raise ev
                yield ev
        return {"stream": stream()}


def turn(reason="end_turn", metadata=True, hooks_between=0):
    ev = [{"messageStart": {"role": "assistant"}},
          {"contentBlockStart": {"contentBlockIndex": 0, "start": {}}},
          {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "PASS overview"}}},
          {"contentBlockStop": {"contentBlockIndex": 0}},
          {"messageStop": {"stopReason": reason}}]
    ev += [{"hookEvent": {"hookEventId": f"h{k}", "name": "other_hook", "type": "after_model_call"}}
           for k in range(hooks_between)]
    if metadata:
        ev.append({"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5}}})
    return ev


TOOL_CYCLE = [{"messageStart": {"role": "assistant"}},
              {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": "browser"}}}},
              {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": json.dumps(
                  {"browser_input": {"action": {"type": "navigate", "url": TARGET + "/"}}})}}}},
              {"contentBlockStop": {"contentBlockIndex": 0}},
              {"messageStop": {"stopReason": "tool_use"}},
              {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5}}}]


def setup(events=(), invoke_exc=None, on_invoke=None, on_stream=None, s3=None):
    log = []
    s3 = s3 or FakeS3Lease()
    orig_put, orig_get, orig_del = s3.put_object, s3.get_object, s3.delete_object

    def put(**kw):
        r = orig_put(**kw)
        log.append(("lease-put",))
        return r

    def get(**kw):
        log.append(("lease-get",))
        return orig_get(**kw)

    def delete(**kw):
        r = orig_del(**kw)
        log.append(("lease-delete",))
        return r
    s3.put_object, s3.get_object, s3.delete_object = put, get, delete
    clock = Clock()
    lf.lock_s3, lf.broker_lambda, lf.LEASE_CLOCK = s3, FakeBroker(None, log), clock
    lf.data = FakeData(log, events, invoke_exc, on_invoke, on_stream)
    lf.runs_tbl = FakeTable()
    return log, s3, clock


def run():
    lf.run_one_session("b1", 0, TARGET)
    return lf.runs_tbl.items["b1"]["sessions"][0]


def markers():
    """{session id: harnessEnded} from the batch item's harnessEnded_<sid> markers."""
    return {k[len("harnessEnded_"):]: v for k, v in lf.runs_tbl.items["b1"].items() if k.startswith("harnessEnded_")}


def interrupted_run():
    """run_one_session under a BaseException: it must propagate, and nothing after finally runs."""
    try:
        lf.run_one_session("b1", 0, TARGET)
    except BaseException as e:  # noqa: BLE001
        return e
    return None


def kinds(log):
    return [e[0] if e[0] != "rotate" else f"rotate:{'after' if e[1] else 'before'}" for e in log]


def expiry(lease):
    import calendar
    return calendar.timegm(time.strptime(lease["expiresAt"], LOCK["timeFormat"]))


def hold_target(clock_t):
    return int(clock_t) + LEASE["harnessTimeoutSeconds"] + LOCK["clockSkewSeconds"]


def assert_held(s, s3, clock_t):
    lease = s3.lease()
    assert lease is not None, "the lease was released while the harness session may still run"
    assert lease["runId"] == s["session"], lease
    assert expiry(lease) >= hold_target(clock_t), (lease["expiresAt"], hold_target(clock_t))
    assert s.get("harnessEnded") is False, s.get("harnessEnded")
    assert lease["expiresAt"] in s.get("note", "") and LEASE["heldNote"].split("{")[0] in s.get("note", ""), s.get("note")
    assert s["rotation"]["after"] == "ok", "rotate-after must still run when the lease is held"


def assert_released(s, s3):
    assert s3.lease() is None, f"lease left behind after a normal end: {s3.lease()}"
    assert s.get("harnessEnded") is True, s.get("harnessEnded")


# ── the contract, as data ────────────────────────────────────────────────────────────────
@test
def spec_carries_the_client_and_lease_contract():
    hc = SPEC["harnessClient"]
    assert hc["readTimeoutSeconds"] >= 300 and hc["retries"] == 0 and hc["tcpKeepalive"] is True, hc
    assert hc["readTimeoutSeconds"] < LAMBDA_TIMEOUT, "a read timeout as long as the Lambda can never fire before it"
    assert LEASE["extendAtInvoke"] is True and LEASE["release"] == "normal-end-only", LEASE
    assert set(LEASE["normalEnd"]["stopReasons"]) == {"end_turn", "max_tokens", "stop_sequence", "hook_stopped"}
    assert "tool_use" not in LEASE["normalEnd"]["stopReasons"]
    assert "harnessTimeoutSeconds" not in SPEC.get("limits", {}), "one source: Save limits caps at lease.harnessTimeoutSeconds (#16)"
    o = SPEC["order"]
    assert o.index("check lease") < o.index("extend lease") < o.index("invoke harness"), o


@test
def data_client_uses_the_spec_config_not_the_60s_default():
    hc, cfg = SPEC["harnessClient"], REAL_DATA.meta.config
    assert cfg.read_timeout == hc["readTimeoutSeconds"], f"read_timeout {cfg.read_timeout}"
    assert cfg.connect_timeout == hc["connectTimeoutSeconds"], f"connect_timeout {cfg.connect_timeout}"
    assert cfg.tcp_keepalive is True, f"tcp_keepalive {cfg.tcp_keepalive}"
    r = cfg.retries or {}  # botocore stores max_attempts N (retries) as total_max_attempts N + 1
    assert r.get("total_max_attempts", r.get("max_attempts", -2) + 1) == hc["retries"] + 1, f"retries {cfg.retries}"
    assert REAL_DATA.meta.service_model.service_name == "bedrock-agentcore"


@test
def data_client_makes_exactly_one_attempt():
    """retries 0 must mean one HTTP attempt: a retried InvokeHarness would start a second harness session."""
    from botocore.exceptions import ConnectTimeoutError
    attempts = []

    def refuse(request, **kw):
        attempts.append(request.url)
        raise ConnectTimeoutError(endpoint_url=request.url)
    REAL_DATA.meta.events.register_first("before-send.bedrock-agentcore.InvokeHarness", refuse)
    try:
        try:
            REAL_DATA.invoke_harness(harnessArn=lf.UI_HARNESS_ARN, runtimeSessionId="x" * 40,
                                     messages=[{"role": "user", "content": [{"text": "hi"}]}])
        except ConnectTimeoutError:
            pass
    finally:
        REAL_DATA.meta.events.unregister("before-send.bedrock-agentcore.InvokeHarness", refuse)
    assert len(attempts) == 1, f"{len(attempts)} attempts"



@test
def spec_files_have_no_duplicate_keys():
    """json.load keeps the last of two equal keys silently; a merge can create one (lease.harnessTimeoutSeconds did)."""
    def strict(pairs):
        keys = [k for k, _ in pairs]
        dup = sorted({k for k in keys if keys.count(k) > 1})
        assert not dup, f"duplicate keys {dup}"
        return dict(pairs)
    for p in sorted((WT / "src").glob("*.json")):
        json.loads(p.read_text(), object_pairs_hook=strict)

@test
def lambda_timeout_is_900_in_both_deploy_paths():
    sh = (WT / "deploy/deploy.sh").read_text().replace("\\\n", " ")
    create = re.search(r"aws lambda create-function [^\n]*", sh).group(0)
    assert re.search(rf"--timeout {LAMBDA_TIMEOUT}\b", create), "deploy.sh create-function timeout"
    update = [ln for ln in sh.splitlines() if "aws lambda update-function-configuration" in ln]
    assert update and all(re.search(rf"--timeout {LAMBDA_TIMEOUT}\b", ln) for ln in update), \
        "deploy.sh update path keeps the old timeout on an existing function"
    stack = (WT / "cdk/stack.py").read_text()
    m = re.search(r"timeout=cdk\.Duration\.(seconds|minutes)\((\d+)\)", stack)
    assert m and int(m.group(2)) * (60 if m.group(1) == "minutes" else 1) == LAMBDA_TIMEOUT, m and m.group(0)


# ── extend at invoke ─────────────────────────────────────────────────────────────────────
@test
def lease_is_extended_and_confirmed_before_the_invoke():
    seen = {}
    log, s3, clock = setup(turn(), on_invoke=lambda: seen.update(s3.lease() or {}))
    s = run()
    assert seen and seen["runId"] == s["session"], seen
    assert expiry(seen) >= hold_target(clock.t), (seen.get("expiresAt"), hold_target(clock.t))
    k = kinds(log)
    i = k.index("invoke")
    assert k[:i] == ["lease-put", "rotate:before", "handoff", "lease-put", "lease-get"], k


@test
def an_unconfirmed_extension_means_no_invoke():
    class StaleS3(FakeS3Lease):  # S3 answers the extension with an ETag, but the re-read shows the old expiry
        def put_object(self, Bucket, Key, Body, **kw):
            cur = self.objects.get(Key)
            r = super().put_object(Bucket=Bucket, Key=Key, Body=Body, **kw)
            if cur is not None and expiry(json.loads(Body)) >= hold_target(Clock().t):
                self.objects[Key] = (cur[0], r["ETag"])
            return r
    log, s3, clock = setup(turn(), s3=StaleS3())
    s = run()
    assert lf.data.invocations == [], "harness invoked on a lease that was not extended"
    assert s["status"] == LEASE["notExtendedStatus"], s["status"]
    assert s.get("harnessEnded") is True and s3.lease() is None, (s.get("harnessEnded"), s3.lease())


@test
def an_extension_refused_by_s3_means_no_invoke():
    class Refuse(FakeS3Lease):  # the second write of our lease (the extension) answers 412: someone moved
        n = 0

        def put_object(self, **kw):
            Refuse.n += 1
            if Refuse.n == 2:
                raise FakeClientError("PreconditionFailed", 412)
            return super().put_object(**kw)
    log, s3, clock = setup(turn(), s3=Refuse())
    s = run()
    assert lf.data.invocations == [], "harness invoked after the extension was refused"
    assert s["status"].startswith("error"), s["status"]


@test
def a_renewal_keeps_the_extended_expiry():
    locks = []
    cls = lf.RunQaLease
    orig = cls.__init__

    def capture(self, *a, **kw):
        orig(self, *a, **kw)
        locks.append(self)
    cls.__init__ = capture
    try:
        def beat(ev):
            if "metadata" in ev and locks:
                lf.LEASE_CLOCK.t += LOCK["renewEverySeconds"] + 1
                assert locks[0].renew(), "renewal failed"
                beat.lease = s3.lease()
        log, s3, clock = setup(turn(), on_stream=beat)
        start = clock.t
        run()
    finally:
        cls.__init__ = orig
    assert getattr(beat, "lease", None), "no renewal happened"
    assert expiry(beat.lease) >= hold_target(start), f"a renewal shortened the hold to {beat.lease['expiresAt']}"


@test
def a_heartbeat_during_the_extension_does_not_lose_the_lease():
    """The heartbeat thread renews while the extension's write is in flight. Unserialized, both write with the same
    ETag; the loser's 412 marks the lease lost and the run never reaches the harness."""
    import threading
    locks, beats = [], []
    cls = lf.RunQaLease
    orig = cls.__init__

    def capture(self, *a, **kw):
        orig(self, *a, **kw)
        locks.append(self)

    class Racy(FakeS3Lease):
        def put_object(self, **kw):
            if locks and locks[0].hold_until and not beats:  # the extension's write, not yet committed
                t = threading.Thread(target=lambda: beats.append(locks[0].renew()))
                beats.append(t)
                t.start()
                t.join(0.5)  # serialized: the renewal waits for the extension; unserialized: it commits first
            return super().put_object(**kw)
    cls.__init__ = capture
    try:
        # the renewal must land before the invoke, not after the release (where it would rightly fail)
        log, s3, clock = setup(turn(), s3=Racy(), on_invoke=lambda: beats[0].join(5))
        s = run()
    finally:
        cls.__init__ = orig
    assert len(beats) == 2, "the race was not staged"
    assert lf.data.invocations and s["lease"] == "ok", (s["status"], s["lease"])
    assert beats[1] is True, "the heartbeat's renewal failed after the extension"


def test_stream_end(events, consume=None):
    end = lf._StreamEnd()
    it = end.watch(iter(events))
    for k, _ in enumerate(it):
        if consume is not None and k + 1 >= consume:
            break
    return end.normal()


@test
def a_consumer_that_stops_early_is_not_a_clean_close():
    ev = turn() + [{"messageStart": {"role": "assistant"}}]
    assert test_stream_end(turn()) is True
    assert test_stream_end(ev, consume=len(ev) - 1) is False, "a stream read up to a normal end but not to its close"


# ── release only on a normal end ─────────────────────────────────────────────────────────
@test
def every_normal_stop_reason_releases():
    for reason in LEASE["normalEnd"]["stopReasons"]:
        log, s3, _ = setup(TOOL_CYCLE + turn(reason))
        s = run()
        assert_released(s, s3)
        assert kinds(log)[-2:] == ["rotate:after", "lease-delete"], (reason, kinds(log))


@test
def a_hook_event_between_the_stop_and_the_metadata_is_still_normal():
    log, s3, _ = setup(turn(hooks_between=1))
    assert_released(run(), s3)


@test
def a_stream_that_stops_on_tool_use_keeps_the_lease():
    log, s3, clock = setup(TOOL_CYCLE)
    s = run()
    assert_held(s, s3, clock.t)
    assert "lease-delete" not in kinds(log), kinds(log)


@test
def no_metadata_after_the_stop_keeps_the_lease():
    log, s3, clock = setup(turn(metadata=False))
    assert_held(run(), s3, clock.t)


@test
def a_message_after_the_last_stop_keeps_the_lease():
    log, s3, clock = setup(turn() + [{"messageStart": {"role": "assistant"}}])
    assert_held(run(), s3, clock.t)


@test
def an_empty_stream_keeps_the_lease():
    log, s3, clock = setup([])
    assert_held(run(), s3, clock.t)


@test
def a_read_timeout_mid_stream_keeps_the_lease_and_still_rotates():
    log, s3, clock = setup(TOOL_CYCLE + [read_timeout()])
    s = run()
    assert_held(s, s3, clock.t)
    assert s["status"].startswith("error"), s["status"]


@test
def an_error_after_a_normal_end_is_not_a_clean_close():
    log, s3, clock = setup(turn() + [read_timeout()])
    s = run()
    assert_held(s, s3, clock.t)


@test
def an_exception_event_in_the_stream_keeps_the_lease():
    log, s3, clock = setup(TOOL_CYCLE[:1] + [{"internalServerException": {"message": "boom"}}] + turn())
    assert_held(run(), s3, clock.t)


@test
def an_invoke_that_raises_keeps_the_lease():
    """The request may have reached the harness before the error (a read timeout on the first byte)."""
    log, s3, clock = setup(invoke_exc=read_timeout())
    s = run()
    assert_held(s, s3, clock.t)
    assert s["status"].startswith("error"), s["status"]


@test
def a_session_that_never_invoked_releases_and_says_ended():
    log, s3, _ = setup(turn())
    lf.broker_lambda = FakeBroker([{"ok": False, "error": "lease-not-yours"}], log)
    s = run()
    assert lf.data.invocations == [], "invoked without a fresh password"
    assert_released(s, s3)


# ── interruption leaves "not ended" (reviewer finding from the parallel CI fix) ─────────────────
@test
def the_marker_says_not_ended_before_the_invoke():
    seen = {}
    log, s3, _ = setup(turn(), on_invoke=lambda: seen.update(markers()))
    s = run()
    assert seen == {s["session"]: False}, f"no harnessEnded=false marker before invoke_harness: {seen}"


@test
def the_marker_flips_true_only_after_a_normal_end():
    log, s3, _ = setup(turn())
    s = run()
    assert markers() == {s["session"]: True}, markers()
    log, s3, _ = setup(TOOL_CYCLE)
    s = run()
    assert markers() == {s["session"]: False}, markers()


@test
def a_failed_marker_write_means_no_invoke():
    log, s3, _ = setup(turn())
    lf.runs_tbl = FakeTable(fail_marker=True)
    s = run()
    assert lf.data.invocations == [], "harness invoked with no harnessEnded=false marker written"
    assert s["status"].startswith("error") and s3.lease() is None and s["harnessEnded"] is True, (s["status"], s3.lease())


@test
def a_base_exception_mid_stream_keeps_the_lease():
    """A Lambda timeout, KeyboardInterrupt or SystemExit is not an Exception: it skips `except Exception` and every
    line after finally. The lease and the marker must still say 'not ended'."""
    for exc in (KeyboardInterrupt(), SystemExit(1)):
        log, s3, clock = setup(TOOL_CYCLE[:3] + [exc])
        got = interrupted_run()
        assert type(got) is type(exc), f"{type(exc).__name__} was swallowed: {got!r}"
        lease = s3.lease()
        assert lease is not None and "lease-delete" not in kinds(log), f"{type(exc).__name__}: lease released"
        assert expiry(lease) >= hold_target(clock.t), lease
        assert list(markers().values()) == [False], f"{type(exc).__name__}: marker {markers()}"


@test
def a_base_exception_after_a_normal_end_still_keeps_the_lease():
    log, s3, clock = setup(turn() + [KeyboardInterrupt()])
    assert isinstance(interrupted_run(), KeyboardInterrupt)
    assert s3.lease() is not None and list(markers().values()) == [False], (s3.lease(), markers())


@test
def only_metadata_or_hook_events_may_follow_the_final_stop():
    stop_at = next(k for k, e in enumerate(turn()) if "messageStop" in e) + 1
    for extra in ({"internalServerException": {"message": "x"}}, {"modelStreamErrorException": {"message": "x"}},
                  {"validationException": {}}, {"contentBlockStart": {"contentBlockIndex": 1, "start": {}}},
                  {"someNewEvent": {}}):
        for where in (stop_at, len(turn())):  # between the stop and the metadata, and after the metadata
            ev = turn()
            ev.insert(where, extra)
            log, s3, clock = setup(ev)
            s = run()
            assert s3.lease() is not None and s["harnessEnded"] is False, (list(extra), where)


w = max(len(n) for n, _, _ in results)
for n, r, why in results:
    print(f"  {r}  {n:<{w}}  {why}")
fails = sum(1 for _, r, _ in results if r == "FAIL")
print(f"{len(results) - fails}/{len(results)} passed")
sys.exit(1 if fails else 0)
