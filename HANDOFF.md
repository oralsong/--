# TaskPilot 交接说明

更新时间：2026-11-27

## 项目位置

- 源码：`C:\Users\win11\Desktop\app`
- 桌面程序：`C:\Users\win11\Desktop\TaskPilot.exe`
- 当前 EXE SHA256：`BDE1FC71ABBA05DF95E42AD7931739CBFD3426A346A19F96038FC3BA9C580208`
- 旧版备份：`C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578\dist-previous\TaskPilot.exe`
- Python 环境：`C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578\.venv-app\Scripts\python.exe`

## 当前验证状态

- 自动测试：112 项通过。
- `py_compile`：通过。
- 桌面 `TaskPilot.exe` 已替换为最新版，哈希见上。
- 使用 `training_cases\case3_bs\01-BS模式` 完成真实三文件修改：
  - `backend/server.js`
  - `backend/tests/api.test.js`
  - `frontend/js/app.js`
- 三份真实输出已保存到：
  `C:\Users\win11\AppData\Local\TaskPilot\verified\20261127-1945`
- 输出 SHA256：
  - `server.js`：`802FA90ABFC71EE277D9FD2C18996127C4E0FD78A2B036F854D3C21C14DA42D6`
  - `api.test.js`：`49B6A68D25BDD1B13389A9F6AA43ADFAE35849BC172B11AE2CF87A71ADC85E96`
  - `app.js`：`C2FC93EE907B73600A5AAA076F3DA33496B157FEC90DAE2D29B3B8BB1AADDDC4`
- 三文件均通过 `node --check`。
- 启动后端后运行 `node tests/api.test.js`，8 项全部 PASS。
- 使用本机 Edge 无头引擎和 DevTools 协议完成真实页面验证：
  - 输入 `12345` 点击保存：显示「手机号码不符合格式要求」，客户记录数不变。
  - 输入 `13800138000` 点击保存：新增客户记录，并回显客户编号与保存时间。
- 训练源码已恢复为题目原始版本，客户数据已恢复为空数组。

## 已实现的主要功能

- 读取任务文件夹里的文档、PDF、代码和附件。
- 支持快捷键启动、暂停/继续、停止、重新开始。
- 设置页支持修改启动、暂停/继续和重新开始快捷键；保存后立即重新注册。
- 关闭主窗口直接进入托盘，不弹提示。
- 用户要求：运行/暂停/恢复/报错均不弹窗、不显示托盘通知，只使用声音。
- 主界面标题为 `sb游戏修改器`。
- 无步数上限。
- VSCode 当前标签页读取完整路径和可访问缓冲区。
- Notepad3 只在可确认完整时读取短文本；长文件通过可见保存后读磁盘。
- 源码文件只允许任务区白名单内的精确路径。
- 任务清单、清单遗漏检查和完成前源码审计。
- 源码修改前校验清单目标行、原始行和当前编辑器行。
- 源码修改以原始附件的 `line_number` 为目标，使用当前编辑器与原始源码的 diff 映射实际行号，不假设注释只会造成固定偏移。
- 模型返回原始行号或当前编辑器行号时，执行器会用 `old_text` 和替换内容判断实际目标；清单行号也支持双向映射。
- 源码模式下，编辑器窗口外的点击会被直接拦截并重新聚焦源码窗口。
- 任务要求缺陷注释但模型漏填时，执行器会从当前清单项自动生成简短注释，避免跳过正确修改。
- 源码光标与目标行相距不超过 200 行时，会在同一次 `replace_range` 内自动用方向键对齐，不再因原 20 行阈值反复请求模型。
- 源码替换连续校验失败达到 6 次时会暂停并等待人工检查，避免无限循环。
- 任务清单在后台线程生成，打开源码、滚动和定位不再等待规划请求完成。
- 后台清单尚未返回时，源码修改可使用通用缺陷注释继续，不阻塞第一处修改。
- 规划结果包含结构化编辑项：文件、原始行号、old_text、替换文本和注释；执行器按列表连续应用，不再每处都请求模型重新定位。
- 单个缺陷跨多行时允许拆成多条结构化编辑，只有第一条插入缺陷注释。
- 结构化修改同样支持两阶段暂停：修改中请求暂停会完成并保存当前一处，恢复后重新读取源码再继续。
- 英文源码输入已放慢，并加入随机档位、分组停顿和偶发长停顿。
- 源码任务默认优先使用 Notepad3，避免 VSCode 自动补全和自动括号干扰逐行写入。
- VSCode 仍是受支持的编辑器；若目标文件已在 VSCode 中打开，会直接复用现有编辑器。
- 生成源码使用用户要求的紧凑风格：运算符和标点周围不额外加空格，例如
  `p==='/api/customers'&&method==='POST'`。
- 结构化替换按行输入并保留换行，不把多条语句压到同一行。
- 源码定位恢复为“鼠标一次点击 + 方向键二次校准”；结构化执行会通过 Scintilla 获取目标行屏幕坐标。
- 结构化写入会按大括号层级重新生成缩进，不再直接依赖模型给出的缩进。
- 每行开头先清除编辑器自动缩进，再写入最终缩进，避免 Notepad3/VSCode 叠加空格。
- 保存后会检测少量字符漂移；校对单行时从行尾按实际字符数逐字退格删除，再重新输入目标行。
- 保存内容校验忽略无意义空白，但保留字符、标点和代码 token 的一致性。
- 结构化自动修改保存后只更新源码摘要，不再误判为用户手动修改并生成第二份清单。
- Notepad3 行坐标点击会校验 Scintilla 控件矩形；源码修改未完成且前台不是目标编辑器时，所有鼠标点击都会被拦截并重新聚焦。
- 点击前会重新读取前台编辑器文档完整路径并与任务源码白名单比对；VSCode 使用同一文件校验和窗口内单次点击，不再依赖 Notepad3。
- 实测发现并修复“选择一个应用以打开…”系统对话框被点击保护误拦截的问题。
- 结构化计划会校验清单行范围是否被编辑项完整覆盖；无法补齐时安全回退到逐步执行，避免只改多行缺陷中的第一行。
- 源码任务会直接通过已安装编辑器打开目标文件：Java/C/C++ 优先 Notepad3，前端和脚本优先 VSCode，减少系统“打开方式”选择器。
- “Open With”对话框会按窗口类名识别，不再依赖标题文本。

## 桌面训练用例

- `C:\Users\win11\Desktop\training_cases\case2`：第二次个人技能考核（Java/C/C++/Go/Python/TypeScript code review）。
- `C:\Users\win11\Desktop\training_cases\case3`：第三次考核四形态全栈工程。
- `C:\Users\win11\Desktop\training_cases\case3_bs`：用户指定的 B/S 单形态训练集（任务文档 + `01-BS模式`）。
- 第一套实测中已连续完成前 5 处修改；暂停/继续可完成当前一处并保存，恢复后从下一处继续。
- 方向键校准后再次读取光标；不在目标行则不输入。
- 源码替换期间暂停采用两阶段暂停：先完成当前一处最小修改，再正式暂停。
- 规划/执行固定使用配置模型；当前用户要求只使用 `deepseek-flash`。
- 规划会从任务正文和源码注释识别明确缺陷数量，并限制清单只保留对应数量的源码修改项。
- 规划请求使用固定低温；JSON 无法解析、清单数量不足或出现空替换时会自动重发一次。
- 运行、手工输入和验证步骤保留在执行步骤中，不再混入缺陷清单。

## 已知高风险点

1. AI 生成的任务清单仍可能出现语义漂移。数量和空替换已有硬校验，但模型偶尔会选错修复方式或漏掉一个真实缺陷，仍需在真实 GUI 演示中核对。
2. 暂停/继续的真实 GUI 端到端场景仍是最脆弱部分。需要重点测试：
   - 暂停发生在源码替换中。
   - 暂停后人工修改文本。
   - 恢复后是否重新读取当前完整源码。
   - 是否留下半截输入。
3. `Ctrl+Alt+R` 会重启任务，但不会自动恢复题目原始源码。测试前必须确认任务文件是原始版本。
4. Notepad3 未保存的长文件不能安全直接读取完整缓冲区，必须先保存再读磁盘。
5. `case3_bs` 训练源码已恢复原始版本；最近一次真实产出以
   `verified\20261127-1945` 为准。
6. 最新 EXE 的“忽略无意义空白”验收补丁已完成单元测试和打包，但尚未在打包版上再跑一次完整三文件任务。
7. VSCode 自动补全仍可能干扰逐行输入；默认执行路径已改为 Notepad3，后续需要单独验证“用户已在 VSCode 打开目标文件”的复用路径。
8. 当前桌面快捷键注册被其他程序占用；真实测试应使用主界面暂停按钮，不要用 CUA 注入 `Ctrl+Alt+P`，否则可能把字符写入编辑器。

## 关键源码

- `app.py`：启动入口。
- `taskpilot/agent.py`：任务循环、暂停状态、源码编辑和完成审计。
- `taskpilot/caret.py`：Notepad3/VSCode 光标、路径、保存按钮和窗口焦点。
- `taskpilot/wininput.py`：鼠标、键盘、滚轮、中文输入和源码输入节奏。
- `taskpilot/model.py`：模型规划、任务清单、决策解析和源码审查。
- `taskpilot/tasks.py`：任务文档和附件读取。
- `taskpilot/ui/main_window.py`：托盘、设置、任务列表和声音状态。

## 测试与构建

测试：

```powershell
& 'C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578\.venv-app\Scripts\python.exe' -m unittest discover -q
```

打包（PowerShell）：

```powershell
& 'C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578\.venv-app\Scripts\python.exe' -m PyInstaller `
  --noconfirm --onefile --windowed --name TaskPilot `
  --hidden-import pystray._win32 `
  --collect-all pypinyin --collect-all jieba `
  --collect-all uiautomation --collect-all comtypes `
  --icon 'C:\Users\win11\Desktop\app\assets\taskpilot.ico' `
  --distpath 'C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578\dist-current' `
  --workpath 'C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578\build-current' `
  --specpath 'C:\Users\win11\.codex\visualizations\2026\11\25\01a212d9-76bb-7703-903f-63f3f7dc4578' `
  'C:\Users\win11\Desktop\app\app.py'
```

## 新一轮对话建议顺序

1. 先读本文件。
2. 确认 `case3_bs` 三份源码哈希仍为原始值：
   - `server.js`：`E35EC6FF...B6FA0C`
   - `api.test.js`：`0D8BDF7B...E3198`
   - `app.js`：`0DF8DFDA...C764`
3. 运行 111 项测试。
4. 在最新 EXE 上只跑 `01-BS模式` 的完整真实任务，确认最后一项在前端代码写完后直接通过，不再误暂停。
5. 用主界面暂停按钮测试两阶段暂停；不要注入 `Ctrl+Alt+P`。
6. 真实任务通过后，把三份文件与 `verified\20261127-1945` 对照，再恢复训练源码。
