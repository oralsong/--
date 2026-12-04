# TaskPilot

TaskPilot 是一个面向 Windows 的桌面自动化工具。它可以读取任务文档、PDF、文本和现有源码，通过兼容 Chat Completions 的模型生成步骤，再使用真实的鼠标、键盘和窗口操作完成任务。

> TaskPilot 会控制当前 Windows 桌面。运行前请保存工作，确认目标窗口正确，并优先使用预演模式检查动作。不要在不熟悉的桌面环境中无人值守运行。

## 主要功能

- 读取 `.docx`、`.pdf`、`.txt` 和常见源码文件。
- 支持通过资源管理器切换文件，在 VSCode 和 Notepad3 中进行源码定位与编辑。
- 支持暂停、继续、停止、重新开始和全局快捷键。
- 按当前磁盘源码逐项生成修改，避免一次套用依赖旧文件状态的整批编辑。
- 支持源码语法检查、保存后校验和失败暂停。
- API Key 使用 Windows DPAPI 加密，仅保存在本机用户配置目录。
- 桌面右上角提供运行状态标识：运行时绿色，停止或暂停时红色。

## 环境要求

- Windows 10 或 Windows 11
- Python 3.12
- Node.js 18 或更高版本，用于 JavaScript 语法检查
- VSCode 或 Notepad3，用于源码编辑

## 快速开始

```powershell
py -3.12 -m venv .venv-app
.\.venv-app\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python app.py
```

也可以直接运行：

```powershell
.\run.ps1
```

首次启动后，在设置页填写模型服务地址、模型名称和 API Key，并选择任务文件夹。

## 使用流程

1. 将任务文档和需要处理的文件放入同一个任务文件夹。
2. 在 TaskPilot 中选择任务并检查配置。
3. 建议先启用预演模式，确认计划中的窗口、文件和操作目标无误。
4. 启动任务后，可使用暂停快捷键中断，必要时手动修正源码，再继续执行。
5. 完成后检查源码、测试结果和任务日志。

## 测试

```powershell
python -m unittest discover -q
```

当前测试覆盖模型响应解析、暂停恢复、源码定位、编辑校验、窗口识别、热键、设置存储和自动化安全边界。

## 构建

```powershell
python -m pip install -r requirements-dev.txt
.\build.ps1
```

构建结果位于 `dist\TaskPilot.exe`。`build`、`dist`、虚拟环境和打包产物不会提交到仓库。

## 项目结构

```text
app.py                    程序入口
taskpilot/
  agent.py                任务循环、暂停状态和源码修改
  caret.py                编辑器光标、路径和窗口识别
  config.py               本地设置与 API Key 保护
  hotkeys.py              全局快捷键
  model.py                模型请求、规划和动作解析
  screen.py               屏幕捕获
  tasks.py                任务与附件读取
  wininput.py             鼠标、键盘和中文输入
  ui/                     Tkinter 界面、托盘和状态标识
tests/test_core.py        自动化测试
examples/sample_task.txt  示例任务
assets/taskpilot.ico      应用图标
```

## 本地数据

TaskPilot 的配置、日志、备份和验证结果保存在：

```text
%LOCALAPPDATA%\TaskPilot
```

这些文件不会进入 Git 仓库。请不要把 API Key、运行日志或包含个人信息的任务文件提交到 GitHub。

## 已知限制

- 只在 Windows 上运行。
- VSCode、Notepad3 和 Windows UI 版本更新可能影响窗口识别。
- 模型输出仍可能偏离任务要求，因此源码任务必须保留语法检查、结果校验和人工暂停机制。
- 桌面自动化可能被安全软件、输入法、快捷键冲突或系统权限设置阻止。
