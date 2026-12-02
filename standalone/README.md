# Unlimited-SVG Studio · By T8star

[中文](#中文) · [English](#english)

## 中文

Unlimited-SVG Studio 是本地 Windows 图片转 SVG 工作台。它直接读取共享权重，支持实时预览、续写、SVG 源码编辑和透明 PNG 导出。

1. 安装 Windows x64 版 Python 3.12 或 3.13，确认 `py` 或 `python` 可用。使用支持 CUDA 13.0 的 NVIDIA 驱动。[Python 官方下载](https://www.python.org/downloads/windows/)
2. 从 [GitHub Releases](https://github.com/T8mars/Comfyui-Unlimited-SVG-T8/releases/latest) 下载 `Unlimited-SVG-Studio-Windows-Lite-*.zip` 并解压。轻量包使用系统 Python，首次双击 `Install.cmd` 会联网下载 CUDA 版 PyTorch 等依赖，并在整合包目录建立虚拟环境。首次依赖下载约数 GB。
3. 双击 `Start.cmd`。在 **设置** 中指向现有模型目录、Hugging Face `hub` 缓存或单个权重文件，然后选择图片并生成。新用户可以下载单文件 W4A8 权重。原版 BF16 请保留权重、配置和 tokenizer。[模型下载](https://huggingface.co/t8star/Unlimited-SVG-Comfy)

生成文件自动保存到 `data/output/`。点击 **打开输出目录** 可直接查看。依赖安装完成后，`Start_Offline.cmd` 可以离线启动。

**自动更新**默认开启，也可在设置中关闭。Studio 在启动时检查 GitHub 最新稳定版，验证 Ed25519 签名和 SHA-256 后安装兼容更新。`Update.cmd` 可立即检查并下载更新，下次启动生效。模型路径、输入和输出保存在本地原目录。运行时发生变更时，请下载匹配的新轻量包并覆盖安装目录。

## English

Unlimited-SVG Studio is a local Windows image-to-SVG app. It loads shared weights and supports live previews, continuation, SVG source editing, and transparent PNG export.

1. Install 64-bit Python 3.12 or 3.13 for Windows and ensure `py` or `python` is available. Use an NVIDIA driver compatible with CUDA 13.0. [Official Python downloads](https://www.python.org/downloads/windows/)
2. Download and extract `Unlimited-SVG-Studio-Windows-Lite-*.zip` from [GitHub Releases](https://github.com/T8mars/Comfyui-Unlimited-SVG-T8/releases/latest). Double-click `Install.cmd` to download the CUDA build of PyTorch and the other dependencies into a virtual environment inside the bundle. The first dependency download is several GB.
3. Double-click `Start.cmd`. In **Settings**, select an existing model directory, Hugging Face `hub` cache, or checkpoint file. The single-file W4A8 model is a good starting point. Keep the configuration and tokenizer beside an original BF16 checkpoint. [Model downloads](https://huggingface.co/t8star/Unlimited-SVG-Comfy)

Generated files are saved under `data/output/`. Use **打开输出目录** to open that folder. After installation, `Start_Offline.cmd` starts Studio offline.

**Automatic updates** are enabled by default and can be turned off in Settings. On startup, Studio checks the latest GitHub release and verifies the Ed25519 signature and SHA-256 before installing a compatible update. `Update.cmd` checks and stages an update for the next launch. A new runtime requires the matching lightweight installer. Existing model settings and outputs stay under your local installation.

## T8star

- [B站](https://space.bilibili.com/385085361) · [YouTube](https://www.youtube.com/@T8star-Aix/) · [Hugging Face](https://huggingface.co/t8star)
- [API 注册（推广链接）](https://api.seedance.nz/sign-up?aff=5f4w) · [免费画廊](https://www.openzhenzhen.com) · [在线 AI 应用（邀请链接）](https://www.runninghub.ai/zh-cn/user-center/1907375370302308353/userPost?inviteCode=rh-v1121) · [ComfyUI 整合包（夸克）](https://pan.quark.cn/s/264edb7e36bd)

Studio ships the compute libraries it uses together with their upstream license. [ComfyUI v0.46.0 source](https://github.com/Comfy-Org/ComfyUI/tree/v0.46.0)
