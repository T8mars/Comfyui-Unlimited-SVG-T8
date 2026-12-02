# Unlimited-SVG T8

[中文](README.md) · **English**

Turn bitmap images into editable SVG. The native ComfyUI nodes load Baidu Unlimited-SVG `safetensors` directly in the ComfyUI process. They support official BF16 and W4A8, W6A8, and INT8 conversions. Checkpoints can be shared across installations.

## Install

1. Search for **Unlimited-SVG T8** in ComfyUI Manager, install it, and restart ComfyUI. The package ID is `unlimited-svg-t8`.
2. Download your chosen checkpoint from [Hugging Face](https://huggingface.co/t8star/Unlimited-SVG-Comfy) to `ComfyUI/models/unlimited_svg/`. The single-file W4A8 variant is a good starting point. For BF16, keep the full snapshot together with its tokenizer.
3. Open the **Unlimited-SVG** sidebar, select an image, and choose **Vectorize**. The [example workflow](workflows/01_basic_image_to_svg.json) is also available from the sidebar's advanced settings.

For a manual install, run `git clone https://github.com/T8mars/Comfyui-Unlimited-SVG-T8.git` under `ComfyUI/custom_nodes/` and install this repository's `requirements.txt` with ComfyUI's Python environment.

For shared weights, add your directory or Hugging Face `hub` cache as `unlimited_svg` in `extra_model_paths.yaml`. Use `unlimited_svg_file` for a single checkpoint. Restart ComfyUI after changing the YAML. After adding weights to an existing path, refresh models in the sidebar.

## Features

- **Generate and edit** with presets, a live preview, stop and continue controls, source editing, and transparent PNG export.
- **Build native graphs** with reusable image encoding, SVG cleanup, rasterization and comparison, regional tracing, and video-to-SVG animation.
- **Export animations** as GIF, WebM, or batch ZIP, with drawing replay.

For a basic graph, use **Load Unlimited-SVG Model** and **Load Image** with **Image to SVG (Unlimited-SVG)** and **Save SVG**. The verified baseline is ComfyUI 0.46.0 on Windows with NVIDIA hardware. VRAM use and decoding speed vary with checkpoint, resolution, and hardware.

## Standalone Windows Studio

**Unlimited-SVG Studio · By T8star** opens its own local interface for image-to-SVG generation and editing.

1. Install 64-bit Python 3.12 or 3.13 for Windows. [Official Python downloads](https://www.python.org/downloads/windows/)
2. Extract `Unlimited-SVG-Studio-Windows-Lite-*.zip`, run `Install.cmd` to install dependencies, then double-click `Start.cmd`. [GitHub Releases](https://github.com/T8mars/Comfyui-Unlimited-SVG-T8/releases/latest)
3. Choose shared weights in **Settings**. SVGs are saved in `data/output/`. Studio checks for signed updates by default. Use `Update.cmd` to check manually. [Standalone installation and updates](standalone/README.md)

## ComfyUI Windows bundle

For an existing ComfyUI installation, install via ComfyUI Manager or download the native node ZIP. [GitHub Releases](https://github.com/T8mars/Comfyui-Unlimited-SVG-T8/releases) · [ComfyUI Windows bundle (Quark)](https://pan.quark.cn/s/264edb7e36bd)

## T8star

- [Bilibili](https://space.bilibili.com/385085361) · [YouTube](https://www.youtube.com/@T8star-Aix/) · [Hugging Face](https://huggingface.co/t8star)
- [API sign-up (referral)](https://api.seedance.nz/sign-up?aff=5f4w) · [Free gallery](https://www.openzhenzhen.com) · [Online AI apps (invite)](https://www.runninghub.ai/zh-cn/user-center/1907375370302308353/userPost?inviteCode=rh-v1121)

[MIT License](LICENSE). Models originate from [Baidu Unlimited-SVG](https://github.com/baidu/Unlimited-SVG). The native engine builds on [NidAll's ComfyUI integration](https://github.com/NidAll/ComfyUI-Unlimited-SVG). See [NOTICE](NOTICE) for attribution.
