#!/usr/bin/env python3
"""Seedance 2.5 / 2.5 Flash safe polling client (Python stdlib only, Python 3.8+).

Rules enforced by design:
- Never blind-resubmit POST /v1/video/generate (single POST guard per client + persistent
  pending-submit lock per local --state-file path).
- Before POST, persists a pending-verification marker to --state-file (preserving existing
  task data and storing no API keys, prompts, or URLs) under an exclusive non-blocking
  advisory lock on <state_file>.lock. Fails closed if the state file is locked, unreadable,
  corrupt, or still has an unverified pending submission.
- Scope limit: state-file locking protects one local --state-file path on one host/filesystem;
  it does not coordinate across different state files, hosts, or other account users.
- Ambiguous submit outcomes (timeout / connection drop / 429 / 5xx / 2xx without ID) leave
  pending_submit recorded and never trigger a new POST.
- A lost response does not authorize using someone else's task. List matching is opt-in only.
- --dry-run, --check-models, --list-recent, --clear-pending-submit, and --resume-task-id
  never submit a POST (0 POSTs).
- Actual USD charge is read from root-level usage.cost_usd (usage.cost is CNY, not USD);
  missing final usage.cost_usd is reported as pending_verification (never treated as $0).
"""

import argparse
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from decimal import Decimal

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

API_HOST = "https://api.hop-base.com"
VIDEO_GENERATE_PATH = "/v1/video/generate"
VIDEO_TASKS_PATH = "/v1/video/tasks"
MODELS_PATH = "/v1/models"
USAGE_PATH = "/v1/usage"
PRICING_PATH = "/api/v1/models/pricing"

TERMINAL_STATUSES = ("completed", "failed")
RETRYABLE_POLL_STATUS = (429, 500, 502, 503, 504)
NON_RETRYABLE_SUBMIT_STATUS = (400, 401, 402, 403, 404, 405, 413, 422)
RATIOS = ("16:9", "4:3", "1:1", "3:4", "9:16", "21:9", "adaptive")
PIXELS = {"480p": (854, 480), "720p": (1280, 720), "1080p": (1920, 1080), "4k": (3840, 2160)}
SILENT_IGNORED_KEYS = ("size", "seconds", "n", "aspect_ratio")
BAD_400_KEYS = ("frames", "seed", "camera_fixed", "draft", "draft_task", "service_tier", "parameters")
ALLOWED_EXTRA_KEYS = ("omni_reference_task_type",)

# USD per 1M video tokens (list price before group multiplier), snapshot 2026-12-25.
# Live runs fetch public pricing first and fall back to these values if unreachable.
REFERENCE_VIDEO_TOKENS = {
    "dreamina-seedance-2-5-260628": {
        "480p_no_ref": 10.7, "480p_with_ref": 6.4,
        "720p_no_ref": 10.7, "720p_with_ref": 6.4,
        "1080p_no_ref": 11.7, "1080p_with_ref": 7,
        "4k_no_ref": 4.7, "4k_with_ref": 2.9,
    },
    "dreamina-seedance-2-5-flash-261115": {
        "480p_no_ref": 7, "480p_with_ref": 4.3,
        "720p_no_ref": 7, "720p_with_ref": 4.3,
    },
    "doubao-seedance-2-5-260628-a": {
        "480p_no_ref": 10.294, "480p_with_ref": 6.176,
        "720p_no_ref": 10.294, "720p_with_ref": 6.176,
        "1080p_no_ref": 11.324, "1080p_with_ref": 6.765,
        "4k_no_ref": 4.559, "4k_with_ref": 2.794,
    },
    "doubao-seedance-2-5-flash-261115-a": {
        "480p_no_ref": 6.765, "480p_with_ref": 4.118,
        "720p_no_ref": 6.765, "720p_with_ref": 4.118,
    },
}
STANDARD_GROUP_MULT = {
    "dreamina-seedance-2-5-260628": "0.75",
    "dreamina-seedance-2-5-flash-261115": "0.74",
    "doubao-seedance-2-5-260628-a": "0.67",
    "doubao-seedance-2-5-flash-261115-a": "0.65",
}
REFERENCE_PRICING_JSON = {
    "data": [{
        "platform": "seedance",
        "models": [
            {"id": mid, "price_unit": "token", "video_tokens": vt}
            for mid, vt in REFERENCE_VIDEO_TOKENS.items()
        ],
    }]
}

SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{4,}|Bearer\s+\S+)")


class ApiError(Exception):
    def __init__(self, status, code, message, retry_after=None):
        self.status = int(status)
        self.code = code or ""
        self.message = message or ""
        self.retry_after = retry_after
        super().__init__("HTTP {} {} {}".format(status, self.code, self.message).strip())


class TransportError(Exception):
    pass


class RecoveryError(Exception):
    pass


class SingleSubmitGuardError(RuntimeError):
    pass


class StateFileError(SingleSubmitGuardError):
    pass


class StateLockError(SingleSubmitGuardError):
    pass


class PendingSubmitError(SingleSubmitGuardError):
    pass


def redact(text, api_key=None):
    s = str(text)
    if api_key:
        s = s.replace(api_key, "[REDACTED]")
    return SECRET_RE.sub("[REDACTED]", s)


def _tls_context():
    cafile = os.environ.get("SSL_CERT_FILE")
    if not cafile:
        default_ca = ssl.get_default_verify_paths().cafile
        if (not default_ca or not os.path.exists(default_ca)) and os.path.exists("/etc/ssl/cert.pem"):
            cafile = "/etc/ssl/cert.pem"
    return ssl.create_default_context(cafile=cafile)


TLS_CTX = None


def _default_opener(req, timeout=30.0):
    global TLS_CTX
    if TLS_CTX is None:
        TLS_CTX = _tls_context()
    return urllib.request.urlopen(req, timeout=timeout, context=TLS_CTX)


def dec(value):
    return Decimal(str(value))


def dec_str(value):
    return format(value, "f") if value is not None else None


def unwrap_task(obj):
    if isinstance(obj, dict) and isinstance(obj.get("task"), dict):
        return obj["task"]
    return obj if isinstance(obj, dict) else {}


def extract_task_id(obj):
    node = unwrap_task(obj)
    tid = node.get("id")
    if not tid and isinstance(obj, dict):
        tid = obj.get("task_id")
    return tid if isinstance(tid, str) and tid.strip() == tid and tid else None


def extract_status(obj):
    return unwrap_task(obj).get("status")


def extract_outputs(obj):
    outs = unwrap_task(obj).get("outputs")
    return outs if isinstance(outs, list) else []


def extract_tokens_and_cost_usd(obj):
    """Return (completion_tokens, cost_usd Decimal|None). cost_usd comes from root usage."""
    node = unwrap_task(obj)
    u_node = node.get("usage") if isinstance(node.get("usage"), dict) else {}
    u_root = obj.get("usage") if isinstance(obj, dict) and isinstance(obj.get("usage"), dict) else {}
    tokens = u_node.get("completion_tokens", u_root.get("completion_tokens"))
    cost_usd = u_root.get("cost_usd")
    if cost_usd is None and not (isinstance(obj, dict) and isinstance(obj.get("task"), dict)):
        cost_usd = u_node.get("cost_usd")
    return (int(tokens) if tokens is not None else None,
            dec(cost_usd) if cost_usd is not None else None)


def created_ts(obj):
    node = unwrap_task(obj)
    raw = node.get("created_at")
    if raw:
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    c = node.get("created")
    if isinstance(c, (int, float)) and not isinstance(c, bool):
        return float(c)
    return None


def estimate_tokens(duration_s, resolution, input_video_s=0):
    w, h = PIXELS[resolution]
    return int((input_video_s + duration_s) * w * h * 24) // 1024


def find_model_pricing(pricing_json, model_id):
    for platform in pricing_json.get("data", []):
        for m in platform.get("models", []):
            if m.get("id") == model_id:
                return m
    raise ValueError("Model ID not found in public pricing catalog: " + model_id)


def allowed_resolutions(model_info):
    vt = model_info.get("video_tokens") or {}
    keys = set()
    for k in vt:
        if k.endswith("_no_ref"):
            keys.add(k[:-7])
        elif k.endswith("_with_ref"):
            keys.add(k[:-9])
    return sorted(keys, key=lambda r: PIXELS.get(r, (0, 0))[0])


def estimate_cost(pricing_json, model_id, duration_s, resolution,
                  with_ref=False, group_mult=None, input_video_s=0):
    model_info = find_model_pricing(pricing_json, model_id)
    resolution = str(resolution).lower()
    allowed = allowed_resolutions(model_info)
    if resolution not in allowed or resolution not in PIXELS:
        raise ValueError("Resolution '{}' is not offered for {} (allowed: {}). Request returns 400 on unsupported tiers.".format(
            resolution, model_id, ", ".join(allowed)))
    if type(duration_s) is not int or duration_s < 4:
        raise ValueError("duration must be an explicit integer >= 4 seconds")
    max_d = 15 if "-2-0-" in model_id else 30
    if duration_s > max_d:
        raise ValueError("duration {} exceeds model max {}s for {}".format(duration_s, max_d, model_id))
    if input_video_s < 0:
        raise ValueError("input_video_s must be >= 0")
    vt = model_info["video_tokens"]
    tier_key = resolution + ("_with_ref" if with_ref or input_video_s > 0 else "_no_ref")
    unit_list = dec(vt[tier_key])
    mult = dec(group_mult if group_mult is not None else STANDARD_GROUP_MULT.get(model_id, "1"))
    tokens = estimate_tokens(duration_s, resolution, input_video_s)
    cost_list = unit_list * tokens / Decimal(1000000)
    return {
        "tier_key": tier_key,
        "resolution": resolution,
        "duration_s": duration_s,
        "tokens_est": tokens,
        "unit_list_per_1m": dec_str(unit_list),
        "group_mult": dec_str(mult),
        "cost_list_usd": dec_str(cost_list),
        "cost_list_x_mult_usd": dec_str(cost_list * mult),
        "note": "ESTIMATE only (24fps, stated resolution pixels, no ref unless flagged). Actual charge is root usage.cost_usd = list x group multiplier.",
    }


def build_payload(model, prompt, duration, resolution, ratio="16:9",
                  generate_audio=False, extra=None, allow_auto_duration=False):
    extra = dict(extra or {})
    bad_silent = sorted(set(extra) & set(SILENT_IGNORED_KEYS))
    if bad_silent:
        raise ValueError("Silently ignored Seedance fields refused: {}. Use duration, resolution, ratio.".format(
            ", ".join(bad_silent)))
    bad_400 = sorted(set(extra) & set(BAD_400_KEYS))
    if bad_400:
        raise ValueError("Fields rejected with HTTP 400 refused: {}. Send flat typed top-level params.".format(
            ", ".join(bad_400)))
    unknown = sorted(set(extra) - set(ALLOWED_EXTRA_KEYS))
    if unknown:
        raise ValueError("Unsupported extra field(s) refused before POST: " + ", ".join(unknown))
    if not prompt or not str(prompt).strip():
        raise ValueError("prompt must be non-empty")
    if type(duration) is not int:
        raise ValueError("duration must be a JSON integer (not string/float): {!r}".format(duration))
    if duration == -1:
        if not allow_auto_duration:
            raise ValueError("duration=-1 (and omitted duration on 2.5) reserves 30s of balance at submit. Pass explicit 4-30 or --allow-auto-duration.")
    elif not (4 <= duration <= 30):
        raise ValueError("duration must be an integer in 4..30 for Seedance 2.5 (got {})".format(duration))
    if ratio not in RATIOS:
        raise ValueError("ratio must be one of " + ", ".join(RATIOS))
    if type(generate_audio) is not bool:
        raise ValueError("generate_audio must be a boolean")
    resolution = str(resolution).lower()
    if resolution not in PIXELS:
        raise ValueError("resolution must be one of " + ", ".join(sorted(PIXELS)))
    payload = {
        "model": model,
        "content": [{"type": "text", "text": prompt}],
        "duration": duration,
        "resolution": resolution,
        "ratio": ratio,
        "generate_audio": generate_audio,
        "watermark": False,
    }
    payload.update(extra)
    return payload


def backoff_seconds(attempt, retry_after=None, cap=60.0):
    base = min(cap, float(2 ** min(max(attempt, 0), 6)))
    ra = None
    try:
        if retry_after is not None:
            ra = float(str(retry_after).strip())
            if ra != ra or ra < 0 or ra == float("inf"):
                ra = None
    except (TypeError, ValueError):
        ra = None
    return min(cap, max(ra, base) if ra is not None else base)


def _fsync_dir(dir_path):
    if os.name != "posix":
        return
    try:
        dfd = os.open(dir_path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _write_json_atomic(path, data):
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path) or "."
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=parent, prefix=".ssp_state_", suffix=".tmp", delete=False
        ) as f:
            tmp_path = f.name
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
        tmp_path = None
        _fsync_dir(parent)
    except OSError as e:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise StateFileError("Unable to persist state file {}: {}".format(path, type(e).__name__))


def load_state(path):
    """Return (state_dict, existed_bool). Fails closed on corrupt/unreadable/non-object files."""
    if not path or not str(path).strip():
        raise StateFileError("A writable --state-file path is required before submitting a paid POST.")
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}, False
    except OSError as e:
        raise StateFileError("Unable to read state file {}: {}".format(path, type(e).__name__))
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise StateFileError(
            "State file {} contains invalid JSON ({}). Refusing to submit POST; inspect and repair or use a verified new --state-file.".format(
                path, type(e).__name__))
    if not isinstance(data, dict):
        raise StateFileError(
            "State file {} must contain a JSON object. Refusing to submit POST.".format(path))
    return data, True


class StateFileLock(object):
    """Cross-process exclusive non-blocking advisory lock on <state_file>.lock (fail-closed)."""

    def __init__(self, state_file):
        if not state_file or not str(state_file).strip():
            raise StateFileError("A writable --state-file path is required before submitting a paid POST.")
        self.state_file = state_file
        self.lock_path = os.path.abspath(state_file) + ".lock"
        self._fd = None

    def __enter__(self):
        if fcntl is None and msvcrt is None:
            raise StateLockError(
                "No OS file-locking primitive available to guard state file {}; refusing to submit POST.".format(
                    self.state_file))
        flags = os.O_CREAT | os.O_RDWR
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as e:
            raise StateLockError("Cannot open state lock for {}: {}".format(self.state_file, type(e).__name__))
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                    os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            raise StateLockError(
                "State file {} is currently locked by another process. Refusing concurrent POST to prevent double billing.".format(
                    self.state_file))
        self._fd = fd
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            finally:
                os.close(fd)
        return False


def _pending_submit_message(path, pending):
    details = []
    if isinstance(pending, dict):
        for k in ("attempt_id", "model", "started_at_unix", "outcome"):
            if pending.get(k) is not None:
                details.append("{}={}".format(k, pending[k]))
    detail_str = " (" + ", ".join(details) + ")" if details else ""
    return (
        "State file {} has an unverified pending submission{}. Refusing to submit another paid POST. "
        "Verify first with --list-recent and your HopBase console/logs: "
        "(1) if you confirm the created task ID, poll it with --resume-task-id <VERIFIED_ID> (0 POSTs); "
        "(2) after confirming in console/logs whether a task was created or not, clear this guard with "
        "--clear-pending-submit --state-file {} (0 POSTs; preserves prior task data) before starting a new job."
    ).format(path, detail_str, path)


def clear_pending_submit(path):
    """Explicitly clear pending_submit after manual console/log verification (0 HTTP calls)."""
    with StateFileLock(path):
        data, existed = load_state(path)
        if not existed:
            return {"cleared_pending_submit": False, "state_file": path,
                    "preserved_task_id": None, "post_calls": 0}
        had_pending = data.get("pending_submit") is not None
        if "pending_submit" in data:
            data.pop("pending_submit", None)
            _write_json_atomic(path, data)
        return {"cleared_pending_submit": had_pending, "state_file": path,
                "preserved_task_id": data.get("task_id"), "post_calls": 0}


def save_state(path, task_id, model):
    if not path:
        return
    try:
        data, existed = load_state(path)
    except StateFileError:
        data, existed = {}, False
    updated = dict(data) if existed else {}
    prev_tid = updated.get("task_id")
    if prev_tid and prev_tid != task_id:
        updated["previous_task_id"] = prev_tid
    updated.pop("pending_submit", None)
    updated["task_id"] = task_id
    updated["model"] = model
    updated["saved_at_unix"] = int(time.time())
    _write_json_atomic(path, updated)


class VideoClient:
    def __init__(self, api_key, opener=None, timeout_post=60.0, timeout_get=30.0, base_host=API_HOST):
        self.api_key = api_key or ""
        self.opener = opener or _default_opener
        self.timeout_post = timeout_post
        self.timeout_get = timeout_get
        self.base_host = base_host.rstrip("/")
        self.post_calls = 0
        self.get_calls = 0

    def _request(self, method, url, payload=None, timeout=None, use_key=True):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if use_key and self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        if method == "GET":
            self.get_calls += 1
        try:
            resp = self.opener(req, timeout=timeout or self.timeout_get)
            try:
                raw = resp.read()
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                status = status or 200
                hdrs = getattr(resp, "headers", None) or {}
            finally:
                if hasattr(resp, "close"):
                    resp.close()
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
            finally:
                if hasattr(e, "close"):
                    e.close()
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                data = {}
            err = data.get("error") if isinstance(data.get("error"), dict) else data
            if not isinstance(err, dict):
                err = {}
            ra = None
            hdrs = e.headers or {}
            for k in hdrs:
                if str(k).lower() == "retry-after":
                    ra = hdrs[k]
                    break
            code = err.get("code") or err.get("type") or ""
            msg = err.get("message") or raw[:200].decode("utf-8", "replace")
            raise ApiError(e.code, code, msg, ra)
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise TransportError("{}: network/timeout outcome unknown (do NOT blind-resubmit POST)".format(type(e).__name__))
        if not (200 <= int(status) < 300):
            raise ApiError(status, "", raw[:200].decode("utf-8", "replace"))
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise TransportError("Non-JSON response from {}: {}".format(url, type(e).__name__))

    def public_pricing(self):
        return self._request("GET", self.base_host + PRICING_PATH, use_key=False, timeout=30.0)

    def model_ids(self):
        data = self._request("GET", self.base_host + MODELS_PATH, timeout=self.timeout_get)
        return [m["id"] for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]

    def usage(self):
        data = self._request("GET", self.base_host + USAGE_PATH, timeout=self.timeout_get)
        val = data.get("balance_usd", data.get("balance"))
        if data.get("is_active") is False or val is None:
            raise RuntimeError("Key balance inactive or unavailable: " + str(data.get("message", "")))
        return dec(val)

    def list_recent_tasks(self, limit=100):
        limit = max(1, min(100, int(limit)))
        url = self.base_host + VIDEO_TASKS_PATH + "?page=1&limit=" + str(limit)
        data = self._request("GET", url, timeout=self.timeout_get)
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            raise RecoveryError("Task list response missing a tasks array. Check the console.")
        return data["tasks"]

    def submit_once(self, payload):
        if self.post_calls >= 1:
            raise SingleSubmitGuardError(
                "Single-POST guard: this client already attempted 1 POST. Never blind-resubmit; use resume_task_id.")
        self.post_calls += 1
        return self._request("POST", self.base_host + VIDEO_GENERATE_PATH,
                             payload=payload, timeout=self.timeout_post)

    def get_task(self, task_id):
        return self._request(
            "GET", self.base_host + VIDEO_TASKS_PATH + "/" + urllib.parse.quote(str(task_id), safe=""),
            timeout=self.timeout_get)


VERIFY_TASK = ("Do not resubmit. Check --list-recent and console records. A single match does not "
               "prove ownership. A prior state file may refer to an older job, and pending_submit "
               "remains recorded in --state-file to block accidental repeat POSTs on restart. "
               "Only after verifying the original ID, use --resume-task-id <ID>; once resolved "
               "in console/logs, clear the guard with --clear-pending-submit --state-file <PATH>.")


def recover_task_id_after_ambiguous_submit(client, model, known_ids, started_wall,
                                           sleep=None, max_checks=4, *, single_writer=False):
    """Optional heuristic for exclusive submitters. Never infer ownership by default."""
    if single_writer is not True:
        raise RecoveryError("Submit outcome unknown. " + VERIFY_TASK)
    sleep = sleep or time.sleep
    if known_ids is None:
        raise RecoveryError("Baseline task list unavailable. " + VERIFY_TASK)
    for i in range(max_checks):
        sleep(3.0 if i == 0 else 5.0)
        try:
            tasks = client.list_recent_tasks(limit=100)
        except (TransportError, ApiError):
            continue
        cands = {}
        for t in tasks:
            tid = extract_task_id(t)
            if tid and tid in known_ids:
                continue
            tm = unwrap_task(t).get("model")
            if tm and tm != model:
                continue
            cts = created_ts(t)
            if not tid or not tm or cts is None:
                raise RecoveryError("Task list lacks ID, model or creation time. " + VERIFY_TASK)
            # Timestamps may be rounded to whole seconds. Reject stale or future entries.
            if not started_wall - 1 <= cts <= time.time() + 1:
                continue
            cands[tid] = t
        if len(cands) == 1:
            return next(iter(cands)), True
        if len(cands) > 1:
            raise RecoveryError("Multiple new candidate tasks. " + VERIFY_TASK)
    raise RecoveryError("No unique new task found. " + VERIFY_TASK)


def poll_task(client, task_id, max_wait=1800.0, interval=5.0, max_errors=12,
              sleep=None, monotonic=None):
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    if interval < 0 or max_wait <= 0:
        raise ValueError("max_wait must be > 0 and interval >= 0")
    deadline = monotonic() + max_wait
    errors = 0
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RecoveryError(
                "Client polling deadline reached; server task may still finish or fail later. "
                "Do NOT resubmit POST. Resume with: --resume-task-id {}".format(task_id))
        try:
            data = client.get_task(task_id)
            errors = 0
            status = extract_status(data)
            if status in TERMINAL_STATUSES:
                return data
            sleep(min(interval, max(0.0, deadline - monotonic())))
        except ApiError as e:
            if e.status not in RETRYABLE_POLL_STATUS:
                raise
            errors += 1
            if errors > max_errors:
                raise RecoveryError(
                    "Transient poll errors exceeded limit. Task {} is NOT resubmitted. Resume with: --resume-task-id {}".format(
                        task_id, task_id))
            sleep(min(backoff_seconds(errors, e.retry_after), max(0.0, deadline - monotonic())))
        except TransportError:
            errors += 1
            if errors > max_errors:
                raise RecoveryError(
                    "Poll network errors exceeded limit. Task {} is NOT resubmitted. Resume with: --resume-task-id {}".format(
                        task_id, task_id))
            sleep(min(backoff_seconds(errors), max(0.0, deadline - monotonic())))


def _record_pending_outcome(path, state_data, outcome_code):
    try:
        updated = dict(state_data)
        pending = dict(updated.get("pending_submit") or {})
        pending["outcome"] = outcome_code
        updated["pending_submit"] = pending
        _write_json_atomic(path, updated)
    except StateFileError:
        pass


def _finalize_job_result(args, client, task_id, final, recovered, is_resume):
    tokens, cost_usd = extract_tokens_and_cost_usd(final)
    status = extract_status(final)
    node = unwrap_task(final)
    cost_status = "settled" if cost_usd is not None else "pending_verification"
    if cost_usd is None:
        print("warning: final usage.cost_usd absent (pending verification; do not treat as $0; check console Usage)",
              file=sys.stderr)
    req_key = args.job_id or hashlib.sha256(
        (task_id or "").encode("utf-8")).hexdigest()[:16]
    resolved_model = node.get("model") or ("unknown" if is_resume else args.model)
    result = {
        "request_key": req_key,
        "task_id": task_id,
        "model": resolved_model,
        "status": status,
        "completion_tokens": tokens,
        "cost_usd": dec_str(cost_usd),
        "cost_status": cost_status,
        "post_calls_in_process": client.post_calls,
        "recovered_without_resubmit": recovered,
        "outputs": extract_outputs(final) if status == "completed" else [],
    }
    if status == "failed":
        err = node.get("error") if isinstance(node.get("error"), dict) else {}
        if cost_usd is None:
            result["error"] = {"message": err.get("message", "task failed (usage.cost_usd pending verification)")}
            result["note"] = (
                "Task failed, but final usage.cost_usd is missing (pending verification). "
                "Do not treat as $0 until verified in Console -> Usage. Never resubmit unchanged."
            )
        elif cost_usd == Decimal("0"):
            result["error"] = {"message": err.get("message", "task failed (unbilled if cost_usd is 0)")}
            result["note"] = "Task failed; usage.cost_usd is 0 (unbilled). Never resubmit unchanged."
        else:
            result["error"] = {"message": err.get("message", "task failed")}
            result["note"] = (
                "Task failed with usage.cost_usd={}; verify in Console -> Usage. Never resubmit unchanged."
            ).format(dec_str(cost_usd))
        return result, 2
    if cost_usd is None:
        result["note"] = (
            "Final usage.cost_usd is missing (pending verification). Do not treat as $0; "
            "verify in Console -> Usage or poll with the creating API key. Signed URLs expire in 24h."
        )
    else:
        result["note"] = "Read root usage.cost_usd as actual USD deducted (multiplier already included; usage.cost is CNY). Signed URLs expire in 24h."
    return result, 0


def run_job(args, client, sleep=None, monotonic=None):
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    extra = json.loads(args.extra_json) if getattr(args, "extra_json", None) else {}
    if not isinstance(extra, dict):
        raise ValueError("--extra-json must decode to a JSON object")

    resume_tid = (args.resume_task_id or "").strip()
    if args.resume_task_id is not None and not resume_tid:
        raise ValueError("Empty --resume-task-id. Refusing to start a new submission.")
    if resume_tid:
        print("[resume] skipping POST; polling existing task_id={}".format(resume_tid), file=sys.stderr)
        final = poll_task(client, resume_tid, max_wait=args.max_wait, interval=args.poll_interval,
                          max_errors=args.max_poll_errors, sleep=sleep, monotonic=monotonic)
        return _finalize_job_result(args, client, resume_tid, final, False, True)

    group_mult = args.group_mult or os.environ.get("HOPBASE_GROUP_MULT") or STANDARD_GROUP_MULT.get(args.model, "1")
    local_est = estimate_cost(REFERENCE_PRICING_JSON, args.model, args.duration, args.resolution, group_mult=group_mult)
    payload = build_payload(
        args.model, args.prompt, args.duration, local_est["resolution"],
        ratio=args.ratio, generate_audio=bool(args.generate_audio),
        extra=extra, allow_auto_duration=bool(args.allow_auto_duration))

    state_file = (getattr(args, "state_file", None) or "").strip()
    if not state_file:
        raise StateFileError("A writable --state-file path is required before submitting a paid POST.")

    recovered = False
    with StateFileLock(state_file):
        prior_state, prior_existed = load_state(state_file)
        if prior_state.get("pending_submit") is not None:
            raise PendingSubmitError(_pending_submit_message(state_file, prior_state.get("pending_submit")))

        try:
            pricing = client.public_pricing()
            est = estimate_cost(pricing, args.model, args.duration, args.resolution, group_mult=group_mult)
        except (TransportError, ApiError):
            pricing = REFERENCE_PRICING_JSON
            est = local_est
            print("warning: live public pricing unavailable; using bundled 2026-12-25 snapshot", file=sys.stderr)
        model_ids = client.model_ids()
        if args.model not in model_ids:
            raise ValueError(
                "Model {} is not returned by $0 GET /v1/models for this key (attach correct group, e.g. Seedance overseas for dreamina-* or Seedance China (Doubao) for doubao-*).".format(args.model))
        single_writer = getattr(args, "single_writer_recovery", False) is True
        known_ids = None
        if single_writer:
            try:
                baseline = client.list_recent_tasks(limit=100)
                ids = {extract_task_id(t) for t in baseline}
                if None not in ids:
                    known_ids = ids
            except (TransportError, ApiError, RecoveryError):
                pass
            if known_ids is None:
                print("warning: task list unavailable. Any lost ID will require manual verification.",
                      file=sys.stderr)
        print("estimate: {} tok / list=${} / list*{}=${} (actual = root usage.cost_usd)".format(
            est["tokens_est"], est["cost_list_usd"], est["group_mult"], est["cost_list_x_mult_usd"]), file=sys.stderr)

        started_wall = time.time()
        # Persist pending_submit BEFORE POST (fail-closed, preserves existing task data,
        # stores no API keys, prompts, or URLs).
        pending_record = {
            "attempt_id": uuid.uuid4().hex[:16],
            "status": "pending_verification",
            "model": args.model,
            "duration": payload["duration"],
            "resolution": payload["resolution"],
            "ratio": payload["ratio"],
            "started_at_unix": int(started_wall),
            "pid": os.getpid(),
            "outcome": "in_flight",
        }
        pending_state = dict(prior_state)
        pending_state["pending_submit"] = pending_record
        _write_json_atomic(state_file, pending_state)

        try:
            submitted = client.submit_once(payload)
            task_id = extract_task_id(submitted)
            if not task_id:
                _record_pending_outcome(state_file, pending_state, "missing_task_id")
                raise RecoveryError("Submit 2xx response had no task.id / id. " + VERIFY_TASK)
        except SingleSubmitGuardError:
            # Local single-POST guard fired before any HTTP bytes left this client.
            if prior_existed:
                _write_json_atomic(state_file, prior_state)
            else:
                try:
                    os.unlink(state_file)
                except OSError:
                    pass
            raise
        except (ApiError, TransportError) as e:
            if isinstance(e, ApiError) and e.status in NON_RETRYABLE_SUBMIT_STATUS:
                # Definitive server rejection before task creation; restore prior state.
                if prior_existed:
                    _write_json_atomic(state_file, prior_state)
                else:
                    try:
                        os.unlink(state_file)
                    except OSError:
                        pass
                raise
            outcome_code = "http_{}".format(e.status) if isinstance(e, ApiError) else "transport_error"
            reason = "HTTP {}".format(e.status) if isinstance(e, ApiError) else "timeout/transport error"
            if not single_writer:
                _record_pending_outcome(state_file, pending_state, outcome_code)
                raise RecoveryError("No confirmed task ID after {}. ".format(reason) + VERIFY_TASK) from e
            try:
                task_id, recovered = recover_task_id_after_ambiguous_submit(
                    client, args.model, known_ids, started_wall, sleep=sleep, single_writer=True)
            except RecoveryError:
                _record_pending_outcome(state_file, pending_state, outcome_code + "_unrecovered")
                raise
            print("single-writer heuristic after {} (no resubmit), inferred task_id={}".format(
                reason, task_id), file=sys.stderr)
        except KeyboardInterrupt:
            _record_pending_outcome(state_file, pending_state, "interrupted")
            raise

        confirmed_state = dict(prior_state)
        prev_tid = confirmed_state.get("task_id")
        if prev_tid and prev_tid != task_id:
            confirmed_state["previous_task_id"] = prev_tid
        confirmed_state.pop("pending_submit", None)
        confirmed_state["task_id"] = task_id
        confirmed_state["model"] = args.model
        confirmed_state["saved_at_unix"] = int(time.time())
        _write_json_atomic(state_file, confirmed_state)
        print("task_id={} (saved to {}). Resume any time with --resume-task-id {}".format(
            task_id, state_file, task_id), file=sys.stderr)

        final = poll_task(client, task_id, max_wait=args.max_wait, interval=args.poll_interval,
                          max_errors=args.max_poll_errors, sleep=sleep, monotonic=monotonic)
        return _finalize_job_result(args, client, task_id, final, recovered, False)


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Seedance 2.5 / 2.5 Flash safe polling client (no blind POST retry, Python stdlib only)")
    p.add_argument("--model", default="dreamina-seedance-2-5-260628")
    p.add_argument("--prompt", default="")
    p.add_argument("--duration", type=int, default=5)
    p.add_argument("--resolution", default="720p")
    p.add_argument("--ratio", default="16:9")
    p.add_argument("--generate-audio", action="store_true")
    p.add_argument("--allow-auto-duration", action="store_true",
                   help="Allow duration=-1 (model auto duration; reserves 30s balance at submit)")
    p.add_argument("--group-mult", default=None, help="Group multiplier for estimate display only")
    p.add_argument("--job-id", default=None)
    p.add_argument("--resume-task-id", default=None, help="Existing task ID to poll (0 POST requests)")
    p.add_argument("--single-writer-recovery", action="store_true",
                   help="Opt into task-list inference only when this process is the sole submitter "
                        "on the account. Never use on a shared account. Default: stop and verify.")
    p.add_argument("--extra-json", default=None, help="Extra safe JSON fields object (silent-ignore keys rejected)")
    p.add_argument("--dry-run", action="store_true", help="Print validated payload + estimate; 0 HTTP calls, no key needed")
    p.add_argument("--check-models", action="store_true", help="Run $0 GET /v1/models and exit (0 POST)")
    p.add_argument("--list-recent", action="store_true", help="Run $0 GET /v1/video/tasks and exit (0 POST)")
    p.add_argument("--clear-pending-submit", action="store_true",
                   help="Clear pending_submit in --state-file after verifying console/logs (0 HTTP calls, standalone)")
    p.add_argument("--max-wait", type=float, default=1800.0)
    p.add_argument("--poll-interval", type=float, default=5.0)
    p.add_argument("--max-poll-errors", type=int, default=12)
    p.add_argument("--timeout-post", type=float, default=60.0)
    p.add_argument("--state-file", default="seedance_last_task.json",
                   help="Local state file for this host/path (persists pending_submit before POST; single-host scope)")
    return p


def main(argv=None, opener=None):
    args = build_arg_parser().parse_args(argv)
    if args.clear_pending_submit:
        if (args.prompt.strip() or args.resume_task_id is not None or args.dry_run
                or args.check_models or args.list_recent or args.single_writer_recovery):
            print("ERROR: --clear-pending-submit is a standalone action and cannot be combined with submission or other modes.",
                  file=sys.stderr)
            return 2
        try:
            res = clear_pending_submit(args.state_file)
        except SingleSubmitGuardError as e:
            print("STOPPED by state-file guard: " + redact(e), file=sys.stderr)
            return 3
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.dry_run:
        try:
            extra = json.loads(args.extra_json) if args.extra_json else {}
            est = estimate_cost(REFERENCE_PRICING_JSON, args.model, args.duration, args.resolution)
            payload = build_payload(
                args.model, args.prompt or "A cinematic tracking shot across a calm harbor at dusk",
                args.duration, est["resolution"], ratio=args.ratio,
                generate_audio=bool(args.generate_audio), extra=extra,
                allow_auto_duration=bool(args.allow_auto_duration))
        except (ValueError, json.JSONDecodeError) as e:
            print("DRY-RUN validation error: " + str(e), file=sys.stderr)
            return 2
        print(json.dumps({
            "dry_run": True,
            "http_requests_sent": 0,
            "method": "POST",
            "url": API_HOST + VIDEO_GENERATE_PATH,
            "payload": payload,
            "estimate": est,
            "note": "Dry run only: no HTTP request sent, no API key required.",
        }, ensure_ascii=False, indent=2))
        return 0

    key = os.environ.get("HOPBASE_API_KEY", "").strip()
    if not key:
        print("Set HOPBASE_API_KEY environment variable (get a key from your console). "
              "Use --dry-run to preview payload offline with 0 HTTP calls.", file=sys.stderr)
        return 2

    client = VideoClient(key, opener=opener, timeout_post=args.timeout_post)
    try:
        if args.check_models:
            ids = client.model_ids()
            print(json.dumps({
                "model_count": len(ids),
                "target_model": args.model,
                "target_present": args.model in ids,
                "seedance_models": sorted(i for i in ids if "seedance" in i),
                "post_calls": client.post_calls,
            }, ensure_ascii=False, indent=2))
            return 0
        if args.list_recent:
            tasks = []
            for t in client.list_recent_tasks(limit=20):
                _, c = extract_tokens_and_cost_usd(t)
                tasks.append({"task_id": extract_task_id(t),
                              "model": unwrap_task(t).get("model") or "unknown",
                              "created_unix": created_ts(t), "status": extract_status(t),
                              "cost_usd": dec_str(c),
                              "cost_status": "settled" if c is not None else "pending_verification"})
            print(json.dumps({"tasks": tasks, "post_calls": client.post_calls}, ensure_ascii=False, indent=2))
            return 0
        if not args.resume_task_id and not args.prompt.strip():
            print("--prompt is required for a new submission (or use --resume-task-id / --dry-run).", file=sys.stderr)
            return 2
        result, code = run_job(args, client)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return code
    except ValueError as e:
        print("ERROR (pre-flight / input validation, no resubmit): " + redact(e, key), file=sys.stderr)
        return 2
    except SingleSubmitGuardError as e:
        print("STOPPED by single-POST guard: " + redact(e, key), file=sys.stderr)
        return 3
    except (ApiError, TransportError, RecoveryError, RuntimeError) as e:
        print("STOPPED (no automatic POST resubmission): " + redact(e, key), file=sys.stderr)
        if args.resume_task_id:
            print("Resume polling with: --resume-task-id " + args.resume_task_id, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted by user. Do NOT resubmit POST; resume with --resume-task-id <task_id>.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
