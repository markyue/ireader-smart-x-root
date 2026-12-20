# 实测证据（2026-12-20，序列号已去敏）

设备：iReader Smart X 第一代（MT8167，2 GB + 128 GB，Android 7，build `V700_13`）。
以下均来自真机；原始文本在作者本机，公开时把设备序列号替换成了 `<serial-redacted>`。
对应图片见 `docs/images/`：`root-shell.png` 对应第 1 节；`usb-enumeration.png` 对应第 2 节；`device-about.png` 是 `adb exec-out screencap -p` 直接从设备抓下来的“平板电脑状态”页面（未做内容修改）。

## 1. ADB / root

```
$ adb devices -l
List of devices attached
<serial-redacted>        device usb:35651584X product:S102 model:Smart_X device:S102 transport_id:42

$ adb shell id
uid=0(root) gid=0(root) groups=0(root),1004(input),1007(log),1011(adb),1015(sdcard_rw),1028(sdcard_r),3001(net_bt_admin),3002(net_bt),3003(inet),3006(net_bw_stats),3009(readproc) context=u:r:su:s0

$ adb shell getenforce
Permissive

$ adb shell getprop ro.secure
0
$ adb shell getprop ro.debuggable
1
$ adb shell getprop ro.adb.secure
0
$ adb shell getprop sys.usb.config
mtp
$ adb shell getprop sys.usb.state
mtp
$ adb shell getprop ro.build.version.release
7
$ adb shell getprop ro.build.display.id
V700_13
$ adb shell getprop ro.boot.verifiedbootstate
green
$ adb shell getprop ro.boot.flash.locked
1
$ adb shell uname -a
Linux localhost 4.4.22 #1 SMP PREEMPT Mon Dec 22 21:23:00 CST 2025 aarch64
```

## 2. 内核 USB 枚举日志（macOS `log show`，摘自成功那次）

```
2026-12-20 13:21:06.530 ... pcie-xhci-hs-port2@02200000: AppleUSBHostPort::enumerateDeviceComplete_block_invoke:
    enumerated 0x0e8d/2000/0100 (MT65xx Preloader / 12) ...
2026-12-20 13:21:09.136 ... AppleUSBHostPort::terminateDevice: destroying 0x0e8d/2000/0100 (MT65xx Preloader): hardware connection lost
2026-12-20 13:21:24.460 ... enumerateDeviceComplete_block_invoke: enumerated 0x0e8d/201d/ffff (Smart X / 22) at 480 Mb
```

`13:21:24` 之后没有新的枚举/断开事件；`adb devices` 在 `13:21:25` 即显示 `device`，`adb shell id` 为 `uid=0(root)`。
（对比：第一版补丁 v1 在 `01:33:50–53` 每秒重枚举一次 `0e8d:201d`，随后 USB 消失；v2 不再出现。）

## 3. boot.img 识别与校验（成功那次读出的原厂备份）

原厂 `boot.img`（作者机器，未公开再分发）：

- 大小：16,777,216 字节（0x1000000）
- SHA-256：`184af69b6cba17f074d3316c0ccb020f51f92d36ce62310434f232a46ef42ce6`
- 格式：`Android bootimg`（v0）+ MediaTek 4 段（KERNEL@0x800、ROOTFS@0x691000、cert1@0x898800、cert2@0x8990b0）
- cmdline：`bootopt=64S3,32N2,64N2`；bare page size 2048；header 内 board name `20251222`

打补丁并重打包后（作者用本机公钥生成的 v2 镜像；该镜像未公开）：

- 大小：16,777,216 字节
- SHA-256：`5f84c6ba90ac8c03e41abef048fd9632d9f7b0f98743386524fee7f86c8db7e4`
- 公开脚本用同一原厂 boot + 同一公钥可逐字节复现此 SHA-256（已验证）。

详见 `docs/boot-format.md`。

## 4. 关键属性（来自原厂 ramdisk 的 `default.prop` / `init.usb.rc`）

```
ro.secure=0
ro.debuggable=1
ro.adb.secure=1              # 补丁 v2 改为 0
persist.sys.usb.config=mtp,adb
ro.bootimage.build.fingerprint=alps/full_mt8167_tb_n/mt8167_tb_n:7/NRD90M/20251222:user/release-keys
```

`init.usb.rc`：

```
service adbd /sbin/adbd --root_seclabel=u:r:su:s0
    class core
    socket adbd stream 660 system system
    disabled
    seclabel u:r:adbd:s0
```

`fstab.mt8167` 的 `/system` 行为 `/dev/block/platform/bootdevice/by-name/system /system ext4 ro wait`，没有 `verify=`。

## 5. 未验证 / 可能因机型而异的点

- `ro.boot.flash.locked=1`、`ro.boot.verifiedbootstate=green` 下仍可启动修改版 boot；不同批次/固件未验证。
- `ro.boot.flash.locked` 未被改为 0（本方法没有解锁 bootloader）。
- 没有尝试 OTA/恢复出厂；刷官方包可能覆盖 `boot`、失去 root。
