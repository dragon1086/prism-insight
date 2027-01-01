"""
Tests for tools/feature_status.py — mock-only, no real crontab or .env reads.

Cross-reference: docs/FEATURE_FLAGS.md (intended state registry)
"""
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import tools.feature_status as fs  # noqa: E402


# ── helpers ───────────────────────────────────────────────────────────────────

def _results_by_id(results):
    return {r["id"]: r for r in results}


CRON_WITH_ALL = """
# system crontab
*/10 * * * * /usr/bin/python tools/loop_a_hardstop.py
0 18 * * * /usr/bin/python tools/loop_b_trend_exit.py
*/5 * * * * /usr/bin/python tools/loop_c_fill_chaser.py
"""

CRON_LOOP_A_ONLY = """
*/10 * * * * /usr/bin/python tools/loop_a_hardstop.py
# 0 18 * * * /usr/bin/python tools/loop_b_trend_exit.py   (commented out)
"""

# Crontab with PRISM_OPENAI_AUTH_MODE set inline on a batch line (no .env)
CRON_WITH_OAUTH_INLINE = """
# system crontab
*/10 * * * * /usr/bin/python tools/loop_a_hardstop.py
30 09 * * 1-5 cd /opt/prism && PRISM_OPENAI_AUTH_MODE=chatgpt_oauth /usr/bin/python stock_analysis_orchestrator.py
"""

# Crontab with OAuth inline but line is commented out — must NOT count
CRON_OAUTH_COMMENTED = """
# 30 09 * * 1-5 PRISM_OPENAI_AUTH_MODE=chatgpt_oauth /usr/bin/python stock_analysis_orchestrator.py
*/10 * * * * /usr/bin/python tools/loop_a_hardstop.py
"""

# New descriptive script names — the loops were renamed
# (loop_a_hardstop->hardstop_seller, loop_b_trend_exit->trend_exit_seller,
# loop_c_fill_chaser->fill_chaser). A cron line with EITHER the old or the new
# filename must count as scheduled.
CRON_WITH_NEW_NAMES = """
# system crontab (post-rename)
*/10 * * * * /usr/bin/python tools/hardstop_seller.py
0 18 * * * /usr/bin/python tools/trend_exit_seller.py
*/5 * * * * /usr/bin/python tools/fill_chaser.py
"""

CRON_EMPTY = ""


# ── OAuth LLM backend ─────────────────────────────────────────────────────────

def test_oauth_llm_live():
    env = {"PRISM_OPENAI_AUTH_MODE": "chatgpt_oauth"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["oauth_llm"]["state"] == "LIVE"
    assert "chatgpt_oauth" in r["oauth_llm"]["evidence"]


def test_oauth_llm_off_api_key():
    env = {"PRISM_OPENAI_AUTH_MODE": "api_key"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["oauth_llm"]["state"] == "OFF"


def test_oauth_llm_off_unset():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["oauth_llm"]["state"] == "OFF"


def test_oauth_llm_live_from_crontab_inline():
    """PRISM_OPENAI_AUTH_MODE absent from env but present inline in crontab → LIVE."""
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_WITH_OAUTH_INLINE))
    assert r["oauth_llm"]["state"] == "LIVE"
    assert "crontab inline" in r["oauth_llm"]["evidence"]


def test_oauth_llm_not_live_when_commented_in_crontab():
    """Commented-out crontab line must not count as OAuth evidence → OFF."""
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_OAUTH_COMMENTED))
    assert r["oauth_llm"]["state"] == "OFF"


# ── Loop A ────────────────────────────────────────────────────────────────────

def test_loop_a_live_env_and_cron():
    env = {"LOOP_A_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_LOOP_A_ONLY))
    assert r["loop_a"]["state"] == "LIVE"
    assert "cron=있음" in r["loop_a"]["evidence"]


def test_loop_a_misscheduled_env_live_no_cron():
    env = {"LOOP_A_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["loop_a"]["state"] == "미스케줄"


def test_loop_a_shadow_cron_but_no_live_flag():
    env = {}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_LOOP_A_ONLY))
    assert r["loop_a"]["state"] == "SHADOW"


def test_loop_a_off_kill_switch():
    env = {"LOOP_A_LIVE": "true", "LOOP_A_ENABLED": "false"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_a"]["state"] == "OFF"
    assert "킬스위치" in r["loop_a"]["evidence"]


def test_loop_a_off_no_env_no_cron():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["loop_a"]["state"] == "OFF"


# ── Loop B ────────────────────────────────────────────────────────────────────

def test_loop_b_misscheduled_no_cron():
    """Default registry state: cron 없음 → 미스케줄 regardless of env."""
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["loop_b"]["state"] == "미스케줄"


def test_loop_b_live_when_env_and_cron():
    env = {"LOOP_B_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_b"]["state"] == "LIVE"


def test_loop_b_shadow_cron_no_live_flag():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_WITH_ALL))
    assert r["loop_b"]["state"] == "SHADOW"


def test_loop_b_off_disabled():
    env = {"LOOP_B_ENABLED": "false"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_b"]["state"] == "OFF"


# ── Loop C ────────────────────────────────────────────────────────────────────

def test_loop_c_misscheduled_no_cron():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["loop_c"]["state"] == "미스케줄"


def test_loop_c_live_when_env_and_cron(monkeypatch):
    monkeypatch.setattr(fs, "_fill_chaser_lifecycle_mode", lambda: "live")
    env = {"LOOP_C_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_c"]["state"] == "LIVE"


def test_loop_c_shadow_when_env_live_but_lifecycle_shadow(monkeypatch):
    monkeypatch.setattr(fs, "_fill_chaser_lifecycle_mode", lambda: "shadow")
    env = {"FILL_CHASER_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_c"]["state"] == "SHADOW"
    assert "lifecycle=shadow" in r["loop_c"]["evidence"]


def test_loop_c_off_when_lifecycle_off(monkeypatch):
    monkeypatch.setattr(fs, "_fill_chaser_lifecycle_mode", lambda: "off")
    env = {"FILL_CHASER_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_c"]["state"] == "OFF"
    assert "lifecycle=off" in r["loop_c"]["evidence"]


def test_loop_c_shadow_cron_no_live_flag():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_WITH_ALL))
    assert r["loop_c"]["state"] == "SHADOW"


def test_loop_c_off_disabled():
    env = {"LOOP_C_ENABLED": "false"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_ALL))
    assert r["loop_c"]["state"] == "OFF"


# ── Micro-split SHADOW ───────────────────────────────────────────────────────

def test_micro_split_shadow_off_by_default():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["micro_split_shadow"]["state"] == "OFF"


def test_micro_split_shadow_enabled_is_never_live():
    env = {"MICRO_SPLIT_SHADOW_ENABLED": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["micro_split_shadow"]["state"] == "SHADOW"
    assert "거래영향 0" in r["micro_split_shadow"]["evidence"]


def test_micro_split_shadow_reads_us_cron_inline_gate():
    cron = """
15 10 * * 1-5 cd /opt/prism && MICRO_SPLIT_SHADOW_ENABLED=true python prism-us/us_stock_analysis_orchestrator.py --mode morning
"""
    r = _results_by_id(fs.evaluate_all(env={}, crontab=cron))
    assert r["micro_split_shadow"]["state"] == "SHADOW"
    assert "crontab inline" in r["micro_split_shadow"]["evidence"]


# ── KR weak-regime third-slot SHADOW ─────────────────────────────────────────

def test_third_slot_shadow_off_by_default():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["third_slot_shadow"]["state"] == "OFF"


def test_third_slot_shadow_reads_kr_cron_inline_gate():
    cron = """
30 9 * * 1-5 cd /opt/prism && REGIME_WEAK_THIRD_SLOT_SHADOW_ENABLED=true python stock_analysis_orchestrator.py --mode morning
30 14 * * 1-5 cd /opt/prism && REGIME_WEAK_THIRD_SLOT_SHADOW_ENABLED=true python stock_analysis_orchestrator.py --mode afternoon
10 16 * * 1-5 cd /opt/prism && python tools/track_third_slot_shadow.py
"""
    r = _results_by_id(fs.evaluate_all(env={}, crontab=cron))
    assert r["third_slot_shadow"]["state"] == "SHADOW"
    assert "거래영향 0" in r["third_slot_shadow"]["evidence"]


def test_third_slot_shadow_requires_outcome_tracker_cron():
    cron = """
30 9 * * 1-5 cd /opt/prism && REGIME_WEAK_THIRD_SLOT_SHADOW_ENABLED=true python stock_analysis_orchestrator.py --mode morning
30 14 * * 1-5 cd /opt/prism && REGIME_WEAK_THIRD_SLOT_SHADOW_ENABLED=true python stock_analysis_orchestrator.py --mode afternoon
"""

    r = _results_by_id(fs.evaluate_all(env={}, crontab=cron))

    assert r["third_slot_shadow"]["state"] == "미스케줄"


# ── Vision pipeline (S1/S2) ───────────────────────────────────────────────────

def test_vision_pipeline_live_on_no_shadow():
    env = {"PRISM_FEATURE_VISION": "on"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["vision_pipeline"]["state"] == "LIVE"


def test_vision_pipeline_shadow_when_shadow_true():
    env = {"PRISM_FEATURE_VISION": "on", "PRISM_VISION_SHADOW": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["vision_pipeline"]["state"] == "SHADOW"


def test_vision_pipeline_off_unset():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["vision_pipeline"]["state"] == "OFF"


# ── Vision buy QA (S3/S3.5) ───────────────────────────────────────────────────

def test_vision_buy_qa_shadow_on_plus_shadow_true(monkeypatch):
    monkeypatch.setattr(fs, "_vision_buy_quality_lifecycle_mode", lambda: "shadow")
    env = {"PRISM_FEATURE_VISION": "on", "PRISM_VISION_SHADOW": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["vision_buy_qa"]["state"] == "SHADOW"


def test_vision_buy_qa_live_on_no_shadow(monkeypatch):
    monkeypatch.setattr(fs, "_vision_buy_quality_lifecycle_mode", lambda: "live")
    env = {"PRISM_FEATURE_VISION": "on"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["vision_buy_qa"]["state"] == "LIVE"


def test_vision_buy_qa_off_vision_unset():
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["vision_buy_qa"]["state"] == "OFF"


def test_vision_buy_qa_off_when_lifecycle_expired(monkeypatch):
    monkeypatch.setattr(fs, "_vision_buy_quality_lifecycle_mode", lambda: "off")
    env = {"PRISM_FEATURE_VISION": "on", "PRISM_VISION_SHADOW": "true"}

    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))

    assert r["vision_buy_qa"]["state"] == "OFF"
    assert "lifecycle=off" in r["vision_buy_qa"]["evidence"]


# ── Vision publish (S6) ───────────────────────────────────────────────────────

def test_vision_publish_off_when_insight_image_unset(monkeypatch):
    """S6 broadcast OFF when PRISM_FEATURE_INSIGHT_IMAGE is unset, even if vision available."""
    monkeypatch.setattr(fs, "_vision_available", lambda env: True)
    r = _results_by_id(fs.evaluate_all(env={"PRISM_FEATURE_VISION": "on"}, crontab=CRON_EMPTY))
    assert r["vision_publish"]["state"] == "OFF"
    assert "PRISM_FEATURE_INSIGHT_IMAGE" in r["vision_publish"]["evidence"]


def test_vision_publish_off_when_vision_unavailable(monkeypatch):
    """S6 broadcast OFF when image flag is on but vision is not available (no key / vision off)."""
    monkeypatch.setattr(fs, "_vision_available", lambda env: False)
    env = {"PRISM_FEATURE_INSIGHT_IMAGE": "on"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["vision_publish"]["state"] == "OFF"
    assert "미가용" in r["vision_publish"]["evidence"]


def test_vision_publish_live_when_image_flag_and_vision_available(monkeypatch):
    """S6 broadcast LIVE only when PRISM_FEATURE_INSIGHT_IMAGE=on AND vision available."""
    monkeypatch.setattr(fs, "_vision_available", lambda env: True)
    env = {"PRISM_FEATURE_INSIGHT_IMAGE": "on"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_EMPTY))
    assert r["vision_publish"]["state"] == "LIVE"
    # No stale "미구현" claim.
    assert "미구현" not in r["vision_publish"]["evidence"]


# ── --json output ─────────────────────────────────────────────────────────────

def test_json_output_contains_all_features(capsys):
    env = {
        "PRISM_OPENAI_AUTH_MODE": "chatgpt_oauth",
        "LOOP_A_LIVE": "true",
        "PRISM_FEATURE_VISION": "on",
        "PRISM_VISION_SHADOW": "true",
    }
    results = fs.evaluate_all(env=env, crontab=CRON_LOOP_A_ONLY)
    # Simulate --json path
    out = {r["id"]: {"state": r["state"], "evidence": r["evidence"]} for r in results}
    data = json.loads(json.dumps(out, ensure_ascii=False))

    expected_ids = {"oauth_llm", "loop_a", "loop_b", "loop_c", "micro_split_shadow", "oneil_watchlist_shadow", "oneil_watchlist_kr_shadow", "third_slot_shadow", "position_pending_kr",
                    "narrow_bull_first_buy", "extended_bull_first_buy", "bear_rally_first_buy", "sustained_bear_buy", "leader_first_buy", "long_bear_first_buy", "weight_cap", "late_add", "add_catch_up",
                    "reentry_nh52", "reentry_nh52_add", "reentry_reopen_on_stop", "raised_stop_close", "core_hold_prove", "vision_pipeline", "vision_buy_qa", "vision_publish", "safe_sleeve"}
    assert expected_ids == set(data.keys())
    assert data["oauth_llm"]["state"] == "LIVE"
    assert data["loop_a"]["state"] == "LIVE"
    assert data["vision_pipeline"]["state"] == "SHADOW"


# ── Robustness: missing env / bad crontab ─────────────────────────────────────

def test_empty_env_and_crontab_does_not_raise():
    """evaluate_all must never raise even with completely empty inputs."""
    results = fs.evaluate_all(env={}, crontab="")
    assert len(results) == 27  # one entry per feature


def test_safe_sleeve_is_live_only_with_a_named_account_and_its_job():
    cron = "0 13 * * 1-5 cd /opt/prism && python tools/safe_sleeve_rebalance.py --market kr\n"
    state = lambda env, crontab=cron: fs._decide_safe_sleeve(env, crontab)[0]  # noqa: E731
    live = {"SAFE_SLEEVE_MODE": "live", "SAFE_SLEEVE_LIVE_ACCOUNTS": "KR:secret name", "SAFE_SLEEVE_MAX_SHARE": "0.05"}
    assert state(live) == "LIVE" and "secret" not in fs._decide_safe_sleeve(live, cron)[1]
    assert state(live, "") == "미스케줄" and state({**live, "SAFE_SLEEVE_MAX_SHARE": ""}) == "OFF"
    assert state({"SAFE_SLEEVE_MODE": "live"}) == "OFF" and state({}) == "OFF"
    by_market = lambda cap: state({**live, "SAFE_SLEEVE_MAX_SHARE": cap})  # noqa: E731
    assert (by_market("KR:0.4,US:0.05"), by_market("US:0.05")) == ("LIVE", "OFF")   # the account is Korean


def test_first_buy_pause_switches_default_live_and_empty_is_off():
    cron = "30 7 * * 1-5 cd /opt/prism && python tools/run_market_breadth.py >> logs/market_breadth_kr.log 2>&1\n"
    by_id = lambda env, crontab: {r["id"]: r["state"] for r in fs.evaluate_all(env=env, crontab=crontab)}  # noqa: E731
    live = by_id({}, cron)
    assert (live["narrow_bull_first_buy"], live["extended_bull_first_buy"]) == ("LIVE", "LIVE")
    # without the daily breadth job the KR gate has no value to judge with
    assert by_id({}, "")["narrow_bull_first_buy"] == "미스케줄"
    off = by_id({"BUY_GATE_NARROW_BULL_MARKETS": "", "BUY_GATE_EXTENDED_BULL_MARKETS": " "}, cron)
    assert (off["narrow_bull_first_buy"], off["extended_bull_first_buy"]) == ("OFF", "OFF")
    assert live["leader_first_buy"] == "LIVE" and by_id({"LEADER_FIRST_BUY_MARKETS": ""}, "")["leader_first_buy"] == "OFF"
    assert live["long_bear_first_buy"] == "LIVE"
    assert by_id({"LONG_BEAR_FIRST_BUY_HALF_MARKETS": ""}, "")["long_bear_first_buy"] == "OFF"
    assert live["bear_rally_first_buy"] == "LIVE"
    assert by_id({"BUY_GATE_BEAR_RALLY_MARKETS": ""}, "")["bear_rally_first_buy"] == "OFF"
    assert live["sustained_bear_buy"] == "LIVE"
    assert by_id({"BUY_GATE_SUSTAINED_BEAR_MARKETS": ""}, "")["sustained_bear_buy"] == "OFF"


def test_raised_stop_close_is_off_by_default_and_needs_the_close_window_loop():
    row = lambda env, cron: _results_by_id(fs.evaluate_all(env=env, crontab=cron))["raised_stop_close"]  # noqa: E731
    cron = "50-59/3 4 * * 2-6 cd /opt/prism && TREND_EXIT_CLOSE_WINDOW=true python tools/trend_exit_seller.py --market us\n"
    on = {"SELL_RAISED_STOP_CLOSE_MARKETS": "US", "TREND_EXIT_LIVE": "true"}
    assert row({}, cron)["state"] == "OFF"
    assert (row(on, cron)["state"], row(on, cron)["evidence"]) == ("LIVE", "SELL_RAISED_STOP_CLOSE_MARKETS=US")
    # nothing would sell the raised stop: no close-window line, or the trend-exit loop not LIVE
    assert row(on, "0 1 * * * python tools/trend_exit_seller.py --market us\n")["state"] == "미스케줄"
    assert row({"SELL_RAISED_STOP_CLOSE_MARKETS": "US"}, cron)["state"] == "미스케줄"
    # production cron still uses the deprecated names, which tools/trend_exit_seller._env accepts
    legacy = ("CRON_TZ=America/New_York\n50-59/3 15 * * 1-5 cd /opt/prism && LOOP_B_CLOSE_WINDOW=true "
              "python tools/loop_b_trend_exit.py --market us\n")
    assert row({"SELL_RAISED_STOP_CLOSE_MARKETS": "US", "LOOP_B_LIVE": "true"}, legacy)["state"] == "LIVE"


def test_core_hold_prove_line_shows_the_switch_or_the_default():
    row = lambda env: _results_by_id(fs.evaluate_all(env=env, crontab=""))["core_hold_prove"]  # noqa: E731
    assert row({})["state"] == "OFF" and "기본 20거래일·+15%" in row({})["evidence"]
    default = row({"CORE_HOLD_LIVE_ENABLED": "true"})
    assert default["state"] == "LIVE" and "기본 20거래일·+15%" in default["evidence"]
    switched = row({"CORE_HOLD_LIVE_ENABLED": "true", "CORE_HOLD_PROVE_BY_MARKET": "KR=20:0.10,US=30:0.20"})
    assert switched["state"] == "LIVE" and switched["evidence"] == "CORE_HOLD_PROVE_BY_MARKET=KR=20:0.10,US=30:0.20"


def test_position_pending_kr_reports_off_by_default_and_live_when_enabled():
    off = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    live = _results_by_id(
        fs.evaluate_all(
            env={"POSITION_PENDING_KR_ENABLED": "true"},
            crontab=CRON_EMPTY,
        )
    )

    assert off["position_pending_kr"]["state"] == "OFF"
    assert "unset" in off["position_pending_kr"]["evidence"]
    assert live["position_pending_kr"]["state"] == "LIVE"


def test_position_pending_kr_reports_live_from_crontab_inline():
    cron = (
        "*/10 * * * * POSITION_PENDING_KR_ENABLED=true "
        "/usr/bin/python tools/hardstop_seller.py\n"
    )
    result = _results_by_id(fs.evaluate_all(env={}, crontab=cron))

    assert result["position_pending_kr"]["state"] == "LIVE"
    assert "crontab inline" in result["position_pending_kr"]["evidence"]


def test_position_pending_kr_reports_off_from_crontab_inline_false():
    cron = (
        "*/10 * * * * POSITION_PENDING_KR_ENABLED=false "
        "/usr/bin/python tools/hardstop_seller.py\n"
    )
    result = _results_by_id(fs.evaluate_all(env={}, crontab=cron))

    assert result["position_pending_kr"]["state"] == "OFF"
    assert "crontab inline" in result["position_pending_kr"]["evidence"]


@pytest.mark.parametrize(
    "values",
    [("false", "true"), ("true", "false")],
)
def test_position_pending_kr_reports_live_if_any_cron_inline_is_true(values):
    cron = "\n".join(
        f"*/10 * * * * POSITION_PENDING_KR_ENABLED={value} "
        f"/usr/bin/python tools/{script}"
        for value, script in zip(
            values,
            ("hardstop_seller.py", "trend_exit_seller.py"),
            strict=True,
        )
    )
    result = _results_by_id(fs.evaluate_all(env={}, crontab=cron))

    assert result["position_pending_kr"]["state"] == "LIVE"
    assert "crontab inline" in result["position_pending_kr"]["evidence"]


def test_cron_commented_line_not_counted():
    cron = "# */10 * * * * /usr/bin/python tools/loop_a_hardstop.py\n"
    assert not fs._cron_has_script(cron, "loop_a_hardstop.py")


def test_cron_active_line_counted():
    cron = "*/10 * * * * /usr/bin/python tools/loop_a_hardstop.py\n"
    assert fs._cron_has_script(cron, "loop_a_hardstop.py")


# ── Rename compat: new descriptive script names must also count as scheduled ────

def test_loops_detected_with_new_script_names(monkeypatch):
    """A crontab using the renamed scripts (hardstop_seller / trend_exit_seller /
    fill_chaser) must resolve LIVE exactly like the old loop_* names."""
    monkeypatch.setattr(fs, "_fill_chaser_lifecycle_mode", lambda: "live")
    env = {"HARDSTOP_LIVE": "true", "TREND_EXIT_LIVE": "true", "FILL_CHASER_LIVE": "true"}
    r = _results_by_id(fs.evaluate_all(env=env, crontab=CRON_WITH_NEW_NAMES))
    assert r["loop_a"]["state"] == "LIVE"
    assert r["loop_b"]["state"] == "LIVE"
    assert r["loop_c"]["state"] == "LIVE"


def test_cron_new_filename_counted_for_each_loop():
    assert fs._cron_has_script(CRON_WITH_NEW_NAMES, "hardstop_seller.py")
    assert fs._cron_has_script(CRON_WITH_NEW_NAMES, "trend_exit_seller.py")
    assert fs._cron_has_script(CRON_WITH_NEW_NAMES, "fill_chaser.py")


def test_labels_are_descriptive_first_with_legacy_marker():
    """Display labels lead with the descriptive name and keep a (구 Loop X) marker."""
    r = _results_by_id(fs.evaluate_all(env={}, crontab=CRON_EMPTY))
    assert r["loop_a"]["label"].startswith("Hardstop") and "구 Loop A" in r["loop_a"]["label"]
    assert r["loop_b"]["label"].startswith("Trend-exit") and "구 Loop B" in r["loop_b"]["label"]
    assert r["loop_c"]["label"].startswith("Fill-chaser") and "구 Loop C" in r["loop_c"]["label"]
