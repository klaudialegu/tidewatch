# Tidewatch

[![CI](https://github.com/klaudialegu/tidewatch/actions/workflows/ci.yml/badge.svg)](https://github.com/klaudialegu/tidewatch/actions/workflows/ci.yml)

A read-only command-line tool that diagnoses common Kubernetes failures from a snapshot of one namespace and writes a ticket-ready report: what broke, the evidence, and what to check first.

> **Status:** early (0.1.0), built and tested against a local [kind](https://kind.sigs.k8s.io/) lab cluster, not production. Snapshots and reports mask key-like tokens (minimal redaction), but names, hostnames and image references stay as they are: treat both as internal.

## Why

When an app on Kubernetes breaks, someone runs `kubectl get pods`, `describe`, `logs --previous` and `get events`, reads long outputs, and pieces together what happened. That's slow, easy to get wrong, and hard to hand over consistently. Events also expire after about an hour, so the evidence is often gone by the time someone looks.

Tidewatch does that first pass in one command. It reads the same sources, names the likely cause with the evidence that supports it, and writes the result in a stable format a ticket, a runbook or another tool can use.

## Example

A pod that looks almost fine in `kubectl`:

```
$ kubectl get pods -n demo
NAME                     READY   STATUS    RESTARTS      AGE
agent-76f59b958c-2ssd6   0/1     Running   1 (28s ago)   59s
model-7c868dfc49-ptv57   1/1     Running   0             67s
```

The same namespace through Tidewatch (from the lab's `probe-fail` scenario):

```
$ tidewatch scan --context kind-tidewatch-lab -n demo
Tidewatch scan  kind-tidewatch-lab/demo  (1 critical, 0 warning, 0 info)

CRITICAL  Container fails its health checks  [probe-failing]
  Pod/agent-76f59b958c-2ssd6 (container agent)
  Container agent fails its readiness probe, so its Service sends it no traffic, and it was restarted by Kubernetes after failing its liveness probe (1 restart).
  Evidence:
    - container agent: running, ready=false, 1 restart
    - event Unhealthy (x11): Readiness probe failed: HTTP probe failed with statuscode: 404
    - event Unhealthy (x5): Liveness probe failed: HTTP probe failed with statuscode: 404
    - event Killing (x1): Container agent failed liveness probe, will be restarted
  Next steps:
    1. Compare the probe's path and port with what the app serves: kubectl get deploy agent -o yaml (readinessProbe, livenessProbe).
    2. Call the endpoint yourself (kubectl port-forward pod/agent-76f59b958c-2ssd6 <port>, then curl the path) and check the status code.
    3. If the app is only slow to start, add a startupProbe or raise initialDelaySeconds or failureThreshold.
    4. Keep liveness checks shallow (is the process alive?); check dependencies in readiness only.
```

The same report as JSON (`--json`) has `schema_version`, `context`, `namespace`, `counts` and `findings`, each finding with `rule_id`, `pack`, `severity`, `title`, `object`, `container`, `summary`, `evidence`, `log_excerpt` and `next_steps`. See [ADR 0003](docs/decisions/0003-findings-report-contract.md).

## What it does

```
collect  ->  diagnose  ->  report
(read-only    (rules on      (terminal text, or JSON
 snapshot)     the snapshot)  with schema_version "1")
```

- **Collect:** lists pods, deployments and events in one namespace and reads bounded recent logs (the current run, plus the previous run after a restart). It saves them as a versioned JSON snapshot. It never changes the cluster and never reads Secrets.
- **Diagnose:** runs rules against the snapshot. Each finding has a severity, the object, evidence (the event, state or log line) and next steps.
- **Report:** readable text in the terminal, or JSON (`--json`, `-o report.json`).

Because diagnosis runs on a snapshot, you can scan offline: `tidewatch scan --from snapshot.json`. Someone can collect a snapshot in their cluster and send it, and the diagnosis is the same anywhere.

## Rules

### Core: Kubernetes failures

| Rule | Severity | Catches |
|---|---|---|
| `image-pull-failed` | critical | The image can't be pulled (wrong name or tag, missing registry access). |
| `container-exits-on-start` | critical | The container keeps exiting with a non-zero code, with the log line that explains why (for example a missing setting). |
| `oom-killed` | critical | The container is killed for exceeding its memory limit. |
| `pod-pending` | critical | The pod can't be scheduled on any node; quotes the scheduler's reason (for example insufficient memory) and the pod's requests. |
| `probe-failing` | critical | The container fails its readiness probe (running but gets no traffic) or is restarted for failing its liveness or startup probe. |
| `config-missing` | critical | The container can't be created because a Secret, ConfigMap or key it references doesn't exist (other config errors are quoted as they are). |

### Upstream API failures

An app can look healthy to Kubernetes (running, ready, no restarts) while every call it makes to an external API fails. These rules read the container's recent logs for failed upstream calls. Only lines about an upstream call count; web-server access logs and config lines don't.

| Rule | Severity | Catches |
|---|---|---|
| `upstream-auth-failed` | critical | The upstream API rejects the credentials (401/403). |
| `upstream-rate-limited` | warning | The upstream API is rate-limiting (429). |
| `upstream-timeout` | critical | Calls to the upstream API time out. |

### Rule packs

Rules come in packs. The **`core`** pack (the Kubernetes rules above) and the **`upstream`** pack (the upstream API rules) are built in. A **service pack** adds rules for one specific external service, matched only on that service's documented error codes, so its findings can name the exact cause (for example "out of credits" rather than "rate-limited"). A line a service pack matches isn't also reported by the generic upstream rules. One service pack exists today, for a voice API ([ADR 0006](docs/decisions/0006-provider-rules-from-documented-error-codes.md)).

Each finding names its pack in the JSON report (`pack`), and a non-core rule's id starts with its pack's name. Today every pack is built in and runs on every scan; choosing packs per scan is on the roadmap.

### Severity

Severity reflects the snapshot. A container that's running again drops to warning (or info after a node or runtime restart), and an upstream finding drops one level when the latest upstream call succeeded. Tidewatch states facts and never calls anything "healthy".

## Scope

Tidewatch reads Kubernetes only: pods, deployments, events and container logs in one namespace. It doesn't talk to Docker or to the nodes. Docker-level problems (a wrong entrypoint, a missing environment variable, a port the app doesn't listen on) show up only through their Kubernetes symptoms, usually a container that keeps exiting, a failing probe, or a pod that never becomes ready.

Not in scope: monitoring or alerting (it doesn't watch continuously), fixing anything (it never changes the cluster), a UI, and policy checks on manifests.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12. For the live commands you also need a kubeconfig context with read access to the namespace.

```sh
uv sync
uv run tidewatch scan --from tests/fixtures/pending.json         # offline, no cluster needed
uv run tidewatch scan --context <ctx> -n <namespace>             # live
uv run tidewatch scan --context <ctx> -n <namespace> --json -o report.json
uv run tidewatch collect --context <ctx> -n <namespace> -o snapshot.json
```

Narrow and bound what's read: `-l app=agent` (pods only), `--log-lines 50`, `--log-since-minutes 60` (the defaults are 50 lines and 60 minutes).

### The lab

`lab/` builds a local kind cluster and a small demo app (an agent service that calls a fake upstream API). Then it breaks them on purpose, so every rule can be seen working end to end. It needs Docker, kind and kubectl.

```sh
lab/cluster.sh up            # kind cluster "tidewatch-lab"
lab/patient.sh up            # the demo app and its fake upstream API in namespace "demo"
lab/scenario.sh list         # failure scenarios: bad image, missing key, memory, upstream auth/rate limit/timeout, pending, failing probes, missing config
lab/scenario.sh apply-random # blind mode: diagnose it yourself, then `lab/scenario.sh reveal`
uv run tidewatch scan --context kind-tidewatch-lab -n demo
lab/scenario.sh reset
```

Every core and upstream rule has a fixture captured from one of these scenarios, and a healthy fixture must give no findings.

## Safety

- **Read-only:** the only Kubernetes calls are read the namespace (to check it exists), list pods, read pod logs, list deployments and list events. An allowlist test fails if any other call appears.
- **No Secrets:** Tidewatch never reads Secret objects. A missing Secret is diagnosed from the pod's status, which holds its name, never its value.
- **Bounded logs:** a capped number of recent lines per container. A finding's excerpt holds only the lines a rule matched (at most 3).
- **Masking (minimal redaction):** key-like tokens in every snapshot log line and message, and so in every report excerpt, become `***` (an `sk-` style prefix stays visible). That covers `sk-…` and `sk_…` keys, Bearer and Basic auth, long mixed-character strings, and values of keys named like `api_key`, `x-api-key`, `token`, `secret` or `password`. Upstream request IDs (`req_…`, `chatcmpl-…`, and a 32-hex value under a `request_id` key) stay visible, because API support teams ask for them. An older unmasked snapshot is masked when it's loaded. It's pattern-based: it catches common key shapes, not every secret, and object names, hostnames and image references stay as they are ([ADR 0005](docs/decisions/0005-minimal-redaction-in-snapshots.md)).
- **Lab data only:** every fixture in this repo comes from the local lab cluster.

## How it compares

Good tools already cover parts of this space. Tidewatch is deliberately narrow: one namespace, a snapshot, a short list of evidence-backed rules, and a stable JSON report for support tickets. The descriptions below are summaries, so check each project's docs for current details.

| Tool | What it is | Main difference from Tidewatch |
|---|---|---|
| [Replicated Troubleshoot](https://troubleshoot.sh/) | kubectl plugins (`support-bundle`, `preflight`) that collect a redacted support bundle and run analyzers on it, driven by YAML specs. | The closest match, and much broader: built-in redactors, many collectors and analyzers, specs vendors ship to customers. Tidewatch is a small rule set with no spec language, plus upstream API rules. |
| [k8sgpt](https://k8sgpt.ai/) | A CLI and an in-cluster operator that scan for problems with built-in analyzers and can explain them with an AI backend. | k8sgpt analyzes many resource types (by default across the cluster, with a namespace filter) and can explain with AI. Tidewatch explains from fixed rules with quoted evidence, can scan a saved snapshot offline, and has rules for upstream API failures that leave pods green. |
| [Popeye](https://popeyecli.com/) | A read-only cluster "sanitizer" that reports misconfigurations and gives the cluster a score. | Popeye finds configuration hygiene problems across a cluster. Tidewatch diagnoses why a specific app is failing right now. |
| [Robusta](https://home.robusta.dev/), [Komodor](https://komodor.com/) | Troubleshooting platforms that run in or alongside the cluster: alert enrichment, timelines, automations (Komodor is commercial). | Always-on platforms with an in-cluster component. Tidewatch is a one-shot CLI with nothing to install in the cluster. |
| [kube-score](https://github.com/zegl/kube-score), [Polaris](https://polaris.docs.fairwinds.com/) | Best-practice checks on manifests (Polaris also as a dashboard and admission controller). | They check configuration against best practices (kube-score on manifests; Polaris also on running workloads). Tidewatch diagnoses runtime failures from events, container states and logs. |

## Roadmap

More core rules (containers that keep exiting with code 0, Services with no ready pods behind them, stuck rollouts, evicted pods), choosing rule packs per scan, fuller redaction (names, hostnames, IPs), a shareable support bundle, runbook links per finding, and an optional AI summary that only ever sees findings, never raw logs.

## Development

```sh
uv run pytest                                # Tidewatch tests
(cd lab/agent && uv run pytest)              # the lab app's tests
uv run ruff check . && uv run ruff format --check .
```

CI (GitHub Actions, `.github/workflows/ci.yml`) runs the tests, the lab app's tests, lint and a gitleaks secrets scan of the full history on every pull request and on main.

Design decisions are recorded as ADRs in [docs/decisions/](docs/decisions/), and the plan is in [docs/PLAN.md](docs/PLAN.md).
