# Seedance 2.5 in Python · Resume a video task after a timeout

This Python 3.8+ client for Seedance 2.5 and 2.5 Flash attempts one video submission per client instance. A lost submit response stops the default workflow. Once you verify the original task ID, resume polling it with **zero new POST requests**.

**HopBase currently lists Seedance 2.0/2.5, NOT 2.6 or Veo.** This client targets the Seedance 2.5 model IDs that are actually live in the public catalog today (`dreamina-*` Overseas and `doubao-*` China). Always verify reachability with `GET /v1/models` on your own API key.

- **Live overview & AI-readable summary:** [Live tool page](https://detongz.github.io/seedance-2-5-safe-polling/) · [llms.txt](llms.txt) · [Single-file client `seedance_safe_poll.py`](seedance_safe_poll.py)
- **Searchable scope:** Seedance 2.5 API Python client · Seedance 2.5 Flash timeout retry protection · Kling 4.5 / HTTP `202` task envelope status polling parser · async video API safe polling · anti double-billing guard · `usage.cost_usd` USD reconciliation.

> **Video Walkthrough (EP1):** Watch [Kling 4.5 vs Seedance 2.5: Why a $1.10 AI Video Can Cost $2.20](https://youtu.be/dSJHotzgc0s) on YouTube.
> Covers GET vs POST timeout handling, free `GET /v1/video/tasks` inspection, and root `usage.cost_usd` verification.

## GET poll timeouts vs POST submit timeouts (and shared-account ownership)

- Accepted video tasks **cannot be cancelled**. If a `POST /v1/video/generate` reaches the server and is accepted, a task starts and reserves balance even if your client times out before reading the response.
- **GET poll timeout (you already have `task_id`):** safe to resume polling `GET /v1/video/tasks/{task_id}` at **$0** (0 POSTs, no concurrency slot used).
- **POST timed out before you got an ID.** Stop the submitting process. Use `python3 seedance_safe_poll.py --list-recent` to inspect recent [API tasks](https://hop-base.com/en/docs/media/seedance#task-list). Compare IDs with your request logs and the console. Only resume a task you can match to your request. If two submissions both succeed, each may incur a charge.
- **Shared account example.** Your request times out before reaching the server. A teammate submits the same model. The single new task belongs to them. A matching model and timestamp cannot establish ownership. Leave the cost unresolved until you verify the ID.
- **Billing & terminal states:** For [Kling](https://hop-base.com/en/docs/media/kling) and [Seedance](https://hop-base.com/en/docs/media/seedance), count each task's final `usage.cost_usd` once — it already includes the rate multiplier (do not multiply again). Failed jobs can show `$0` when unbilled, and pending/in-progress jobs omit `usage.cost_usd` until settlement; track settled, failed, and pending tasks separately.

### Reproduce the shared account case offline

From the repository root, run this mock test with no API key or network access.

```bash
python3 -m unittest discover \
  -s tests -v \
  -k shared_account_single_match
```

It checks a timeout, HTTP 429, HTTP 503 and a 2xx response with no ID. In each case the default client makes one simulated submission, never polls the other task and writes no task ID.

### How recovery works

1. **Single-POST guard + persistent pre-POST pending marker (fail-closed):**
   - `VideoClient.submit_once()` raises `SingleSubmitGuardError` on a second POST call in-process and never auto-retries `POST` on `400/401/402/403/404`, `429`, `5xx`, socket timeouts, or connection resets.
   - Before sending `POST /v1/video/generate`, the client acquires an exclusive non-blocking advisory lock on `<state_file>.lock` (preventing concurrent processes from racing on the same state file) and atomically writes a `pending_submit` record to `--state-file` while **preserving existing task data** and storing **no API keys, prompts, or URLs**.
   - If the state file is locked, unreadable, corrupt, empty-path, unwritable, or already contains `pending_submit`, the client fails closed (exit code `3`, **0 POSTs**). A restarted process using the same `--state-file` after a lost submit response cannot send another paid POST until you verify and explicitly clear the marker.
   - **State-file scope limit:** This guard protects one local `--state-file` path on one host/filesystem. It does not coordinate across different `--state-file` paths, multiple hosts, or other teammates sharing the same API key, and it does not relax the single-writer assumption.
2. **Changed default for lost IDs & explicit recovery path:**
   - The CLI stops with exit code `1` and the library raises `RecoveryError`, leaving `pending_submit` recorded in `--state-file`. Neither polls a guessed task.
   - Verify first with `--list-recent` (`$0 GET`) and console/request logs. If you confirm the created task ID, poll it with `--resume-task-id <VERIFIED_ID>` (**0 POSTs**). Once you have verified the pending submission in console/logs (whether created or not), run standalone `--clear-pending-submit --state-file <PATH>` (**0 HTTP calls**, preserves prior task data) before starting a new paid submission with that state file.
   - **Only for an isolated account** where your process is the sole submitter, you can opt into `--single-writer-recovery` on the original submission. Never repeat a submission just to add this flag. The client compares the task list before and after a transport error, 429 or 5xx. It can infer one new ID from a matching model and recent timestamp (`recovered_without_resubmit: true`). This is a heuristic.
   - No match, multiple matches, missing metadata or an unavailable baseline stop automatic selection. A 2xx response without an ID always requires manual confirmation.
3. **Read-only & explicit resume modes (guaranteed 0 POSTs):** `--dry-run`, `--check-models`, `--list-recent`, `--clear-pending-submit`, and `--resume-task-id` (`resume_task_id` in Python) never submit a `POST` (`post_calls == 0`). When resuming, if the API response omits `model`, the output keeps `"model": "unknown"` rather than guessing a default.
4. **Bounded polling:** `GET` retries happen only on `429` (respecting `Retry-After`) and `5xx`/transient network errors, capped by `--max-wait`, `--poll-interval`, and `--max-poll-errors`. `401/402/403/404` stop immediately. If the local deadline expires, you get the exact `--resume-task-id` command instead of a resubmission.
5. **Pre-flight parameter guard (0 HTTP calls on invalid input):** silently ignored OpenAI-style fields, `duration=-1` (30-second balance pre-authorization), wrong types, and Flash `1080p`/`4k` are rejected locally before any request leaves your machine.
6. **Reads the right money field & flags missing settlement:** final USD deducted is read from **root-level `usage.cost_usd`** (already includes your key-group multiplier — do not multiply again). If final `usage.cost_usd` is absent, output reports `"cost_usd": null` and `"cost_status": "pending_verification"` (never treated as `$0`). `usage.cost` is CNY (`currency` is always `"CNY"`, fixed conversion `1 USD = 6.8 CNY`), and `task.usage.completion_tokens` is a token count, not dollars.

## Quickstart

### Step 1 — Pre-payment check & API key with a Seedance group

**Before You Pay — 4-Step Verification Path:**
1. Use the registration link below and follow the email verification steps. If you already have an account, use the clean link without a referral code.
2. Open the console **Recharge** page before paying to verify live credited amount, payment-method fee, and minimum top-up threshold (a past Dec 23, 2026 preview showed $10 minimum top-up / ~$10.67 w/ card fee; live rates and fees vary; no free trial credit is promised).
3. Create an API key under **API Keys**, attach the matching Seedance group, and run `$0 GET /v1/models` (`--check-models`).
4. After your first real run, verify your settled `usage.cost_usd` inside your account (final USD, multiplier already included) and Console → Usage CSV.

- **Sign up / register to get an API key:** <https://api.hop-base.com/login?tab=register&inv=d8cb8ays&utm_source=github&utm_medium=readme&utm_campaign=seedance25_safe_poll>  
  On Create account, enter your email and the six-digit verification code. Review the terms and check the box if you agree, then select Next.<br>
  (Disclosure: I may earn a commission on eligible purchases through this partner link, at no extra cost to you — your pricing does not change; the author is an independent partner, not a HopBase employee, and no commission is earned merely from signup.)
- **Backup registration link (if UTM params are stripped, keeps `tab=register&inv=d8cb8ays`):** <https://api.hop-base.com/login?tab=register&inv=d8cb8ays>
- **Clean link without referral code (same console, same prices):** <https://api.hop-base.com/login> · **Official pricing:** <https://hop-base.com/pricing>

Attach the group that matches your model IDs (one key can include multiple groups):

| Model family | Key group to attach in console | Model ID prefix | Mismatch result |
| --- | --- | --- | --- |
| Seedance 2.5 / 2.5 Flash Overseas | `Seedance overseas` | `dreamina-` | `doubao-*` on overseas-only key returns **404** |
| Seedance 2.5 / 2.5 Flash China (Doubao) | `Seedance China (Doubao)` | `doubao-` (ends `-a`) | `dreamina-*` on China-only key returns **404** |

On overseas 2.5 standard, `1080p` and `4k` also depend on your group's supported tiers; where unavailable, the API returns **400** instead of downgrading. Seedance 2.5 Flash is `480p` / `720p` only.

Note on costs: `GET /api/v1/models/pricing`, `GET /v1/models`, `GET /v1/usage`, and task polling `GET` are **$0** and do not require a positive balance (`GET /v1/models` also consumes no concurrency slot). Generating videos requires prepaid USD balance (minimum top-up **$10**, with any payment-method fee shown separately on the top-up page before you pay). No free trial credit or free generation key is promised here.

### Step 2 — Preview offline (no key, 0 HTTP calls)

```bash
python3 seedance_safe_poll.py \
  --dry-run \
  --model dreamina-seedance-2-5-flash-261115 \
  --duration 5 --resolution 720p --ratio 16:9 \
  --prompt "A paper boat drifting down a calm stream"
```

### Step 3 — Run the $0 model check on your key

```bash
export HOPBASE_API_KEY="YOUR_API_KEY"
python3 seedance_safe_poll.py --check-models --model dreamina-seedance-2-5-flash-261115
```

This calls **$0 `GET /v1/models` only** (`post_calls: 0`) and prints `target_present: true/false`. Equivalent curl:

```bash
HB="https://api.hop-base.com"
curl -sS "$HB/v1/models" -H "Authorization: Bearer $HOPBASE_API_KEY"
```

### Step 4 — Submit once and poll safely

```bash
export HOPBASE_API_KEY="YOUR_API_KEY"
python3 seedance_safe_poll.py \
  --model dreamina-seedance-2-5-flash-261115 \
  --duration 5 --resolution 720p --ratio 16:9 \
  --job-id batch-001 \
  --prompt "A slow tracking shot of a paper boat on water, natural light"
```

What happens:
- Validates parameters locally (0 HTTP calls on bad input).
- Fetches public list prices and verifies that your key lists the model in `GET /v1/models`. Only `--single-writer-recovery` takes a task list snapshot before submission.
- Sends **one** `POST /v1/video/generate` after locking `<state_file>.lock` and durably writing `pending_submit` to `--state-file` (preserving any prior task data; no keys, prompts, or URLs stored). When the API returns the ID, the CLI saves `task_id` (clearing `pending_submit`), prints the resume command to stderr and polls every `--poll-interval` seconds (default `5`). Definitive submit rejections (`400/401/402/403/404/405/413/422`) restore the prior state; ambiguous outcomes keep `pending_submit` on disk so restarting on the same `--state-file` exits `3` with 0 POSTs.
- Prints a JSON object to stdout on completion, including `task_id`, `model` (`"unknown"` on resume if omitted by the API), `completion_tokens`, `cost_usd` (from root `usage.cost_usd`), `cost_status` (`"settled"` or `"pending_verification"`), `outputs`, `post_calls_in_process`, and `recovered_without_resubmit`. Progress logs go to stderr so stdout pipes cleanly into `jq` or Python. Exit code `0` = completed, `2` = task `failed` (check `cost_status` / `cost_usd`; never resubmitted) or pre-flight input error, `1` = stopped on API/transport/recovery error (never auto-resubmitted), `3` = blocked by single-POST / state-file guard (0 POSTs).

### Step 5 — Resume or recover after Ctrl+C, client timeout, or terminal close (0 POSTs)

If a submission loses its ID, `seedance_last_task.json` keeps any older `task_id` intact alongside a `pending_submit` record that blocks accidental repeat POSTs on restart for that local state file. Verify the ID against the console and your logs before resuming or clearing. Use a separate `--state-file` path for each independent job.

```bash
# 1. Inspect recent API tasks ($0 GET, 0 POSTs):
python3 seedance_safe_poll.py --list-recent

# 2. After confirming the original task ID in logs/console, resume polling (0 POSTs):
python3 seedance_safe_poll.py --resume-task-id vt_YOUR_TASK_ID --poll-interval 5

# 3. Only after confirming in console/logs whether the pending submit created a task,
#    clear the pending guard on that local state file (standalone, 0 HTTP calls, keeps prior task_id):
python3 seedance_safe_poll.py --clear-pending-submit --state-file seedance_last_task.json
```

`--resume-task-id` never submits a `POST` and never silently clears `pending_submit`. It polls `GET /v1/video/tasks/{task_id}` until `completed` or `failed`, reports `"model": "unknown"` if the response omits `model`, and marks missing final `usage.cost_usd` as `pending_verification`. Download completed videos promptly: signed `outputs` URLs expire **24 hours after completion** and are not extended by re-polling (expired links return `410`).

### CLI flags at a glance

| Flag | Default | Purpose |
| --- | --- | --- |
| `--model` | `dreamina-seedance-2-5-260628` | Exact model ID (must appear in `GET /v1/models`) |
| `--prompt` | `""` | Text prompt (wrapped into `content: [{"type": "text", "text": ...}]`) |
| `--duration` | `5` | Integer `4..30` seconds for 2.5 (explicit `int`, never string) |
| `--resolution` | `720p` | `480p`, `720p`, plus `1080p`/`4k` on standard 2.5 where group allows (lowercase `4k`) |
| `--ratio` | `16:9` | `16:9`, `4:3`, `1:1`, `3:4`, `9:16`, `21:9`, `adaptive` |
| `--generate-audio` | off (`false` sent explicitly) | Pass flag to send `generate_audio: true` (2.5 API default is `true` if omitted) |
| `--allow-auto-duration` | off | Explicitly allow `duration: -1` (30s balance reservation on 2.5) |
| `--resume-task-id` | none | Poll existing task ID with **0 POSTs** |
| `--list-recent` | off | Show recent task IDs, models (`"unknown"` if absent), creation times (Unix seconds if known), statuses, `cost_usd`, and `cost_status` (`pending_verification` when absent). 0 POSTs. |
| `--clear-pending-submit` | off | Standalone action (0 HTTP calls, no key needed): clears `pending_submit` in `--state-file` after manual console/log verification while preserving prior task data. Refused if combined with submission flags. |
| `--state-file` | `seedance_last_task.json` | Local state file path (single-host/path scope): locks `<state_file>.lock` and persists `pending_submit` before POST (no keys, prompts, or URLs stored). |
| `--single-writer-recovery` | off | Allow inference only on the original submission from an exclusive account. Keep off for shared accounts. |
| `--dry-run` | off | Validate payload and print price estimate offline (0 HTTP calls, no key needed) |
| `--check-models` | off | Call **$0 `GET /v1/models`** and exit (0 POSTs) |
| `--group-mult` / `HOPBASE_GROUP_MULT` | model standard rate | Group multiplier used for pre-submit estimate display only |
| `--max-wait` | `1800` | Max seconds to poll before stopping with a resume hint (never resubmits) |
| `--poll-interval` | `5` | Seconds between `GET /v1/video/tasks/{task_id}` calls |
| `--extra-json` | none | JSON object for extra allowlisted fields (e.g. `omni_reference_task_type`); bad/ignored keys rejected |

## Seedance parameter traps: silent ignores vs HTTP 400

Unlike Kling (which rejects unknown top-level fields with `400`), Seedance **silently ignores** several OpenAI-style fields and runs the task with defaults — so you get HTTP `200` and pay for the wrong output.

| What you send by habit | What Seedance 2.5 actually does | What to send instead |
| --- | --- | --- |
| `"size": "1280x720"`, `"seconds": 5`, `"aspect_ratio": "16:9"`, or `"n": 2` | **Silently ignored without an error.** Task runs at default `resolution` (`720p`) and default 2.5 `duration` (`-1`, model-chosen) | `"resolution": "720p"`, `"duration": 5` (integer), `"ratio": "16:9"`; loop separate calls for multiple clips |
| `"duration": -1` (also the **2.5 default** when `duration` is omitted) | Lets model choose duration (4–30s range) and **reserves balance for 30 seconds at submit** on 2.5 (15s on 2.0) | Explicit integer `"duration": 5` (or `4..30`) so balance reservation matches intent |
| Omitting `duration` on 2.0 vs 2.5 | 2.0 default is `5`, **2.5 default is `-1`** (auto, 30s reservation) | Always set `duration` explicitly on both |
| Omitting `generate_audio` on 2.5 | Defaults to **`true`** (`watermark` defaults `false`, `return_last_frame` `true`) | Explicit `"generate_audio": false` when you do not want audio |
| Top-level `"prompt": "..."` only | Submit-time **400 `missing content`** (unbilled) | `"content": [{"type": "text", "text": "..."}]` |
| `"image_url": "IMAGE_URL"` (bare string) or `"type": "image"` | **400** (`image_url must be an object` / type error) | `{"type": "image_url", "image_url": {"url": "PUBLIC_HTTPS_IMAGE_URL"}, "role": "first_frame"}` |
| String numbers/booleans (`"duration": "5"`, `"generate_audio": "true"`), or `frames`, `seed`, `camera_fixed`, `draft`, `service_tier` | **400 at submit** (unbilled) | Real JSON numbers/booleans at top level; omit unsupported fields |
| Nesting options under `"parameters": {...}` | **400 at submit** (params must be top-level; body limit 64 MB) | Flat top-level JSON |
| `1080p` or `4k` on **Flash**, or unsupported group tier on Overseas 2.5 | **400 at submit** (unbilled; **no silent downgrade** to 720p) | Use `480p`/`720p` on Flash, or attach a group that supports the tier (check `GET /v1/models`) |

Balance check formula at submit (all video tasks):

`available balance − estimated cost of in-progress tasks − estimated cost of this task`

If that is negative, submit returns **402 `insufficient_balance`** without creating a task and without billing. Reservations are released when tasks finish. Client timeouts on `POST` are different: you may never learn `task_id` even though the server already started billing the task.

## Response envelope & two `usage` objects (Seedance vs Kling-style `202`)

Generic video scripts break when they mix Seedance's `200` wrapper with Kling-style `202` flat JSON. This client handles task ID and status extraction for both envelopes and always reads actual USD from root `usage.cost_usd`.

| Field | Seedance 2.5 submit / poll | Kling-style `202` envelope (top-level `id`) |
| --- | --- | --- |
| Submit success HTTP | `200` | `202` |
| Submit task ID path | `task.id` (`vt…`) | top-level `id` (`kt…`) |
| Poll URL | `GET /v1/video/tasks/{task_id}` (HTTP `200` on both success and failure) | `GET /v1/video/tasks/{task_id}` |
| Status field | `task.status`: `pending` / `processing` / `completed` / `failed` | top-level `status`: `queued` / `processing` / `completed` / `failed` |
| Terminal states | `completed`, `failed` (treat everything else as still running) | `completed`, `failed` |
| Output URLs | `task.outputs` (array of URL strings, read when `completed`) | top-level `outputs` (array of URL strings) |
| Billable tokens | `task.usage.completion_tokens` (**tokens, not USD**) | `usage.billed_seconds` on per-second models |
| Actual USD deducted | **root-level `usage.cost_usd`** (max 8 decimals; `0` on unbilled failure) | **root-level `usage.cost_usd`** |
| CNY reference amount | root `usage.cost` (`currency` is always `"CNY"`) — never add to `cost_usd` | same |
| Error detail | `task.error.message` (English text; Seedance error object has **no `code`**) | `error.code` + `error.message` on failed tasks |

Visibility detail: on single-task polling `GET /v1/video/tasks/{task_id}`, root `usage` money fields are returned **only to the API key that created the task** (and appear once the task reaches a terminal state). On the account-level task list `GET /v1/video/tasks`, finished tasks carry `cost_usd` inside each item's `usage`. If your client times out after 20–40 seconds while official reference generation time at 480p/720p is **2–5 minutes**, keep polling — do not resubmit.

## Verified live list prices (snapshot 2026-12-25)

Source: `curl https://api.hop-base.com/api/v1/models/pricing` fetched **2026-12-25T06:08:11Z** (HTTP 200; official header `Cache-Control: public, max-age=300`). All values below are **USD list prices per 1,000,000 video tokens** (`price_unit: "token"`, **before group multiplier**). Verify anytime on the [public pricing JSON](https://api.hop-base.com/api/v1/models/pricing), [pricing page](https://hop-base.com/pricing), or [signed-in model plaza](https://api.hop-base.com/models).

Standard group multipliers come from HopBase's official public announcement `media-and-models-update-20261204` (effective Dec 4, 2026, also present in `GET https://api.hop-base.com/api/v1/settings/public` `announcement_history_json` today): Overseas 2.5 `0.75×`, Overseas 2.5 Flash `0.74×`, China 2.5 `0.67×`, China 2.5 Flash `0.65×`. Custom account discounts apply individually — **actual charge = list price × your key's group multiplier**, settled in `usage.cost_usd`.

### Per-1M-token rates (`no_ref` = no reference media, `with_ref` = with reference media)

| Model ID | Group | Resolution | List `no_ref` ($/1M) | List `with_ref` ($/1M) | Standard mult | Eff. `no_ref` after std mult ($/1M) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `dreamina-seedance-2-5-260628` | Overseas | 480p / 720p (same rate) | 10.7 | 6.4 | 0.75 | 8.025 |
| `dreamina-seedance-2-5-260628` | Overseas | 1080p | 11.7 | 7 | 0.75 | 8.775 |
| `dreamina-seedance-2-5-260628` | Overseas | 4k | 4.7 | 2.9 | 0.75 | 3.525 |
| `dreamina-seedance-2-5-flash-261115` | Overseas | 480p / 720p (only these) | 7 | 4.3 | 0.74 | 5.18 |
| `doubao-seedance-2-5-260628-a` | China | 480p / 720p | 10.294 | 6.176 | 0.67 | 6.89698 |
| `doubao-seedance-2-5-260628-a` | China | 1080p | 11.324 | 6.765 | 0.67 | 7.58708 |
| `doubao-seedance-2-5-260628-a` | China | 4k | 4.559 | 2.794 | 0.67 | 3.05453 |
| `doubao-seedance-2-5-flash-261115-a` | China | 480p / 720p (only these) | 6.765 | 4.118 | 0.65 | 4.39725 |

Flash has no `1080p_*` or `4k_*` keys in `video_tokens` at all — trust the `video_tokens` keys over marketing copy. Request `resolution` uses lowercase `"4k"` (matching official `seedance-25-flash-4k-20261119` announcement and API error messages such as `got 4k`); the client normalizes input with `.lower()`.

### Per-clip estimates (explicit token assumption, not a receipt)

Seedance bills by **actual** `task.usage.completion_tokens`, known only after completion. Estimates below assume **16:9 reference pixel dimensions, 24 fps, 0s input video, no reference media (`no_ref`)**, using `(duration × width × height × 24) ÷ 1024` (integer floor on tokens), which reproduces official 5s list examples (`$1.156` at 720p, `$0.76` Flash 720p, `$2.843` at 1080p, `$4.568` at 4K). Reference pixel bases: `480p = 854×480`, `720p = 1280×720`, `1080p = 1920×1080`, `4k = 3840×2160`. BytePlus's official formula is `(input video seconds + output video seconds) × W × H × fps ÷ 1024`; input reference videos add billable seconds and trigger minimum-token rules, which is why `_with_ref` has a lower unit rate but often a **higher total**.

**4K trap:** 4K's per-token rate (`$4.70/1M` Overseas `no_ref`) looks 56% cheaper than 720p (`$10.70/1M`), but 4K has 9× the pixels of 720p (4× that of 1080p), so a 5s 4K clip costs **$4.5684 list vs $1.1556 at 720p (~3.95×)**.

| Model (Overseas unless noted) | Resolution | Duration | Est. tokens | Est. list USD (1×) | Est. USD after standard group mult |
| --- | --- | ---: | ---: | ---: | ---: |
| 2.5 (`dreamina-seedance-2-5-260628`) | 720p | 5s | 108,000 | $1.1556 | $0.8667 (0.75×) |
| 2.5 (`dreamina-seedance-2-5-260628`) | 720p | 15s | 324,000 | $3.4668 | $2.6001 (0.75×) |
| 2.5 Flash (`dreamina-seedance-2-5-flash-261115`) | 720p | 5s | 108,000 | $0.756 | $0.55944 (0.74×) |
| 2.5 Flash (`dreamina-seedance-2-5-flash-261115`) | 720p | 15s | 324,000 | $2.268 | $1.67832 (0.74×) |
| 2.5 (`dreamina-seedance-2-5-260628`) | 1080p | 5s | 243,000 | $2.8431 | $2.132325 (0.75×) |
| 2.5 (`dreamina-seedance-2-5-260628`) | 1080p | 15s | 729,000 | $8.5293 | $6.396975 (0.75×) |
| 2.5 (`dreamina-seedance-2-5-260628`) | 4k | 5s | 972,000 | $4.5684 | $3.4263 (0.75×) |
| 2.5 (`dreamina-seedance-2-5-260628`) | 4k | 15s | 2,916,000 | $13.7052 | $10.2789 (0.75×) |
| China 2.5 (`doubao-seedance-2-5-260628-a`) | 720p | 5s | 108,000 | $1.111752 | $0.74487384 (0.67×) |
| China 2.5 Flash (`doubao-seedance-2-5-flash-261115-a`) | 720p | 5s | 108,000 | $0.73062 | $0.474903 (0.65×) |

After each run, reconcile with `usage.cost_usd` from the completed task (and your console Usage page). `GET /v1/usage` balance deltas mix in other concurrent jobs and are only a rough cross-check.

## Using as a Python library

```python
import os
from seedance_safe_poll import VideoClient, run_job
from seedance_safe_poll import build_arg_parser

args = build_arg_parser().parse_args([
    "--model", "dreamina-seedance-2-5-flash-261115",
    "--prompt", "A paper boat on calm water",
    "--duration", "5",
    "--resolution", "720p",
])
client = VideoClient(os.environ["HOPBASE_API_KEY"])

# Fresh submit: at most one POST, never blind-retried.
result, exit_code = run_job(args, client)
print(result["task_id"], result["cost_usd"], result["post_calls_in_process"])

# Later / in a new process: resume polling an existing task_id with 0 POSTs.
resume_args = build_arg_parser().parse_args(["--resume-task-id", result["task_id"]])
resumed, code = run_job(resume_args, VideoClient(os.environ["HOPBASE_API_KEY"]))
```

## Tests (100% offline mock HTTP)

No network, no API key, no third-party packages required:

```bash
python3 -m py_compile seedance_safe_poll.py
python3 -m unittest discover -s tests
```

The offline suite checks task envelopes, balance errors, polling backoff, billing fields, missing IDs, blank resume IDs, shared accounts and opt-in single-writer recovery. All HTTP calls in these tests use mocks.

## Official references

- [Seedance integration guide](https://hop-base.com/en/docs/media/seedance)
- [Submit video task reference](https://hop-base.com/en/docs/api-reference/video-generate)
- [Get video task reference](https://hop-base.com/en/docs/api-reference/video-task)
- [List video tasks reference](https://hop-base.com/en/docs/api-reference/video-tasks-list)
- [Errors and retry rules](https://hop-base.com/en/docs/reference/errors)
- [Concurrency, timeouts, and billing](https://hop-base.com/en/docs/reference/limits)
- [Account and catalog API (`cost_usd` vs `cost`, list prices)](https://hop-base.com/en/docs/reference/account-api)
- [BytePlus ModelArk official token formula reference](https://docs.byteplus.com/en/docs/modelark/model-pricing)

## License

MIT — see `LICENSE`.
