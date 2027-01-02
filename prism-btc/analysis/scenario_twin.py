"""Pin native replay to a read-only observation of the demo decision host."""
import hashlib
import json
from pathlib import Path
import re
import shlex
import sys

from live.scenario_demo_policy import SETTING_KEYS, validate_replay_settings


def source_digest(root):
    package = root / "prism-btc"
    files = list((root / "utils").glob("btc*.py"))
    # Live review recording and verification import this shared implementation.
    files.append(package / "analysis" / "scenario_review_tape.py")
    for name in ("live", "engine", "core", "collector", "backtest"):
        files.extend((package / name).rglob("*.py"))
    hashes = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in sorted(files)}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def check_schedule(crontab):
    jobs = []
    for line in crontab.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "live.scenario_runner" not in line:
            continue
        fields = shlex.split(line, comments=True)
        if "live.scenario_runner" not in fields:
            raise ValueError("unrecognized_demo_schedule")
        args = fields[fields.index("live.scenario_runner") + 1:]
        jobs.append((fields[:5], sorted(arg for arg in args if arg.startswith("--"))))
    expected = [
        (["*/5", "*", "*", "*", "*"], sorted(["--execute", "--calculated-review",
          "--prepared-entry-plans", "--demo-fee-reference", "--entry-contract"])),
        (["*"] * 5, ["--protect-only"]),
    ]
    if sorted(jobs) != sorted(expected):
        raise ValueError("demo_schedule_mismatch")


def observe(root, head, cron):
    from live.shared_entry_coordinator import configuration_environment
    if not re.fullmatch("[0-9a-f]{40}", head):
        raise ValueError("invalid_demo_revision")
    check_schedule(cron)
    env = configuration_environment()
    return dict(head=head, source=source_digest(root),
                schedule=hashlib.sha256(cron.encode()).hexdigest(),
                settings=validate_replay_settings({key: env.get(key) for key in SETTING_KEYS}))


def verify(root, deployment):
    if (not isinstance(deployment, dict) or set(deployment) != {"head", "source", "schedule", "settings"}
            or not isinstance(deployment["head"], str) or not re.fullmatch("[0-9a-f]{40}", deployment["head"])
            or not isinstance(deployment["schedule"], str) or not re.fullmatch("[0-9a-f]{64}", deployment["schedule"])):
        raise ValueError("explicit_demo_deployment_required")
    for name in ("live", "core", "engine", "backtest"):
        module = sys.modules.get(name)
        if module is not None and (not getattr(module, "__file__", None) or
                                   Path(module.__file__).resolve().parent != root / "prism-btc" / name):
            raise ValueError("mixed_replay_source")
    tape = sys.modules.get("analysis.scenario_review_tape")
    if tape is not None and (not getattr(tape, "__file__", None) or
            Path(tape.__file__).resolve() != root / "prism-btc" / "analysis" / "scenario_review_tape.py"):
        raise ValueError("mixed_replay_source")
    if deployment["source"] != source_digest(root):
        raise ValueError("demo_source_mismatch")
    return validate_replay_settings(deployment["settings"])


def matches_baseline(contract):
    """Require the entire native, unsampled contract, not just a profile label."""
    from analysis.scenario_replay import contract_for
    if (not isinstance(contract, dict) or contract.get("path") not in ("OHLC", "OLHC")
            or any(type(contract.get(k)) is not int or contract[k] % 300000 for k in ("start_ms", "end_ms"))
            or not 0 < contract["start_ms"] < contract["end_ms"]
            or type(contract.get("initial_equity")) not in (int, float)
            or not 0 < contract["initial_equity"] < float("inf")
            or not isinstance(contract.get("observed_data"), dict)
            or not isinstance(contract.get("initial_state"), dict)
            or not isinstance(contract.get("data_hash"), str)
            or not re.fullmatch("[0-9a-f]{64}", contract["data_hash"])):
        return False
    try:
        expected = contract_for(
            {key: contract[key] for key in ("start_ms", "end_ms", "data_hash")},
            contract["path"], 1., contract["initial_equity"],
            observed_manifest=contract["observed_data"].get("provider_manifest"),
            market_input_mode=contract["observed_data"].get("mode"),
            initial_state=contract["initial_state"]["profile"],
            deployment=contract["deployment"],
            initial_fee_context=contract.get("initial_fee_context"),
        )
        return json.dumps(contract, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True, allow_nan=False)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


if __name__ == "__main__":
    print(json.dumps(observe(Path.cwd(), sys.argv[1], sys.stdin.read().strip())))
