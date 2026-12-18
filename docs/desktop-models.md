# 桌宠的可选 Cubism 支持 / Optional Cubism desktop models

## 中文

在「设置 → 人格 → 桌宠」导入模型。可以选择 PNG、分层模型 .pet.json、Cubism .model3.json 或只含一个模型的 ZIP。支持普通存储和 Deflate 压缩，最多 512 项、96 MiB 展开内容，路径需为 UTF-8。引用文件必须在包内，保留相对目录。Cubism 仍需另行准备 Core。

- 单独换模型时，在当前人格选择或导入新模型。「管理模型」中的更新会替换所有引用它的人格，保留兼容的动作和表情。旧缓存保留在本机。删除前先解除所有绑定，删除只处理导入副本。
- 「启动时显示」决定下次启动时的显示状态。托盘的隐藏只对当前运行有效。Windows 全屏隐藏默认关闭，开启后会检测前台窗口是否覆盖整块显示器，视频和演示也适用。
- 在当前单聊显示桌宠，点设置中的表情或动作试播 5 秒。「回复」可连续输入，Enter 发送，Shift+Enter 换行，Esc 收起。可拖入或粘贴一张图片，语音识别结果先填入输入框。聊天、语音和图片沿用应用已配置的服务，试播和触摸在本机完成。

1. 从 [Live2D 官方下载页](https://www.live2d.com/zh-CHS/sdk/download/web/)了解 Cubism SDK for Web 的许可条件。请自行确认使用权限，准备与模型版本兼容的官方 Core 和有权使用的模型。
2. 在源码版中，把官方 `Core/live2dcubismcore.min.js` 放在 `desktop-pet/cubism.js` 旁边，保留原文件名。重新打开桌宠。项目不附带或自动下载 Core。不要使用模型包附带的脚本。
3. 导入 `*.model3.json`，保留同目录下的相对路径和全部引用文件，包括 `.moc3`、PNG 纹理、表情和动作。需要 WebGL。若提示找不到 Core，请先检查文件名和位置。

支持常规网格、透明度、正反遮罩、普通／加色／乘色混合、按名称加权的表情和每组第一条动作。视线、眨眼和口型依赖模型参数。暂不处理物理、姿势文件、动作淡入淡出、音效、嵌套遮罩或高级混合与离屏分组。仅播放已导出的模型。

## English

In Settings → Profiles → Desktop pet, import a PNG, layered .pet.json, Cubism .model3.json or a single-model ZIP. Use stored or Deflate entries, UTF-8 paths, up to 512 entries and 96 MiB expanded. Include referenced files at their relative paths. Cubism still needs Core.

- Select or import a different model to change one profile. Updating a library entry affects all linked profiles and retains compatible mappings. The previous cache stays local. Unbind all profiles before deleting an imported copy. Source files are left intact.
- Startup visibility applies on the next launch. Tray hiding lasts for this run. Optional Windows fullscreen hiding detects a foreground client covering its display, including videos and presentations.
- Show the active profile’s pet to preview expressions and motions for five seconds. Reply keeps the composer open. Enter sends, Shift+Enter inserts a line break and Esc collapses. Drop or paste an image, or dictate to fill the input. Chat, speech and images use the configured services. Touch and preview are local.

1. Review the terms on the [official Cubism SDK for Web page](https://www.live2d.com/en/sdk/download/web/). Obtain a compatible Web Core and a model you have permission to use.
2. For a source checkout, copy the official `Core/live2dcubismcore.min.js` beside `desktop-pet/cubism.js` without renaming it. Reopen the pet. Core is neither bundled nor downloaded automatically. Never install scripts from a model pack.
3. Import the `*.model3.json` with all referenced files in their original relative locations, including the `.moc3`, PNG textures, expressions and motions. WebGL is required. If Core is unavailable, check the filename and location first.

Supports mesh opacity, regular and inverted masks, normal/additive/multiplicative blending, weighted named expressions and the first motion in each group. Gaze, blinking and lip sync depend on the rig. Physics, pose files, motion fades, sound cues, nested masks, advanced blending and offscreen groups are unsupported. Playback only, no model export.
