@echo off
title Serveur LLM - Tchat Bonsai - mode routeur

rem Change BIN_DIR if llama.cpp lives somewhere else.
set "BIN_DIR=C:\llama-prism-b12128-d7b2896-bin-win-cuda-13.3-x64"
set "HERE=%~dp0"
set "PRESET=%HERE%tchat_bonsai.ini"

cd /d "%BIN_DIR%"

rem Router mode: the models are declared in tchat_bonsai.ini and loaded on
rem demand, which is what lets the chat unload one (button) and load it again
rem on the next message. The -mtp files carry the draft head used below.
"%BIN_DIR%\llama-server.exe" ^
  --models-preset "%PRESET%" ^
  --models-max 1 ^
  -ngl 99 ^
  -c 32768 ^
  --batch-size 512 ^
  -np 1 ^
  --flash-attn on ^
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
