import time

import pytest
from snapshots import (
    cstatus,
    mkdeployment,
    mkevent,
    mkpod,
    mksnapshot,
    terminated,
    waiting,
)

from tidewatch.rules import (
    REGISTRY,
    container_exits_on_start,
    image_pull_failed,
    oom_killed,
    rule,
)

ALL_RULES = [image_pull_failed, container_exits_on_start, oom_killed]


def run(fn, pod, **snap):
    return fn(pod, mksnapshot(pods=[pod], **snap))


def test_registry_rejects_duplicate_rule_ids():
    with pytest.raises(ValueError, match="duplicate rule id: image-pull-failed"):

        @rule("image-pull-failed", "critical", "again")
        def _again(pod, snapshot):
            return []

    assert REGISTRY["image-pull-failed"].fn is image_pull_failed


def test_every_rule_belongs_to_a_known_pack_and_its_id_matches():
    from tidewatch.rules import PACKS

    packs = {r.pack for r in REGISTRY.values()}
    assert packs == set(PACKS) == {"core", "upstream", "elevenlabs"}
    for rule_id, r in REGISTRY.items():
        if r.pack == "core":
            assert not rule_id.startswith(tuple(f"{p}-" for p in PACKS if p != "core")), rule_id
        else:
            assert rule_id.startswith(f"{r.pack}-"), rule_id
    assert REGISTRY["probe-failing"].pack == "core"
    assert REGISTRY["upstream-auth-failed"].pack == "upstream"


def test_rule_decorator_defaults_to_core_and_rejects_unknown_packs():
    with pytest.raises(ValueError, match="unknown rule pack: extra"):
        rule("extra-thing", "warning", "x", "extra")
    assert "extra-thing" not in REGISTRY
    assert REGISTRY["image-pull-failed"].pack == "core"


def test_every_rule_has_id_severity_and_title():
    assert set(REGISTRY) >= {
        "image-pull-failed",
        "container-exits-on-start",
        "oom-killed",
        "elevenlabs-auth-failed",
        "elevenlabs-quota-exceeded",
        "elevenlabs-rate-limited",
        "elevenlabs-voice-not-found",
    }
    for rule_id, r in REGISTRY.items():
        assert r.id == rule_id and r.title
        assert r.severity in {"critical", "warning", "info"}


def test_image_pull_rule_reports_reason_image_and_event():
    pod = mkpod(
        containers=[
            cstatus(image="app:0.0.0-missing", ready=False, state=waiting("ImagePullBackOff"))
        ]
    )
    events = [
        mkevent("Scheduled", f"Pod/{pod.name}", "assigned", typ="Normal"),
        mkevent("Failed", f"Pod/{pod.name}", 'Failed to pull image "app:0.0.0-missing"', count=2),
        mkevent("Failed", "Pod/other-pod", "Failed to pull image other"),
    ]
    (f,) = run(image_pull_failed, pod, events=events)
    assert (f.rule_id, f.severity, f.object, f.container) == (
        "image-pull-failed",
        "critical",
        f"Pod/{pod.name}",
        "agent",
    )
    assert "container agent is waiting: ImagePullBackOff" in f.evidence
    assert "image: app:0.0.0-missing" in f.evidence
    assert 'event Failed (x2): Failed to pull image "app:0.0.0-missing"' in f.evidence
    assert not any("other" in e for e in f.evidence)
    assert f.next_steps


def test_exits_on_start_rule_prefers_error_log_lines():
    logs = [
        "starting",
        "loading config",
        "Traceback (most recent call last):",
        "line a",
        "ValueError: bad",
        "fatal: API_KEY is not set",
        "bye",
    ]
    pod = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=3,
                state=waiting("CrashLoopBackOff"),
                last=terminated("Error", 1),
                logs=logs,
            )
        ]
    )
    (f,) = run(container_exits_on_start, pod)
    assert f.severity == "critical" and f.title == "Container keeps exiting"
    assert "with code 1" in f.summary and "3 restarts" in f.summary
    assert f.log_excerpt == [
        "Traceback (most recent call last):",
        "ValueError: bad",
        "fatal: API_KEY is not set",
    ]
    no_errors = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=1,
                state=waiting("CrashLoopBackOff"),
                last=terminated("Error", 2),
                logs=["a", "b", "c", "d"],
            )
        ]
    )
    assert run(container_exits_on_start, no_errors)[0].log_excerpt == []  # matched lines only


def test_exits_on_start_rule_ignores_oom_and_zero_exit():
    oom = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=2,
                state=waiting("CrashLoopBackOff"),
                last=terminated("OOMKilled", 137),
            )
        ]
    )
    clean = mkpod(containers=[cstatus(restarts=1, last=terminated("Completed", 0))])
    assert run(container_exits_on_start, oom) == []
    assert run(container_exits_on_start, clean) == []


def test_recovered_running_container_is_warning_not_critical():
    exited = mkpod(containers=[cstatus(restarts=1, last=terminated("Error", 1))])
    (f,) = run(container_exits_on_start, exited)
    assert f.severity == "warning" and f.title == "Container restarted after exiting"
    assert f.summary == (
        "Container agent is running now; its last run exited with code 1 (1 restart)."
    )
    oomed = mkpod(containers=[cstatus(restarts=2, last=terminated("OOMKilled", 137))])
    (g,) = run(oom_killed, oomed, deployments=[mkdeployment()])
    assert g.severity == "warning" and "is running now" in g.summary
    for finding in (f, g):
        assert "healthy" not in (finding.summary + finding.title).lower()


def test_unknown_exit_on_running_container_is_info_node_restart():
    pod = mkpod(containers=[cstatus(restarts=1, last=terminated("Unknown", 255))])
    (f,) = run(container_exits_on_start, pod)
    assert f.severity == "info"
    assert f.title == "Container was restarted by a node or runtime restart"
    down = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=4,
                state=waiting("CrashLoopBackOff"),
                last=terminated("Unknown", 255),
            )
        ]
    )
    assert run(container_exits_on_start, down)[0].severity == "critical"


def test_oom_rule_reports_memory_limit_from_deployment():
    pod = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=3,
                state=waiting("CrashLoopBackOff"),
                last=terminated("OOMKilled", 137),
            )
        ]
    )
    (f,) = run(
        oom_killed,
        pod,
        deployments=[
            mkdeployment(memory_limit="64Mi"),
            mkdeployment(name="other", memory_limit="1Gi"),
        ],
    )
    assert f.severity == "critical"
    assert "memory limit: 64Mi" in f.evidence
    assert "terminated: OOMKilled (exit code 137)" in f.evidence
    assert "(64Mi)" in f.summary


def test_oom_rule_without_matching_deployment_still_reports():
    last = terminated("OOMKilled", 137)
    for owner in (None, "StatefulSet/db", "ReplicaSet/unrelated-5d8f7c9b6a"):
        pod = mkpod(
            owner=owner,
            containers=[
                cstatus(ready=False, restarts=1, state=waiting("CrashLoopBackOff"), last=last)
            ],
        )
        (f,) = run(oom_killed, pod, deployments=[mkdeployment()])
        assert "memory limit: unknown" in f.evidence, owner


def test_evidence_never_contains_log_lines():
    logs = ["fatal: API_KEY is not set", "error: something"]
    pod = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=2,
                state=waiting("CrashLoopBackOff"),
                last=terminated("Error", 1),
                logs=logs,
            )
        ]
    )
    (f,) = run(container_exits_on_start, pod)
    assert f.log_excerpt
    assert not any(line in e for e in f.evidence for line in logs)


def test_rules_ignore_a_healthy_running_container():
    pod = mkpod()
    snap_kwargs = {"deployments": [mkdeployment()]}
    for fn in ALL_RULES:
        assert run(fn, pod, **snap_kwargs) == [], fn.__name__


# --- upstream API rules ----------------------------------------------------------------------

from tidewatch.findings import mask_secrets  # noqa: E402
from tidewatch.rules import (  # noqa: E402
    elevenlabs_auth_failed,
    elevenlabs_quota_exceeded,
    elevenlabs_rate_limited,
    elevenlabs_voice_not_found,
    upstream_auth_failed,
    upstream_rate_limited,
    upstream_timeout,
)

EL_RULES = [
    elevenlabs_auth_failed,
    elevenlabs_quota_exceeded,
    elevenlabs_rate_limited,
    elevenlabs_voice_not_found,
]
# Upstream rules: the generic LLM ones plus the provider-specific ones (ADR 0006).
UPSTREAM_RULES = [upstream_auth_failed, upstream_rate_limited, upstream_timeout, *EL_RULES]
TS = "2026-11-03T02:40:{:02d}.000000000Z"


def agent_with(*messages, ready=True, restarts=0):
    lines = [f"{TS.format(i)} {m}" for i, m in enumerate(messages)]
    container = cstatus(ready=ready, restarts=restarts)
    container.recent_logs = lines
    return mkpod(containers=[container])


def test_upstream_auth_rule_matches_common_wordings():
    for message in (
        "ERROR upstream model call failed: 401 Unauthorized (invalid API key)",
        "openai-style API error: Error code: 401 - Incorrect API key provided",
        "provider AuthenticationError: invalid api key",
        "llm call failed: status code 403 permission denied",
        # the key wording alone, with no status code, "Unauthorized" or other auth word
        "upstream model call failed: invalid API key",
        "provider rejected the request: Incorrect API key provided",
    ):
        (f,) = run(upstream_auth_failed, agent_with(message))
        assert (f.rule_id, f.severity) == ("upstream-auth-failed", "critical"), message


def test_upstream_rate_limit_rule_is_warning_and_matches_429():
    for message in (
        "ERROR upstream model call failed: 429 Too Many Requests (retry after 30s)",
        "model API rate limit exceeded, retrying",
    ):
        (f,) = run(upstream_rate_limited, agent_with(message))
        assert f.severity == "warning", message
    assert run(upstream_auth_failed, agent_with("upstream model call failed: 429")) == []


def test_upstream_timeout_rule_needs_an_upstream_word():
    (f,) = run(upstream_timeout, agent_with("ERROR upstream model call failed: timed out after 5s"))
    assert f.severity == "critical"
    assert run(upstream_timeout, agent_with("db connection timeout after 30s")) == []


def test_upstream_rules_ignore_ok_lines_and_empty_logs():
    healthy = agent_with("INFO upstream model ok", "INFO upstream model ok")
    startup = agent_with(
        "ERROR upstream model call failed: connection failed: refused", "INFO upstream model ok"
    )
    empty = mkpod()
    for fn in UPSTREAM_RULES:
        for pod in (healthy, startup, empty):
            assert run(fn, pod) == [], fn.__name__


def test_upstream_rule_evidence_says_container_is_running_and_ready():
    pod = agent_with(*["ERROR upstream model call failed: 401 Unauthorized"] * 3)
    (f,) = run(upstream_auth_failed, pod)
    assert "container agent: running, ready=true, 0 restarts" in f.evidence
    assert any(e.startswith("3 of 3 recent log lines") for e in f.evidence)
    assert f"first seen {TS.format(0)}, last seen {TS.format(2)}" in f.evidence
    assert "while Kubernetes shows it running and ready" in f.summary


def test_upstream_rules_ignore_access_log_lines_with_401_or_429_in_ports():
    pod = agent_with(
        'INFO:     10.244.0.1:40123 - "GET /health HTTP/1.1" 200 OK',
        'INFO:     10.244.0.1:54291 - "POST /v1/chat HTTP/1.1" 200 OK',
        'INFO:     10.244.0.1:4291 - "POST /api/chat HTTP/1.1" 401 Unauthorized',
        'INFO:     10.244.0.1:4292 - "GET /api/debug?code=system_busy HTTP/1.1" 200 OK',
        "INFO upstream model ok",
    )
    for fn in UPSTREAM_RULES:
        assert run(fn, pod) == [], fn.__name__


def test_upstream_status_codes_in_upstream_ports_are_not_status_codes():
    pod = agent_with(
        "ERROR upstream model call failed: connection refused by model.demo.svc:8401",
        "ERROR upstream model call failed: connection refused by 10.96.0.12:9429",
    )
    assert run(upstream_auth_failed, pod) == []
    assert run(upstream_rate_limited, pod) == []


def test_upstream_config_lines_with_timeout_or_rate_limit_words_are_not_failures():
    for config in (
        "INFO model client configured: timeout=30s, rate limit 60/min",
        "INFO model client config: timeout=30s log_level=error",
        "INFO model client config: timeout: 30 rate_limit=60/min retry_on=error",
        "INFO model client retries on timeout and on rate limits",  # words, but no failure
    ):
        pod = agent_with(config, "INFO upstream model ok")
        for fn in UPSTREAM_RULES:
            assert run(fn, pod) == [], (fn.__name__, config)


def test_upstream_rate_limit_rule_matches_without_an_extra_failure_word():
    for message in (
        "WARN upstream returned status 429",
        "WARN model provider rate limited, retrying in 2s",
    ):
        (f,) = run(upstream_rate_limited, agent_with(message))
        assert f.rule_id == "upstream-rate-limited", message


def test_upstream_rule_downgrades_when_latest_upstream_line_is_ok():
    pod = agent_with(
        "ERROR upstream model call failed: 401 Unauthorized",
        "ERROR upstream model call failed: 401 Unauthorized",
        "INFO upstream model ok",
    )
    (f,) = run(upstream_auth_failed, pod)
    assert f.severity == "warning"
    assert f"latest upstream call succeeded at {TS.format(2)}" in f.evidence
    assert "healthy" not in (f.summary + f.title).lower()
    rate = agent_with("upstream model call failed: 429 Too Many Requests", "INFO upstream model ok")
    assert run(upstream_rate_limited, rate)[0].severity == "info"


def test_upstream_auth_excerpt_masks_key_like_tokens():
    pod = agent_with(
        "ERROR upstream model call failed: 401 Incorrect API key provided: "
        "sk-abc123SECRET99",  # gitleaks:allow (fake test value)
        "ERROR upstream model call failed: 401 Unauthorized Bearer eyJhbGciOi.xyz",
    )
    (f,) = run(upstream_auth_failed, pod)
    joined = " ".join(f.log_excerpt)
    assert "sk-***" in joined and "Bearer ***" in joined
    assert "abc123SECRET99" not in joined and "eyJhbGciOi" not in joined
    assert mask_secrets(TS.format(1) + " INFO ok") == TS.format(1) + " INFO ok"


def test_excerpts_hold_only_matched_lines():
    pod = agent_with(
        "INFO starting",
        "ERROR upstream model call failed: 401 Unauthorized",
        "INFO upstream model ok",
        "INFO serving",
        "ERROR upstream model call failed: 401 Unauthorized",
    )
    (f,) = run(upstream_auth_failed, pod)
    assert len(f.log_excerpt) == 2
    assert all("401 Unauthorized" in line for line in f.log_excerpt)
    crash = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=1,
                state=waiting("CrashLoopBackOff"),
                last=terminated("Error", 1),
                logs=["boot", "fatal: missing config", "bye"],
            )
        ]
    )
    assert run(container_exits_on_start, crash)[0].log_excerpt == ["fatal: missing config"]
    quiet = mkpod(
        containers=[
            cstatus(
                ready=False,
                restarts=1,
                state=waiting("CrashLoopBackOff"),
                last=terminated("Error", 1),
                logs=["boot", "loading", "bye"],
            )
        ]
    )
    assert run(container_exits_on_start, quiet)[0].log_excerpt == []  # nothing matched


def test_mask_hides_long_mixed_tokens_but_keeps_urls_paths_and_words():
    hexkey = "3f9a1c0be47d2a8f6c5e1b9d0a7f4e2c"  # gitleaks:allow (fake test value)
    assert mask_secrets(f"provider key {hexkey} rejected") == "provider key *** rejected"
    for kept in (
        "POST http://model.demo.svc/v1/chat/completions-stream-endpoint timed out",
        'File "/app/.venv/lib/python3.12/site-packages/openai/_base_client.py", line 1012',
        "AuthenticationErrorSomethingVeryLong happened",
    ):
        assert mask_secrets(kept) == kept


def test_mask_hides_json_quoted_keys_and_basic_auth():
    assert (
        mask_secrets('{"api_key": "abc12345", "model": "m"}') == '{"api_key": "***", "model": "m"}'
    )
    assert mask_secrets("Authorization: Basic dXNlcjpwYXNz") == "Authorization: Basic ***"
    assert mask_secrets("basic health check ok") == "basic health check ok"
    for line, masked in (  # made-up values, never real keys
        ('{"access_token": "abcd1234efgh"}', '{"access_token": "***"}'),  # gitleaks:allow
        ("client_secret: abcd1234efgh", "client_secret: ***"),  # gitleaks:allow
        ("db_password=hunter2xyz", "db_password=***"),
        ("OPENAI_API_KEY=abc", "OPENAI_API_KEY=***"),
    ):
        assert mask_secrets(line) == masked
    # a backslash inside a plain value doesn't end it (only a backslash before a quote does)
    assert mask_secrets(r"db password=Pa\ss0rd!x connecting") == "db password=*** connecting"
    assert mask_secrets(r"token=ab\cd") == "token=***"
    for kept in ("max_tokens=1000", "usage tokens: 5"):
        assert mask_secrets(kept) == kept


def test_mask_keeps_provider_request_ids_visible():
    for kept in (
        "upstream 401, request id req_01HXYZABCDEFGHJKMNPQRS12",
        "upstream timed out (id chatcmpl-9AbCdEfGhIjKlMnOpQrStUvWx12)",
        "upstream 429 request_id=req_01HXYZABCDEFGHJKMNPQRS12",
        "upstream 429 request-id=req_01HXYZABCDEFGHJKMNPQRS12",
    ):
        assert mask_secrets(kept) == kept
    masked_key = "token=req_01HXYZABCDEFGHJKMNPQRS12"  # gitleaks:allow (made-up value)
    assert mask_secrets(masked_key) == "token=***"
    assert mask_secrets("key sk-proj_01HXYZABCDEFGHJKMNPQRS12") == "key sk-***"


def test_mask_keeps_image_digests_visible():
    digest = "sha256:4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
    line = f'Container image "registry.example/agent@{digest}" already present on machine'
    assert mask_secrets(line) == line


def test_mask_time_stays_linear_on_huge_lines():
    start = time.perf_counter()
    for huge in ("a" * 200_000, "a-" * 100_000, "x" * 199_999 + "1"):
        mask_secrets(huge)
    assert time.perf_counter() - start < 1.0  # the old lookahead took minutes here


# --- ElevenLabs API rules (ADR 0006) -----------------------------------------------------------
# Lines use the documented error body: {"detail": {"type", "code", "message", "status" (legacy),
# "request_id"}} (https://elevenlabs.io/docs/eleven-api/resources/errors). Made-up values.

EL_RID = "3c807fc4c3a1705f9638ecc764a91c01"  # the docs' example request_id shape (32 hex)
EL_CASES = {  # rule -> (rule_id, severity, documented codes)
    elevenlabs_auth_failed: (
        "elevenlabs-auth-failed",
        "critical",
        ("invalid_api_key", "missing_api_key"),
    ),
    elevenlabs_quota_exceeded: (
        "elevenlabs-quota-exceeded",
        "critical",
        ("insufficient_credits", "quota_exceeded"),
    ),
    elevenlabs_rate_limited: (
        "elevenlabs-rate-limited",
        "warning",
        ("rate_limit_exceeded", "concurrent_limit_exceeded", "system_busy"),
    ),
    elevenlabs_voice_not_found: (
        "elevenlabs-voice-not-found",
        "critical",
        ("voice_not_found", "invalid_voice_id"),
    ),
}


def el_error_lines(code):
    """The same documented error in the shapes an app is likely to log it."""
    return (
        f'ERROR tts call failed: {{"detail": {{"type": "x", "code": "{code}", '
        f'"message": "m", "request_id": "{EL_RID}"}}}}',
        f"ERROR ApiError: body: {{'detail': {{'status': '{code}', 'message': 'm'}}}}",
        f"WARN speech request rejected code={code}",
        # a JSON log line holding the body as a string: its quotes are escaped
        f'{{"level": "error", "msg": "tts call failed", "body": "{{\\"detail\\": '
        f'{{\\"code\\": \\"{code}\\", \\"request_id\\": \\"{EL_RID}\\"}}}}"}}',
    )


def test_elevenlabs_rules_match_documented_codes():
    for fn, (rule_id, severity, codes) in EL_CASES.items():
        for code in codes:
            for line in el_error_lines(code):
                (f,) = run(fn, agent_with(line))
                assert (f.rule_id, f.severity) == (rule_id, severity), line
                assert EL_RID not in line or any(EL_RID in x for x in f.log_excerpt), line
                others = [g for g in EL_RULES if g is not fn]
                assert all(run(g, agent_with(line)) == [] for g in others), line


def test_elevenlabs_quota_rule_matches_the_documented_quota_message():
    line = "ERROR tts api call failed: 401 unauthorized: This request exceeds your quota limit"
    (f,) = run(elevenlabs_quota_exceeded, agent_with(line))
    assert f.rule_id == "elevenlabs-quota-exceeded"


def test_elevenlabs_rules_ignore_harmless_config_lines():
    for config in (
        "INFO tts client config: retry_on=rate_limit_exceeded,system_busy max_concurrency=4",
        "INFO tts client config: alert_on=insufficient_credits,quota_exceeded",
        "INFO tts client config: fallback_on=voice_not_found voice_id=demo-voice-1",
        "INFO tts client config: auth_errors=invalid_api_key,missing_api_key header=xi-api-key",
        "INFO tts client config: error_code=invalid_api_key status_code=200",
    ):
        pod = agent_with(config, "INFO upstream tts ok")
        for fn in UPSTREAM_RULES:
            assert run(fn, pod) == [], (fn.__name__, config)


def test_generic_upstream_rules_leave_elevenlabs_lines_to_elevenlabs_rules():
    claimed = (
        f'ERROR upstream api call failed: 401 {{"detail": {{"code": "invalid_api_key", '
        f'"request_id": "{EL_RID}"}}}}',
        'ERROR upstream api call failed: status 429 {"detail": {"code": "system_busy"}}',
        "ERROR tts api call failed: 401 unauthorized: This request exceeds your quota limit",
    )
    for line in claimed:
        pod = agent_with(line)
        findings = [f for fn in UPSTREAM_RULES for f in run(fn, pod)]
        assert len(findings) == 1 and findings[0].rule_id.startswith("elevenlabs-"), line
    # a code outside a code/status field claims nothing: the generic rule still reports it
    pod = agent_with("WARN api call failed: 429 retry_on=rate_limit_exceeded")
    (f,) = [f for fn in UPSTREAM_RULES for f in run(fn, pod)]
    assert f.rule_id == "upstream-rate-limited"


def test_elevenlabs_rule_downgrades_when_latest_call_ok():
    (line, *_) = el_error_lines("voice_not_found")
    (f,) = run(elevenlabs_voice_not_found, agent_with(line, "INFO upstream tts call ok"))
    assert f.severity == "warning"
    assert any(e.startswith("latest upstream call succeeded") for e in f.evidence)


def test_mask_hides_elevenlabs_keys_and_xi_api_key_header():
    key = "sk_0123456789abcdef0123456789abcdef0123456789abcdef"  # gitleaks:allow (made-up)
    for line, masked in (
        (f"xi-api-key: {key}", "xi-api-key: ***"),
        (f'{{"xi-api-key": "{key}"}}', '{"xi-api-key": "***"}'),
        (f"xi-api-key={key}", "xi-api-key=***"),
        (
            f'{{"headers": "{{\\"xi-api-key\\": \\"{key}\\"}}"}}',
            '{"headers": "{\\"xi-api-key\\": \\"***\\"}"}',
        ),
        (f"tts call with key {key} rejected", "tts call with key sk_*** rejected"),
    ):
        assert mask_secrets(line) == masked
    assert mask_secrets("sk_learning_rate_schedule ok") == "sk_learning_rate_schedule ok"


def test_mask_keeps_request_id_values_visible():
    for kept in (
        f'{{"detail": {{"code": "system_busy", "request_id": "{EL_RID}"}}}}',
        f"tts 429 request_id={EL_RID}",
        f"tts 429 x-request-id: {EL_RID}",
    ):
        assert mask_secrets(kept) == kept
    for line, masked in (
        (f"trace={EL_RID}", "***"),  # not a request_id key
        (f"tts failed {EL_RID}", "tts failed ***"),  # no key at all
        ("request_id=Zz3c807fc4c3a1705f9638ecc764a91c01", "***"),  # not 32 hex
    ):
        assert mask_secrets(line) == masked


# --- pod-pending -------------------------------------------------------------------------------

from tidewatch.rules import pod_pending  # noqa: E402
from tidewatch.snapshot import ContainerSpec, Deployment  # noqa: E402

ALL_RULES.append(pod_pending)
UNSCHEDULED = {"PodScheduled": "False"}
INSUFFICIENT = (
    "0/1 nodes are available: 1 Insufficient memory. preemption: 0/1 nodes are available: "
    "1 Preemption is not helpful for scheduling."
)


def pending_pod(**kw):
    return mkpod(phase="Pending", conditions=UNSCHEDULED, containers=[], **kw)


def test_pending_rule_quotes_the_scheduler_message():
    pod = pending_pod()
    events = [mkevent("FailedScheduling", f"Pod/{pod.name}", INSUFFICIENT, count=4)]
    (f,) = run(pod_pending, pod, events=events)
    assert (f.rule_id, f.severity, f.object, f.container) == (
        "pod-pending",
        "critical",
        f"Pod/{pod.name}",
        None,
    )
    assert f"event FailedScheduling (x4): {INSUFFICIENT}" in f.evidence
    assert "0/1 nodes are available: 1 Insufficient memory." in f.summary
    assert "preemption" not in f.summary


@pytest.mark.parametrize(
    "message, expected",
    [
        ("0/3 nodes are available: 3 Insufficient cpu.", "requests"),
        ("0/3 nodes are available: 3 node(s) had untolerated taint {gpu: true}.", "toleration"),
        ("0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector.", "labels"),
        ("0/3 nodes are available: pod has unbound immediate PersistentVolumeClaims.", "pvc"),
        ("0/3 nodes are available: something new.", None),
    ],
    ids=["insufficient", "taint", "affinity", "pvc", "unknown"],
)
def test_pending_rule_next_steps_follow_the_scheduler_reason(message, expected):
    pod = pending_pod()
    (f,) = run(pod_pending, pod, events=[mkevent("FailedScheduling", f"Pod/{pod.name}", message)])
    if expected is None:
        assert len(f.next_steps) == 1
    else:
        assert len(f.next_steps) == 2 and expected in f.next_steps[0]
    last = f"Read the scheduler's full message: kubectl describe pod {pod.name}."
    assert f.next_steps[-1] == last


def test_pending_rule_without_event_still_reports():
    (f,) = run(pod_pending, pending_pod())
    assert "no FailedScheduling event in the snapshot" in " ".join(f.evidence)
    assert "no scheduler message" in f.summary


def test_pending_rule_ignores_scheduled_pods():
    pulling = mkpod(phase="Pending", conditions={"PodScheduled": "True"})
    assert run(pod_pending, pulling) == []
    assert run(pod_pending, mkpod(conditions=UNSCHEDULED)) == []  # phase Running


def test_pending_rule_ignores_events_of_other_pods():
    pod = pending_pod()
    events = [mkevent("FailedScheduling", "Pod/other-pod", INSUFFICIENT)]
    (f,) = run(pod_pending, pod, events=events)
    assert not any("Insufficient" in e for e in f.evidence)
    assert "Insufficient" not in f.summary


def test_pending_rule_shows_requests_from_the_deployment():
    pod = pending_pod()  # 0 container statuses: requests come from the Deployment's spec
    deployment = Deployment(
        name="agent",
        replicas=1,
        ready_replicas=0,
        available_replicas=0,
        containers=[
            ContainerSpec(name="agent", image="a:1", memory_request="64Gi", cpu_request="50m"),
            ContainerSpec(name="sidecar", image="s:1", memory_request="16Mi"),
        ],
    )
    (f,) = run(pod_pending, pod, deployments=[deployment])
    assert "requests: agent memory 64Gi, cpu 50m; sidecar memory 16Mi" in f.evidence


# --- probe-failing -----------------------------------------------------------------------------

from tidewatch.rules import probe_failing  # noqa: E402

ALL_RULES.append(probe_failing)
READY_FAIL = "Readiness probe failed: HTTP probe failed with statuscode: 404"
LIVE_FAIL = "Liveness probe failed: HTTP probe failed with statuscode: 404"


def test_probe_rule_reports_readiness_failure_on_running_unready_container():
    pod = mkpod(containers=[cstatus(ready=False)])
    events = [mkevent("Unhealthy", f"Pod/{pod.name}", READY_FAIL, count=3)]
    (f,) = run(probe_failing, pod, events=events)
    assert (f.rule_id, f.severity, f.object, f.container) == (
        "probe-failing",
        "critical",
        f"Pod/{pod.name}",
        "agent",
    )
    assert f"event Unhealthy (x3): {READY_FAIL}" in f.evidence
    assert "container agent: running, ready=false, 0 restarts" in f.evidence
    assert "readiness probe" in f.summary and "no traffic" in f.summary
    assert "liveness" not in f.summary
    assert f.next_steps


def test_probe_rule_reports_liveness_restarts_from_killing_event():
    agent = cstatus(ready=False, restarts=3, state=waiting("CrashLoopBackOff"))
    sidecar = cstatus(name="sidecar", ready=True)
    pod = mkpod(containers=[agent, sidecar])
    events = [
        mkevent("Unhealthy", f"Pod/{pod.name}", LIVE_FAIL, count=9),
        mkevent(
            "Killing", f"Pod/{pod.name}", "Container agent failed liveness probe, will be restarted"
        ),
    ]
    (f,) = run(probe_failing, pod, events=events)  # the sidecar wasn't killed: no finding
    assert (f.container, f.severity) == ("agent", "critical")
    assert f"event Unhealthy (x9): {LIVE_FAIL}" in f.evidence
    assert "event Killing (x1): Container agent failed liveness probe, will be restarted" in (
        f.evidence
    )
    assert "liveness probe" in f.summary and "3 restarts" in f.summary


def test_probe_rule_liveness_only_and_ready_now_is_warning():
    pod = mkpod(containers=[cstatus(ready=True, restarts=1)])
    events = [
        mkevent(
            "Killing", f"Pod/{pod.name}", "Container agent failed liveness probe, will be restarted"
        )
    ]
    (f,) = run(probe_failing, pod, events=events)
    assert f.severity == "warning"
    assert "running now" in f.summary


def test_probe_rule_reports_startup_probe_kill():
    pod = mkpod(containers=[cstatus(ready=False, restarts=2, state=waiting("CrashLoopBackOff"))])
    events = [
        mkevent(
            "Unhealthy", f"Pod/{pod.name}", "Startup probe failed: connection refused", count=4
        ),
        mkevent(
            "Killing", f"Pod/{pod.name}", "Container agent failed startup probe, will be restarted"
        ),
    ]
    (f,) = run(probe_failing, pod, events=events)
    assert "startup probe" in f.summary
    assert "event Unhealthy (x4): Startup probe failed: connection refused" in f.evidence


def test_probe_rule_ignores_ready_container_with_old_readiness_event():
    pod = mkpod(containers=[cstatus(ready=True)])
    events = [mkevent("Unhealthy", f"Pod/{pod.name}", READY_FAIL, count=5)]
    assert run(probe_failing, pod, events=events) == []


def test_probe_rule_ignores_starting_container_with_one_readiness_failure():
    pod = mkpod(containers=[cstatus(ready=False)])
    events = [
        mkevent("Unhealthy", f"Pod/{pod.name}", "Readiness probe failed: connection refused"),
    ]
    assert run(probe_failing, pod, events=events) == []


def test_probe_rule_ignores_events_of_other_pods():
    pod = mkpod(containers=[cstatus(ready=False)])
    events = [
        mkevent("Unhealthy", "Pod/other-pod", READY_FAIL, count=7),
        mkevent(
            "Killing", "Pod/other-pod", "Container agent failed liveness probe, will be restarted"
        ),
    ]
    assert run(probe_failing, pod, events=events) == []


def test_probe_rule_ignores_readiness_on_a_container_that_is_not_running():
    # A crash-looping container also fails readiness; the exit rules explain that, not this one.
    pod = mkpod(containers=[cstatus(ready=False, restarts=4, state=waiting("CrashLoopBackOff"))])
    events = [mkevent("Unhealthy", f"Pod/{pod.name}", READY_FAIL, count=6)]
    assert run(probe_failing, pod, events=events) == []


# --- config-missing ----------------------------------------------------------------------------

from tidewatch.rules import config_missing  # noqa: E402

ALL_RULES.append(config_missing)
CONFIG_ERROR = "CreateContainerConfigError"


def config_pod(message):
    return mkpod(containers=[cstatus(ready=False, state=waiting(CONFIG_ERROR, message))])


def test_config_missing_rule_names_the_missing_secret():
    pod = config_pod('secret "app-keys" not found')
    (f,) = run(config_missing, pod)
    assert (f.rule_id, f.severity, f.object, f.container, f.title) == (
        "config-missing",
        "critical",
        f"Pod/{pod.name}",
        "agent",
        "Container config references something missing",
    )
    assert f"container agent is waiting: {CONFIG_ERROR}" in f.evidence
    assert 'message: secret "app-keys" not found' in f.evidence
    assert "Secret app-keys doesn't exist in namespace demo" in f.summary
    assert f.next_steps[0].startswith(
        "Check that Secret app-keys exists in namespace demo: kubectl get secret app-keys -n demo"
    )
    assert "don't print Secret values" in f.next_steps[0]


def test_config_missing_rule_names_the_missing_key():
    (f,) = run(config_missing, config_pod("couldn't find key API_KEY in Secret demo/app-keys"))
    assert "Secret app-keys has no key API_KEY" in f.summary
    assert "kubectl describe secret app-keys -n demo" in f.next_steps[0]


@pytest.mark.parametrize(
    "message, summary, step",
    [
        (
            'configmap "app-config" not found',
            "ConfigMap app-config doesn't exist in namespace demo",
            "kubectl get configmap app-config -n demo",
        ),
        (
            "couldn't find key LEVEL in ConfigMap demo/app-config",
            "ConfigMap app-config has no key LEVEL",
            "kubectl describe configmap app-config -n demo",
        ),
        (
            "container has runAsNonRoot and image will run as root",
            "its config is invalid: container has runAsNonRoot and image will run as root",
            "kubectl describe pod",
        ),
    ],
    ids=["configmap", "configmap-key", "unknown"],
)
def test_config_missing_rule_handles_configmap_and_unknown_messages(message, summary, step):
    (f,) = run(config_missing, config_pod(message))
    assert summary in f.summary
    assert step in f.next_steps[0]
    if "runAsNonRoot" in message:
        assert f.title == "Container can't be created: its config is invalid"
        assert "missing" not in f.summary and "Secret" not in f.next_steps[0]
    else:
        assert "Secret values" not in f.next_steps[0]  # the warning is for Secrets only


def test_config_missing_rule_ignores_other_waiting_reasons():
    for reason in ("ContainerCreating", "ImagePullBackOff", "CrashLoopBackOff"):
        pod = mkpod(containers=[cstatus(ready=False, state=waiting(reason, "x not found"))])
        assert run(config_missing, pod) == [], reason


def test_config_missing_rule_adds_failed_event():
    pod = config_pod(None)  # no message on the state: the event still says what's missing
    events = [
        mkevent("Failed", f"Pod/{pod.name}", 'Error: secret "app-keys" not found', count=6),
        mkevent("Failed", "Pod/other-pod", 'Error: secret "other" not found'),
    ]
    (f,) = run(config_missing, pod, events=events)
    assert 'event Failed (x6): Error: secret "app-keys" not found' in f.evidence
    assert "Secret app-keys doesn't exist" in f.summary
    assert not any("other" in e for e in f.evidence)
