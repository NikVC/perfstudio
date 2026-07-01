# NFT Playbook — A Knowledge Book for Performance Test Specialists

> **Purpose** — A single, printable reference covering the three time horizons of a non-functional test engagement:
> 1. **Before the test** — meeting playbook, NFR question banks, stakeholder maps, scope design.
> 2. **During the test** — what to watch in real time, by phase and by layer.
> 3. **Across the lifecycle** — the 14 phases of an NFT engagement, end to end.
>
> Read the relevant section the day before any meeting or test run. The grey-area boxes are the ones you forget under pressure.

---

## Table of contents

1. [How to use this book](#how-to-use-this-book)
2. [The NFT test lifecycle (14 phases)](#the-nft-test-lifecycle-14-phases)
3. [Meeting playbook](#meeting-playbook)
   - [Meeting type matrix](#meeting-type-matrix)
   - [Stakeholder map](#stakeholder-map)
   - [Pre-meeting routine (every meeting)](#pre-meeting-routine-every-meeting)
   - [Kickoff / discovery meeting](#kickoff--discovery-meeting)
   - [NFR sign-off meeting](#nfr-sign-off-meeting)
   - [Critical-flow identification meeting](#critical-flow-identification-meeting)
   - [Scope-definition meeting](#scope-definition-meeting)
   - [Test design review](#test-design-review)
   - [Pre-test infrastructure walkthrough](#pre-test-infrastructure-walkthrough)
   - [Test report review](#test-report-review)
   - [Defect triage meeting](#defect-triage-meeting)
   - [Re-test sign-off meeting](#re-test-sign-off-meeting)
4. [NFR question bank](#nfr-question-bank)
5. [Critical-flow identification — question library](#critical-flow-identification--question-library)
6. [Test scope design — question library](#test-scope-design--question-library)
7. [Grey areas commonly forgotten before a test](#grey-areas-commonly-forgotten-before-a-test)
8. [Monitoring checklist during the test](#monitoring-checklist-during-the-test)
   - [Phase: pre-test baseline](#phase-pre-test-baseline)
   - [Phase: ramp-up](#phase-ramp-up)
   - [Phase: steady state](#phase-steady-state)
   - [Phase: cool-down](#phase-cool-down)
   - [Phase: post-test](#phase-post-test)
   - [Critical metrics by layer](#critical-metrics-by-layer)
   - [Grey areas easily missed during the test](#grey-areas-easily-missed-during-the-test)
9. [Severity rubric](#severity-rubric)
10. [Closing: companion knowledge bases](#closing-companion-knowledge-bases)

---

## How to use this book

| Situation | Where to start |
|---|---|
| You have a meeting tomorrow and your stomach is uneasy | Jump to [Meeting playbook](#meeting-playbook) and find the meeting type; read the pre-meeting routine + that meeting's question list + the relevant grey-area box. |
| A test is starting today / running right now | Jump to [Monitoring checklist during the test](#monitoring-checklist-during-the-test); keep it on a second monitor. |
| You are scoping a new engagement | Walk through [the NFT lifecycle](#the-nft-test-lifecycle-14-phases) once to set expectations with the client. Then dive into the [NFR question bank](#nfr-question-bank). |
| You just got assigned a test and feel out of your depth | Read this whole book once cover-to-cover. It takes about 90 minutes. Re-read individual sections before each engagement touchpoint. |

**Rules of thumb baked into this book:**

- Every checklist item has a **WHY** annotation. If you can't explain the WHY to a client, drop the item.
- Every grey-area note is something the author or a peer has been burned by in the field. They are short on theory and long on pain.
- The questions are framed so that **silence after the question = a red flag**, not just an unfilled cell. If a stakeholder cannot answer in 30 seconds, log a risk.

---

## The NFT test lifecycle (14 phases)

| # | Phase | Owner | Typical duration | Output / deliverable |
|---|---|---|---|---|
| 1 | **Engagement & scoping** | Account / delivery lead | 1–2 weeks | Statement of work; high-level scope; identified stakeholders |
| 2 | **NFR gathering & sign-off** | NFT lead + business owner | 1–3 weeks | Signed NFR document; SLA targets per transaction |
| 3 | **Critical-flow identification** | NFT lead + business + dev | 3–5 days | Ranked list of business-critical user journeys |
| 4 | **Test design & strategy** | NFT lead | 1 week | Test strategy doc: load profiles, test types, success criteria |
| 5 | **Environment & data preparation** | Client ops + NFT lead | 1–4 weeks | Test env access; data sets; load-gen placement |
| 6 | **Script development** | NFT engineers | 2–6 weeks | Recorded + correlated + parameterized scripts |
| 7 | **Script validation (smoke / dry-run)** | NFT engineers | 3–5 days | Smoke-test report; scripts that work for 1 vuser for 1 hour |
| 8 | **Test execution** | NFT engineers | Per cycle: 1 day to 2 weeks | Raw run results; controller logs |
| 9 | **Monitoring during test** | NFT engineers + client ops | Concurrent with execution | Live observations; in-run risk decisions (abort / continue) |
| 10 | **Analysis & diagnosis** | NFT engineers + dev | 2–5 days | Diagnostic findings; suspected root causes; evidence |
| 11 | **Reporting & sign-off** | NFT lead | 3–5 days | Executive report; per-transaction SLO verdict; recommendations |
| 12 | **Re-test cycle (if needed)** | NFT engineers | Loop back to phase 6 or 8 | Verification of fixes |
| 13 | **Production readiness sign-off** | All parties | 1–2 days | Go / no-go statement |
| 14 | **Post-go-live monitoring window** | Client ops + NFT (optional) | 1–4 weeks after release | Production observability; correlation with predicted load |

**Common lifecycle mistakes:**

- **Compressing phases 1–3 into a single kickoff meeting.** NFRs that emerge from one hour of conversation are almost always wrong. They need 2+ rounds with the business.
- **Starting phase 6 (script dev) before phase 5 (env access) is real.** Engineers write scripts against assumptions; later discover the test env behaves differently. Two weeks lost.
- **Skipping phase 7 (smoke).** Going from "script compiled" straight to "100 vusers, 30 min" hides parameter rollover, correlation drift, and data exhaustion until the real run.
- **Treating phase 14 as optional.** Without post-go-live correlation, you cannot calibrate your model for the next engagement — every project starts from zero again.

---

## Meeting playbook

### Meeting type matrix

| Meeting | When in lifecycle | Duration | Required outputs |
|---|---|---|---|
| Kickoff / discovery | Phase 1 | 60–90 min | Stakeholder map; rough business-critical flow list; access plan |
| NFR sign-off | Phase 2 | 60–90 min | Written, dated, signed NFR document |
| Critical-flow identification | Phase 3 | 60 min | Ranked top-10 flows with rationale |
| Scope-definition | Phase 4 | 45–60 min | In-scope / out-of-scope list; test-type plan |
| Test design review | Phase 4 → 6 | 60 min | Peer-approved test strategy document |
| Pre-test infra walkthrough | Phase 5 | 45 min | Confirmed network paths, ports, load-gen placement, allowlists |
| Test report review | Phase 11 | 45–60 min | Acceptance of findings; agreed actions |
| Defect triage | Phase 10–12 | 30–60 min, ad hoc | Per-defect owner + severity + ETA |
| Re-test sign-off | Phase 12 | 30 min | Go / no-go on retest results |

### Stakeholder map

For every engagement, identify a named individual for each role. **A vacant role is a risk; a "I'll find out" is a delay.**

| Role | Why they matter | What they sign off |
|---|---|---|
| **Business owner / product owner** | Only they can rank revenue impact, only they can accept residual risk | NFR document; final go / no-go |
| **Dev lead** | Knows what's feasible to record / script; owns app-level fixes | Test design feasibility; defect remediation |
| **DBA / data owner** | Owns test data volume, freshness, refresh cadence, schema parity with prod | Data readiness; query-tuning fixes |
| **Network / ops engineer** | Owns load-gen placement, firewall rules, LB config, allowlists | Network-path readiness |
| **Security contact** | Owns credential handling, PII rules, allowlist approvals for load gens | Sign-off on credential / test-data handling |
| **Vendor / 3rd-party account manager** | Owns sandbox vs prod confusion, rate limits, allowlists at their end | Rate limit raises; sandbox availability |
| **APM / SRE owner** | Owns observability dashboards, log retention, trace sampling | Read access to APM during test |
| **Release manager** | Owns the release calendar, blackout windows, change-control gates | Test window approval; production deploy gating |
| **Infrastructure architect** | Owns capacity sizing, scale-out triggers, prod-vs-test parity | Capacity recommendations |
| **NFT lead (you)** | Owns the test outcome | Test strategy, run execution, final report |

### Pre-meeting routine (every meeting)

Do this in the 30 minutes before any meeting. Skip nothing.

| # | Action | Why |
|---|---|---|
| 1 | Re-read the previous meeting's minutes | Open items often resurface; you look unprepared if you forget what was agreed |
| 2 | Pull the latest run's key numbers (if any) | "How are we tracking?" is always the first question; have one slide ready |
| 3 | Open the NFR document and any signed scope artifact | Avoids scope drift in real time |
| 4 | Know production's current baseline (peak users, peak TPS, P95s) | Anchors the conversation in reality |
| 5 | List unanswered questions from prior meetings | Forces follow-through; otherwise items disappear into Outlook |
| 6 | List risks logged since last meeting | Surface them early in the agenda, not at the end |
| 7 | Confirm required attendees have accepted | Missing key roles means deferred decisions; reschedule if a sign-off owner is absent |
| 8 | Have an "asks" list ready | Most meetings end with the host being asked what they need; have it ready |
| 9 | Pre-draft the minutes template | Capture decisions, owners, ETAs in real time, not after the fact |

### Kickoff / discovery meeting

**Goal:** establish the relationship, identify the people, and surface the high-level risk areas.

**Must walk away with:**

- Stakeholder map with names + emails for every role above (vacancies flagged)
- High-level (unranked) list of business-critical user journeys
- Access plan: who provisions test env access for whom, by when
- Rough date for NFR sign-off meeting
- Whether AI / agentic / GenAI flows are in scope (often a surprise)

**Questions to ask (business side):**

| ID | Question | Why |
|---|---|---|
| Q-K-B-01 | Which one transaction, if it slowed 2× tomorrow, would your business lose money fastest? | Forces ranking past "everything is critical" |
| Q-K-B-02 | Walk me through the last two production performance incidents. | Surfaces real risk areas; tells you their incident maturity |
| Q-K-B-03 | What is the cost of a one-hour outage at peak? | Calibrates your urgency vs their tolerance |
| Q-K-B-04 | Who in this room can sign off on the final NFR document? | Names a decision-maker before scoping ambiguity emerges |
| Q-K-B-05 | Are there compliance regimes that constrain test data (PCI, HIPAA, GDPR, RBI, SOX)? | Affects what data you can use and where load gens may sit |
| Q-K-B-06 | Are there ongoing feature flags, A/B tests, or experiments active in the prod traffic mix? | Test results are meaningless if traffic split changes mid-run |

**Questions to ask (technical side):**

| ID | Question | Why |
|---|---|---|
| Q-K-T-01 | What is the architecture in one diagram? Three tiers? Microservices? Mainframe back end? | Shapes your script strategy and protocol coverage |
| Q-K-T-02 | What is the front door — single domain, multi-region, CDN, GSLB? | Tells you where load gens should sit |
| Q-K-T-03 | Are there CAPTCHAs, WAF challenges, or bot-detection on the flows we'll test? | Akamai / Cloudflare / DataDome / Imperva will block load — needs allowlist or impersonation |
| Q-K-T-04 | What's the auth model — basic, OAuth, SAML, mTLS, SSO via IdP? | Auth handling is the #1 script-development time sink |
| Q-K-T-05 | What protocols are in play besides HTTPS — WebSocket, gRPC, MQTT, Kafka, SOAP, mainframe screens? | Most tool stacks default to HTTP only |
| Q-K-T-06 | Which 3rd-party services are in the test path (payment, KYC, SMS, email, maps, ads)? | Rate limits will surprise you mid-run |

**Grey areas to raise explicitly in kickoff:**

- **CAPTCHAs.** Always confirm presence + bypass path. Forgetting this kills entire test runs two weeks in.
- **AI / LLM endpoints in the flow.** Variable response times, vendor rate limits per minute, token-based pricing. Often hidden.
- **Production traffic patterns.** The peak window of a banking app is the lunch hour; the peak window of an e-commerce app is 6–10 PM. Wrong window = wrong test.
- **Shared environment.** If the test env is shared with developers, your results will be noisy. Confirm exclusive windows.

### NFR sign-off meeting

**Goal:** convert "we need it to be fast" into measurable, transaction-level targets that someone signs and dates.

**Must walk away with a written, dated document containing:**

| Section | Detail |
|---|---|
| Peak concurrent users | With explicit unit: logged-in users vs sessions vs requests-per-second vs vusers |
| Peak transactions per second | Per transaction type, not aggregate |
| Response-time SLAs | P50, P95, P99 separately; not just an average |
| Error rate ceiling | By transaction; by HTTP class (4xx vs 5xx); over what time window |
| Peak business window | Time-of-day, day-of-week, day-of-month, day-of-year |
| Growth projection | 12-month and 36-month, separately |
| Endurance target | Sustained load duration (4 hr? 8 hr? 24 hr?) — when memory leaks surface |
| Recovery time objective (RTO) | After failure, max time to resume |
| Recovery point objective (RPO) | Max acceptable data loss |
| Acceptance criteria | Per transaction, the threshold above which the release is blocked |

**Common mistakes in the NFR sign-off meeting:**

- Accepting "response time should be under 2 seconds" as an SLA. **Whose 2 seconds — P50 or P99? Under what load?** Always pin both.
- Accepting aggregate TPS without per-transaction breakdown. The 80/20 rule applies: 20% of transactions cause 80% of load, and they're not always the obvious ones.
- Letting the meeting end with "we'll send it over." If it isn't written and dated in the meeting, it isn't an NFR — it's a wish.
- Failing to define what happens at 1.5× or 2× peak. Most production incidents happen at unexpected load multiples; the NFR should explicitly say "system must remain stable but degraded at 1.5×; throttle gracefully at 2×."

### Critical-flow identification meeting

**Goal:** rank user journeys by business-critical priority and pick the top 5–10 for testing.

**Questions to drive ranking:**

| Lens | Question | Output |
|---|---|---|
| **Revenue** | What flow generates the most direct revenue per hour? | Top-3 by revenue impact |
| **Volume** | What flow has the highest hit count in production logs? | Top-3 by traffic |
| **Visibility** | What flow has the most user-visible failure mode? (e.g., checkout) | Top-3 by reputation impact |
| **Regulatory** | What flow is required for compliance regardless of traffic? (audit, KYC, statement generation) | Mandatory inclusions |
| **Periodic** | What flow runs only on specific cycles? (EOD batch, month-end close, EOY rollover) | Add to soak / endurance plan |
| **External** | What flow touches an external vendor and is rate-limited? | Add to throttling test plan |
| **Historical** | Which flows have had production incidents in the last 6 months? | Auto-include in test scope |
| **Silent-critical** | Which flows fail silently but affect data integrity? (audit logs, replication, idempotency keys) | Add validation assertions to scripts |

**Rule of thumb:** if a business owner cannot tell you the per-hour revenue or per-hour transaction count for a flow, the flow is not yet ranked. Send them away with homework before sign-off.

### Scope-definition meeting

**Goal:** lock in what is in scope and, more importantly, what is **out** of scope with the same level of detail.

**In-scope vs out-of-scope clarification questions:**

| Question | Why it matters |
|---|---|
| Which environments are in test scope? (Dev / QA / pre-prod / prod-like / prod-replica) | "Pre-prod" can mean five different things across teams |
| What ratio of prod data volume does the test env hold? (1×, 10%, 1%, synthetic-only) | Index performance shifts dramatically across volumes |
| What ratio of prod CPU / RAM / replicas does the test env hold? | Halving the back-end = halving the throughput; tells you what to extrapolate |
| Which test types are in scope? (Load / stress / spike / soak / volume / failover / DR / chaos) | Each type has its own deliverable — don't promise all five for the price of one |
| Are we testing front-end performance (Lighthouse, Core Web Vitals) or back-end only? | Front-end is a different toolset; bait-and-switch with client is common |
| Are mobile / device-specific scenarios in scope? | Different network throttling, different protocol stack, different geo profiles |
| Is the test window inside a change-freeze window or release blackout? | Schedule risks are best caught now, not three days before |
| Who owns test-data cleanup if a script fails mid-run? | Leftover state breaks the next run; nobody admits ownership later |
| Are we coexisting with another team's tests in the same environment? | Co-tenant noise invalidates your results |
| What is the SLA on test-env availability if it goes down mid-test? | Some clients have 8-hour recovery SLAs on test envs |

### Test design review

**Goal:** peer-validate the test strategy before scripting begins. This catches expensive mistakes when they cost an hour, not a week.

**Items to review:**

- Load profile shape: ramp-up rate, hold duration, ramp-down rate, total vusers
- Pacing model: think-time distribution shape, iteration pacing constraints
- Data partitioning across vusers (unique vs shared vs cycle)
- Workload mix: per-transaction TPS targets, matching production ratios
- Success / failure criteria per transaction
- Test types and their objectives explicitly listed
- Risks and assumptions documented

**Peer review checks:**

- Does the planned load actually hit the NFR target, or does the math fall short? (Vusers × iterations/min × hit ratio should equal target TPS.)
- Are the assumed think times defensible? (Real prod think times follow lognormal, not uniform.)
- Is there a baseline-establishment run before the main load run?
- Is there a smoke / dry-run plan before the full execution?

### Pre-test infrastructure walkthrough

**Goal:** confirm that the network path, load-gen placement, and access permissions are real and tested.

**Walkthrough checklist:**

| # | Item | Verified by |
|---|---|---|
| 1 | Load-gen machines are provisioned + accessible | NFT lead logs in |
| 2 | Load gens can reach the target endpoints (telnet / curl probe) | NFT lead runs the probe |
| 3 | LB / WAF / CDN have allowlisted load-gen IPs | Network engineer confirms in writing |
| 4 | DNS resolution from load gens returns the expected target | NFT lead runs nslookup |
| 5 | TLS / cert handshake from load gens succeeds | NFT lead runs openssl s_client |
| 6 | NTP is configured and synced on every load gen | NFT lead confirms; drift logged |
| 7 | Time zone is correct on load gens (logs will be cross-referenced) | NFT lead confirms |
| 8 | Sufficient ephemeral ports on Windows load gens (registry tweak if needed) | NFT lead confirms |
| 9 | File-descriptor limits raised on Linux load gens | NFT lead confirms via ulimit |
| 10 | Test-data files are placed on each load gen and accessible | NFT lead confirms |
| 11 | APM / monitoring access is set up for client side | Client confirms in writing |
| 12 | Run-time logs / output paths have free disk space | NFT lead confirms |

### Test report review

**Goal:** present findings; secure acknowledgement (or contest) of each; agree on action owners.

**Report contents (use as agenda):**

1. **Executive summary** — pass / fail per critical flow; one sentence each
2. **NFR compliance table** — per transaction: target vs measured P50/P95/P99/error rate
3. **Critical findings** — issues that block release, with evidence and recommended action
4. **Major findings** — issues that degrade performance, with workarounds
5. **Minor findings** — issues that are observable but not impactful
6. **Trends** — comparison against any prior run baseline
7. **Risks and assumptions encountered during execution**
8. **Recommended next steps** — owners, ETAs, retest scope

**Discussion discipline:**

- One finding at a time
- Each finding must end with: owner, severity, agreed action, retest scope, ETA
- Findings without owners go in a "rejected — needs business decision" bucket; do not let them disappear
- If the client disputes a finding, log it as a dispute with their stated reasoning — don't argue; capture and circle back with evidence

### Defect triage meeting

**Goal:** for each defect, agree severity, owner, fix timeline, and retest condition.

**Per-defect template:**

- Defect ID + title
- Symptoms observed (with evidence — graph, log line, transaction ID)
- Suspected root cause (with confidence: low / medium / high)
- Severity per the [severity rubric](#severity-rubric)
- Owner — a named person, not a team
- Fix ETA
- Retest scope: which transaction(s), at what load, for how long
- Acceptance criteria for retest pass

**Discipline:**

- Severity is set by the impact, not by the politics. A "high" cannot be downgraded to "medium" because the fix is hard.
- "Cannot reproduce" is not a closure reason during NFT. Defects that cannot be reproduced get monitored conditions and retested.

### Re-test sign-off meeting

**Goal:** confirm whether the retest passed and whether the release is unblocked.

**Acceptance gates:**

- Each previously failed transaction now meets its NFR target — confirmed in writing
- No new regressions in transactions that were previously passing
- Evidence (graphs, log snippets, transaction IDs) attached to the sign-off
- If partial pass, scope of remaining defects + agreed mitigation
- Named decision-maker signs the go / no-go statement

---

## NFR question bank

Organized by NFR category. Take the relevant subset to each meeting. Every question has a **why** so you can defend it under pushback.

### Performance NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-P-01 | What is the peak concurrent user target — in what unit? (logged-in users / sessions / vusers / TPS) | Unit mismatch is the #1 reason NFRs are unmeasurable |
| Q-NFR-P-02 | What is the peak TPS target broken down per transaction? | Aggregate TPS hides the high-cost transactions |
| Q-NFR-P-03 | Per transaction: what is the P50, P95, P99 response-time target? | P50 alone is misleading; P99 is where SLOs live |
| Q-NFR-P-04 | What is the acceptable error rate ceiling, by transaction, by HTTP class? | 5xx vs 4xx have different meanings; aggregate hides both |
| Q-NFR-P-05 | What is the peak window — time-of-day, day-of-week, day-of-month, day-of-year? | Wrong window = wrong test |
| Q-NFR-P-06 | How long must the system sustain peak load? (15 min? 1 hr? 8 hr?) | Endurance criteria; memory leaks surface only with duration |
| Q-NFR-P-07 | What think-time distribution should the test model? Uniform, exponential, lognormal, recorded? | Wrong distribution = wrong serialization on locks |
| Q-NFR-P-08 | Are response-payload-size targets in scope? | Bandwidth-heavy responses can saturate LB before app does |

### Capacity NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-C-01 | What is the 12-month load projection? 36-month? | Capacity tests must hit the future, not just today |
| Q-NFR-C-02 | At what load multiplier must the system remain stable but degraded? (1.5×? 2×?) | "Stress" test scope; sets the upper test bound |
| Q-NFR-C-03 | At what load multiplier is graceful degradation acceptable (queueing, rate-limiting, friendly errors)? | "Spike" test scope |
| Q-NFR-C-04 | At what load multiplier is the system allowed to fail outright? | Defines the disaster threshold; legitimately useful number |
| Q-NFR-C-05 | What is the expected mix of read vs write operations? | Wrong mix = wrong DB tuning recommendations |

### Availability NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-A-01 | What is the contractual uptime SLA? (99.9%? 99.95%? 99.99%?) | Pin the number of minutes per month |
| Q-NFR-A-02 | What is the RTO (recovery time objective) after failure? | Sets failover test acceptance |
| Q-NFR-A-03 | What is the RPO (recovery point objective)? | Sets DR / data-loss test acceptance |
| Q-NFR-A-04 | What are the planned maintenance windows? Is the test allowed to coincide? | Schedule-risk surfacing |
| Q-NFR-A-05 | Is there a documented graceful-degradation strategy under partial failure? | Tells you what to test in the chaos / failover suite |

### Endurance NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-E-01 | What is the maximum continuous load duration in production? (peak hour? 8 hours? 24 hours?) | Sets soak duration |
| Q-NFR-E-02 | What is the acceptable memory growth per hour under sustained load? | Memory leaks; if not specified, lean to zero growth |
| Q-NFR-E-03 | Are nightly batch jobs in scope? Backups? Index rebuilds? | They hit the same DB during a soak window |
| Q-NFR-E-04 | What is the rotation strategy for logs, temp files, caches during a long run? | Disk exhaustion silently kills 4-hour soaks |

### Scalability NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-S-01 | What is the vertical scale ceiling? (max CPU / RAM per node) | Tells you when to push horizontal |
| Q-NFR-S-02 | What triggers horizontal scale-out? (CPU %? queue length? custom metric?) | Tests must validate the trigger fires correctly |
| Q-NFR-S-03 | What is the scale-out latency — how long from trigger to new capacity online? | Affects spike-test acceptance |
| Q-NFR-S-04 | Is scale-in (de-provisioning) tested too? | Often skipped; causes cost surprises |
| Q-NFR-S-05 | Is the system tested for cold-cache behavior post scale-out? | New instances arrive cold; user-visible during ramp |

### Recoverability NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-R-01 | What is the documented failover procedure for each tier? (web → app → DB) | Tells you what to script for failover testing |
| Q-NFR-R-02 | What is the failback procedure once the primary recovers? | Often forgotten; failback is its own performance event |
| Q-NFR-R-03 | What is the acceptable data-loss bound during failover? | Validates RPO under real load |
| Q-NFR-R-04 | Are there active-active or active-passive configurations? | Different test approaches each |
| Q-NFR-R-05 | Is graceful in-flight transaction handling required on failover? | Sets the bar very high; needs separate test |

### Security NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-SEC-01 | What TLS version and cipher suites are required? | Stricter ciphers cost more CPU; affects throughput |
| Q-NFR-SEC-02 | Is OCSP stapling enabled? | Disabled stapling adds latency per handshake |
| Q-NFR-SEC-03 | Is mTLS required from the load gens? | Adds handshake cost; requires cert provisioning |
| Q-NFR-SEC-04 | What is the credential rotation cadence during a long test? | Tokens expire mid-soak; need refresh logic in script |
| Q-NFR-SEC-05 | Are there WAF rules that may rate-limit our load? | Surprises a quarter of all engagements |
| Q-NFR-SEC-06 | Are load gens allowlisted at WAF / Akamai / Cloudflare? | Non-allowlisted load = 403 floods looking like app errors |
| Q-NFR-SEC-07 | What PII handling rules apply to test data? | Masking, synthetic data, or production-derived under DPA |

### Compliance NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-COM-01 | What regulatory regimes apply? (PCI DSS, HIPAA, GDPR, RBI, SOX, FedRAMP) | Constrains data, geo of load gens, retention |
| Q-NFR-COM-02 | Is test data required to be synthetic, masked, or anonymized? | Affects data factory design |
| Q-NFR-COM-03 | Are there geo-residency constraints on where load gens can sit? | Cross-border load may itself be a compliance issue |
| Q-NFR-COM-04 | Is audit logging required to validate during the test? | Adds assertions to the script |
| Q-NFR-COM-05 | Is performance evidence retention required? (run logs, reports kept for N years) | Affects archival plan |

### Geographic / network / device NFRs

| ID | Question | Why |
|---|---|---|
| Q-NFR-G-01 | Where are real users — by region, by ISP, by device class? | Load-gen placement should mirror real distribution |
| Q-NFR-G-02 | What is the network condition mix? (wired / wifi / 4G / 5G / rural broadband / dial-up) | Latency injection at load gen may be needed |
| Q-NFR-G-03 | What is the device mix? (desktop / mobile / tablet / IoT / kiosk) | Affects payload size assumptions |
| Q-NFR-G-04 | What browser mix? Real user-agent strings? | Some apps gate on User-Agent; recording one is dangerous |
| Q-NFR-G-05 | What is the typical concurrent-user-per-region peak ratio? | Helps partition load across geo load gens |

---

## Critical-flow identification — question library

Use these to rank flows. Output is a top-10 list with rationale.

| Lens | Question | Trigger to include |
|---|---|---|
| Revenue | What is the per-hour revenue this flow generates? | Top 3 by revenue go in |
| Volume | What is the per-hour hit count in prod logs? | Top 3 by volume go in |
| Visibility | Which flow has the most user-visible failure mode? | Reputation-critical flows (checkout, login, search) go in |
| Regulatory | Which flow is required for compliance regardless of traffic? | KYC, audit, statement gen — auto-include |
| Periodic | Which flows fire only on specific cycles? (EOD, month-end, EOY) | Add to soak / endurance plan |
| External | Which flows touch a rate-limited vendor? | Test vs sandbox or with raised limits |
| Historical | Which flows have had production incidents in the last 6 months? | Auto-include |
| Silent | Which flows fail silently but corrupt state? (idempotency, audit logs, replication) | Add validation assertions |
| Edge cases | What happens on retry / partial failure / timeout? | Often missed; deserves dedicated negative testing |
| User journey | What is the most common user path end-to-end (login → … → logout)? | Realistic mixed-load scenario |

**Rule of thumb:** if a flow lacks a per-hour count or per-hour revenue number, it is **not ranked**. Send the business owner away with homework and revisit before sign-off.

---

## Test scope design — question library

| ID | Question | Why |
|---|---|---|
| Q-SCOPE-01 | What environments are in scope? | "Pre-prod" can mean five different things |
| Q-SCOPE-02 | Test-env data volume vs prod? (1×, 10%, 1%, synthetic-only) | Index performance shifts with cardinality |
| Q-SCOPE-03 | Test-env infrastructure vs prod? (CPU, RAM, replicas, DB size) | Sets the extrapolation factor for findings |
| Q-SCOPE-04 | Which test types are in scope? (load / stress / spike / soak / volume / failover / DR / chaos) | Each is its own deliverable |
| Q-SCOPE-05 | What are the test windows (start / end / blackout periods)? | Schedule conflicts are best caught now |
| Q-SCOPE-06 | Is the env shared with other teams during the test window? | Co-tenant noise invalidates results |
| Q-SCOPE-07 | Who owns test-data cleanup on failure? | Leftover state breaks the next run |
| Q-SCOPE-08 | What is the test-env recovery SLA if it crashes mid-test? | Some clients have 8-hour SLAs on non-prod |
| Q-SCOPE-09 | What is the maximum total test duration the env can sustain? | Limits soak length |
| Q-SCOPE-10 | Is front-end performance (Lighthouse, Web Vitals) in scope or only back-end? | Different toolset; common scope creep |
| Q-SCOPE-11 | Are mobile / IoT / kiosk scenarios in scope? | Different protocol stacks, different geos |
| Q-SCOPE-12 | Is the result expected before / during / after a release window? | Affects urgency and report shape |

---

## Grey areas commonly forgotten before a test

These items, missed before kickoff, are responsible for an outsized share of "test failed for non-app reasons" outcomes.

| # | Grey area | Consequence when forgotten |
|---|---|---|
| 1 | **Retry behavior on failure.** Does the app retry? With backoff? With idempotency keys? | Retries inflate apparent throughput and hide the real error rate; you'll report passing numbers that mask a broken back end |
| 2 | **3rd-party rate limits.** SMS providers, KYC, payment gateways, mapping APIs, ad networks. | Vendor cuts you off mid-run; entire test wasted; client annoyed |
| 3 | **Prod batch / cron / ETL schedules.** Anything firing during your test window | You compete with batch jobs you didn't account for; results unreproducible |
| 4 | **Think-time distribution shape.** Uniform vs lognormal vs recorded | Wrong shape = wrong contention patterns; tuning recommendations are wrong |
| 5 | **Browser cache behavior.** Real users get 304s; replay re-downloads everything | Inflated bandwidth, inflated LB CPU, wrong tuning |
| 6 | **Cold-cache vs warm-cache testing.** Test always starts cold; prod always runs warm | Penalizes the app for behavior real users never see |
| 7 | **Stickiness mechanism.** Cookie? IP? None? What's the timeout? | Wrong vuser model: cookie stickiness = vuser must persist; IP stickiness = NAT issues from load gen |
| 8 | **CAPTCHA / WAF / bot detection** on the flow path | Tests fail with 403s looking like app errors |
| 9 | **Active feature flags / A/B tests / experiments** during the run | Traffic split changes mid-run; results unreproducible |
| 10 | **Data cleanup ownership on script failure** | Half-completed transactions break the next run; nobody admits ownership |
| 11 | **Time zone of the test window.** Client says "6 PM" — whose 6 PM? | 12-hour offset = test runs against actual prod peak by accident |
| 12 | **Test data cardinality vs prod.** 1,000 test products vs 1M prod products | Wildly different index performance; tuning recommendations land wrong |
| 13 | **Environment sharing with other teams' tests** | Another team's regression run pollutes your numbers |
| 14 | **CDN / edge caching in prod that doesn't exist in test env** | Test bypasses caching layer; measures the wrong tier |
| 15 | **Auth token expiry vs scenario duration** | Token expires mid-soak; 401 flood looks like an app failure |
| 16 | **Log levels on app servers in test env** | DEBUG/TRACE logging that doesn't exist in prod skews results |
| 17 | **Browser cache headers in HAR replay** | Re-recorded HAR re-downloads everything; bandwidth saturation is artificial |
| 18 | **DNS caching by the load-gen language runtime** (Java caches DNS forever by default) | First iteration includes DNS; subsequent ones don't; cost is masked |
| 19 | **Connection-pool sizes** (app server, DB, HTTP client) under your planned load | The #1 cause of production-load incidents |
| 20 | **What happens on the load-gen side at peak ephemeral port use** | Windows load gens silently exhaust ports at ~28k connections |
| 21 | **NTP sync across multiple load gens** | Drift = "concurrent" users are not concurrent; ramp graphs are wrong |
| 22 | **Load-gen geographic placement vs target server** | Mumbai load gen to US prod = 220 ms baseline; you measure speed of light |
| 23 | **Load-gen logging verbosity** (VuGen Extended Log = Yes is a CPU killer) | Reported slowdowns are the *test* slowing down, not the app |
| 24 | **SSL session resumption.** Real browsers resume; load gens often don't | Over-measured TLS handshake cost; over-tune the wrong tier |
| 25 | **Connection keep-alive timeouts.** LB closes idle at 30 s; script holds 2 min | First request after idle gets new TCP handshake; spike masquerades as app slowdown |

---

## Monitoring checklist during the test

The test is running. You have one chance to capture evidence in real time. Use the checklist below per phase; keep [critical metrics by layer](#critical-metrics-by-layer) visible on a second monitor.

### Phase: pre-test baseline

Run **before** the load test fires, for 5–10 minutes, at zero load. Establishes "what does idle look like."

| Item | Why | Capture |
|---|---|---|
| Application servers idle CPU, RAM, GC pattern | Anchors any growth attributed to load | Screenshot or APM export |
| DB idle: connection count, slow query count, lock waits | Anchors DB-tier deltas | Screenshot |
| LB idle: active connections, request rate | Reveals "background noise" (other tenants, health checks) | Screenshot |
| Load-gen idle: CPU, RAM, ephemeral port count, FD count | Confirms generators are not pre-loaded | Screenshot |
| Network path: ping RTT, traceroute, DNS resolution time | Anchors any network-tier deltas | Saved log |
| APM dashboards loaded and confirmed accessible | "Add a window during a fire" is too late | Bookmark each tab |
| Time on every machine within 100 ms via NTP | Cross-tier log correlation requires it | NTP query screenshot |
| Disk space free on load gens + log targets | Soak / endurance kills come from full disks | df / Get-Volume output |
| Test data files placed, row counts correct | Last chance to catch data exhaustion before run | Row count printed |

### Phase: ramp-up

Watch live. Most "test failures" surface here, not in steady state.

| Watch for | Likely cause | Action |
|---|---|---|
| Errors spike before reaching target vuser count | Auth / data exhaustion, allowlist gap, vendor rate limit hit | Abort and investigate before wasting the full run |
| Response time climbs steeply (not gently) with vusers | Connection pool saturated; GC kicking in too early; thread pool full | Capture exact vuser count at inflection point |
| Throughput plateaus before vuser target | Saturation point reached; system can't scale linearly | Capture saturation TPS; this is the practical capacity |
| GC pause graph shows early Full GCs | Heap sized wrong, allocation rate too high | Pull GC log; do not tune yet — capture state |
| LB shows 502 / 504 even with low load | Health-check failures, upstream timeouts | Coordinate with ops in real time |
| Load-gen CPU > 70% well before target | Load gens are the bottleneck, not the app | Stop test; add load gens; restart |

### Phase: steady state

This is where the actual measurement happens. Run for at least 30 minutes; 60+ for soak.

| Watch for | What it tells you |
|---|---|
| **Stable response time over time** | App is in equilibrium; SLO numbers are real |
| **Slow upward drift in response time** | Memory leak, log rotation pending, queue backlog growing |
| **Periodic spikes at regular intervals (10–60 s)** | Almost always GC; sometimes log rotation; sometimes scheduled job |
| **Saw-tooth pattern in heap utilization** | Healthy GC; spikes between teeth are pause times |
| **Heap floor rising over time** | Memory leak; old-gen not being reclaimed fully |
| **Error rate stable but non-zero** | Often expected — capture which transactions, which codes |
| **Error rate climbing** | Real degradation; capture the inflection point |
| **CPU near 100% on one core but low on others** | Thread serialization, lock contention, single-threaded path |
| **Network retransmit rate above 0.1%** | Network is the issue, not the app; percentiles are skewed |
| **DB connection pool at 100% used** | The #1 cause of production-load incidents in your career |
| **Slow queries appearing only under load** | Index missing, statistics stale, plan flipped |
| **Stuck threads / hung connections in app server** | Deadlock or downstream timeout; thread-dump capture window |
| **Cache hit ratio dropping** | Cache eviction pressure; capacity vs working-set mismatch |

### Phase: cool-down

After ramp-down. Often skipped — has hidden value.

| Watch for | Why it matters |
|---|---|
| Connection counts returning to baseline | Confirms no leaked connections; if not, leak in app or in test |
| Response time returning to baseline | Confirms system is not in degraded post-load state |
| GC settling to background activity | Confirms heap is not stuck in degraded state |
| Errors continue after ramp-down ends | Queues are still draining; capture how long |
| Disk usage on load gens | Often forgotten; logs may have grown alarmingly |
| Time stamps end cleanly across all tiers | Correlation across tiers requires it |

### Phase: post-test

Within the hour after the run ends.

| Item | Why |
|---|---|
| Snapshot all dashboards (APM, infra, LB, DB) to PDF or image | Dashboards may auto-refresh and lose state |
| Save load-gen logs to durable storage | Default temp folders get cleaned |
| Export the Analysis raw data to .lrr / Locust CSV / database | Required for diff against future runs |
| Tag the run with git commit, env config snapshot, test config snapshot | Provenance for the report |
| File any incident-style observations (e.g., LB CPU 100% at 23:14:07) | Memory fades fast |
| Capture all GC logs from app servers if available | Most important single artifact for back-end diagnosis |
| Capture all thread dumps if any thread-related anomaly | Stuck-thread analysis is impossible without these |
| Note infrastructure events during the window (deploys, restarts, alerts) | Common cause of "anomalies" turning out to be unrelated |

### Critical metrics by layer

Watch these continuously. Anything above the threshold is a red flag.

#### Load generator (the test, not the system under test)

| Metric | Threshold | Why |
|---|---|---|
| Vuser count actual vs planned | ±2% | Drift = scenario error, not app issue |
| CPU | < 70% sustained | Above this, your latency numbers are wrong, not the app's |
| RAM in use | < 80% | Swapping = test slowdown reported as app slowdown |
| TIME_WAIT socket count (Windows) | < 28k | Ephemeral port exhaustion masquerades as connection refused |
| File descriptor count (Linux) | < 70% of ulimit | Silent degradation above this |
| Disk free on log path | > 5 GB | Soak tests die at 0 |
| Outbound bandwidth at NIC | < 70% of capacity | Saturated NIC = wrong latency numbers |

#### Network path

| Metric | Threshold | Why |
|---|---|---|
| TCP retransmits | < 0.1% of segments | Above = network issue; will skew tail percentiles |
| DNS resolution time | < 5 ms P95 | Cached after first hit; very-first-iteration cost only |
| RTT from load gen to target | Documented baseline; alert on >20% drift | Geo / routing change mid-run is rare but devastating |
| MSS / MTU mismatch indicators | Zero | Black-hole connectivity; rare but maddening |

#### Load balancer / reverse proxy

| Metric | Threshold | Why |
|---|---|---|
| Active connections | < documented LB capacity | Saturation has cascading effects |
| New connections / sec | Trend stable, no spikes | Spikes = keep-alive failure or pool churn |
| Backend health-check status | All green | Health-check thrash will pull capacity in/out unpredictably |
| LB CPU | < 70% | TLS termination is CPU-heavy; LB-bound throughput is real |
| 502 / 504 rate | < 0.05% | Upstream timeout or downstream refusal; not an app fault per se |
| SSL handshake rate | Compare with new-connection rate | Mismatch = no session resumption happening |

#### Application servers (Java, .NET, Node, etc.)

| Metric | Threshold | Why |
|---|---|---|
| CPU per node | < 70% sustained | Headroom for GC and spikes |
| Heap used after Full GC | < 75% of -Xmx | Above = memory pressure; leak likely |
| GC pause time per minute (cumulative) | < 5% | Above = stop-the-world is eating your throughput |
| Thread count | Stable trend | Growing = thread leak or pool misconfigured |
| HTTP / app-server thread pool utilization | < 80% | Above = queueing, P99 will spike |
| Open file descriptors | < 70% of ulimit | Connection / file leak signal |
| Error rate per second (per node) | Stable trend | Climbing = node-level issue developing |

#### Database

| Metric | Threshold | Why |
|---|---|---|
| Connection pool utilization | < 80% | The #1 cause of load-test failures in production-class apps |
| Active sessions | Stable trend | Growing = sessions leaking, not being returned to pool |
| Lock waits / blocking sessions | < documented norm | Any growth = contention developing |
| Slow query count | < documented norm | Plan flips under load are common; capture the SQL |
| Buffer cache hit ratio | > 95% (varies by engine) | Below = disk-bound; tune indexes |
| Disk IOPS | < provisioned ceiling | Disk-bound DB silently degrades |
| Replica lag | < acceptable RPO | Replicas falling behind = read-after-write anomalies |
| Deadlock rate | Zero | One deadlock is a defect; many is a design issue |

#### Caching layer (Redis, Memcached, app-level)

| Metric | Threshold | Why |
|---|---|---|
| Hit ratio | > 90% (depends on use case) | Below = cache too small or wrong eviction strategy |
| Eviction rate | < documented norm | Eviction storms = capacity issue developing |
| Connection count | < provisioned max | Cache pool exhaustion is common under load |
| Memory used | < 80% of capacity | Sets your eviction-pressure ceiling |
| Latency P99 on get / set | < 5 ms | Above = the cache is the bottleneck |

#### Operating system layer (every server)

| Metric | Threshold | Why |
|---|---|---|
| CPU utilization | < 70% sustained | Headroom for spikes |
| Run queue length | < num CPUs | Above = CPU saturation, latency injection |
| Context switch rate | Stable trend | Spikes = thread thrashing or interrupt storm |
| Free memory / available | > 10% | Below = swap risk, GC pressure |
| Swap in/out rate | Zero | Any nonzero is a red flag for app-server boxes |
| Disk I/O wait | < 10% | Above = disk-bound; latency injected |
| Network errors / drops | Zero | Indicates NIC or LRO/TSO issue |

### Grey areas easily missed during the test

These are the things you take for granted that are actually causing your results to be wrong.

| # | Grey area | Why it bites |
|---|---|---|
| 1 | **SSL session resumption.** Real browsers resume; LR / Locust often don't. | Your TLS handshake cost is 5–10× what prod users see. Over-tune the wrong tier. |
| 2 | **Keep-alive expiry mismatch.** LB closes idle at 30 s; script holds 2 min. | First post-idle request gets a new handshake; spike masquerades as app slowdown. |
| 3 | **Cookie jar reset per iteration.** Most generators reset cookies; prod users don't. | Every iteration is cold-cache user; app cache hit rate is artificial. |
| 4 | **Static asset replay.** HAR includes CSS / JS / images; prod users get 304s. | Re-downloads inflate bytes-on-wire, LB CPU, network saturation. |
| 5 | **Think-time skew.** Scripted = uniform; real = lognormal. | Uniform = pulsed load = wrong lock contention behavior. |
| 6 | **Load-gen clock drift.** Spans regions, NTP drift > 200 ms. | Concurrent users are not concurrent; ramp graphs are wrong. |
| 7 | **Logging on the load gen** (e.g., VuGen Extended Log = Yes). | Test slowdown reported as app slowdown. |
| 8 | **Geographic placement of load gens.** Mumbai testing US prod at 220 ms RTT. | Most of your "response time" is speed of light, not app. |
| 9 | **DNS caching by JVM** (60 s default; sometimes forever). | First iteration cost only; subsequent iterations hide it. |
| 10 | **Connection-pool size on the load-gen-side HTTP client.** | Caps your apparent throughput at the test, not the app. |
| 11 | **Iteration pacing math.** Vusers × iterations/min × hit ratio must equal target TPS. | Common off-by-2× errors. Validate before run, not after. |
| 12 | **APM sampling rate.** 10% trace sampling means 90% of your problem traces are gone. | Confirm sampling is 100% for the test window. |
| 13 | **Log levels in the test env.** DEBUG/TRACE logging that doesn't exist in prod. | Wildly inflated CPU and latency; recommend log-level parity. |
| 14 | **Feature flags / experiments active during the test window.** | Traffic split changes mid-run; results unreproducible. |
| 15 | **Background batch jobs running during the test window.** | You compete with them for CPU, IO, DB. Confirm a freeze. |
| 16 | **Auth token TTL vs test duration.** Token expires mid-run. | 401 flood mid-test looks like an app outage. |
| 17 | **Co-tenant load on shared test env.** Another team's load test. | Your numbers include their noise. Confirm exclusive window. |
| 18 | **Disk space on app-server log targets.** Soak fills it. | App stalls or crashes silently mid-soak; not the test's fault but reported as one. |
| 19 | **Snapshot-only views of metrics.** Dashboards refresh and you lose state. | Always export to PDF / image at critical moments. |
| 20 | **TIME_WAIT exhaustion on Windows load gens** (ephemeral port). | Apparent "connection refused" with the app being fine. |

---

## Severity rubric

Use this rubric when classifying observations and defects. Severity is set by impact, not by ease of fix.

| Severity | Definition | Examples | Response posture |
|---|---|---|---|
| **CRITICAL** | Production at imminent risk. Release must be blocked. | App returns 5xx > 5% at planned production peak. Application crashes / OOMs under sustained planned load. Data corruption observed (wrong order amounts, duplicate transactions). Cascading failure: one downstream takes down the whole system. | Same-day call with client architecture + dev leads. Halt release until resolved. |
| **HIGH** | Will violate SLO. User-visible impact. Needs fix before release. | P95 of business-critical transaction > 2× target under planned load. Error rate > 1% on payment / login flows. Throughput plateau below planned peak. GC pauses or thread starvation visible in graphs. | Findings + tuning recommendations within 24 h. Block release pending fix or accepted mitigation. |
| **MEDIUM** | Degraded but functional. Workaround possible. Fix in next release acceptable. | P95 within target; P99 missed. Slow but successful responses on non-critical paths. Memory growth that won't OOM within a 4-hour window. Single-instance hot spot; LB rebalance helps. | Documented in report with proposed remediation. Conditional release sign-off acceptable. |
| **LOW** | Observable but not impactful. Nice to fix. | Static asset cacheability suboptimal. Verbose log lines on hot path adding 5 ms. Misconfigured security/perf headers. Hygienic issues. | Note in report appendix. Backlog for future sprints. |

**Anti-patterns to refuse:**

- "Can we downgrade this HIGH to MEDIUM because the fix is hard?" — **No.** Severity is impact, not effort.
- "It's intermittent so let's mark it LOW." — **No.** Intermittent under load testing is HIGH or CRITICAL until proven otherwise.
- "We can't reproduce it." — **Not a closure reason.** Add monitoring conditions and retest.
- "It only happens at 1.5× peak, which isn't in scope." — **Verify.** Many NFRs include behavior at 1.5× and 2× peak.

---

## Closing: companion knowledge bases

This book covers **prepare and monitor**. The post-test **diagnose** phase deserves its own companion knowledge book, organized by issue cards:

- **LoadRunner-specific issues** — mdrv crashes, license exhaustion, `web_reg_save_param` misses, parameterization rollover, runtime settings drift, snapshot mismatch.
- **JVM / GC issues** — CMS full GC, G1 mixed GC pile-up, metaspace OOM, thread leaks, finalizer-queue stalls.
- **OS / kernel issues** — TIME_WAIT exhaustion, file-descriptor caps, NUMA imbalance, context-switch storms.
- **Network issues** — TCP retransmits, DNS resolution latency, MTU/MSS, ephemeral port exhaustion.
- **Load-balancer issues** — sticky-session breakage, health-check thrash, SSL termination CPU, idle keep-alive close.
- **Database issues** — connection pool exhaustion, slow queries under load, lock waits, deadlock cascades.
- **Caching issues** — Redis eviction storms, cache stampedes.
- **Container / k8s issues** — CPU throttling, memory-limit OOMKilled, readiness-probe failure cascades.
- **Application server issues** — Tomcat thread pool, IIS app-pool recycle.

Each diagnosis card follows the same shape: **symptoms → likely root causes (ranked) → confirmation steps → immediate fix → short-term fix → long-term fix → what to ask the client → grey areas you might miss.**

When you build the diagnosis companion, seed it with the issues you have personally seen in the field. Other people's cards are useful; your own are gold.

---

**Document conventions:**

- Every checklist item has a **WHY**; if you can't defend the WHY to a client, drop the item.
- Every grey-area note is a field-tested pain point. Trust them more than theory.
- Severity is impact, never effort.
- "We'll get back to you" is a risk log entry, not a meeting outcome.

**Maintain this book like the lifecycle it describes:** add a grey-area row every time you get burned. Add an NFR question every time a meeting surfaced a gap. Add a critical-flow lens every time you discover a new way to rank importance. In two years this will be the most valuable artifact you own.
