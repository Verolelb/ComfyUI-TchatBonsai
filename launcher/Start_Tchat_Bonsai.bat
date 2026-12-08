@echo off
title Serveur LLM - Tchat Bonsai - mode routeur

rem llama.cpp is bundled in launcher\llama-prism (portable). Change BIN_DIR if
rem it lives somewhere else.
set "HERE=%~dp0"
set "BIN_DIR=%HERE%llama-prism"
set "PRESET=%HERE%tchat_bonsai.ini"

cd /d "%BIN_DIR%"

rem Context size: the panel's "Contexte du serveur" setting (64k / 32k / 16k) is
rem handed over here as TCHAT_BONSAI_CTX; 65536 when the .bat is started alone.
if not defined TCHAT_BONSAI_CTX set "TCHAT_BONSAI_CTX=65536"

rem Vision projector: the "Projecteur vision" checkbox in Settings hands 1
rem (projector in system RAM, --no-mmproj-offload) or 0 (projector on the GPU,
rem faster images) over here; 1 when the .bat is started alone.
if not defined TCHAT_BONSAI_MMPROJ_OFFLOAD set "TCHAT_BONSAI_MMPROJ_OFFLOAD=1"
set "MMPROJ_OFFLOAD="
if not "%TCHAT_BONSAI_MMPROJ_OFFLOAD%"=="0" set "MMPROJ_OFFLOAD=--no-mmproj-offload"

rem Router mode: the models are declared in tchat_bonsai.ini and loaded on
rem demand, which is what lets the chat unload one (button) and load it again
rem on the next message. The -mtp files carry the draft head used below.
rem
rem Memory, measured with llama-fit-params on this 16 GB card (RTX 5060 Ti),
rem with the q8_0 KV cache used below. The model is a 65-layer qwen35 whose
rem trained context is 262144 tokens, so every choice below is well inside it:
rem   16384 -> 693 MiB KV (+541 compute)   32768 -> 1237 MiB KV (+557)
rem   65536 -> 2325 MiB KV (+589)         98304 -> 3413 MiB KV (+621)
rem 16384 is the one to pick when ComfyUI holds a big model at the same time.
rem Whole child process at 65536:
rem   PTQ1_0 / (MTP) : 5440 model + 2325 KV + 589 compute = ~8.2 GiB
rem   PQ2_0  (MTP)   : 6584 model + 2325 KV + 589 compute = ~9.3 GiB
rem With the int8 MOSS checkpoints ComfyUI now holds ~6.2 GiB, so ~1.6 GiB stay
rem free with PTQ1_0. PQ2_0 is 1.1 GiB heavier: give it -c 49152 (or accept
rem that the margin shrinks to ~0.5 GiB).
rem The context is global on purpose: tchat_bonsai.ini cannot carry a
rem per-model one, because the panel's refresh button rewrites that file.
rem
rem -ctk/-ctv q8_0 halve the KV cache (2197 -> 1237 MiB at 32k) for a negligible
rem quality loss, and they are what makes 65536 affordable: at f16 the same
rem 64k would take ~4.2 GiB of KV and neither model would fit any more.
rem
rem Vision projector: --no-mmproj-offload keeps the 0.6 GiB projector in system
rem RAM (64 GB here), which is what makes 65536 affordable next to ComfyUI, but
rem every image is then analysed by the CPU: attaching a picture gets slower.
rem Unchecked in Settings, the projector goes back on the GPU and images are fast
rem again -- keep -c at 32768 or below for that (64k plus it is ~8.8 GiB).
rem
rem Optional, to share the card without unloading by hand: add
rem   --sleep-idle-seconds 600
rem to the command below. After 10 min without a message the server releases
rem its GPU memory on its own, and the model reloads on the next message
rem (a few seconds). ComfyUI then gets the whole card back between chats.
rem
rem If you load a BIGGER model than these, drop "-ngl 99" and add instead:
rem   -fit on --fit-target 1664
rem which lets llama.cpp choose the number of GPU layers itself, keeping
rem 1664 MiB free per device (1 GiB for ComfyUI + the 0.6 GiB mmproj that
rem --fit does not account for). It is adaptive: with a nearly full card it
rem moves layers to system RAM (64 GB here) instead of failing with an OOM.
"%BIN_DIR%\llama-server.exe" ^
  --models-preset "%PRESET%" ^
  --models-max 1 ^
  -ngl 99 ^
  -c %TCHAT_BONSAI_CTX% ^
  -ctk q8_0 ^
  -ctv q8_0 ^
  --batch-size 512 ^
  -np 1 ^
  --flash-attn on ^
  %MMPROJ_OFFLOAD% ^
  --spec-type draft-mtp ^
  --spec-draft-n-min 0 ^
  --spec-draft-n-max 3 ^
  --spec-draft-p-min 0.1 ^
  --image-min-tokens 1024 ^
  --jinja ^
  --reasoning on ^
  --reasoning-effort medium ^
  --temp 1.0 ^
  --top-p 0.95 ^
  --top-k 20 ^
  --min-p 0.05 ^
  --repeat-penalty 1.0 ^
  --host 127.0.0.1 ^
  --port 9931

pause
