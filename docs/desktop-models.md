# 桌宠的可选 Cubism 支持 / Optional Cubism desktop models

## 中文

1. 从 [Live2D 官方下载页](https://www.live2d.com/zh-CHS/sdk/download/web/)了解 Cubism SDK for Web 的许可条件。请自行确认使用权限，准备与模型版本兼容的官方 Core 和有权使用的模型。
2. 在源码版中，把官方 `Core/live2dcubismcore.min.js` 放在 `desktop-pet/cubism.js` 旁边，保留原文件名。重新打开桌宠。项目不附带或自动下载 Core。不要使用模型包附带的脚本。
3. 导入 `*.model3.json`，保留同目录下的相对路径和全部引用文件，包括 `.moc3`、PNG 纹理、表情和动作。需要 WebGL。若提示找不到 Core，请先检查文件名和位置。

支持常规网格、透明度、正反遮罩、普通／加色／乘色混合、按名称加权的表情和每组第一条动作。视线、眨眼和口型依赖模型参数。暂不处理物理、姿势文件、动作淡入淡出、音效、嵌套遮罩或高级混合与离屏分组。仅播放已导出的模型。

## English

1. Review the terms on the [official Cubism SDK for Web page](https://www.live2d.com/en/sdk/download/web/). Obtain a compatible Web Core and a model you have permission to use.
2. For a source checkout, copy the official `Core/live2dcubismcore.min.js` beside `desktop-pet/cubism.js` without renaming it. Reopen the pet. Core is neither bundled nor downloaded automatically. Never install scripts from a model pack.
3. Import the `*.model3.json` with all referenced files in their original relative locations, including the `.moc3`, PNG textures, expressions and motions. WebGL is required. If Core is unavailable, check the filename and location first.

Supports mesh opacity, regular and inverted masks, normal/additive/multiplicative blending, weighted named expressions and the first motion in each group. Gaze, blinking and lip sync depend on the rig. Physics, pose files, motion fades, sound cues, nested masks, advanced blending and offscreen groups are unsupported. Playback only, no model export.
