---
name: connector-commands
kind: feature
summary: 连接器命令：不用桌面端，用命令把自己的电脑连上她、登记编码 Agent、看日志。
keywords: 连接器, 命令行连接, 没有桌面怎么连, linux 服务器连接, 登记 codex, 连接器日志, 开机自动连, 换服务器地址, yuki-agent-connector, connector cli, service install, 不装桌面端
---
## 做什么

连接器是装在你电脑上的小程序，让她能用这台电脑。Yuki Desktop 自带一份，平时在「設定 → 這台電腦」点几下就行。没有桌面，或者想自己管，就用命令。

Windows、macOS 和 Linux 的命令完全一样。

## 怎么说

命令要在你自己的电脑上敲。也可以先对她说“我想把这台电脑连上你”，让她告诉你步骤。

## 第一次连接

1. 装好连接器的安装包，需要 Python 3.12。
2. 配对：`yuki-agent-connector pair --url <她的地址> --label <电脑名字>`，然后填配对码。配对码由部署者在服务器上取：`yuki admin client pair --person <Person ID> --purpose connector`。
3. 允许跑命令和读写文件：`yuki-agent-connector full-access --enabled true`。
4. 登录后自动连：`yuki-agent-connector service install`，再 `yuki-agent-connector service start`。

第 4 步在 Windows 上用任务计划程序，在 macOS 上用 LaunchAgent，在 Linux 上用 systemd 用户服务。只想临时连一下，用 `yuki-agent-connector run`。

## 登记编码 Agent

1. 查找已安装的 Codex 用 `yuki-agent-connector discover`。查找 Claude Code 或 ACP 程序用 `yuki-agent-connector discover --driver claude` 或 `yuki-agent-connector discover --driver acp`。查找时不会启动它们。
2. 登记：`yuki-agent-connector instance add --label <名字> --driver codex --command <程序路径>`，driver 也可以是 claude 或 acp。Windows 上要写真正的 exe 路径。
3. 用 `yuki-agent-connector doctor` 检查已登记的程序。只查一个实例时，用 `yuki-agent-connector diagnose --instance <实例ID>`。检查可能启动程序或核对登录状态，不发模型任务。能握手也不保证有额度。

用 `yuki-agent-connector instance list` 查实例编号，`yuki-agent-connector instance configure` 从标准输入读取一份 JSON 配置，`yuki-agent-connector instance remove <实例ID>` 取消登记。

## 出问题时

- 看连接器状态用 `yuki-agent-connector status`。查登录后自动启动的服务用 `yuki-agent-connector service status`，停止或卸载用 `yuki-agent-connector service stop|uninstall`。
- 看日志：`yuki-agent-connector logs`。
- 她换了地址：`yuki-agent-connector server --url <新地址>`，重启连接器后生效。改址只适用于同一台 Yuki 换地址，桌面端的连接地址要另改。

## 谁能用

电脑的主人。

## 限制

- 连接器比她旧太多会连不上，更新较旧的那一边。
- 这是当前用户的服务。能否在注销后继续运行取决于操作系统和服务设置。

## 相关

能做什么、各系统的差别见[你的电脑](your-computer.md)。说明在 `docs/operations/local-agent-connector.zh-CN.md`。
