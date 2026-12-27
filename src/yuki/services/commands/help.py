"""User-facing syntax of the self-service commands; management help is the catalog's."""

SELF_HELP = """Yuki 命令：
/ai help | ping | status | whoami
/ai new | compact [重点] | stop（当前会话；群内 new/compact 需要管理员资格）
/ai link [code]（私聊配对或关联本人账号）
/ai forgetme（另发一条消息确认后删除本人数据）
/ai secret auto|use|cancel|set|model|provider|connection|semantic|embedding（私聊，发后撤回）
  超管自动接入用 auto <密钥>，会试连，可能收费。其他用法见 /ai admin model keys。
  个人命令密钥用 set <名称> <值>。
/ai memory list|add|update|delete|evidence|show|explain|history|conflicts|correct|invalidate|restore
/ai preference list|set|delete
/ai automation list|completed|show|pause|resume|cancel|run|history
/ai plugin run <plugin_id> <command> [参数]
/ai admin help（查看状态、配置和用量；修改全局设置要管理员资格）"""
