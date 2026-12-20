"""Minimal communication between two subtasks that change one interface (offline count).

Scenario (A and B are two subtasks of one root Work, same initiator and grant):
  1. A leaves an ordinary note for B: "I renamed run_command's id field".
  2. A asks B a question owned by B: "Can your caller accept str | None?"
  3. B answers it.
  4. A corrects the note: "the field is optional, not renamed".
  5. B reports its result referencing A's change.

Three ways, counted from the current code paths (see README for file:line):
  relay    — via Yuki (parent): child→parent notes are silent notices
             (SubagentRepository.message, to_parent and not ask); ask wakes the parent;
             the parent forwards with message_task(id=…), which wakes the target.
  direct   — existing mechanism child→sibling: refused (owned_child_parent raises
             subtask_not_owned), and native executors (Codex/Claude) have no Yuki tools.
  minimal  — hypothetical supplement: message_task(id=sibling) inside one root Work,
             notes as silent notices, ask owned by the target and closed by reply_to.

Counts are mechanism facts under the stated delivery rules, not model behaviour: whether
a woken parent forwards at all, or reads a silent note later, is up to the model.
"""

from __future__ import annotations

import json
import sys

STEPS = [
    ("note", "A", "B"),
    ("ask", "A", "B"),
    ("answer", "B", "A"),
    ("correction", "A", "B"),
    ("result", "B", "parent"),
]


def relay(native: bool) -> dict[str, int | bool]:
    """Every item for a sibling passes through one parent model turn that forwards it."""
    parent_wakes = target_wakes = forwards = 0
    for kind, _sender, target in STEPS:
        if target == "parent":
            parent_wakes += 1  # a result card wakes the waiting parent (existing)
            continue
        # A native executor cannot send a note: its text reaches the parent only in a
        # result or question card, which wakes the parent; a Yuki worker's note is a
        # silent notice the parent reads at its next wake.
        if kind in {"ask", "answer"} or native:
            parent_wakes += 1
        forwards += 1
        target_wakes += 1  # message_task(id=target) is ready input for the target
    return {
        "parent_model_wakes": parent_wakes,
        "target_wakes": target_wakes,
        "forwarding_calls": forwards,
        "delivers_to_sibling": True,
        "question_owner_kept": False,  # the parent re-asks in its own name
    }


def direct(native: bool) -> dict[str, int | bool]:
    return {
        "parent_model_wakes": 1,  # only the final result
        "target_wakes": 0,
        "forwarding_calls": 0,
        "delivers_to_sibling": False,  # subtask_not_owned / no tools on native executors
        "question_owner_kept": False,
        "refused_calls": 0 if native else 4,
    }


def minimal(native: bool) -> dict[str, int | bool]:
    if native:
        # Native executors have no Yuki tool to call; the supplement does not reach them.
        return relay(native) | {"applicable": False}
    target_wakes = sum(1 for kind, _s, target in STEPS if kind in {"ask", "answer"})
    return {
        "parent_model_wakes": 1,
        "target_wakes": target_wakes,
        "forwarding_calls": 0,
        "delivers_to_sibling": True,
        "question_owner_kept": True,
        "applicable": True,
    }


def main() -> None:
    report = {
        executor: {
            "relay_via_yuki": relay(native),
            "existing_direct": direct(native),
            "minimal_supplement": minimal(native),
        }
        for executor, native in (("yuki_workers", False), ("native_executors", True))
    }
    text = json.dumps(report, indent=2, sort_keys=True)
    if len(sys.argv) > 1:
        with open(sys.argv[1], "w", encoding="utf-8") as stream:
            stream.write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
