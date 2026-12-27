---
name: drawing
kind: feature
summary: 画图：让她画一张图，或照着你给的图修改，需要一个会画图的 API。
keywords: 画图, 画画, 画一张, 生图, 生成图片, P 图, 改图, 修图, 海报, 头像, 图生图, 换背景, 参考图, 作画, 画图模型, 画图配置, 生图模型, 改图模型, 画图默认比例, 图片格式, 横图, 竖图, draw, image generation, paint
---
## 做什么

按你的描述画图，或者照参考图改图。可以给几张参考图，也可以要方图、竖图或横图。

她画完先自己看一遍，合适才发给你。

## 怎么说

- “画一只在雨里打伞的猫，竖图。”
- “把这张照片的背景换成海边，人不要变。”
- “照这两张图的风格，画一张新年海报。”

改图要把原图发给她，或者引用那条消息。

## 用量怎么算

用 `yuki("usage today")` 查当天请求。供应商返回费用时按它的计费单位显示，没返回就标记未报费用，不能据此判断免费。最终扣款以供应商账单为准。

## 怎么打开

没有指定画图模型时，Yuki 会从已配置的连接中自动选择支持画图的服务商。只说[添加供应商](models.md)会保留已指定的画图模型和备用顺序。若要求切换主会话以外的用途，Yuki 会检查新服务商的画图预设。接入时不会试画，能否生成图片还取决于服务商给这把密钥开通的权限。

支持 OpenAI、Azure、阿里云百炼、智谱、火山方舟、MiniMax、OpenRouter、硅基流动、xAI、Gemini 和 Vertex。只有 DeepSeek、Kimi、Groq 或 Claude 的密钥时画不了，要再加一个。

## 查看和更换画图模型

“你画图用哪个模型？”用 `/ai admin model image` 看自动或指定模式、当前型号、备用顺序和缺少密钥的配置。查询不画图，也不验证供应商是否已开通。自动模式显示不带参考图时的首选，参考图多时会按张数选择能接收的模型。

超级管理员可以在聊天里让她配置，也可以按下面的步骤操作。

1. 用 `/ai admin model list` 找到已有的 API 配置。用 `/ai admin model discover <配置名>` 查询服务商列出的型号。服务商可能没有提供完整列表。
2. 用 `/ai admin model add paint <配置名> <画图模型ID> image_generation` 建立专用配置，沿用连接和密钥，超时设为十分钟。这一步不指定路由。
3. 用 `/ai admin model route image_generation paint` 选中它。要加备用，按顺序把备用配置名写在 paint 后面。
4. 用 `/ai admin model edit paint model <新型号>` 改型号。用 `/ai admin model route image_generation auto` 清除指定顺序，恢复自动选择。

想单独给画图模型换密钥，超级管理员本人私聊发 `/ai secret model paint <密钥>`。只改 paint，原来借用的配置不变。请及时撤回平台原消息，详见[模型密钥](models.md)。

已保存的设置从下一次画图起生效。正在画的图继续用原来的选择。

## 怎么分别设置生图和改图模型、默认比例和格式

假设画图用的 API 配置叫 paint。超级管理员可以单独修改下面几项。

- `/ai admin model edit paint model <生图型号>` 选择文生图模型。要是在聊天里也用 paint，修改这一项也会更换聊天模型。
- `/ai admin model edit paint image_edit_model <改图型号>` 只在有参考图时使用这个型号。生图和改图共用服务商和密钥。
- `/ai admin model edit paint image_aspect portrait` 默认画竖图。方图用 square，横图用 landscape。
- `/ai admin model edit paint image_format webp` 设置默认格式，也可以填 png 或 jpeg。
- `/ai admin model unset paint image_edit_model` 恢复原来的改图方式。用 `/ai admin model unset paint image_aspect` 清除比例，用 `/ai admin model unset paint image_format` 清除格式。

这次想换比例或格式，直接说“这张画横图，给我 PNG”即可，不影响下次。备用连接各用自己的默认值。部分服务商改图时不能选比例，或者不支持指定格式，实际格式以收到的图片为准。

## 谁能用

所有能和她说话的人，不限次数。设置只限超级管理员。

## 限制

- 每次按张付费，次数记在[用量](usage.md)里。ChatGPT 订阅不能用来画图。
- 画一张可能要一两分钟，她可以先做别的。
- 断线后不知道画没画成时，不会自动重画，免得付两次钱。
- 内容被服务商拒绝时，她会说明原因，不会换一家再试。
- 有的服务商会带水印，有的不能改图。
- 画真人要给照片，她不会凭印象猜长相。不能画动图。

## 相关

工具：`draw`、`send`。看图和看视频见[图片和视频](images-video.md)。
