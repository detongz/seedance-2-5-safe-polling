#!/usr/bin/env python3
import ast
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from decimal import Decimal
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import seedance_safe_poll as ssp

TEST_KEY = os.environ.get("TEST_DUMMY_KEY_FOR_MOCK", "unit-test-dummy-token-123")
SEEDANCE_MODEL = "dreamina-seedance-2-5-flash-261115"


class FakeResponse(object):
    def __init__(self, status, body, headers=None):
        self.status = status
        self.headers = headers or {}
        if isinstance(body, (dict, list)):
            self._raw = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            self._raw = body.encode("utf-8")
        else:
            self._raw = body

    def read(self):
        return self._raw

    def close(self):
        pass


def http_error(status, body, headers=None):
    hdrs = {}
    if headers:
        for k, v in headers.items():
            hdrs[k] = v
    raw = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else str(body).encode("utf-8")
    return urllib.error.HTTPError("https://api.hop-base.com/mock", status, "mock error", hdrs, io.BytesIO(raw))


class ScriptedOpener(object):
    """Offline HTTP mock: handler(method, path, query, payload) -> (status, body, headers) | FakeResponse | raises."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, req, timeout=None):
        url = req.get_full_url()
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        rec = {"method": req.get_method(), "url": url, "path": parsed.path,
               "query": query, "payload": payload, "timeout": timeout}
        self.calls.append(rec)
        out = self.handler(rec["method"], parsed.path, query, payload)
        if isinstance(out, Exception):
            raise out
        if isinstance(out, FakeResponse):
            if out.status >= 400:
                raise http_error(out.status, out._raw, out.headers)
            return out
        status, body = out[0], out[1]
        headers = out[2] if len(out) > 2 else {}
        if status >= 400:
            raise http_error(status, body, headers)
        return FakeResponse(status, body, headers)

    def count(self, method=None, path=None):
        n = 0
        for c in self.calls:
            if method and c["method"] != method:
                continue
            if path and c["path"] != path:
                continue
            n += 1
        return n

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]


def base_routes(state, post_result, poll_results, list_after=None, list_before=None, models=None):
    def handler(method, path, query, payload):
        if method == "GET" and path == "/api/v1/models/pricing":
            return 200, ssp.REFERENCE_PRICING_JSON
        if method == "GET" and path == "/v1/models":
            ids = models if models is not None else [SEEDANCE_MODEL, "dreamina-seedance-2-5-260628"]
            return 200, {"data": [{"id": i} for i in ids]}
        if method == "POST" and path == "/v1/video/generate":
            state["post_n"] = state.get("post_n", 0) + 1
            res = post_result(state["post_n"]) if callable(post_result) else post_result
            if isinstance(res, Exception):
                raise res
            return res
        if method == "GET" and path == "/v1/video/tasks":
            if list_after is not None and state.get("post_n", 0) >= 1:
                return 200, {"tasks": list_after if not callable(list_after) else list_after()}
            return 200, {"tasks": list_before if list_before is not None else []}
        if method == "GET" and path.startswith("/v1/video/tasks/"):
            tid = path.rsplit("/", 1)[-1]
            state["poll_n"] = state.get("poll_n", 0) + 1
            seq = poll_results.get(tid) if isinstance(poll_results, dict) else poll_results
            if callable(seq):
                return seq(state["poll_n"])
            idx = min(state["poll_n"] - 1, len(seq) - 1)
            item = seq[idx]
            if isinstance(item, Exception):
                raise item
            return item
        raise AssertionError("Unexpected HTTP call in offline test: {} {}".format(method, path))
    return handler


def make_args(argv):
    return ssp.build_arg_parser().parse_args(argv)


def run_main(argv, opener):
    env = {"HOPBASE_API_KEY": TEST_KEY}
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env, clear=False):
        with mock.patch("time.sleep", return_value=None):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = ssp.main(argv, opener=opener)
    return code, out.getvalue(), err.getvalue()


class SafePollClientTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory(prefix="ssp_test_")
        self.addCleanup(temp_dir.cleanup)
        self.tmpdir = temp_dir.name
        self.state_file = os.path.join(self.tmpdir, "state.json")

    def test_200_task_id_nested_and_root_cost_usd(self):
        polls = [
            (200, {"task": {"id": "vt_200", "status": "processing", "outputs": []}}),
            (200, {
                "task": {
                    "id": "vt_200", "model": SEEDANCE_MODEL, "status": "completed",
                    "outputs": ["https://api.hop-base.com/signed-result.mp4"],
                    "usage": {"completion_tokens": 108000},
                },
                "usage": {"cost_usd": "0.55944", "cost": "3.804192", "currency": "CNY"},
            }),
        ]
        op = ScriptedOpener(base_routes(
            {}, (200, {"task": {"id": "vt_200", "status": "pending", "outputs": []}}), polls))
        code, out, err = run_main([
            "--model", SEEDANCE_MODEL, "--prompt", "a paper boat on a stream",
            "--duration", "5", "--resolution", "720p", "--poll-interval", "0",
            "--state-file", self.state_file,
        ], op)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task_id"], "vt_200")
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["completion_tokens"], 108000)
        self.assertEqual(data["cost_usd"], "0.55944")
        self.assertEqual(data["post_calls_in_process"], 1)
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)
        body = op.posts()[0]["payload"]
        self.assertEqual(body["duration"], 5)
        self.assertEqual(body["resolution"], "720p")
        self.assertEqual(body["ratio"], "16:9")
        self.assertIs(body["generate_audio"], False)
        self.assertEqual(body["content"], [{"type": "text", "text": "a paper boat on a stream"}])
        self.assertNotIn("size", body)
        self.assertNotIn("seconds", body)
        self.assertNotIn("aspect_ratio", body)
        self.assertTrue(os.path.exists(self.state_file))
        with open(self.state_file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["task_id"], "vt_200")

    def test_202_top_level_id_envelope_supported(self):
        polls = [
            (200, {"id": "kt_202", "status": "queued"}),
            (200, {
                "id": "kt_202", "status": "completed",
                "outputs": ["https://api.hop-base.com/kt_202.mp4"],
                "usage": {"billed_seconds": 5, "cost": "7.5", "cost_usd": "1.10294118", "currency": "CNY"},
            }),
        ]
        op = ScriptedOpener(base_routes(
            {}, (202, {"id": "kt_202", "status": "queued"}), {"kt_202": polls}))
        client = ssp.VideoClient(TEST_KEY, opener=op)
        args = make_args(["--model", "kling-v4-5-preview", "--prompt", "desk shot",
                          "--poll-interval", "0", "--state-file", self.state_file])
        with mock.patch.object(client, "model_ids", return_value=["kling-v4-5-preview"]), \
                mock.patch.object(client, "public_pricing", return_value={
                    "data": [{"platform": "kling", "models": [{
                        "id": "kling-v4-5-preview", "price_unit": "second",
                        "video_tokens": {"1080p_audio_noref": 0.22, "1080p_silent_noref": 0.22,
                                         "480p_audio_noref": 0.06, "480p_silent_noref": 0.06}}]}]
                }), \
                mock.patch.object(ssp, "estimate_cost", return_value={
                    "resolution": "1080p", "tokens_est": 0, "cost_list_usd": "1.1",
                    "group_mult": "1", "cost_list_x_mult_usd": "1.1"}):
            res, code = ssp.run_job(args, client, sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertEqual(res["task_id"], "kt_202")
        self.assertEqual(res["cost_usd"], "1.10294118")
        self.assertEqual(res["post_calls_in_process"], 1)
        self.assertEqual(len(op.posts()), 1)

    def test_402_insufficient_balance_never_resubmits(self):
        err_body = {"error": {"code": "insufficient_balance", "message": "insufficient balance for reservation"}}
        op = ScriptedOpener(base_routes({}, (402, err_body), []))
        code, out, err_s = run_main([
            "--model", SEEDANCE_MODEL, "--prompt", "test", "--state-file", self.state_file
        ], op)
        self.assertEqual(code, 1)
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)
        self.assertEqual(op.count("GET", "/v1/video/tasks"), 0)
        self.assertIn("402", err_s)
        self.assertNotIn(TEST_KEY, err_s)

    def test_402_insufficient_quota_no_retry(self):
        err_body = {"error": {"code": "insufficient_quota", "message": "API key quota exhausted"}}
        op = ScriptedOpener(base_routes({}, (402, err_body), []))
        code, out, err_s = run_main([
            "--model", SEEDANCE_MODEL, "--prompt", "test", "--state-file", self.state_file
        ], op)
        self.assertEqual(code, 1)
        self.assertEqual(len(op.posts()), 1)

    def test_shared_account_single_match_is_not_ownership(self):
        # Our POST never reached the server. A different worker created the only new task.
        other = {"id": "vt_other", "model": SEEDANCE_MODEL, "created": time.time()}
        for failure in (socket.timeout("timeout"), (503, {"error": {"message": "busy"}}),
                        (429, {"error": {"message": "limit"}}), (200, {"task": {}})):
            with self.subTest(failure=str(failure)):
                op = ScriptedOpener(base_routes(
                    {}, failure, {"vt_other": [(200, {"id": "vt_other", "status": "completed",
                                                       "usage": {"cost_usd": 1.50}})]},
                    list_after=[other], list_before=[]))
                code, out, err = run_main([
                    "--model", SEEDANCE_MODEL, "--prompt", "test", "--state-file", self.state_file
                ], op)
                self.assertEqual(op.count("POST", "/v1/video/generate"), 1)
                self.assertEqual(op.count("GET", "/v1/video/tasks/vt_other"), 0)
                self.assertEqual(op.count("GET", "/v1/video/tasks"), 0)
                self.assertFalse(os.path.exists(self.state_file))
                self.assertEqual((code, out), (1, ""))
                self.assertIn("--list-recent", err)
                self.assertIn("--resume-task-id", err)
                self.assertNotIn("vt_other", err)

    def test_blank_response_id_cannot_replace_or_resume_a_previous_job(self):
        ssp.save_state(self.state_file, "vt_old", SEEDANCE_MODEL)
        op = ScriptedOpener(base_routes({}, (200, {"task": {"id": "   "}}), {}))
        code, out, err = run_main([
            "--model", SEEDANCE_MODEL, "--prompt", "test", "--state-file", self.state_file
        ], op)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(op.count("POST"), 1)
        self.assertEqual(op.count("GET", "/v1/video/tasks/vt_old"), 0)
        self.assertIn("older job", err)
        with open(self.state_file, encoding="utf-8") as saved:
            self.assertEqual(json.load(saved)["task_id"], "vt_old")

    def test_single_writer_incomplete_or_unreliable_candidates_stop(self):
        now = time.time()
        candidate = {"id": "vt_one", "model": SEEDANCE_MODEL, "created": now}
        for update in ({"model": ""}, {"created": None}, {"created": now - 3600},
                       {"created": now + 3600}, {"model": "different"}):
            with self.subTest(update=update):
                client = mock.Mock()
                client.list_recent_tasks.return_value = [dict(candidate, **update)]
                with self.assertRaises(ssp.RecoveryError):
                    ssp.recover_task_id_after_ambiguous_submit(
                        client, SEEDANCE_MODEL, set(), now, sleep=lambda _: None,
                        max_checks=1, single_writer=True)
                client.get_task.assert_not_called()
                client.submit_once.assert_not_called()

    def test_blank_resume_id_with_prompt_cannot_fall_through_to_paid_path(self):
        for blank in ("", "   "):
            op = ScriptedOpener(lambda *args: self.fail("unexpected HTTP with a blank resume ID"))
            code, _, err = run_main(["--resume-task-id", blank, "--prompt", "test"], op)
            self.assertEqual(code, 2)
            self.assertEqual(op.count("POST"), 0)
            self.assertIn("Empty --resume-task-id", err)

    def test_manual_listing_never_submits_or_treats_unknown_cost_as_zero(self):
        rows = [{"id": "vt_candidate", "status": "processing", "created": 1234567890}]
        op = ScriptedOpener(base_routes({}, None, [], list_before=rows))
        code, out, _ = run_main(["--list-recent"], op)
        self.assertEqual(code, 0)
        self.assertEqual(op.count("POST"), 0)
        self.assertEqual(op.count("GET", "/v1/video/tasks"), 1)
        candidate = json.loads(out)["tasks"][0]
        self.assertEqual(candidate["created_unix"], 1234567890)
        self.assertIsNone(candidate["cost_usd"])

    def test_unavailable_baseline_never_allows_guessing(self):
        for invalid in ({}, {"tasks": None}, {"tasks": {}}):
            client = ssp.VideoClient(TEST_KEY, opener=ScriptedOpener(lambda *args: (200, invalid)))
            with self.assertRaises(ssp.RecoveryError):
                client.list_recent_tasks()
        stub = mock.Mock()
        with self.assertRaises(ssp.RecoveryError):
            ssp.recover_task_id_after_ambiguous_submit(
                stub, SEEDANCE_MODEL, None, time.time(), single_writer=True)
        stub.list_recent_tasks.assert_not_called()

    def test_library_recovery_requires_explicit_single_writer(self):
        client = mock.Mock()
        with self.assertRaises(ssp.RecoveryError):
            ssp.recover_task_id_after_ambiguous_submit(
                client, SEEDANCE_MODEL, set(), time.time(), sleep=lambda _: None)
        client.list_recent_tasks.assert_not_called()

    def test_5xx_on_submit_recovers_via_free_list_without_second_post(self):
        now = time.time()
        list_after = [{"id": "vt_from_503", "model": SEEDANCE_MODEL, "status": "pending", "created": now}]
        polls = [(200, {"task": {
            "id": "vt_from_503", "status": "completed",
            "outputs": ["https://api.hop-base.com/vt_from_503.mp4"],
            "usage": {"completion_tokens": 108000},
        }, "usage": {"cost_usd": "0.55944", "cost": "3.8", "currency": "CNY"}})]
        op = ScriptedOpener(base_routes(
            {}, (503, {"error": {"message": "upstream temporarily unavailable"}}), {"vt_from_503": polls},
            list_after=list_after, list_before=[]))
        code, out, err_s = run_main([
            "--single-writer-recovery", "--model", SEEDANCE_MODEL, "--prompt", "sunset harbor", "--poll-interval", "0",
            "--state-file", self.state_file,
        ], op)
        self.assertEqual(code, 0, err_s)
        data = json.loads(out)
        self.assertEqual(data["task_id"], "vt_from_503")
        self.assertEqual(data["cost_usd"], "0.55944")
        self.assertTrue(data["recovered_without_resubmit"])
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)

    def test_socket_timeout_on_post_recovers_list_with_post_count_1(self):
        now = time.time()
        post_exc = urllib.error.URLError(socket.timeout("timed out"))
        list_after = [{"task": {"id": "vt_timeout_rec", "model": SEEDANCE_MODEL, "status": "processing",
                                "created_at": "2099-01-01T00:00:00Z"}}]
        polls = [(200, {"task": {"id": "vt_timeout_rec", "status": "completed",
                                 "outputs": ["https://api.hop-base.com/v.mp4"],
                                 "usage": {"completion_tokens": 100}},
                        "usage": {"cost_usd": 0.5, "cost": 3.4, "currency": "CNY"}})]
        op = ScriptedOpener(base_routes(
            {}, post_exc, {"vt_timeout_rec": polls},
            list_after=lambda: [
                {"id": "vt_timeout_rec", "model": SEEDANCE_MODEL, "status": "processing", "created": now}
            ], list_before=[]))
        code, out, err_s = run_main([
            "--single-writer-recovery", "--model", SEEDANCE_MODEL, "--prompt", "ocean wave", "--poll-interval", "0",
            "--state-file", self.state_file,
        ], op)
        self.assertEqual(code, 0, err_s)
        data = json.loads(out)
        self.assertEqual(data["task_id"], "vt_timeout_rec")
        self.assertTrue(data["recovered_without_resubmit"])
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)

    def test_timeout_unrecovered_never_blind_reposts(self):
        post_exc = socket.timeout("read timed out")
        op = ScriptedOpener(base_routes(
            {}, post_exc, {}, list_after=[], list_before=[]))
        args = make_args([
            "--model", SEEDANCE_MODEL, "--prompt", "harbor", "--state-file", self.state_file
        ])
        client = ssp.VideoClient(TEST_KEY, opener=op)
        with self.assertRaises(ssp.RecoveryError) as ctx:
            ssp.run_job(args, client, sleep=lambda s: None)
        self.assertIn("resume-task-id", str(ctx.exception))
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)

    def test_5xx_ambiguous_multiple_candidates_refuses_to_guess(self):
        now = time.time()
        two_new = [
            {"id": "vt_cand1", "model": SEEDANCE_MODEL, "status": "pending", "created": now},
            {"id": "vt_cand2", "model": SEEDANCE_MODEL, "status": "pending", "created": now},
        ]
        op = ScriptedOpener(base_routes(
            {}, (500, {"error": {"message": "internal"}}), {}, list_after=two_new, list_before=[]))
        args = make_args(["--single-writer-recovery", "--model", SEEDANCE_MODEL, "--prompt", "x",
                          "--state-file", self.state_file])
        client = ssp.VideoClient(TEST_KEY, opener=op)
        with self.assertRaises(ssp.RecoveryError) as ctx:
            ssp.run_job(args, client, sleep=lambda s: None)
        self.assertIn("Multiple new candidate", str(ctx.exception))
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)
        self.assertEqual(op.count("GET", "/v1/video/tasks/vt_cand1"), 0)

    def test_submit_429_never_blind_reposts(self):
        op = ScriptedOpener(base_routes(
            {}, (429, {"error": {"code": "user_concurrency_limit", "message": "limit"}}),
            {}, list_after=[], list_before=[]))
        code, out, err_s = run_main([
            "--model", SEEDANCE_MODEL, "--prompt", "x", "--state-file", self.state_file
        ], op)
        self.assertEqual(code, 1)
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)

    def test_single_post_guard_blocks_second_submit_directly(self):
        op = ScriptedOpener(lambda m, p, q, body: (200, {"task": {"id": "vt_1"}}))
        client = ssp.VideoClient(TEST_KEY, opener=op)
        client.submit_once({"model": SEEDANCE_MODEL})
        with self.assertRaises(ssp.SingleSubmitGuardError):
            client.submit_once({"model": SEEDANCE_MODEL})
        self.assertEqual(op.count("POST"), 1)
        self.assertEqual(client.post_calls, 1)

    def test_resume_task_id_guarantees_zero_post_via_cli(self):
        def handler(method, path, query, payload):
            self.assertEqual(method, "GET")
            self.assertEqual(path, "/v1/video/tasks/vt_existing_99")
            return 200, {
                "task": {"id": "vt_existing_99", "model": SEEDANCE_MODEL, "status": "completed",
                         "outputs": ["https://api.hop-base.com/done.mp4"],
                         "usage": {"completion_tokens": 972000}},
                "usage": {"cost_usd": "3.4263", "cost": "23.29884", "currency": "CNY"},
            }
        op = ScriptedOpener(handler)
        code, out, err_s = run_main([
            "--resume-task-id", "vt_existing_99", "--poll-interval", "0",
            "--state-file", self.state_file,
        ], op)
        self.assertEqual(code, 0, err_s)
        data = json.loads(out)
        self.assertEqual(data["task_id"], "vt_existing_99")
        self.assertEqual(data["completion_tokens"], 972000)
        self.assertEqual(data["cost_usd"], "3.4263")
        self.assertEqual(data["post_calls_in_process"], 0)
        self.assertEqual(len(op.posts()), 0)

    def test_resume_task_id_run_job_zero_post(self):
        op = ScriptedOpener(lambda m, p, q, body: (
            200, {"task": {"id": "vt_r", "status": "completed", "outputs": [],
                           "usage": {"completion_tokens": 10}}, "usage": {"cost_usd": 0.001}}))
        args = make_args(["--resume-task-id", "vt_r", "--state-file", self.state_file])
        client = ssp.VideoClient(TEST_KEY, opener=op)
        res, code = ssp.run_job(args, client, sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertEqual(client.post_calls, 0)
        self.assertEqual(len(op.posts()), 0)
        self.assertEqual(res["cost_usd"], "0.001")

    def test_cost_extraction_reads_root_cost_usd_not_cny_cost(self):
        obj = {
            "task": {"id": "vt_x", "usage": {"completion_tokens": 108000}},
            "usage": {"cost_usd": 0.55944, "cost": 3.804192, "currency": "CNY"},
        }
        tokens, cost = ssp.extract_tokens_and_cost_usd(obj)
        self.assertEqual(tokens, 108000)
        self.assertEqual(cost, Decimal("0.55944"))
        fail_obj = {"task": {"id": "vt_f", "status": "failed"}, "usage": {"cost_usd": 0, "cost": 0}}
        _, fcost = ssp.extract_tokens_and_cost_usd(fail_obj)
        self.assertEqual(fcost, Decimal("0"))

    def test_failed_task_http200_unbilled_and_no_resubmit(self):
        op = ScriptedOpener(base_routes(
            {},
            (200, {"task": {"id": "vt_fail", "status": "pending"}}),
            [(200, {
                "task": {"id": "vt_fail", "status": "failed",
                         "error": {"message": "InputImageSensitiveContentDetected"}},
                "usage": {"cost_usd": 0, "cost": 0, "currency": "CNY"},
            })]))
        code, out, err_s = run_main([
            "--model", SEEDANCE_MODEL, "--prompt", "x", "--poll-interval", "0",
            "--state-file", self.state_file,
        ], op)
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["cost_usd"], "0")
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)

    def test_poll_429_retry_after_and_503_then_completed(self):
        polls = [
            (429, {"error": {"message": "slow down"}}, {"Retry-After": "2"}),
            (503, {"error": {"message": "gateway busy"}}),
            (200, {"task": {"id": "vt_p", "status": "completed", "outputs": ["https://api.hop-base.com/a.mp4"],
                            "usage": {"completion_tokens": 500}}, "usage": {"cost_usd": "0.05"}}),
        ]
        op = ScriptedOpener(base_routes(
            {}, (200, {"task": {"id": "vt_p", "status": "pending"}}), {"vt_p": polls}))
        args = make_args(["--model", SEEDANCE_MODEL, "--prompt", "x", "--poll-interval", "0",
                          "--state-file", self.state_file])
        client = ssp.VideoClient(TEST_KEY, opener=op)
        res, code = ssp.run_job(args, client, sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertEqual(res["cost_usd"], "0.05")
        self.assertEqual(op.count("POST", "/v1/video/generate"), 1)
        self.assertEqual(op.count("GET", "/v1/video/tasks/vt_p"), 3)

    def test_poll_401_404_not_retried(self):
        op = ScriptedOpener(base_routes(
            {}, (200, {"task": {"id": "vt_401", "status": "pending"}}),
            [(401, {"error": {"code": "invalid_api_key", "message": "bad key"}})]))
        args = make_args(["--model", SEEDANCE_MODEL, "--prompt", "x", "--state-file", self.state_file])
        client = ssp.VideoClient(TEST_KEY, opener=op)
        with self.assertRaises(ssp.ApiError) as ctx:
            ssp.run_job(args, client, sleep=lambda s: None)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(op.count("GET", "/v1/video/tasks/vt_401"), 1)
        self.assertEqual(op.count("POST"), 1)

    def test_preflight_rejects_silent_ignore_auto_duration_and_flash_4k_post0(self):
        cases = [
            ["--extra-json", '{"size":"1080p","seconds":5}'],
            ["--extra-json", '{"aspect_ratio":"16:9"}'],
            ["--duration", "-1"],
            ["--model", SEEDANCE_MODEL, "--resolution", "4k"],
            ["--model", SEEDANCE_MODEL, "--resolution", "1080p"],
        ]
        for extra_argv in cases:
            op = ScriptedOpener(lambda m, p, q, body: (500, {"error": "should never be called"}))
            argv = ["--model", SEEDANCE_MODEL, "--prompt", "x"] + extra_argv
            code, out, err_s = run_main(argv, op)
            self.assertEqual(code, 2, "expected pre-flight rejection for {}".format(extra_argv))
            self.assertEqual(len(op.posts()), 0, "POST must be 0 for {}".format(extra_argv))
            self.assertEqual(len(op.calls), 0, "HTTP must be 0 before validation passes for {}".format(extra_argv))

    def test_dry_run_needs_no_key_and_sends_zero_http(self):
        op = ScriptedOpener(lambda m, p, q, body: (_ for _ in ()).throw(AssertionError("network used in dry-run")))
        out, err_s = io.StringIO(), io.StringIO()
        env = dict(os.environ)
        env.pop("HOPBASE_API_KEY", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err_s):
                code = ssp.main(["--dry-run", "--prompt", "paper plane", "--duration", "5"], opener=op)
        self.assertEqual(code, 0, err_s.getvalue())
        data = json.loads(out.getvalue())
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["http_requests_sent"], 0)
        self.assertEqual(data["payload"]["duration"], 5)
        self.assertEqual(len(op.calls), 0)

    def test_check_models_calls_free_get_models_only(self):
        op = ScriptedOpener(lambda m, p, q, body: (200, {"data": [{"id": SEEDANCE_MODEL}, {"id": "kling-v4-5-preview"}]}))
        code, out, err_s = run_main(["--check-models", "--model", SEEDANCE_MODEL], op)
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["target_present"])
        self.assertEqual(data["model_count"], 2)
        self.assertEqual(data["post_calls"], 0)
        self.assertEqual(op.count("GET", "/v1/models"), 1)
        self.assertEqual(len(op.posts()), 0)

    def test_missing_api_key_exits_2_without_http(self):
        op = ScriptedOpener(lambda *a: (200, {}))
        out, err_s = io.StringIO(), io.StringIO()
        env = dict(os.environ)
        env.pop("HOPBASE_API_KEY", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err_s):
                code = ssp.main(["--prompt", "x"], opener=op)
        self.assertEqual(code, 2)
        self.assertEqual(len(op.calls), 0)

    def test_python38_grammar_compatible(self):
        path = os.path.join(REPO_ROOT, "seedance_safe_poll.py")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src, filename=path, feature_version=(3, 8))
        self.assertIsNotNone(tree)
        for node in ast.walk(tree):
            self.assertFalse(hasattr(ast, "MatchValue") and isinstance(node, ast.MatchValue),
                             "match statement is Python 3.10+, not 3.8 compatible")


class ReadmeCtaTests(unittest.TestCase):
    def test_main_cta_register_tab_and_inv(self):
        with open(os.path.join(REPO_ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertIn(
            "https://api.hop-base.com/login?tab=register&inv=d8cb8ays&utm_source=github",
            readme,
        )
        self.assertIn("tab=register", readme)
        self.assertIn("inv=d8cb8ays", readme)
        self.assertIn("Check Terms → Google / GitHub 1-click", readme)
        self.assertEqual(readme.count("hop-base.com/" + "?inv="), 0)
        self.assertEqual(readme.count("//" + "login"), 0)
        self.assertNotIn("/plugins/payment", readme.lower())
        self.assertNotIn("payment-epay", readme.lower())


class SeoGeoFilesTests(unittest.TestCase):
    def test_seo_geo_files_and_jsonld_valid(self):
        import re
        import xml.etree.ElementTree as ET
        from html.parser import HTMLParser
        from urllib.parse import parse_qs, urlsplit

        site = "https://detongz.github.io/seedance-2-5-safe-polling/"

        with open(os.path.join(REPO_ROOT, "robots.txt"), encoding="utf-8") as f:
            robots = f.read()
        self.assertIn("Sitemap: " + site + "sitemap.xml", robots)
        groups, disallows, cur_uas = {}, {}, []
        for raw in robots.splitlines() + [""]:
            line = raw.strip()
            if not line:
                cur_uas = []
                continue
            key, _, val = line.partition(":")
            key, val = key.strip().lower(), val.strip()
            if key == "user-agent":
                cur_uas.append(val)
                groups.setdefault(val, set())
                disallows.setdefault(val, set())
            elif key == "allow":
                for ua in cur_uas:
                    groups.setdefault(ua, set()).add(val)
            elif key == "disallow":
                for ua in cur_uas:
                    disallows.setdefault(ua, set()).add(val)
        for bot in ("Googlebot", "Bingbot", "OAI-SearchBot", "ChatGPT-User", "PerplexityBot", "ClaudeBot"):
            self.assertIn("/", groups.get(bot, set()), bot + " must be explicitly allowed")
            self.assertNotIn("/", disallows.get(bot, set()), bot + " must not be disallowed")

        with open(os.path.join(REPO_ROOT, "sitemap.xml"), encoding="utf-8") as f:
            root = ET.fromstring(f.read())
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        entries = root.findall("sm:url", ns)
        self.assertEqual([u.find("sm:loc", ns).text for u in entries], [site])
        for u in entries:
            self.assertEqual(u.find("sm:lastmod", ns).text, "2026-12-25")

        with open(os.path.join(REPO_ROOT, "llms.txt"), encoding="utf-8") as f:
            llms = f.read()
        self.assertIn(site, llms)
        self.assertIn("Seedance 2.5", llms)
        self.assertIn("Seedance 2.6", llms)
        self.assertIn("Veo", llms)
        self.assertIn("$10.7", llms)
        self.assertIn("?tab=register&inv=d8cb8ays&utm_source=llms_txt", llms)
        self.assertIn("clean link without referral code", llms.lower())
        self.assertNotIn("//" + "login", llms)
        self.assertNotIn("hop-base.com" + "/?inv=", llms)
        self.assertNotIn("re" + "charge", llms.lower())
        self.assertEqual(re.findall(r"https://api\.hop-base\.com/login(?![?/\w])", llms), ["https://api.hop-base.com/login"])
        for u in re.findall(r"https://api\.hop-base\.com/login[^\s)\"']*", llms):
            parsed = urlsplit(u.rstrip(";,.("))
            if parsed.query:
                qs = parse_qs(parsed.query)
                self.assertEqual(qs.get("tab"), ["register"])
                self.assertEqual(qs.get("inv"), ["d8cb8ays"])

        with open(os.path.join(REPO_ROOT, "index.html"), encoding="utf-8") as f:
            html_text = f.read()
        self.assertNotIn("//" + "login", html_text)
        self.assertNotIn("/plugins/payment", html_text.lower())
        self.assertNotIn("payment-epay", html_text.lower())
        head = html_text.split("<head>", 1)[1].split("</head>", 1)[0]
        self.assertIn('<link rel="canonical" href="' + site + '">', head)
        for pat in (
            r'<meta name="description" content="([^"]+)">',
            r'<meta property="og:title" content="([^"]+)">',
            r'<meta property="og:description" content="([^"]+)">',
        ):
            m = re.search(pat, head)
            self.assertIsNotNone(m, pat)
            self.assertTrue(m.group(1).strip())
        webapps = []
        for blob in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html_text, flags=re.S):
            obj = json.loads(blob)
            if obj.get("@type") == "WebApplication":
                webapps.append(obj)
        self.assertEqual(len(webapps), 1)
        self.assertEqual(webapps[0]["url"], site)
        self.assertTrue(webapps[0]["name"])
        self.assertTrue(webapps[0]["description"])

        class LinkAndTagChecker(HTMLParser):
            def __init__(self):
                HTMLParser.__init__(self, convert_charrefs=True)
                self.hrefs = []
                self.h1 = 0

            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    self.hrefs.append(dict(attrs).get("href", ""))
                elif tag == "h1":
                    self.h1 += 1

        checker = LinkAndTagChecker()
        checker.feed(html_text)
        self.assertEqual(checker.h1, 1)
        self.assertEqual(checker.hrefs.count("https://api.hop-base.com/login"), 1)
        for href in checker.hrefs:
            self.assertNotIn("re" + "charge", href.lower())
            if href.startswith("https://api.hop-base.com/login?") or "inv=" in href:
                qs = parse_qs(urlsplit(href).query)
                self.assertEqual(qs.get("tab"), ["register"])
                self.assertEqual(qs.get("inv"), ["d8cb8ays"])


if __name__ == "__main__":
    unittest.main()
