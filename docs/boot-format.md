# iReader Smart X boot.img 字节格式笔记

来源：用本仓库 `tools/boot_mtk_tool.py` 对作者读出的原厂 `boot.img`（16 MB，SHA-256 `184af69b…ef42ce6`）做字节级解析；原镜像不再分发。下述偏移/大小均经逐字节核对，并由重打包工具做往返验证。

## 1. 总览

```
offset 0x000000 : Android boot header (page 2048 bytes, header_version=0)
offset 0x000800 : MTK segment KERNEL  (512-byte MTK header + gzip kernel, payload 0x6902cc)
offset 0x691000 : MTK segment ROOTFS  (512-byte MTK header + gzip ramdisk, payload 0x20725a)
offset 0x898800 : MTK segment cert1   (512-byte MTK header + 0x6ad bytes cert payload)
offset 0x8990b0 : MTK segment cert2   (512-byte MTK header + 0x3a4 bytes cert payload)
offset 0x899654 … 0x1000000 : 全 0
```

- Android header 的 `kernel_size`（0x6904cc）= 0x200 MTK 头 + 0x6902cc payload。
- Android header 的 `ramdisk_size`（0x20745a）= 0x200 MTK 头 + 0x20725a payload。
- MTK 头内的 `size` 字段只计 payload，不计 0x200 头。

## 2. Android boot header（v0，小端）

| 偏移 | 字段 | 原值 |
|---|---|---|
| 0x000 | magic | `ANDROID!` |
| 0x008 | kernel_size | 0x6904cc |
| 0x00c | kernel_addr | 0x40080000 |
| 0x010 | ramdisk_size | 0x20745a（v2 改后 0x20771a） |
| 0x014 | ramdisk_addr | 0x55000000 |
| 0x018 | second_size | 0 |
| 0x01c | second_addr | 0x40f00000 |
| 0x020 | tags_addr | 0x4e000000 |
| 0x024 | page_size | 0x800 |
| 0x028 | header_version | 0 |
| 0x02c | os_version | 0x0e00011b |
| 0x030 | name[16] | `20251222` |
| 0x040 | cmdline[512] | `bootopt=64S3,32N2,64N2` |
| 0x240 | id[32] | `48759e721b84466084eb62ce504a4d0edde8f517` + 12 个 0 |
| 0x260 | extra_cmdline[1024] | 全 0 |

`id` 字段：形态像 SHA-1（20 字节非零 + 补零）。已尝试对 kernel/ramdisk/cert 的多种拼接、含/不含 MTK 头与 padding、常见 mkbootimg bug 算法、SHA-256/MD5 截断等，**均不匹配**；算法未知。重打包默认原样保留，没有伪造“重算”。

## 3. MediaTek 段

每段 512 字节头：

```
+0x00 u32 magic = 0x58881688（小端字节 88 16 88 58）
+0x04 u32 size  = payload 大小
+0x08 char name[32]（KERNEL / ROOTFS / cert1 / cert2，NUL 填充）
```

- KERNEL/ROOTFS：头 +0x28 起到 0x1ff 为 0xff（无校验和）；未发现 CRC/digest。
- 对齐：KERNEL 与 ROOTFS 之后按 `page_size=0x800` 对齐；cert1 之后只按 0x10 对齐到 cert2；所有填充字节为 0x00；cert2 之后直到分区末尾全 0。
- cert1/cert2 头还带有 `+0x28=0x12345678`、`+0x2c=0xffffffff`、`+0x30=0x58891689`（证书子魔数）等常量字段；工具对它们与负载**逐字节原样保留**，只随 ROOTFS 大小变化平移位置（v2 恰好未跨页，位置未变）。

### ROOTFS 内部

- 0x200 头之后是 gzip：头 `1f8b0800000000000003`；解压后是 newc cpio，5,233,152 字节，59 个条目（含 TRAILER），有 `default.prop`、`init*.rc`、`fstab.mt8167`、`sepolicy`、`sbin/adbd` 等。
- 在 zlib 1.2.12 下用 raw DEFLATE level=6、memLevel=8 可逐字节复现原始 gzip 流（所以原始 cpio 重压后重打包可以做到整镜像字节一致，作为回归基线）。
- KERNEL 也是 gzip（解压后约 15.5 MB），本方法**完全不动 kernel**。
- cpio 条目（inode/mode/uid/gid/nlink/mtime/name/data/顺序）原样保留；v2 新增一个 `adb_keys` 条目（mode 0100644, uid/gid 0, ino=max+1）。

## 4. cert1 / cert2 是什么

- 长度 1709 / 932 字节，DER 风格 ASN.1 SEQUENCE；含 MediaTek 企业 OID（2.16.886.2454.*）、RSA 公钥/BIT STRING、issuer/subject 含 `O=Mediatek`、rsassaPss/SHA-256 等字段。
- 判断为 MTK 安全启动/镜像验证所用证书类数据（不是 AVB footer：header_version=0 且尾部纯 0）。
- 我们不改、不重签、不验签；本机 SBC=False 所以 bootloader 接受修改后的 boot（实测）。

## 5. 重打包规则（本仓库工具实现）

1. 保留原 Android header 除 `ramdisk_size` 外的所有字段（含 `id`）。
2. 新 ROOTFS payload = gzip(新 cpio)；更新 ROOTFS 的 MTK `size`，`ramdisk_size = 0x200 + len(gzip)`。
3. 重新放置 cert1、cert2（按各自对齐规则平移），其余全零填充至 16 MB。
4. 先自检（gzip CRC/ISIZE、newc、对齐处确有 MTK magic、填充为 0、尾部全 0、不超分区）再原子写出；非法输入拒绝输出。
5. 负向测试：截断、非零 padding、坏 magic、非 gzip、非 newc、超分区、`second_size≠0` 均拒绝。

修改版 v2 的关键大小变化：

| 字段 | 原厂 | v2 |
|---|---|---|
| ROOTFS MTK size | 0x20725a | 0x20751a |
| Android header ramdisk_size | 0x20745a | 0x20771a |
| 总大小 | 0x1000000 | 0x1000000 |
| KERNEL / cert1 / cert2 | — | 逐字节不变 |
| cpio 条目 | 59 | 60（+adb_keys；另改 default.prop、init.mt8167.usb.rc） |
