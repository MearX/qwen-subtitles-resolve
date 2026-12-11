#!/bin/bash
# 千问字幕识别 · 在线一键安装 / 更新（重复运行 = 更新到最新版）
#   curl -fsSL https://raw.githubusercontent.com/MearX/qwen-subtitles-resolve/main/install.sh | bash
set -e
REPO="MearX/qwen-subtitles-resolve"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
echo "下载最新版 $REPO …"
curl -fsSL "https://github.com/$REPO/archive/refs/heads/main.tar.gz" | tar -xz -C "$TMP" --strip-components=1
exec bash "$TMP/installer.sh"
