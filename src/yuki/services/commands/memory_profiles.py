"""Private views of profile versions and the memory layers used in a conversation."""

from __future__ import annotations

from yuki.admin.models import AdminActor
from yuki.memory.profile_admin import diff_entries
from yuki.memory.profiles import ProfileAudience, ProfileConflict, ProfileValidationError
from yuki.services.admin.memory_admin import MemoryAdminService
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.results import PAGE


async def profile_command(
    service: MemoryAdminService,
    actor: AdminActor,
    layer: str,
    action: str,
    target: str,
    options: list[str],
    prefix: str,
) -> str:
    person = await service.profile_target(actor, target)
    if layer != "profile":
        if options:
            raise UsageProblem()
        title = "常驻记忆" if layer == "resident" else "经历目录"
        status = await service.memory_layer_status(person, layer)
        return title + "：" + "，".join(f"{key} {value}" for key, value in status.items())
    if not options or options[0] not in ("private", "public"):
        raise UsageProblem("请选择 private 或 public 画像。")
    audience: ProfileAudience = "private" if options[0] == "private" else "public"
    versions = options[1:]
    size = {"diff": 2, "rollback": 1}.get(action, 0)
    if len(versions) != size and not (action == "history" and len(versions) == 1):
        raise UsageProblem()
    if not all(item.isdecimal() and int(item) > 0 for item in versions):
        raise UsageProblem("版本号应是正整数。")
    scope = f"user {target} " if target != actor.person_id else ""
    suffix = f"{scope}{audience}"
    if action in {"show", "history", "diff"}:
        return await _view(
            service, person, action, audience, versions, f"{prefix}memory profile history {suffix}"
        )
    try:
        change = await service.change_profile(
            actor, person, audience, action, int(versions[0]) if versions else None
        )
    except ProfileValidationError as exc:
        raise CommandRefused("not_found", "没有找到该画像版本。") from exc
    except ProfileConflict as exc:
        raise CommandRefused("version_conflict", "画像已经更新，请查看后再操作。") from exc
    statuses = {True: "锁定", False: "解锁"}
    previous, after = change["previous"], change["version"]
    state = statuses[change["locked"]]
    back = "lock" if change["was_locked"] else "unlock"
    undo = f"{prefix}memory profile {back} {suffix}"
    if previous != after:
        undo = f"{prefix}memory profile rollback {suffix} {previous}，再用 {undo}"
    return (
        f"画像 v{previous}（{statuses[change['was_locked']]}）→ v{after}（{state}）。"
        f"跳过 {change['dropped']} 条依据失效的内容。已保存，下次夜间整理后对话生效。"
        f"撤回：{undo}。"
    )


async def _view(
    service: MemoryAdminService,
    person: str,
    action: str,
    audience: ProfileAudience,
    versions: list[str],
    history: str,
) -> str:
    store = service.profiles
    if action == "show":
        row = await store.load(person, audience)
        if row is None:
            return "还没有这份画像。"
        state = "锁定" if row.locked else "交给夜间整理"
        return "\n".join(
            [
                f"{audience} 画像 v{row.current_version}（{state}）",
                *(item.text for item in row.entries),
                *(f"话题：{item.text}" for item in row.topics or ()),
            ]
        )
    if action == "history":
        rows = await store.history(
            person, audience, newest=PAGE + 1, before=int(versions[0]) if versions else None
        )
        lines = [
            f"v{item.version} {item.created_at:%Y-%m-%d} {item.source}，{len(item.entries)} 条"
            for item in rows[:PAGE]
        ]
        if len(rows) > PAGE:
            lines.append(f"下一页：{history} {rows[PAGE - 1].version}")
        return "\n".join(lines) or "还没有画像历史。"
    old = await store.load_version(person, audience, int(versions[0]))
    new = await store.load_version(person, audience, int(versions[1]))
    if old is None or new is None:
        raise CommandRefused("not_found", "没有找到该画像版本。")
    diff = diff_entries(old.entries, new.entries)
    return "\n".join(
        [
            f"v{old.version} → v{new.version}，{diff.unchanged} 条未变",
            *(f"新增：{item.text}" for item in diff.added),
            *(f"移除：{item.text}" for item in diff.removed),
            *(f"改写：{before.text} → {after.text}" for before, after in diff.rewritten),
            *(["条目调整了顺序"] if diff.reordered else []),
        ]
    )
