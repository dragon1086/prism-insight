"""Advisory goal examples for the prices and sized targets in a prepared layout."""

from live.scenario_analysis_frames import AUTHORITY_FRAMES
from live.scenario_entry_goal import GoalConsistencyRejection, validate_goal_pair


def examples_for_layouts(menu, context):
    source = (context.get("entry_goal_source") or {}).get("levels", {})
    if context.get("entry_contract_version") != 2 or not source:
        return []
    references = [(name, point) for name, point in source.items()
                  if name.split(".", 1)[0] in AUTHORITY_FRAMES]
    examples = []
    for layout in menu["layouts"]:
        goals = {}
        for size in layout["sizing_examples"]:
            targets = [dict(layout["take_profits"][index], fraction=fraction)
                       for index, fraction in zip(size["target_indices"], size["target_fractions"], strict=True)]
            if not targets:
                continue
            far = (min if layout["side"] == "SHORT" else max)(t["price"] for t in targets)
            plan = dict(action="OPEN", side=layout["side"],
                        entries=[dict(price=layout["entry_price"], quantity=size["quantity"])],
                        take_profits=targets)
            for name, point in sorted(references, key=lambda ref: (
                    abs(ref[1]["price"] - far), AUTHORITY_FRAMES.index(ref[0].split(".", 1)[0]))):
                frame, phase, ma = name.split(".")
                for mode in ("BOUNDED_BEFORE", "REFERENCE_EXTENSION"):
                    if mode in goals:
                        continue
                    reference = dict(frame=frame, phase=phase, ma=ma)
                    plan["entry_contract"] = {"goal": dict(mode=mode, reference=reference)}
                    try:
                        validate_goal_pair(plan, None, context)
                    except GoalConsistencyRejection:
                        continue
                    goals[mode] = dict(reference=reference, price=point["price"],
                                       target_ids=[t["id"] for t in targets])
                if len(goals) == 2:
                    break
            if len(goals) == 2:
                break
        if goals:
            examples.append(dict(layout_id=layout["id"], examples=goals))
    return examples
