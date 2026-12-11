# Enzyflow

**连续流在线光谱检测与实验控制平台**

Enzyflow 是一套面向化学工程与生物化工实验的连续流反应装置及控制软件。系统将双路注射进料、静态混合、石英反应流道、可移动可见光谱检测和数据分析连接起来；课程项目以脲酶催化尿素水解为模型反应，使用 BTB 将 pH 变化转化为可见光谱信号。

[项目技术概览](docs/project-overview.md) · [一体化平台手册](docs/platform.md) · [文档索引](docs/README.md) · [贡献者](CONTRIBUTORS.md)

## 项目组成

| 模块 | 主要组成 | 作用 |
|---|---|---|
| 双路进料 | 两套注射器、步进电机与丝杆 | 分别输送尿素/BTB 溶液和脲酶溶液，调节配比与总流量 |
| 混合与反应流道 | AB 胶静态混合针头、连接管路、石英毛细管 | 连续混合并提供反应及透射光谱检测空间 |
| 移动检测单元 | 长轴丝杆、光源、CMOS UVC 光谱仪 | 沿流道定位并采集可见光谱 |
| 参考测量 | PHS-3C pH 计 | 为吸光度–pH 标定和独立样品验证提供参考值 |
| 控制系统 | ESP32-S3 / MicroPython、Python 上位机、网页界面 | 电机控制、光谱采集、运行监测、数据处理与导出 |

控制平台分为设备配置（Setup）、运行状态（Status）和数据分析（Analysis）三个界面。ESP32-S3 通过 USB 串口与上位机通信，并经 RS485 总线控制三台步进电机；USB 光谱仪则独立连接电脑。板端 AS7341 采集与外接 CMOS 光谱仪承担不同任务，不能将两者混为同一检测器件。

## 快速启动

需要 Python 3.10 或更新版本。首次使用可在仓库根目录创建虚拟环境并安装网页控制平台依赖：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r webcontrol/requirements.txt
```

先用模拟设备熟悉界面，不连接真实硬件：

```bash
./start-platform.sh --demo --no-browser
```

确认设备、接线、位置基准和安全条件后，再启动真实设备：

```bash
./start-platform.sh
```

macOS 首次连接光谱仪可使用：

```bash
open -a Terminal ./start-platform-macos.command
```

### 服务入口

| 启动命令 | 默认地址 | 用途 |
|---|---|---|
| `./start-control.sh` | `http://127.0.0.1:8765/` | 独立电机控制台 |
| `./start-spectrometer.sh` | `http://127.0.0.1:8766/` | 独立 USB 光谱仪控制台 |
| `./start-platform.sh` | `http://127.0.0.1:8770/` | 电机、光谱仪与 BTB/脲酶数据处理的一体化平台 |

三个服务默认仅监听本机回环地址。独立服务与一体化平台使用各自的服务生命周期和运行数据目录；启动一个服务不会自动接管或停止其他服务。各服务的依赖、模拟模式和设备交接步骤见[平台手册](docs/platform.md)及[网页控制手册](docs/web-control.md)。

电脑端光谱仪 CLI 保留在 `spectrometer/`：

```bash
cd spectrometer
./run.sh run --synthetic
```

`--synthetic` 用于合成数据演示，不代表真实光路或波长标定已经通过验证。

## 课程项目实验结果摘要

以下数值摘自《制造工程训练课程技术报告》第二部分 2.4 节，描述报告所记录的实验，不是本次仓库更新期间重新执行的测试：

- 在 100 mm 固定检测位置、BTB 约 200 μmol/L、曝光时间 1.5 ms 的条件下，采用 445–455 nm 和 604–610 nm 两个波段的吸光度中位数建立固定斜率 pH 标定；标定范围为 pH 5.85–7.40，六点拟合 `R² = 0.99651`。
- 独立验证样品的 pH 计实测值为 6.61，光谱模型预测值为 6.614。
- 在总流量 2.0、1.0、0.5 mL/min 下，报告记录的名义停留时间分别为 10.8、21.6、43.3 s；光谱估算 pH 分别为 6.082、6.180、6.296。
- 报告中的尿素转化率 0.95%、1.57%、2.54% 是基于酸碱平衡模型的理论反演结果，不是独立测得的转化率，也不能据此声称已获得可靠的酶动力学参数。

实验条件、计算口径及局限性见[项目技术概览](docs/project-overview.md)。

## 重要边界与安全

- 名义停留时间由流路持液体积和总流量估算；报告尚未独立测定实际停留时间分布。
- pH 标定主要在固定检测位置和相同采集条件下验证。不同检测位置的背景不同，位置参比不能代替重新标定。
- 光谱估算 pH 和尿素转化率的适用范围有限；定量动力学研究仍需实际反应体系、多位置标定及独立浓度测量。
- 真实电机运行前必须核对轴号、方向、实测位置、机械行程和现场安全状态。软件行程限制不能代替物理限位或现场急停措施。
- 模拟模式、离线测试和历史记录均不能替代真实硬件验收。操作前阅读[平台手册](docs/platform.md)和[三轴操作指南](docs/motor.md)。

## 开发与测试

```bash
# ESP32 固件离线测试（模拟总线，不连接电机）
python3 tools/test_firmware.py

# 网页控制与一体化平台测试
.venv/bin/python -m unittest discover -s tests/webcontrol -v

# 浏览器逻辑测试
node tests/webcontrol/motion_ui.test.cjs
node tests/webcontrol/lamp_preview.test.cjs

# 独立光谱仪 CLI 与处理测试
cd spectrometer
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
```

测试覆盖范围与硬件验证边界见[测试说明](tests/README.md)。

## 文档导航

| 文档 | 内容 |
|---|---|
| [项目技术概览](docs/project-overview.md) | 项目目标、系统架构、实验方法、结果与技术局限 |
| [一体化平台手册](docs/platform.md) | 8770 平台的设备配置、运行状态、采样、停机与数据分析 |
| [网页控制手册](docs/web-control.md) | 独立电机/光谱仪网页服务及设备交接 |
| [三轴操作指南](docs/motor.md) | 电机机号、方向、行程、Thonny 调试和安全要求 |
| [固件架构](docs/firmware.md) | ESP32-S3 / MicroPython 模块布局与 AS7341 |
| [光谱仪概览](docs/spectrometer.md) | UVC 设备、光路、采集与测量限制 |
| [文档索引](docs/README.md) | 当前操作手册、开发测试文档和历史记录 |

## 仓库结构

```text
firmware/       ESP32-S3 / MicroPython 部署源
webcontrol/     Python HTTP 服务、控制逻辑和网页资源
spectrometer/   电脑端 USB 光谱仪 CLI、处理代码与测试
tests/          固件、网页服务和平台离线测试
tools/          测试入口、设备维护和诊断工具
docs/           项目概览、操作手册、架构与历史资料
backups/        开发板备份及校验清单
archive/        历史代码和迁移资料
```

虚拟环境、设备运行状态、校准文件和本机采集数据保存在各自的 `runtime/` 目录，不应作为通用源码提交。

## 文档来源与作者

项目技术概览参考课程技术报告《Group5-制造工程训练课程技术报告》，该来源文档作者为 [@LFeng](https://github.com/LFeng)。[@banana815](https://github.com/banana815) 负责代为上传和维护 GitHub 仓库。来源文档作者与 GitHub 提交者是不同角色；GitHub Insights 的 Contributors 统计仍以实际提交作者归属为准。

## 贡献者

感谢所有参与开发、实验、测试和文档维护的贡献者。人工维护的致谢名单见 [CONTRIBUTORS.md](CONTRIBUTORS.md)；GitHub Insights 中的 Contributors 统计由实际提交记录自动生成。
