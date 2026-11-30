# Security Policy

This is a personal open-source project built against Amazon Bedrock AgentCore **preview** APIs. It
is not an official AWS product and carries no warranty (see [LICENSE](LICENSE)). There are no
released versions — `main` is the only supported branch, and security fixes land there.

## Reporting a vulnerability

Please use **[GitHub private vulnerability reporting](https://github.com/timwukp/bedrock-agentcore-agent-ops-console/security/advisories/new)**
(Security → Report a vulnerability). It's enabled on this repo and keeps the report private until a
fix ships. Please don't open a public issue for anything exploitable.

Include the endpoint or panel involved, what an attacker controls, and what they gain. This is a
side project — expect a first response within about a week. If a report is valid I'll fix it on a
branch and credit you in the PR unless you'd rather not be named; if I disagree that it's a
vulnerability I'll say why rather than leave it sitting.

## Threat model

Understanding this is more useful than a checklist, because the design deliberately splits reads
from writes:

- **Read endpoints are public and unauthenticated on purpose.** Anyone who knows the API Gateway
  URL can `GET` the dashboard, QA findings, pipeline state, CloudWatch metrics and evaluation
  scores. That is the intended design for an always-on status page, not an oversight.
  The exception is **QA screenshots**: they show the application under test *after* the QA agent
  signed in, so `GET /api/qa-latest` returns their presigned URLs only to a signed-in admin
  (anonymous callers get the findings and a screenshot count). `GET /api/harness` answers only for
  the harnesses this console watches, and error responses carry no exception detail. If that
  doesn't suit you, put the API behind an authorizer, CloudFront + WAF, or private endpoint.
  Note that `GET /api/cost` exposes **account-level AWS spend totals** (Cost Explorer, by
  service family) — if that is sensitive for your account, wrap the route in the same
  `_authed()` guard the write endpoints use (a one-line change in the handler). The endpoint
  cannot be used to run up your Cost Explorer bill: CE responses are cached ~6 h, so hammering
  it costs at most a few $0.01 queries per day.
- **All write endpoints require authentication.** Every `POST` route except `/api/login` —
  `/api/qa-run`, `/api/skill`, `/api/limits`, `/api/batch-eval`, `/api/insights-report`,
  `/api/native-rec`, `/api/native-rec/apply`, `/api/optimize`, `/api/optimize/apply` — requires a
  Cognito access token, validated server-side per request via `cognito-idp:GetUser` (which checks
  signature, expiry and revocation — not a local JWT decode). No token, or an invalid one, gets
  `401`. `POST /api/login` is necessarily public: it's the route that issues the token.
- **The data the dashboard renders is untrusted.** QA findings are written by an LLM describing a
  site under test; branch names, PR titles and workflow names come from the GitHub API and can be
  influenced by any contributor; prompt recommendations are model output. All of it is treated as
  hostile input.
- **What is out of scope:** the AWS credentials and IAM role you deploy with, the harnesses and
  runtimes themselves, and the site your QA agent tests. Review
  [`deploy/iam-policy.json`](deploy/iam-policy.json) before deploying.
  - **Scoped to this deployment:** harness reads and writes are limited to `UI_HARNESS` and
    `BUGFIX_HARNESS`, and S3 access to `QA_BUCKET`. `InvokeHarness` is limited to the UI harness.
  - **What AgentCore checks besides the named action:** verified by live AccessDenied errors.
    - `InvokeHarness` also needs `InvokeAgentRuntime` on the **harness** ARN.
    - `UpdateHarness` also needs `UpdateAgentRuntime` and `GetAgentRuntime` on the harness's
      managed runtime (`runtime/harness_<name>-*`), plus `iam:PassRole` on the harness execution
      role. `GetAgentRuntime` is checked in the asynchronous phase: the API returns 200, and the
      harness then lands in `UPDATE_FAILED` with the reason in `get-harness` `failureReason`. The policy
      grants `PassRole` only on the two harnesses' roles, and only when passed to
      `bedrock-agentcore.amazonaws.com`. Before this change none of the three was granted, so Save
      skill, Save limits and Apply prompt all failed.
  - **Save limits is bounded:** `POST /api/limits` refuses a `timeout` outside 1–3600 s
    (`src/run_qa_spec.json` `lease.harnessTimeoutSeconds`). The CI loop holds the shared harness lease
    for 3600 s after an invoke (token-monitoring `ci-agent/invoke_hold_spec.json`), so a longer harness
    timeout would let it release the lease while a run may still be going.
  - **Not granted:** Secrets Manager, and `InvokeAgentRuntimeCommand`, which runs commands as a
    runtime's role.
  - **Still on `*`:** list, metrics and cost calls, which have no resource-level scope. Bedrock
    `InvokeModel` (the optimization judge) and the forward-access log grants are unchanged.

## Controls in this codebase

**Output encoding (the primary XSS control).** Every value that reaches the DOM is escaped at the
sink. Three helpers, used according to context, because context determines what's dangerous:

| Helper | Use for | Why not just `esc()` |
|---|---|---|
| `esc()` | text and quoted attribute values | escapes `& < > " '` |
| `jstr()` | values inside an inline handler, e.g. `onclick="applyOpt(${jstr(r.id)})"` | `JSON.stringify` first, so a value containing a quote can't break out of the JS call |
| `safeUrl()` | anything reaching `src` / `href` | escaping does **not** neutralise `javascript:` — there's no escapable character in it — so URLs are allow-listed to `http(s)`/relative and anything else becomes `#` |

Values that land in a CSS class (finding `severity`) are constrained to a known vocabulary rather
than escaped, and numeric fields are coerced with `+x||0`.

**No token at rest.** The Cognito access token is held in an in-memory variable only, never
`localStorage`/`sessionStorage`, so there is nothing on disk for injected script to read and
replay. The cost is that a page reload requires signing in again; read-only browsing needs no
sign-in at all.

**Response headers** on every response: `Content-Security-Policy`, `X-Content-Type-Options:
nosniff`, `X-Frame-Options: SAMEORIGIN` (not `DENY` — the Introduction tab iframes same-origin
`/intro`), `Referrer-Policy`, HSTS. JSON responses also get `Cache-Control: no-store` because they
carry presigned URLs and live run state; HTML stays cacheable.

**No CORS grant by default.** The dashboard is served same-origin by the same Lambda
(`const API = ""`) and auth is a Bearer token rather than cookies, so no cross-origin grant is
needed. Set `ALLOWED_ORIGIN` to an explicit origin — never `*` — only if you host the UI elsewhere.

## Known limitations

Documented rather than hidden, so you can judge them for your own environment:

- **CSP still requires `'unsafe-inline'`.** The page is one self-contained document with an inline
  `<script>` block and 27 `onclick=` attributes. CSP therefore limits exfiltration to a foreign
  host but does **not** block script execution — output encoding above is the real control.
  Removing `'unsafe-inline'` means externalising the script and moving to `addEventListener`.
- **Authorization checks the token, not the identity.** `_authed()` accepts any valid access token
  from the configured pool without comparing the username against an expected admin. This is safe
  only while the pool holds exactly one account: `deploy.sh` and the CDK both set
  `AllowAdminCreateUserOnly` and enable no sign-up or federation flow. **If you add a second user
  to that pool — even a read-only one — fix this first**, or that user gains every write endpoint.
- **`ADMIN_TOKEN` is a break-glass bypass.** If set, a matching `x-admin-token` header authenticates
  writes without Cognito. It has no expiry, no rotation and no per-caller audit trail. Leave it
  unset unless you need it (unset ⇒ the fallback is inert), and treat it as a credential if you do.
- **Existing deployments don't get the Cognito settings retroactively.** `deploy/deploy.sh` and
  `cdk/stack.py` both create pools with a 20-char password minimum and Plus-tier threat protection,
  but a pool created by an earlier version keeps its old settings — the script reports the drift and
  deliberately refuses to "fix" it, because a partial `update-user-pool` call would reset other
  fields (see the CLI note below). The API throttle *is* re-applied on every run. Deliberately
  overridable: `COGNITO_TIER=ESSENTIALS` opts out of the paid Plus plan, at the cost of leaving
  credential stuffing unmitigated.
- **No MFA on the Cognito pool** by default. For a single-admin pool, Plus-tier threat protection
  (which blocks credential-stuffing with breached passwords) is arguably the higher-value control,
  but enable MFA if your exposure warrants it.
- **Editing a live user pool by CLI is hazardous.** `aws cognito-idp update-user-pool` has PUT
  semantics, not PATCH: any field you omit reverts to its default. A single-field call to change the
  tier will silently re-open self-signup by resetting `AllowAdminCreateUserOnly`. Always read the
  current config, merge your change in, send the whole thing, and read it back to confirm.

## Operational notes

- The `admin` password is generated at deploy time into Secrets Manager
  (`agent-admin/dashboard-login`) and never printed. Rotate it in both Cognito and the secret.
- `GITHUB_TOKEN` is optional and only lifts GitHub API rate limits. A read-only token is enough —
  the dashboard never writes to GitHub. Without it GitHub allows 60 requests/hour per source IP,
  and Lambda execution environments share egress IPs, so GitHub-backed panels can come up empty;
  each failure is logged as `github GET <path> -> HTTP <code>` with the remaining rate limit.
- **Run QA** (`POST /api/qa-run`) signs in to the site under test as `LOGIN_SECRET_ID`, which
  should be a non-admin login. The controls:
  - The prompt carries the CI loop's `SAFETY_RULES`.
  - Each session's browser actions are audited from the harness stream and recorded on the batch
    as `readonly` with action counts. Typed text and scripts are never copied out.
    One evaluate is exempt: the fixed v3 sign-in script, matched exactly (its URL fits the handoff pattern and the
    rest hashes to the spec's `templateSha256`). It submits the form by design; any other script is audited as before.
    A JavaScript method call such as `of.apply(this, a)` is not read as an "apply" control (guard rule
    `jsMethodCall`): only the dotted `.apply(`/`.call(`/`.bind(` form is ignored, so a click on `#apply` still counts.
  - The target URL must match `QA_URL_ALLOWLIST` or `TARGET_URL`'s origin. The async worker checks
    it again, because anyone allowed to invoke the Lambda can send that event.
  - One session runs by default.

  - `QA_RUN_ENABLED=false` switches Run QA off without a code change: 409 before any batch, and a queued
    worker stops before its harness call.
  - **One signed-in run at a time, shared with CI.** Each session takes the UI harness lease
    (`locks/ui-harness.json`, `harness_lock_spec.json`) without waiting, and records `busy` if another run holds it.
  - **Per-run passwords.** With `QA_ROTATION=broker` (the default), the reset broker rotates the login before the
    harness call; if that fails, no call is made. It rotates again in `finally`, so the password served for the
    session no longer works when it ends. If the lease was lost mid-run, the second rotation is skipped (it would
    break the new holder's login), and the session records that the password stays valid until the next rotation.
  - **The login handoff (B4 v3).** The model never sees the password. The broker stores it in a one-use S3 object and
    returns a presigned GET URL (at most 300 s). The model runs the fixed sign-in script from
    `qa_login_handoff_spec.json`: the script fetches the URL, fills the form, submits it and clears the field. The
    handoff object is released after the session, and the record keeps only its version id, never the URL or key.

    B4 live check PASS: sink_check 0 hits. This is console batch e1fb41384ea1 on main 84ee54f, read on 2026-11-30 at
    03:00:18Z, 15 min after the session ended. No password was found in any sink: CloudWatch logs (n=582), Insights
    (n=0), Memory events (n=102) or Memory records (n=63). The checker searched both for the exact value the handoff
    served and for password-shaped strings. The positive control proves the scan read this session's logs, not that
    a page read's output was scanned (the batch made none).

  - **The tool guard's decisions.** When the harness runs the `qa_tool_guard` `before_tool_call` hook, a denied
    call is skipped before it runs, and the session records the guard's decisions (`guard`, rule ids and counts
    only). Any deny makes the session `violated`. `QA_GUARD_EXPECTED=true` also turns a session the guard did
    not fully cover into `unobserved`. Leave it off until the hook is live, so nothing gets noisier before then.

  The audit is a tripwire, not a proof. The rules live in the prompt and the guard, and only the app's own
  server-side checks stop a write.
- Presigned S3 URLs are read-only `get_object` URLs scoped to a single key in `QA_BUCKET`. QA
  screenshot URLs are issued only to signed-in callers and expire after `SCREENSHOT_URL_TTL_S`
  (default 600 s); intro-audio URLs expire in 1 hour.
- The `/intro/audio/` route validates its path against `audio/[a-z]{2,3}/[a-z0-9-]+\.mp3` before
  presigning. The QA report `?prefix=` parameter is validated against `run-latest` / `pr-manual` / `pr-<n>`;
  anything else returns 400.
