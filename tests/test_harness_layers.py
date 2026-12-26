"""Keep the Claude/Codex harness layers pointing at the same rules (2026-10-11).

The charter, skills, path rules and hooks are thin pointers to the source documents;
these checks fail when a copy drifts or a pointer breaks.
"""
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = (
    "prism-trading-change-review", "prism-btc-change-review", "prism-entry-quality-analysis", "prism-trade-review",
    "prism-knowledge-intake",
)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load("tools/harness/hook.py", "harness_hook")
sync = _load("tools/harness/sync_agents_core.py", "harness_sync")


def test_agents_md_carries_current_charter():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    core = (ROOT / "docs/HARNESS_CORE_ko.md").read_text(encoding="utf-8")
    assert sync.render(agents, core) == agents, "run tools/harness/sync_agents_core.py"


def test_claude_md_imports_shared_guide():
    # With both files present Claude reads only CLAUDE.md, so AGENTS.md must be imported;
    # AGENTS.md already carries the charter, so importing it again would load it twice.
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.startswith("@AGENTS.md\n")
    assert "@docs/HARNESS_CORE_ko.md" not in claude


def test_charter_links_resolve():
    core = (ROOT / "docs/HARNESS_CORE_ko.md").read_text(encoding="utf-8")
    for ref in set(re.findall(r"`((?:docs|tests|tools)/[^`\s]+)`", core)):
        assert (ROOT / ref).exists(), ref
    for name in re.findall(r"`(prism-[a-z-]+)`", core):
        assert (ROOT / "skills" / name / "SKILL.md").exists(), name


@pytest.mark.parametrize("name", SKILLS)
def test_skills_visible_to_both_hosts(name):
    source = ROOT / "skills" / name / "SKILL.md"
    head = source.read_text(encoding="utf-8").split("---")[1]
    assert f"name: {name}" in head and "description:" in head
    for host in (".claude/skills", ".agents/skills"):
        link = ROOT / host / name
        assert link.is_symlink() and (link / "SKILL.md").resolve() == source.resolve()


@pytest.mark.parametrize("name", SKILLS)
def test_skill_doc_references_resolve(name):
    text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
    for ref in set(re.findall(r"`((?:docs|tools|tests|prism_core|cores|prism-btc|prism-us)/[^`\s*]+)`", text)):
        assert (ROOT / ref).exists(), ref


def test_hook_patterns_match_existing_files():
    for pattern in hook.STOCK_PATHS + hook.PROMPT_PATHS + hook.BTC_PATHS:
        assert list(ROOT.glob(pattern)), f"pattern matches nothing: {pattern}"


def test_hook_configs_call_shared_script():
    claude = json.loads((ROOT / ".claude/settings.json").read_text())["hooks"]
    codex = json.loads((ROOT / ".codex/hooks.json").read_text())["hooks"]
    for cfg in (claude, codex):
        commands = [h["command"] for e in ("UserPromptSubmit", "PreToolUse") for g in cfg[e] for h in g["hooks"]]
        assert any("hook.py\" prompt" in c for c in commands)
        assert any("hook.py\" edit" in c for c in commands)
        # exit 2 blocks the session in both hosts; a missing script must not
        assert all("|| true" in c for c in commands)
    assert "apply_patch" in codex["PreToolUse"][0]["matcher"]
    reset = claude["SessionStart"][0]
    assert reset["matcher"] == "compact" and "hook.py\" reset || true" in reset["hooks"][0]["command"]


@pytest.mark.parametrize("text, expected", [
    ("손절 폭을 넓혀볼까?", {"stock"}),
    ("BTC 진입 손절 규칙 바꿔줘", {"btc"}),
    ("매수품질 데이터 분석해줘", {"stock", "analysis"}),
    ("please deliver the weekly report", set()),
    ("README 오타 고쳐줘", set()),
    ("BTCUSDT 펀딩 확인", {"btc"}),
    ("매매 로직 바꿔줘", {"stock"}),
    ("live 대시보드 색 바꿔줘", set()),
    ("PR 머지하고 배포해줘", {"deploy"}),
    ("LLY 왜 샀는지 복기해줘", {"review"}),
    ("이 trace_id 경과 보여줘", {"review"}),
    ("오늘도 책 읽은 거 첨부할게", {"knowledge"}),
    ("책에서 저자가 말한 매도 규칙 정리해줘", {"knowledge", "stock"}),
    ("다음 연구 ㄱㄱ", {"research"}),
    ("미국 백테스트 다시 돌려줘", {"research"}),
    ("간이엔진 말고 본엔진 써야지", {"research"}),
    ("BTC 백테스트 돌려줘", {"btc"}),
])
def test_prompt_domains(text, expected):
    assert hook.prompt_domains(text) == expected


def test_edit_paths_from_claude_and_codex_payloads():
    claude = {"tool_input": {"file_path": str(ROOT / "prism_core/micro_split_live.py")}}
    patch = ("*** Begin Patch\n*** Update File: cores/agents/trading_agents.py\n@@\n-a\n+b\n"
             "*** Add File: prism-btc/live/x.py\n+y\n*** End Patch")
    codex = {"cwd": str(ROOT), "tool_input": {"command": patch}}
    assert hook.edited_paths(claude) == ["prism_core/micro_split_live.py"]
    assert hook.edited_paths(codex) == ["cores/agents/trading_agents.py", "prism-btc/live/x.py"]
    assert hook.path_domains("cores/agents/trading_agents.py") == {"stock", "prompt"}
    assert hook.path_domains("prism-btc/live/x.py") == {"btc"}
    assert hook.path_domains("README.md") == set()
    # Codex 0.157 documents apply_patch as {"command": ["apply_patch", "<patch>"]}
    listed = {"cwd": str(ROOT), "tool_input": {"command": ["apply_patch", patch]}}
    assert hook.edited_paths(listed) == ["cores/agents/trading_agents.py", "prism-btc/live/x.py"]
    assert hook.edited_paths({"cwd": str(ROOT), "tool_input": patch}) == hook.edited_paths(listed)


def test_edit_reminder_once_per_session(tmp_path, monkeypatch):
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(tmp_path))
    payload = {"session_id": "s1", "tool_input": {"file_path": str(ROOT / "trigger_batch.py")}}
    first = hook.run("edit", payload)
    assert first["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "prism-trading-change-review" in first["hookSpecificOutput"]["additionalContext"]
    assert "스크리닝과 매수 판단은 한 쌍" in first["hookSpecificOutput"]["additionalContext"]  # user rule 2026-12-05
    assert "연구 엔진(full-ops)은 운영의 쌍둥이" in first["hookSpecificOutput"]["additionalContext"]
    assert hook.run("edit", payload) is None
    again = hook.run("prompt", {"session_id": "s1", "prompt": "손절 바꿔줘"})
    assert "(재알림)" in again["hookSpecificOutput"]["additionalContext"]


def test_research_tool_boundary_reaches_every_layer(tmp_path, monkeypatch):
    """User rule 2026-12-10: verdicts come from a main run of the engine; a simplified engine must be in sync or unused."""
    core = (ROOT / "docs/HARNESS_CORE_ko.md").read_text(encoding="utf-8")
    assert "10. 판정은 본 엔진으로만 한다" in core and "'미동기'" in core and '"Research tool boundary"' in core
    harness = (ROOT / "docs/TRADING_CHANGE_REVIEW_HARNESS.md").read_text(encoding="utf-8")
    section = harness.split("## Research tool boundary", 1)[1].split("\n## ", 1)[0]
    for needle in ("**Main run**", "**Small run**", "**Pre-count**", "**simplified engine**", "**out of sync**", "`revalidate.sh`"):
        assert needle in section, needle
    assert "Research tool boundary" in (ROOT / "skills/prism-trading-change-review/SKILL.md").read_text(encoding="utf-8")
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(tmp_path))
    first = hook.run("prompt", {"session_id": "s3", "prompt": "미국 백테스트 다시 돌려줘"})["hookSpecificOutput"]["additionalContext"]
    assert "판정은 본 엔진으로만" in first and "'미동기'" in first and "Research tool boundary" in first
    again = hook.run("prompt", {"session_id": "s3", "prompt": "다음 연구 ㄱㄱ"})["hookSpecificOutput"]["additionalContext"]
    assert "(재알림) 연구" in again


def test_backtest_trust_report_reaches_every_layer(tmp_path, monkeypatch):
    """User rule 2026-12-10: next to profitability, every backtest report says how far its numbers can be trusted."""
    core = (ROOT / "docs/HARNESS_CORE_ko.md").read_text(encoding="utf-8")
    assert "## 둘째 축 — 백테스트 신뢰성과 운용 규모" in core and "'백테스트 신뢰도'" in core and "'미측정'" in core and '"Backtest trust report"' in core
    harness = (ROOT / "docs/TRADING_CHANGE_REVIEW_HARNESS.md").read_text(encoding="utf-8")
    section = harness.split("## Backtest trust report", 1)[1].split("\n## ", 1)[0]
    for needle in ("**T1 Rule parity**", "**T2 Screening reproduction**", "**T3 AI decision reproduction**", "**T4 Data bias**",
                   "**T5 Fill and cost assumptions**", "**T6 Out-of-sample**", "**T7 Run reproducibility**", "**C1 Size against liquidity**",
                   "**C2 Return kept at size**", "**C3 Execution at size**", "**C4 Impact calibration**", "**C5 Concentration and legal limits**",
                   '"백테스트 신뢰도"', '"미측정"', "**Simulated is not realized.**"):
        assert needle in section, needle
    assert "Backtest trust report" in (ROOT / "skills/prism-trading-change-review/SKILL.md").read_text(encoding="utf-8")
    assert "Backtest trust report" in (ROOT / "docs/TWO_WEEK_REVIEW_ko.md").read_text(encoding="utf-8")
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(tmp_path))
    first = hook.run("prompt", {"session_id": "s4", "prompt": "한국 백테스트 결과 보고해줘"})["hookSpecificOutput"]["additionalContext"]
    assert "'백테스트 신뢰도'" in first and "'미측정'" in first and "Backtest trust report" in first
    again = hook.run("prompt", {"session_id": "s4", "prompt": "다음 연구 ㄱㄱ"})["hookSpecificOutput"]["additionalContext"]
    assert "(재알림) 연구" in again and "'백테스트 신뢰도'" in again


def test_turn_close_reaches_every_layer(tmp_path, monkeypatch):
    """User rule 2026-12-21: each KR/US trading or research turn ends with what changed and the next step to beat the market."""
    core = (ROOT / "docs/HARNESS_CORE_ko.md").read_text(encoding="utf-8")
    assert "'턴 마무리'" in core and '"Turn close"' in core
    harness = (ROOT / "docs/TRADING_CHANGE_REVIEW_HARNESS.md").read_text(encoding="utf-8")
    section = harness.split("## Turn close", 1)[1].split("\n## ", 1)[0]
    for needle in ("**이번에 알게 된 것**", "**시장 이기기에 주는 뜻**", "**다음 개선 1순위**", "**정해 주실 것**",
                   "**Check the record before proposing.**", "새로 안 것 없음", "**A proposal is not approval.**"):
        assert needle in section, needle
    assert "Turn close" in (ROOT / "skills/prism-trading-change-review/SKILL.md").read_text(encoding="utf-8")
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(tmp_path))
    for prompt in ("미국 백테스트 다시 돌려줘", "다음 연구 ㄱㄱ", "손절 넓혀볼까"):  # first time, repeat, stock-only
        text = hook.run("prompt", {"session_id": "s5", "prompt": prompt})["hookSpecificOutput"]["additionalContext"]
        assert text.count("턴 마무리") == 1, prompt
    btc = hook.run("prompt", {"session_id": "s5", "prompt": "BTC 손절 바꿔줘"})
    assert "턴 마무리" not in btc["hookSpecificOutput"]["additionalContext"]
    edit = hook.run("edit", {"session_id": "s6", "tool_input": {"file_path": str(ROOT / "trigger_batch.py")}})
    assert "prism-trading-change-review" in edit["hookSpecificOutput"]["additionalContext"]
    assert "턴 마무리" not in edit["hookSpecificOutput"]["additionalContext"]  # file edits get the checklist only


def test_premise_breakdown_reaches_every_layer():
    """User rule 2026-12-26: a new direction starts by separating facts, unmeasured assumptions and user-set principles."""
    harness = (ROOT / "docs/TRADING_CHANGE_REVIEW_HARNESS.md").read_text(encoding="utf-8")
    section = harness.split("## 전제 분해", 1)[1].split("\n## ", 1)[0]
    for needle in ("**확인한 사실**", "**재지 않은 가정**", "**사용자가 정한 원칙**", "반대편에서 누가 왜 돈을 내주는가",
                   "가장 싸게 드러나는가", "실주문·SHADOW·LIVE는 '작은 실험'이 아니다", "판정도 승인도 아니다"):
        assert needle in section, needle
    for path in ("docs/HARNESS_CORE_ko.md", "docs/BTC_RESEARCH_WORKFLOW_ko.md",
                 "skills/prism-trading-change-review/SKILL.md", "skills/prism-btc-change-review/SKILL.md"):
        assert "전제 분해" in (ROOT / path).read_text(encoding="utf-8"), path
    for domain in ("research", "btc"):
        assert "전제 분해" in " ".join(hook.FULL[domain]), domain


def test_hook_never_fails_on_bad_input(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", type("S", (), {"read": lambda self: "not json"})())
    assert hook.main(["hook.py", "prompt"]) == 0
    assert capsys.readouterr().out == ""


def test_reset_after_compaction_restores_full_reminder(tmp_path, monkeypatch):
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(tmp_path))
    prompt = {"session_id": "s2", "prompt": "손절 바꿔줘"}
    hook.run("prompt", prompt)
    assert "(재알림)" in hook.run("prompt", prompt)["hookSpecificOutput"]["additionalContext"]
    assert hook.run("reset", {"session_id": "s2", "source": "compact"}) is None
    assert "(재알림)" not in hook.run("prompt", prompt)["hookSpecificOutput"]["additionalContext"]


def test_btc_profitability_review_preserves_winners_and_checks_direction():
    title = "수익 거래 보존과 신규 손실 개선"
    for path in ("docs/HARNESS_CORE_ko.md", "docs/BTC_RESEARCH_WORKFLOW_ko.md",
                 "skills/prism-btc-change-review/SKILL.md"):
        assert title in (ROOT / path).read_text()
    for reminder in (" ".join(hook.FULL["btc"]), hook.SHORT["btc"]):
        assert title in reminder and "롱·숏 대칭성" in reminder


def test_btc_review_feedback_on_first_and_repeat_prompts(tmp_path, monkeypatch):
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(tmp_path))
    for prompt in ("BTC 매매 복기", "비트코인 손실 연구", "BTCUSDT 수익"):
        response = hook.run("prompt", {"session_id": "feedback", "prompt": prompt})
        text = response["hookSpecificOutput"]["additionalContext"]
        for part in ("이번에 배운 교훈", "다음 개선 방향", "다음 검증 계획", "현재 상태"):
            assert text.count(part) == 1
        for part in ("수익 거래 보존", "강점 강화", "손실 원인", "보완안"):
            assert part in text
    stock = hook.run("prompt", {"session_id": "feedback", "prompt": "주식 손절 복기"})
    assert "BTC 마무리" not in stock["hookSpecificOutput"]["additionalContext"]
