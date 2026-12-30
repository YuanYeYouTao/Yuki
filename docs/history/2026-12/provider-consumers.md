# 私聊切换供应商后，哪些请求实际改了去向

2026-12-30 · 基线 `9c1707b6` · [#976](https://github.com/YuanYeYouTao/Yuki/issues/976) · [原任务书 M01–M04](phase3-management.md)

## 验收范围

用临时数据库、合成凭据、模拟 QQ 私聊和本地 HTTP 端点复跑。脚本给出模型选用的管理工具参数，Yuki 实际核对来源和权限、保存配置、加载服务并处理后续请求。对照目录、保存回执和接收端记录，逐笔检查目的地、模型及认证头。记录里只保留凭据是否相符。未查询生产账号，未调用付费模型。自然语言下模型会如何选择工具另见[首步实验](../experiments/phase3-replay-2026-12-29/README.md#L31-L36)。

## 文本用途

[私聊、插件会话、自省与 Dream](../../../tests/integration/test_provider_consumer_routes_e2e.py)复用同一个已打开的插件会话。自省走事件批处理，Dream 走增量计划和收尾。新建档案时从用途目录选取非主聊天的必选项，绘图另验。下表是实际收到请求的服务。

| 操作 | 写入密钥数 | 主聊 | 插件会话 | 自省 | Dream |
| --- | ---: | --- | --- | --- | --- |
| 新建并切换非主文本用途 | 1 | 原 | 新 | 新 | 新 |
| 还原路由 | 0 | 原 | 原 | 原 | 原 |
| 给新档案换密钥，仅切两项记忆 | 1 | 原 | 原 | 新 | 新 |
| 其余非主文本用途也切回 | 0 | 原 | 新 | 新 | 新 |
| 关闭并重新装配服务 | — | 原 | 新 | 新 | 新 |

本次回放记录 26 个业务 HTTP 请求，包含冷启动后主聊首选明确拒绝、原备用接手的两次请求。首备顺序及两把凭据均保留。四次变更的回执均为未试连，随后独立执行上述业务。请求数量只描述这次样本。

## 独立连接与共享配置

- [画图、向量和识图](../../../tests/integration/test_provider_independent_routes_e2e.py)同时保存画图和向量后，重启前仍用原自动绘图和旧向量。重启后校验生成文件、索引任务、向量查询的请求及命中，原 2 维和新 3 维索引分别保留同一条事实。绘图改回自动后向量仍走新连接，语音转写仍关闭。识图缺型号和协议不兼容均未保存。后台识图先走能看图的主模型，移除该能力后走独立连接。
- [共享密钥和语义接话](../../../tests/integration/test_model_impact_e2e.py)核对分离凭据、主备、绘图缺省、语义加载与其他连接待重启的差异。重启后已装配的语义客户端对本地服务发出请求，核对地址、凭据、请求型号和实际返回的型号。
- [独立转写端点](../../../tests/integration/test_management_provider_e2e.py)验证重启后请求的实际路径与认证头。[搜索回放](../../../tests/integration/test_external_search_e2e.py)分别检查主聊、插件会话、SDK 直调和已提交的工作。上述场景各自配置需要的能力，未从文本连接推断其他服务可用。

## 并发与恢复

[提交和重放](../../../tests/integration/test_provider_replay_authority_e2e.py)在选定原消息片段后、提交前分别撤权或由另一次写入只轮换密钥。实测返回 `capability_denied` 和 `version_conflict`，未写入过时路由或覆盖并发写入。成功热加载后再切回并轮换凭据，重放第一次工具调用仍显示原变更，当前目录和密钥保持第二次的结果，未增加审计或试连。

## 复跑

在仓库根目录运行以下命令。测试环境需要与项目一致的 Vec1 扩展。旧用例运行时也让本地模拟服务直连。

```sh
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost \
  .venv/bin/python -m pytest -q \
  tests/integration/test_provider_consumer_routes_e2e.py \
  tests/integration/test_provider_independent_routes_e2e.py \
  tests/integration/test_provider_replay_authority_e2e.py \
  tests/integration/test_model_impact_e2e.py \
  tests/integration/test_management_provider_e2e.py \
  tests/integration/test_yuki_model_settings_e2e.py \
  tests/integration/test_yuki_image_model_e2e.py \
  tests/integration/test_yuki_manage_catalog_e2e.py \
  tests/integration/test_handbook_e2e.py \
  tests/integration/test_external_search_e2e.py \
  tests/integration/test_yuki_model_auxiliary_e2e.py
```

本地分组复验共 63 项通过。复跑后在 `test-results/phase3/management/` 核对 `consumers.json`、`independent-draw-vector.json`、`independent-vision.json`、`routing.json`、`pending.json` 和 `apply-{revoke,rotate,replay}.json`。沿用[现行管理工具](../../architecture/control-plane-foundation.md)与[模型手册](../../../src/yuki/handbook/pages/models.md)，没有改动生产逻辑或部署配置。
