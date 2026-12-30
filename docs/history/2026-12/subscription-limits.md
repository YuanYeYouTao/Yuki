# 本人 Codex 实例的订阅额度

基线 `51a4196c`，2026-12-30，对应 [#992](https://github.com/YuanYeYouTao/Yuki/issues/992)。

## 两个登录与事实来源

- Yuki 的 [Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) 登录向 `https://api.openai.com/v1` 授权。官方公开的模型目录和推理协议未提供各限额窗口，明确要求该接入不使用 ChatGPT backend-api。使用上限也可能仅针对当前应用，[429 不能确定整份套餐耗尽或重置时间](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)。保留 `model plan` 的本地估算及统计周期，提供[官方用量页](https://chatgpt.com/settings/usage)核对。绝不把令牌交给另一个端点。
- 本机原生 Codex 有独立登录。官方 [app-server 的 account/rateLimits/read](https://developers.openai.com/codex/app-server/#rate-limits-chatgpt) 返回原生实例的限额窗口，包含已用百分比、窗口分钟数和 Unix 秒重置时间。用该方法回答本人关于 Codex 的问题。不假设与 Yuki 同一账号、工作区或应用额度。查询不启动模型，不推断 Yuki 失败的原因，不切换路由。

## 任务与架构复审

1. 沿 `agent` 私聊目录显示自己的实例 ID，`agent limits <实例ID>` 由已有主工具和原生命令共用。本人来源和私聊由管理入口核验。沿实例 owner、当前设备、在线连接和本地实例的声明派发，授权共享和超管资格不代表账户归属。不猜默认电脑或按昵称挑选实例。
2. 连接器沿原实例的 Codex RPC 调用一次，跟随已有只读操作，不创建会话、委派、原生操作日志、轮询或缓存。保留设备协议范围，旧版未声明能力时明确提示更新。原生错误仅保留类别。连接器只返回窗口需要的字段和采集时间，不传原始账户对象、令牌、错误正文或多余元数据。
3. 展示窗口来源、长度、剩余百分比、带时区的重置和获取时间。新查询取新样本，原工具回复保留原时点。按官方多桶数据或旧版单桶读取，同一组不双算。不推算缺失值，单窗口归零不推及其他窗口。[app-server 的 usedPercent 已取整](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/src/protocol/v2/account.rs)，0% 显示与服务端明确的 `rateLimitReachedType` 分开说明。
4. 同步现行合同、手册问法及复跑证据。只用临时库与模拟 app-server，不使用生产凭据。

## 先验失败矩阵

| 情形 | 核对 |
| --- | --- |
| 管理员本人和普通成员本人各有同名多实例，群消息、其他人、超管或仅获共享者 | 只有本人私聊的目标实例接到读取，授权无效不触达原生端 |
| 旧连接器、离线、旧 RPC 不支持、原生拒绝、未登录与仅使用 API Key 的相同错误码、usageUnavailable、异常信息含账户 | 说明不可用或查询失败，不当零余额，不传原始错误 |
| 旧版单桶、多桶兼有旧投影、主次窗口、窗口缺失、未知窗口时长 | 多桶优先，窗口不重复，不写死五小时或周，缺失字段保持未知 |
| 正常有余、一个窗口耗尽、百分比舍入至零余量但没有限流回执、明确返回普通用量许可和未报告许可、缺失或非法百分比、无重置时间、重置时间超出日期范围 | 剩余按各自窗口展示，获取与重置时间含时区；未报告不能按零认定 |
| 账号信息和无关字段、重复查询、模型失败 | 检查跨端结果、工具结果与日志，不读取登录文件、不开会话、不买模型、不重放旧样本或改路由 |

复跑使用 `.github/workflows/quality.yml` 中本仓 Bot 与连接器配对的 Codex 测试。结果保存在 `test-results/codex-connector-delegation/`。

## 实施后复审与复跑

- 基线四项中三项先失败。原 `agent` 把查询当名称过滤，未显示实例 ID，`model plan` 也缺官方入口。既有无本人来源的私有查询限制可以复用。
- 第二轮查证 [Codex 官方协议](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/src/protocol/v2/account.rs)及[未登录与 API Key 对照](https://github.com/openai/codex/blob/main/codex-rs/app-server/tests/suite/v2/rate_limits.rs)。`ordinaryUsageAllowed` 缺失时不从时间和百分比推断。JSON-RPC 方法不存在和[有结构化原因的 usageUnavailable](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md#provider-spend-in-account-usage-reads)显示不支持。未登录和仅用 API Key 共用拒绝码，提示核对登录与配置，不匹配文案。
- [本人额度回放](../../../tests/integration/test_codex_connector_delegation_e2e.py)用真实私聊、管理工具、WSS、连接器与模拟 Codex。普通成员和超管各有两个同名实例，每组九次读取均到原选定实例。主窗口 90 分钟剩余 88%，次窗口 7 天剩余 0%，另一组剩余 50%。另覆盖取整、字段缺失、旧格式、原生失败、旧驱动能力、账号字段和错误正文不外传。两组结果分别保存在 `test-results/codex-connector-delegation/limits.json`、`limits-admin.json`。
- 连接器 Codex 和协议回归 109 项通过，4 项需可选真实环境，未运行。管理目录、授权、隔离配置与手册回放通过。未读取生产登录、发起真实额度查询或付费推理。原生 RPC 与连接器读取沿既有取消及断连出口。连接持续在线而原生 RPC 从不返回时仍会等待，未挪用其他模块的超时设置。

```sh
uv run pytest -q tests/integration/test_codex_connector_delegation_e2e.py \
  tests/integration/test_yuki_manage_e2e.py::test_sharing_only_exposes_the_granted_resource \
  tests/integration/test_yuki_manage_e2e.py::test_self_schedules_plugins_and_workers_only_read \
  tests/integration/test_yuki_model_settings_e2e.py::test_account_schedule_rates_and_authenticated_rebinding \
  tests/integration/test_yuki_manage_catalog_e2e.py tests/integration/test_handbook_e2e.py
(cd packages/yuki-agent-connector && uv run pytest -q tests/test_codex*.py tests/test_protocol5_receipts.py)
```
