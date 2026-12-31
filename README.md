# BESNEL IMEI & SN Writer

BESNEL Qualcomm DIAG NV 读写工具 —— 对原厂 `QMSL_IMEI&SN Writer V1.4` 的净室复刻（Clean Room）。
不依赖 QMSL/QPST，直接通过裸串口实现完整 Qualcomm DIAG 协议，用于产线写号 / 售后维修场景。

> ⚠️ 仅限对自己拥有或获授权的设备进行读写操作。IMEI 属于设备法定标识，请勿用于任何违法用途。

## 功能

- Write / Read：**SN**（NV 2497）、**BSN**（NV 6860）、**IMEI_1 / IMEI_2**（EXT NV 550 ctx 0/1）、**BT 地址**（NV 447）、**WiFi MAC**（NV 4678）
- Read Other：SW 版本（2498）/ CK 版本（2500）/ Cal Flag（2499）
- Raw NV：任意 NV ID 读写（可选 EXT 与 Context）
- SPC 解锁（默认 `000000`），完成后可选写 NV 453 并发 `DIAG_CONTROL_F` 复位手机
- 独立 exe（GUI + CLI），无需安装 Python

## 协议实现（diag_protocol.py）

- 帧格式：`<escaped(payload || crc16_x25_le)> 0x7E`（尾 `0x7E` 结束符；解码器兼容前导 `0x7E` / 共享标志字节）
- 转义：`0x7E -> 7D 5E`、`0x7D -> 7D 5D`（数据中 0x7E/0x7D 必须转义）
- CRC：CRC-16/X-25（反射多项式 0x8408，init 0xFFFF，xorout 0xFFFF），追加小端 2 字节
- 命令：`DIAG_NV_READ_F(0x26)`、`DIAG_NV_WRITE_F(0x27)`、`DIAG_CONTROL_F(0x29)`、`DIAG_SUBSYS_CMD_F(0x4B)` + `DIAG_SUBSYS_NV(0x30)`（NV_READ_EXT=1 / NV_WRITE_EXT=2）、`DIAG_SPC_F(0x41)`
- 响应：legacy 133B / EXT 138B 定长结构（`item_data[128]` + `nv_stat`），`status=5 (NV_NOTACTIVE_S)` 表示该 NV 从未写入、写入后自动激活

## 使用

### GUI

双击 `dist/NV_Writer_GUI.exe`，选择 DIAG 串口（Qualcomm HS-USB Diagnostics 90xx），SPC 填 `000000`（默认已填），勾选要写/读的项目后点 **START**。右侧输入框回填读到的值并显示 pass/fail 状态。

### CLI

```bat
:: 模拟演练（内置虚拟调制解调器）
NV_Writer_CLI.exe --simulate --write-imei1 868396069553637 --read-imei1 --trace

:: 真机读取
NV_Writer_CLI.exe --port COM17 --spc 000000 --read-sn --read-bsn --read-imei1

:: 真机写入（--no-commit 跳过写 NV453+复位手机）
NV_Writer_CLI.exe --port COM17 --spc 000000 --write-sn 12345678901234 --write-bt DE1234567890 --no-commit
```

## 从源码构建 exe

```bat
pip install pyinstaller
python -m PyInstaller --onefile --windowed --name NV_Writer_GUI --paths . gui.py
python -m PyInstaller --onefile --console --name NV_Writer_CLI --paths . cli.py
```

## 测试

```bat
python test_protocol.py        # 26 项单元/集成测试（含模拟器回环）
```

## 目录结构

```
diag_protocol.py   DIAG 协议栈（帧编解码、CRC、NV/SPC/CONTROL 命令、串口管理）
nv_codec.py        编解码器（IMEI/BT/MAC/SN 与 NV 字节布局互转）
writer.py          业务流程（WritePlan / Writer，对应原工具操作序列）
gui.py             Tkinter 界面（BESNEL IMEI & SN Writer）
cli.py             命令行入口
simulator.py       内置虚拟调制解调器（用于测试与演练）
test_protocol.py   测试套件
spec.json          协议与 NV 映射规格（逆向取证结论）
dist/              预编译 NV_Writer_GUI.exe / NV_Writer_CLI.exe
```
