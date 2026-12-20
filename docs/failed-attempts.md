# 失败路径与避坑详单

这份文档记录我们实际走过、最后证明无效或有害的路径。**如果你正在做 iReader Smart X（第一代、MT8167），请直接跳过这些做法。**

---

## A. 在系统层面折腾的路（全部无效）

### A1. MTP + 装 APK / ADB Enabler
- 做法：通过 MTP 拷 APK 到设备，尝试安装一个试图 `settings put global adb_enabled 1 / persist.sys.usb.config mtp,adb` 的“ADB 使能”APK；也试过改 `shortcut.db`、用 EPUB 文件当载体。
- 结果：iReader UI 禁止/拦截第三方 APK 安装，MTP 只让你读写用户区文件，不会帮你开 ADB。APK、EPUB、shortcut.db 等本地产物后来全部清理。
- 教训：这是一台“软件层被定制锁住，但底层 bootloader/Preloader 没锁”的设备；不要在应用/文件协议层绕，直接走 MTK DA 读 boot。

### A2. 找按键组合进 BROM/Preloader
- 做法：网上通用 MTK 教程的“音量上/下/全部按住插 USB”。
- 结果：Smart X 根本没有音量键；对应的 BROM 按键组合在这台机器上不存在。
- 正确进入方式：**设备彻底关机 → 直接插 USB-A 到 Mac，不按任何键 → 约 2.6 秒的 `0e8d:2000`**。没有别的方式（除非拆机断电池来制造“彻底断电”）。

### A3. 先插线再开监听
- 现象：没抓到，就要等设备再次断电（我们为此多次等电池耗尽，动辄 1–2 小时）。
- 教训：监听必须在插线之前运行。建议先写好监听命令并确认在等，再动线。

### A4. 对 MTK 抓包用 `--debugmode`
- 现象：mtkclient 逐 USB 包打印，日志时间被拖长，2.6 秒的 Preloader 窗口直接错过/断掉。
- 教训：**不要用 `--debugmode`** 做正常读取/写入；只在有窗口时做小范围诊断。

### A5. mtkclient 1.63（Alpine 包拆出来的旧版）
- 我们给 1.63 也补过握手、`custom_set_storage`、DA 扩展地址（改 `0x4FFF0000`），并换过主版的 `MTK_DA_V5.bin`。
- 结果仍然是 `custom_set_storage 0xff` / `GET_PACKET_LENGTH Unsupported (0xc0010003)`。旧版 XFlash 扩展流程与这台 DA 对不上。
- 教训：直接用 bkerler/mtkclient **main**（本仓库基于 `f591dcf`, 2026-11-25）+ 本文的 `xflash_lib.py` 补丁。不要再往 1.63 上花时间。

### A6. 强杀正在持锁的 mtkclient
- 现象：第一次跑卡住后 kill；之后同一 USB 会话里 `GET_RAM_INFO`/`GET_CHIP_ID` 全空响应（DA 空壳）；只能断电。
- 教训：**绝对不要杀正在持有 DA 的 mtkclient**。要么等它超时退出，要么按文档恢复；杀掉只会多花一轮断电。

### A7. `reset` 之后继续插着线 / 相信日志里的“Reset command was sent”
- mtkclient 的 `reset` 最终是 DA `SHUTDOWN`。在 v1/v2 写回后，我们观察到：
  - 设备在 `01:39:41` 写完并已从 USB 断开；
  - `Reset command was sent. Disconnect usb cable to power off.` 直到 `01:39:53` 才出现（mtkclient 读状态超时 12 秒后才打印）；
  - 写完期间还有一条 `DeviceClass - [Errno 60] Operation timed out`（shutdown 的 xsend/status 不成功）。
- 结果：如果按那句日志才去拔线，已经晚了；设备会绿灯常亮，只能等电池耗尽或拆电池断一下。我们因此白等过很多轮。
- 教训：
  - **按 `Wrote ... to sector ...` 或 USB 设备消失作为“马上拔线”的信号**，不要按 `Reset command was sent`；
  - 如果已经绿灯：不是砖，等它电池耗尽（或断电池）后再上电即可，flash 里的写入是成功的；
  - 写提示脚本时用 `Wrote` 触发，不要用 `Reset command was sent`（回应慢了 12 秒）。

### A8. 电量不足时反复尝试
- 现象：插 Mac 后 `MT65xx Preloader` 只闪 2.6 秒就掉线；或只亮红灯 + 充电图标；`ioreg` 很长一段时间没设备。
- 我们一度以为是补丁/变砖，实际是电池见底（多次一整夜耗到 0）。插 Mac USB-A 充不进足够的电。
- 教训：彻底没电后先插**充电头**充 30–60 分钟（我们实测 10–30 分钟有时仍会闪退；36 分钟那次才稳定进系统）。电量够时再上 Mac。
- 参考：Preloader 出现并不代表能启动；能启动的话通常 Preloader 出现后 18–20 秒开始枚举 USB。

---

## B. 补丁本身踩的坑

### B1. 第一版补丁 v1：把 `sys.usb.config` 从 `mtp` 导流成 `mtp,adb`（不要用）
我们最初在 `on property:sys.usb.config=mtp` 块末尾加：
```
setprop sys.usb.config mtp,adb
```
想复用它下面原厂的 `on property:sys.usb.config=mtp,adb` 块（idProduct 201D + start adbd）。
- 结果：系统确实启动进桌面；USB 先 `2008` 再 `201d`，但随后**大约每 1.27 秒断开重连一次**（共 4 次）后彻底消失；期间 ADB 只短暂显示 `unauthorized`；之后再拔插也没反应。
- 原因：驱动层/系统的 USB 服务期望的是它设置的 `sys.usb.config=mtp`；实际属性被改成了 `mtp,adb`，它反复写回 `mtp`，两边打架导致循环。
- 正确做法（v2）：**`sys.usb.config` 与 `sys.usb.state` 保持 `mtp`，只把原厂 `mtp` 块里的硬件配置改成 `idProduct 201D` / `functions mtp,adb` 并 `start adbd`。** 属性不变，框架就不重置。

### B2. 以为改 `ro.adb.secure=0` 就够了
- v1 里即使把 `default.prop` 的 `ro.adb.secure` 从 1 改成 0，ADB 仍显示 `unauthorized`（可能因为枚举循环没完成认证，也可能系统另有来源覆盖该属性）。
- v2 额外把主机 `~/.android/adbkey.pub` 放进 ramdisk 的 `/adb_keys`（`init.rc` 里本来就有 `restorecon /adb_keys`；`adbd` 二进制也含该路径），最终一次通过、未弹窗。
- 教训：**同时做两件事**：`ro.adb.secure=0` + 预置 `/adb_keys`；只做前者不保证免授权。

### B3. boot header 的 `id` 与 `cert1`/`cert2`
- 厂商 boot.img 的 Android header 0x240 处有一个 20 字节的 SHA-1 形态字段 `id`，我们把常见 `mkbootimg` 算法（SHA-1 对 kernel、ramdisk、各种拼接/padding/组合）都试过，**没有匹配**；因此重打包时保留了原值，没有臆造“重算”。
- `cert1`/`cert2` 是 MTK 证书类 ASN.1 数据（MediaTek OID、RSA），无源码无密钥，重打包时原样平移保留、未重签。
- 结果：本机 SBC=False，实测 bootloader 接受未重签的 boot；但如果你在其他机器/固件上遇到校验强制启用，会被拒——那不是本方法的承诺范围。

### B4. 关于“校验”别的误区
- `ro.boot.flash.locked=1` 和 `ro.boot.verifiedbootstate=green` **看起来像已锁/已验**，但在本机并不阻止改过的 boot 启动；真正关键的迹象是 Preloader target config 的 `SBC/SLA/DAA=False` 与 fstab 无 `verify=`。
- 但这仍是“这台机器、这个固件”的实测结论，不要当成所有 MT8167 掌阅设备都成立。

---

## C. 我们没有做、也不建议的

- 刷 system/recovery/lk/preloader/seccfg/tee 等分区：不必要，风险远大于改 boot；只写 `boot` 就够。
- 用 `fastboot oem unlock` / 通用解锁命令：本机未验证 fastboot 可用，不要照抄网文。
- 关闭/删除系统应用来“提权”：提权靠的是 boot 里的 adbd，已拿到 root 后再用 `pm disable-user` 审计停用即可，不要把系统改残。
- 任何“改 id 为 0 / 重算 SHA1 / 删除 cert”之类的补丁：没有依据，只会增加无法启动的风险。
