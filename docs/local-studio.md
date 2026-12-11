# Run the local studio

Use Python 3.10 or newer from the checkout root. The dashboard and manual
workflow can start without an account, GPU, model weights, or any project files.

```powershell
$env:PYTHONPATH = 'src'
python -m mythoframe --root . serve
```

Open <http://127.0.0.1:8765/>. On Windows you can also run
`Start MythoFrame.cmd`. Stop the launcher with Ctrl+C or stop the Studio from
its shutdown menu.

## Optional local generation on Windows

The Windows NVIDIA portable runtime and weights are separate installs. MythoFrame
never downloads model files merely because a page is opened.

1. Obtain the official [ComfyUI 0.47.0 NVIDIA portable release](https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.47.0).
   Verify the archive against the SHA-256 in `src/mythoframe/runtime047.py`.
2. Extract into `.tools/platform-upgrade-20261206` so that
   `ComfyUI_windows_portable/ComfyUI/main.py` and
   `ComfyUI_windows_portable/python_embeded/python.exe` are present inside it.
   With ComfyUI stopped, run `python -m mythoframe.local_setup --root .`.
   Registration verifies the extracted runtime and writes the local profile.
3. Download only the models you are authorized to run. The filenames and hashes
   are pinned in `src/mythoframe/local_runtime.py` and `src/mythoframe/image_tools.py`.
   Check the local runtime status before starting model work.

| Use | Workspace model store |
|---|---|
| H3 video, its encoder and VAEs, shared FLUX VAE and RealESRGAN | `.tools/ComfyUI_windows_portable/ComfyUI/models` |
| FLUX 3 diffusion model and image encoder | `.tools/community-upgrade-20261017/models` |
| SDXL checkpoint and FIBO editing model | `.tools/community-upgrade-20261107/models` |
| RelayVSR model and VAE | `.tools/community-upgrade-20261115/models` |

Keep each file in its corresponding `diffusion_models`, `text_encoders`,
`vae`, `checkpoints`, `loras` or `upscale_models` subdirectory. Local video
inspection and export also require FFmpeg and FFprobe in PATH. The public
checkout does not contain any model, external runtime, project or media.
