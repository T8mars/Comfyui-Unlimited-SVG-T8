# Unlimited-SVG T8

**中文** · [English](README.en.md)

把位图重绘成可编辑的 SVG。在 ComfyUI 进程内直接加载 Baidu Unlimited-SVG 的本地 `safetensors` 权重。支持官方 BF16、W4A8、W6A8 和 INT8，模型可跨安装共享。

## 安装

1. 在 ComfyUI 节点管理器搜索 **Unlimited-SVG T8**，安装后重启。包 ID 为 `unlimited-svg-t8`。
2. 从 [Hugging Face 模型仓库](https://huggingface.co/t8star/Unlimited-SVG-Comfy)下载所需权重，放到 `ComfyUI/models/unlimited_svg/`。初次使用可选单文件 W4A8。BF16 请保留完整快照及 tokenizer。
3. 打开 ComfyUI 左侧的 **Unlimited-SVG** 工作台，选图并点击 **矢量化**。也可在高级设置中打开[示例工作流](workflows/01_basic_image_to_svg.json)。

手动安装时，在 `ComfyUI/custom_nodes/` 下运行 `git clone https://github.com/T8mars/Comfyui-Unlimited-SVG-T8.git`，然后使用 ComfyUI 自带的 Python 安装本仓库的 `requirements.txt`。

使用共享模型时，把目录（也可用 Hugging Face 的 `hub` 缓存目录）加到 `extra_model_paths.yaml` 的 `unlimited_svg`，或用 `unlimited_svg_file` 指向单个权重文件。保存后重启 ComfyUI。向已配置的目录新增权重后，可在工作台直接刷新模型。

## 主要功能

- **生成与编辑**　预设、实时预览、中断续写、SVG 源码编辑和透明 PNG 导出。
- **原生节点**　图像编码复用、SVG 清理、栅格化与对比、分区重绘、从视频生成 SVG 动画。
- **动画导出**　绘制回放、GIF、WebM 和批量 ZIP。

原生工作流可用 **Load Unlimited-SVG Model**、**Load Image** 和 **Image to SVG (Unlimited-SVG)** 连接 **Save SVG**。验证基线为 ComfyUI 0.46.0 和 Windows NVIDIA。可用显存和解码速度随模型、分辨率及硬件变化。

## 独立 Windows 工作台

**Unlimited-SVG Studio · By T8star** 直接打开本地图片、生成和编辑 SVG，并使用共享模型路径。

1. 安装 Windows x64 版 Python 3.12 或 3.13。 [Python 官方下载](https://www.python.org/downloads/windows/)
2. 解压 `Unlimited-SVG-Studio-Windows-Lite-*.zip`，运行 `Install.cmd` 安装依赖，再双击 `Start.cmd`。[GitHub Releases](https://github.com/T8mars/Comfyui-Unlimited-SVG-T8/releases/latest)
3. 在 **设置** 中选择模型。SVG 自动保存至 `data/output/`。Studio 默认检查签名更新，可在设置中关闭或运行 `Update.cmd` 手动检查。[独立版安装和更新说明](standalone/README.md)

## ComfyUI Windows 整合包

在已有 ComfyUI 中，可以从节点管理器安装或下载原生节点 ZIP。 [GitHub Releases](https://github.com/T8mars/Comfyui-Unlimited-SVG-T8/releases) · [ComfyUI 整合包（夸克）](https://pan.quark.cn/s/264edb7e36bd)

## T8star

- [B站](https://space.bilibili.com/385085361) · [YouTube](https://www.youtube.com/@T8star-Aix/) · [Hugging Face](https://huggingface.co/t8star)
- [API 注册（推广链接）](https://api.seedance.nz/sign-up?aff=5f4w) · [免费画廊](https://www.openzhenzhen.com) · [在线 AI 应用（邀请链接）](https://www.runninghub.ai/zh-cn/user-center/1907375370302308353/userPost?inviteCode=rh-v1121)

项目采用 [MIT 许可证](LICENSE)。模型源自 [Baidu Unlimited-SVG](https://github.com/baidu/Unlimited-SVG)，原生推理基于 [NidAll 的 ComfyUI 集成](https://github.com/NidAll/ComfyUI-Unlimited-SVG)。详见 [NOTICE](NOTICE)。
