# iReader Smart X（第一代 / MT8167）Root 实录

> **状态：2026-12-20 真机实测成功。**
> 设备：掌阅 iReader Smart X 第一代（MT8167 四核、2 GB RAM + 128 GB、iReader UI 4.0、Android 7 / build `V700_13`）。
> 结果：`adb shell id` → `uid=0(root) gid=0(root) ... context=u:r:su:s0`，`getenforce` → `Permissive`。
> 唯一写入过的分区：`boot`。原始 `boot.img` 有备份，可刷回。

本仓库记录完整方法、可直接使用的工具、mtkclient 补丁，以及**我们踩过的所有坑**。如果你只是想“给它装个 App/开 ADB”，请先看 [失败路径与避坑](#8-失败路径与避坑重点)；如果你要复现 root，从 [复现步骤](#5-复现步骤) 开始。

---

## 1. 已验证结果

```
$ adb devices -l
<serial-redacted>  device  usb:35651584X product:S102 model:Smart_X device:S102

$ adb shell id
uid=0(root) gid=0(root) groups=0(root),1004(input),1007(log),1011(adb),1015(sdcard_rw),
1028(sdcard_r),3001(net_bt_admin),3002(net_bt),3003(inet),3006(net_bw_stats),3009(readproc)
context=u:r:su:s0

$ adb shell getenforce
Permissive

$ adb shell getprop ro.secure / ro.debuggable / ro.adb.secure
0 / 1 / 0

$ adb shell getprop sys.usb.config / sys.usb.state
mtp / mtp

$ adb shell getprop ro.build.version.release   → 7
$ adb shell getprop ro.build.display.id        → V700_13
$ adb shell getprop ro.boot.verifiedbootstate  → green
$ adb shell getprop ro.boot.flash.locked       → 1
$ uname -a → Linux localhost 4.4.22 #1 SMP PREEMPT Mon Dec 22 21:23:00 CST 2025 aarch64
```

USB 枚举：`0e8d:2000`（MT65xx Preloader）→ 约 18 秒后 `0e8d:201d`（MTP+ADB，产品名 `Smart X`）→ **保持稳定，无重复枚举**。
完整取证见 [`docs/evidence.md`](docs/evidence.md)。

### 证据图

![iReader Smart X root shell](docs/images/root-shell.png)

*图 1：真机 `adb shell id` / `getenforce` / `getprop` 输出（按真实终端输出渲染为图；设备序列号已隐藏）。*

![USB enumeration](docs/images/usb-enumeration.png)

*图 2：macOS 内核 USB 日志摘录：`0e8d:2000`（MT65xx Preloader）→ `0e8d:201d`（Smart X，MTP+ADB）；13:21:25 之后到 13:37 没有新的 `0e8d` 事件，未再重枚举。*

![Smart X 平板电脑状态](docs/images/device-about.png)

*图 3：`adb exec-out screencap -p` 从设备直接抓取的“平板电脑状态”页：型号 Smart X、Android 7、内核 4.4.22、版本号 V700_13、安全补丁级别 2017 年 11 月。*

---

## 2. 适用设备与前提

- 设备：iReader Smart X 第一代（MT8167，2 GB + 128 GB，Android 7，iReader UI 4.0）。
  其他变种/固件**未验证**，不要假定通用。
- 主机：macOS（作者用 macOS + Homebrew Python 3.10 + `adb`）；Linux 理论上等价。
- 数据线接 **USB-A 口**（作者的环境里 USB-C/扩展口并不稳定）。
- **电量要够**：电池耗尽时插 Mac 根本不会枚举；先接充电头充 30–60 分钟。电量低时会出现「Preloader 闪一下 → 掉线」的现象，那不是变砖。
- 不需要解锁 bootloader、不需要 fastboot、不需要任何 CVE、不需要拆机（除非你愿意拆后盖断电池来快速断电，那会快很多）。

设备侧关键事实（读自设备）：

| 项 | 值 |
|---|---|
| Preloader | `0e8d:2000`，仅出现约 2.6 秒 |
| 正常 MTP | `0e8d:2008`（仅 MTP） |
| MTP+ADB | `0e8d:201d`（打过本补丁后） |
| Preloader target config | SBC / SLA / DAA / SWJTAG = False，Root cert required = False，mem read/write auth = False，`Device is unprotected` |
| EMMC | `hDEaP3`，USER 0x1d1f000000（128 GB 机型实际可用容量） |
| RAM | 2 GB；Android 7；内核 4.4.22 aarch64 |

---

## 3. 原理（为什么这台机器可以“只改 ramdisk”）

1. **安全启动没有强制启用**：Preloader 报告 `SBC/SLA/DAA/...=False`，`fstab.mt8167` 的 `/system` 行没有任何 `verify=`（无 dm-verity），boot header 是 v0 无 AVB。虽然设备属性里 `ro.boot.flash.locked=1`、`ro.boot.verifiedbootstate=green`，实测**修改过的 boot 仍被接受并启动**（唯一变数：你如果遇到 bootloader 拒绝启动，请刷回原 boot）。
2. **原厂 boot 本身就是调试构型**：`boot.img` 的 ramdisk 中 `default.prop` 自带了 `ro.secure=0`、`ro.debuggable=1`、`persist.sys.usb.config=mtp,adb`；`init.usb.rc` 里的 `adbd` 服务没有 `user`/`group`，默认就是 root，`class core` + `disabled`，由 USB 配置触发 `start adbd`。
3. **iReader 把 USB 限制成了仅 MTP**：正常开机只枚举 `0e8d:2008`（idProduct 2008，`functions mtp`），所以没有 ADB 接口。原厂 `init.mt8167.usb.rc` 里其实已有 `on property:sys.usb.config=mtp,adb` 块（`idProduct 201D`、`functions mtp,adb`、`start adbd`），只是没被触发。
4. **因此只需做两件事**：
   - 用 mtkclient 的 MTK Preloader/DA 通道读出 `boot.img`；
   - 把 `init.mt8167.usb.rc` 的 `mtp` 触发块直接配置成 `mtp,adb`（同时保留 `sys.usb.config=mtp` 属性不变，避免 USB 服务反复重置），并把本机 `adbkey.pub` 放进 ramdisk 的 `/adb_keys`；
   - 重打包写回 `boot`，重启。系统起来后 USB 直接是 `0e8d:201d`（MTP+ADB），adbd 以 root 启动，`ro.secure=0`，无需 root exploit。

> 注意：**不能**把 `sys.usb.config` 本身从 `mtp` 改成 `mtp,adb`（v1 的做法）。那会与 iReader 的 USB 服务冲突，引发每秒重枚举并最终 USB 掉线——详见第 8 节。

---

## 4. 仓库内容

```
.
├── README.md
├── LICENSE                              MIT（仅覆盖本仓库代码/文档）
├── tools/
│   ├── boot_mtk_tool.py                 MTK Android boot img 解包/重打包（纯标准库）
│   └── ireader_smartx_root_patch.py     从原厂 ramdisk.gz 生成 root 版 cpio
├── patches/
│   └── mtkclient-xflash_lib.patch       mtkclient 的三处读取修复（基于 f591dcf）
└── docs/
    ├── evidence.md                      真机 ADB/USB 证据（去敏）
    ├── failed-attempts.md               失败路径/避坑详单
    ├── boot-format.md                   boot.img 字节布局与校验分析
    └── images/
        ├── root-shell.png               真机 root 验证终端输出（序列号已隐藏）
        ├── usb-enumeration.png          内核 USB 枚举日志摘录
        └── device-about.png             设备“平板电脑状态”页真实截图
```

不包含：原始厂商 `boot.img`（避免再分发厂商固件）、带作者个人公钥的 `boot_patched.img`、任何个人路径/序列号。

---

## 5. 复现步骤

> 全程先把原厂 `boot.img` 备份到手；除了 `boot` 不要写其它分区。
> 所有命令中的 `<...>` 自行替换。以下步骤按作者成功路径整理；每个“经验值”都来自实测。

### 5.1 准备打过补丁的 mtkclient

```bash
git clone https://github.com/bkerler/mtkclient
cd mtkclient
git checkout f591dcffa90684ea6e6973c373dd06a8a0a5c640   # 作者实测基线（2026-11-25）
git apply /path/to/patches/mtkclient-xflash_lib.patch
python3 -m pip install -r requirements.txt
python3 setup.py build   # 或按上游 README 安装
```

> 该补丁只动 `mtkclient/Library/DA/xflash/xflash_lib.py`，修的是 MT8167 这台 DA 的三个协议问题（见第 6 节）。**不要用 1.63 老版本**（见第 8 节）。

### 5.2 让设备进入 Preloader 并备份 GPT / boot

1. 设备**彻底关机**（不是重启）。电量要够。
2. 接上 Mac 的 USB-A 口，**不按任何键**。
3. 在插线之前就运行（mtkclient 会阻塞等待约 2.6 秒的 Preloader 窗口）：

```bash
python3 mtk.py multi "printgpt;r boot boot_original.img;reset"
```

成功标志：日志出现完整分区表 + `Dumped sector ... as boot_original.img`（16,777,216 字节）。
结束后工具会发 reset 并自己断开；**立即拔掉 USB 线**（否则设备可能停在绿灯常亮，需要等电池耗尽/断电池才能再次进 Preloader）。

原始 boot.img 的 SHA-256（作者的机器，供核对）：
`184af69b6cba17f074d3316c0ccb020f51f92d36ce62310434f232a46ef42ce6`

> 如果第一次抓不到 Preloader：确认设备真的关机、电量足够、插的是之前验证过的 USB-A 口；监听必须在插线**之前**运行。不要用 `--debugmode`（逐包打印太慢，会错过窗口）。
> 如果设备是绿灯常亮：它没进 Preloader，必须等它断电（等电池耗尽，或拆后盖断电池）。

### 5.3 解包、打补丁、重打包

```bash
ORIG=boot_original.img
TOOLS=/path/to/repo/tools

# 1) 解包：得到 unpacked/ramdisk.gz（原厂 ROOTFS 的 gzip 负载）等
python3 $TOOLS/boot_mtk_tool.py unpack --image $ORIG --out-dir unpacked

# 2) 生成 root 版 ramdisk cpio（把你的主机 ADB 公钥带进去，强烈建议）
python3 $TOOLS/ireader_smartx_root_patch.py \
    --ramdisk-gz unpacked/ramdisk.gz \
    --adb-key ~/.android/adbkey.pub \
    -o ramdisk_patched.cpio

# 3) 重打包（默认保留原 Android header 的 id 字段；工具会自检）
python3 $TOOLS/boot_mtk_tool.py repack \
    --base $ORIG --ramdisk-cpio ramdisk_patched.cpio \
    --out boot_patched.img --gzip-level 6 --force

# 4) 确认结构（可选）
python3 $TOOLS/boot_mtk_tool.py inspect --image boot_patched.img
```

作者用同样脚本 + 自己的公钥生成的镜像 SHA-256（仅作对照；**换公钥/换原镜像后哈希必然不同**）：
`5f84c6ba90ac8c03e41abef048fd9632d9f7b0f98743386524fee7f86c8db7e4`

### 5.4 写回 `boot` 并重启

```bash
python3 mtk.py multi "w boot boot_patched.img;reset"
```

- 看到 `Wrote ... to sector 213504 with sector count 32768.` 即写完（sector 213504 = `0x6840000/512`，本机型 boot 分区起始）。
- 随后设备会断开/发 reset；**一断开就立即拔 USB 线**，等 5 秒以上再插回 Mac USB-A（或短按电源键）让它启动。
- 如果拔晚了、设备绿灯常亮：写回本身已成功，等它电池耗尽（或断电池）之后，下一次上电就会用新 boot。
- **第一次开机约需 20–60 秒**（我们实测 Preloader 出现后约 18 秒开始枚举 USB）。

> 我们实测时 `reset` 阶段出现过 `[Errno 60] Operation timed out`（shutdown 没真正发出），所以“写完不马上拔线”很容易绿灯卡死；这不是写入失败。见第 8 节。

### 5.5 验证 root

```bash
adb devices -l
# <serial>  device  ... product:S102 model:Smart_X
adb shell id
# uid=0(root) ... context=u:r:su:s0
adb shell getenforce
# Permissive
```

若 `adb devices` 显示 `unauthorized`：确认 `~/.android/adbkey.pub` 就是你打包时传入的那份，并且 ramdisk 里 `/adb_keys` 存在（可用 `boot_mtk_tool.py unpack` 重新解出验证）。解锁屏幕/点“允许 USB 调试”也可作为备用。

### 5.6 回滚（刷回原厂 boot）

进入 Preloader 后：

```bash
python3 mtk.py multi "w boot boot_original.img;reset"
```

---

## 6. 我们对 mtkclient 做的三个修复（`patches/mtkclient-xflash_lib.patch`）

这台 MT8167 的 DA（`MTK_DA_V5.bin`）与上游 mtkclient 的默认假设有出入；没有这三处，**读取 `boot.img` 一定会卡住**：

1. **`ack()`：0x8167 的 ACK 必须一笔 16 字节写完**
   上游只对 `0x6781` 用单笔 `pack("<IIII", ...)`；其他 dacode（包括本机 `0x8167`）分两笔写（12 字节头，再 4 字节数据）。实测 debug 日志里第二笔 4 字节 `usbwrite` 直接 `[Errno 60] Operation timed out`，设备永远在等剩下 4 字节，之后所有命令无响应。
   修复：把 `0x8167` 加入单笔 16 字节分支。
   （这是最容易被误判为“设备挂了/设备不回包”的坑。）

2. **`readflash()`：缓存第一次成功拿到的 `read_packet_length`**
   第一次 `GET_PACKET_LENGTH(0x40007)` 成功；第二次读取（0x380000 的 GPT）再问同一命令时设备回空（`OK (0x0)` 但无数据）→ `read incomplete: 0/512`。
   修复：首次成功后缓存，同一会话后续跳过重复问询。

3. **`readflash()`：收满字节数后宽松等待收尾状态包**
   上游要求最后一定有一个 12 字节 status，否则 `unpack requires a buffer of 12 bytes`。本机 DA 在发完最后一块数据后不发这个收尾包。
   修复：若 `bytesread == length`，只短等 2 个超时；没有收尾包就带着完整数据继续；只有没收满才报错 `read incomplete`。

这三条只影响**读取**路径；`writeflash` 本身工作正常（我们成功写入了两次）。

---

## 7. boot 补丁 v2 详细内容

`tools/ireader_smartx_root_patch.py` 只改 ramdisk 里的两个文本文件，并新增一个 `/adb_keys` 文件：

### 7.1 `default.prop`

```diff
-ro.adb.secure=1
+ro.adb.secure=0
```
（原文件里 `ro.secure=0`、`ro.debuggable=1` 保持不变。）

### 7.2 `init.mt8167.usb.rc` 的 `#6.mtp` 块（唯一改动的功能块）

```diff
 #6.mtp
 on property:sys.usb.config=mtp
     write /sys/class/android_usb/android0/enable 0
     write /sys/class/android_usb/android0/idVendor ${sys.usb.vid}
-    write /sys/class/android_usb/android0/idProduct 2008
-    write /sys/class/android_usb/android0/functions ${sys.usb.config}
+    write /sys/class/android_usb/android0/idProduct 201D
+    write /sys/class/android_usb/android0/functions mtp,adb
     write /sys/class/android_usb/android0/enable 1
+    start adbd
+    setenforce 0
     setprop sys.usb.state ${sys.usb.config}
```

关键点：**`sys.usb.config` 属性仍然是 `mtp`，`sys.usb.state` 也仍是 `mtp`**，但硬件上配的是 `mtp,adb` + `idProduct 201D`。这样 iReader 的 USB 服务不会认为被改而反复重置（v2 实测稳定）。
`setenforce 0` 让 SELinux 变 Permissive，确保 root shell 不受策略限制；`adbd` 服务本身就是 root。

### 7.3 新增 `/adb_keys`

把主机的 `~/.android/adbkey.pub` 作为 ramdisk 根目录下的 `adb_keys` 条目（mode 0644，uid/gid 0）。`init.rc` 第 20–21 行本来就有 `restorecon /adb_keys`，`file_contexts.bin` 里有 `/adb_keys → u:object_r:adb_keys_file:s0`；`sbin/adbd` 二进制里也同时含 `/adb_keys` 与 `/data/misc/adb/adb_keys` 字符串。这样即使系统仍要求 ADB 授权，本机也能直接通过。

### 7.4 不改什么

- **KERNEL、cert1、cert2 原样保留**；只有 ROOTFS 的 MTK size 和 Android header 的 `ramdisk_size` 随新 gzip 尺寸更新。
- `id` 字段（boot header 0x240，20 字节 SHA-1 形态）**算法未知，原样保留**（见 `docs/boot-format.md`）。实测 bootloader 没有因此拒绝启动。
- 不触碰 system/recovery/lk/seccfg/tee 等任何其它分区。

---

## 8. 失败路径与避坑（重点）

这些是我们真实花掉大量时间（以及很多次“等电池耗尽”）的弯路。完整版见 [`docs/failed-attempts.md`](docs/failed-attempts.md)。

1. **别走 MTP / 装 APK / 改 shortcut.db / EPUB 注入的捷径。** 这台机器的 iReader UI 拦第三方安装、不暴露 ADB；MTP 只能读写用户文件。我们试过 ADB Enabler APK、测试 EPUB、shortcut.db 等，全部无效并已清理。直接走底层读 boot 才是最短路径。
2. **没有按键组合。** Smart X 没有音量键；BROM/Preloader 的“按住某某键”组合在这台机器上不存在。唯一可靠进入 Preloader 的方式：设备彻底关机、**直接插 USB-A 到 Mac（不按键）**。
3. **Preloader 窗口只有约 2.6 秒。** 监听必须在插线**之前**就开着；错过就得再来一轮断电。
4. **绝对不要用 `--debugmode`。** 每个 USB 包都打印，窗口直接耗光。
5. **不要用 mtkclient 1.63 等旧版本。** 我们从 Alpine 包拆的 1.63（即使换主版的 DA 文件）依然 `custom_set_storage 0xff`、`GET_PACKET_LENGTH Unsupported (0xc0010003)`；旧版的 XFlash 扩展流程和这台 DA 对不上。用主版 + 本文补丁。
6. **绝对不要杀正在持有 DA 的 mtkclient 进程。** 杀了之后 DA 会变成空壳：`GET_RAM_INFO`/`GET_CHIP_ID` 全空响应，只能重新断电。让它超时退出。
7. **`reset` 不是普通重启。** mtkclient 的 `reset` 是 DA 的 `SHUTDOWN`；日志常常在 12 秒超时后才打印 `Reset command was sent. Disconnect usb cable to power off.`，而设备早已经断开。所以**别按日志那句才拔线**：看到 `Wrote ...` / USB 掉线就拔。拔晚了/一直插着会绿灯常亮；这不是变砖，等电池耗尽或断电池后再上电即可。
8. **`Reset command was sent` 那句日志比实际断开晚约 12 秒。** 如果你写提醒脚本，应按 `Wrote ... to sector` 或 USB 设备消失触发，而不是按这句话。
9. **电量不足的表现**：插 Mac 后只闪 2.6 秒 Preloader 就掉线（或红灯+充电图标，不枚举）。**这不是补丁失败**，先充电头充 30–60 分钟；每次彻底没电后都要重新充。
10. **v1 失败补丁（不要用）**：我们第一版是在 `on property:sys.usb.config=mtp` 块末尾加 `setprop sys.usb.config mtp,adb`，试图导流到原厂 `mtp,adb` 块。结果：**系统开机后 USB 大约每 1.2 秒重枚举一次（共 4 次）后彻底掉线**，ADB 只短暂出现 `unauthorized`，重插也无反应。原因：改了 `sys.usb.config` 属性，iReader 的 USB 服务发现不一致后反复写回 `mtp`。v2 改成“属性保持 `mtp`、只改硬件配置”后稳定。**不要用导流/篡改 `sys.usb.config` 的方案。**
11. **`ro.adb.secure=0` 单独不一定够。** v1 里它没有阻止 `unauthorized`（可能因枚举循环未完成认证）；v2 同时放了 `/adb_keys` 才变成 `device`。如果你只改 prop 不加公钥，可能仍要在屏幕上点授权。
12. **别信 CSDN/文库里的“通用解锁/刷机教程”。** 搜出来的大多是模板/AI 拼接，给的 `fastboot oem unlock`、解锁 Bootloader 之类对这台机器没有依据，照做只是浪费时间，甚至误导你乱刷分区。iReader-Crack 只适用于 0045 以前的老机型/老系统，不适用于 Smart X。
13. **`cert1`/`cert2` 保留不等于签名有效。** 我们没有私钥、不能重签；这台机器 SBC 关闭所以不验。别的设备/固件如果强制安全启动，修改过的 boot 可能被拒——那就必须回刷原厂 boot。
14. **boot header 的 `id` 算法未知。** 我们保留了原值，实测能启动。不要相信任何“把 id 清零/重算成 SHA1”的臆测做法。

---

## 9. 其它说明 / FAQ

- **重启后 root 还在吗？** 在。root 来源于 boot 分区里的 ramdisk 补丁，每次启动都生效。刷官方 OTA/Recovery 刷机可能覆盖 `boot`，届时需要重做或保持不升级。
- **会影响指纹/手写/原厂功能吗？** 只改了“`sys.usb.config=mtp` 时的 USB 硬件配置”和 `default.prop` 一个开关，另加了 `/adb_keys`；MTP 仍可用，显示/手写/E-ink 服务未改。实测进入原系统正常。SELinux 变 Permissive，安全性降低，自己权衡。
- **`ro.boot.flash.locked=1` 还能刷？** 是。本机上 `ro.boot.verifiedbootstate=green`、`ro.boot.flash.locked=1` 仍然存在，但 bootloader 并没有拒绝修改后的 boot（Preloader SBC=False 是关键）。不同批次/固件可能不同，风险自担。
- **为什么以前没公开方案？** 截至 2026-12-20 我们检索 GitHub/网页，没有找到针对 Smart X 初代（MT8167 / Android 7）的公开 root 或 boot 补丁；能找到的只有面向老机型/旧固件的 `iReader-Crack`（≤0045）和给别的型号装应用的 `iReaderAppServer`（Light2Pro），都不适用。底层的 [bkerler/mtkclient](https://github.com/bkerler/mtkclient) 是公开的，我们只是补了三个针对这台 DA 的读取修复并做了 boot 补丁。
- **我们浪费了时间吗？** 底层工具是现成的，但把它适配到这台 DA + boot 格式 + USB 服务脾气上，确实没有现成资料可抄；本仓库就是把这段补齐。

---

## 10. 证据与文件

- [`docs/evidence.md`](docs/evidence.md)：`adb shell id`、getprop、内核 USB 枚举日志（序列号已去敏）。
- [`docs/failed-attempts.md`](docs/failed-attempts.md)：每一条弯路的详细现象与结论。
- [`docs/boot-format.md`](docs/boot-format.md)：MTK bootimg 段布局、对齐、gzip、cert、`id` 分析。
- 运行环境：macOS；Python 3.10；mtkclient `f591dcf`（2026-11-25）+ 本仓库补丁。

---

## 11. Credits & License

- [bkerler/mtkclient](https://github.com/bkerler/mtkclient) 及所有贡献者（其中的 ACK 两笔写改动来自上游 issue 讨论，我们对 0x8167 做了适配）。
- 本仓库原创脚本与文档：MIT License（见 `LICENSE`）。第三方工具遵循其各自许可证。
- 仅供技术研究与个人设备维护使用；刷机风险由操作者承担。
