---
name: her-computer
kind: feature
summary: 她的电脑：一台一直在的 Linux 电脑，能跑命令、写代码、装软件、存文件。
keywords: 她的电脑, 沙箱, 终端, 命令行, 跑代码, 执行命令, 装软件, linux, python, node, bash, sandbox, terminal, run_command, read_command, control_command, get_environment, 自己的电脑, 你的电脑, 有电脑
---
## 做什么

她有一台自己的 Linux 电脑，有管理员权限，能联网，有 Bash、Python、Node.js、Git 等。缺什么可以自己装。装过的软件和写过的文件，重启和升级后都在。

她可以跑很久的命令，也可以操作交互式程序。长命令先返回编号，之后按这个编号查输出、继续输入、中断或取消。结束任务时可以等它退出、让它留在后台或关闭它。

多项检查互不依赖时，可以告诉她“一起跑，最后汇总”。她可以用 `run_command(wait_for_result=false)`，拿到运行编号就继续启动下一项，再按编号检查结果。她的电脑和你连接的电脑都支持这个选项。

## 怎么说

- “写个脚本把这些图片批量改名。”
- “装个 ffmpeg，把视频转成 mp3。”
- “你电脑还剩多少空间？”

所有人都可以用 `/ai admin environment` 查环境状态、限额、运行中的命令数和上次还原结果。

## 谁能用

所有人都能请她用。整台电脑所有聊天共用一份，文件不按人分开。

## 三种大小

- `lite`：终端和文件。
- `headless`：再加一个没有画面的浏览器。
- `desktop`：再加可以看、可以接管的桌面。

由部署者用 `YUKI_SANDBOX_PROFILE` 选，以后能换，文件保留。

## 限制

- 这台电脑和 Bot 是分开的，也连不到部署它的主机和内网。
- 大家共用，不要把密码放在里面。
- 硬盘和主机共用，写满会影响聊天。
- 开机要自动运行的东西写在 `/etc/rc.local`。

## 相关

- 工具：`run_command`、`read_command`、`control_command`、`get_environment`。
- 看屏幕和用浏览器见[屏幕和浏览器](computer-screen.md)，备份见[电脑快照](computer-snapshots.md)。
- 在**你的**电脑上跑命令见[你的电脑](your-computer.md)。
