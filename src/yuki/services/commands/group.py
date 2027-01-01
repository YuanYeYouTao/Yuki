"""The group command grammar shared with the pre-ingress recovery adapter."""

from yuki.domain.messages import InboundMessage

GROUP_USAGE = "/ai admin group <current|Space ID> enable|disable"
# `/ai off` and `/ai on` are the in-group spelling of the same Space switch.
GROUP_SWITCH = {"off": "group current disable", "on": "group current enable"}
GROUP_BOT_ACTIONS = {
    "bot show": (None, "查询本群账号的机器人标记"),
    "bot mark": (True, "标记本群机器人，避免相互触发"),
    "bot unmark": (False, "取消本群账号的机器人标记"),
}


def group_bot_argument(message: InboundMessage, argument: str) -> str:
    """A native mention is a separate argument even when no space precedes it."""
    end = len(message.text.rstrip())
    offset = end - len(argument)
    for item in reversed(message.mentions):
        if item.text_start < offset or message.text[item.text_end : end].strip():
            break
        end = item.text_start
    prefix = argument[: end - offset].rstrip()
    words = prefix.casefold().split()
    if words and words[0] == "group" and " ".join(words[1:]) in GROUP_BOT_ACTIONS:
        # The domain resolves the target from the original event in either entry point.
        return prefix
    return argument


def parse_group_command(argument: str) -> tuple[str, str] | None:
    parts = argument.split()
    if (
        len(parts) != 3
        or parts[0].casefold() != "group"
        or parts[2].casefold() not in {"enable", "disable"}
    ):
        return None
    return parts[1], parts[2].casefold()
