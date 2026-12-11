#!/bin/bash
# 千问字幕识别 · 一键安装（达芬奇插件，本地运行 Qwen3-ASR，不需要 API Key）
# 用法：在终端运行  bash installer.sh   [--skip-models 跳过模型下载]
cd "$(dirname "$0")" || exit 1
HERE="$(pwd)"
SKIP_MODELS=0
[ "$1" = "--skip-models" ] && SKIP_MODELS=1

say()  { printf "\n\033[1;36m==> %s\033[0m\n" "$*"; }
ok()   { printf "\033[1;32m ✓ %s\033[0m\n" "$*"; }
warn() { printf "\033[1;33m ! %s\033[0m\n" "$*"; }
die()  { printf "\n\033[1;31m ✗ %s\033[0m\n\n" "$*"; read -r -p "按回车键关闭…" _ || true; exit 1; }

PY_VER_URL="https://www.python.org/ftp/python/3.12.10/python-3.12.10-macos11.pkg"
FRAMEWORK="/Library/Frameworks/Python.framework/Versions"
DATA="$HOME/.local/share/qwen-asr-resolve"
CONF_DIR="$HOME/.config/qwen-asr-resolve"
SCRIPTS="$HOME/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility"
MODELS=("Qwen/Qwen3-ASR-1.7B" "Qwen/Qwen3-ForcedAligner-0.6B")
# python.org 的 Python 自带没有根证书，pip / 下载会报 CERTIFICATE_VERIFY_FAILED；统一指到系统证书
if [ -f /etc/ssl/cert.pem ]; then
  export SSL_CERT_FILE=/etc/ssl/cert.pem PIP_CERT=/etc/ssl/cert.pem REQUESTS_CA_BUNDLE=/etc/ssl/cert.pem
fi

clear 2>/dev/null
echo "千问字幕识别 · 安装程序"
echo "---------------------------------------------"

# 1. 环境检查 ------------------------------------------------------------
say "1/6 检查电脑环境"
[ "$(uname -s)" = "Darwin" ] || die "只支持 macOS。"
[ "$(uname -m)" = "arm64" ] || die "本地识别依赖 Apple 芯片（M1/M2/M3/M4…），这台电脑是 Intel 芯片，装不了。"
ok "macOS + Apple 芯片"
if [ ! -d "/Applications/DaVinci Resolve" ] && [ ! -d "$HOME/Library/Application Support/Blackmagic Design/DaVinci Resolve" ]; then
  warn "没找到达芬奇。插件仍会装好，装完达芬奇后重启它即可使用。"
else
  ok "找到达芬奇"
fi
FREE_GB=$(df -g "$HOME" | awk 'NR==2{print $4}')
[ "${FREE_GB:-0}" -ge 8 ] 2>/dev/null || warn "磁盘剩余空间只有约 ${FREE_GB} GB，模型和运行环境需要约 6 GB，可能不够。"

# 2. Python ----------------------------------------------------------------
say "2/6 检查 Python（达芬奇要用 python.org 官方版才能运行脚本）"
PY=""
for v in 3.12 3.13 3.11 3.10; do
  if [ -x "$FRAMEWORK/$v/bin/python3" ]; then PY="$FRAMEWORK/$v/bin/python3"; break; fi
done
if [ -z "$PY" ]; then
  warn "没有找到 python.org 的 Python，现在下载安装 3.12（约 45 MB，需要输入开机密码）"
  PKG="$(mktemp -d)/python-3.12.10-macos11.pkg"
  curl -L --fail --progress-bar -o "$PKG" "$PY_VER_URL" || die "Python 下载失败，请检查网络，或手动到 python.org/downloads/macos 下载 3.12 安装后重新运行本安装程序。"
  if ! pkgutil --check-signature "$PKG" 2>/dev/null | grep -q "Python Software Foundation"; then
    rm -f "$PKG"; die "安装包签名不是 Python Software Foundation，已中止，没有安装。"
  fi
  echo "（下面会请你输入这台电脑的开机密码，输入时屏幕不显示，输完按回车）"
  sudo installer -pkg "$PKG" -target / || die "Python 安装失败。"
  rm -rf "$(dirname "$PKG")"
  PY="$FRAMEWORK/3.12/bin/python3"
  [ -x "$PY" ] || die "Python 安装后没找到 $PY"
fi
ok "使用 $($PY -V 2>&1)（$PY）"

# 3. 虚拟环境 + 识别引擎 ---------------------------------------------------
say "3/6 安装本地识别引擎（约 1–3 分钟）"
mkdir -p "$DATA" "$CONF_DIR"
VENV="$DATA/venv"
if [ ! -x "$VENV/bin/python" ]; then
  "$PY" -m venv "$VENV" || die "创建运行环境失败。"
fi
"$VENV/bin/python" -m pip install -q --upgrade pip >/dev/null 2>&1
if ! "$VENV/bin/python" -m pip install -q "mlx-qwen3-asr[aligner]"; then
  warn "官方源安装失败，改用国内镜像重试…"
  "$VENV/bin/python" -m pip install -q -i https://pypi.tuna.tsinghua.edu.cn/simple "mlx-qwen3-asr[aligner]" \
    || die "识别引擎安装失败，请检查网络后重新运行本安装程序（可以重复运行）。"
fi
"$VENV/bin/python" -c "import mlx_qwen3_asr, mlx.core" 2>/dev/null || die "识别引擎装好了但无法加载，请把上面的提示截图发给提供安装包的人。"
ok "识别引擎就绪"

# 4. 插件文件 ---------------------------------------------------------------
say "4/6 安装插件到达芬奇"
mkdir -p "$SCRIPTS"
cp "$HERE/千问字幕识别.py" "$SCRIPTS/Qwen Subtitles.py" || die "复制插件失败。"
cp "$HERE/asr_worker.py" "$DATA/asr_worker.py" || die "复制识别脚本失败。"
cp "$HERE/uninstall.sh" "$DATA/uninstall.sh" 2>/dev/null
ok "已安装：$SCRIPTS/Qwen Subtitles.py"

# 5. 模型 -------------------------------------------------------------------
say "5/6 下载识别模型（约 4 GB，只下载一次，之后完全离线可用）"
if [ "$SKIP_MODELS" = "1" ]; then
  warn "已跳过模型下载，第一次识别时会自动下载。"
else
  ENDPOINT=""
  if ! curl -s -m 8 -o /dev/null -I https://huggingface.co; then
    warn "访问不了 huggingface.co，改用镜像 hf-mirror.com 下载。"
    ENDPOINT="https://hf-mirror.com"
    CONF="$CONF_DIR/config.json"
    "$VENV/bin/python" - "$CONF" "$ENDPOINT" <<'PYEOF'
import json, os, sys
p, ep = sys.argv[1], sys.argv[2]
try:
    c = json.load(open(p, encoding="utf-8"))
except Exception:
    c = {}
c["hf_endpoint"] = ep
json.dump(c, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
os.chmod(p, 0o600)
PYEOF
  fi
  for m in "${MODELS[@]}"; do
    echo "下载 $m …"
    HF_ENDPOINT="$ENDPOINT" "$VENV/bin/python" -c "
import sys
from huggingface_hub import snapshot_download
snapshot_download(sys.argv[1])
print('done')" "$m" || die "模型 $m 下载失败。网络恢复后重新运行本安装程序即可（已下载的部分会接着用）。"
  done
  ok "模型下载完成"
fi

# 6. 完成 -------------------------------------------------------------------
say "6/6 完成"
cat <<'EOF'

  ✅ 安装成功！下一步：

    1. 完全退出达芬奇（Cmd+Q）再重新打开，打开你的项目和时间线
    2. 菜单栏：工作区 → 脚本 → Qwen Subtitles
    3. 点「开始识别」，识别完在窗口里校对，点「应用到时间线」

  详细用法见同文件夹里的《使用说明.md》。

EOF
read -r -p "按回车键关闭…" _ || true
