"""Yuki's own frozen chat lines become user-side events, like every other chat event.

The public window and its selected representations froze Yuki's own sent messages as
``assistant`` text, so in context Yuki seemed to answer in plain text, never through
``send``. The renderer now gives every chat event the user-side role; this rewrites the
already frozen ``model_input`` items the same way so a current window does not keep the
old pattern until its next compact.

Only the role changes. Content, event IDs, key order and the compact JSON encoding stay
byte-identical, so the next commit of the same event still matches its selected
representation. ``prompt_projections.byte_size`` follows the shorter payloads. Paid
facts are not touched: Work journals and protocol objects, compact receipts in
``model_context_observations`` and model invocations keep what was actually sent.

Frozen SQL and JSON only; this migration imports no runtime module. Downgrade is a
no-op: the 0168 code reads user-side lines unchanged.
"""

import json

from alembic import op
from sqlalchemy import text

revision = "0169"
down_revision = "0168"
branch_labels = None
depends_on = None

_SHRINK = len("assistant") - len("user")


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _as_user(item: object) -> bool:
    if (
        isinstance(item, dict)
        and item.get("kind") == "model_input"
        and isinstance(item.get("message"), dict)
        and item["message"].get("role") == "assistant"
    ):
        item["message"]["role"] = "user"
        return True
    return False


def upgrade() -> None:
    connection = op.get_bind()
    chunks = connection.execute(
        text(
            "SELECT view_key, epoch_id, ordinal, payload_json FROM prompt_projection_chunks "
            'WHERE payload_json LIKE \'%"role":"assistant"%\''
        )
    ).all()
    shrink: dict[tuple[str, str], int] = {}
    for view_key, epoch_id, ordinal, payload in chunks:
        items = json.loads(payload)
        changed = sum(_as_user(item) for item in items)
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
        shrink[key] = shrink.get(key, 0) + changed * _SHRINK
    for (view_key, epoch_id), size in shrink.items():
        connection.execute(
            text(
                "UPDATE prompt_projections SET byte_size = byte_size - :size "
                "WHERE view_key = :view_key AND epoch_id = :epoch_id"
            ),
            {"size": size, "view_key": view_key, "epoch_id": epoch_id},
        )
    selections = connection.execute(
        text(
            "SELECT id, payload_json FROM model_context_selections "
            'WHERE payload_json LIKE \'%"role":"assistant"%\''
        )
    ).all()
    for identity, payload in selections:
        item = json.loads(payload)
        if _as_user(item):
            connection.execute(
                text("UPDATE model_context_selections SET payload_json = :payload WHERE id = :id"),
                {"payload": _dump(item), "id": identity},
            )


def downgrade() -> None:
    pass
