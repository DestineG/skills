"""Unit tests for proxy-monitor (zero live network: all curl/socket I/O is mocked).

Run:
    uv run python -m unittest discover -s proxy-monitor/tests -v
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "proxy_monitor.py"
_spec = importlib.util.spec_from_file_location("proxy_monitor", SCRIPT)
pm = importlib.util.module_from_spec(_spec)
sys.modules["proxy_monitor"] = pm
_spec.loader.exec_module(pm)  # type: ignore[union-attr]

TZ8 = timezone(timedelta(hours=8))
CFG = dict(pm.DEFAULT_CONFIG, timezone="+08:00")
FAKE_PW = "s3cr3t" + "Pass"
PROXY_WITH_CREDS = "http://alice" + ":" + f"{FAKE_PW}@127.0.0.1:7890"


def local_ts(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=TZ8).timestamp()


# ---------------------------------------------------------------------------
# Seeding helpers
# ---------------------------------------------------------------------------

DEFAULT_PROBES = {
    "gstatic_204": (204, "", 0),
    "cf_204": (204, "", 0),
    "github": (200, "text/plain", 0),
    "anthropic": (401, "application/json", 0),
    "openai": (401, "application/json; charset=utf-8", 0),
    "antigravity": (200, "text/html", 0),
    "gemini": (403, "application/json", 0),
}
DEFAULT_EXIT = ("203.0.113.5", "JP", "AS2516 KDDI CORPORATION")


def seed_run(
    conn: sqlite3.Connection,
    name: str,
    start: float,
    n_ticks: int,
    *,
    cfg: dict | None = None,
    interval: int = 300,
    kind: str = "daemon",
    stop_reason: str = "stopped",
    probe_fn=None,
    ip_fn=None,
    anomaly_fn=None,
    ip_every: int = 3,
    slow_every: int = 6,
    idle_every: int = 12,
    speeds: tuple = (),
    latency: float = 150.0,
    excluded: int = 0,
    proxy: str = "http://127.0.0.1:7890",
    pid: int | None = None,
    pid_ct: str | None = None,
) -> tuple[int, int]:
    """Insert one run with ticks/probes/ip_checks/streams/speeds. Returns (run_id, source_id)."""
    cfg = cfg or CFG
    tz = pm.parse_timezone(cfg["timezone"])[0]
    with pm.tx_immediate(conn):
        src, _ = pm.get_or_create_source_in_tx(conn, name, proxy, start)
        sid = int(src["id"])
        last = start + max(0, n_ticks - 1) * interval
        rid = conn.execute(
            "INSERT INTO runs(source_id, kind, proxy_redacted, started_at, last_heartbeat_at, ended_at, "
            "stop_reason, tick_interval_sec, pid, pid_create_time, split_from_run_id, excluded) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?)",
            (sid, kind, proxy, start, last, None if stop_reason == "active" else last,
             stop_reason, interval, pid, pid_ct, excluded),
        ).lastrowid
        first_exit = None
        for i in range(n_ticks):
            ts = start + i * interval
            peak = pm.is_peak_ts(ts, cfg, tz)
            tid = conn.execute(
                "INSERT INTO ticks(run_id, seq_in_run, ts, is_peak, sleep_gap_sec) VALUES (?,?,?,?,0)",
                (rid, i + 1, ts, peak),
            ).lastrowid
            spec = dict(DEFAULT_PROBES)
            if probe_fn:
                spec.update(probe_fn(i, ts) or {})
            for target, (code, ct, rc) in spec.items():
                verdict = pm.classify_probe(target, code, ct, rc)
                conn.execute(
                    "INSERT INTO probes(tick_id, run_id, ts, target, http_code, content_type, appconnect_ms, "
                    "ttfb_ms, total_ms, bytes, curl_rc, verdict) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, rid, ts + 1, target, code, ct, latency * 0.5, latency * 0.8,
                     latency if rc == 0 else 15000.0, 0, rc, verdict),
                )
            if ip_every and i % ip_every == 0:
                ip, country, asn = ip_fn(i, ts) if ip_fn else DEFAULT_EXIT
                first_exit = first_exit or (country, asn)
                anomaly = anomaly_fn(i, ts) if anomaly_fn else None
                conn.execute(
                    "INSERT INTO ip_checks(run_id, ts, is_peak, ip1, ip2, flapped, cf_ip, cf_loc, cf_colo, "
                    "ai_ip, ai_loc, rule_split, country, asn_org, anomaly) VALUES (?,?,?,?,?,0,?,?,?,?,?,0,?,?,?)",
                    (rid, ts + 2, peak, ip, ip, ip, country, "NRT", ip, country, country, asn, anomaly),
                )
            if slow_every and i % slow_every == slow_every - 1:
                conn.execute(
                    "INSERT INTO stream_tests(run_id, ts, is_peak, kind, duration_s, bytes, ok, error) "
                    "VALUES (?,?,?,'slow_110s',110.0,122880,1,NULL)",
                    (rid, ts + 3, peak),
                )
            if idle_every and i % idle_every == idle_every - 1:
                conn.execute(
                    "INSERT INTO stream_tests(run_id, ts, is_peak, kind, duration_s, bytes, ok, error) "
                    "VALUES (?,?,?,'idle_65s',66.0,0,1,NULL)",
                    (rid, ts + 4, peak),
                )
        for off, mbps, trigger in speeds:
            ts = start + off * interval + 5
            dur = (pm.SPEED_TEST_BYTES * 8.0) / (mbps * 1_000_000.0)
            conn.execute(
                "INSERT INTO speed_tests(run_id, ts, is_peak, trigger, bytes, duration_s, mbps, ok, error) "
                "VALUES (?,?,?,?,?,?,?,1,NULL)",
                (rid, ts, pm.is_peak_ts(ts, cfg, tz), trigger, pm.SPEED_TEST_BYTES, dur, mbps),
            )
        if first_exit and not src["baseline_country"]:
            conn.execute(
                "UPDATE sources SET baseline_country=?, baseline_asn=? WHERE id=?",
                (first_exit[0], first_exit[1], sid),
            )
    return int(rid), sid


class StateDirCase(unittest.TestCase):
    """Base: temp state dir with +08:00 config; helpers to run the CLI in-process."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)
        (self.state / "config.json").write_text(json.dumps({"timezone": "+08:00"}), encoding="utf-8")
        self.db_path = self.state / "monitor.db"
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop(pm.STATE_DIR_ENV, None)

    def tearDown(self) -> None:
        self._env.stop()
        # Close any lingering WAL handles before deleting on Windows
        for _ in range(5):
            try:
                self._tmp.cleanup()
                break
            except PermissionError:
                time.sleep(0.2)

    def db(self) -> sqlite3.Connection:
        return pm.connect_db_rw(self.db_path)

    def cli(self, *args: str, json_out: bool = True) -> tuple[int, dict | None, str]:
        argv = ["--state-dir", str(self.state)] + (["--json"] if json_out else []) + list(args)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = pm.main(argv)
        out = buf.getvalue()
        data = None
        if json_out and out.strip().startswith("{"):
            data = json.loads(out)
        return rc, data, out


# ---------------------------------------------------------------------------
# 1. Pure helpers
# ---------------------------------------------------------------------------


class TestSourceNames(unittest.TestCase):
    def test_chinese_node_name(self):
        self.assertEqual(pm.parse_source_name("ele/美高专3"), ("ele/美高专3", "ele"))
        self.assertEqual(pm.parse_source_name("  ele/美高专3  "), ("ele/美高专3", "ele"))

    def test_plain_name_group_is_itself(self):
        self.assertEqual(pm.parse_source_name("airport-a"), ("airport-a", "airport-a"))

    def test_nfc_normalization(self):
        nfd = "ele/Cafe\u0301"
        name, group = pm.parse_source_name(nfd)
        self.assertEqual(name, "ele/Caf\u00e9")
        self.assertEqual(group, "ele")

    def test_rejects_bad_names(self):
        for bad in ("", "   ", "/ele", "ele/", "ele//x", "ele/ /x", "ele/\x07x", "a\nb"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pm.parse_source_name(bad)


class TestRedaction(unittest.TestCase):
    def test_strips_credentials(self):
        self.assertEqual(pm.redact_proxy(PROXY_WITH_CREDS), "http://127.0.0.1:7890")
        self.assertEqual(pm.redact_proxy("socks5h://u:p%40x@host.example:1080"), "socks5h://host.example:1080")
        ipv6_proxy = "http://user" + ":" + "pw@[::1]:7890"
        self.assertNotIn("pw", pm.redact_proxy(ipv6_proxy))
        self.assertIn("[::1]:7890", pm.redact_proxy(ipv6_proxy))

    def test_no_scheme_and_empty(self):
        self.assertEqual(pm.redact_proxy("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(pm.redact_proxy(""), "")
        self.assertEqual(pm.redact_proxy(None), "")

    def test_text_redaction(self):
        s = pm._redact_text_creds(f"error connecting {PROXY_WITH_CREDS} now")
        self.assertNotIn(FAKE_PW, s)
        self.assertIn("http://127.0.0.1:7890", s)


class TestClassifyProbe(unittest.TestCase):
    CASES = [
        ("gstatic_204", 204, "", 0, "ok"),
        ("gstatic_204", 200, "text/html", 0, "fail"),
        ("cf_204", 204, "", 0, "ok"),
        ("cf_204", 0, "", 28, "fail"),
        ("github", 200, "text/plain", 0, "ok"),
        ("github", 403, "application/json", 0, "warn"),
        ("github", 502, "text/html", 0, "fail"),
        ("anthropic", 401, "application/json", 0, "ok"),
        ("anthropic", 403, "application/json", 0, "fail"),
        ("anthropic", 401, "text/html", 0, "fail"),
        ("anthropic", 429, "application/json", 0, "warn"),
        ("openai", 401, "application/json; charset=utf-8", 0, "ok"),
        ("openai", 403, "text/html; charset=UTF-8", 0, "fail"),
        ("antigravity", 200, "text/html", 0, "ok"),
        ("antigravity", 302, "", 0, "ok"),
        ("antigravity", 429, "text/html", 0, "warn"),
        ("antigravity", 403, "text/html", 0, "fail"),
        ("gemini", 403, "application/json", 0, "ok"),
        ("gemini", 400, "application/json", 0, "ok"),
        ("gemini", 429, "application/json", 0, "fail"),
        ("gemini", 403, "text/html", 0, "fail"),
        ("anthropic", 401, "application/json", 35, "fail"),  # curl error wins
    ]

    def test_matrix(self):
        for target, code, ct, rc, expected in self.CASES:
            with self.subTest(target=target, code=code, ct=ct, rc=rc):
                self.assertEqual(pm.classify_probe(target, code, ct, rc), expected)


class TestTimeHelpers(unittest.TestCase):
    def setUp(self):
        self.tz = pm.parse_timezone("+08:00")[0]

    def test_parse_timezone_offsets(self):
        tz, label = pm.parse_timezone("+08:00")
        self.assertEqual(label, "+08:00")
        self.assertEqual(tz.utcoffset(None), timedelta(hours=8))
        tz2, _ = pm.parse_timezone("UTC-5")
        self.assertEqual(tz2.utcoffset(None), timedelta(hours=-5))
        with self.assertRaises(ValueError):
            pm.parse_timezone("Mars/Olympus")

    def test_peak_window(self):
        self.assertEqual(pm.parse_peak_window("20:00-23:30"), (1200, 1410))
        with self.assertRaises(ValueError):
            pm.parse_peak_window("25:00-23:00")
        cfg = dict(CFG)
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 10, 20, 0), cfg, self.tz), 1)
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 10, 23, 29), cfg, self.tz), 1)
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 10, 23, 30), cfg, self.tz), 0)
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 10, 19, 59), cfg, self.tz), 0)
        cross = dict(CFG, peak_window="22:00-01:00")
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 10, 23, 0), cross, self.tz), 1)
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 11, 0, 30), cross, self.tz), 1)
        self.assertEqual(pm.is_peak_ts(local_ts(2026, 12, 11, 1, 0), cross, self.tz), 0)

    def test_parse_since_formats(self):
        now = local_ts(2026, 12, 12, 10, 0)
        self.assertEqual(pm.parse_since_ts("2026-12-12T03:12", self.tz, now), local_ts(2026, 12, 12, 3, 12))
        self.assertEqual(pm.parse_since_ts("2026-12-12T03:12+08:00", self.tz, now), local_ts(2026, 12, 12, 3, 12))
        self.assertEqual(pm.parse_since_ts("2026-12-11T19:12Z", self.tz, now), local_ts(2026, 12, 12, 3, 12))
        self.assertEqual(pm.parse_since_ts("2026-12-12 03:12", self.tz, now), local_ts(2026, 12, 12, 3, 12))
        self.assertEqual(pm.parse_since_ts("03:12", self.tz, now), local_ts(2026, 12, 12, 3, 12))
        self.assertEqual(pm.parse_since_ts("2026-12-12", self.tz, now), local_ts(2026, 12, 12))
        self.assertEqual(pm.parse_since_ts("1765480320", self.tz, now), 1765480320.0)
        for bad in ("", "yesterday", "25:00", "2026-13-01T00:00"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pm.parse_since_ts(bad, self.tz, now)

    def test_parse_since_hhmm_in_future_rolls_back_one_day(self):
        now = local_ts(2026, 12, 12, 1, 0)
        self.assertEqual(pm.parse_since_ts("23:10", self.tz, now), local_ts(2026, 12, 11, 23, 10))

    def test_parse_duration(self):
        self.assertEqual(pm.parse_duration_sec("24h"), 86400)
        self.assertEqual(pm.parse_duration_sec("30m"), 1800)
        self.assertEqual(pm.parse_duration_sec("7d"), 7 * 86400)
        for bad in ("", "0h", "h", "5w"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pm.parse_duration_sec(bad)

    def test_speed_hours_arg(self):
        self.assertIsNone(pm.parse_speed_hours_arg(None))
        self.assertEqual(pm.parse_speed_hours_arg(""), [])
        self.assertEqual(pm.parse_speed_hours_arg("21,10,15,10"), [10, 15, 21])
        with self.assertRaises(ValueError):
            pm.parse_speed_hours_arg("24")
        with self.assertRaises(ValueError):
            pm.parse_speed_hours_arg("ten")

    def test_detect_sleep_gap(self):
        last = 1000.0
        expected_next = last + 300.0
        # Normal tick: on schedule
        self.assertEqual(pm.detect_sleep_gap(last, expected_next, expected_next + 2, 120), 0.0)
        # Long hourly work (expected_next pushed out) is NOT a sleep gap
        self.assertEqual(pm.detect_sleep_gap(last, last + 480.0, last + 481.0, 120), 0.0)
        # Host slept 20 min past schedule
        self.assertEqual(pm.detect_sleep_gap(last, expected_next, expected_next + 1200, 120), 1500.0)


class TestFormatting(unittest.TestCase):
    def test_cjk_display_width(self):
        self.assertEqual(pm.display_width("abc"), 3)
        self.assertEqual(pm.display_width("美高专3"), 7)
        self.assertEqual(pm.pad_display("美", 4), "美  ")
        self.assertEqual(pm.pad_display("美", 4, "right"), "  美")

    def test_render_table_aligns_cjk(self):
        out = pm.render_table(
            ["SOURCE", "HRS"],
            [["ele/美高专3", "1.0"], ["bob/tw", "22.5"]],
            ["left", "right"],
        )
        widths = {pm.display_width(line) for line in out.splitlines()}
        self.assertEqual(len(widths), 1, out)

    def test_drift_warning_copy(self):
        tz = pm.parse_timezone("+08:00")[0]
        msg = pm.format_drift_warning(local_ts(2026, 12, 12, 3, 12), "JP", "AS2516 KDDI", "HK", "AS4134 Chinanet", tz)
        self.assertEqual(
            msg,
            '⚠ EXIT DRIFT since 2026-12-12T03:12: JP/AS2516 → HK/AS4134. '
            'Changed node? → reassign --since "2026-12-12T03:12" --to <source>',
        )

    def test_asn_token_and_percentile(self):
        self.assertEqual(pm.asn_token("as2516 KDDI"), "AS2516")
        self.assertEqual(pm.asn_token("Some Org"), "SOME ORG")
        self.assertIsNone(pm.asn_token(""))
        self.assertIsNone(pm.percentile([], 50))
        self.assertEqual(pm.percentile([5], 95), 5)
        self.assertEqual(pm.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertAlmostEqual(pm.percentile(list(range(1, 101)), 95), 95.05)


# ---------------------------------------------------------------------------
# 2. Grading rubric
# ---------------------------------------------------------------------------

BASE_STATS = dict(
    active_hours=30.0, peak_windows=2,
    avail_all_pct=100.0, avail_peak_pct=100.0, max_consec_drops=0, isolated_peak_drops=0,
    ai_total=400, ai_ok=400,
    ip_checks_total=100, unique_ips=1, flaps=0, countries=["JP"],
    slow_total=48, slow_ok=48, idle_total=24, idle_ok=24,
    peak_p50_ms=150.0, peak_p95_ms=300.0, peak_speed_median_mbps=40.0, speed_total=3, speed_ok=3,
)


def g(**over):
    s = dict(BASE_STATS)
    s.update(over)
    return pm.grade(s, CFG)


class TestGrade(unittest.TestCase):
    def assertDim(self, res, dim, level):
        self.assertEqual(res["dimensions"][dim]["level"], level, res["dimensions"][dim])

    def test_all_pass(self):
        r = g()
        self.assertEqual(r["verdict"], "PASS")
        self.assertFalse(r["is_preliminary"])
        self.assertEqual(r["reasons"], [])

    def test_preliminary_keeps_hard_fail_reasons(self):
        r = g(active_hours=6.3, peak_windows=0, flaps=2)
        self.assertEqual(r["verdict"], "PRELIMINARY")
        self.assertEqual(r["raw_verdict"], "FAIL")
        self.assertTrue(r["has_hard_fail"])
        self.assertEqual(r["coverage_note"], "need 24h + 2 peaks (have 6.3h, 0 peaks)")
        self.assertTrue(any("LB flapping" in x for x in r["reasons"]))

    def test_preliminary_on_peak_windows_only(self):
        self.assertEqual(g(peak_windows=1)["verdict"], "PRELIMINARY")

    def test_availability(self):
        self.assertDim(g(avail_all_pct=99.0), "availability", "WARNING")
        self.assertDim(g(avail_all_pct=97.9), "availability", "FAIL")
        self.assertDim(g(avail_peak_pct=98.5), "availability", "WARNING")
        self.assertDim(g(max_consec_drops=2), "availability", "FAIL")
        self.assertDim(g(max_consec_drops=1, isolated_peak_drops=1), "availability", "WARNING")

    def test_ai_status(self):
        self.assertDim(g(ai_geo_blocks=1), "ai_status", "FAIL")
        self.assertDim(g(ai_waf_html=1), "ai_status", "WARNING")
        self.assertDim(g(ai_waf_html=2), "ai_status", "FAIL")
        self.assertDim(g(ai_gemini_fails=1), "ai_status", "FAIL")
        self.assertDim(g(ai_429_warns=2), "ai_status", "WARNING")
        self.assertDim(g(github_403_warns=3), "ai_status", "WARNING")

    def test_ai_isolated_other_fails_are_warning_not_fail(self):
        # 3 stray AI failures out of 1000 (99.7% valid) must not disqualify the node
        self.assertDim(g(ai_total=1000, ai_ok=997, ai_other_fails=3), "ai_status", "WARNING")
        self.assertDim(g(ai_total=1000, ai_ok=970, ai_other_fails=30), "ai_status", "FAIL")

    def test_ip_stability(self):
        self.assertDim(g(flaps=1), "ip_stability", "FAIL")
        self.assertDim(g(countries=["JP", "HK"]), "ip_stability", "FAIL")
        self.assertDim(g(countries=["HK"]), "ip_stability", "FAIL")
        self.assertDim(g(forbidden_hits=1), "ip_stability", "FAIL")
        self.assertDim(g(unique_ips=3), "ip_stability", "WARNING")
        self.assertDim(g(unique_ips=4), "ip_stability", "FAIL")
        self.assertDim(g(country_shifts=1), "ip_stability", "FAIL")
        self.assertDim(g(rule_splits=1), "ip_stability", "WARNING")

    def test_streaming(self):
        self.assertDim(g(slow_ok=46), "streaming", "WARNING")  # 95.8% non-peak
        self.assertDim(g(slow_ok=46, slow_peak_fails=1), "streaming", "FAIL")
        self.assertDim(g(slow_ok=44), "streaming", "FAIL")  # 91.7%
        self.assertDim(g(slow_60s_cutoffs=2), "streaming", "FAIL")
        self.assertDim(g(idle_total=10, idle_ok=9), "streaming", "WARNING")
        self.assertDim(g(idle_total=24, idle_ok=22), "streaming", "FAIL")

    def test_latency_speed(self):
        self.assertDim(g(peak_p95_ms=1200.0), "latency_speed", "WARNING")
        self.assertDim(g(peak_p95_ms=1900.0), "latency_speed", "FAIL")
        self.assertDim(g(peak_p50_ms=460.0), "latency_speed", "WARNING")
        self.assertDim(g(peak_p50_ms=150.0, peak_p95_ms=600.0), "latency_speed", "WARNING")  # jitter 450
        self.assertDim(g(peak_speed_median_mbps=16.0), "latency_speed", "WARNING")  # 2 MB/s
        self.assertDim(g(peak_speed_median_mbps=4.0), "latency_speed", "FAIL")  # 0.5 MB/s
        self.assertDim(g(peak_speed_median_mbps=None, overall_speed_median_mbps=None, speed_total=2, speed_ok=0),
                       "latency_speed", "FAIL")

    def test_no_samples_is_na_and_preliminary(self):
        r = pm.grade({"active_hours": 0, "peak_windows": 0}, CFG)
        self.assertEqual(r["verdict"], "PRELIMINARY")
        self.assertEqual(r["raw_verdict"], "PASS")
        for dim in r["dimensions"].values():
            self.assertEqual(dim["level"], "N/A")


# ---------------------------------------------------------------------------
# 3. Network layer (mocked subprocess / sockets)
# ---------------------------------------------------------------------------


class TestRunCurl(unittest.TestCase):
    def _call(self, proxy, out=b"204|text/plain|0.120|0.200|0.250|0|0", rc=0, cancelled=False, **kw):
        captured = {}

        def fake_run(cmd, stdin_bytes, timeout):
            captured["cmd"] = list(cmd)
            captured["stdin"] = stdin_bytes
            captured["timeout"] = timeout
            return rc, out, cancelled

        with mock.patch.object(pm, "resolve_curl_bin", return_value="curl.exe"), \
                mock.patch.object(pm, "_run_subprocess", side_effect=fake_run):
            res = pm.run_curl("https://cp.cloudflare.com/generate_204", proxy, **kw)
        return res, captured

    def test_proxy_credentials_never_on_argv(self):
        res, cap = self._call(PROXY_WITH_CREDS)
        joined = " ".join(cap["cmd"])
        self.assertNotIn(FAKE_PW, joined)
        self.assertNotIn("127.0.0.1:7890", joined)
        self.assertIn("-K", cap["cmd"])
        self.assertEqual(cap["cmd"][cap["cmd"].index("-K") + 1], "-")
        self.assertIn(f'proxy = "{PROXY_WITH_CREDS}"', cap["stdin"].decode("utf-8"))

    def test_metrics_parsing(self):
        res, _ = self._call("http://127.0.0.1:7890")
        self.assertEqual(res["http_code"], 204)
        self.assertEqual(res["content_type"], "text/plain")
        self.assertAlmostEqual(res["appconnect_ms"], 120.0)
        self.assertAlmostEqual(res["ttfb_ms"], 200.0)
        self.assertAlmostEqual(res["total_ms"], 250.0)
        self.assertEqual(res["curl_rc"], 0)

    def test_capture_body_sentinel(self):
        out = ("203.0.113.5" + pm.CURL_METRICS_SENTINEL + "200|text/plain|0.1|0.1|0.2|11|0").encode()
        res, cap = self._call(None, out=out, capture_body=True)
        self.assertEqual(res["body"], "203.0.113.5")
        self.assertEqual(res["bytes"], 11)
        self.assertNotIn("-K", cap["cmd"])  # no proxy => no stdin config

    def test_head_and_limit_rate(self):
        _, cap = self._call(None, method="HEAD", limit_rate="1K", max_time=145)
        self.assertIn("-I", cap["cmd"])
        self.assertEqual(cap["cmd"][cap["cmd"].index("--limit-rate") + 1], "1K")
        self.assertEqual(cap["cmd"][cap["cmd"].index("--max-time") + 1], "145")

    def test_curl_error_returncode_preserved(self):
        res, _ = self._call(None, out=b"000||0|0|5.0|0|28", rc=28)
        self.assertEqual(res["curl_rc"], 28)
        self.assertEqual(res["http_code"], 0)

    def test_socks5_uses_remote_dns(self):
        _, cap = self._call("socks5://127.0.0.1:7891")
        self.assertIn('proxy = "socks5h://127.0.0.1:7891"', cap["stdin"].decode())

    def test_cancelled_propagates(self):
        res, _ = self._call(None, out=b"", rc=-9, cancelled=True)
        self.assertTrue(res.get("cancelled"))

    def test_missing_curl(self):
        with mock.patch.object(pm, "resolve_curl_bin", return_value=None):
            res = pm.run_curl("https://x", None)
        self.assertEqual(res["curl_rc"], 127)

    def test_popen_kwargs_hide_console_on_windows(self):
        kw = pm._popen_kwargs()
        if sys.platform == "win32":
            self.assertTrue(kw.get("creationflags", 0) & 0x08000000)
        else:
            self.assertFalse(kw.get("creationflags", 0) & 0x08000000)

    def test_run_subprocess_real_process_roundtrip(self):
        # Local python process only (no network): verifies stdin/stdout plumbing.
        rc, out, cancelled = pm._run_subprocess(
            [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"],
            b"proxy = x\n",
            10,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(cancelled)
        self.assertEqual(out.strip(), b"PROXY = X")

    def test_run_subprocess_cancelled_by_stop_hook(self):
        prev = pm._ACTIVE_STOP_CHECK
        pm._ACTIVE_STOP_CHECK = lambda: True
        try:
            t0 = time.monotonic()
            rc, out, cancelled = pm._run_subprocess(
                [sys.executable, "-c", "import time; time.sleep(20)"], None, 30
            )
        finally:
            pm._ACTIVE_STOP_CHECK = prev
        self.assertTrue(cancelled)
        self.assertLess(time.monotonic() - t0, 10)


def resp(code=200, ct="application/json", body="", nbytes=0, total=150.0, rc=0):
    return {"http_code": code, "content_type": ct, "appconnect_ms": total / 2, "ttfb_ms": total * 0.8,
            "total_ms": total, "bytes": nbytes, "curl_rc": rc, "body": body}


class FakeCurl:
    """URL-routed fake for pm.run_curl."""

    def __init__(self, exit_seq=None, country="JP", org="AS2516 KDDI CORPORATION", ai_loc=None):
        self.calls: list[tuple[str, dict]] = []
        self.exit_seq = list(exit_seq or ["203.0.113.5"])
        self.country = country
        self.org = org
        self.ai_loc = ai_loc

    def _ip(self):
        return self.exit_seq.pop(0) if len(self.exit_seq) > 1 else self.exit_seq[0]

    def __call__(self, url, proxy, **kw):
        self.calls.append((url, kw))
        table = {
            "https://www.gstatic.com/generate_204": resp(204, ""),
            "https://cp.cloudflare.com/generate_204": resp(204, ""),
            "https://api.github.com/zen": resp(200, "text/plain"),
            "https://api.anthropic.com/v1/models": resp(401, "application/json"),
            "https://api.openai.com/v1/models": resp(401, "application/json"),
            "https://antigravity.google.com": resp(200, "text/html"),
            "https://generativelanguage.googleapis.com/v1beta/models": resp(403, "application/json"),
        }
        if url in table:
            return table[url]
        if url == pm.IPIFY_URL:
            return resp(200, "text/plain", body=self._ip())
        if url == pm.CF_TRACE_URL:
            return resp(200, "text/plain", body=f"ip={self.exit_seq[0]}\nloc={self.country}\ncolo=NRT\n")
        if url in pm.AI_TRACE_URLS:
            return resp(200, "text/plain", body=f"ip={self.exit_seq[0]}\nloc={self.ai_loc or self.country}\n")
        if url == pm.IPINFO_URL:
            return resp(200, "application/json",
                        body=json.dumps({"ip": self.exit_seq[0], "country": self.country, "org": self.org}))
        if url == pm.SPEED_TEST_URL:
            return resp(200, "application/octet-stream", nbytes=pm.SPEED_TEST_BYTES, total=2000.0)
        if url == pm.SLOW_STREAM_URL:
            return resp(200, "application/octet-stream", nbytes=pm.SLOW_STREAM_BYTES, total=110000.0)
        raise AssertionError(f"unexpected URL {url}")

    def urls(self):
        return [u for u, _ in self.calls]


class NoSleepMixin:
    def setUp(self):
        super().setUp()
        p1 = mock.patch.object(pm, "FLAP_DELAY_SEC", 0.0)
        p2 = mock.patch.object(pm, "DRIFT_FOLLOWUP_DELAY_SEC", 0.0)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)


class TestProbeRunners(NoSleepMixin, unittest.TestCase):
    def test_tick_probes_all_ok(self):
        fake = FakeCurl()
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            rows, cancelled = pm.run_tick_probes("http://127.0.0.1:7890")
        self.assertFalse(cancelled)
        self.assertEqual([r["target"] for r in rows], [t for t, _, _ in pm.PROBE_SPECS])
        self.assertTrue(all(r["verdict"] == "ok" for r in rows), rows)
        head_calls = [kw for u, kw in fake.calls if u == "https://antigravity.google.com"]
        self.assertEqual(head_calls[0]["method"], "HEAD")

    def test_tick_probes_cancelled_mid_flight(self):
        fake = FakeCurl()
        n = {"i": 0}

        def stop_after_three():
            return n["i"] >= 3

        def counting(url, proxy, **kw):
            n["i"] += 1
            return fake(url, proxy, **kw)

        prev = pm._ACTIVE_STOP_CHECK
        pm._ACTIVE_STOP_CHECK = stop_after_three
        try:
            with mock.patch.object(pm, "run_curl", side_effect=counting):
                rows, cancelled = pm.run_tick_probes(None)
        finally:
            pm._ACTIVE_STOP_CHECK = prev
        self.assertTrue(cancelled)
        self.assertLess(len(rows), len(pm.PROBE_SPECS))

    def test_ip_snapshot_flap_and_rule_split(self):
        fake = FakeCurl(exit_seq=["198.51.100.1", "198.51.100.2"], ai_loc="HK")
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            snap, cancelled = pm.run_ip_check(None, confirm_drift=False)
        self.assertFalse(cancelled)
        self.assertEqual(snap["flapped"], 1)
        self.assertEqual(snap["rule_split"], 1)
        self.assertEqual(snap["ai_loc"], "HK")
        self.assertEqual(snap["country"], "JP")
        self.assertEqual(snap["asn_org"], "AS2516 KDDI CORPORATION")

    def test_ipinfo_only_when_ip_changes(self):
        fake = FakeCurl()
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            pm.run_ip_check(None, last_ip="203.0.113.5", last_country="JP", last_asn="AS2516 X")
        self.assertNotIn(pm.IPINFO_URL, fake.urls())
        fake2 = FakeCurl(exit_seq=["203.0.113.9"])
        with mock.patch.object(pm, "run_curl", side_effect=fake2):
            pm.run_ip_check(None, last_ip="203.0.113.5", last_country="JP", last_asn="AS2516 X")
        self.assertIn(pm.IPINFO_URL, fake2.urls())

    def test_drift_confirmed_after_followup(self):
        fake = FakeCurl(country="US", org="AS13335 Cloudflare")
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            snap, _ = pm.run_ip_check(None, baseline_country="JP", baseline_asn="AS2516 KDDI")
        self.assertEqual(snap["anomaly"], "country_shift")
        self.assertEqual(fake.urls().count(pm.IPINFO_URL), 2)  # initial + forced follow-up

    def test_asn_shift_same_country(self):
        fake = FakeCurl(country="JP", org="AS9999 Other")
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            snap, _ = pm.run_ip_check(None, baseline_country="JP", baseline_asn="AS2516 KDDI")
        self.assertEqual(snap["anomaly"], "asn_shift")

    def test_drift_reverted_on_followup_is_not_flagged(self):
        state = {"n": 0}
        base = FakeCurl()

        def flaky(url, proxy, **kw):
            if url == pm.IPINFO_URL:
                state["n"] += 1
                c = "US" if state["n"] == 1 else "JP"
                return resp(200, body=json.dumps({"country": c, "org": "AS2516 KDDI"}))
            return base(url, proxy, **kw)

        with mock.patch.object(pm, "run_curl", side_effect=flaky):
            snap, _ = pm.run_ip_check(None, baseline_country="JP", baseline_asn="AS2516 KDDI")
        self.assertIsNone(snap["anomaly"])
        self.assertEqual(snap["country"], "JP")

    def test_already_drifted_skips_followup(self):
        fake = FakeCurl(country="US", org="AS13335 Cloudflare")
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            snap, _ = pm.run_ip_check(None, baseline_country="JP", baseline_asn="AS2516 KDDI",
                                      already_drifted=True)
        self.assertEqual(snap["anomaly"], "country_shift")
        self.assertEqual(fake.urls().count(pm.IPIFY_URL), 2)  # one snapshot only

    def test_slow_stream_verdicts(self):
        with mock.patch.object(pm, "run_curl", return_value=resp(200, nbytes=122880, total=110000.0)):
            self.assertEqual(pm.run_slow_stream_test(None)["ok"], 1)
        with mock.patch.object(pm, "run_curl", return_value=resp(200, nbytes=61440, total=60100.0, rc=18)):
            st = pm.run_slow_stream_test(None)
        self.assertEqual(st["ok"], 0)
        self.assertEqual(st["duration_s"], 60.1)
        self.assertIn("61440/122880", st["error"])

    def test_speed_test_mbps(self):
        with mock.patch.object(pm, "run_curl", return_value=resp(200, nbytes=pm.SPEED_TEST_BYTES, total=2000.0)):
            sp = pm.run_speed_test(None, trigger="startup")
        self.assertEqual(sp["ok"], 1)
        self.assertAlmostEqual(sp["mbps"], 41.943, places=2)
        with mock.patch.object(pm, "run_curl", return_value=resp(200, nbytes=5_000_000, total=60000.0, rc=28)):
            sp2 = pm.run_speed_test(None)
        self.assertEqual(sp2["ok"], 0)
        self.assertIsNone(sp2["mbps"])
        self.assertEqual(sp2["bytes"], 5_000_000)


# --- idle_65s tunnel fakes -------------------------------------------------


class FakeSock:
    """Minimal scripted socket: returns queued chunks on recv(); records sendall()."""

    def __init__(self, chunks=None, fail_after_sends=None, name="raw"):
        self.chunks = list(chunks or [])
        self.sent: list[bytes] = []
        self.closed = False
        self.fail_after_sends = fail_after_sends
        self.name = name

    def sendall(self, data):
        self.sent.append(bytes(data))

    def recv(self, n):
        if self.fail_after_sends is not None and len(self.sent) > self.fail_after_sends:
            raise ConnectionResetError("idle cutoff")
        if not self.chunks:
            return b""
        c = self.chunks.pop(0)
        if len(c) > n:
            self.chunks.insert(0, c[n:])
            c = c[:n]
        return c

    def settimeout(self, t):
        pass

    def close(self):
        self.closed = True


R204 = b"HTTP/1.1 204 No Content\r\nConnection: keep-alive\r\nContent-Length: 0\r\n\r\n"


class FakeCtx:
    def __init__(self, tls_sock):
        self.tls_sock = tls_sock
        self.wrapped = []

    def wrap_socket(self, sock, server_hostname=None):
        self.wrapped.append((sock, server_hostname))
        return self.tls_sock


class TestIdleTunnel(unittest.TestCase):
    def _run(self, proxy, raw_chunks, tls, idle_s=0):
        raw = FakeSock(raw_chunks)
        ctx = FakeCtx(tls)
        with mock.patch.object(pm.socket, "create_connection", return_value=raw) as cc, \
                mock.patch.object(pm.ssl, "create_default_context", return_value=ctx):
            res = pm.idle_tunnel_test(proxy, "cp.cloudflare.com", 443, idle_s)
        return res, raw, ctx, cc

    def test_http_connect_two_requests_same_tls_socket(self):
        tls = FakeSock([R204, R204], name="tls")
        res, raw, ctx, cc = self._run(PROXY_WITH_CREDS,
                                      [b"HTTP/1.1 200 Connection established\r\n\r\n"], tls)
        self.assertTrue(res["ok"], res)
        cc.assert_called_once()
        self.assertEqual(cc.call_args[0][0], ("127.0.0.1", 7890))
        connect = raw.sent[0].decode()
        self.assertTrue(connect.startswith("CONNECT cp.cloudflare.com:443 HTTP/1.1"))
        token = base64.b64encode(f"alice:{FAKE_PW}".encode()).decode()
        self.assertIn(f"Proxy-Authorization: Basic {token}", connect)
        self.assertEqual(ctx.wrapped[0], (raw, "cp.cloudflare.com"))
        self.assertEqual(len(tls.sent), 2)
        self.assertTrue(all(s.startswith(b"GET /generate_204 HTTP/1.1") for s in tls.sent))
        self.assertTrue(tls.closed and raw.closed)

    def test_idle_cutoff_detected(self):
        tls = FakeSock([R204], fail_after_sends=1, name="tls")
        res, *_ = self._run("http://127.0.0.1:7890", [b"HTTP/1.1 200 OK\r\n\r\n"], tls)
        self.assertFalse(res["ok"])
        self.assertIn("ConnectionResetError", res["error"])

    def test_connect_rejected(self):
        tls = FakeSock([R204, R204])
        res, *_ = self._run(PROXY_WITH_CREDS, [b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n"], tls)
        self.assertFalse(res["ok"])
        self.assertIn("407", res["error"])
        self.assertNotIn(FAKE_PW, res["error"])

    def test_first_request_connection_close(self):
        tls = FakeSock([b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"])
        res, *_ = self._run("http://127.0.0.1:7890", [b"HTTP/1.1 200 OK\r\n\r\n"], tls)
        self.assertFalse(res["ok"])

    def test_socks5_handshake(self):
        tls = FakeSock([R204, R204])
        raw_chunks = [b"\x05\x00", b"\x05\x00\x00\x01", b"\x7f\x00\x00\x01\x1f\x90"]
        res, raw, *_ = self._run("socks5h://127.0.0.1:7891", raw_chunks, tls)
        self.assertTrue(res["ok"], res)
        self.assertEqual(raw.sent[0], b"\x05\x01\x00")
        host = b"cp.cloudflare.com"
        self.assertEqual(raw.sent[1], b"\x05\x01\x00\x03" + bytes([len(host)]) + host + b"\x01\xbb")

    def test_cancelled_during_idle(self):
        tls = FakeSock([R204, R204])
        prev = pm._ACTIVE_STOP_CHECK
        pm._ACTIVE_STOP_CHECK = lambda: True
        try:
            res, *_ = self._run("http://127.0.0.1:7890", [b"HTTP/1.1 200 OK\r\n\r\n"], tls, idle_s=65)
        finally:
            pm._ACTIVE_STOP_CHECK = prev
        self.assertTrue(res.get("cancelled"))
        self.assertEqual(len(tls.sent), 1)

    def test_unsupported_scheme_is_skipped_not_failed(self):
        with mock.patch.object(pm.socket, "create_connection", return_value=FakeSock()):
            res = pm.idle_tunnel_test("socks4://127.0.0.1:1080", "cp.cloudflare.com", 443, 0)
        self.assertTrue(res.get("skipped"), res)


# ---------------------------------------------------------------------------
# 4. SQLite: schema, RO access, concurrency
# ---------------------------------------------------------------------------


class TestDatabase(StateDirCase):
    def test_schema_pragmas_and_single_active_index(self):
        conn = self.db()
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            seed_run(conn, "a", 1000.0, 1, stop_reason="active", ip_every=0, slow_every=0, idle_every=0)
            with self.assertRaises(sqlite3.IntegrityError):
                seed_run(conn, "b", 2000.0, 1, stop_reason="active", ip_every=0, slow_every=0, idle_every=0)
        finally:
            conn.close()

    def test_ro_connection_rejects_writes(self):
        self.db().close()
        ro = pm.connect_db_ro(self.db_path)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("INSERT INTO sources(name, created_at, updated_at) VALUES ('x', 0, 0)")
        finally:
            ro.close()

    def test_read_commands_never_create_db(self):
        for args in (["report"], ["compare"], ["status"], ["sources"], ["runs"]):
            with self.subTest(args=args):
                self.cli(*args)
                self.assertFalse(self.db_path.exists(), args)

    def test_report_while_writer_holds_open_transaction(self):
        conn = self.db()
        seed_run(conn, "ele/美高专3", local_ts(2026, 12, 10, 18), 12)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO sources(name, group_name, created_at, updated_at) VALUES ('pending', 'pending', 0, 0)")
        try:
            t0 = time.monotonic()
            rc, data, _ = self.cli("report", "ele/美高专3")
            self.assertEqual(rc, 0)
            self.assertLess(time.monotonic() - t0, 4.0)  # not blocked by writer
            rc2, data2, _ = self.cli("sources")
            self.assertNotIn("pending", [s["name"] for s in data2["sources"]])  # uncommitted invisible
        finally:
            conn.execute("COMMIT")
            conn.close()
        rc3, data3, _ = self.cli("sources")
        self.assertIn("pending", [s["name"] for s in data3["sources"]])

    def test_group_matching_does_not_use_like_wildcards(self):
        conn = self.db()
        seed_run(conn, "a_b/x", 1000.0, 2, ip_every=0)
        seed_run(conn, "aXb/y", 3000.0, 2, ip_every=0)
        seed_run(conn, "a%/z", 5000.0, 2, ip_every=0)
        ro = pm.connect_db_ro(self.db_path)
        try:
            kind, rows = pm.resolve_source_targets(ro, "a_b")
            self.assertEqual((kind, [r["name"] for r in rows]), ("group", ["a_b/x"]))
            kind, rows = pm.resolve_source_targets(ro, "a%")
            self.assertEqual([r["name"] for r in rows], ["a%/z"])
            self.assertEqual(pm.resolve_source_targets(ro, "a")[0], "none")
        finally:
            ro.close()
            conn.close()

    def test_exact_name_beats_group_prefix(self):
        conn = self.db()
        seed_run(conn, "ele", 1000.0, 2, ip_every=0)
        seed_run(conn, "ele/美高专3", 3000.0, 2, ip_every=0)
        conn.close()
        ro = pm.connect_db_ro(self.db_path)
        try:
            kind, rows = pm.resolve_source_targets(ro, "ele")
            self.assertEqual((kind, [r["name"] for r in rows]), ("exact", ["ele"]))
            kind, rows = pm.resolve_source_targets(ro, "ele/美高专3")
            self.assertEqual(kind, "exact")
        finally:
            ro.close()


# ---------------------------------------------------------------------------
# 5. Reports, compare, sources, runs
# ---------------------------------------------------------------------------

T0 = local_ts(2026, 12, 10, 18, 0)
GOOD_SPEEDS = ((0, 40.0, "startup"), (36, 40.0, "scheduled"), (252, 40.0, "scheduled"), (324, 40.0, "scheduled"))


class TestReport(StateDirCase):
    def seed_good(self, name="ele/美高专3", start=T0, n=360, **kw):
        conn = self.db()
        try:
            return seed_run(conn, name, start, n, speeds=GOOD_SPEEDS, **kw)
        finally:
            conn.close()

    def test_full_coverage_pass(self):
        self.seed_good()
        rc, data, _ = self.cli("report", "ele/美高专3")
        self.assertEqual(rc, 0)
        rep = data["report"]
        self.assertEqual(rep["active_hours"], 30.0)
        self.assertEqual(rep["peak_windows"], 2)
        self.assertEqual(rep["grade"]["verdict"], "PASS", rep["grade"]["reasons"])
        self.assertEqual(rep["peak"]["speed"]["n"], 2)
        self.assertEqual(len(rep["daily_trend"]), 2)

    def test_json_keeps_chinese_literal_and_text_renders(self):
        self.seed_good(n=24)
        _, _, raw = self.cli("report", "ele/美高专3")
        self.assertIn("美高专3", raw)
        self.assertNotIn("\\u", raw)
        rc, _, text = self.cli("report", "ele/美高专3", json_out=False)
        self.assertEqual(rc, 0)
        self.assertIn("=== Proxy Monitor Report: ele/美高专3", text)
        self.assertIn("PRELIMINARY", text)

    def test_single_transit_outage_does_not_fail_ai_dimension(self):
        down = {t: (0, "", 28) for t in DEFAULT_PROBES}
        self.seed_good(probe_fn=lambda i, ts: down if i == 100 else None)
        _, data, _ = self.cli("report", "ele/美高专3")
        dims = data["report"]["grade"]["dimensions"]
        self.assertEqual(dims["availability"]["level"], "WARNING")
        self.assertNotEqual(dims["ai_status"]["level"], "FAIL", dims["ai_status"])
        self.assertEqual(data["report"]["grade"]["verdict"], "WARNING")

    def test_two_consecutive_drops_fail_and_incident(self):
        down = {t: (0, "", 7) for t in DEFAULT_PROBES}
        self.seed_good(probe_fn=lambda i, ts: down if i in (50, 51) else None)
        _, data, _ = self.cli("report", "ele/美高专3")
        rep = data["report"]
        self.assertEqual(rep["stats"]["max_consec_drops"], 2)
        self.assertEqual(rep["grade"]["verdict"], "FAIL")
        self.assertEqual(len(rep["incidents"]), 1)
        self.assertEqual(rep["incidents"][0]["ticks"], 2)

    def test_geo_block_is_hard_fail(self):
        self.seed_good(probe_fn=lambda i, ts: {"anthropic": (403, "application/json", 0)} if i == 10 else None)
        _, data, _ = self.cli("report", "ele/美高专3")
        self.assertEqual(data["report"]["grade"]["dimensions"]["ai_status"]["level"], "FAIL")
        self.assertEqual(data["report"]["stats"]["ai_geo_blocks"], 1)

    def test_drop_streak_resets_across_runs(self):
        conn = self.db()
        down = {t: (0, "", 7) for t in DEFAULT_PROBES}
        seed_run(conn, "a", T0, 10, probe_fn=lambda i, ts: down if i == 9 else None)
        seed_run(conn, "a", T0 + 7200, 10, probe_fn=lambda i, ts: down if i == 0 else None)
        conn.close()
        _, data, _ = self.cli("report", "a")
        self.assertEqual(data["report"]["stats"]["max_consec_drops"], 1)

    def test_group_rollup_with_multi_country_nodes(self):
        conn = self.db()
        seed_run(conn, "ele/美高专3", T0, 20, ip_fn=lambda i, ts: ("198.51.100.7", "US", "AS701 Verizon"))
        seed_run(conn, "ele/日本1", T0 + 7200, 20)
        seed_run(conn, "bob/tw", T0, 20, ip_fn=lambda i, ts: ("192.0.2.1", "TW", "AS3462 HiNet"))
        conn.close()
        rc, data, _ = self.cli("report", "ele")
        self.assertEqual(rc, 0)
        self.assertEqual(data["kind"], "group")
        self.assertEqual(sorted(n["source"] for n in data["nodes"]), ["ele/日本1", "ele/美高专3"])
        self.assertNotEqual(data["report"]["grade"]["dimensions"]["ip_stability"]["level"], "FAIL",
                            data["report"]["grade"]["dimensions"]["ip_stability"])
        rc, _, text = self.cli("report", "ele", json_out=False)
        self.assertIn("Per-Node Breakdown", text)

    def test_daily_ip_rotation_over_days_is_not_too_many_ips(self):
        conn = self.db()
        for day in range(4):
            ip = f"203.0.113.{10 + day}"
            seed_run(conn, "rot", T0 + day * 86400, 12, ip_fn=lambda i, ts, ip=ip: (ip, "JP", "AS2516 KDDI"))
        conn.close()
        _, data, _ = self.cli("report", "rot")
        st = data["report"]["stats"]
        self.assertEqual(st["unique_ips"], 1)
        self.assertEqual(st["unique_ips_total"], 4)
        self.assertEqual(data["report"]["grade"]["dimensions"]["ip_stability"]["level"], "PASS")

    def test_drift_events_collapse_consecutive_checks(self):
        conn = self.db()
        seed_run(conn, "a", T0, 30,
                 ip_fn=lambda i, ts: DEFAULT_EXIT if i < 15 else ("198.51.100.7", "HK", "AS4134 Chinanet"),
                 anomaly_fn=lambda i, ts: None if i < 15 else "country_shift")
        conn.close()
        _, data, _ = self.cli("report", "a")
        events = data["report"]["drift_events"]
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["count"], 5)
        self.assertIn("⚠ EXIT DRIFT", events[0]["warning"])
        self.assertIn("JP/AS2516 → HK/AS4134", events[0]["warning"])

    def test_windows_last_active_last_run_peak_only(self):
        rid, _ = self.seed_good(n=72)  # 6h from 18:00 → 23:55
        conn = self.db()
        seed_run(conn, "ele/美高专3", T0 + 3 * 86400, 24)  # 2h, 3 days later
        conn.close()
        with mock.patch.object(pm, "now_utc", return_value=T0 + 3 * 86400 + 2 * 3600):
            _, d_last, _ = self.cli("report", "ele/美高专3", "--last", "24h")
        self.assertEqual(d_last["report"]["active_hours"], 2.0)
        _, d_act, _ = self.cli("report", "ele/美高专3", "--active-last", "3h")
        self.assertEqual(d_act["report"]["active_hours"], 3.0)
        _, d_run, _ = self.cli("report", "--run", str(rid))
        self.assertEqual(d_run["kind"], "run")
        self.assertEqual(d_run["report"]["active_hours"], 6.0)
        _, d_pk, _ = self.cli("report", "ele/美高专3", "--peak-only")
        self.assertEqual(d_pk["report"]["active_hours"], 3.5)  # 20:00–23:30 = 42 ticks
        rc, _, _ = self.cli("report", "ele/美高专3", "--last", "bogus")
        self.assertEqual(rc, 2)

    def test_by_ip_breakdown(self):
        self.seed_good(n=24)
        _, data, _ = self.cli("report", "ele/美高专3", "--by-ip")
        self.assertEqual([r["ip"] for r in data["report"]["by_ip"]], ["203.0.113.5"])

    def test_report_missing_source(self):
        self.seed_good(n=2)
        rc, data, _ = self.cli("report", "nope")
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_check_runs_do_not_count_active_hours(self):
        conn = self.db()
        seed_run(conn, "a", T0, 5, kind="check")
        conn.close()
        _, data, _ = self.cli("report", "a")
        self.assertEqual(data["report"]["active_hours"], 0.0)

    def test_compare_leaderboard_and_winner(self):
        conn = self.db()
        seed_run(conn, "ele/美高专3", T0, 360, speeds=GOOD_SPEEDS)
        seed_run(conn, "ele/日本1", T0, 360, speeds=GOOD_SPEEDS,
                 ip_fn=lambda i, ts: (f"203.0.113.{i % 7}", "JP", "AS2516 KDDI"))  # 7 IPs → FAIL
        seed_run(conn, "bob/tw", T0, 24)
        conn.close()
        rc, data, _ = self.cli("compare", "ele/美高专3", "ele/日本1", "bob/tw")
        self.assertEqual(rc, 0)
        order = [r["source"] for r in data["leaderboard"]]
        self.assertEqual(order[0], "ele/美高专3")
        self.assertEqual(order[-1], "ele/日本1")
        self.assertEqual(data["winner"], "ele/美高专3")
        self.assertTrue(any("bob/tw: PRELIMINARY" in c for c in data["caveats"]))
        _, grp, _ = self.cli("compare", "ele")
        self.assertEqual(sorted(r["source"] for r in grp["leaderboard"]), ["ele/日本1", "ele/美高专3"])
        rc, _, text = self.cli("compare", json_out=False)
        self.assertIn("Winner: ele/美高专3", text)

    def test_compare_all_fail_has_no_winner(self):
        conn = self.db()
        seed_run(conn, "a", T0, 360, probe_fn=lambda i, ts: {"openai": (403, "text/html", 0)})
        conn.close()
        _, data, _ = self.cli("compare", "a")
        self.assertIsNone(data["winner"])

    def test_sources_and_runs_listing(self):
        conn = self.db()
        rid, _ = seed_run(conn, "ele/美高专3", T0, 24,
                          anomaly_fn=lambda i, ts: "asn_shift" if i == 21 else None)
        conn.close()
        _, s, _ = self.cli("sources")
        self.assertEqual(s["sources"][0]["name"], "ele/美高专3")
        self.assertEqual(s["sources"][0]["active_hours"], 2.0)
        self.assertEqual(s["sources"][0]["drift_count"], 1)
        _, r, _ = self.cli("runs", "--source", "ele")
        self.assertEqual(r["runs"][0]["id"], rid)
        self.assertTrue(r["runs"][0]["has_drift"])
        rc, _, text = self.cli("sources", json_out=False)
        self.assertIn("ele/美高专3", text)
        rc, _, _ = self.cli("runs", "--source", "zzz")
        self.assertEqual(rc, 1)


# ---------------------------------------------------------------------------
# 6. Mutations: reassign / prune
# ---------------------------------------------------------------------------


class TestReassignPrune(StateDirCase):
    def _probe_fk_consistent(self, conn):
        bad = conn.execute(
            "SELECT COUNT(*) FROM probes p JOIN ticks t ON t.id = p.tick_id WHERE p.run_id != t.run_id"
        ).fetchone()[0]
        self.assertEqual(bad, 0)

    def test_reassign_whole_run_refreshes_anomaly(self):
        conn = self.db()
        seed_run(conn, "a", T0, 12)  # baseline JP
        rid, _ = seed_run(conn, "a", T0 + 7200, 12,
                          ip_fn=lambda i, ts: ("198.51.100.7", "US", "AS701 Verizon"),
                          anomaly_fn=lambda i, ts: "country_shift")
        conn.close()
        rc, data, _ = self.cli("reassign", "--run", str(rid), "--to", "a/美国1")
        self.assertEqual(rc, 0, data)
        conn = self.db()
        try:
            row = conn.execute("SELECT s.name, s.baseline_country FROM runs r JOIN sources s ON s.id=r.source_id "
                               "WHERE r.id=?", (rid,)).fetchone()
            self.assertEqual(tuple(row), ("a/美国1", "US"))
            n_anom = conn.execute("SELECT COUNT(*) FROM ip_checks WHERE run_id=? AND anomaly IS NOT NULL",
                                  (rid,)).fetchone()[0]
            self.assertEqual(n_anom, 0)
        finally:
            conn.close()

    def test_reassign_refuses_active_run(self):
        conn = self.db()
        rid, _ = seed_run(conn, "a", T0, 3, stop_reason="active", pid=os.getpid(),
                          pid_ct=pm.get_process_info(os.getpid())[1])
        conn.close()
        rc, data, _ = self.cli("reassign", "--run", str(rid), "--to", "b")
        self.assertEqual(rc, 2)
        rc, data, _ = self.cli("reassign", "--since", "2026-12-10T18:05", "--to", "b")
        self.assertEqual(rc, 2)
        self.assertIn("stop or switch first", data["message"])

    def test_reassign_since_splits_only_spanning_run(self):
        conn = self.db()
        rid_a, _ = seed_run(conn, "ele/美高专3", T0, 24)  # 18:00 → 19:55
        rid_b, sid_b = seed_run(conn, "bob/tw", T0 + 3 * 3600, 12)  # later run, different source
        rid_a2, sid_a = seed_run(conn, "ele/美高专3", T0 + 6 * 3600, 12)  # later resume of same source
        conn.close()
        since = T0 + 12 * 300 - 1
        rc, data, out = self.cli("reassign", "--since", str(int(since)), "--to", "ele/日本1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(data["split_runs"]), 1)
        self.assertEqual(data["reassigned_runs"], [])
        new_rid = data["split_runs"][0]["new_run_id"]
        self.assertEqual(data["split_runs"][0]["moved"]["ticks"], 12)
        conn = self.db()
        try:
            old = conn.execute("SELECT * FROM runs WHERE id=?", (rid_a,)).fetchone()
            self.assertEqual(old["ended_at"], int(since))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ticks WHERE run_id=?", (rid_a,)).fetchone()[0], 12)
            self.assertEqual(conn.execute("SELECT MAX(ts) FROM ticks WHERE run_id=?", (rid_a,)).fetchone()[0],
                             T0 + 11 * 300)
            new = conn.execute("SELECT r.*, s.name AS sname FROM runs r JOIN sources s ON s.id=r.source_id "
                               "WHERE r.id=?", (new_rid,)).fetchone()
            self.assertEqual(new["sname"], "ele/日本1")
            self.assertEqual(new["split_from_run_id"], rid_a)
            seqs = [r[0] for r in conn.execute(
                "SELECT seq_in_run FROM ticks WHERE run_id=? ORDER BY ts", (new_rid,))]
            self.assertEqual(seqs, list(range(1, 13)))
            self.assertEqual(conn.execute("SELECT sleep_gap_sec FROM ticks WHERE run_id=? AND seq_in_run=1",
                                          (new_rid,)).fetchone()[0], 0)
            self._probe_fk_consistent(conn)
            for tbl in ("ip_checks", "stream_tests"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE run_id=? AND ts>=?",
                                              (rid_a, since)).fetchone()[0], 0, tbl)
            # Later runs untouched
            self.assertEqual(conn.execute("SELECT source_id FROM runs WHERE id=?", (rid_b,)).fetchone()[0], sid_b)
            self.assertEqual(conn.execute("SELECT source_id FROM runs WHERE id=?", (rid_a2,)).fetchone()[0], sid_a)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ticks WHERE run_id=?", (rid_a2,)).fetchone()[0], 12)
        finally:
            conn.close()

    def test_reassign_since_in_gap_between_runs_errors(self):
        conn = self.db()
        seed_run(conn, "a", T0, 12)
        seed_run(conn, "b", T0 + 5 * 3600, 12)
        conn.close()
        rc, data, _ = self.cli("reassign", "--since", str(int(T0 + 3 * 3600)), "--to", "c")
        self.assertEqual(rc, 1, data)
        conn = self.db()
        try:
            self.assertIsNone(conn.execute("SELECT 1 FROM sources WHERE name='c'").fetchone())
        finally:
            conn.close()

    def test_reassign_since_rolls_back_atomically_on_error(self):
        conn = self.db()
        rid, _ = seed_run(conn, "a", T0, 24)
        conn.close()
        before = self._snapshot()
        with mock.patch.object(pm, "_refresh_moved_ip_anomalies", side_effect=sqlite3.OperationalError("boom")):
            rc, data, _ = self.cli("reassign", "--since", str(int(T0 + 3600)), "--to", "z")
        self.assertEqual(rc, 1)
        self.assertEqual(self._snapshot(), before)

    def _snapshot(self):
        conn = self.db()
        try:
            return {
                t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id").fetchall()]
                for t in ("sources", "runs", "ticks", "probes", "ip_checks", "stream_tests", "speed_tests")
            }
        finally:
            conn.close()

    def test_reassign_requires_exactly_one_mode_and_valid_dest(self):
        rc, _, _ = self.cli("reassign", "--to", "x")
        self.assertEqual(rc, 2)
        conn = self.db()
        rid, _ = seed_run(conn, "a", T0, 2, ip_every=0)
        conn.close()
        rc, _, _ = self.cli("reassign", "--run", str(rid), "--to", "bad//name")
        self.assertEqual(rc, 2)

    def test_prune_exclude_and_purge_cascade(self):
        conn = self.db()
        r1, _ = seed_run(conn, "a", T0, 12)
        r2, _ = seed_run(conn, "a", T0 + 7200, 12)
        conn.close()
        rc, data, _ = self.cli("prune", "--run", str(r1))
        self.assertEqual((rc, data["action"]), (0, "excluded"))
        _, rep, _ = self.cli("report", "a")
        self.assertEqual(rep["report"]["active_hours"], 1.0)
        rc, data, _ = self.cli("prune", "--run", str(r2), "--purge")
        self.assertEqual((rc, data["action"]), (0, "purged"))
        conn = self.db()
        try:
            for tbl in ("ticks", "probes", "ip_checks", "stream_tests"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE run_id=?", (r2,)).fetchone()[0], 0)
        finally:
            conn.close()
        rc, _, _ = self.cli("prune", "--run", "9999")
        self.assertEqual(rc, 1)


# ---------------------------------------------------------------------------
# 7. Speed-test dedup & bandwidth caps
# ---------------------------------------------------------------------------


class TestSpeedDedup(StateDirCase):
    def setUp(self):
        super().setUp()
        self.tz = pm.parse_timezone("+08:00")[0]
        self.conn = self.db()
        self.rid, self.sid = seed_run(self.conn, "a", local_ts(2026, 12, 10, 0, 5), 1,
                                      ip_every=0, slow_every=0, idle_every=0)

    def tearDown(self):
        self.conn.close()
        super().tearDown()

    def add_speed(self, ts, trigger="scheduled", ok=1, nbytes=pm.SPEED_TEST_BYTES, rid=None):
        self.conn.execute(
            "INSERT INTO speed_tests(run_id, ts, is_peak, trigger, bytes, duration_s, mbps, ok, error) "
            "VALUES (?,?,0,?,?,2.0,40.0,?,NULL)",
            (rid or self.rid, ts, trigger, nbytes, ok),
        )

    def test_startup_dedup_12h_or_same_day(self):
        now = local_ts(2026, 12, 10, 22, 0)
        self.assertTrue(pm.should_run_startup_speed(self.conn, self.sid, now, CFG, self.tz)[0])
        self.add_speed(local_ts(2026, 12, 10, 8, 0), "startup")  # 14h ago but same local day
        self.assertFalse(pm.should_run_startup_speed(self.conn, self.sid, now, CFG, self.tz)[0])
        # Next day 09:00: >12h and different day → allowed
        self.assertTrue(pm.should_run_startup_speed(self.conn, self.sid, local_ts(2026, 12, 11, 9), CFG, self.tz)[0])
        # Failed test doesn't count as done
        self.add_speed(local_ts(2026, 12, 11, 8, 0), "startup", ok=0, nbytes=0)
        self.assertTrue(pm.should_run_startup_speed(self.conn, self.sid, local_ts(2026, 12, 11, 9), CFG, self.tz)[0])

    def test_startup_disabled_when_speed_hours_empty(self):
        ok, note = pm.should_run_startup_speed(self.conn, self.sid, local_ts(2026, 12, 10, 9), dict(CFG, speed_hours=[]), self.tz)
        self.assertFalse(ok)
        self.assertIn("disabled", note)

    def test_scheduled_slots(self):
        ok, note = pm.should_run_scheduled_speed(self.conn, self.sid, local_ts(2026, 12, 10, 21, 5), CFG, self.tz)
        self.assertTrue(ok)
        self.assertIn("21:00", note)
        self.assertFalse(pm.should_run_scheduled_speed(self.conn, self.sid, local_ts(2026, 12, 10, 21, 25), CFG, self.tz)[0])
        self.assertTrue(pm.should_run_scheduled_speed(self.conn, self.sid, local_ts(2026, 12, 10, 20, 40), CFG, self.tz)[0])
        self.add_speed(local_ts(2026, 12, 10, 21, 2))
        self.assertFalse(pm.should_run_scheduled_speed(self.conn, self.sid, local_ts(2026, 12, 10, 21, 10), CFG, self.tz)[0])
        # Next day same slot allowed
        self.assertTrue(pm.should_run_scheduled_speed(self.conn, self.sid, local_ts(2026, 12, 11, 21, 0), CFG, self.tz)[0])

    def test_scheduled_dedup_is_per_source(self):
        rid_b, sid_b = seed_run(self.conn, "b", local_ts(2026, 12, 10, 1), 1, ip_every=0, slow_every=0, idle_every=0)
        self.add_speed(local_ts(2026, 12, 10, 15, 1), rid=rid_b)
        self.assertTrue(pm.should_run_scheduled_speed(self.conn, self.sid, local_ts(2026, 12, 10, 15, 5), CFG, self.tz)[0])
        self.assertFalse(pm.should_run_scheduled_speed(self.conn, sid_b, local_ts(2026, 12, 10, 15, 5), CFG, self.tz)[0])

    def test_per_source_and_global_caps(self):
        now = local_ts(2026, 12, 10, 15, 0)
        for h in (9, 10, 11, 12):
            self.add_speed(local_ts(2026, 12, 10, h), "manual")  # 40 MiB on source a
        ok, note = pm.should_run_scheduled_speed(self.conn, self.sid, now, CFG, self.tz)
        self.assertFalse(ok)
        self.assertIn("per-source", note)
        rid_b, sid_b = seed_run(self.conn, "b", local_ts(2026, 12, 10, 1), 1, ip_every=0, slow_every=0, idle_every=0)
        self.assertTrue(pm.should_run_scheduled_speed(self.conn, sid_b, now, CFG, self.tz)[0])
        rid_c, _ = seed_run(self.conn, "c", local_ts(2026, 12, 10, 1), 1, ip_every=0, slow_every=0, idle_every=0)
        for h in range(1, 7):
            self.add_speed(local_ts(2026, 12, 10, h), "manual", rid=rid_c)  # +60 MiB → global 100 MiB
        ok, note = pm.should_run_scheduled_speed(self.conn, sid_b, now, CFG, self.tz)
        self.assertFalse(ok)
        self.assertIn("global", note)
        # Yesterday's bytes do not count today
        self.assertTrue(pm.check_bandwidth_cap(self.conn, self.sid, local_ts(2026, 12, 11, 15), CFG, self.tz)[0])

    def test_daily_bytes_local_day_boundary(self):
        self.add_speed(local_ts(2026, 12, 10, 23, 59))
        self.add_speed(local_ts(2026, 12, 11, 0, 1))
        self.assertEqual(pm.daily_bytes_used(self.conn, local_ts(2026, 12, 11, 12), self.tz), pm.SPEED_TEST_BYTES)


# ---------------------------------------------------------------------------
# 8. Daemon core (foreground, mocked network) & lifecycle commands
# ---------------------------------------------------------------------------


class TestDaemonCore(NoSleepMixin, StateDirCase):
    NOW = local_ts(2026, 12, 10, 13, 0)  # not near speed slots

    def run_daemon(self, name="ele/美高专3", proxy=PROXY_WITH_CREDS, fake=None, **kw):
        fake = fake or FakeCurl()
        with mock.patch.object(pm, "run_curl", side_effect=fake), \
                mock.patch.object(pm, "idle_tunnel_test", return_value={"ok": True, "duration_s": 66.0, "error": None}), \
                mock.patch.object(pm, "now_utc", return_value=self.NOW):
            rc = pm._run_daemon_core(self.state, name, proxy, CFG, max_ticks=kw.pop("max_ticks", 1), **kw)
        return rc, fake

    def test_single_tick_lifecycle_and_redaction(self):
        rc, fake = self.run_daemon()
        self.assertEqual(rc, 0)
        conn = self.db()
        try:
            run = conn.execute("SELECT * FROM runs").fetchone()
            self.assertEqual(run["stop_reason"], "stopped")
            self.assertEqual(run["proxy_redacted"], "http://127.0.0.1:7890")
            self.assertIsNotNone(run["ended_at"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ticks").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probes").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ip_checks").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT trigger FROM speed_tests").fetchone()[0], "startup")
            src = conn.execute("SELECT * FROM sources").fetchone()
            self.assertEqual((src["name"], src["group_name"]), ("ele/美高专3", "ele"))
            self.assertEqual(src["baseline_country"], "JP")
        finally:
            conn.close()
        self.assertFalse((self.state / "monitor.pid").exists())
        self.assertFalse((self.state / "monitor.stop").exists())
        # Credentials never persisted anywhere on disk
        for f in self.state.iterdir():
            if f.is_file():
                self.assertNotIn(FAKE_PW.encode(), f.read_bytes(), f.name)

    def test_resume_new_run_and_startup_speed_dedup(self):
        self.run_daemon()
        self.run_daemon()
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM speed_tests").fetchone()[0], 1)
            rows = conn.execute("SELECT seq_in_run, sleep_gap_sec FROM ticks ORDER BY id").fetchall()
            self.assertEqual([tuple(r) for r in rows], [(1, 0), (1, 0)])
        finally:
            conn.close()

    def test_fresh_archives_old_source(self):
        self.run_daemon()
        self.run_daemon(fresh=True)
        conn = self.db()
        try:
            rows = conn.execute("SELECT name, archived FROM sources ORDER BY id").fetchall()
            self.assertEqual(rows[0]["archived"], 1)
            self.assertTrue(rows[0]["name"].startswith("ele/美高专3__archived_"))
            self.assertEqual((rows[1]["name"], rows[1]["archived"]), ("ele/美高专3", 0))
        finally:
            conn.close()
        _, s, _ = self.cli("sources")
        self.assertEqual([x["name"] for x in s["sources"]], ["ele/美高专3"])
        _, s_all, _ = self.cli("sources", "--all")
        self.assertEqual(len(s_all["sources"]), 2)

    def test_conflict_when_other_source_active(self):
        conn = self.db()
        seed_run(conn, "other", T0, 1, stop_reason="active", pid=os.getpid(),
                 pid_ct=pm.get_process_info(os.getpid())[1])
        conn.close()
        rc, _ = self.run_daemon()
        self.assertEqual(rc, pm.EXIT_CONFLICT)

    def test_stop_mid_tick_discards_inflight_probes(self):
        base = FakeCurl()
        n = {"i": 0}
        stop_file = self.state / "monitor.stop"

        def fake(url, proxy, **kw):
            n["i"] += 1
            if n["i"] == 3:
                stop_file.write_text("switched", encoding="utf-8")
            return base(url, proxy, **kw)

        rc, _ = self.run_daemon(fake=fake, max_ticks=5)
        self.assertEqual(rc, 0)
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ticks").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM probes").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT stop_reason FROM runs").fetchone()[0], "switched")
        finally:
            conn.close()
        self.assertFalse(stop_file.exists())


class TestLifecycle(StateDirCase):
    def test_crash_reconciliation_uses_last_heartbeat(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        conn = self.db()
        rid, _ = seed_run(conn, "a", T0, 6, stop_reason="active", pid=dead.pid, pid_ct="123")
        hb = conn.execute("SELECT last_heartbeat_at FROM runs WHERE id=?", (rid,)).fetchone()[0]
        conn.close()
        rc, data, _ = self.cli("status")
        self.assertEqual(rc, 0)
        self.assertFalse(data["daemon_alive"])
        self.assertEqual([r["run_id"] for r in data["reconciled_crashed"]], [rid])
        conn = self.db()
        try:
            row = conn.execute("SELECT stop_reason, ended_at FROM runs WHERE id=?", (rid,)).fetchone()
            self.assertEqual((row[0], row[1]), ("crashed", hb))
        finally:
            conn.close()

    def test_pid_reuse_guard(self):
        alive, ct = pm.get_process_info(os.getpid())
        self.assertTrue(alive)
        self.assertTrue(pm.is_pid_alive(os.getpid(), ct))
        if ct is not None:
            self.assertFalse(pm.is_pid_alive(os.getpid(), str(ct) + "1"))
        self.assertFalse(pm.is_pid_alive(None))
        self.assertFalse(pm.is_pid_alive(0))

    def test_unreaped_linux_process_has_exited(self):
        with mock.patch.object(pm, "sys", platform="linux"), \
                mock.patch.object(pm, "os"), mock.patch.object(pm, "Path") as path:
            path.return_value.read_text.return_value = "4242 (daemon) Z " + "0 " * 19
            self.assertFalse(pm.is_pid_alive(4242))

    def test_status_active_with_drift_warning(self):
        conn = self.db()
        seed_run(conn, "ele/美高专3", T0, 9, stop_reason="active", pid=os.getpid(),
                 pid_ct=pm.get_process_info(os.getpid())[1],
                 ip_fn=lambda i, ts: DEFAULT_EXIT if i < 6 else ("198.51.100.7", "HK", "AS4134 Chinanet"),
                 anomaly_fn=lambda i, ts: "country_shift" if i >= 6 else None)
        conn.close()
        rc, data, _ = self.cli("status")
        self.assertTrue(data["daemon_alive"])
        self.assertEqual(data["active_run"]["source"], "ele/美高专3")
        self.assertIn("⚠ EXIT DRIFT", data["drift_warning"])
        self.assertEqual(data["latest_exit"]["country"], "HK")
        rc, _, text = self.cli("status", json_out=False)
        self.assertIn("Daemon: RUNNING", text)

    def test_start_conflict_message_suggests_switch(self):
        conn = self.db()
        seed_run(conn, "airport-b", T0, 1, stop_reason="active", pid=os.getpid(),
                 pid_ct=pm.get_process_info(os.getpid())[1])
        conn.close()
        with mock.patch.object(pm, "_spawn_detached_daemon") as spawn:
            rc, data, _ = self.cli("start", "airport-a")
        spawn.assert_not_called()
        self.assertEqual(rc, 2)
        self.assertEqual(data["active_source"], "airport-b")
        self.assertIn("switch airport-a", data["message"])
        with mock.patch.object(pm, "_spawn_detached_daemon") as spawn:
            rc, _, _ = self.cli("resume")
        self.assertEqual(rc, 2)
        spawn.assert_not_called()

    def test_start_resume_summary(self):
        conn = self.db()
        seed_run(conn, "ele/美高专3", T0, 24)
        conn.close()
        with mock.patch.object(pm, "_spawn_detached_daemon", return_value=(True, {"pid": 42, "run_id": 9})) as spawn:
            rc, data, _ = self.cli("start", "ele/美高专3", "--proxy", PROXY_WITH_CREDS)
        self.assertEqual(rc, 0)
        self.assertEqual(data["action"], "resume")
        self.assertEqual(data["resume_summary"]["active_hours"], 2.0)
        self.assertEqual(data["proxy_redacted"], "http://127.0.0.1:7890")
        self.assertEqual(spawn.call_args[0][1], "ele/美高专3")
        self.assertEqual(spawn.call_args[0][2], PROXY_WITH_CREDS)  # creds go to child via env, not argv
        self.assertNotIn(FAKE_PW, json.dumps(data))

    def test_start_invalid_name(self):
        rc, data, _ = self.cli("start", "/bad")
        self.assertEqual(rc, 2)

    def test_resume_picks_last_stopped_or_switched(self):
        conn = self.db()
        seed_run(conn, "a", T0, 6, stop_reason="stopped")
        seed_run(conn, "b", T0 + 3600, 6, stop_reason="switched")
        seed_run(conn, "c", T0 - 3600, 6, stop_reason="stopped")
        conn.close()
        with mock.patch.object(pm, "_spawn_detached_daemon", return_value=(True, {"pid": 1, "run_id": 5})) as spawn:
            rc, data, _ = self.cli("resume")
        self.assertEqual(rc, 0)
        self.assertEqual(spawn.call_args[0][1], "b")
        with mock.patch.object(pm, "_spawn_detached_daemon") as spawn:
            rc, _, _ = self.cli("resume", "nope")
        self.assertEqual(rc, 2)
        spawn.assert_not_called()

    def test_resume_without_db(self):
        rc, _, _ = self.cli("resume")
        self.assertEqual(rc, 2)
        self.assertFalse(self.db_path.exists())

    def test_switch_stops_then_spawns_target(self):
        calls = []
        with mock.patch.object(pm, "_stop_daemon",
                               side_effect=lambda *a, **k: calls.append(("stop", k.get("reason"))) or
                               {"was_running": True, "stopped": True, "source": "ele/美高专3", "run_id": 1}), \
                mock.patch.object(pm, "_spawn_detached_daemon",
                                  side_effect=lambda *a, **k: calls.append(("spawn", a[1])) or
                                  (True, {"pid": 7, "run_id": 2})):
            rc, data, _ = self.cli("switch", "ele/日本1")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("stop", "switched"), ("spawn", "ele/日本1")])
        self.assertEqual((data["previous"], data["source"]), ("ele/美高专3", "ele/日本1"))

    @contextlib.contextmanager
    def _mock_daemon(self, *, active=True):
        with contextlib.closing(self.db()) as conn:
            if active:
                seed_run(conn, "old", T0, 1, stop_reason="active", pid=4242, pid_ct="123")
        pm.write_pid_file(self.state / "monitor.pid", {"pid": 4242, "create_time": "123"})
        with mock.patch.object(pm, "get_process_info", return_value=(True, "123")) as process, \
                mock.patch.object(pm, "terminate_pid", return_value=False) as terminate, \
                mock.patch.object(pm, "_spawn_detached_daemon",
                                  return_value=(True, {"pid": 77, "run_id": 2})) as spawn, \
                mock.patch.object(pm, "time", wraps=time) as clock:
            # Exercise the polling loop without real sleeps.
            clock.monotonic.side_effect = iter(range(100))
            clock.sleep.return_value = None
            yield process, terminate, spawn

    def _run_state(self):
        with contextlib.closing(self.db()) as conn:
            return tuple(conn.execute(
                "SELECT stop_reason, ended_at, last_heartbeat_at FROM runs"
            ).fetchone())

    def test_switch_refuses_live_pid_after_failed_termination(self):
        with self._mock_daemon() as (_, terminate, spawn):
            rc, data, _ = self.cli("switch", "new", "--timeout", "0")
        terminate.assert_called_once_with(4242)
        spawn.assert_not_called()
        self.assertEqual(rc, pm.EXIT_ERROR)
        self.assertFalse(data["ok"])
        self.assertIn("4242", data["error"])
        self.assertEqual(self._run_state(), ("active", None, T0))
        self.assertEqual(pm.read_pid_file(self.state / "monitor.pid")["pid"], 4242)

    def test_stop_requires_exit_even_if_termination_reported_success(self):
        with self._mock_daemon() as (_, terminate, spawn):
            terminate.return_value = True
            rc, _, output = self.cli("stop", "--timeout", "0", json_out=False)
        terminate.assert_called_once_with(4242)
        spawn.assert_not_called()
        self.assertEqual(rc, pm.EXIT_ERROR)
        self.assertIn("4242", output)
        self.assertEqual(self._run_state(), ("active", None, T0))

    def test_switch_refuses_live_pid_file_without_active_row(self):
        with self._mock_daemon(active=False) as (_, terminate, spawn):
            rc, data, _ = self.cli("switch", "new", "--timeout", "0")
        terminate.assert_called_once_with(4242)
        spawn.assert_not_called()
        self.assertEqual(rc, pm.EXIT_ERROR)
        self.assertFalse(data["ok"])
        self.assertTrue((self.state / "monitor.pid").exists())

    def test_switch_preserves_live_pid_when_database_missing(self):
        with self._mock_daemon(active=False) as (_, terminate, spawn):
            self.db_path.unlink()
            rc, data, _ = self.cli("switch", "new")
        terminate.assert_not_called()
        spawn.assert_not_called()
        self.assertEqual(rc, pm.EXIT_ERROR)
        self.assertIn("4242", data["error"])
        self.assertTrue((self.state / "monitor.pid").exists())

    def test_switch_records_exit_before_starting_target(self):
        with self._mock_daemon() as (process, terminate, spawn):
            def exit_process(pid):
                process.side_effect = [(True, "123"), (False, None)]
                return True

            def start_target(state_dir, source, *args, **kwargs):
                self.assertEqual(source, "new")
                reason, ended, heartbeat = self._run_state()
                self.assertEqual(reason, "switched")
                self.assertIsNotNone(ended)
                self.assertEqual(ended, heartbeat)
                return True, {"pid": 77, "run_id": 2}

            terminate.side_effect = exit_process
            spawn.side_effect = start_target
            rc, data, _ = self.cli("switch", "new", "--timeout", "0")
        self.assertEqual(rc, pm.EXIT_OK, data)
        spawn.assert_called_once()
        self.assertEqual((data["previous"], data["source"], data["pid"]), ("old", "new", 77))
        self.assertFalse((self.state / "monitor.pid").exists())
        self.assertFalse((self.state / "monitor.stop").exists())

    def test_stop_handles_exit_during_termination(self):
        with self._mock_daemon() as (process, terminate, _):
            def already_gone(pid):
                process.return_value = (False, None)
                raise ProcessLookupError

            terminate.side_effect = already_gone
            rc, data, _ = self.cli("stop", "--timeout", "0")
        self.assertEqual(rc, pm.EXIT_OK, data)
        self.assertTrue(data["stopped"])
        self.assertEqual(self._run_state()[0], "stopped")

    def test_switch_reconciles_already_dead_pid(self):
        with self._mock_daemon() as (process, terminate, spawn):
            process.return_value = (False, None)
            rc, data, _ = self.cli("switch", "new")
        self.assertEqual(rc, pm.EXIT_OK, data)
        terminate.assert_not_called()
        spawn.assert_called_once()
        self.assertEqual(self._run_state(), ("crashed", T0, T0))

    def test_stop_forces_unresponsive_process(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            ct = pm.get_process_info(child.pid)[1]
            conn = self.db()
            rid, _ = seed_run(conn, "a", T0, 2, stop_reason="active", pid=child.pid, pid_ct=ct)
            conn.close()
            rc, data, _ = self.cli("stop", "--timeout", "0.5")
            self.assertEqual(rc, 0)
            self.assertTrue(data["was_running"])
            self.assertTrue(data["forced"])
            child.wait(timeout=10)
            conn = self.db()
            try:
                self.assertEqual(conn.execute("SELECT stop_reason FROM runs WHERE id=?", (rid,)).fetchone()[0],
                                 "stopped")
            finally:
                conn.close()
        finally:
            if child.poll() is None:
                child.kill()

    def test_stop_when_not_running(self):
        rc, data, _ = self.cli("stop")
        self.assertEqual(rc, 0)
        self.assertFalse(data["was_running"])


# ---------------------------------------------------------------------------
# 9. CLI surface: check, config, doctor, help, UTF-8 subprocess
# ---------------------------------------------------------------------------


class TestCli(NoSleepMixin, StateDirCase):
    def test_help_exits_zero(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pm.main(["--help"]), 0)
            self.assertEqual(pm.main(["report", "--help"]), 0)

    def test_check_save_requires_source(self):
        rc, data, _ = self.cli("check", "--quick", "--save")
        self.assertEqual(rc, 2)

    def test_check_quick_save(self):
        fake = FakeCurl()
        with mock.patch.object(pm, "run_curl", side_effect=fake):
            rc, data, _ = self.cli("check", "--quick", "--proxy", PROXY_WITH_CREDS, "--source", "ele/美高专3", "--save")
        self.assertEqual(rc, 0)
        self.assertEqual(data["proxy_redacted"], "http://127.0.0.1:7890")
        self.assertEqual(len(data["probes"]), 7)
        self.assertIsNone(data["slow_110s"])
        self.assertNotIn(pm.SPEED_TEST_URL, fake.urls())
        conn = self.db()
        try:
            run = conn.execute("SELECT kind, stop_reason FROM runs WHERE id=?", (data["saved_run_id"],)).fetchone()
            self.assertEqual(tuple(run), ("check", "stopped"))
        finally:
            conn.close()

    def test_check_full_runs_long_tests_with_mocks(self):
        fake = FakeCurl()
        with mock.patch.object(pm, "run_curl", side_effect=fake), \
                mock.patch.object(pm, "idle_tunnel_test", return_value={"ok": True, "duration_s": 66.0, "error": None}):
            rc, data, _ = self.cli("check")
        self.assertEqual(rc, 0)
        self.assertEqual(data["slow_110s"]["ok"], 1)
        self.assertEqual(data["idle_65s"]["ok"], 1)
        self.assertEqual(data["speed_test"]["ok"], 1)
        slow_kw = [kw for u, kw in fake.calls if u == pm.SLOW_STREAM_URL][0]
        self.assertEqual((slow_kw["limit_rate"], slow_kw["max_time"]), ("1K", 145))

    def test_config_init_and_show_redacts(self):
        (self.state / "config.json").unlink()
        rc, data, _ = self.cli("config", "init")
        self.assertTrue(data["created"])
        on_disk = json.loads((self.state / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk, pm.DEFAULT_CONFIG)
        rc, data, _ = self.cli("config", "init")
        self.assertFalse(data["created"])
        (self.state / "config.json").write_text(json.dumps({"proxy_url": PROXY_WITH_CREDS}), encoding="utf-8")
        rc, data, out = self.cli("config", "show")
        self.assertEqual(data["config"]["proxy_url"], "http://127.0.0.1:7890")
        self.assertNotIn(FAKE_PW, out)

    def test_example_config_matches_defaults(self):
        example = json.loads((SCRIPT.parents[1] / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example, pm.DEFAULT_CONFIG)

    def test_doctor_warns_unknown_keys(self):
        (self.state / "config.json").write_text(json.dumps({"timezone": "+08:00", "bogus_key": 1}), encoding="utf-8")
        with mock.patch.object(pm, "check_proxy_tcp", return_value=(True, "TCP reachable")), \
                mock.patch.object(pm, "resolve_curl_bin", return_value="curl.exe"):
            rc, data, _ = self.cli("doctor")
        self.assertEqual(rc, 0, data)
        self.assertTrue(any("bogus_key" in w for w in data["warnings"]))

    def test_invalid_config_json(self):
        (self.state / "config.json").write_text("[1,2]", encoding="utf-8")
        rc, data, _ = self.cli("status")
        self.assertEqual(rc, 1)

    def test_state_dir_env_override(self):
        with mock.patch.dict(os.environ, {pm.STATE_DIR_ENV: str(self.state)}):
            self.assertEqual(pm.get_state_dir(None), self.state.resolve())
        self.assertEqual(pm.get_state_dir(str(self.state)), self.state.resolve())

    def test_subprocess_utf8_output_with_ascii_console(self):
        conn = self.db()
        seed_run(conn, "ele/美高专3", T0, 12)
        conn.close()
        env = dict(os.environ, PYTHONIOENCODING="ascii")
        env.pop("PYTHONUTF8", None)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--state-dir", str(self.state), "report", "ele/美高专3"],
            capture_output=True, env=env, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIn("ele/美高专3", proc.stdout.decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
