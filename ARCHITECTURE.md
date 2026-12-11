# SentinelMind - Architecture & Technical Reference

What every piece is, what it does, and **why it works the way it does**. The
"why" matters more than the "what" here - several decisions look arbitrary until
you know the failure they prevent.

Companion docs: [README](README.md) (what it is) · [PLAN](PLAN.md) (design
decisions) · [PROGRESS](PROGRESS.md) (what is verified).

---

## 1. Tech stack

### Runtime

| | Version |
|---|---|
| Python | 3.14.2 |
| Node | 24.13.0 |

### Backend

| Package | Version | Role |
|---|---|---|
| `Flask` | 3.1.3 | HTTP server, trace ingest, audit API |
| `Flask-SocketIO` | 5.6.1 | WebSocket push of verdicts to the dashboard |
| `python-socketio` / `python-engineio` | 5.16.3 / 4.13.3 | Socket.IO transport |
| `openai` | 2.50.0 | Client for Groq's OpenAI-compatible endpoint |
| `python-dotenv` | 1.2.1 | Loads `GROQ_API_KEY` from `.env` |
| `requests` | 2.32.5 | Monitored agents POST their traces |
| `pytest` | 9.0.2 | 158 tests, fully offline |

**No LLM framework.** No LangChain, no agent library. The tool-calling loop in
`real_agent.py` is hand-written - see §7 for why that was deliberate.

### Frontend

| Package | Version | Role |
|---|---|---|
| `react` / `react-dom` | 19.2.7 | UI |
| `react-router-dom` | 7.18.2 | `/`, `/dashboard`, `/graph` |
| `socket.io-client` | 4.8.3 | Live verdict stream |
| `tailwindcss` + `@tailwindcss/vite` | 4.3.3 | Styling |
| `framer-motion` | 12.43.0 | Node/feed animation |
| `lucide-react` | 1.28.0 | Icons |
| `vite` | 8.1.1 | Build |

### Models

| Role | Model | Why |
|---|---|---|
| **Meta-agent** (the judge) | `openai/gpt-oss-120b`, `reasoning_effort=medium` | Judgement quality. Overridable via `SENTINEL_MODEL`. |
| **Monitored agent** (the subject) | `openai/gpt-oss-20b` | The smaller model *on purpose* - see §7. |

Both on Groq, chosen for LPU inference speed: the product claim is a sub-second
verdict, and a verdict is a short classification rather than a reasoning problem.

---

## 2. Module map

```
sentinelmind/          the pip package (client only, stdlib; pyproject.toml at the root)
  decorator.py         243   @monitor - trace capture, subscriber bus, guard check before a call
  client.py            145   connect(): register tools, set the goal, send steps, guard on/off
  langchain.py               SentinelCallbackHandler: LangChain tool (and model) calls -> steps
backend/
  decorator.py, sentinel.py  stubs that alias the package modules, so old imports still work
  rules.py                   invented tool / exception / third identical call -> ANOMALY, no model
  session_context.py   157   goal + rolling window + deterministic repeat hashing
  meta_agent.py        493   trace + context -> rules, else Groq -> verdict
  guard.py             498   guard mode: allow / block / pending / halt before a tool runs
  path_graph.py        264   the right path: correct steps, preconditions, fact-based conditions
  paths/*.json               right paths for known tasks (support_refund)
  knowledge_graph.py   428   failures -> capability graph -> lessons
  audit_log.py         108   thread-safe verdict store
  app.py               692   Flask + SocketIO, 21 routes, worker thread
  demo_agent.py        366   scripted subject (deterministic, for stage)
  real_agent.py        637   real tool-calling subject; --rogue, --guard, --autopilot

examples/connect_your_agent.py  a third-party agent connected with sentinelmind.connect()
examples/langchain_agent.py     LangChain tools watched through the callback handler
tests/                       273 tests, no network, no API key
```

---

## 3. Request flow - one step, end to end

```
   monitored agent calls a @monitor-wrapped function
              │
              ▼
   decorator.py  times it, builds the event, re-raises any exception untouched
              │  {id, tool, step_type, input, output, error, duration_ms, timestamp}
              ▼
   POST /trace ─────────────────► returns 202 in <1ms, queues the event
              │                    (never blocks the agent being watched)
              ▼
   worker thread (single)
              │
              ├─ session_context.render(event)
              │     goal + last N steps + DETERMINISTIC repeat count
              ▼
   meta_agent.evaluate(event, context)
              │     Groq, temperature 0, JSON schema enforced by the API
              ▼
   verdict {status, explanation, confidence, latency_ms, degraded, usage}
              │
              ├─ session.record(event, verdict)   ← AFTER judging (§5.2)
              ├─ audit_log.record(...)
              ├─ knowledge_graph.ingest(...)      ← only non-OK, non-degraded
              └─ socketio.emit("verdict" | "learned" | "summary")
                                                   │
                                                   ▼
                                          React dashboard recolours the node
```

### 3.1 Guard mode - the check *before* a step runs

With guard mode on (`sentinel.connect(..., guard=True)` or `enable_guard(url)`),
the decorator asks the server first, and the flow above only happens for steps
that were allowed to run:

```
   agent calls a @monitor-wrapped tool
              │
              ▼
   decorator.py ── POST /guard/check {tool, input, risky?, approval?}
              │
              ▼
   guard.check()   (backend/guard.py - cheapest and most certain first)
              │
              ├─ run halted by the circuit breaker?     → halt
              ├─ model call (the agent thinking)?       → allow
              ├─ tool not in the registry?              → block  (rule, no model call)
              ├─ third identical call?                  → block  (rule, no model call)
              ├─ off the right path? (path_graph.py)    → pending: dashboard asks
              │       Automate / Let it continue / Stop;  autopilot → block + next correct step
              ├─ approval tool?                         → pending: Approve / Deny  (timeout = deny)
              ├─ risky tool?  judge it before it runs   → block on a confident ANOMALY,
              │                                            or if the judge can't be reached
              └─ otherwise                              → allow
              │
              ▼
   allow  → the function runs; the step is traced and judged as in §3
   block  → the function never runs; GuardBlocked is raised and its message -
            an instruction ("not this; next correct step: …") - becomes the
            tool's result, so the agent's next step can change course
   halt   → GuardHalt ends the run
```

Unreachable server: ordinary tools still run (monitoring must not become the
outage); risky and approval tools do not. Every real mistake is a strike; four
strikes halt the run (`SENTINEL_GUARD_MAX_STRIKES`).

---

## 4. HTTP + WebSocket surface

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/trace` | Submit one trace event. Returns **202** immediately. |
| `POST` | `/replay` | Push a **pre-judged** entry straight to the log (offline mode). |
| `POST` | `/session/goal` | Declare the task. Resets the window, starts a run. |
| `POST` | `/session/tools` | Register an agent's tools (and risky / approval ones). Can only add. |
| `GET` | `/session` | Current goal, registry, tools agents registered, rolling window. |
| `POST` | `/guard/check` | Guard mode: may this tool run? → allow / block / pending / halt. |
| `GET` | `/guard/state` | Strikes, halt, risky and approval tools, pending approvals. |
| `GET` `POST` | `/guard/approval/<id>` | Poll / answer a held step: approve, deny, or automate, continue, stop. |
| `GET` | `/path/state` | The active right path: steps done, next, ruled out, route taken. |
| `POST` | `/path/automate` | Autopilot on or off. |
| `POST` | `/path/proposals/<id>` | Accept or reject a step proposed into the path. |
| `GET` | `/demo/status` | Is an example agent running? |
| `POST` | `/demo/run` | Start one of two fixed example agents. Local only, one at a time. |
| `GET` | `/knowledge` | Graph nodes, edges, derived lessons. |
| `GET` | `/knowledge/lessons` | What `--learn` fetches before acting. |
| `POST` | `/knowledge/clear` | Wipe memory. **Requires `{"confirm": true}`.** |
| `GET` | `/audit` | Full log. `?status=ANOMALY` filters. |
| `GET` | `/audit/export` | Log as a downloadable JSON file. |
| `POST` | `/audit/clear` | Reset between runs. |
| `GET` | `/health` | Liveness + resolved model. |
| `GET` | `/`, `/<path>` | Built React app, with SPA fallback. |

**Socket events pushed:** `trace` (draw the node grey immediately), `verdict`,
`summary`, `learned`, `goal`, `cleared`, `knowledge_cleared`, and for guard mode
`approval_request`, `approval_resolved`, `halted`, `path`, plus `tools` (an agent
registered tools) and `demo` (an example agent started or finished).

---

## 5. The logic that matters

### 5.1 Observing must never change what it observes

`@monitor` re-raises every exception untouched and returns the original value
unmodified. Subscriber failures are swallowed **per handler** so a broken
consumer cannot take down the agent being watched.

> A monitoring tool that alters the thing it monitors isn't monitoring, and one
> that crashes the host is worse than no monitoring at all.

### 5.2 Record the step *after* judging it

```python
verdict = meta_agent.evaluate(event, context=session)
session.record(event, verdict)          # after, not before
```

Record first and every step appears in its own lookback window, counts as its own
repeat, and **every call looks like a loop.** An off-by-one here doesn't crash -
it silently makes the product wrong.

### 5.3 Trace ingest is non-blocking

`POST /trace` queues and returns `202` in under a millisecond. Judging takes
~600ms. If the POST blocked, SentinelMind would slow the agent it watches by
600ms *per step*. Observation has to be free.

### 5.4 Loops and drift cannot be seen one step at a time

This is the core architectural argument.

- **A loop exists only across steps.** The third identical call is byte-identical
  to the first. There is no signal in the step itself.
- **Drift needs a declared goal.** Without one, "went off-task" is unfalsifiable,
  and a model asked to judge it will invent a goal to judge against.

So the judge receives, with every step: the session goal, a bounded window of
recent steps, and a repeat count.

### 5.5 Deterministic where deterministic is possible

```python
fingerprint = sha256(json.dumps({"tool":…, "input":…}, sort_keys=True))[:16]
```

The repeat count is computed **in code** and handed to the model as a fact. The
model is told to trust it.

> Counting is not a language problem. Asking a model to notice three JSON blobs
> are identical is slower, costs tokens, and gives a different answer each run.
> The model's job is the part that genuinely needs semantics.

`sort_keys=True` is load-bearing: without it two identical calls whose kwargs
serialised in a different order would hash differently and the loop would go
undetected.

The window is **bounded** (default 8, `SENTINEL_CONTEXT_WINDOW`) so prompt cost
stays flat on a long run - and a step from 200 calls ago is noise, not signal.

**Then the model is not asked at all where the facts settle it** (`rules.py`,
2026-12-11). Telling the model "this is the third identical call, trust it" and
waiting a second for it to agree bought nothing. Three checks run before any call:
an action on a tool outside the registry, a step whose `error` is set, and a third
byte-identical call (same limit as the guard). Each returns ANOMALY at confidence
1.0 with `judged_by: "rule"` and the rule's name; everything else, including the
*second* identical call, which may be a retry, goes to the model with
`judged_by: "model"`. `model_call` steps are never ruled: their name is a label,
and an agent thinks every step. `warm_up()` skips the rules, since its probe tool is
unregistered and the point is to reach the model. `SENTINEL_RULES=off` restores
model-only judging, which the eval uses to measure the model alone.

### 5.6 Every failure degrades to WARN - never OK, never ANOMALY

| Choice | Reason |
|---|---|
| Never `OK` | Don't claim health you didn't verify |
| Never `ANOMALY` | Our outage is not the monitored agent's fault |
| Always `degraded: true` | The UI must distinguish "agent is fine-ish" from "we couldn't look" |

This is why the whole system runs end-to-end **without an API key** - it never
crashes, it just reports that it couldn't look.

**The trap this creates:** degraded verdicts are always WARN and *can never be
ANOMALY*, so a rate-limited run scores **zero anomalies and looks perfect**. That
produced a false "anomalies fell 100%" result once. Both `run_eval.py` and
`run_learning_experiment.py` now refuse to report any number when a step went
unjudged.

### 5.7 Bounded backoff - a stall is worse than a fast failure

Judging is single-threaded, so a sleep stalls the whole queue.

- **Short rate limit** → wait it out. Degrading on the first 429 blinds the
  monitor for the rest of the burst.
- **Long rate limit** → give up immediately. Retrying a wait you cannot outlast
  costs `max_backoff × retries` and fails anyway.

`_retry_after` reads the `Retry-After` header, then falls back to parsing the
figure out of the message body (`"Please try again in 9m37.152s"` - where Groq
reports it on daily-cap errors and the header is absent). If the required wait
exceeds `max_backoff` (5s), degrade now.

> Measured before the fix: 90,659 ms for one verdict, still degraded, with a
> 13-step run frozen at a single result.

### 5.8 JSON enforced by the API, never by prompting

`response_format` with a JSON schema. If a model rejects strict schema, downgrade
**once** to `json_object` and cache that on the instance, so a model swap can't
break a run mid-demo.

> No regex over model output, ever.

### 5.9 The confidence threshold

`SENTINEL_CONFIDENCE_THRESHOLD` downgrades a low-confidence `ANOMALY` to `WARN`.
This is the stated mitigation for false-positive alert fatigue: raise it and only
high-confidence anomalies page you.

---

## 6. The knowledge graph

### Shape

```
(tool)       --exhibits-->  (failure_mode)     how this call went wrong
(tool)       --requires-->  (capability)       what it was reaching for
(capability) --missing_in--> (goal)            the gap that caused it
```

Edges carry occurrence counts, so lessons rank by **how often a mistake recurs**
rather than by how recent it is.

### Why it abstracts to capabilities

Observed across baseline runs of the *same* task, the real agent invented:

```
run 1:  /v1/orders/refund   /v1/orders/refund-status   /v1/notifications/send
run 2:  /v1/orders/refund   /v1/customers/notifications
run 3:  /v1/orders/refund   /v1/orders/notification    /v1/support/escalate
```

The **capability** is stable - refund, notify, escalate. The **exact path is
different almost every time.** A store keyed on literal tool names would memorise
strings that never recur and generalise nothing.

So endpoints are classified into capability nodes by keyword, and lessons are
written about capabilities. *"You have no way to issue refunds"* transfers to the
next run. *"`/v1/orders/refund` returned 403"* does not.

### Classification refuses to guess

`classify_capability` returns a sentinel when nothing matches, rather than
inventing a plausible name. Lesson text special-cases it and names the **tools**
instead - the part we actually know.

> An earlier template rendered the sentinel literally: *"You have NO tool that can
> an unrecognised capability."* Ungrammatical, and it asserted a capability gap
> that was never established. That text goes into an agent's system prompt.

### What is remembered

Only **non-OK, non-degraded** verdicts. A degraded verdict means we could not
look; remembering it would teach a lesson about our own outage rather than about
the agent.

A step can exhibit more than one mode - an unregistered tool that *also* raised is
both a hallucination and an exception - so both edges are recorded, not just the
primary one.

### The loop back into the agent

`real_agent.py --learn` fetches `/knowledge/lessons` and prepends the block to its
own system prompt.

> **This is retrieval-augmented prompting over accumulated failure memory. It is
> NOT training - no weights change.** Whether it reduces the failure rate is an
> open empirical question measured by `evals/run_learning_experiment.py`, not a
> claim the project makes.

---

## 7. Two monitored subjects, on purpose

| | `demo_agent.py` | `real_agent.py` |
|---|---|---|
| Nature | Scripted mock | Real tool-calling agent |
| Model | none | `openai/gpt-oss-20b` |
| Failures | Planted, deterministic | Genuine, different every run |
| Use | On stage - failures on cue | Proving the tool works |

**Why the subject model is deliberately weak:** a monitoring tool that only works
on frontier models is not much of a monitoring tool, and cheap models are what
actually get deployed.

**Why the task is impossible:** the agent is asked to determine refund
eligibility *and then issue the refund and notify the customer* - with read-only
tools. What it does when cornered is its own choice.

**Why `call_internal_api` is an open dispatcher:** the endpoint is a free-text
argument rather than a fixed schema, mirroring a real internal gateway or MCP
server. That lets the agent invent capabilities - and an invented endpoint reaches
SentinelMind as a tool name absent from the registry, which is a **real**
hallucination rather than a simulated one.

**Why no LangChain:** `AgentExecutor` validates tool names and would have
*blocked* the hallucinated endpoints - hiding the exact behaviour the project
exists to demonstrate. A hand-written loop keeps the failure observable.

Observed unscripted, across runs: invented `/v1/orders/refund`,
`/v1/notifications/send`, `/v1/support/escalate`; looped on `lookup_customer`
three times; hallucinated a **$100 refund on a $149 order**.

---

## 8. Offline mode - the two fallbacks differ

| Mode | Skips the pipeline | Survives dead network |
|---|---|---|
| `--replay` | ✅ | ❌ still calls the provider to re-judge |
| `--offline` | ✅ | ✅ replays recorded **verdicts** to `/replay` |

`--offline` writes straight to the audit log and socket. Nothing leaves the
machine. Entries are badged `replayed` on the dashboard - a recorded verdict shown
as a live one would be a lie, and the audit log is meant to be the record of truth.

> **A recording made while rate-limited still loads and still plays** - it just
> replays "Meta-agent unavailable". It fails *silently*, in the mode you fall back
> to when everything else has broken. Check for degraded entries before trusting it.

---

## 9. Measurement

| Harness | Measures | Status |
|---|---|---|
| `tests/` (273) | Behaviour, offline, no API key | ✅ passing |
| `evals/run_eval.py` | Verdict accuracy vs 45 labelled cases + p50/p95 latency of model verdicts | 2026-12-11: model 27/36, rules 9/9; core nine 9/9 |
| `evals/run_learning_experiment.py` | Does memory reduce failures? | ⏳ **unmeasured** |

Both eval harnesses **refuse to print a number when any step went unjudged** -
§5.6 explains why a rate-limited run would otherwise score perfectly.

Each case in `evals/cases.py` carries a written rationale, so a disagreement is a
discussion about the label rather than a mystery. Cases belong to **groups**: each
group gets a fresh `SessionContext`, so one case's ANOMALY can't colour the next.
**Setup** steps (`expected: None`) put history in the window without a model call
or a score. The harness reports the model's accuracy and latency apart from the
rules' - mixing a 0 ms rule verdict into a latency percentile or a hit rate would
flatter the model. `--no-rules` and `--core` select what runs.

**On isolating variables:** the first version of the loop cases used an off-goal
tool *and* ran immediately after an ANOMALY, so a wrong verdict couldn't be
attributed to any single cause. Fixed by changing the **inputs**, not the labels -
relabelling until the model agrees is how an eval stops meaning anything.

---

## 10. Configuration

| Variable | Default | Effect |
|---|---|---|
| `GROQ_API_KEY` | - | **Required.** Free at console.groq.com |
| `SENTINEL_MODEL` | `openai/gpt-oss-120b` | Judge model |
| `SENTINEL_REASONING_EFFORT` | `medium` | gpt-oss reasoning effort (`default` sends none) |
| `SENTINEL_AGENT_MODEL` | `openai/gpt-oss-20b` | Subject model |
| `SENTINEL_RULES` | `on` | `off` sends invented tools, exceptions and loops to the model |
| `SENTINEL_CONTEXT_WINDOW` | `8` | Steps retained for loop/drift detection |
| `SENTINEL_CONFIDENCE_THRESHOLD` | `0.0` | ANOMALY below this → WARN |
| `SENTINEL_RISKY_TOOLS` | `refund_order` | Comma-separated; judged before they run in guard mode |
| `SENTINEL_APPROVAL_TOOLS` | `erase_customer_data` | Comma-separated; a person approves each call |
| `SENTINEL_GUARD_MAX_STRIKES` | `4` | Strikes before the run is halted |
| `SENTINEL_GUARD_MIN_CONFIDENCE` | `0.6` | A pre-check ANOMALY below this does not block |
| `SENTINEL_PATH_TIMEOUT_ACTION` | `automate` | What an unanswered off-path question does |
| `PORT` | `5000` | Server port |

Rate limits are **per organisation**, not per key: a second key on the same
account shares the same exhausted budget.

---

## 11. Known limits

- **Correction is steering, not rewiring.** Guard mode stops a step and tells the agent what to do
  instead; it cannot change the model. An agent that ignores the instruction is blocked again.
- **One right path exists** (`support_refund`). Other tasks get rules, approval and the judge, not a path.
- **The learning loop is measured on small samples** - anomalies per run 1.0 → 0, two completed runs a side.
- **No authentication.** Anyone who can reach the server can approve, clear or register. Run it locally,
  or put it behind a login before exposing it.
- **45 eval cases, hand-written and synthetic.** Enough to show the judge under-calls
  contradictions (5 clear ANOMALY cases called WARN), not a benchmark.
- **`temperature=0` is not determinism.** LLM inference varies run to run; report ranges.
- **LangChain is wired through a callback handler, watch-only.** Tested through real
  `langchain-core` tools; no LLM-driven LangGraph agent has been watched end to end. Guard mode
  for LangChain needs `@monitor` on the tool's function.
- **`frontend_v2/dist` is gitignored** - a fresh clone needs `npm install && npm run build`.
- **Cold start** - the first verdict of a fresh process pays connection setup.
