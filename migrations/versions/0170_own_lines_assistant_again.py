"""Yuki's own frozen chat lines return to the assistant role (reverts 0169).

0169 moved every frozen own line to the user side. On Gemini adjacent user Contents
merge, so the whole public history became one user Content; Gemini's implicit cache
only carries a prefix across turns up to a model Content, and every turn's first request
paid for the full history again. The renderer is back to ``assistant`` for outbound
events; this rewrites the already frozen ``model_input`` items whose events are all
outbound the same way, so current windows regain their model boundaries at once.

Only the role changes. Content, event IDs, key order and the compact JSON encoding stay
byte-identical, so the next commit of the same event still matches its selected
representation. ``prompt_projections.byte_size`` follows the longer payloads. A line is
changed only when every one of its events exists and is outbound. Paid facts are not
touched: Work journals and protocol objects, compact receipts in
``model_context_observations`` and model invocations keep what was actually sent.

Frozen SQL and JSON only; this migration imports no runtime module. Downgrade is a
no-op: the 0169 code reads assistant lines unchanged.
"""

import json

from alembic import op
from sqlalchemy import bindparam, text

revision = "0170"
down_revision = "0169"
branch_labels = None
depends_on = None

_GROW = len("assistant") - len("user")
_USER_LINE = '%"kind":"model_input"%"role":"user"%'


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _user_line(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("kind") == "model_input"
        and isinstance(item.get("event_ids"), list)
        and bool(item["event_ids"])
        and isinstance(item.get("message"), dict)
        and item["message"].get("role") == "user"
    )


def _outbound(connection, items: list[dict]) -> set[int]:
    ids = sorted({event_id for item in items for event_id in item["event_ids"]})
    found: set[int] = set()
    query = text(
        "SELECT id FROM chat_events WHERE direction = 'outbound' AND id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    for offset in range(0, len(ids), 500):
        found.update(connection.execute(query, {"ids": ids[offset : offset + 500]}).scalars())
    return found


def _as_assistant(item: dict, outbound: set[int]) -> bool:
    if all(event_id in outbound for event_id in item["event_ids"]):
        item["message"]["role"] = "assistant"
        return True
    return False


def upgrade() -> None:
    connection = op.get_bind()
    chunks = [
        (view_key, epoch_id, ordinal, json.loads(payload))
        for view_key, epoch_id, ordinal, payload in connection.execute(
            text(
                "SELECT view_key, epoch_id, ordinal, payload_json FROM prompt_projection_chunks "
                "WHERE payload_json LIKE :pattern"
            ),
            {"pattern": _USER_LINE},
        )
    ]
    selections = [
        (identity, json.loads(payload))
        for identity, payload in connection.execute(
            text(
                "SELECT id, payload_json FROM model_context_selections "
                "WHERE payload_json LIKE :pattern"
            ),
            {"pattern": _USER_LINE},
        )
    ]
    candidates = [item for *_, items in chunks for item in items if _user_line(item)] + [
        item for _, item in selections if _user_line(item)
    ]
    if not candidates:
        return
    outbound = _outbound(connection, candidates)

    grow: dict[tuple[str, str], int] = {}
    for view_key, epoch_id, ordinal, items in chunks:
        changed = sum(_as_assistant(item, outbound) for item in items if _user_line(item))
        if not changed:
            continue
        connection.execute(
            text(
                "UPDATE prompt_projection_chunks SET payload_json = :payload "
                "WHERE view_key = :view_key AND epoch_id = :epoch_id AND ordinal = :ordinal"
            ),
            {
                "payload": _dump(items),
                "view_key": view_key,
                "epoch_id": epoch_id,
                "ordinal": ordinal,
            },
        )
        key = (view_key, epoch_id)
        grow[key] = grow.get(key, 0) + changed * _GROW
    for (view_key, epoch_id), size in grow.items():
        connection.execute(
            text(
                "UPDATE prompt_projections SET byte_size = byte_size + :size "
                "WHERE view_key = :view_key AND epoch_id = :epoch_id"
            ),
            {"size": size, "view_key": view_key, "epoch_id": epoch_id},
        )
    for identity, item in selections:
        if _user_line(item) and _as_assistant(item, outbound):
            connection.execute(
                text("UPDATE model_context_selections SET payload_json = :payload WHERE id = :id"),
                {"payload": _dump(item), "id": identity},
            )


def downgrade() -> None:
    pass
