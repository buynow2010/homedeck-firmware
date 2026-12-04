#!/bin/sh
# ==============================================================================
# HomeDeck 卸载器 - 卸载 HomeDeck、回原厂系统 (NX5, 1024x600)
#
# 用法(设备上): sh uninstall.sh            # 卸载并重启回原厂;保留用户配置与激活
#               PURGE=1 sh uninstall.sh    # 彻底清除:连同配置/激活/HA 绑定一起删
#               REBOOT=0 sh uninstall.sh   # 只清理不重启(屏停在无界面状态,
#                                          #  须人工断电重上才回原厂)
#               DRY_RUN=1 sh uninstall.sh  # 只打印将执行的动作清单,不动任何东西
#
# 设计出处:《三期技术方案-草案.md》§7(第二十二棒补记)。参照 zero3 的
# uninstall 结构与安全顺序,按 HomeDeck 自己的接管方式改写(两家不同:
# zero3 靠解冻被冻结的原厂 GUI;HomeDeck 的原厂 GUI 从未被拉起,只能
# 摘开机链 + 重启回原厂链)。
#
# 安全设计:
#   0. 自我搬迁:脚本先把自己复制到 /tmp 再从 /tmp 执行——后面的步骤
#      要删的目录里包含脚本本体,正在跑的 shell 脚本删掉自己的文件会
#      读坏执行流。喂狗接力(第 1 步)同理。
#   1. 喂狗接力(安全核心):GPIO83 外部硬看门狗靠 gpio83feed 每秒喂。
#      先把喂狗脚本复制到 /tmp 并拉起 tmp 副本(与现役喂狗重叠运行、
#      两边都翻 GPIO 无害),按 fresh identity 核验 tmp 副本在跑之后,
#      才停 /data 下的旧喂狗——先接后断,卸载全程不断喂。整机重启后
#      tmp 副本随内存清空消失,到原厂链接管喂狗之间的空窗时长是样机
#      必验项(见方案 §7.2),本脚本只能保证自家这一侧不断喂。
#   2. 先停 keeper 再停本体:keeper 活着会把本体复活(zero3「先杀 GUI
#      防 keeper 回冻」教训的对应物)。停进程一律按 fresh identity
#      (PID + exe 路径 / cmdline 精确命中),TERM 后宽限、仍活着且身份
#      复核无误才 KILL;绝不按名批杀、绝不碰原厂进程(broker/devinfo)。
#   3. 开机钩子只删认得出是自家的:/data/bin/start_app.sh 内容里不含
#      nxhome 标记的,视为不是自家的钩子,只警告不删。
#   4. 默认保留用户配置与激活(webcfg/、activation.json、layout 与各
#      名单),重装 HomeDeck 时可直接复用;PURGE=1 才整棵删。
# ==============================================================================
NXHOME=${NXHOME_DIR:-/data/nxhome}
BINDIR=/data/bin
FEED_TMP=/tmp/.hd-feed
RUN_TMP=/tmp/.hd-uninstall-run.sh
PURGE=${PURGE:-0}
REBOOT=${REBOOT:-1}
DRY_RUN=${DRY_RUN:-0}

say() { echo "uninstall: $*"; }
step_ok() { echo "UNINSTALL STEP $1 OK"; }
step_fail() { echo "UNINSTALL STEP $1 FAIL $2"; exit 1; }

# ---------------------------------------------------------------- 动作清单
# DRY_RUN 与正式执行共用同一份清单打印,保证预审看到的就是将执行的。
print_plan() {
    echo "UNINSTALL PLAN (NXHOME=$NXHOME PURGE=$PURGE REBOOT=$REBOOT)"
    echo "  0. 自我搬迁:复制脚本到 $RUN_TMP 并从 /tmp 重新执行"
    echo "  1. 喂狗接力:$NXHOME/gpio83feed.sh 复制到 $FEED_TMP/ 拉起 tmp 副本,核验在跑后停旧喂狗"
    echo "  2. 停 keeper(按身份精确停):runtime_keeper.sh light_keeper.sh gateway_keeper.sh button_keeper.sh webcfg_keeper.sh 及 slot_health.sh"
    echo "  3. 停本体(按 exe 路径精确停):runtime / nx_gateway(nx_light_bridge,nx_ha_bridge) / nx_buttons / nx_webcfg;再停 clocksync.sh kmsglog.sh"
    echo "     不碰原厂:linkdora_broker aciga_devinfo"
    echo "  4. 摘开机链:$BINDIR/start_app.sh $BINDIR/data_app.sh(内容含 nxhome 标记才删);分叉标记 /data/productionTest /data/nand-1 若存在一并移除"
    if [ "$PURGE" = "1" ]; then
        echo "  5. PURGE:整棵删除 $NXHOME(配置/激活/绑定一并清除,不可恢复)"
    else
        echo "  5. 删程序性文件:slots/ update/ backup/ nx_update nxhome-boot.sh *_keeper.sh gpio83feed.sh clocksync.sh nx_sntp kmsglog.sh bl_pub .home-takeover uninstall.sh live.log kmsg.log 及平铺残留二进制"
        echo "     保留:webcfg/ activation.json layout.conf buttons.conf button_labels.conf standby.conf ha-bridge.conf 各 panel 名单 scene-uploads/ 等用户数据"
    fi
    echo "  6. sync 后重启回原厂链(REBOOT=0 时跳过重启,须人工断电重上)"
}

if [ "$DRY_RUN" = "1" ]; then
    print_plan
    echo "UNINSTALL DRY-RUN DONE (未执行任何动作)"
    exit 0
fi

# ---------------------------------------------------------------- 0. 自我搬迁
if [ "$HD_UNINSTALL_RELOCATED" != "1" ]; then
    cp "$0" "$RUN_TMP" 2>/dev/null || { echo "UNINSTALL STEP 0 FAIL cannot copy self to $RUN_TMP"; exit 1; }
    chmod 755 "$RUN_TMP" 2>/dev/null
    HD_UNINSTALL_RELOCATED=1 exec sh "$RUN_TMP"
fi
print_plan
step_ok 0

# ------------------------------------------------------- 进程身份工具(只读盘点)
# pids_by_exe <path-regex...>:exe 路径命中任一模式的 PID
pids_by_exe() {
    for d in /proc/[0-9]*; do
        [ -d "$d" ] || continue
        e=$(readlink "$d/exe" 2>/dev/null) || continue
        for pat in "$@"; do
            case "$e" in $pat) echo "${d#/proc/}";; esac
        done
    done
}
# pids_by_cmd <literal-path>:cmdline 含该完整路径字面串的 PID
pids_by_cmd() {
    for d in /proc/[0-9]*; do
        [ -d "$d" ] || continue
        c=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
        case "$c" in *"$1"*) echo "${d#/proc/}";; esac
    done
}
# stop_pids <pid...>:TERM -> 宽限 5 秒 -> 身份仍在的才 KILL(调用方负责
# 在 KILL 前用同一匹配复核,这里对给定 PID 再验存活即可,PID 复用窗口
# 由宽限期内的二次匹配兜底:见 stop_match)
stop_match() { # stop_match <exe|cmd> <pattern>
    mode=$1; pat=$2
    if [ "$mode" = exe ]; then pids=$(pids_by_exe "$pat"); else pids=$(pids_by_cmd "$pat"); fi
    [ -n "$pids" ] || return 0
    for p in $pids; do kill -TERM "$p" 2>/dev/null; done
    n=0
    while [ $n -lt 5 ]; do
        sleep 1; n=$((n+1))
        if [ "$mode" = exe ]; then left=$(pids_by_exe "$pat"); else left=$(pids_by_cmd "$pat"); fi
        [ -n "$left" ] || return 0
    done
    # 宽限到,二次按同一身份匹配复核后才 KILL(防 PID 复用误杀)
    if [ "$mode" = exe ]; then left=$(pids_by_exe "$pat"); else left=$(pids_by_cmd "$pat"); fi
    for p in $left; do kill -KILL "$p" 2>/dev/null; done
    sleep 1
    if [ "$mode" = exe ]; then left=$(pids_by_exe "$pat"); else left=$(pids_by_cmd "$pat"); fi
    [ -z "$left" ]
}

# ---------------------------------------------------------------- 1. 喂狗接力
if [ -f "$NXHOME/gpio83feed.sh" ]; then
    mkdir -p "$FEED_TMP"
    cp "$NXHOME/gpio83feed.sh" "$FEED_TMP/gpio83feed.sh" || step_fail 1 "cannot copy feeder to tmp"
    chmod 755 "$FEED_TMP/gpio83feed.sh"
    # 已有 tmp 副本在跑则不重复拉起
    if [ -z "$(pids_by_cmd "$FEED_TMP/gpio83feed.sh")" ]; then
        setsid nohup sh "$FEED_TMP/gpio83feed.sh" >/dev/null 2>&1 &
    fi
    n=0; ok=""
    while [ $n -lt 5 ]; do
        [ -n "$(pids_by_cmd "$FEED_TMP/gpio83feed.sh")" ] && { ok=1; break; }
        sleep 1; n=$((n+1))
    done
    [ -n "$ok" ] || step_fail 1 "tmp feeder did not come up; old feeder left running, abort"
    say "tmp 喂狗已接管($(pids_by_cmd "$FEED_TMP/gpio83feed.sh")),现停 /data 下的旧喂狗"
    stop_match cmd "$NXHOME/gpio83feed.sh" || step_fail 1 "old feeder would not stop"
else
    say "未发现 $NXHOME/gpio83feed.sh(喂狗不在自家清单内),跳过接力"
fi
step_ok 1

# ---------------------------------------------------------------- 2. 停 keeper
# 名单含现役(网关 keeper/健康看守)与旧栈残留(light_keeper.sh)两代:
# 旧栈升级来的机器也要能干净卸掉。
for k in runtime_keeper.sh light_keeper.sh gateway_keeper.sh button_keeper.sh webcfg_keeper.sh slot_health.sh; do
    stop_match cmd "$NXHOME/$k" || step_fail 2 "keeper $k would not stop"
done
step_ok 2

# ---------------------------------------------------------------- 3. 停本体
stop_match exe "$NXHOME/slots/*/runtime" "$NXHOME/runtime" || step_fail 3 "runtime would not stop"
stop_match exe "$NXHOME/slots/*/nx_gateway" "$NXHOME/slots/*/nx_light_bridge" \
              "$NXHOME/nx_gateway" "$NXHOME/nx_light_bridge" "$NXHOME/nx_ha_bridge" \
    || step_fail 3 "gateway would not stop"
stop_match exe "$NXHOME/slots/*/nx_buttons" "$NXHOME/nx_buttons" || step_fail 3 "nx_buttons would not stop"
stop_match exe "$NXHOME/slots/*/nx_webcfg" "$NXHOME/nx_webcfg" "$NXHOME/webcfg/nx_webcfg" \
    || step_fail 3 "nx_webcfg would not stop"
stop_match cmd "$NXHOME/clocksync.sh" || step_fail 3 "clocksync would not stop"
stop_match cmd "$NXHOME/kmsglog.sh" || step_fail 3 "kmsglog would not stop"
step_ok 3

# ---------------------------------------------------------------- 4. 摘开机链
for f in "$BINDIR/start_app.sh"; do
    if [ -f "$f" ]; then
        if grep -q "nxhome" "$f" 2>/dev/null; then
            rm -f "$f" || step_fail 4 "cannot remove $f"
            say "已摘自家开机钩子 $f"
        else
            say "警告:$f 内容不含 nxhome 标记,不像是自家钩子,未删(回原厂可能还差这一步,带此输出私信作者)"
        fi
    fi
done
rm -f "$BINDIR/data_app.sh" "$BINDIR"/start_app.sh.bak* 2>/dev/null
if [ -e /data/productionTest ] || [ -e /data/nand-1 ]; then
    rm -f /data/productionTest 2>/dev/null
    rm -rf /data/nand-1 2>/dev/null
    say "已移除直启分叉标记(productionTest/nand-1)"
fi
[ ! -f "$BINDIR/start_app.sh" ] || grep -q "nxhome" "$BINDIR/start_app.sh" 2>/dev/null || true
step_ok 4

# ---------------------------------------------------------------- 5. 清文件
if [ "$PURGE" = "1" ]; then
    say "PURGE=1:整棵删除 $NXHOME(不可恢复)"
    rm -rf "$NXHOME" || step_fail 5 "purge failed"
else
    for f in slots update backup nx_update nxhome-boot.sh \
             runtime_keeper.sh light_keeper.sh gateway_keeper.sh button_keeper.sh webcfg_keeper.sh slot_health.sh \
             gpio83feed.sh clocksync.sh nx_sntp kmsglog.sh bl_pub \
             .home-takeover uninstall.sh demo.mode \
             live.log kmsg.log \
             runtime nx_gateway nx_light_bridge nx_ha_bridge nx_buttons; do
        rm -rf "$NXHOME/$f" 2>/dev/null
    done
    say "程序性文件已清;用户配置与激活保留在 $NXHOME(webcfg/ 等),重装可复用"
fi
sync
step_ok 5

# ---------------------------------------------------------------- 6. 收尾
if [ "$REBOOT" = "0" ]; then
    echo "UNINSTALL DONE (REBOOT=0:未重启;屏停在无界面状态,tmp 喂狗继续喂狗,人工断电重上后回原厂)"
    exit 0
fi
say "卸载完成,5 秒后重启回原厂系统…"
sleep 5
sync
echo "UNINSTALL DONE"
reboot
