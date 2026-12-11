# 离线测试

本目录收录固件、电脑端控制服务、一体化平台和光谱仪的自动化测试。测试主要使用模拟总线、模拟设备和合成数据；它们用于检查软件逻辑，不会替代真实电机、光路、相机或流体实验验收。

## 测试命令

从仓库根目录运行：

```bash
# ESP32 / MicroPython 固件逻辑（模拟 machine 与总线）
python3 tools/test_firmware.py

# 电脑端电机、光谱仪网页服务及一体化平台
.venv/bin/python -m unittest discover -s tests/webcontrol -v

# 单独运行一体化平台测试
.venv/bin/python -m unittest discover -s tests/webcontrol -p 'test_platform.py' -v

# 前端交互逻辑
node tests/webcontrol/motion_ui.test.cjs
node tests/webcontrol/lamp_preview.test.cjs

# 独立光谱仪 CLI 与处理代码
cd spectrometer
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
```

网页服务测试需要 Python 项目依赖；HTTP 测试还要求环境允许绑定本机回环临时端口。光谱仪 CLI 测试使用合成/离线数据，不要求连接真实 UVC 设备。

## 覆盖范围

| 测试位置 | 主要覆盖内容 |
|---|---|
| `tests/firmware/` | RS485 报文校验、超时、运动安全边界、位置基准、命令确认、注射泵和 AS7341 处理逻辑 |
| `tests/webcontrol/` | HTTP 接口、设备会话、串口传输、停止与异常处理、光谱采集、暗场/空白参考、校准和运行记录 |
| `tests/webcontrol/test_platform.py` | BTB 双波段 pH 标定、光谱窗口、脲酶平衡模型、位置背景映射、模拟设备联动和平台 HTTP 页面 |
| `spectrometer/tests/` | 合成光谱下的标定、ROI、峰检测、处理和记录行为 |
| `tests/webcontrol/*.test.cjs` | 前端运动控制与光谱灯谱预览逻辑 |

## 测试结论的边界

- 固件离线测试使用假总线，不向真实电机发送指令。
- 网页服务测试使用模拟对象和本机 HTTP，不证明真实 USB 串口或 UVC 光谱仪在当前电脑上可用。
- 光谱算法测试使用合成数据，不证明真实光路、波长精度、光度线性或长期稳定性。
- 平台测试不验证机械全行程、实际流量、真实停留时间分布、热防护或物理急停。
- 只有在当前提交上实际运行并记录命令和结果后，才能报告该提交的测试通过情况；历史测试数量不应被当作当前测试结果。

## 设备验收

真实硬件检查应单独记录设备型号、固件版本、接线、采集条件、位置基准、测试步骤和结果。电机运动前必须现场确认轴号、方向、位置和安全余量；光谱测量需核对光路、暗场、空白参考和波长标定。参见[一体化平台手册](../docs/platform.md)、[三轴操作指南](../docs/motor.md)和[光谱仪概览](../docs/spectrometer.md)。
