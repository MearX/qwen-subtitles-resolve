#!/bin/bash
# 千问字幕识别 · 卸载
say()  { printf "\n\033[1;36m==> %s\033[0m\n" "$*"; }
SCRIPT="$HOME/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility/Qwen Subtitles.py"
DATA="$HOME/.local/share/qwen-asr-resolve"
CONF="$HOME/.config/qwen-asr-resolve"
OUT="$HOME/Movies/千问字幕"

echo "千问字幕识别 · 卸载程序"
say "将删除：插件文件、识别运行环境（约 1 GB）、设置"
rm -f "$SCRIPT" && echo " ✓ 已删除达芬奇里的插件"
rm -rf "$DATA" && echo " ✓ 已删除运行环境"
rm -rf "$CONF" && echo " ✓ 已删除设置"

echo
read -r -p "是否同时删除下载的识别模型（约 4 GB，别的软件没用到 Qwen 模型就可以删）？[y/N] " a
if [ "$a" = "y" ] || [ "$a" = "Y" ]; then
  rm -rf "$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-ASR-1.7B" \
         "$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-ASR-0.6B" \
         "$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-ForcedAligner-0.6B"
  echo " ✓ 已删除模型"
fi
echo
echo "你生成的字幕文件保留在：$OUT （不需要的话可以自己删）"
echo "Python 不会被卸载（达芬奇的脚本功能需要它）。"
read -r -p "按回车键关闭…" _ || true
