---
name: images-video
kind: feature
summary: 看图和看视频：你发的图片、动图、视频，以及她电脑上的图片，她怎样看、有什么上限。
keywords: 独立识图连接, 独立看图服务, 停用识图, model connection vision, 看图, 识图, 图片, 照片, 截图, 看视频, 视频, 动图, gif, 图里写了什么, 视觉, vision, view_file, vision.enabled
---
## 做什么

- 看聊天里的图片、动图和视频，读出图上的文字和内容。
- 看她电脑里或你电脑上的图片文件。
- 看完回答你问的那一点，比如“右下角写的是什么”。

## 怎么说

- 发图后问“这是什么？”
- 引用很早的一张图问“这里的报错是什么意思？”
- “看看这个视频第二分钟说了什么。”

## 谁能用

所有人。

## 限制

- 安装时只试文字连接。需要看图或直接看视频时，按服务实际支持的能力为主模型开启图片或视频输入。主模型会看图就由它看。主模型看不了图，她就会直说。另外能单独配一个看图服务，只用来认收藏的表情和给插件用，默认没开。
- 视频：主模型收视频，就整段交给它，多数连声音一起听。收不了，就截取画面看，听不到声音。
- 默认上限：视频 200 MB、10 分钟，一轮最多 5 张图。静态图、动图和视频截出的画面合计 32 帧，其中单个视频最多 16 帧。
- 聊天附件只留 24 小时，过期就看不到原件，要重新发。
- 文件名和旧摘要不算看过，她会说清自己看没看。

想让她画图或改图，见[画图](drawing.md)。

## 怎么配置独立识图连接

超级管理员用 `/ai admin model connection` 看已保存的独立连接。从已有 API 配置创建时沿用它的地址和密钥。更换独立连接或它的密钥后，从下一次独立识图开始生效。主模型能否直接看图仍由主模型决定。

需要更换独立识图时，明确告诉她要改哪条连接，确认服务提供兼容的 Chat Completions 接口。只添加供应商会保留已有设置。

想给独立识图换密钥，超级管理员本人私聊发 `/ai secret connection vision <密钥>`，请及时撤回平台原消息。

- `/ai admin model connection add vision main <模型ID>` 沿用 main 的 API 连接，添加看图服务。
- `/ai admin model connection edit vision model <模型ID>` 更换识图型号。
- `/ai admin model connection disable vision` 停用独立识图，改成 enable 重新启用。`/ai admin model connection delete vision` 移除这条连接，保留密钥，恢复原来的视觉设置。
- 独立连接存在时，以它的开关和型号为准。思考开关和预算用 `vision.thinking_enabled`、`vision.thinking_budget` 调整。
- 没有独立连接时，超级管理员可以直接让她调整 `vision.enabled` 和 `vision.model`，从下一次识图生效。修改 `vision.base_url` 需要重启。
- 调整图片下载上限、最长边、像素、预处理字节数和识图队列都无需重启。降低并发时，正在处理的图片可以继续完成。
- 可以告诉她“每张动图最多取 10 帧”。每张动图按 `vision.gif_max_frames` 抽帧，整轮合计仍受 `vision.max_frames_per_turn` 限制。

## 相关

- 工具：`view_file`。
- 设置：`/ai admin config list vision`，例如 `vision.video_max_duration_seconds`、`vision.max_images_per_turn`、`vision.enabled`。
- 单独看图服务的密钥有没有填：`/ai admin config get vision.api_key`。所有密钥项：`/ai admin config list secret`。都看不到密钥本身。
