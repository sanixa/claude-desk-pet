#!/bin/sh
# 把远端 opencode 接上 Windows 的桌宠。在「远端机器」上跑一行：
#
#   curl --noproxy '*' -fsS http://127.0.0.1:47355/install-opencode | sh
#
# 前提跟 Cursor 那边一样：桌宠在跑、专属隧道通着（Host desk-pet-remote）。
set -eu

PORT=__PORT__
case "$PORT" in *PORT*) PORT=47355 ;; esac   # 直接从磁盘跑（没经过收集器替换）时的默认值
URL="http://127.0.0.1:$PORT"
CFG="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
DIR="$CFG/plugins"
LABEL="${DESK_PET_PROJECT:-}"

# opencode 1 和 2 的 plugin 放法不一样，放错了不会报错，就是安静地没载入（2026-12-07 实测）：
#   1.x → $DIR/desk-pet.js        松散档案
#   2.x → $DIR/desk-pet/index.js  目录式，而且只认 index
# 问不到版本就两边都放：另一边的放法在对方那边会被忽略，不会打架（档案里有防重入）。
VER=""
command -v opencode >/dev/null 2>&1 && VER=$(opencode --version 2>/dev/null | tr -dc '0-9.
' | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
case "${VER%%.*}" in
    1) LAYOUT=flat ;;
    "") LAYOUT=both ;;
    *) LAYOUT=dir ;;
esac

command -v curl >/dev/null 2>&1 || { echo "远端没有 curl，装不了。"; exit 1; }

OUT=$(curl --noproxy '*' -sS -o /dev/null -w 'HTTP %{http_code}' --max-time 5 "$URL/" 2>&1) || true
if [ "$OUT" != "HTTP 200" ]; then
    echo "连不到 $URL（$OUT）——隧道不通，先修隧道再装。"
    if [ -x "$HOME/.cursor/desk-pet/fix-tunnel.sh" ]; then
        echo "跑 $HOME/.cursor/desk-pet/fix-tunnel.sh，它会判断是哪一种断法。"
    else
        echo "去 Windows 确认桌宠在跑（start-pet.cmd），隧道看守有没有连上（tunnel.log）。"
    fi
    exit 1
fi

if ! command -v opencode >/dev/null 2>&1; then
    echo "⚠ PATH 上找不到 opencode。还是照装到 $DIR —— 如果你的 opencode 用的是别的"
    echo "  设定目录（XDG_CONFIG_HOME），自己把 desk-pet.js 搬过去就行。"
fi

mkdir -p "$DIR"
TMP="$DIR/.desk-pet.download.$$"
curl --noproxy '*' -fsS --max-time 10 "$URL/opencode-pet.js" -o "$TMP"

# 换放法的时候要把旧的那份清掉，不然两份都在、事件会报两遍
WHERE=""
if [ "$LAYOUT" = flat ] || [ "$LAYOUT" = both ]; then
    cp "$TMP" "$DIR/desk-pet.js"
    WHERE="$DIR/desk-pet.js"
else
    rm -f "$DIR/desk-pet.js"
fi
if [ "$LAYOUT" = dir ] || [ "$LAYOUT" = both ]; then
    mkdir -p "$DIR/desk-pet"
    cp "$TMP" "$DIR/desk-pet/index.js"
    WHERE="${WHERE:+$WHERE 和 }$DIR/desk-pet/index.js"
else
    rm -rf "$DIR/desk-pet"
fi
rm -f "$TMP"

# 试一发，确认「远端 → 隧道 → 收集器」这条路是通的（不靠 opencode，先把管路验掉）
post() { curl --noproxy '*' -sS --max-time 5 -X POST "$URL/status" -H 'Content-Type: application/json' --data-raw "$1" >/dev/null 2>&1 || true; }
HOST_LABEL="${LABEL:-$(hostname -s 2>/dev/null || hostname)}"
post "{\"source\":\"opencode\",\"id\":\"install-check\",\"state\":\"waiting\",\"text\":\"我来啦～\",\"project\":\"$HOST_LABEL\"}"
sleep 1
post "{\"source\":\"opencode\",\"id\":\"install-check\",\"gone\":true}"

echo "装好了：$WHERE（埠 $PORT）"
echo "opencode 版本 ${VER:-问不到，所以两种放法都给了}。"
echo "刚才送了一次测试状态，Windows 桌宠应该闪了一下「我来啦～」。"
echo "最后一步：重开 opencode —— plugin 只在启动时载入。"
echo
echo "对不上的时候看 $CFG/desk-pet.log："
echo "  ．「挂上了」那行     = plugin 真的被载入了"
echo "  ．「第一次看到 …」    = 这版 opencode 的事件名字和栏位，跟我们接的对不上就照着改"
echo "  ．「回报失败」        = 隧道断了，跑 fix-tunnel.sh"
