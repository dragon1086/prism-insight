"""Keep the shared agent guide, skill links and hooks working for both Claude Code and Codex."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = "tools/harness/hook.py"


def test_claude_md_imports_shared_guide():
    # With both files present Claude reads only CLAUDE.md, so AGENTS.md must be imported.
    assert (ROOT / "CLAUDE.md").read_text(encoding="utf-8").startswith("@AGENTS.md\n")


def test_skills_visible_to_both_hosts():
    for source in (ROOT / "skills").glob("*/SKILL.md"):
        name = source.parent.name
        head = source.read_text(encoding="utf-8").split("---")[1]
        assert f"name: {name}" in head and "description:" in head
        for host in (".claude/skills", ".agents/skills"):
            link = ROOT / host / name
            assert link.is_symlink() and (link / "SKILL.md").resolve() == source.resolve()


def test_hook_configs_call_shared_script():
    claude = json.loads((ROOT / ".claude/settings.json").read_text())["hooks"]
    codex = json.loads((ROOT / ".codex/hooks.json").read_text())["hooks"]
    for cfg in (claude, codex):
        commands = [h["command"] for e in ("UserPromptSubmit", "PreToolUse") for g in cfg[e] for h in g["hooks"]]
        assert any("hook.py\" prompt" in c for c in commands)
        assert any("hook.py\" edit" in c for c in commands)
        # exit 2 blocks the session in both hosts; a missing script must not
        assert all("|| true" in c for c in commands)


def _run_hook(tree):
    env = {k: v for k, v in os.environ.items() if k != "PRISM_HARNESS_ROOT"}
    return subprocess.run([sys.executable, str(tree / HOOK), "prompt"], input="payload", env=env,
                          capture_output=True, text=True, check=False)


def test_hook_hands_over_only_to_a_linked_personal_guide(tmp_path):
    tree, personal = tmp_path / "tree", tmp_path / "personal"
    for base in (tree, personal):
        (base / HOOK).parent.mkdir(parents=True)
    shutil.copy(ROOT / HOOK, tree / HOOK)
    (personal / "AGENTS.md").write_text("guide")
    (personal / HOOK).write_text(
        "import os, sys; print(sys.argv[1], sys.stdin.read(), os.environ['PRISM_HARNESS_ROOT']); sys.exit(2)")

    alone = _run_hook(tree)
    assert (alone.returncode, alone.stdout) == (0, "")

    (tree / "CLAUDE.local.md").symlink_to(personal / "AGENTS.md")
    linked = _run_hook(tree)
    assert linked.returncode == 0  # never blocks a session
    assert linked.stdout.split() == ["prompt", "payload", str(tree.resolve())]


def test_btc_review_guidance_is_kept():
    for path in ("docs/BTC_RESEARCH_WORKFLOW_ko.md", "skills/prism-btc-change-review/SKILL.md"):
        text = (ROOT / path).read_text(encoding="utf-8")
        assert "수익 거래 보존과 신규 손실 개선" in text and "전제 분해" in text, path
