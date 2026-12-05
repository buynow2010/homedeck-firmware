#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""flash.py - HomeDeck AI 刷机包 · 刷机脚本（单文件，只依赖 Python 标准库）

把一台零洞（LINKDORA）7 寸中控屏刷成 HomeDeck——不管它现在是原厂
系统、已装 HomeDeck、还是已清机等中间状态：脚本先认硬件批次、再判
当前状态，按状态分流处置（原厂走五步全程；已装走重装路径，先备份、
保留配置；中间态缺什么补什么）。判不出批次明确报「批次未支持」，
判不出状态停下并把探测到的特征原样报告，绝不猜。设计口径见
《三期技术方案-草案.md》§3 与《给AI的提示词.md》：判断与执行全在本
脚本里，执行者（用户的 AI 助手）只许照信号行事，不许自由发挥。

分发形态（第三十二棒改定，原二十六棒单文件口径）：分发给用户的是
flash.py + 三个载荷分片文件（payload-1.txt / payload-2.txt /
payload-3.txt，与脚本同放发布仓根目录）。发布仓写入通道只收文本、
单文件约 4MB 上限，7MB 级的内嵌单文件推不上去，故改分片：载荷在
打包时打成 tar.gz、base85 编码后切成 3 片纯文本（每片 ≤3MB），
分片清单与两道 sha256 在打包时注入脚本常量区（见 PAYLOAD_*）。
用户/agent 的标准用法仍然只是下载 flash.py 这一个文件、零参数
运行本文件：
    python3 flash.py
脚本自己打印风险、逐项提问、自动找屏、装完给结论；载荷由脚本自
己取齐——同目录已有分片且 sha 对得上就用本地，缺哪片/哪片对不上
就从发布仓镜像按序下载哪片，齐后拼接验总 sha、解码再验 tar.gz
的 sha，两验都过才解包使用。命令行参数全部可选，只供高级用法与
测试。载荷定位顺序：--payload 参数 -> 脚本同目录的 payload/（开
发/组包用）-> 分片载荷（本地/下载）；都没有 -> STEP 0 FAIL。

信号协议（写死，不许改）：
    PREFLIGHT OK           开跑前输入已一次收齐，接下来全程不再停顿
    STEP n START <名称>    第 n 步开始
    STEP n OK              第 n 步成功
    STEP n FAIL <原因>     第 n 步失败 -> 立即全停，退出码非 0
    STEP 4 CONFIRMED ...   第 4 步凭开跑前收齐的二次确认放行（不再停）
    HW MISMATCH <...>      硬件指纹对不上 -> 立即全停，退出码 3
    FLASH DONE             五步全过

红线（写死在本脚本里，执行者绕不过去）：
    * 认不出硬件硬拒（第 1 步）；
    * 没有用户亲口的「确认刷机」不许碰设备；全部输入（确认刷机 /
      telnet 凭据 / 第 4 步（写入开机切换）的二次确认）在 STEP 1 之前一次
      收齐（collect_inputs），收齐后五步全程不再停顿发问——很多执行
      环境中途喂不了输入，停在半路就是卡死；
    * 喂狗进程 gpio83feed 只许查存在，脚本里没有任何停进程/杀进程
      的命令，也不拿 reboot 当恢复手段（流程内唯一的重启由第 4 步
      的切换命令触发，脚本自己不额外重启）；
    * 任一步失败即停，不重试、不换路、不跳步；
    * 设备口令不把任何值写进输出。凭据来源有两路：① 本型号的
      出厂默认凭据——仓库源里是空占位，分发副本由打包环节在包外
      注入（见 PACKAGING.md），脚本先试默认凭据；② 用户提供的凭据
      （--password / 环境变量 HOMEDECK_FLASH_PASSWORD / 交互输入），
      默认被拒时作后备。两路都被拒 -> 第 1 步 FAIL 停下，用户补齐
      凭据后重跑（重跑的开跑前收集会一次问齐）。

定版状态（第二十七棒）：163 批次的期望指纹、状态判据与第 4 步开机
钩子命令已按本机实证回填（出处逐项注在 CONFIG 区）；仍待样机定版
的只有：149 批次（旧批次）的全部期望值、零售原厂机上 telnet 的开启
条件、/data 布局在零售原厂机上的复核。未回填项一律 fail-closed
（明确报 FAIL 并停）或明确报「批次未支持」，绝不用猜测值放行。

第二十九棒补齐两件产品内功：① 底座里的开机脚本已是槽位消费版
（nxhome-boot.sh v10：v9.7-clean 的喂狗/原厂服务/WiFi 守卫段 +
按 slots/current 起框架栈 + pending 健康看守），第 4 步落的钩子
指向它，装完断电重上产品栈自启，不再需要任何装机当天的人工
处置；② 机器码由本脚本在第 1 步按出厂 MAC 对生成、第 3 步写入
webcfg/machine.code（已有且一致跳过、不一致停下报告，绝不覆盖
设备身份）。
"""

import argparse
import atexit
import base64
from concurrent.futures import ThreadPoolExecutor
import getpass
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

SCRIPT_VERSION = "0.3.0"

# =====================================================================
# CONFIG - 现场参数集中区（TODO(sample) 项必须在原厂样机实测后回填）
# =====================================================================

# 第 1 步批次表：已支持批次各一份期望指纹（key 与 FINGERPRINT_PROBES
# 对应，value 为期望子串，大小写敏感）。163 批次的每个值都来自本机
# 实证，出处逐项注在行尾；查无实证的值不许编——没有整行实证的批次
# 不进本表，识别不出时脚本明确报「批次未支持」停下（见 step1），
# 绝不套用别批次的值放行。测试可用 --expect-json 注入整表覆盖（旧
# 语义：对任意 probe key 做子串匹配，批次记为 test-override）。
SUPPORTED_BATCHES = {
    "163": {
        # /system/ko/ioctrl.ko 的 md5。出处：2026-11-19 本机实测核验
        # （memory/2026-11-19.md 设备核验记录；memory/bank/world.md
        # 同记）；Zero3 install.sh 以同值判「新批次 163 型」交叉印证。
        "ioctrl": "432548a30f4bfca392c937b18d3b43da",
        # /proc/device-tree/compatible 子串（全串设备实查为
        # arm,dpchip,nx5）。出处：项目记忆库（物业屏固件）§1/§4r。
        "compatible": "dpchip,nx5",
        # uname -a 子串。出处：2026-11-19 设备只读验收记录
        # （device-verify-20261119.md：系统 Linux NX5 4.9.138 armv7l）。
        "uname": "Linux NX5 4.9.138",
        # /data/etc/version 子串（文件内容实查为 4.4.1(12)，即固件
        # 4.4.1）。出处：第十七棒整机备份清单与核验记录。
        "fwver": "4.4.1",
        # I2C 总线器件列表子串（整条总线只有触摸 gslx680 一颗，
        # 地址 0-0040）。出处：项目记忆库 §4r 设备实查。
        "i2c": "0-0040",
    },
    # "149": {},   # 旧批次：尚无任何实证值，整批未支持，待样机回填
}

# 第 1 步只读探测命令（key, 远端 shell 命令）。命令本身只读，不改
# 设备。model / cmdline 只探测上报（无实证期望值，不作匹配键）。
FINGERPRINT_PROBES = [
    ("ioctrl",     "md5sum /system/ko/ioctrl.ko 2>/dev/null"),
    ("compatible", "cat /proc/device-tree/compatible 2>/dev/null | tr -d '\\000'"),
    ("uname",      "uname -a 2>/dev/null"),
    ("fwver",      "cat /data/etc/version 2>/dev/null"),
    ("i2c",        "ls /sys/bus/i2c/devices 2>/dev/null"),
    ("model",      "cat /proc/device-tree/model 2>/dev/null | tr -d '\\000'"),
    ("cmdline",    "cat /proc/cmdline 2>/dev/null"),
]

# 自动找屏（未给 --host 时）的问候语前置特征：本机 telnet 登录提示
# 实测为「NX5 login:」（出处：项目访问记录多次实测「拿到 NX5 login
# 提示」）。这只是前置轻量过滤——身份成立与否由登录后的指纹复核
# 决定（ioctrl md5 须命中已支持批次，见 _probe_candidate），问候语
# 对上、指纹不对一样拒。测试可用 --discovery-signature 注入。
DISCOVERY_SIGNATURE = "NX5 login"

# 发现探针单条命令的超时（秒）：登录已成立的真机对 model/ioctrl
# 这类小探针都是秒回，8 秒绰绰有余；给坏候选封顶，别让一个坏候
# 选在两条探针上各拖满 run() 默认的 30 秒（第三十四棒收紧）。
DISCOVERY_PROBE_TIMEOUT = 8

# 第 1 步状态判据（本机实证：第十七棒整机备份清单 + 第十八棒清除后
# 状态复核）。开机入口 md5 两枚：v9.7-clean 是清机态的干净开机链，
# v9.6 是旧栈/底座包的开机脚本；喂狗脚本已知 md5 与底座清单一致。
BOOT_MD5_V97_CLEAN = "4b57351883ffe3e82179df571aba0a8f"
BOOT_MD5_V96 = "4c120a5acd0e4223d038f05b190ce364"
WATCHDOG_MD5_KNOWN = "0640107db611d1e5297d00e39d9bfab8"
# /data/bin/data_app.sh 标记文件原件（第十七棒备份原件逐字）：
# 原厂 Sinit 见此文件才执行 /data/bin/start_app.sh。
DATA_APP_MARKER = "#!/bin/sh\n# Sinit hook marker (M5 nxhome)\n"

# 第 1 步状态探测（只读）：slots 指针 / 更新状态 / nxhome 目录名单 /
# 开机入口 md5 / 喂狗脚本 md5 / 首页接管标记。
STATE_PROBES = [
    ("slots_current", "cat /data/nxhome/slots/current 2>/dev/null"),
    ("state_json",    "cat /data/nxhome/update/state.json 2>/dev/null"),
    ("nxhome_ls",     "ls /data/nxhome 2>/dev/null"),
    ("boot_md5",      "md5sum /data/bin/start_app.sh 2>/dev/null"),
    ("watchdog_md5",  "md5sum /data/nxhome/gpio83feed.sh 2>/dev/null"),
    ("takeover",      "test -f /data/nxhome/.home-takeover && echo yes"),
]

# 旧平铺栈（HomeDeck 之前的自研栈）标志文件：出现且无 slots 指针 =
# 中间态-旧栈，栈可能正在运行，脚本不许踩，停下报告人工处理。
LEGACY_FLAT_MARKERS = ("nxhome-boot.sh", "runtime", "nx_light_bridge",
                       "nx_ha_bridge", "nx_buttons")

# 本型号出厂默认 telnet 凭据（全机统一，机主 2026-12-04 定案）。
# 【打包注入点】仓库源里这两个值必须保持空字符串占位——真实值只许
# 在分发副本里由打包环节按 PACKAGING.md 注入，绝不许提交进仓库
# （test_flash.py 有源文件守卫断言这两行为空）。为空 = 本副本未注入
# 默认凭据，脚本退回「凭据必须由用户提供」的原问齐流程。
DEFAULT_TELNET_USER = "root"        # __HD_INJECT_DEFAULT_USER__
DEFAULT_TELNET_PASSWORD = "123456"    # __HD_INJECT_DEFAULT_PASSWORD__

# 【打包注入点】分片载荷（第三十二棒）：整份 payload（slot/ +
# config/）在打包时由 embed_payload.py 打成 tar.gz、base85 编码后
# 切成 3 片纯文本分片（payload-1.txt / payload-2.txt /
# payload-3.txt，每片 ≤3MB），与脚本同放发布仓根目录；下面三项由
# 打包环节注入：分片清单（文件名 + 各片 sha256）、拼接后 base85
# 文本的总 sha256、tar.gz 本体的 sha256（细节见 PACKAGING.md）。
# 仓库源里三项必须保持空占位（test_flash.py 有源文件守卫断言）；
# 为空 = 本副本未注入分片清单（开发/组包形态，载荷走同目录
# payload/）。运行时取片：同目录已有且 sha 对得上用本地，缺片或
# 对不上按 PAYLOAD_SOURCES 顺序从发布仓下载该片；齐后拼接验总
# sha、解码再验 tar.gz sha，两验都过才解包，任一环不对 STEP 0
# 停、设备零接触。
PAYLOAD_PARTS = [
    ("payload-1.txt", "2a5d7414145edcda0162c7c3d530b997a0f9ebb32c978b7f9f4ceeac2ff2c5ab"),
    ("payload-2.txt", "5466f72a7b807afa6285f517361a02776b37b86b4d1ab85f80cb52787d8af935"),
    ("payload-3.txt", "4cb589104872a2b4f7611ce3fea7e0ddbb9526bc53e9b528da0ecaa098cc7750"),
]
PAYLOAD_B85_SHA256 = "d12454b29a3a0008c2d5ade85c723098be43d4963751d0b30eae11750253fd63"         # __HD_INJECT_PAYLOAD_B85_SHA256__
PAYLOAD_SHA256 = "7fcb055d0628286b8f57770a4e2da942a7c241c15a1d4c7544c4015a3c6c23fe"             # __HD_INJECT_PAYLOAD_SHA256__

# 分片下载源（发布仓根目录文件的直链），按序尝试，与后台更新的
# 多镜像同风格；常量可替换。测试可用环境变量 HOMEDECK_PAYLOAD_BASES
# 整体覆盖（逗号分隔的基地址，每项后可带或不带 /）。
PAYLOAD_SOURCES = [
    ("jsDelivr",
     "https://cdn.jsdelivr.net/gh/buynow2010/homedeck-firmware@main/"),
    ("ghfast",
     "https://ghfast.top/https://raw.githubusercontent.com/"
     "buynow2010/homedeck-firmware/main/"),
    ("raw.githubusercontent",
     "https://raw.githubusercontent.com/buynow2010/homedeck-firmware"
     "/main/"),
    ("gh-proxy",
     "https://gh-proxy.com/https://raw.githubusercontent.com/"
     "buynow2010/homedeck-firmware/main/"),
]

# 远端落位（HomeDeck 自家布局；原厂系统不用 /data/nxhome，推文件到
# 这里不影响原厂系统继续运行，见方案 §3.2 第 3 步）。
REMOTE_NXHOME = "/data/nxhome"          # TODO(sample)：零售原厂机 /data 布局待样机复核（本机实证为此路径）
REMOTE_SLOT = "a"                       # 首刷/清机装 a 槽；已装重装由 step1 按当前指针改选非当前槽
WATCHDOG_PROC = "gpio83feed"            # 只查存在，绝不启停（红线）
MIN_FREE_SLACK = 1.2                    # /data 剩余 >= payload 总量 x 本系数
DF_PATH = "/data"                       # TODO(sample)：df 挂载点按原厂布局核对

# WiFi 已连探测（第 2 步）：按顺序试，第一个给出可用输出的为准。
# TODO(sample)：原厂 WiFi 管理方式（wpa_cli / 自有守护）待样机定版。
WIFI_PROBES = [
    "wpa_cli -i wlan0 status 2>/dev/null",
    "ip addr show wlan0 2>/dev/null",
]

# 第 4 步切换命令（开机链 shim）。通用默认仍为空（fail-closed）：
# 163 批次的钩子命令由 step4 按实证在运行时组装（见
# build_batch_shim：开机入口 /data/bin/start_app.sh + data_app.sh
# 标记，双入口同写、md5 相等校验，出处见该函数注释）；其他批次 /
# test-override 没有现成钩子，须靠 --shim-commands 注入或等回填。
# 测试可用 --shim-commands <文件> 注入（一行一条）。
SHIM_COMMANDS = []

# 机器码（第十七棒定论口径）：素材 = eth0/wlan0 出厂 MAC 对，
# 机器码 = HD- + SHA-256("eth0_mac|wlan0_mac" 小写冒号式) 前 12 位
# 十六进制大写、4-4-4 分组。MAC 为出厂烧录、重刷不丢，故同一台屏
# 重刷后机器码不变。落点 = webcfg 的配置目录 machine.code（后台读
# 它显示/验激活；全仓此前无写入方，由本脚本在安装时落码，第二十九
# 棒）。原始 MAC 只在本机内存里算完即弃，不打印、不落任何文件。
MAC_PROBES = [
    ("eth0_mac", "cat /sys/class/net/eth0/address 2>/dev/null"),
    ("wlan0_mac", "cat /sys/class/net/wlan0/address 2>/dev/null"),
]
MACHINE_CODE_PATH = REMOTE_NXHOME + "/webcfg/machine.code"


def compute_machine_code(eth0_mac, wlan0_mac):
    """两块网卡的出厂 MAC -> 机器码（纯函数，可单测）。MAC 格式
    不合（读不到/全零/非六段十六进制）-> ValueError，绝不臆造。"""
    def _norm(v):
        v = (v or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", v):
            raise ValueError("unusable MAC %r" % (v,))
        if v == "00:00:00:00:00:00":
            raise ValueError("zero MAC")
        return v
    raw = "%s|%s" % (_norm(eth0_mac), _norm(wlan0_mac))
    h = hashlib.sha256(raw.encode("ascii")).hexdigest().upper()[:12]
    return "HD-%s-%s-%s" % (h[0:4], h[4:8], h[8:12])


# 第 5 步探活：HomeDeck 后台（webcfg，随固件走，端口与接口是自家口径）
BACKEND_PORT = 8080
BACKEND_PROBE_PATH = "/api/v2/meta"
STEP5_TIMEOUT_S = 300
STEP5_POLL_S = 5

STRONG_WARNING = (
    "刷机有风险：刷机过程中断电有可能把屏刷坏（变砖），"
    "我们没有救砖服务，后果自担。装好之后可以随时卸载回"
    "原厂系统（后台里有卸载入口），不用担心回不去。"
)

# 每步名称与粗略时长口径（STEP n START 行用；慢不等于卡死，只要没
# 打印 FAIL 就不许中断。时长口径与《先看我.md》信号表保持一致；
# 风险提示全文由本脚本在 PREFLIGHT 阶段打印，提示词不再复述。）
STEP_NAMES = {
    1: "fingerprint 认硬件 · 秒级",
    2: "environment 环境自检 · 秒级",
    3: "push 推送 · 分钟级（按包大小与 WiFi 速度）",
    4: "switch 切换 · 一分钟以内",
    5: "verify 验收 · 等屏重启，最长约 5 分钟",
}

# =====================================================================
# 最小 telnet 客户端（只做刷机需要的：协商应答 + 登录 + 跑命令）
#
# 真机行为（第三十三棒复现回填）：屏的 telnetd 连上后先发一串 IAC
# 协商（DO ECHO / DO NAWS / WILL ECHO / WILL SGA），等客户端逐条
# 回应了才发登录横幅；协商与横幅都可能被 TCP 切成任意碎片，横幅
# 距协商回应可达秒级。读法因此必须是流式的：协商解析状态跨 recv
# 块保持（半条协商不许吞、不许漏答），普通数据累积进缓冲，等待
# 一律按总截止时间算——块间空档（一次 recv 超时）不是失败，只是
# 数据还没到。旧读法按块解析协商、且发现探针把 0.5 秒的块间空档
# 当致命错误，真机上发现必 NONE（第三十三棒实测复现）。
# =====================================================================

IAC, DO, DONT, WILL, WONT, SB, SE = 255, 253, 254, 251, 252, 250, 240


class TelnetError(Exception):
    pass


class Telnet:
    def __init__(self, host, port=23, timeout=15):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = b""
        self.timeout = timeout
        # 协商解析状态（跨 recv 块保持）：0 普通数据 / 1 已见 IAC /
        # 2 已见 IAC+命令、等选项字节 / 3 子协商内 / 4 子协商内见 IAC
        self._iac_state = 0
        self._iac_cmd = 0
        # ANSI CSI 剥除状态（跨 recv 块保持，第三十六棒）：0 普通 /
        # 1 已见 ESC / 2 CSI 内（等终结字节）；_csi_held 暂存正在读
        # 的序列字节，形态不成立时原样吐回——不许错杀正常文本。
        self._csi_state = 0
        self._csi_held = bytearray()

    def _feed(self, data):
        """消费一段原始字节：协商序列逐条应答并剥离（DO->WONT、
        WILL->DONT；DONT/WONT 不回，防应答打转；子协商整段吞掉），
        转义的 IAC IAC 还原成一个 0xff 数据字节，其余字节累积进
        self.buf。半条协商留在状态里等下一块，绝不吞字节。"""
        out = bytearray()
        for b in data:
            st = self._iac_state
            if st == 0:
                if b == IAC:
                    self._iac_state = 1
                else:
                    out.append(b)
            elif st == 1:
                if b == IAC:
                    out.append(IAC)
                    self._iac_state = 0
                elif b in (DO, DONT, WILL, WONT):
                    self._iac_cmd = b
                    self._iac_state = 2
                elif b == SB:
                    self._iac_state = 3
                else:
                    self._iac_state = 0    # 两字节命令，无应答
            elif st == 2:
                if self._iac_cmd == DO:
                    self.sock.sendall(bytes([IAC, WONT, b]))
                elif self._iac_cmd == WILL:
                    self.sock.sendall(bytes([IAC, DONT, b]))
                self._iac_state = 0
            elif st == 3:
                if b == IAC:
                    self._iac_state = 4
            else:  # st == 4：子协商里的 IAC 之后
                self._iac_state = 0 if b == SE else 3
        self.buf += self._strip_csi(bytes(out))

    def _strip_csi(self, data):
        """剥除 ANSI CSI 序列（颜色、清行、光标移动等），返回剩下
        的字节。真机 tty 上 `ls` 的输出带颜色码（第三十六棒字节
        级实证：`\\x1b[1;32mgpio83feed.sh\\x1b[0m    \\x1b[0;0m
        wpa_backup.conf\\x1b[0m`——可执行粗绿、普通文件 0;0m），
        文件名带着转义码进解析，状态分类的集合比对全灭，一台特
        征全对的清机机被误判 unknown、STEP 1 停摆（第三轮真机
        模拟实证）。剥除放在读入层——协商剥离之后、进 buf 之前，
        所有探针 / run() / 登录同步一并受益，不必逐处清洗。

        严格形态（ECMA-48 CSI）：ESC [ + 参数字节 0x30-0x3F 若干
        + 中间字节 0x20-0x2F 若干 + 终结字节 0x40-0x7E 一个。状
        态跨 recv 块保持（序列可被 TCP 分片从中间切开，半条序列
        暂存等下一块）；ESC 后不跟 `[`、或序列中途出现形态外的
        字节 -> 暂存字节原样吐回、当前字节按普通字节重处理——
        宁可多留，不可错杀正常文本（含裸 ESC 的普通输出）。"""
        res = bytearray()
        for b in data:
            st = self._csi_state
            if st == 0:
                if b == 0x1B:
                    self._csi_state = 1
                    self._csi_held = bytearray([b])
                else:
                    res.append(b)
            elif st == 1:
                if b == 0x5B:                    # '['：CSI 成立
                    self._csi_state = 2
                    self._csi_held.append(b)
                else:
                    res += self._csi_held        # 不是 CSI：吐回 ESC
                    self._csi_held = bytearray()
                    self._csi_state = 0
                    if b == 0x1B:
                        self._csi_state = 1
                        self._csi_held = bytearray([b])
                    else:
                        res.append(b)
            else:                                # st == 2：CSI 内
                if 0x30 <= b <= 0x3F or 0x20 <= b <= 0x2F:
                    self._csi_held.append(b)     # 参数/中间字节
                elif 0x40 <= b <= 0x7E:
                    self._csi_held = bytearray()  # 终结字节：整段丢弃
                    self._csi_state = 0
                else:
                    res += self._csi_held        # 形态外字节：吐回
                    self._csi_held = bytearray()
                    self._csi_state = 0
                    if b == 0x1B:
                        self._csi_state = 1
                        self._csi_held = bytearray([b])
                    else:
                        res.append(b)
        return bytes(res)

    def _fill(self, timeout):
        """读一段（至多等 timeout 秒）。读到任何字节（哪怕只是协商
        字节）返回 True；超时无字节返回 False——不算失败，调用方按
        自己的总截止时间决定去留；连接被关 -> TelnetError。"""
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(4096)
        except socket.timeout:
            return False
        if not data:
            raise TelnetError("connection closed by device")
        self._feed(data)
        return True

    def read_until(self, pattern, timeout=None):
        """pattern: compiled bytes regex. Returns (match, text_before)。
        等到总截止时间为止，块间空档不提前判失败。"""
        deadline = time.time() + (timeout or self.timeout)
        while True:
            m = pattern.search(self.buf)
            if m:
                text = self.buf[:m.start()]
                self.buf = self.buf[m.end():]
                return m, text
            left = deadline - time.time()
            if left <= 0:
                raise TelnetError("timeout waiting for %r" % pattern.pattern)
            self._fill(left)

    def wait_for(self, needle, timeout):
        """等 needle（bytes）出现在输入流里：出现返回 True；总截止
        时间内没出现、或连接断开，返回 False（不抛异常）。发现探针
        的问候语前置过滤用它——慢设备、碎片横幅都不许被块间空档
        误杀（旧探针 0.5 秒一读、超时即断，真机必 NONE）。"""
        deadline = time.time() + timeout
        while needle not in self.buf:
            left = deadline - time.time()
            if left <= 0:
                return False
            try:
                self._fill(left)
            except TelnetError:
                return False
        return True

    def send_line(self, line):
        self.sock.sendall(line.encode("utf-8", "replace") + b"\r\n")

    def login(self, user, password):
        self.read_until(re.compile(rb"login:\s*$", re.M))
        self.send_line(user)
        self.read_until(re.compile(rb"[Pp]assword:\s*$", re.M))
        self.send_line(password)
        # sync on a sentinel so later run() parsing is deterministic.
        # 先补一个空行再打哨兵（与 run() 同理，第三十四棒）：登录
        # 横幅/提示符不保证以换行收尾（终端回显关着时提示符就贴在
        # 哨兵前面），空行先把残行收掉，__HD_READY__ 必在独立行，
        # 行首锚定的正则才命得中。
        # 第三十五棒：同一行里先关终端回显（stty -echo）。真机
        # tty 登录后默认带回显，长命令的回显会被终端在约 72 列
        # 处折行（偶带空格），回显跨多行后任何「剥首行回显」的
        # 解析假设都会碎（主代理真机实证：model 输出被解析成回
        # 显命令行本身、ioctrl 的 md5 被解析成折行尾巴「_rc」）。
        # 合一条发：这行自己的回显只出现一次（敲下时回显还开
        # 着）、不影响 READY 行首锚定；stty 生效后字节流只剩
        # 「# 输出\r\n# 」（提示符+输出+提示符），run() 按这个世
        # 界解析。stty 缺失/失败不许拖垮登录：2>/dev/null 压掉
        # 报错、`;` 链照常走到 READY，回显仍开的世界由 run()
        # 的折行回显剥离兜底（见 run() 注释）。
        self.send_line("stty -echo 2>/dev/null; echo; echo __HD_READY__")
        self.read_until(re.compile(rb"(?m)^__HD_READY__\s*$"), timeout=20)

    def run(self, cmd, timeout=30):
        """Run one command; returns (rc, output_text)."""
        # 结束哨兵必须落在独立行：先把退出码存进 __hd_rc，补一个
        # 空行收掉命令输出的残行，再打哨兵。没有这个空行时，输出
        # 不带尾换行的命令（如 model 探针 cat /proc/device-tree/
        # model，真机输出是裸 `nx5` 无换行）会把哨兵粘在输出尾行
        # 上（`nx5__HD_END_0`），行首锚定的正则永不命中——等满
        # 超时不说，哨兵迟到还会污染下一条命令的输出、全体错位
        # （第三十四棒真机实证：发现第二层根因）。解析正则同时
        # 放宽为「哨兵串 + 可选空白 + 行尾」：即使哨兵仍被粘连
        # （如命令自己动了终端设置），match 起点之前就是完整输
        # 出、残行不丢不串。回显的命令行里只有 `__HD_END_$` 字
        # 面（$ 不是数字），不会误命中。
        sent = "%s; __hd_rc=$?; echo; echo __HD_END_$__hd_rc" % cmd
        self.send_line(sent)
        m, text = self.read_until(
            re.compile(rb"__HD_END_(\d+)[ \t]*\r?\n"), timeout=timeout)
        rc = int(m.group(1))
        out = text.decode("utf-8", "replace")
        return rc, self._parse_output(out, sent)

    @staticmethod
    def _strip_echo(text, sent):
        """text 以「刚发出的整行命令的回显」开头时，把回显剥掉
        返回剩余文本；不像回显 -> None。

        回显形态（第三十五棒，按 login() 关回显后的两个世界）：
        - 回显仍开（stty 缺失/失败的兜底世界）：终端先打提示符
          `# `，再回显整行；长行在约 72 列处被折行——折点插入
          \r\n、偶带一个空格。逐字比对时跳过这些折行字节即可
          对齐（命令行自身的空格是 sent 的一部分、按字面比
          对，不会被误跳）。
        - 剥完后紧跟的那个换行是回显的行尾，一并去掉。
        """
        i = 2 if text.startswith("# ") else 0
        j = 0
        while j < len(sent):
            if i >= len(text):
                return None
            if text[i] == sent[j]:
                i += 1
                j += 1
            elif text[i] in "\r\n":
                i += 1                       # 折行字节
            elif text[i] == " " and sent[j] != " " \
                    and i + 1 < len(text) and text[i + 1] == sent[j]:
                i += 1                       # 折点偶带的空格
            else:
                return None
        rest = text[i:]
        if rest.startswith("\r\n"):
            rest = rest[2:]
        elif rest[:1] in ("\r", "\n"):
            rest = rest[1:]
        return rest

    @staticmethod
    def _parse_output(out, sent):
        """哨兵之前的文本 -> 命令输出（第三十五棒重做）。

        主世界（login 已 stty -echo）：流里只有提示符与输出，
        形如 `# 结果\r\n# ` 在哨兵处被切开后剩下 `# 结果\r\n`
        ——剥掉行首那一个 `# ` 提示符即是输出。兜底世界（回显
        仍开）：先试 _strip_echo 剥掉整行回显（带折行容错），
        剥不动再按提示符剥。两种都落空时原样保留（最后统一
        strip），宁可多留不可错杀输出。另：login 的 READY 若
        因折行回显假命中而残留一行 __HD_READY__ 在输出头部，
        在这里丢掉。第 34 棒的粘连哨兵/无尾换行处理在
        read_until 的切分层，本层不动、不得回归。第三十六棒：
        兜底分支先削掉打头的空行再认提示符——提示符前垫着空行
        时 startswith("# ") 落空、「# nx5」曾整段漏剥（发现探
        针的 model 即如此带回了 `# ` 前缀）。
        """
        rest = Telnet._strip_echo(out, sent)
        if rest is None:
            rest = out.lstrip("\r\n")
            if rest.startswith("# "):
                rest = rest[2:]
        lines = rest.splitlines()
        if lines and lines[0].strip() == "__HD_READY__":
            lines = lines[1:]
        return "\n".join(lines).strip()


# =====================================================================
# 工具
# =====================================================================

def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def md5_hex(data):
    return hashlib.md5(data).hexdigest()


def payload_files(payload_dir):
    """Returns list of (relpath, local_abspath, kind)；kind 为
    "slot"（槽文件）或 "config"（底座/配置骨架）。布局见
    payload/README.md。"""
    files = []
    slot_root = os.path.join(payload_dir, "slot")
    if os.path.isdir(slot_root):
        for name in sorted(os.listdir(slot_root)):
            lp = os.path.join(slot_root, name)
            if os.path.isfile(lp):
                files.append((os.path.join("slot", name), lp, "slot"))
    cfg_root = os.path.join(payload_dir, "config")
    if os.path.isdir(cfg_root):
        for base, _dirs, files_ in os.walk(cfg_root):
            for name in sorted(files_):
                lp = os.path.join(base, name)
                rel = os.path.relpath(lp, cfg_root)
                files.append((os.path.join("config", rel), lp, "config"))
    return files


def remote_path(rel, kind, slot):
    """payload 相对路径 -> 设备落点（槽文件按目标槽位展开）。"""
    sub = rel.split("/", 1)[1].replace(os.sep, "/")
    if kind == "slot":
        return "%s/slots/%s/%s" % (REMOTE_NXHOME, slot, sub)
    return "%s/%s" % (REMOTE_NXHOME, sub)


def payload_inventory(payload_dir, slot=REMOTE_SLOT):
    """兼容旧口径：[(relpath, local_abspath, remote_abspath)]。"""
    return [(rel, lp, remote_path(rel, kind, slot))
            for rel, lp, kind in payload_files(payload_dir)]


def _payload_bases():
    """分片下载基地址列表 [(名称, 基地址)]。环境变量
    HOMEDECK_PAYLOAD_BASES 非空时整体覆盖（测试/镜像迁移用）。"""
    raw = os.environ.get("HOMEDECK_PAYLOAD_BASES", "").strip()
    if raw:
        return [("env-%d" % (i + 1), b.strip())
                for i, b in enumerate(raw.split(",")) if b.strip()]
    return list(PAYLOAD_SOURCES)


def _download_part(name, want_sha):
    """按源序下载一片分片，sha256 对上才算拿到。全部源都拿不到
    完好的一片 -> PreflightFail 并点名是哪一片（STEP 0 停）。"""
    errors = []
    for label, base in _payload_bases():
        url = base.rstrip("/") + "/" + name
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "homedeck-flash"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
        except Exception as e:
            errors.append("%s: %s" % (label, e))
            continue
        if sha256_hex(data) == want_sha:
            print("payload: part %s downloaded from %s (sha256 ok)"
                  % (name, label))
            return data
        errors.append("%s: sha256 mismatch" % label)
    raise PreflightFail(
        "payload part %s could not be obtained intact (no usable "
        "local copy; all download sources failed: %s) - check the "
        "network, or download %s from the release repo into the "
        "same folder as flash.py and rerun"
        % (name, "; ".join(errors), name))


def _gather_payload_b85():
    """取齐分片并按序拼接成完整 base85 文本（bytes）。

    每片先看脚本同目录：文件在且 sha256 对得上就用本地；缺失或
    对不上就下载该片（下载结果同样验 sha）。任一片最终拿不到
    完好版本 -> PreflightFail 点名该片，STEP 0 停、设备零接触。
    """
    script_dir = os.path.dirname(os.path.abspath(__file__))
    chunks = []
    for name, want_sha in PAYLOAD_PARTS:
        data = None
        local = os.path.join(script_dir, name)
        if os.path.isfile(local):
            with open(local, "rb") as f:
                cand = f.read()
            if sha256_hex(cand) == want_sha:
                data = cand
            else:
                print("payload: local part %s fails its sha256 - "
                      "fetching a fresh copy" % name)
        if data is None:
            data = _download_part(name, want_sha)
        chunks.append(data)
    return b"".join(chunks)


def _load_split_payload():
    """分片载荷：取齐分片 -> 验拼接总 sha -> 解码 -> 验 tar.gz
    本体 sha -> 安全解包到临时目录并返回其路径（退出时自动清理）。

    两道 sha 与解包路径校验任一环不对 -> PreflightFail（STEP 0
    停，设备零接触）；解包前的 sha 自验就在本函数内，不许绕。
    解包逐条目拒绝绝对路径与 .. 穿越。
    """
    blob85 = _gather_payload_b85()
    if sha256_hex(blob85) != PAYLOAD_B85_SHA256:
        raise PreflightFail("payload parts total sha256 mismatch - "
                            "the parts do not belong together; get "
                            "fresh copies from the release repo and "
                            "rerun")
    try:
        raw = base64.b85decode(blob85)
    except Exception as e:
        raise PreflightFail("payload is corrupt (decode: %s)" % e)
    if sha256_hex(raw) != PAYLOAD_SHA256:
        raise PreflightFail("payload sha256 mismatch - the assembled "
                            "payload is damaged; get fresh copies "
                            "from the release repo and rerun")
    dest = tempfile.mkdtemp(prefix="hdflash-payload-")
    atexit.register(shutil.rmtree, dest, ignore_errors=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            for m in tf.getmembers():
                parts = m.name.replace("\\", "/").split("/")
                if m.name.startswith("/") or ".." in parts:
                    raise PreflightFail("payload has unsafe "
                                        "path: %s" % m.name)
                if m.isdir() or m.isfile():
                    try:
                        # filter="data"：与上面的逐条目路径检查同向
                        # 的第二道关（剥离绝对路径/穿越/设备文件），
                        # 且让 3.12+ 不再打 DeprecationWarning。
                        tf.extract(m, dest, filter="data")
                    except TypeError:
                        # 没有 filter 参数的老 Python（<3.12）：上面
                        # 的逐条目路径检查仍在原样把关，不放宽。
                        tf.extract(m, dest)
    except PreflightFail:
        raise
    except Exception as e:
        raise PreflightFail("payload is corrupt (extract: %s)" % e)
    return dest


def resolve_payload(args):
    """定位 payload 目录。顺序：--payload 参数 -> 脚本同目录 payload/
    （有实际载荷文件时）-> 分片载荷（同目录分片/按需下载）。都没有
    -> PreflightFail。"""
    if args.payload_explicit:
        return args.payload
    if payload_inventory(args.payload):
        return args.payload
    if PAYLOAD_PARTS:
        dest = _load_split_payload()
        if not payload_inventory(dest):
            raise PreflightFail("payload parts carry no slot/ or "
                                "config/ files - the copies are damaged")
        print("payload: split payload verified (parts + sha256 ok, "
              "%d files)" % len(payload_inventory(dest)))
        return dest
    raise PreflightFail("no payload found: no payload/ next to the "
                        "script and no payload parts manifest in "
                        "this copy - use a complete distribution copy")


class Fail(Exception):
    def __init__(self, step, reason):
        self.step = step
        self.reason = reason


class HwMismatch(Exception):
    pass


# =====================================================================
# 五步
# =====================================================================

def _run_probes(tn, probes):
    got = {}
    for key, cmd in probes:
        try:
            rc, out = tn.run(cmd)
        except TelnetError as e:
            raise Fail(1, "probe %s failed: %s" % (key, e))
        got[key] = out if rc == 0 else ""
    return got


def _hash_of(text, length):
    """从命令输出里提取一个独立的 length 位十六进制哈希串：
    两侧不能再挨着十六进制字符（64 位 sha256 不会被误截成
    32 位 md5）。找不到返回空串，调用方按「没读到」处理，
    绝不拿脏值比对。"""
    m = re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{%d}(?![0-9a-fA-F])"
                  % length, text or "")
    return m.group(0).lower() if m else ""


def _md5_of(probe_out):
    """从探针输出里提取 md5（第三十五棒加固）：旧实现假设整
    段输出第一个词就是哈希行，输出里混进提示符/折行回显尾
    巴（如「_rc」）时就会把尾巴当哈希，改为按形态提取。"""
    return _hash_of(probe_out, 32)


def match_batch(got, override):
    """指纹比对。返回批次名。override（--expect-json）非空时走旧
    子串语义、批次记为 test-override。无任何批次命中且 ioctrl 读到
    了值 -> HwMismatch 并明确写「批次未支持」；整表皆空 -> Fail
    （fail-closed，不许拿空表放行）。"""
    if override is not None:
        for key, want in override.items():
            val = got.get(key, "")
            if not val or want not in val:
                raise HwMismatch("key=%s expected substring %r, got %r"
                                 % (key, want, val[:80]))
        return "test-override"
    tables = {b: t for b, t in SUPPORTED_BATCHES.items() if t}
    if not tables:
        raise Fail(1, "fingerprint table not populated yet "
                      "(no supported batch has measured values)")
    for batch in sorted(tables):
        table = tables[batch]
        if all(got.get(k) and want in got[k]
               for k, want in table.items()):
            return batch
    raise HwMismatch(
        "batch not supported (批次未支持): ioctrl_md5=%s compatible=%r "
        "uname=%r fwver=%r - supported batches: %s; stop and report "
        "these values to the author, do not retry with another "
        "batch's values"
        % (_md5_of(got.get("ioctrl", "")), got.get("compatible", "")[:60],
           got.get("uname", "")[:60], got.get("fwver", "")[:20],
           ", ".join(sorted(tables))))


def classify_state(sp, boot_md5_map):
    """状态分类（纯函数，可单测）。sp 为 STATE_PROBES 的原始输出。
    返回 (state, feats)；state ∈ factory / homedeck / cleared /
    legacy / unknown。判不出的绝不猜，归 unknown 并带全特征。

    cleared 的判据（第三十棒审查 B1）：/data/nxhome 内容 ⊆
    {gpio83feed.sh, wpa_backup.conf} 且含 gpio83feed.sh、开机
    入口 md5 = v9.7-clean、喂狗脚本 md5 = 已知原件。
    wpa_backup.conf 是清机开机脚本的 WiFi 凭据守卫每次开机落
    的备份——清机机只要重启过一次目录里就必然有它，早先「恰好
    只有一个文件」的判据会把重启过的清机机误判 unknown。"""
    feats = {}
    cur = sp.get("slots_current", "").strip()
    feats["slots_current"] = cur if cur in ("a", "b") else ""
    names = [n for n in sp.get("nxhome_ls", "").split() if n]
    feats["nxhome_names"] = names
    feats["boot_md5"] = _md5_of(sp.get("boot_md5", ""))
    feats["watchdog_md5"] = _md5_of(sp.get("watchdog_md5", ""))
    feats["takeover"] = "yes" in sp.get("takeover", "")
    pending = ""
    m = re.search(r'"pending_slot"\s*:\s*"([ab])"', sp.get("state_json", ""))
    if m:
        pending = m.group(1)
    feats["pending_slot"] = pending
    feats["slot_version"] = sp.get("slot_version", "").strip()

    if feats["slots_current"]:
        if pending:
            return "blocked-pending", feats
        if feats["slot_version"]:
            return "homedeck", feats
        return "unknown", feats     # 有指针却读不到槽版本：不猜
    legacy = [n for n in LEGACY_FLAT_MARKERS if n in names]
    if legacy:
        feats["legacy_markers"] = legacy
        return "legacy", feats
    if not names:
        return "factory", feats
    if names and "gpio83feed.sh" in names and \
            set(names) <= {"gpio83feed.sh", "wpa_backup.conf"} and \
            feats["boot_md5"] == boot_md5_map["v97_clean"] and \
            feats["watchdog_md5"] == WATCHDOG_MD5_KNOWN:
        return "cleared", feats
    return "unknown", feats


def step1_identify(tn, override, boot_md5_map):
    """认硬件 + 判状态：第 1 步先读指纹定批次，再读状态特征分流。
    返回 (detail, ctx)。批次对不上 -> HwMismatch；状态判不出或属
    旧栈/待确认 -> Fail 并把特征原样打印（STATE 行），不许猜。"""
    got = _run_probes(tn, FINGERPRINT_PROBES)
    batch = match_batch(got, override)
    sp = _run_probes(tn, STATE_PROBES)
    if sp.get("slots_current", "").strip() in ("a", "b"):
        cur = sp["slots_current"].strip()
        try:
            rc, out = tn.run("cat %s/slots/%s/VERSION 2>/dev/null"
                             % (REMOTE_NXHOME, cur))
            sp["slot_version"] = out if rc == 0 else ""
        except TelnetError:
            sp["slot_version"] = ""
    state, feats = classify_state(sp, boot_md5_map)
    print("STATE %s batch=%s slots_current=%s slot_version=%s "
          "pending_slot=%s boot_md5=%s watchdog_md5=%s takeover=%s "
          "nxhome=%s"
          % (state, batch, feats["slots_current"] or "-",
             feats["slot_version"] or "-", feats["pending_slot"] or "-",
             feats["boot_md5"] or "-", feats["watchdog_md5"] or "-",
             "yes" if feats["takeover"] else "no",
             ",".join(feats["nxhome_names"]) or "-"))
    ctx = {"batch": batch, "state": state, "feats": feats,
           "target_slot": REMOTE_SLOT}
    if state == "homedeck":
        cur = feats["slots_current"]
        ctx["target_slot"] = "b" if cur == "a" else "a"
        ctx["detail"] = ("reinstall: current slot %s (version %s) kept "
                         "running, new payload goes to slot %s; config "
                         "backed up first and kept"
                         % (cur, feats["slot_version"], ctx["target_slot"]))
    elif state == "factory":
        ctx["detail"] = "fresh install on factory state"
    elif state == "cleared":
        ctx["detail"] = ("intermediate (cleared) state: watchdog script "
                         "and clean boot chain present; install "
                         "completes what is missing, watchdog handover "
                         "never interrupted")
    elif state == "blocked-pending":
        raise Fail(1, "an update install is pending confirm on this "
                      "device (pending_slot=%s) - resolve it first "
                      "(let the device finish its health window or "
                      "roll back), do not flash over it"
                      % feats["pending_slot"])
    elif state == "legacy":
        raise Fail(1, "device runs a pre-HomeDeck flat stack "
                      "(markers: %s) which may be live - the flash "
                      "script must not trample a running stack; stop "
                      "and report for manual handling"
                      % ", ".join(feats.get("legacy_markers", [])))
    else:
        raise Fail(1, "cannot determine device state - features are "
                      "printed on the STATE line above; stop and "
                      "report them verbatim, do not guess")
    # 机器码：状态可刷行后才算（判不出的状态不碰）。读不到 MAC 就
    # 停——机器码是激活的根，宁可停下也不许拿假码往下走。
    macs = _run_probes(tn, MAC_PROBES)
    try:
        ctx["machine_code"] = compute_machine_code(
            macs.get("eth0_mac", ""), macs.get("wlan0_mac", ""))
    except ValueError as e:
        raise Fail(1, "cannot generate the machine code: %s - stop "
                      "and report; do not flash without it" % e)
    print("MACHINE CODE %s (generated from the unit's factory MACs; "
          "written to the device in step 3)" % ctx["machine_code"])
    return ("fingerprint matched batch %s; state=%s - %s"
            % (batch, state, ctx["detail"])), ctx


def _proc_alive(tn, name):
    """进程存在性（只观察，绝不启停）：三路判据，任一命中即活。

    第一路 pidof + /proc comm 精确匹配——只对二进制进程成立：
    comm 是 exec 的文件名，与 pidof 同口径。
    第二路 /proc cmdline（第三十七棒）：脚本形态的进程 comm 永远
    是解释器名（喂狗 gpio83feed 在真机上是 `sh
    /data/nxhome/gpio83feed.sh`，PID 181、comm=`sh`），第一路对
    它永远是瞎的——第四轮真机模拟 STEP 2 就死在这里（喂狗活着
    却报 not found）。故再扫一遍 cmdline：某进程的某个 argv 词元
    的 basename 等于 name（或 name + ".sh"，脚本以路径被解释器
    拉起时词元是脚本全路径）即算活；判读在本地做（见
    _parse_proc_dump），设备侧只负责转储。
    防自命中两道：① 转储命令先 `echo HDSELF $$` 报出执行转储的
    shell 自己的 PID，判读时整行排除该 PID 的进程——探测命令的
    文本若以任何形式出现在某个进程的 cmdline 里，也只会出现在
    探测者自己名下；② argv 按词元逐个比 basename，`-c` 字符串
    之类「整段文本里提到 name」的词元 basename 不等于 name，
    不算命中。"""
    rc, _out = tn.run("pidof %s 2>/dev/null || "
                      "for p in /proc/[0-9]*/comm; do cat $p 2>/dev/null; "
                      "done | grep -x %s" % (name, name))
    if rc == 0:
        return True
    rc, out = tn.run("echo HDSELF $$; "
                     "for p in /proc/[0-9]*; do "
                     "echo \"P ${p#/proc/}\"; "
                     "echo \"C $(cat $p/comm 2>/dev/null)\"; "
                     "tr '\\0' '\\n' < $p/cmdline 2>/dev/null "
                     "| sed 's/^/A /'; done")
    if rc != 0:
        return False
    return _parse_proc_dump(out, name)


def _parse_proc_dump(out, name):
    """_proc_alive 第二路的本地判读（纯函数，可单测）。

    转储格式（每行一条）：`HDSELF <pid>` 一行（探测 shell 自身，
    整行排除）、`P <pid>` 进程头、`C <comm>`、`A <argv 词元>`
    若干。命中条件：comm 精确等于 name，或某 argv 词元的
    basename 等于 name / name + ".sh"。HDSELF 那个 PID 名下的
    comm 与词元一律不算（防探测自命中）。"""
    self_pid = None
    cur_pid = None
    for line in out.splitlines():
        if line.startswith("HDSELF "):
            parts = line.split()
            if len(parts) == 2:
                self_pid = parts[1]
        elif line.startswith("P "):
            cur_pid = line[2:].strip()
        elif cur_pid is None or cur_pid == self_pid:
            continue
        elif line.startswith("C "):
            if line[2:].strip() == name:
                return True
        elif line.startswith("A "):
            base = line[2:].strip().rsplit("/", 1)[-1]
            if base == name or base == name + ".sh":
                return True
    return False


def step2_environment(tn, payload_bytes, ctx):
    """环境自检：存储剩余 / 喂狗有人喂 / WiFi 已连。只读，不动进程。

    喂狗判据按状态分（审计第二十七棒）：已装/清机态喂狗是自家
    gpio83feed，必须在跑；原厂态喂狗归原厂栈（163 批次为原厂 GUI
    进程内喂狗），查原厂服务在跑即可——原厂态根本不存在名为
    gpio83feed 的进程，拿它当判据会误拒所有原厂机。"""
    # -- storage free on DF_PATH
    rc, out = tn.run("df -k %s 2>/dev/null || df -k /" % DF_PATH)
    free_kb = None
    if rc == 0:
        for line in reversed(out.splitlines()):
            parts = line.split()
            if len(parts) >= 4 and parts[3].isdigit():
                free_kb = int(parts[3])
                break
    if free_kb is None:
        raise Fail(2, "cannot read free space (df)")
    need_kb = payload_bytes * MIN_FREE_SLACK / 1024.0
    if free_kb < need_kb:
        raise Fail(2, "not enough free space: have %d KB, need %d KB"
                      % (free_kb, int(need_kb)))
    # -- watchdog being fed (existence only - NEVER start/stop it)
    state = ctx.get("state") if ctx else None
    if state == "factory":
        feeder = None
        for name in ("linkdora_broker", "aciga_devinfo", "aciga_lvgl"):
            if _proc_alive(tn, name):
                feeder = "factory service %s" % name
                break
        if feeder is None:
            raise Fail(2, "no factory service found feeding the "
                          "watchdog (linkdora_broker / aciga_devinfo / "
                          "aciga_lvgl all absent) - refusing to flash")
    else:
        if not _proc_alive(tn, WATCHDOG_PROC):
            raise Fail(2, "watchdog process %s not found - refusing "
                          "to flash" % WATCHDOG_PROC)
        feeder = WATCHDOG_PROC
    # -- wifi connected
    wifi_ok = False
    for probe in WIFI_PROBES:
        try:
            rc, out = tn.run(probe)
        except TelnetError:
            continue
        if rc == 0 and ("wpa_state=COMPLETED" in out or "inet " in out):
            wifi_ok = True
            break
    if not wifi_ok:
        raise Fail(2, "wifi not connected (finish factory wifi setup first)")
    return "free %d KB, watchdog fed by %s, wifi connected" \
        % (free_kb, feeder)


def _remote_md5(tn, rp):
    """设备上某文件的 md5（不存在/读不到返回 None）。"""
    try:
        rc, out = tn.run("md5sum %s 2>/dev/null" % rp)
    except TelnetError:
        return None
    if rc == 0:
        return _md5_of(out) or None
    return None


def _backup_homedeck(tn, ctx):
    """已装态重装前整份备份：/data/nxhome 下除 slots/ 与日志外的
    全部条目拷进 preflash-backup-<时间戳>/（配置与激活的保险，
    口径与 uninstall 的「默认保留」一致）。返回备份目录。"""
    ts = time.strftime("%Y%m%d%H%M%S")
    bk = "%s/preflash-backup-%s" % (REMOTE_NXHOME, ts)
    rc, _ = tn.run("mkdir -p %s" % bk)
    if rc != 0:
        raise Fail(3, "cannot create backup dir %s" % bk)
    copied = 0
    for name in ctx["feats"]["nxhome_names"]:
        if name == "slots" or name.startswith("preflash-backup-") \
                or name.endswith(".log"):
            continue
        src = "%s/%s" % (REMOTE_NXHOME, name)
        rc, _ = tn.run("cp -a %s %s/" % (src, bk))
        if rc != 0:
            rc, _ = tn.run("cp -Rp %s %s/" % (src, bk))
        if rc != 0:
            raise Fail(3, "backup failed at %s - nothing was "
                          "overwritten yet; stop and report" % src)
        copied += 1
    print("BACKUP OK %s (%d entries, config + activation preserved)"
          % (bk, copied))
    return bk


# 底座清单（base/manifest.tsv）权限列为 755 的 config 文件（落点
# 相对 /data/nxhome 的子路径）。设备端 wget 落盘一律 0644，第 3 步
# 推完必须逐个补 chmod 755——其中 nx_sntp / slot_health.sh /
# kmsglog.sh / bl_pub 是按路径直接执行的，缺了可执行位会静默哑
# 掉（第三十棒审查 B2）。改底座清单必须同步改此表，test_flash
# 有对表用例拿 base/manifest.tsv 守着。
CONFIG_EXEC_SUBPATHS = frozenset([
    "gpio83feed.sh",
    "clocksync.sh",
    "nx_sntp",
    "kmsglog.sh",
    "bl_pub",
    "nx_earlyframe",
    "nxhome-boot.sh",
    "runtime_keeper.sh",
    "button_keeper.sh",
    "webcfg_keeper.sh",
    "webcfg/wifi_switch.sh",
    "uninstall.sh",
    "gateway_keeper.sh",
    "slot_health.sh",
])


def step3_push(tn, payload_dir, files, pc_ip_holder, ctx):
    """推送：本机开临时 HTTP 服务，设备用 busybox wget 逐个拉，
    每拉一个就在设备上核哈希。落盘规则按状态分（审计第二十七棒）：

    * 槽文件写目标槽（首刷/清机 = a；已装重装 = 非当前槽），从不
      原地覆盖正在运行的槽；
    * config/ 文件（底座 + 配置骨架）已存在的先比 md5：相同跳过；
      不同一律保留设备现状不覆盖（已装态那是用户配置/现行底座，
      原厂/清机态本不该有差异文件）——唯独喂狗脚本例外：它正在
      运行，原地覆盖会读坏执行流，不同即停下报告，绝不覆盖；
    * 已装态动手前先整份备份（见 _backup_homedeck）；
    * config/ 里底座清单标 755 的文件推完逐个补 chmod 755
      （wget 落盘恒 0644，不补则按路径直接执行的 nx_sntp /
      slot_health.sh / kmsglog.sh / bl_pub 会静默哑掉）。
    """
    target = ctx["target_slot"]
    state = ctx["state"]
    if state == "homedeck":
        _backup_homedeck(tn, ctx)
    items = [(rel, lp, kind, remote_path(rel, kind, target))
             for rel, lp, kind in files]
    # start the file server first so we know the port
    handler = lambda *a, **kw: SimpleHTTPRequestHandler(  # noqa: E731
        *a, directory=payload_dir, **kw)
    httpd = ThreadingHTTPServer(("0.0.0.0", 0), handler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    pushed = skipped = kept = 0
    try:
        pc_ip = pc_ip_holder[0]
        base = "http://%s:%d" % (pc_ip, port)
        # remote dirs
        dirs = sorted({rp.rsplit("/", 1)[0] for _rel, _lp, _k, rp in items})
        for d in dirs:
            rc, _ = tn.run("mkdir -p %s" % d)
            if rc != 0:
                raise Fail(3, "mkdir %s failed" % d)
        for rel, lp, kind, rp in items:
            with open(lp, "rb") as f:
                data = f.read()
            want_md5 = md5_hex(data)
            if kind == "config":
                have = _remote_md5(tn, rp)
                if have is not None and have == want_md5:
                    skipped += 1
                    continue
                if have is not None:
                    if rp.endswith("/" + "gpio83feed.sh"):
                        raise Fail(3, "watchdog script on device "
                                      "differs from the payload copy - "
                                      "refusing to overwrite a running "
                                      "watchdog script in place; stop "
                                      "and report (device md5 %s, "
                                      "payload md5 %s)"
                                      % (have, want_md5))
                    kept += 1
                    print("STEP 3 KEEP %s (device copy differs, kept "
                          "as-is)" % rel)
                    continue
            url = "%s/%s" % (base, rel.replace(os.sep, "/"))
            rc, out = tn.run("busybox wget -q -O %s %s" % (rp, url), timeout=120)
            if rc != 0:
                raise Fail(3, "download failed for %s (wget rc=%d)" % (rel, rc))
            # hash check on device: sha256sum preferred, md5sum fallback
            want_sha = sha256_hex(data)
            rc, out = tn.run("sha256sum %s 2>/dev/null" % rp)
            got = _hash_of(out, 64) if rc == 0 else ""
            if got:
                if got != want_sha:
                    raise Fail(3, "sha256 mismatch for %s" % rel)
            else:
                rc, out = tn.run("md5sum %s 2>/dev/null" % rp)
                got = _md5_of(out) if rc == 0 else ""
                if not got or got != want_md5:
                    raise Fail(3, "md5 mismatch for %s" % rel)
            pushed += 1
        # executables in the slot must be runnable
        rc, _ = tn.run("chmod 755 %s/slots/%s/* 2>/dev/null; true"
                       % (REMOTE_NXHOME, target))
        # config files land 0644 through wget whatever the base
        # manifest says: restore the exec bit on every config file
        # the manifest marks 755 - including ones skipped as already
        # identical, which an earlier run may have left 0644
        # (review B2).
        for rel, _lp, kind, rp in items:
            if kind != "config":
                continue
            if rel.split("/", 1)[1].replace(os.sep, "/") \
                    in CONFIG_EXEC_SUBPATHS:
                tn.run("chmod 755 %s 2>/dev/null; true" % rp)
        _ensure_machine_code(tn, ctx)
        return ("%d files pushed and hash-verified, %d already "
                "identical, %d kept as-is (slot %s)"
                % (pushed, skipped, kept, target))
    finally:
        httpd.shutdown()
        httpd.server_close()


def _ensure_machine_code(tn, ctx):
    """落机器码（第 3 步，切换之前）：webcfg 读 webcfg/machine.code
    显示机器码、验激活，此前全仓无写入方。规则写死：已有且与第 1
    步按出厂 MAC 算出的码一致 -> 跳过；已有但不一致 -> 停下报告
    两个码，绝不覆盖设备身份；没有 -> 写入。写失败在切换前停，
    不带着缺码状态进第 4 步。"""
    code = ctx.get("machine_code")
    if not code:
        raise Fail(3, "internal: machine code was not generated in "
                      "step 1 - stop and report")
    try:
        rc, out = tn.run("cat %s 2>/dev/null" % MACHINE_CODE_PATH)
    except TelnetError as e:
        raise Fail(3, "cannot read existing machine.code: %s" % e)
    have = out.strip() if rc == 0 else ""
    if have:
        if have == code:
            print("MACHINE CODE %s already on device - kept" % code)
            return
        raise Fail(3, "machine.code on the device (%s) does not match "
                      "the code generated from this unit's factory "
                      "MACs (%s) - refusing to overwrite a device "
                      "identity; stop and report both codes verbatim"
                      % (have, code))
    rc, _ = tn.run("mkdir -p %s/webcfg" % REMOTE_NXHOME)
    if rc != 0:
        raise Fail(3, "cannot create the webcfg config dir")
    _write_remote_file(tn, MACHINE_CODE_PATH, code + "\n", 3)
    print("MACHINE CODE %s written to %s" % (code, MACHINE_CODE_PATH))


def build_batch_shim(batch):
    """163 批次的开机钩子命令（实证回填，第二十七棒）。

    实证依据：本机开机入口是 /data/bin/start_app.sh——原厂 Sinit 见
    /data/bin/data_app.sh 标记文件存在才执行它（第十七棒实况查清、
    第十八棒换 v9.7-clean 时实证生效）；产品口径双入口同写：
    /data/nxhome/nxhome-boot.sh（第 3 步刚落盘的 payload 本体）与
    /data/bin/start_app.sh 内容一致、md5 必须相等（项目规矩）。
    写法：标记缺了才补（内容为备份原件逐字）；本体先落 .hdnew 再
    原子 mv 换入，最后逐字比 md5。其他批次返回 None（fail-closed）。
    """
    if batch != "163":
        return None
    marker_cmd = (
        "test -f /data/bin/data_app.sh || "
        "printf '#!/bin/sh\\n# Sinit hook marker (M5 nxhome)\\n' "
        "> /data/bin/data_app.sh")
    return [
        "mkdir -p /data/bin",
        marker_cmd,
        "cp %s/nxhome-boot.sh /data/bin/start_app.sh.hdnew && "
        "chmod 755 /data/bin/start_app.sh.hdnew && "
        "mv /data/bin/start_app.sh.hdnew /data/bin/start_app.sh"
        % REMOTE_NXHOME,
        "test \"$(md5sum /data/bin/start_app.sh | cut -d' ' -f1)\" = "
        "\"$(md5sum %s/nxhome-boot.sh | cut -d' ' -f1)\"" % REMOTE_NXHOME,
    ]


def _write_remote_file(tn, path, content, step):
    """经 printf 写小文件（内容作 printf 格式串，换行转义为 \\n；
    内容不许含单引号/%——指针与 state.json 都不含），.hdnew 落盘后
    原子 mv 换入。"""
    assert "'" not in content and "%" not in content
    esc = content.replace("\n", "\\n")
    tmp = path + ".hdnew"
    rc, _ = tn.run("printf '%s' > %s" % (esc, tmp))
    if rc != 0:
        raise Fail(step, "cannot write %s" % tmp)
    rc, _ = tn.run("mv %s %s" % (tmp, path))
    if rc != 0:
        raise Fail(step, "cannot move %s into place" % path)


def step4_switch(tn, ctx, shim_commands, step4_confirmed):
    """切换：复述风险 -> 写槽位指针 + 更新状态 -> 开机钩子 -> 重启
    进新槽。这是全程最关键的一步。二次确认已在开跑前由
    collect_inputs 一次收齐，这里不再停顿发问；没收齐就走到这一
    步属于调用错误，照样拒切。钩子处置按状态分：已装态钩子已是
    产品版（md5 与 nxhome-boot.sh 一致）时不动钩子、只刷指针；
    其余状态按批次组装钩子命令（163 已回填，其余 fail-closed）。
    指针与 state.json 按 provision 口径成对写：首刷/清机为
    provisioned，已装重装为 pending 待开机健康确认（slot_shim 在
    窗内探活 confirm，失败自动 rollback 到旧槽）。"""
    print("STEP 4 WARNING: %s" % STRONG_WARNING)
    print("STEP 4 WARNING: 接下来写入开机切换，之后屏将进入 HomeDeck；"
          "刷机全程不要断电。")
    if not step4_confirmed:
        raise Fail(4, "second confirmation missing - it must be collected "
                      "before STEP 1 (see collect_inputs / --confirm-step4)")
    print("STEP 4 CONFIRMED: second confirmation was collected before "
          "start - proceeding without stopping")
    target = ctx["target_slot"]
    state = ctx["state"]
    version = ctx.get("payload_version", "")
    rc, _ = tn.run("mkdir -p %s/slots %s/update" % (REMOTE_NXHOME, REMOTE_NXHOME))
    if rc != 0:
        raise Fail(4, "cannot create slots/update dirs")
    _write_remote_file(tn, "%s/slots/current" % REMOTE_NXHOME,
                       target + "\n", 4)
    now = int(time.time())
    if state == "homedeck":
        old = ctx["feats"]["slots_current"]
        state_doc = ('{"state":"installed","current_slot":"%s",'
                     '"good_slot":"%s","pending_slot":"%s",'
                     '"version":"%s","prev_version":"%s",'
                     '"updated_at":%d,"detail":"flash reinstall: '
                     'pending health confirm"}'
                     % (target, old, target, version,
                        ctx["feats"]["slot_version"], now))
    else:
        state_doc = ('{"state":"provisioned","current_slot":"%s",'
                     '"good_slot":"%s","pending_slot":"",'
                     '"version":"%s","prev_version":"",'
                     '"updated_at":%d,"detail":"slot %s provisioned '
                     'by flash.py"}' % (target, target, version, now, target))
    _write_remote_file(tn, "%s/update/state.json" % REMOTE_NXHOME,
                       state_doc, 4)

    # -- boot hook
    hook_note = None
    if shim_commands:
        for cmd in shim_commands:
            rc, out = tn.run(cmd, timeout=60)
            if rc != 0:
                raise Fail(4, "shim command failed (rc=%d): %s" % (rc, cmd))
        hook_note = "shim applied (%d commands)" % len(shim_commands)
    else:
        hook_current = False
        if state == "homedeck":
            rc, _ = tn.run(
                "test \"$(md5sum /data/bin/start_app.sh | "
                "cut -d' ' -f1)\" = \"$(md5sum %s/nxhome-boot.sh | "
                "cut -d' ' -f1)\"" % REMOTE_NXHOME)
            hook_current = (rc == 0)
        if hook_current:
            hook_note = "boot hook already current, left untouched"
        else:
            cmds = build_batch_shim(ctx["batch"])
            if cmds is None:
                raise Fail(4, "boot shim not populated for batch %s "
                              "(pending sample-device measurement)"
                              % ctx["batch"])
            for cmd in cmds:
                rc, out = tn.run(cmd, timeout=60)
                if rc != 0:
                    raise Fail(4, "shim command failed (rc=%d): %s"
                                  % (rc, cmd))
            hook_note = "boot hook written for batch %s (%d commands)" \
                % (ctx["batch"], len(cmds))

    # -- restart into the new slot (the flow's only reboot, per design)
    print("STEP 4 rebooting device to switch into slot %s" % target)
    try:
        tn.send_line("reboot")
    except (TelnetError, OSError):
        pass    # connection dropping mid-reboot is the expected shape
    return "slot pointer set to %s, %s, reboot issued" % (target, hook_note)


def step5_verify(host, timeout_s, poll_s):
    """验收：等屏切到 HomeDeck 后探活后台。脚本自己不重启设备。

    判活口径：后台有任何 HTTP 应答就算在岗，包括 401/403——未登录
    时后台守卫本就该拒绝 /api/v2/meta，那是它在岗工作的证据。
    2026-12-04 真机首刷第 5 步把 401 当「没应答」干等到超时误报
    FAIL（后台其实好端端在岗），故改此口径。只有连接层失败
    （拒绝/超时/连不上，屏还在重启或旧系统没让出端口）才继续等。
    """
    url = "http://%s:%d%s" % (host, BACKEND_PORT, BACKEND_PROBE_PATH)
    deadline = time.time() + timeout_s
    last = "no answer yet"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return "backend answered at %s (http %d)" % (url, r.status)
        except urllib.error.HTTPError as e:
            # 4xx/5xx 也是应答：HTTP 服务活着，只是这条路不让匿名看。
            return "backend answered at %s (http %d)" % (url, e.code)
        except Exception as e:  # device still booting / old system up
            last = str(e)
        time.sleep(poll_s)
    raise Fail(5, "backend did not answer within %ds (%s); "
                  "tell the user to send this output to the author"
                  % (timeout_s, last))


# =====================================================================
# 主流程
# =====================================================================

def local_ip_towards(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 23))
        return s.getsockname()[0]
    finally:
        s.close()


class PreflightFail(Exception):
    """开跑前输入没收齐 -> STEP 0 停，设备一下都没碰过。"""


def collect_inputs(args):
    """开跑前一次收齐全部输入，返回 (attempts, step4_confirmed)。

    attempts 是有序的登录凭据尝试列表 [(user, password, label), ...]：
    出厂默认凭据（分发副本已注入时）排第一先试，用户提供的凭据作
    后备。收齐后五步全程不再停顿发问——执行者（用户的 AI 助手）的
    命令环境多半中途喂不了输入，半路停下就是卡死。

    要收的东西：① 用户亲口的「确认刷机」；② 第 4 步（写入开机切换）
    的二次确认（交互时须输入「确认切换」，措辞见下方提示）；③ 登录
    凭据——默认凭据已注入时不强制用户提供（脚本先试默认的）；未注入
    时回到原流程：参数/环境变量/交互问齐，缺了 -> PreflightFail。
    口令只在内存里，不落文件、不进输出。

    零参数运行就是标准用法：缺哪项就当场问哪项（不预设 stdin 是
    终端——执行者可能是能转达问答的 AI 助手）。输入流提前结束
    （EOF）视为没答 -> PreflightFail，绝不臆测。
    """
    def _ask(prompt):
        try:
            return input(prompt)
        except (EOFError, OSError):
            return None

    def _ask_secret(prompt):
        try:
            return getpass.getpass(prompt)
        except (EOFError, OSError):
            return None

    confirm = args.confirm
    if confirm is None:
        confirm = _ask("确认要刷？请输入「确认刷机」：")
        if confirm is not None:
            confirm = confirm.strip()
    if confirm != "确认刷机":
        raise PreflightFail("user confirmation 「确认刷机」 not given - "
                            "nothing was touched")

    step4_ok = bool(args.confirm_step4)
    if not step4_ok:
        print("还有一步要现在问清：第 4 步是全程最关键的一步——走到那一步"
              "会写入开机切换，屏从此进入 HomeDeck，刷机中途不能停、"
              "断电可能变砖且**没有救砖**（装好之后想回原厂随时可以卸载）。"
              "这一步的确认现在一次收齐，中途不再停。")
        ans = _ask("确认走到第 4 步时直接切换？请输入「确认切换」：")
        step4_ok = (ans is not None and ans.strip() == "确认切换")
    if not step4_ok:
        raise PreflightFail("step-4 second confirmation not given - "
                            "collect it before starting "
                            "(--confirm-step4 / interactive 「确认切换」)")

    attempts = []
    if DEFAULT_TELNET_USER and DEFAULT_TELNET_PASSWORD:
        attempts.append((DEFAULT_TELNET_USER, DEFAULT_TELNET_PASSWORD,
                         "factory-default"))

    user = args.user
    pwval = args.password or os.environ.get("HOMEDECK_FLASH_PASSWORD")
    if user and pwval is None:
        pwval = _ask_secret("原厂 telnet 口令（不会显示、不会记录）：")
    if user and pwval:
        if (user, pwval) not in [(u, p) for u, p, _ in attempts]:
            attempts.append((user, pwval, "provided"))
    if not attempts:
        # 无默认凭据可用、参数也没给全：交互问齐（原流程）。
        if not user:
            user = _ask("原厂 telnet 用户名：")
            if user is not None:
                user = user.strip()
        if user and pwval is None:
            pwval = _ask_secret("原厂 telnet 口令（不会显示、不会记录）：")
        if user and pwval:
            attempts.append((user, pwval, "provided"))
    if not attempts:
        raise PreflightFail("no telnet credentials available "
                            "(--user/--password / HOMEDECK_FLASH_PASSWORD; "
                            "this copy carries no factory defaults)")
    return attempts, step4_ok


# =====================================================================
# 自动找屏（未给 --host 时）：在局域网内按特征找这款屏
# =====================================================================

def _private_ipv4(ip):
    try:
        a = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return a.is_private and not a.is_loopback


def _local_scan_networks():
    """本机私有 IPv4 地址所在的 /24 网段列表（自动找屏的扫描范围）。"""
    addrs = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            addrs.add(info[4][0])
    except (socket.gaierror, UnicodeError):
        pass
    try:
        import array
        import fcntl
        import struct
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        buf = array.array("B", b"\0" * 4096)
        out = fcntl.ioctl(s.fileno(), 0x8912,  # SIOCGIFCONF
                          struct.pack("iL", len(buf), buf.buffer_info()[0]))
        n = struct.unpack("iL", out)[0]
        for i in range(0, n, 40):  # linux struct ifreq = 40 bytes
            addrs.add(socket.inet_ntoa(buf[i + 20:i + 24]))
        s.close()
    except Exception:
        pass  # 非 Linux / 取不到就算了，getaddrinfo 的结果兜底
    nets = []
    for ip in sorted(addrs):
        if _private_ipv4(ip):
            net = "%s.0/24" % ip.rsplit(".", 1)[0]
            if net not in nets:
                nets.append(net)
    return nets


def _port_open(ip, port, timeout=0.35):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_candidate(ip, port, signature, attempts, want_model,
                     want_ioctrl=None):
    """对一个 telnet 开放的主机做轻量复核：问候语命中特征（设了特征
    时）+ 用现有凭据尝试登录 + 指纹复核（want_ioctrl 给定时 ioctrl
    md5 须命中已支持批次——这是身份成立的硬判据；want_model 为
    test-override 口径的 model 子串复核）。命中返回 model 字符串
    （可能为空），否则返回 None。全程只读，不写设备任何东西。"""
    try:
        tn = Telnet(ip, port, timeout=4)
    except (OSError, TelnetError):
        return None
    try:
        if signature:
            sig = signature.encode("utf-8", "replace")
            # 真机先协商、回应后才发横幅且可达秒级延迟：按总截止
            # 时间等（wait_for），不许把块间空档当失败。
            if not tn.wait_for(sig, 6):
                return None
        model = ""
        logged = False
        for user, pwval, _label in attempts:
            try:
                tn.login(user, pwval)
                logged = True
                break
            except TelnetError:
                try:
                    tn.sock.close()
                except Exception:
                    pass
                try:
                    tn = Telnet(ip, port, timeout=4)
                except (OSError, TelnetError):
                    return None
        if not logged:
            return None
        probe = dict(FINGERPRINT_PROBES).get("model")
        if probe:
            try:
                rc, out = tn.run(probe, timeout=DISCOVERY_PROBE_TIMEOUT)
                if rc == 0:
                    model = out.strip()
                    # 第三十六棒：run() 输出在个别路径仍带 `# ` 提
                    # 示符前缀（真机预检的发现成功行曾显示「# nx5」），
                    # 返回前剥掉——want_model 比对与 DISCOVERY OK 的
                    # 用户可见输出都干净。
                    if model.startswith("# "):
                        model = model[2:].strip()
            except TelnetError:
                pass
        if want_model and (not model or want_model not in model):
            return None
        if want_ioctrl:
            probe = dict(FINGERPRINT_PROBES).get("ioctrl")
            got_md5 = ""
            if probe:
                try:
                    rc, out = tn.run(probe,
                                     timeout=DISCOVERY_PROBE_TIMEOUT)
                    if rc == 0:
                        got_md5 = _md5_of(out)
                except TelnetError:
                    pass
            if got_md5 not in want_ioctrl:
                return None
        return model
    finally:
        try:
            tn.sock.close()
        except Exception:
            pass


def discover_device(port, signature, attempts, want_model, networks,
                    want_ioctrl=None):
    """扫描给定网段找这款屏。返回命中列表 [(ip, model), ...]。"""
    hosts = []
    for cidr in networks:
        try:
            net = ipaddress.IPv4Network(cidr, strict=False)
        except ValueError:
            continue
        hosts.extend(str(h) for h in net.hosts())
    hosts = sorted(set(hosts))
    print("DISCOVERY scanning %d hosts (port %d) in %s"
          % (len(hosts), port, ", ".join(networks)))
    with ThreadPoolExecutor(max_workers=48) as ex:
        flags = list(ex.map(lambda h: _port_open(h, port), hosts))
    found = []
    for ip, ok in zip(hosts, flags):
        if not ok:
            continue
        model = _probe_candidate(ip, port, signature, attempts,
                                 want_model, want_ioctrl)
        if model is not None:
            found.append((ip, model))
    return found


def main(argv=None):
    global BACKEND_PORT
    ap = argparse.ArgumentParser(
        description="HomeDeck flash script (see 给AI的提示词.md)")
    ap.add_argument("--host", default=None,
                    help="device LAN IP; omit to auto-discover on the LAN")
    ap.add_argument("--port", type=int, default=23, help="telnet port")
    ap.add_argument("--user", default=os.environ.get("HOMEDECK_FLASH_USER"),
                    help="factory telnet user (TODO(sample): confirm on sample)")
    ap.add_argument("--password", default=None,
                    help="factory telnet password; prefer env "
                         "HOMEDECK_FLASH_PASSWORD or the interactive prompt")
    ap.add_argument("--payload", default=None,
                    help="payload directory (slot/ + config/); default: "
                         "payload/ next to the script, else the "
                         "split payload parts (local or downloaded)")
    ap.add_argument("--confirm", default=None,
                    help="must be exactly 确认刷机 (the user's own words)")
    ap.add_argument("--confirm-step4", action="store_true",
                    help="the step-4 second confirmation was also given")
    ap.add_argument("--expect-json", default=None,
                    help="TEST ONLY: JSON object overriding the batch "
                         "fingerprint table (legacy substring matching)")
    ap.add_argument("--boot-md5-json", default=None,
                    help="TEST ONLY: JSON object overriding the "
                         "boot-entry md5 constants used by state "
                         "classification (keys: v97_clean, v96)")
    ap.add_argument("--discover-net", default=None,
                    help="TEST ONLY: CIDR to scan when auto-discovering "
                         "(default: /24 of each local private IPv4)")
    ap.add_argument("--discovery-signature", default=None,
                    help="TEST ONLY: override DISCOVERY_SIGNATURE")
    ap.add_argument("--shim-commands", default=None,
                    help="TEST ONLY: file with step-4 shim commands, one per line")
    ap.add_argument("--step5-timeout", type=int, default=STEP5_TIMEOUT_S)
    ap.add_argument("--backend-port", type=int, default=BACKEND_PORT,
                    help="override backend port (tests)")
    args = ap.parse_args(argv)

    args.payload_explicit = args.payload is not None
    if args.payload is None:
        args.payload = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "payload")

    BACKEND_PORT = args.backend_port

    print("HomeDeck flash.py %s -> %s"
          % (SCRIPT_VERSION, args.host or "auto-discover"))
    print("强提示：%s" % STRONG_WARNING)

    # ---- 启动门：全部输入在碰设备之前一次收齐 ----
    try:
        attempts, step4_ok = collect_inputs(args)
    except PreflightFail as e:
        print("STEP 0 FAIL %s" % e)
        return 2
    print("PREFLIGHT OK 全部输入已在开跑前收齐（确认刷机 / "
          "第 4 步二次确认；telnet 凭据由脚本内置处理，无需用户"
          "输入）；接下来五步全程不再停顿")

    override = None
    if args.expect_json:
        try:
            override = json.loads(args.expect_json)
        except ValueError:
            print("STEP 0 FAIL bad --expect-json")
            return 2
    boot_md5_map = {"v97_clean": BOOT_MD5_V97_CLEAN, "v96": BOOT_MD5_V96}
    if args.boot_md5_json:
        try:
            boot_md5_map.update(json.loads(args.boot_md5_json))
        except ValueError:
            print("STEP 0 FAIL bad --boot-md5-json")
            return 2
    shim_commands = list(SHIM_COMMANDS)
    if args.shim_commands:
        with open(args.shim_commands, encoding="utf-8") as f:
            shim_commands = [ln.strip() for ln in f if ln.strip()]

    try:
        payload_dir = resolve_payload(args)
    except PreflightFail as e:
        print("STEP 0 FAIL %s" % e)
        return 2
    files = payload_files(payload_dir)
    if not files:
        print("STEP 0 FAIL payload is empty: %s" % payload_dir)
        return 2
    payload_bytes = sum(os.path.getsize(lp) for _r, lp, _k in files)
    payload_version = ""
    for rel, lp, kind in files:
        if kind == "slot" and os.path.basename(lp) == "VERSION":
            with open(lp, encoding="utf-8", errors="replace") as f:
                payload_version = f.read().strip()

    # ---- 自动找屏（未给 --host 时） ----
    if not args.host:
        signature = args.discovery_signature
        if signature is None:
            signature = DISCOVERY_SIGNATURE
        want_model = override.get("model") if isinstance(override, dict) \
            else None
        want_ioctrl = None
        if override is None:
            want_ioctrl = {t["ioctrl"] for t in SUPPORTED_BATCHES.values()
                           if t.get("ioctrl")} or None
        if not signature and not want_model and not want_ioctrl:
            print("STEP 0 FAIL auto-discovery not populated yet "
                  "(discovery signature / fingerprint table pending "
                  "sample-device measurement) - "
                  "pass --host to flash a known address")
            return 2
        networks = [args.discover_net] if args.discover_net \
            else _local_scan_networks()
        if not networks:
            print("STEP 0 FAIL auto-discovery found no local private "
                  "network to scan - pass --host")
            return 2
        found = discover_device(args.port, signature, attempts,
                                want_model, networks, want_ioctrl)
        if not found:
            print("DISCOVERY NONE no HomeDeck-supported screen answered "
                  "on %s (port %d)" % (", ".join(networks), args.port))
            print("STEP 0 FAIL auto-discovery found no device - check "
                  "the screen is on, on the same LAN, then rerun or "
                  "pass --host - 请把这一行原样报告给用户")
            return 2
        if len(found) > 1:
            print("DISCOVERY FOUND %d devices: %s"
                  % (len(found), ", ".join(ip for ip, _m in found)))
            print("STEP 0 FAIL more than one candidate screen - ask "
                  "the user which one, then rerun with --host <IP>")
            return 2
        args.host = found[0][0]
        print("DISCOVERY OK %s (%s)" % (args.host, found[0][1] or "matched"))

    # ---- 连接 + 登录：按 attempts 顺序逐个试（默认凭据在前） ----
    tn = None
    last_err = None
    for user, pwval, label in attempts:
        try:
            cand = Telnet(args.host, args.port)
        except (OSError, TelnetError) as e:
            print("STEP 1 FAIL cannot connect to %s:%d (%s)"
                  % (args.host, args.port, e))
            return 1
        try:
            cand.login(user, pwval)
            tn = cand
            print("login ok (%s credentials)" % label)
            break
        except TelnetError as e:
            last_err = e
            try:
                cand.sock.close()
            except Exception:
                pass
    if tn is None:
        if attempts and attempts[0][2] == "factory-default" and len(attempts) == 1:
            print("STEP 1 FAIL factory default credentials rejected "
                  "(%s) - collect the real credentials from the user "
                  "(--user/--password or HOMEDECK_FLASH_PASSWORD) and rerun; "
                  "the rerun collects everything up front again"
                  % last_err)
        else:
            print("STEP 1 FAIL telnet login failed for all credential "
                  "attempts (%s)" % last_err)
        return 1

    pc_ip = [local_ip_towards(args.host)]
    ctx = {"payload_version": payload_version}
    steps = [
        (1, lambda: step1_identify(tn, override, boot_md5_map)),
        (2, lambda: step2_environment(tn, payload_bytes, ctx)),
        (3, lambda: step3_push(tn, payload_dir, files, pc_ip, ctx)),
        (4, lambda: step4_switch(tn, ctx, shim_commands, step4_ok)),
        (5, lambda: step5_verify(args.host, args.step5_timeout, STEP5_POLL_S)),
    ]
    for n, fn in steps:
        print("STEP %d START %s" % (n, STEP_NAMES[n]))
        try:
            detail = fn()
        except HwMismatch as e:
            print("HW MISMATCH %s" % e)
            print("STEP 1 FAIL hardware not supported - stop")
            return 3
        except Fail as e:
            print("STEP %d FAIL %s" % (e.step, e.reason))
            return 1
        except TelnetError as e:
            print("STEP %d FAIL telnet error: %s" % (n, e))
            return 1
        if n == 1:
            detail, ctx1 = detail
            ctx.update(ctx1)
        print("STEP %d OK %s" % (n, detail))
    print("FLASH DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
