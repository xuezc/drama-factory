# 项目所用 ZCode Skills 备份

本目录备份 drama-factory 漫剧管线所依赖的 ZCode skills（原位置
`C:\Users\XUE\.zcode\skills\`），与 `drama_factory/image_providers.py` 的
`PROVIDERS` 三渠道一一对应：

| Skill | 生图渠道 | 要点 |
| --- | --- | --- |
| `agnes-ai-models/` | `agnes`（默认） | 文本 `agnes-2.5-flash`、图像 `agnes-image-2.5-flash`、视频 `agnes-video-2.5-flash`；文本与视频始终走 Agnes |
| `gptimg-image-provider/` | `gptimg` | haovio `gpt-image-2`，同步 OpenAI images API（generations/edits multipart），含画幅守卫经验 |
| `aixoras-image-provider/` | `aixoras` | 异步任务 API（edits/generations async + 轮询 tasks/{id}），默认 doubao-seedream-4.0 |

渠道 key 统一存放在项目根目录 `image_providers.json`（agnes 的 key 在
`agnes.config.json`），不在 skill 内。

skill 的安装位置为 `C:\Users\XUE\.zcode\skills\<skill-name>\`，恢复时将
对应目录整体拷回即可。
