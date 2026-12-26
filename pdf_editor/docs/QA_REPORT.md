# PDF 编辑器 验收测试报告（QA）

- 项目：Windows 桌面 PDF 编辑器（PySide6 + PyMuPDF，中文界面，免费离线）
- 验收人：严过关（QA 工程师）
- 验收对象：`pdf_editor/` 源码（core + ui）、`dist/PDF编辑器/PDF编辑器.exe`
- 验收环境：Windows 10/11 桌面会话，Python 3.13.14，PySide6 6.12.1，PyMuPDF 1.28.2，pytest 9.2.0，Qt 平台插件 `windows`（真实桌面平台，非 offscreen）
- 结论日期：以本次验收运行时间为准

---

## 1. 总体结论

| 项目 | 结果 |
| --- | --- |
| 用例总数 | 175 |
| 通过 | 166 |
| 失败 | 9 |
| 跳过 | 0 |
| 通过率 | 94.9% |
| 缺陷总数 | 7（1 Blocker / 1 Critical / 2 Major / 3 Minor） |
| 缺陷归属 | 7 项全部归属 Engineer（源码缺陷）；无 QA 归属缺陷 |
| 路由判定 | **Send To: Engineer（Alex）** |

一句话结论：核心编辑能力（打开、渲染、缩放、旋转/删除/复制/移动/重排、撤销重做、文字/高亮/手绘/形状/图片/便签批注、文字与图片水印、查找、导出、合并/拆分/插入、压缩）大部分可用且质量不错；但**“保存到当前文件”在 Windows 上对所有已打开文件必然失败（Blocker）**，另有**删除批注后旧 xref 误删其它批注（Critical）**与**图片水印在特定操作序列后静默不显示（Major）**，在修复前不建议交付给最终用户。

---

## 2. 测试方法与范围

- 测试套件位于 `pdf_editor/tests/`，全部为新编写的 pytest 用例，**未复用工程师的 `scripts/selftest_*.py`**，只以黑盒方式调用 public API 与真实 Qt 控件交互。
- 运行方式：`.venv/Scripts/python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py -q`。
- 隔离措施：
  - GUI 测试把 `QSettings` 重定向到 `tests/_tmp/qsettings`（不污染真实注册表）；
  - 模态对话框（`QMessageBox`、`QInputDialog`、`QFileDialog`、`PasswordDialog`、`ExportImagesDialog`、`SplitDialog`、`MergeDialog`、`CompressDialog`、`PropertiesDialog` 等）在 `tests/conftest.py` 中替换为可记录、可编程返回值的桩，既避免无人值守时的模态阻塞，也保留真实对话框类供截图与渲染验证；
  - 所有文件写入都限制在 `tests/_tmp/` 下的用例独立目录，**未改动 `pdf_editor/` 源码、`scripts/`、`dist/`、`README.md`、`samples/`**（`samples/sample_zh.pdf` 旋转值、文件大小前后一致，无 `.pdfsave_*.tmp` 残留）。
- 用例按源码文件对应组织：
  - `tests/test_core.py`（108 项）：核心层，不加载 Qt；
  - `tests/test_gui.py`（62 项）：真实 `windows` 平台的 GUI 交互；
  - `tests/test_exe.py`（5 项）：`dist` 产物与真实进程启动；
  - `tests/conftest.py`、`tests/helpers.py`：夹具与辅助函数（PDF 生成、渲染差、像素均值差、缩略图等待、GUI 钩子等）。

### 测试文件清单

| 文件 | 职责 | 收集用例 | 通过 | 失败 |
| --- | --- | --- | --- | --- |
| `tests/conftest.py` | QApplication、窗口、对话框/文件对话框桩、QSettings 隔离、临时目录 | - | - | - |
| `tests/helpers.py` | 生成编号 PDF、透明批注 PDF、像素差度量、等待工具 | - | - | - |
| `tests/test_core.py` | 核心层：解析、打开/解密、渲染、撤销重做、页管理、保存、批注、水印、查找、导出/拆分/压缩、端到端 | 108 | 105 | 3 |
| `tests/test_gui.py` | GUI：欢迎页、打开、工具、鼠标落点编辑、页管理、查找/水印、批注面板、对话框与文件流、视觉与可访问性、空状态鲁棒性 | 62 | 56 | 6 |
| `tests/test_exe.py` | dist 布局、exe 启动与窗口、命令行参数、错误日志 | 5 | 5 | 0 |
| 合计 | | **175** | **166** | **9** |

---

## 3. 缺陷清单

> 级别定义：Blocker = 主流程不可用/数据风险；Critical = 明显误操作或功能严重错误；Major = 功能分支失效或结果错误；Minor = 体验、提示、细节问题。
> 归属：Engineer = 源码实现问题；QA = 测试代码自身问题（已自修，不计入缺陷）；建议 = 可选改进。

### D1【Blocker】保存到当前文件必然失败（Windows 文件句柄冲突）

- 归属：Engineer
- 位置：`pdf_editor/core/document.py:558-566`（`PdfDocument.save()` 中 `os.replace(tmp_name, target)`）；上层 `pdf_editor/ui/main_window.py:698-713`（`MainWindow.save()` 弹“保存失败”）
- 复现：
  1. 打开任意已存在的 PDF（如 `samples/sample_zh.pdf` 的副本）；
  2. 做任意修改（旋转一页即可）；
  3. 按 Ctrl+S 或点工具栏“保存”/菜单“保存”。
- 期望：已有路径的文档直接覆盖保存成功，返回 True，`is_dirty` 变 False。
- 实际：必失败，弹出“保存失败：[WinError 5] 拒绝访问。: '…\\.pdfsave_xxxx.tmp' -> '…\\样本.pdf'”。原因是 `pymupdf.open(path)` 在 Windows 上仍持有目标文件的句柄，`os.replace` 无法覆盖被自身进程打开的文件。`PdfDocument.save()` 抛 `PdfError`，`MainWindow.save()` 返回 False。
- 影响面：**所有“打开已有 PDF → 修改 → 保存”的主流程**；只有“另存为”到新路径成功（该路径测试通过，且原文件不被破坏、无 tmp 残留）。这是基础 PDF 编辑器的核心动作，因此定为 Blocker。
- 证据（失败用例与报错）：
  - `tests/test_core.py::TestSave::test_save_over_opened_file_updates_original`
    `pdf_editor.core.document.PdfError: 保存失败：[WinError 5] 拒绝访问。: '...\.pdfsave_052h43ik.tmp' -> '...\sample_copy.pdf'`（`document.py:566`）
  - `tests/test_gui.py::TestGuiDialogsAndFiles::test_save_over_opened_file_via_window`
    `保存失败：[('保存失败', "保存失败：[WinError 5] 拒绝访问。: '...\.pdfsave_4u5t7w1n.tmp' -> '...\待保存.pdf' ...")]`（`test_gui.py:953`）
- 修复建议（供参考）：保存前先把当前 `pymupdf.Document` 的句柄释放（例如把文档读入/重建为内存文档并关闭原文件，或保存时先 `close()` 原 doc 再替换并重新打开），或改为“写入临时文件 → 关闭旧句柄 → replace → 重新打开”；并补充“保存后原文件内容更新、加密状态保留、无 tmp 残留”的回归用例。

### D2【Critical】删除批注后旧 xref 重编号，再次删除会误删其它批注

- 归属：Engineer
- 位置：`pdf_editor/core/document.py:31`（`_SNAP_OPTS = {"garbage": 3, ...}`）与 `document.py:340-357`（`edit()` 每次操作都以 `tobytes(garbage=3)` 拍快照）；`pdf_editor/core/annotations.py:587-603`（`delete_annotation` 按整数 xref 匹配）；`pdf_editor/ui/main_window.py:1440-1456`（`_on_annotation_delete`）；`pdf_editor/ui/tool_panel.py` 中 `AnnotationPanel._delete_current`
- 复现：
  1. 打开含多条批注的文档，用“批注”面板依次删除两条；
  2. 或直接：对同一条已删除批注的旧 xref 再调用一次 `delete_annotation(doc, page, old_xref)`。
- 期望：第二次删除应返回 False（“未找到该批注”），不得删掉任何其它批注；批注面板连续点“删除所选批注”时，第二次应删掉目标批注而不是别的批注。
- 实际：`edit()` 的快照 `tobytes(garbage=3)` 会回收空洞并把存活批注重新编号（实测便签 xref 23 删除后，矩形批注 xref 由 26 变为 23）。此时拿旧 xref=23 再删，会命中矩形并把它删掉，函数返回 True。GUI 面板“删除所选批注”连续两次同样触发：目标是删“下一条”，结果仍留下不该留的两条（剩余 `['高亮','矩形']` 而期望 `['高亮']`）。
- 影响面：批注面板连续删除；任何缓存了 xref 的删除入口。属于静默误删，定为 Critical。
- 证据：
  - `tests/test_core.py::TestAnnotations::test_delete_stale_xref_must_not_delete_other_annotation`
    `AssertionError: 使用已失效的 xref 删除时不应误删其它批注` / `assert True is False`（`test_core.py:825`）
  - `tests/test_gui.py::TestGuiAnnotationPanel::test_annotation_panel_delete_twice_consecutively`
    `AssertionError: 第二次删除失败或误删：['高亮', '矩形']` / `assert ['高亮', '矩形'] == ['高亮']`（`test_gui.py:919`）
- 修复建议：删除前用 xref 精确定位并做“该 xref 仍是同一条批注”的校验（例如记录 `/NM` 或对象内容指纹），或把面板缓存刷新为删除后的新 xref 列表；核心层也可在删除后重新枚举一次。另建议评估快照是否必须用 `garbage=3`（`garbage=2/1` 可减少重编号）。

### D3【Major】图片水印在“插图 → 删除批注 → 加水印”序列后静默不显示

- 归属：Engineer（根因在 MuPDF 的 ICC 色彩配置处理，但触发点是本应用“快照 GC + 透明图片插入”的组合，需在应用侧规避）
- 位置：`pdf_editor/core/watermark.py:158-236`（`add_image_watermark`）；`pdf_editor/core/annotations.py:431-464`（`insert_image_file`）、`annotations.py:467-491`（`make_transparent_pixmap`）；`pdf_editor/core/document.py:31,337-357`（快照/GC）
- 最小复现（核心层即可）：
  1. 打开一个 3 页 PDF；
  2. `edit` 内 `add_highlight`；
  3. `edit` 内 `insert_image_file(opacity=1)` 插入一张透明 PNG（ICCBased 颜色空间 + SMask）；
  4. `list_annotations`；
  5. `edit` 内 `delete_annotation` 删除其中一个批注；
  6. `edit` 内 `add_image_watermark(p2)` 给第 2 页加图片水印；
  7. 重新渲染第 2 页对比水印前后像素。
- 期望：第 2 页水印区域像素应发生变化（水印可见）。
- 实际：`add_image_watermark` 返回 `touched=1`，`page.get_images()` 也列出了 1 张图，但该图的颜色空间为空字符串 `''`，MuPDF 输出 `format error: cmsOpenProfileFromMem failed` 与 `syntax error: invalid ICC colorspace`；渲染结果与水印前**完全一致**（`mean_abs_diff = 0.0`）。同一文件其它页使用相同 ICCBased 图片的画质也受影响。
- 说明：单独加水印、或先加水印再插图的顺序下正常；仅上述组合触发。因此是稳定性缺陷，不易被用户理解（“点了应用水印但页面上什么都没有”），定为 Major。
- 证据：
  - `tests/test_core.py::TestWatermark::test_image_watermark_after_annotation_delete_still_visible`
    `AssertionError: 图片水印未渲染（疑似颜色空间损坏）` / `assert 0.0 > 0.005`（`test_core.py:962`），运行日志含 `MuPDF error: format error: cmsOpenProfileFromMem failed`
- 修复建议：为快速验证可尝试将快照/保存改为 `garbage=1/2`，或在 `make_transparent_pixmap` 插入时统一转换为无 ICC 的 DeviceRGB，避免依赖外部 ICC 配置；修复后补一组“插入透明图片 → 删除批注 → 图片水印”的像素回归用例。

### D4【Major】“按固定页数拆分”模式在 GUI 中不可选（单选框不互斥且联动缺失）

- 归属：Engineer
- 位置：`pdf_editor/ui/dialogs.py:308-328`（`_range_radio` 与 `_every_radio` 分别放在 `range_group` / `every_group` 两个不同父级的 `QGroupBox` 中，Qt 的 `autoExclusive` 只对同父级兄弟生效；`_sync_enabled` 也只连接了 `_range_radio.toggled`）；`dialogs.py:374-381`（`options()` 依据 `_range_radio.isChecked()` 决定 `mode`）
- 复现：打开“拆分 PDF”对话框，点击“每 N 页生成一个文件”前的单选框。
- 期望：`_every_radio` 选中、`_range_radio` 取消选中，`options()["mode"] == "every"`，页码范围输入框禁用、页数微调框启用。
- 实际：`_range_radio.isChecked()` 仍为 True（点“每”后“按范围拆分”依旧选中），`options()` 永远返回 `mode="ranges"`，界面上无法使用按页数拆分；核心层 `split_every` 逻辑本身正常。
- 证据：`tests/test_gui.py::TestGuiDialogsAndFiles::test_split_dialog_switching_to_every_mode`
  `AssertionError: 选择“每 N 页拆分”后“按范围拆分”仍未取消选中（单选框不互斥）` / `assert not True`（`test_gui.py:1172`）
- 修复建议：显式使用 `QButtonGroup`（`setExclusive(True)`）管理两个单选框并连接 `toggled` 到 `_sync_enabled`；或把两个单选框放到同一个直接父容器下。

### D5【Minor】操作后的状态栏提示立即被“就绪”覆盖（D1 之外的提示类问题）

- 归属：Engineer
- 位置：`pdf_editor/ui/main_window.py:544-567`（`_update_ui_state()` 末尾无条件 `_set_status("就绪" if opened else "请打开一个 PDF 文件")`）；而 `rotate_pages` / `delete_pages` / 高亮 / 水印等处理器是先 `_set_status("已…")` 再 `_after_document_changed()`（`main_window.py:573-594` → `_update_ui_state()`）
- 复现：打开文档 → 旋转页面 / 拖拽高亮 / 应用文字水印 / 删除页面，读取状态栏文字。
- 期望：状态栏保留“已旋转…/已添加高亮…/已应用水印…/已删除 N 页…”等操作反馈（代码中已写了这些文案）。
- 实际：四种操作后状态栏均为“就绪”。（“已打开：sample_zh.pdf（共 6 页）”能正常显示，因为它在 `_update_ui_state` 之后设置。）
- 证据：`tests/test_gui.py::TestGuiDialogsAndFiles::test_status_bar_operation_feedback_not_overwritten`
  `AssertionError: 状态栏操作提示被覆盖：{'rotate': '就绪', 'highlight': '就绪', 'watermark': '就绪', 'delete': '就绪'}`（`test_gui.py:1208`）
- 修复建议：`_update_ui_state()` 只在“状态栏当前是默认文案”或通过显式参数时才重置状态栏，或把操作提示放到 `_after_document_changed()` 之后设置。

### D6【Minor】上移/下移页面后选中项不跟随；任何操作后缩略图多选被清成当前页

- 归属：Engineer
- 位置：`pdf_editor/ui/thumbnail_panel.py:123-131`（`set_current_page()` 用 `setCurrentRow()` 设置当前页，会清掉缩略图列表的多选，与自身文档注释“不改变用户的多选状态”不符）；`pdf_editor/ui/main_window.py:586-588`（`_after_document_changed()` 先 `refresh()` 再 `set_current_page()`）；`main_window.py:1337-1344`（`move_pages()` 先按 `step` 设置 `moved` 选择，随后 `_after_document_changed()` 又覆盖）
- 复现：4 页文档，选中缩略图第 3 页（索引 2），点上移。
- 期望：页面顺序变为 1,3,2,4，选中项跟随被移动的页面到索引 1（代码中 `moved = [p + step ...]` 的意图）。
- 实际：页面顺序正确，但选中项变成索引 0（当前页）。另外多选两页做旋转/水印后，缩略图多选也会被清成只剩当前页，连续批量操作需重新多选。
- 证据：`tests/test_gui.py::TestGuiPageManagement::test_move_keeps_selection_on_moved_pages`
  `AssertionError: 移动后选中项没有跟随移动到新位置` / `assert [0] == [1]`（`test_gui.py:676`）；单独探针复现确认 `select_pages([1]); set_current_page(0)` 后 `selected_pages()==[0]`。
- 修复建议：`set_current_page()` 里改为“只改 current item/焦点而不改选择”（例如 `selectionModel().setCurrentIndex(..., QItemSelectionModel.NoUpdate)`），或在 `refresh()` 里先 `set_current_page()` 再 `select_pages(selected)`，并把 `move_pages()` 的选中设置放到 `_after_document_changed()` 之后（同时把 `_current_page` 更新到移动后的位置）。

### D7【Minor】无文档时“新建空白文档”被禁用（欢迎页无法新建）

- 归属：Engineer
- 位置：`pdf_editor/ui/main_window.py:242`（`act_new` 未传 `register=False`，被加入 `_doc_actions`）；`main_window.py:544-548`（`_update_ui_state()` 无文档时禁用全部 `_doc_actions`）
- 复现：启动程序停在欢迎页，不打开任何文件，看“新建空白文档”（Ctrl+N）菜单/快捷键。
- 期望：无文档时也能新建空白文档（`PdfDocument.new_blank()` 已实现，且为空文档首次保存走“另存为”，流程完整）。
- 实际：动作被禁用，欢迎页只有“打开 PDF 文件”；用户必须先打开一个 PDF 才能新建空白文档。
- 证据：`tests/test_gui.py::TestWelcomeAndInitialState::test_new_document_should_be_available_without_open_document`
  `AssertionError: 无文档时“新建空白文档”被禁用，用户无法从欢迎页新建文档` / `assert False`（`test_gui.py:148`）
- 修复建议：`act_new` 使用 `register=False`（与 `act_open` 一致），无文档时保持可用。

### QA 自修记录（测试代码自身问题，不计入缺陷，不归属 Engineer）

- `hex_to_rgb` 用例：原用 `"bad"` 期望非法，实为合法 3 位十六进制展开；改为 `"gggggg"`、`""`。
- 图片最小尺寸边界用例：`(10,10,12,12)` 归一化后边长 2 不触发下限；改为 `(10,10,11,11)`。
- 水印旋转像素差阈值：文字旋转 0.0015、图片 0.0005/0.0015 量级，按实测调整阈值（角度参数生效的断言保留）。
- 端到端用例期望批注种类漏写“手绘”，已补齐并修正计数。
- 状态栏用例原先在多个流程里分散断言（受 D5 影响大面积误报），已收敛为一个专门的失败用例，其余流程只断言功能性结果。
- 拆分对话框用例中 `QRadioButton.setChecked(True)` 不能互斥（即 D4 本身），改为显式 `click()` 的失败用例。
- 截图用例中原用桩对话框导致无 `show()`，改用 `hooks.real_dialogs` 的真实对话框类渲染截图。
- `QMimeData/QUrl` 误从 `QtGui` 导入，改为 `QtCore`。

---

## 4. 视觉审查（真实 `windows` 平台截图）

截图均由真实桌面平台下 `MainWindow.grab()` / 真实对话框 `grab()` 生成，保存在 `tests/_screenshots/`，已逐张用图像工具人工查看。

| 截图 | 内容 | 尺寸 |
| --- | --- | --- |
| `tests/_screenshots/01_welcome.png` | 欢迎页（菜单、工具栏、欢迎卡片、最近打开、空缩略图/批注面板、状态栏） | 2040x1290（200% DPI） |
| `tests/_screenshots/02_open_document.png` | 打开 `sample_zh.pdf` 后（页面渲染、缩略图、批注面板、状态栏“已打开：sample_zh.pdf（共 6 页）”） | 2040x1290 |
| `tests/_screenshots/03_edited_watermark.png` | 编辑后：文字框、高亮、手绘、矩形、便签 4 条批注，文字水印（18% 透明度、-35 度），水印工具面板，批注面板计数 (4) | 2040x1290 |
| `tests/_screenshots/04_search_panel.png` | 查找面板：“示例报告”高亮 6 处、计数“第 1 处 / 共 6 处”、搜索命中高亮与批注叠加 | 2040x1290 |
| `tests/_screenshots/05_export_dialog.png` | “导出为图片”对话框（范围、格式、DPI、输出目录、命名规则说明） | 750x375 |
| `tests/_screenshots/05_properties_dialog.png` | “文档属性”对话框（页数、大小、首页尺寸、加密、元数据空白、PDF 版本） | 728x597 |

逐项检查结论：

- 中文显示：所有菜单、工具栏、面板、对话框、页面内容、水印文字（含旋转 35 度的“内部资料 请勿外传”）均正常显示，无乱码、无方框、无截断；页面正文与表格排版正确，缩略图渲染清晰且页码标签（“第 1 页”“第 2 页”）对齐正确。
- 图标与布局：工具栏 7 个工具 + 水印/查找/撤销/重做/页面操作/缩放等按钮图标均正常绘制、文字与图标不重叠，选中态（浏览、水印）以橙色高亮清晰可辨；右侧工具面板与批注面板分隔清楚，滚动条、按钮（“应用到文档”“删除所选批注”）位置正确，无空白未渲染区域。
- 状态栏：左侧页码“当前页 1 / 共 6 页”与缩放标签、右侧提示正常；02 中“已打开：sample_zh.pdf（共 6 页）”、03 中“当前工具：水印设置”、04 中“当前工具：查找”均正确显示（这也从侧面印证 D5：其他操作的提示文案确实被覆盖）。
- 欢迎页：卡片、快捷键说明文字完整；无文档时工具栏按钮呈灰色禁用态（其中“新建”也被禁用，即 D4）。
- 细节观察（非缺陷，可选改进）：
  - `05_properties_dialog.png` 中较长的“文件路径”换行后右侧贴近边界，建议对超长路径使用省略或可复制的文本框；
  - 欢迎页“最近打开”列表在测试环境下出现 `tests/_tmp/...` 路径（来自测试重定向的最近记录），属测试产物而非产品问题；但列表项未对长路径做省略，实机长路径下同样会显得拥挤。
  - 03 中批注面板列表高度较小，仅显示 4 行就出现截断（“第 1 页·便签·请复核第 1 页”之后紧贴空白），建议给批注列表更高默认高度或可拖动更大比例。

---

## 5. 可访问性 / 可用性抽查

- tooltip 与状态提示：程序化检查工具栏与菜单全部 QAction，均有中文 `text()`、非空 `toolTip()` 与 `statusTip()`，无空提示；无 emoji（扫描结果为空）。
- 图标：全部 QAction 图标非空且实际绘制像素数 > 5，非占位空图标。
- 快捷键一致性：Ctrl+O / Ctrl+S / Ctrl+Shift+S / Ctrl+N / Ctrl+Z / Ctrl+Y（另支持 Ctrl+Shift+Z）/ Ctrl+F / Ctrl+滚轮缩放 / Esc 等与欢迎页说明、README 一致。
- 无文档时的可用性：除 D7 的 `act_new` 与 D7 相关的入口外，`act_open` 始终可用，保存/另存/导出/压缩/属性/编辑/页面操作/撤销重做/查找/水印等按预期禁用。
- 无障碍缺口（建议改进）：批注面板“删除所选批注”按钮与部分面板内按钮未设置 tooltip；缩略图是否可用键盘操作未做系统验证（属 Qt 默认行为）。
- 高对比/深色主题未在本次验收范围内（项目仅提供浅色主题）。

---

## 6. 可执行文件验证（`dist/PDF编辑器/`）

用例：`tests/test_exe.py`，5 项全部通过（约 7 秒）。

- 布局：`dist/PDF编辑器/PDF编辑器.exe` 存在，大小 4,008,424 字节（>1MB）；同目录 `_internal/` 存在；整个目录约 153 MB；`assets/app.ico` 存在。
- 带参数启动：`PDF编辑器.exe samples/sample_zh.pdf`（通过 `PDF_EDITOR_STATUS_FILE` 状态标记 + `ctypes.EnumWindows` 按 PID 查可见顶层窗口）。
  - 约 1.6 秒内进入 `window-shown`；
  - 窗口标题为 `sample_zh.pdf — PDF编辑器`（含文件名与程序名）；
  - 进程持续存活 1.5 秒以上未崩溃、无错误弹窗；
  - `%LOCALAPPDATA%/PDFEditor/error.log` 无新增记录；
  - 测试结束以 `terminate()` 关闭进程（返回码 1，属终止而非崩溃）。
- 无参数启动：出现标题为 `PDF编辑器` 的可见窗口（欢迎页），进程存活，无错误日志。
- 命令行鲁棒性：传入不存在的文件路径不崩溃、不弹错、不写错误日志（静默忽略/走正常错误提示路径）。
- 结论：**打包产物可正常启动并打开带中文名的 PDF**，未见动态库缺失或 Qt 平台插件加载失败。未把 exe 的交互操作全部再跑一遍（GUI 交互用例在源码运行态执行，见第 8 节）。

---

## 7. 已通过用例覆盖的功能点（按用户需求分类）

> 以下为 166 项通过用例覆盖的主要内容；括号内为测试位置摘要。

- **打开 / 认证 / 容错**：`open` 正常打开、中文路径与带空格路径、空白/无效文件抛 `PdfOpenError`、损坏 PDF 抛 `PdfError` 派生异常、加密 PDF 无密码抛 `PdfPasswordRequired`、错密码抛 `PdfPasswordError` 并带“密码错误”语义、正确密码可打开且可再保存为加密文件（保存后重开仍需密码）、`new_blank` 空文档（0 页、另存为前不可保存报错）、`close` 与状态复位、`parse_page_ranges` 支持中文标点与 `~` 区间并拒绝越界/逆序/0/非数字。（`TestOpenAndAuth`、`TestParsePageRanges`）
- **渲染与文本**：`render_page(index, zoom, dpr)` 返回 `Pixmap`，尺寸与 `页面尺寸 × zoom × dpr` 一致（误差 ≤1px）；不同 zoom 尺寸同比变化；`page_text` 能取到中文示例文本；旋转后尺寸随之变化。（`TestRenderAndText`）
- **撤销 / 重做**：操作后可 undo/redo，状态（页数/旋转/批注）完全还原；栈深上限 20；新操作清空 redo；undo 到底不可再撤销；删除到 0 页被拒（保留至少 1 页）；`is_dirty`/`revision` 变化合理。（`TestUndoRedo`）
- **页管理**：旋转（多页、负角度/360 归一）、删除、复制（返回新索引且内容一致）、上移/下移（越界不越界移动）、重排（含非法排列拒绝）、异常索引抛 `PdfPageRangeError`、移动不改变页内容等。（`TestPageManagement`）
- **保存**：另存为新路径成功、`is_dirty` 清零、路径更新、无 `.pdfsave_*.tmp` 残留、原文件不被破坏、加密文档另存后仍加密；**“保存覆盖已打开文件”失败见 D1**。（`TestSave`）
- **批注**：文字框（多字体/对齐/颜色）、高亮（`selection_quads` 生成）、手绘（`add_ink`）、形状（矩形/椭圆/直线/箭头）、便签、图片（透明度、保持比例、无效图片/过小矩形被拒）、批注列表 `list_annotations`（含 `ours` 识别自身批注、忽略第三方批注、摘要文本）、删除批注后重开 PDF 校验持久化；**旧 xref 误删见 D2**。（`TestAnnotations`）
- **水印**：文字水印（全页/指定页、字号/颜色/透明度/角度/平铺/位置、空文字与非法参数抛 `ValueError`）、图片水印（透明度/缩放/平铺/位置/旋转、无效图片抛 `ValueError`）、撤销可还原；**特定序列后图片水印不可见见 D3**。（`TestWatermark`）
- **查找**：中文词命中与计数、跨页命中、不区分大小写、无结果返回空、特殊字符/空格容错、命中矩形位于文本范围内。（`TestSearch`）
- **导出 / 拆分 / 合并 / 压缩**：导出 PNG（尺寸≈`页面 pt × DPI/72`）、导出 JPG（质量参数生效）、指定页范围导出、同名自动追加序号；按范围拆分生成 `_partN.pdf` 且页内容正确、按每 N 页拆分；合并追加到末尾与插入到指定位置；压缩后文件体积减小、页数与内容不变、`CompressResult` 数值自洽；合并/插入/追加跨文档页内容校验通过。（`TestExportSplitCompress`）
- **端到端（核心层）**：打开 → 旋转 → 添加 4 类批注 → 加文字水印 → 另存新文件 → 关闭重开 → 校验页顺序、旋转、批注种类与数量、水印、文本抽取。（`TestEndToEndCore`）
- **GUI（62 项中 56 项通过）**：主窗口与欢迎页、打开示例 PDF 后视图/缩略图/页码/状态栏、缩放下限上限与 fit 宽度/整页/100%、工具切换与 Esc 回到浏览、鼠标事件完成文字框/手绘/高亮/矩形/便签/图片批注并验证批注数增加、页面旋转/删除/复制/上移/下移、缩略图重排信号与非法顺序提示、查找（上一个/下一个/高亮）、水印应用后像素变化且可撤销、批注面板跳转与删除、导出图片/拆分/合并/压缩/属性对话框流程、另存为后标题清除 `*`、未保存关闭三分支提示、空状态操作不崩溃。（其余 6 项失败见 D1/D2/D4/D5/D6/D7）

---

## 8. 未验证项及原因

| 项目 | 状态 | 原因 |
| --- | --- | --- |
| 缩略图真实鼠标拖拽重排 | 未验证手势本身，仅验证下游逻辑 | Qt `QDrag`/`InternalMove` 拖放手势在无人值守合成事件下不稳定；改为直接发射 `pagesReordered` 信号覆盖 `_on_pages_reordered`→`reorder_pages` 及错误提示路径 |
| 真实物理滚轮 / Ctrl+滚轮 | 部分验证 | 通过构造 `QWheelEvent` 调用 `wheelEvent` 验证逻辑，未用物理输入 |
| 密码对话框真实输入 | 未验证输入控件 | 以桩替代以避免模态阻塞；核心层密码路径已完整覆盖，对话框仅验证渲染与返回值契约 |
| 高 DPI 跨屏拖动/多显示器 | 未验证 | 单屏 200% DPI 下截图正常，但未做跨屏 DPI 切换测试 |
| exe 的完整 GUI 交互回归 | 未验证 | exe 仅验证启动、窗口标题、带参打开、进程存活、无错误日志；完整交互回归在源码运行态完成 |
| 深度加密/权限受限 PDF（禁止打印、禁止修改、表单型 PDF、扫描件 OCR 类） | 未验证 | 手头无样本，超出本次验收范围 |
| 超大文档（数百页/数百 MB）性能与内存 | 未验证 | 本次用例最大为 6 页示例与数十页生成文档；未做压力测试 |
| 数字签名、表单填写、PDF/A、PDF 转换（Word/Excel） | 未验证 | 属功能范围外（用户需求为“基础 PDF 编辑”） |
| 真实注册表最近打开列表 | 未验证 | 测试重定向 QSettings 以免污染真实环境 |
| 深色模式/多主题 | 未验证 | 产品未提供 |

---

## 9. 对“能否满足用户基础 PDF 编辑需求”的评价

用户原话背景：WPS 编辑 PDF 需要 VIP，希望有一个 Windows 上能运行、可做基础 PDF 编辑的工具，功能参考 WPS。

**总体评价：方向正确、完成度较高，但当前不能直接交付。** 界面是完整可用的中文桌面应用，常用的“看、转、删、拼、批注、水印、签名、导出”都有，视觉与中文排版质量好，打包也能跑；但 D1 让“打开现成 PDF 改完保存”这一最常用路径直接失败，D2/D3 分别带来误删批注和静默水印失效，必须修复后才能满足“替代 WPS 做基础编辑”的预期。

**做得好的地方：**
1. 功能面覆盖广且对应 WPS 基础能力：页面管理（旋转/删除/复制/移动/拖拽重排/拆分/合并/插入）、批注（文字框、高亮、手绘、形状、便签、图片/电子签名）、文字与图片水印、查找、导出图片、压缩、文档属性、撤销/重做（20 步上限、内存上限保护）。
2. 中文化与视觉细节到位：全中文菜单/tooltip/提示/对话框，界面与 PDF 中文渲染、字体选择（微软雅黑等）、旋转水印、表格与正文排版均无乱码；无 emoji 依赖。
3. 核心层与 UI 分层清晰，异常类型明确（`PdfOpenError/PdfPasswordRequired/PdfPasswordError/PdfPageRangeError` 等），错误对话框给的是可读中文原因与目标路径；另存为的原子写入（临时文件 + 替换）思路正确、失败清理干净。
4. 撤销采用内存快照，覆盖了所有编辑操作，撤销后状态与批注内容还原干净；测试中覆盖了栈深、redo 清空、删到 0 页拒绝等边界。
5. 打包产物可独立在真实桌面启动并打开带参数的 PDF；对不存在路径不崩溃、不刷错误日志。

**最需要改的 3 个问题（按优先级）：**
1. **D1（Blocker）保存覆盖已打开文件必失败**：这是用户从 WPS 迁移过来的第一动作（打开旧 PDF → 改 → Ctrl+S）。必须修复并回归“保存后原文件更新 + 加密保留 + 无 tmp 残留”，否则所有编辑成果只能靠“另存为”保留。
2. **D2（Critical）删除批注后旧 xref 重编号导致误删其它批注**：批注面板连续删除会删错对象且没有提示，属于静默数据错误；建议核心层做删除前校验并让面板刷新 xref 缓存，同时评估快照 GC 策略（`garbage=3` 会重编号）。
3. **D3（Major）图片水印在“插图 → 删除批注 → 加水印”后不显示**：用户会以为水印已加上（返回成功、无报错），但导出/打印出来没有水印，属于“看起来成功其实失败”的隐蔽错误；建议规避 ICC 依赖并在修复后加像素级回归。

（其次建议顺手修：D4 拆分对话框“每 N 页”模式不可选、D5 状态栏操作反馈被覆盖、D6 移动后选中不跟随/多选被清、D7 欢迎页无法新建空白文档。）

---

## 10. 路由判定

- **Send To: Engineer（Alex）**：D1–D7 共 7 项均为源码缺陷（全部有可复现的失败用例与明确文件/行号），我方测试代码自身问题已全部自修（见第 3 节末），不占用 Engineer 时间。
- 无“Send To: QA（self）”遗留项；无“NoOne”项（并非全部通过）。
- 修复后建议只重跑受影响的 9 个失败用例 + 全量 `tests/` 回归一次；按既定流程不计第三轮。

---

## 11. 复现命令

```bat
cd pdf_editor
.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py -q

:: 仅看缺陷相关用例
.venv\Scripts\python.exe -m pytest ^
  "tests/test_core.py::TestSave::test_save_over_opened_file_updates_original" ^
  "tests/test_core.py::TestAnnotations::test_delete_stale_xref_must_not_delete_other_annotation" ^
  "tests/test_core.py::TestWatermark::test_image_watermark_after_annotation_delete_still_visible" ^
  "tests/test_gui.py::TestGuiDialogsAndFiles::test_save_over_opened_file_via_window" ^
  "tests/test_gui.py::TestGuiAnnotationPanel::test_annotation_panel_delete_twice_consecutively" ^
  "tests/test_gui.py::TestWelcomeAndInitialState::test_new_document_should_be_available_without_open_document" ^
  "tests/test_gui.py::TestGuiPageManagement::test_move_keeps_selection_on_moved_pages" ^
  "tests/test_gui.py::TestGuiDialogsAndFiles::test_split_dialog_switching_to_every_mode" ^
  "tests/test_gui.py::TestGuiDialogsAndFiles::test_status_bar_operation_feedback_not_overwritten" -q
```

本次全量运行结果：`9 failed, 166 passed in 43.14s`。

---

## 12. 第 2 轮回归（工程师修复 D1–D7 之后）

- 工程师完成 D1–D7 修复并重新打包后，QA 独立完成第 2 轮回归（未采信工程师自述，全部亲自运行与核查）：
  - 第 1 轮 175 项用例（test_core 108 / test_gui 62 / test_exe 5）**全部通过**（40.28s）；其中原 9 个失败用例单独重跑 **9 passed**；
  - 新增 `tests/test_regression.py` 49 项深挖回归用例：**48 通过 + 1 xfailed**（该 xfail 用于记录第 2 轮新发现的次要问题 D8）；
  - 合计 **224 项，223 通过，0 失败，1 xfailed，54.90s**。
- D1–D7 逐项回归结论：**全部通过**（详见 `REGRESSION_REPORT.md` 第 4 节）。
- 第 2 轮新发现问题（均 Minor，归属 Engineer，不阻塞交付）：
  - D8：被边界挡住的页面移动仍会标脏文档、压入撤销栈、清空重做栈并提示“已上移/下移页面”；
  - D9：保存目录无法创建时核心层抛 `PermissionError` 而非 `PdfError`（GUI 有兜底，不崩溃）。
- QA 自修：`tests/helpers.py::mean_abs_diff` 抽样混叠（原按字节步长抽样只采 R 通道，对默认水印色假阴性 0.0），已改为按像素对齐累加三通道，并以原阈值重跑全部用例通过；另有 3 处新增用例自身的笔误已修正。
- exe 复验：`dist/PDF编辑器/PDF编辑器.exe` 4,029,179 字节，`tests/test_exe.py` 5/5 通过（带 sample_zh.pdf 启动、窗口标题、存活、无错误日志）。
- 视觉复验：通过，未发现新错位/截断/乱码；批注面板最小高度已增至 170px、属性对话框长路径支持折行与复制。
- **最终路由判定：NoOne（通过，建议交付用户）**。D8/D9 作为已知 Minor 问题记录，是否顺手修由主理人决定；若修 D8，需同步移除其 `xfail(strict=True)` 标记。

完整内容见 `pdf_editor/docs/REGRESSION_REPORT.md`。

---

## 13. 第 3 轮（最终回归）摘要

- 工程师修复 D8、D9 并引入“保存点（`_save_marker`）”语义后，QA 独立复核：
  - 全量 **235 项全部通过（235 passed，0 failed，0 xfailed，0 skipped，53.40s）**：第 1 轮 175 + 第 2 轮 49 + 本轮新增保存点用例 11；`test_regression.py` 现 60 项。
  - D8（边界移动空操作）与 D9（保存失败异常契约）均验证通过；D8 用例已按约定解除 `xfail(strict=True)`，D9 用例收紧为必须 `PdfError`。
  - 保存点语义在打开/保存/撤销/重做/撤销栈裁剪/保存点被挤出历史/保存失败/另存为/加密/GUI 星号等 11 个场景下行为正确。
  - **新发现 D10（Major，归属 Engineer）**：撤销栈满 20 步时一次失败的编辑会打乱 `_save_marker`（`document.py` 的 `edit()` 异常路径恢复了调整前的标记），之后撤销/重做过程中脏标记错位，可能出现“内容与磁盘不一致却无 `*`”（关闭不提示保存）。详见 `REGRESSION_REPORT.md` 第 4 节 D10（含复现脚本与修复建议）。
  - exe 复验：`dist/PDF编辑器/PDF编辑器.exe` 4,030,132 字节（18:54:49），`test_exe.py` 5/5 通过；视觉抽查无新增问题。
- **最终路由判定：Send To: Engineer（仅 D10 一项，定点修复约 5-10 行）；修复后即可交付；当前构建不建议直接交付用户（或由主理人明确接受该边界风险）。**

---

## 14. 第 4 轮（D10 收尾回归 / 最终交付基线）摘要

- 工程师修复 D10（`core/document.py`：`_push_undo` 返回实际丢弃快照数，新增 `_rollback_marker()`，异常回滚时按丢弃数前移保存点标记）并重新打包后，QA 独立完成收尾回归：
  - 全量 **254 项全部通过（254 passed，0 failed，0 xfailed，0 skipped，60.06s）**：test_core 108 + test_gui 62 + test_exe 5 + test_regression 79（原 60 + 本轮新增 D10 用例 19）；`test_regression.py` 单独运行 79 passed（14.05s）。
  - 新增 `TestD10StackFullFailedEditRegression`（19 项）：`_rollback_marker` 规则表 9 组、栈满+失败后的深度/内容/撤销重做、场景 A（撤销到底 1 条便签 → `is_dirty=True`）、场景 B（撤销 5 步到 15 条便签 → `is_dirty=False`，并核对磁盘内容）、整条撤销/重做链逐状态核对 `is_dirty == (便签数 != 保存时便签数)`、栈未满不回归、未编辑文档不回归、保存点之下失败不可再干净、`new_blank`、加密文档、GUI 可达路径（空文字水印失败后撤销到底标题星号仍在）。
  - 用例有效性已用变异探测确认（仅在 `tests/_tmp` 临时脚本里把 `_rollback_marker` 伪造成修复前行为，未改源码）：旧行为下场景 A 出现 `is_dirty=False`（1 条便签 vs 磁盘 0 条）、场景 B 在 depth 15/14 两处脏标记与内容相反；修复后不再出现。
  - `tests/` 除 QA 本轮在 `test_regression.py` 追加 D10 用例与文件头说明外无改动；源码仅 `document.py` 变更（`ui/main_window.py` 未变），core 无 PySide6、无测试感知代码。
  - exe 复验：`dist/PDF编辑器/PDF编辑器.exe` 4,030,918 字节（19:12:47 构建，工程师确认为最终版），`test_exe.py` 5/5 通过；视觉抽查 19:10 重新生成的截图与 exe 启动图无新增问题。
  - 记录在案的非阻塞观察（非本轮回归、不改变路由）：失败编辑会清空重做栈；栈满时失败编辑仍丢弃最旧快照（深度 20→19，但标记已同步，不再误报）。
- **本轮新增缺陷 0 个（Blocker 0 / Critical 0 / Major 0 / Minor 0）；D1–D10 全部关闭。最终路由判定：NoOne（全绿，可以交付）。**
- 交付基线：`254 passed in 60.06s`（0 failed / 0 xfailed / 0 skipped）；可执行文件 `dist/PDF编辑器/PDF编辑器.exe` 4,030,918 字节（19:12:47）。完整细节见 `pdf_editor/docs/REGRESSION_REPORT.md` 第 4 轮章节。
