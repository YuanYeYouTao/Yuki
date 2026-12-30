# QQ 图片出站调度复核（#790）

## 事实与边界

- [首次发送](../../../src/yuki/social/service.py)和[按原计划续发](../../../src/yuki/social/continuation.py)已经通过 `asyncio.to_thread` 调 [WorkspaceStore.read_bytes](../../../src/yuki/workspace/store.py)，按不可变快照取完整字节。文件走 [OneBot 原有交接目录](../../../src/yuki/adapters/onebot/social.py)，写入已在线程中处理。保留原路由、真实平台回执、上传次序和取消清理。
- 同一个 OneBot 协议有三处同步构造图片段。[OneBotSocialOperations](../../../src/yuki/adapters/onebot/social.py) 负责工具和插件的实际派发，[OneBotSender、OneBotRouteSender](../../../src/yuki/adapters/onebot/sender.py) 分别服务原入口和已验证连接。三处都在事件循环执行 Base64、ASCII 解码和前缀拼接。
- 实测 16 MiB 原同步编码最长停顿中位数 10.71 ms，整段交给线程池仍为 10.60 ms，逐块交给线程池耗时 12.43 ms。按标准库复制缓冲区的三字节组切分、块间让出事件循环的停顿为 0.88 ms，总耗时 10.88 ms（本地五轮，见 test-results/speed/media-options.json）。据此三处复用适配层编码，memoryview 切片不复制原图，非末块保持 Base64 三字节对齐。原协程按顺序在原连接派发，小图不额外让出，纯文字和文件不进入编码。无新下载、转发、容量门槛、重发、调度器或跨平台接口。
- [TransportMedia](../../../src/yuki/gateway/social.py) 的交付单位仍是完整字节。整件读取、Base64 展开、原生 JSON 序列化和 Python GIL 持有仍可能造成内存峰值或停顿。流式交接涉及来源、快照校验和接收端协议，留在 #790，不能仅以线程切换宣布解决。

## 先验失败矩阵

| 条件 | 可证伪结果 |
| --- | --- |
| 三种真实适配器发送图片，大图编码期间另一个协程等待 | 其他任务不能推进或首次让出时已触发网关即失败。记录让出执行和派发时序，不以毫秒阈值代替。 |
| 引用、文字、二进制图片、表情和多图 | 核原顺序、逐字节反解、表情标记、目标、单次原生派发及实际回执，路由发送不额外添加表情字段。 |
| 编码中取消、底层编码异常 | 不触发网关或重试，取消原样上抛；保留入口既有的异常包装。 |
| 纯文字和文件 | 不编码。QQ 私聊和群文件沿既有交接路径，确认交接文件被回收及平台真实回执。 |
| 真实字节调度对照 | 比较相同大小和相同输出的旧、新路径事件循环停顿，单列耗时与残余，不将微测视作线上收益。 |

## 验收

[三条原生出口对照](../../../tests/integration/test_onebot_image_scheduling_e2e.py)在旧实现均先派发后让出。改动后逐字节反解一致，取消及编码异常时网关零调用。合并现有消息身份、文件交付和私聊／群聊表情测试共 32 项通过，包含文件回收、快照重放、原生目标与回执。复现命令如下。

```sh
python -m pytest -q -o tmp_path_retention_policy=failed tests/integration/test_onebot_image_scheduling_e2e.py tests/unit/test_message_transport_identity.py tests/integration/test_send_path_delivery.py tests/unit/test_social_illustrations.py::test_qq_library_sticker_reaches_native_small_sticker_payload_only
```

本地证据在 `test-results/speed/media-*`。应用导入后以当前 `image_file` 与原整串编码交替 7 轮，0.5 ms 定时协程记录最大调度间隔，表中时长取中位数。峰值为另测 Python 分配，排除已存在的原图和之后的网关序列化。所有样本另加 1 字节，校验尾部填充。

| 原始体积 | 最长间隔 ms 原→新 | 编码总耗时 ms 原→新 | 额外峰值 MiB 原→新 |
| --- | --- | --- | --- |
| 256 KiB | 0.157 → 0.174 | 0.157 → 0.174 | 0.667 → 0.668 |
| 4 MiB | 2.663 → 0.771 | 2.663 → 2.804 | 10.667 → 10.669 |
| 16 MiB | 10.765 → 0.924 | 10.765 → 11.371 | 42.667 → 42.672 |

在项目锁定的 CPython 3.12 上采用 `shutil.COPY_BUFSIZE` 个三字节组。该常量未在当前 typeshed 导出。以 `io.DEFAULT_BUFFER_SIZE` 个组让出过频，16 MiB 样本总耗时 21.838 ms。最终仍需把各段合成一个字符串，单独记录实际 `join` 调用耗时，4 和 16 MiB 分别为 0.075 和 0.439 ms。只改善大图编码期间其他协程的调度机会，未降低整件内存需求，未实测公网链路。
