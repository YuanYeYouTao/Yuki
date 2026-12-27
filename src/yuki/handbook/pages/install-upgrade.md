---
name: install-upgrade
kind: feature
summary: 安装和升级：怎么装一个 Yuki、换到新版本、换她电脑的大小。
keywords: 安装, 部署, 升级, 更新, 新版本, 怎么装, 搭一个, 自己部署, 服务器, docker, 配置要求, 内存, install, upgrade, yuki setup
---
## 做什么

她是开源的，每个人都能自己部署一个，需要 Docker 和一个模型 API。普通 x86 机器和 ARM 机器都行。装她的人自动是超级管理员。

## 怎么说

- “我也想要一个你，怎么装？”
  - 在自己电脑上：装 Docker 和 Yuki Desktop，选“在本机部署 Yuki”，照着填。
  - 在云服务器上，不想敲命令：桌面端选“部署到我的伺服器”，填 Linux 服务器的地址和账号，它自己装好、自己配对。
  - 在服务器上自己装：Linux 和 macOS 下载并运行 `install.sh`，Windows 用 `install.ps1`，再用给出的配对码连桌面端。
- “怎么升级？”桌面端部署的，在「設定 → 連線」里检查和升级。自己装的，在原来的部署目录运行新版本的安装器。数据和设置都会保留，数据库会自动更新。

## 她的电脑选多大

- `lite`：约 512 MB 内存，终端和文件。
- `headless`：约 1 GB，加浏览器。
- `desktop`：约 3 GB，加可以看、可以接管的桌面。

以后要换，改 `.env` 里的 `YUKI_SANDBOX_PROFILE`，再运行 `docker compose up -d`。

问“有新版吗”，她会用 `yuki("update")` 比较正式版。查询不会安装更新。

## 谁能用

部署者。她不能自己升级自己。

## 限制

- 升级前先[备份](backup.md)，并看对应版本的升级指南。
- 升级会重启，登记过的任务会自己接着做。正在跑的定时安排可能丢掉这一次。
- 升级后不能直接换回旧版本，数据库已经变了。

## 相关

详细步骤在 `docs/install.md` 和 `docs/upgrade-4.2.1.md`。重新配置：`yuki setup`。每一版改了什么，见[更新日志](changelog.md)。
