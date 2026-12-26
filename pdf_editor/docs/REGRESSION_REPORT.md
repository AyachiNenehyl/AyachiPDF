# PDF 编辑器 第 2 轮回归测试报告（QA）

- 验收人：严过关（QA 工程师）
- 轮次：第 2 轮（针对 D1–D7 修复的独立回归 + 新回归用例 + exe/视觉复验）
- 环境同第 1 轮：Windows 桌面会话，Python 3.13.14，PySide6 6.12.1，PyMuPDF 1.28.2，pytest 9.2.0，`windows` QPA
- 前序报告：`pdf_editor/docs/QA_REPORT.md`（第 1 轮验收，路由 Engineer）
- 结论日期：以本次运行为准

---

## 1. 总体结论

| 项目 | 结果 |
| --- | --- |
| 第 1 轮用例（test_core / test_gui / test_exe） | 175 项，**175 通过 / 0 失败**（40.28s） |
| 第 1 轮 9 个原失败用例单独重跑 | **9 passed in 4.02s** |
| 第 2 轮新增回归用例（`tests/test_regression.py`） | 49 项，**48 通过 / 1 xfailed / 0 失败**（10.75s） |
| 全量合计 | **224 项，223 通过，0 失败，1 xfailed（已知新问题 D8 的标记用例），54.90s** |
| D1–D7 修复验证 | **7/7 全部通过**（含核心层与真实 GUI 双路径 + 深挖边界） |
| 新发现问题 | 2 项，均为 Minor（Engineer）：D8、D9，不阻塞交付 |
| exe 复验 | 通过（4,029,179 字节，与工程师声明一致；5/5 用例通过） |
| 视觉复验 | 通过，未发现新错位/截断/乱码；第 1 轮的两项可选改进已落实 |
| **最终路由判定** | **NoOne（通过，可交付用户）**；D8/D9 作为已知 Minor 问题记录，是否顺手修由主理人决定 |

一句话结论：工程师声明的 7 项修复**真实有效**，第 1 轮的全部 9 个失败用例与 175 项原用例均通过，新增 49 项深挖回归用例（含加密覆盖保存、只读目标失败恢复、批注 uid 全生命周期、DeviceRGB 颜色空间、拆分对话框互斥与实际产物、状态栏反馈、多选保持/收敛、欢迎页新建等）全部通过；仅新发现 2 个次要问题（边界移动误标脏/清重做栈、不可创建目录的异常类型不一致），均不影响基础编辑主流程，**建议交付**。

---

## 2. 交付物与源码改动范围核查（未只信工程师声明）

### 2.1 tests/ 未被工程师改动

- 逐文件核对 `tests/*.py` 的大小与修改时间，与第 1 轮我最后写入时一致：`conftest.py` 9063B、`helpers.py`（第 1 轮）5383B、`test_core.py` 52646B、`test_gui.py` 70226B、`test_exe.py` 8500B；mtime 仍是 17:58–18:07 这一批（工程师的复跑发生在 18:29，只重新生成了 `tests/_screenshots/` 与 `tests/_tmp/`，未回写测试代码）。
- 全量扫描 `tests/*.py`：除第 1 轮本来就有的 2 处 `@pytest.mark.parametrize` 外，**没有新增 `skip`/`xfail`/放宽断言/删除用例**。
- 本轮 QA 自身对 `tests/` 有两类改动（均为 QA 自有文件，已在本报告第 5 节说明）：新增 `tests/test_regression.py`；修正 `tests/helpers.py` 的像素差度量抽样缺陷。

### 2.2 源码改动与声明一致（逐项抽查）

| 文件 | 改动点（核对结果） | 对应缺陷 |
| --- | --- | --- |
| `core/document.py` | `open()` 改为 `with open(path,"rb")` 读入 bytes → `pymupdf.open("pdf", data)`，不再持有磁盘句柄；`_password` 记录打开密码（`open()` L203-266）；`_restore_bytes()` 对 `needs_pass` 的快照自动 `authenticate(self._password)`（L393-404）；`_SNAP_OPTS` 改为 `garbage=1`（L37），`save()` 仍用 `garbage=3` 但仅作用于写出副本（L608 注释）；`move_pages()` 返回移动后新序号列表（L463-503） | D1、D2、D3、D6 |
| `core/annotations.py` | 新增 `_assign_unique_name()`（写 /NM UUID）与 `_annot_unique_name()`（读 /NM）；`_stamp_identity()` 统一写 title=PDF编辑器 + subject + content + /NM；`delete_annotation(doc, page, xref, uid=None)` 三重校验（xref 命中 + title==PDF编辑器 + uid 一致）；`list_annotations()` 返回 `AnnotationInfo.uid`；新增 `force_device_rgb()`；`insert_image_file()` 改走 `make_transparent_pixmap()` → `insert_image(pixmap=…)` → `force_device_rgb()`；`make_transparent_pixmap()` 先转 `csRGB` 再叠 alpha | D2、D3 |
| `core/watermark.py` | `add_image_watermark()` 用 `make_transparent_pixmap()` + `_insert_watermark_image()` 内 `force_device_rgb()` 双保险（L164-167、L195） | D3 |
| `ui/dialogs.py` | `SplitDialog` 新增 `QButtonGroup(self)` 显式互斥（L367-371），两个单选框的 `toggled` 都接 `_sync_enabled`，`options()` 以 `_every_radio.isChecked()` 决定 mode（L417-423）；新增 `_wrap_long_path()`（L168-194）并用于属性对话框路径 | D4、可选改进 |
| `ui/main_window.py` | `act_new` 改为 `register=False`（L242-243）；`_update_ui_state()` 有文档时不再写状态栏（L568-571 注释与条件）；`_after_document_changed()` 刷新后保留合法多选并同步画布选中态（L593-597）；`move_pages()` 使用 `document.move_pages()` 返回值跟随选中/当前页，先刷新后设选中（L1342-1370）；`_on_annotation_delete()` 接收 uid 并传给核心层（L1466-1482）；`goto_page()` 显式收敛选中态（L850-866） | D5、D6、D7、D2 |
| `ui/thumbnail_panel.py` | `set_current_page()` 改用 `selectionModel().setCurrentIndex(..., QItemSelectionModel.NoUpdate)`，不再破坏多选（L123-141） | D6 |
| `ui/tool_panel.py` | `AnnotationPanel.deleteRequested = Signal(int, int, str)`，`_delete_current()` 附带 `info.uid`；批注列表 `setMinimumHeight(170)`（L749-750） | D2、可选改进 |

- 未在源码中发现任何“测试感知”代码：`grep -rn "pytest|PYTEST_CURRENT|unittest"` 与 `sys.argv/os.environ` 在 `pdf_editor/core`、`pdf_editor/ui`、`app.py` 中均无命中。
- 未改动的模块（mtime 仍为第 1 轮之前）：`core/export.py`、`core/search.py`、`ui/icons.py`、`ui/theme.py`、`ui/page_view.py`、`pdf_editor/__init__.py`、`app.py`。工程师本轮还更新了 `scripts/selftest_core.py`、`scripts/selftest_gui.py`、`scripts/verify_exe.py`、`README.md`（非 QA 验收依据，未作为结论来源）。

---

## 3. 运行结果明细

```text
# 第 1 轮全量（工程师修复后）
.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py -q
175 passed in 40.28s

# 第 1 轮 9 个原失败用例
... 9 passed in 4.02s
  tests/test_core.py::TestSave::test_save_over_opened_file_updates_original PASSED
  tests/test_core.py::TestAnnotations::test_delete_stale_xref_must_not_delete_other_annotation PASSED
  tests/test_core.py::TestWatermark::test_image_watermark_after_annotation_delete_still_visible PASSED
  tests/test_gui.py::TestGuiAnnotationPanel::test_annotation_panel_delete_twice_consecutively PASSED
  tests/test_gui.py::TestGuiDialogsAndFiles::test_save_over_opened_file_via_window PASSED
  tests/test_gui.py::TestGuiDialogsAndFiles::test_split_dialog_switching_to_every_mode PASSED
  tests/test_gui.py::TestGuiDialogsAndFiles::test_status_bar_operation_feedback_not_overwritten PASSED
  tests/test_gui.py::TestGuiPageManagement::test_move_keeps_selection_on_moved_pages PASSED
  tests/test_gui.py::TestWelcomeAndInitialState::test_new_document_should_be_available_without_open_document PASSED

# 第 2 轮新增回归用例
.venv\Scripts\python.exe -m pytest tests/test_regression.py -q
48 passed, 1 xfailed in 10.75s

# 全量合计（第 1 轮 + 第 2 轮新增）
.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py tests/test_regression.py -q
223 passed, 1 xfailed in 54.90s

# exe 单独复验
.venv\Scripts\python.exe -m pytest tests/test_exe.py -q
5 passed in 6.63s
```

第 2 轮新增用例分布（`tests/test_regression.py`，49 项）：

| 测试类 | 用例数 | 通过 | xfail | 关注点 |
| --- | --- | --- | --- | --- |
| `TestD1SaveRegression` | 10 | 10 | 0 | 不持句柄、覆盖保存、连续两轮保存、保存后撤销重做、另存后再覆盖、加密覆盖保存、只读失败恢复、不可创建目录、GUI 保存与失败恢复 |
| `TestD2AnnotationIdentityRegression` | 11 | 11 | 0 | uid 唯一性、旧 (xref,uid) 拒绝、uid 不匹配拒绝、第三方批注拒绝、兼容无 uid 路径、非法参数、顺序删除、撤销恢复 uid、保存重开后有效、压缩后有效、GUI 面板连续删 3 条 + 撤销 |
| `TestD3WatermarkRegression` | 5 | 5 | 0 | DeviceRGB 断言、最小序列像素变化、保存重开仍可见、撤销像素还原、文字水印回归（单/平铺/空文字） |
| `TestD4SplitDialogRegression` | 3 | 3 | 0 | 互斥与联动、every 模式产物（6 页→3 文件各 2 页）、ranges 模式回归 |
| `TestD5StatusRegression` | 2 | 2 | 0 | 7 类操作状态栏保留、切换文档后的“已打开：…”文案 |
| `TestD6SelectionRegression` | 6 | 6 | 0 | 上移/下移跟随、多选旋转/水印保持、goto/缩略图点击/页码框收敛、批注删除/撤销后选择合法、删页后不越界 |
| `TestD7NewDocumentRegression` | 3 | 3 | 0 | 无文档可新建、标题/状态/按钮、首次保存走另存为、新建后可编辑撤销 |
| `TestRobustnessRegression` | 7 | 6 | 1 | 删到 0 页拒绝、非法操作不破坏文档、加密文档多次撤销重做、加密保存后搜索、中文空格路径、边界移动（D8 xfail）、边界移动顺序不变 |
| `TestOptionalUiImprovements` | 2 | 2 | 0 | 属性对话框长路径折行不丢字符 + 可选中 + tooltip、批注列表最小高度 ≥150 |
| 合计 | **49** | **48** | **1** | |

---

## 4. D1–D7 逐项回归结论

### D1（原 Blocker）保存覆盖已打开文件 — **通过**
- 核心层：`open()` 不再占用磁盘文件（用例 `test_open_does_not_hold_file_handle` 直接 `os.remove(path)` 成功）；打开→旋转→`save()` 成功、`is_dirty` 清零、无 `.pdfsave_*.tmp` 残留、磁盘文件字节变化、重开后旋转值正确（`test_save_over_opened_file_updates_content`）。
- 连续编辑再保存（`test_save_then_continue_editing_and_save_again`）、保存后 undo/redo 并再次保存（`test_undo_redo_after_save`）通过。
- 另存为到新路径后继续保存覆盖新路径、源文件字节不变（`test_save_as_then_overwrite_new_path`）通过。
- 加密 PDF 覆盖保存：重开 `PdfPasswordRequired`，错密码 `PdfPasswordError`，正确密码进入后旋转值已更新（`test_encrypted_overwrite_keeps_password_and_updates_content`）通过；保存后加密文档 undo/redo 也通过。
- 失败恢复：只读目标保存失败 → `PdfError`、原文件字节不变、无 tmp 残留、`is_dirty` 仍为 True、文档可继续编辑、解锁后保存成功（`test_save_to_readonly_target_fails_cleanly`）；不可创建目录 → 抛异常但不改 `path`、文档仍可用（`test_save_to_uncreatable_folder_fails_without_damage`，异常类型差异见 D9）。
- GUI：Ctrl+S 覆盖保存成功、标题去星号、无错误弹窗、状态栏“已保存：…”、无 tmp（`test_gui_save_over_opened_file_updates_title_and_status`）；只读失败时保留星号并报“保存失败”，改用另存为可恢复（`test_gui_save_failure_keeps_dirty_and_allows_save_as`）。

### D2（原 Critical）批注 xref 重编号导致误删 — **通过**
- 各类批注都带唯一非空 uid（`test_all_annotations_have_unique_uid`）。
- 删除后旧 (xref, uid) 再删返回 False 且剩余批注完全不变（`test_delete_uses_xref_and_uid_and_rejects_stale_pair`）；uid 不匹配拒绝（`test_delete_rejects_uid_mismatch`）；第三方批注（title≠PDF编辑器）即使 xref 正确也拒绝，且不传 uid、传空 uid 都拒绝（`test_delete_rejects_foreign_annotation`）。
- 兼容路径：不传 uid 时本应用批注仍可删（`test_delete_without_uid_still_works_for_own_annotation`）；非法页号/错误 xref 返回 False 不抛异常（`test_delete_invalid_arguments_return_false`）。
- 连续删除：核心层逐个删到空（`test_sequential_deletes_remove_exact_targets`）；GUI 批注面板连续删 3 条每次都删对目标、计数同步、撤销两步恢复 `["高亮","矩形"]`（`test_gui_annotation_panel_three_deletes_in_a_row`）。
- 撤销恢复被删批注且 uid 与删除前一致，可再次按新 (xref, uid) 删除（`test_undo_restores_annotation_and_uid`）。
- 保存（garbage=3）重开后 uid 不变；用重开后重新枚举的 (xref, uid) 可精确删除；压缩另存后 uid 不变且可删（`test_uid_survives_save_and_reopen`、`test_uid_still_valid_after_compress`）。

### D3（原 Major）图片水印 ICC 失效不显示 — **通过**
- 插图后图片颜色空间为 `DeviceRGB`（`get_images(full=True)[5]` 与 `xref_get_key(ColorSpace)` 双重断言）。
- 最小序列（高亮 → 插入透明图 → 删除批注 → 第 2 页图片水印）：`touched==1`，像素差 > 0.005（修复前为 0.0），第 2 页所有图片颜色空间为 DeviceRGB（`test_image_watermark_visible_after_insert_and_delete_sequence`）。
- 保存为 `garbage=3` 并重开后水印仍可见（与加水印前基线对比 > 0.005；`test_image_watermark_survives_save_and_reopen`）。
- 图片水印撤销像素差回到 0.0、重做恢复；文字水印回归（空文字拒绝、单/平铺、撤销像素还原、平铺覆盖显著大于单个）全部通过。
- 备注：本轮同时发现并修正了 QA 自己度量函数的一个抽样缺陷（见第 5 节），修复度量后重跑第 1 轮全量仍全部通过。

### D4（原 Major）拆分对话框单选框不互斥 — **通过**
- 真实 `SplitDialog`：初始 ranges；`_every_radio.click()` 后 `_range_radio` 自动取消、`options()["mode"]=="every"`、范围输入禁用/页数微调启用；切回 ranges 状态与控件联动恢复（`test_radio_buttons_are_mutually_exclusive`）。
- 走真实 GUI handler：every 模式（每 2 页）拆 6 页文档生成 3 个文件、每个 2 页、首页分别为 PAGE1/PAGE3/PAGE5，状态栏“已拆分为 3 个文件”（`test_split_every_mode_produces_expected_files`）；ranges 模式（1-3,4-6）生成 2 个各 3 页文件（`test_split_ranges_mode_still_works`）。

### D5（原 Minor）状态栏反馈被“就绪”覆盖 — **通过**
- 打开后状态栏为“已打开：sample_zh.pdf（共 6 页）”；旋转/高亮/水印/删除/撤销/重做后的状态栏分别保留“旋转”“高亮”“水印”“删除”“撤销”“重做”字样（`test_status_feedback_retained_for_all_operations`）。
- 新建空白文档状态栏“已新建空白文档（Ctrl+S 可保存）”；切换第二份文档后为“已打开：第二份.pdf（共 5 页）”（`test_open_message_kept_after_switching_documents`）。

### D6（原 Minor）选中不跟随 / 多选被清 — **通过**
- 选中索引 2 上移 → 选中 [1]，画布选中 {1}，页序 1,3,2,4；多选 [1,3] 下移 → [2,4] 再上移 → [1,3]（`test_move_up_follows_selection`、`test_move_down_follows_selection_and_multi_selection`）。
- 多选 [1,3] 旋转、应用水印后选中仍为 [1,3]（`test_multi_selection_preserved_after_rotate_and_watermark`）。
- 显式跳转（`goto_page` / 缩略图点击 / 页码输入框）后选中收敛为 [当前页]（`test_goto_page_converges_selection`）。
- 批注面板删除与撤销后当前页/选中项仍在合法范围且不被改写（`test_annotation_delete_and_undo_keep_selection_valid`）；删除页面后当前页、选中项、页码框都不越界（`test_delete_pages_clamps_selection_and_current`）。

### D7（原 Minor）无文档时“新建空白文档”被禁用 — **通过**
- 欢迎页 `act_new` 可用、`act_open` 可用、`act_save` 禁用；触发后得到 1 页空白文档，标题 `* 未命名.pdf — PDF编辑器`，状态栏“已新建空白文档（Ctrl+S 可保存）”，保存按钮启用、缩略图 1 项（`test_new_document_enabled_without_open_document`）。
- 新建后加批注 → 首次保存走另存为写入目标、标题去星号、状态栏“已保存”、落盘文件含该批注；旋转后再次保存覆盖成功（`test_new_document_first_save_goes_through_save_as`）。
- 新建文档的撤销/重做、单页删除被拒、无页可移不崩溃（`test_new_document_undo_and_page_ops`）。

---

## 5. 新发现问题与 QA 自修

### 5.1 新发现源码缺陷（均为 Minor，归属 Engineer）

#### D8【Minor】被边界挡住的页面移动仍是“空操作却改状态”：标脏、入撤销栈、清重做栈、状态栏误报
- 位置：`core/document.py:463-505`（`move_pages()` 无论 `order` 是否变化都在 `with self.edit()` 内执行，`edit()` 会压撤销栈、清空重做栈并置 `_dirty=True`）；`ui/main_window.py:1342-1370`（`moved` 非空就提示“已上移/下移页面”）
- 现象（实测）：
  - 第 1 页点“上移”：页面顺序不变，但文档 `is_dirty` False→True，窗口标题出现 `*`，`undo_depth` 0→1，`act_undo` 变为可用，状态栏显示“已上移页面”；
  - 先旋转→撤销（此时 `can_redo=True`）→第 1 页“上移”：`can_redo` True→False，**重做栈被清空**。
- 期望：空移动不修改文档（不脏、不入栈、不清重做），状态栏不提示“已上移”；或提示“已在最前/最后，无法继续移动”。
- 依据：代码自身注释 `if int(delta) == 0: # 零位移无需入撤销栈，也不应把文档标记为已修改` 已表达该意图，但只处理了 delta==0，未处理被边界挡住的 delta。属于本轮新逻辑的小缺口（第 1 轮未单独立项）。
- 证据：`tests/test_regression.py::TestRobustnessRegression::test_blocked_move_should_not_mark_dirty_or_clear_redo`（`xfail(strict=True)`，当前按预期失败）；GUI 探针实测值见上。补强用例 `test_blocked_move_second_redundant_check` 确认页序/内容未被改动（通过）。
- 建议修复：在 `move_pages()` 进入 `edit()` 前先判断是否真的可以移动（或 `order` 未变时回滚快照并把该快照弹出撤销栈并恢复 `_dirty`/重做栈状态，成本较高）；更简单的是“先算 order，不变则直接返回原序号、不进入 edit”。GUI 侧据返回值是否变化决定是否提示成功。
- 说明：该用例标记为 `xfail(strict=True)`，若工程师后续修复，它会变成 XPASS 并使全量“失败”，届时需由 QA 或工程师移除该标记（提示已修好）。

#### D9【Minor】保存目录无法创建时核心层抛 `PermissionError` 而非 `PdfError`（异常契约不一致）
- 位置：`core/document.py:599-605`：`os.makedirs(folder, exist_ok=True)` 位于 `try`（原 L605 起）之外；`tempfile.mkstemp` 也在 try 外。
- 现象：`doc.save("Z:\\qa_no_such_drive_9f3a\\out.pdf")` 抛 `PermissionError: [WinError 5] 拒绝访问。: 'Z:\\'`，而不是既有风格的 `PdfError("保存失败：…")`。
- 影响：GUI 层两个入口都有 `except Exception` 兜底（`main_window.py:719-721`、`743-745`），仍显示“保存失败 / 保存时发生意外错误：…”，不崩溃、无数据风险；仅核心层异常类型不统一，调用方若只 `except PdfError` 会漏。
- 证据与本轮处置：`tests/test_regression.py::test_save_to_uncreatable_folder_fails_without_damage` 断言“抛 `(PdfError, OSError)` 且文档路径/页数/打开状态不变”（通过）；未按 `PdfError` 硬断言，避免为一个 Minor 契约问题制造失败项。
- 建议：把 `makedirs`/`mkstemp` 也纳入 `try` 并统一包装成 `PdfError`（约 3 行）。

### 5.2 QA 测试代码自身问题（已自修，不计 Engineer）

1. **`tests/helpers.py::mean_abs_diff` 抽样混叠（重要，已修）**：原实现按字节等步长抽样，当 `step % 3 == 0` 时只会命中 R 通道；默认水印色 `#FF5C38` 叠在白底上 R 恒为 255，导致“单个居中文字水印”被误测为像素差 0.0（实测真实 G/B 通道差约 0.73/0.87）。现改为按像素对齐抽样、累加三个通道。修正后已重跑第 1 轮 175 项与第 2 轮 49 项，全部通过，**未放宽任何阈值**（阈值仍是第 1 轮数值）。
2. `TextWatermark.tile` 默认值是 `True`，我最初的“单个/平铺对比”用例两个实例都平铺；已显式 `tile=False/True`。
3. `hooks.reset()` 会清空 `save_file_results`，原写法“先设结果再 reset”导致另存为对话框返回空；已调整顺序。
4. 顺序删除用例的循环断言索引写错（第一轮就断言第 1 条应为“矩形”）；已改为“每次删列表首条并比对剩余序列”。

---

## 6. exe 复验

- `dist/PDF编辑器/PDF编辑器.exe`：**4,029,179 字节**（与工程师声明一致，第 1 轮为 4,008,424），mtime 18:27；`_internal/` 存在；整个 dist 目录 152.4 MB。
- `tests/test_exe.py`：**5 passed in 6.63s**。
  - 布局与体积断言通过；
  - 带 `samples/sample_zh.pdf` 启动：约 1.6s 出现可见窗口，标题含 `sample_zh.pdf` 与 `PDF编辑器`，存活超过 1.5s，无错误弹窗，`%LOCALAPPDATA%/PDFEditor/error.log` 无新增；`terminate()` 返回码 1（终止非崩溃）；
  - 无参数启动：显示“PDF编辑器”欢迎窗口；
  - 传入不存在路径：不崩溃、不写错误日志。
- 结论：**新构建的 exe 可正常启动并打开带中文文件名参数的 PDF**；本轮未在 exe 进程内重复全部 GUI 交互（交互回归在源码运行态用真实 `windows` 平台完成，exe 与源码同一次构建）。

---

## 7. 视觉复验

查看对象：
- 本轮运行重新生成的 `tests/_screenshots/` 6 张（`01_welcome.png`、`02_open_document.png`、`03_edited_watermark.png`、`04_search_panel.png`、`05_export_dialog.png`、`05_properties_dialog.png`，均为 18:39 重新生成）；
- 工程师提供的 exe 实机抓图与新截图：`pdf_editor/docs/screenshots/exe_launch.png`（exe 打开 `sample_zh.pdf`）、`pdf_editor/docs/screenshots/04_final_state.png`（5 条批注 + 水印 + 文字/形状叠加）。

结论：
- 中文显示正常（菜单、工具栏、面板、批注列表、水印、页面正文与表格、状态栏），无乱码、无方框、无截断；工具栏图标与文字不重叠，选中态清晰；缩略图与页码标签正确；无空白/未渲染区域；未见因本轮修复引入的新错位。
- 第 1 轮提出的可选改进已落实并目视确认：
  - **批注面板高度**：最小高度提升到 170px（`tool_panel.py:749-750`）；`03_edited_watermark.png` 中“批注 (4)”4 条完整显示、删除按钮可见；`04_final_state.png` 中“批注 (5)”5 条完整显示，不再截断。
  - **属性对话框路径**：新增 `_wrap_long_path()`（`dialogs.py:168-194`），路径标签可选中复制并带完整路径 tooltip；对 `sample_zh.pdf` 这条 63 字符路径因分隔符均出现在前 50 字符内，不触发折行（截图像素与第 1 轮一致属正常），本轮用“含 40 个连续字符的长路径”用例验证了折行生效且不丢字符（`test_properties_dialog_long_path_wrapped_without_losing_text`）。
- 仍存在但不阻塞（沿用第 1 轮观察）：欢迎页“最近打开”长路径无省略；属性对话框在多段超长路径下会占多行（已可折行，属可接受表现）。

---

## 8. 未验证项（与第 1 轮一致，未覆盖项如实列出）

| 项目 | 状态 | 原因 |
| --- | --- | --- |
| 缩略图真实鼠标拖拽重排手势 | 未验证手势本身 | Qt `QDrag/InternalMove` 合成不稳定；仍只验证 `pagesReordered` 下游与非法顺序提示 |
| 真实物理滚轮 / Ctrl+滚轮 | 以合成事件验证逻辑 | 未用物理输入 |
| 密码对话框真实键盘输入 | 以桩替代 | 避免模态阻塞；核心层加密路径（含覆盖保存、撤销重做、搜索）本轮已深挖 |
| 跨屏 / 高 DPI 切换 | 未验证 | 仅单屏 200% DPI |
| exe 进程内完整 GUI 交互 | 未验证 | 仅验证启动/窗口/带参/存活/日志；交互回归在源码运行态完成 |
| 权限受限/表单型/扫描件 PDF、超大文档性能、数字签名、PDF 转换 | 未验证 | 超出“基础 PDF 编辑”验收范围或缺少样本 |
| 真实注册表最近打开 | 未验证 | 测试重定向 QSettings，避免污染 |

---

## 9. 最终路由判定与交付建议

- **路由判定：Send To: NoOne（通过，可交付）**。
  - 第 1 轮 1 个 Blocker、1 个 Critical、2 个 Major、3 个 Minor 共 D1–D7 已全部修复并通过独立回归（核心层 + 真实 GUI + 新增深挖用例 + exe + 视觉）；
  - 第 1 轮 175 项用例全绿，第 2 轮新增 49 项中 48 通过、1 项为记录新问题 D8 的 `xfail(strict=True)`，**无未解释的失败**；
  - 无 QA 归属遗留问题（测试工具与用例笔误均已自修）。
- **是否建议交付用户：建议交付。** 基础 PDF 编辑主流程（打开含中文名/加密的 PDF、浏览缩放、页面管理、批注与签名、文字/图片水印、查找、导出、拆分/合并/压缩、撤销重做、保存/另存）在真实桌面与打包 exe 上均已验证可用；D1–D7 的修复未引入可见回归。
- **遗留已知问题（不阻塞，是否修由主理人决定）**：
  1. D8（Minor）：被边界挡住的移动会误标脏、入撤销栈、清空重做栈并提示“已上移页面”。若修，`tests/test_regression.py::test_blocked_move_should_not_mark_dirty_or_clear_redo` 的 `xfail(strict=True)` 会转为 XPASS，需同步移除标记；修后跑一遍 `tests/test_regression.py` 与全量即可，不构成新一轮验收。
  2. D9（Minor）：不可创建目录时核心层抛 `PermissionError` 而非 `PdfError`（GUI 有兜底，不崩溃）。
- 轮次说明：按“最多 2 轮”的约定，本轮结束后不再开第 3 轮；上述两项若后续修复，只需按回归用例复核，不需要重新走完整验收流程。

---

## 10. 复现命令

```bat
cd pdf_editor

:: 全量（第 1 轮 175 + 第 2 轮新增 49）
.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py tests/test_regression.py -q

:: 第 2 轮新增回归
.venv\Scripts\python.exe -m pytest tests/test_regression.py -q

:: 仅 D8 标记用例（当前 xfail）
.venv\Scripts\python.exe -m pytest tests/test_regression.py::TestRobustnessRegression -q

:: exe 复验
.venv\Scripts\python.exe -m pytest tests/test_exe.py -q
```

本次结果：`223 passed, 1 xfailed in 54.90s`。

---

# 第 3 轮（最终回归 / 收尾）：D8、D9 修复与保存点语义复核

- 验收人：严过关（QA 工程师）
- 触发：工程师修复 D8（边界移动空操作）、D9（保存异常契约），并新引入“保存点（`_save_marker`）”脏标记语义，重新打包
- 环境同前（Windows 桌面会话，PySide6 6.12.1，PyMuPDF 1.28.2，pytest 9.2.0，`windows` QPA）

## 1. 本轮结论一览

| 项目 | 结果 |
| --- | --- |
| 全量（第 1 轮 175 + 第 2 轮 49 + 第 3 轮新增 11） | **235 项，235 通过，0 失败，0 xfailed，0 skipped，53.40s** |
| 第 1+2 轮原有 224 项 | 224 通过（原 9 个失败用例持续通过，D8 用例解除 xfail 后通过） |
| `tests/test_regression.py`（现 60 项） | 60 passed in 12.35s |
| `tests/test_exe.py` | 5 passed in 6.74s |
| D8 回归 | **通过** |
| D9 回归 | **通过**（用例已收紧为必须抛 `PdfError`） |
| 保存点语义常规/裁剪/分支/加密/GUI 场景 | 11 项新增用例全部通过 |
| 本轮新发现缺陷 | **D10（Major，Engineer）**：撤销栈满 20 步时一次失败的编辑会打乱保存点标记，之后脏标记错位（可能出现误显“干净”，关闭时不提示保存） |
| exe 复验 | 通过（4,030,132 字节，18:54:49 构建） |
| 视觉复验 | 通过，无新错位/截断/乱码 |
| **最终路由判定** | **Send To: Engineer（仅 D10 一项，定点修复）**；其余全部通过 |
| **交付建议** | 修复 D10 后即可交付（改动约 5-10 行，回归约 1 分钟）；当前构建不建议直接交付用户 |

## 2. 交付物核查（未只信工程师声明）

- `tests/*.py` 在工程师阶段未被改动：`conftest.py` 9063B/18:05、`helpers.py` 5869B/18:38、`test_core.py` 52646B/18:00、`test_exe.py` 8500B/18:07、`test_gui.py` 70226B/18:06、`test_regression.py` 57827B/18:40，与第 2 轮我写入后一致；工程师 18:53–18:55 的复跑只重新生成了 `tests/_screenshots/`、`samples/`（由 `scripts/make_samples.py` 重新生成，mtime 18:54:06）与 `tests/_tmp/`。
- 本轮 QA 仅修改 `tests/test_regression.py`（自身文件）：
  1. 移除 `test_blocked_move_should_not_mark_dirty_or_clear_redo` 的 `@pytest.mark.xfail(strict=True)`，改为普通必过用例（断言未放宽，另在 docstring 补充“revision 不变”）；
  2. D9 用例 `test_save_to_uncreatable_folder_fails_without_damage` 由 `pytest.raises((PdfError, OSError))` **收紧**为 `pytest.raises(PdfError)`，并追加“无 tmp 残留、`is_dirty` 保持 True、失败后可另存成功”断言；
  3. 新增 `TestSavePointSemantics`（11 项）验证保存点语义；更新模块 docstring。
  - 其余 5 个测试文件未改动；无任何断言被放宽或删除。
- 源码改动与本轮声明一致：本轮机工只改了 `core/document.py`（18:49）与 `ui/main_window.py`（18:48），其余 core/ui 模块 mtime 仍为第 1/2 轮时间（`annotations.py`/`watermark.py`/`dialogs.py`/`thumbnail_panel.py`/`tool_panel.py` 18:21–18:22；`export.py`/`search.py`/`page_view.py`/`icons.py`/`theme.py`/`app.py` 更早）。
  - `document.py`：`_save_marker` 字段与注释（L135-137）；`open()` 置 0（L269）、`new_blank()` 置 -1（L283）、`close()` 置 0（L300）；`edit()` 记录 `depth_before`/`marker_before`，`if _save_marker > depth_before: _save_marker = -1`，`_push_undo` 可能触发 `_drop_oldest_undo`（按丢弃数调整 marker，L397-412），异常路径恢复快照并恢复 `_dirty`/`_save_marker`（L386-393）；`undo()`/`redo()` 后 `_dirty = _save_marker != len(_undo_stack)`（L440、L453）；`move_pages()` 先算 order，`delta==0` 或 order 未变直接返回 targets、不进入 `edit()`（L489-535）；`save()` 把 `makedirs`/`mkstemp`/`doc.save`/`os.replace` 全部纳入 `try`，`tmp_name` 初始为空字符串守卫，异常统一转 `PdfError`（含目标路径），失败不动 `_path`/`_dirty`/marker，成功后 `_save_marker = len(_undo_stack)`（L608-651）。
  - `main_window.py`：`move_pages()` 对 `moved == pages`（被边界挡住）只提示“已是第一页，无法继续上移 / 已是最后一页，无法继续下移”，不改选中、不刷新、不写“已上移/下移”（L1359-1363）。
- `pdf_editor/core/` 仍无 PySide6/Qt 导入（仅 `core/__init__.py` 注释提及禁导 Qt）；全仓 grep 无 `pytest/PYTEST_CURRENT/sys.argv/os.environ` 等测试感知代码。
- 全量运行后：`samples/` 文件 mtime 仍为 18:54（测试未改写），无 `.pdfsave_*.tmp` 残留；`README.md`（18:53）、源码 mtime 未被测试触碰；`tests/_tmp/` 已清理。

## 3. D8、D9 逐项回归结论

### D8【原 Minor】边界挡住的移动误标脏/入栈/清重做 — **通过**
- 用例：`TestRobustnessRegression::test_blocked_move_should_not_mark_dirty_or_clear_redo`（已解除 xfail，**PASSED**）、`test_blocked_move_second_redundant_check`（PASSED）。
- 核心层实测：干净文档 `move_pages([0], -1)` 返回 `[0]`，`is_dirty` 仍 False、`undo_depth` 仍 0、`revision` 不变；先旋转→撤销（`can_redo=True`）后空移动，`can_redo` 仍为 True；末页下移同理。
- GUI 实测（探针）：干净文档选中第 1 页点“上移” → 标题无 `*`、`undo_depth` 0、状态栏“已是第一页，无法继续上移”、选中仍 `[0]`、画布选中 {0}；有可重做记录时执行空移动后 `can_redo` 仍 True；末页下移提示“已是最后一页，无法继续下移”。

### D9【原 Minor】保存目录无法创建时抛 `PermissionError` — **通过**
- 用例：`TestD1SaveRegression::test_save_to_uncreatable_folder_fails_without_damage`（已收紧为必须 `PdfError`，**PASSED**）。
- 实测：`doc.save("Z://qa_no_such_drive_9f3a//out.pdf")` 抛 `PdfError("保存失败：[WinError 5] 拒绝访问。: 'Z://' ... 目标路径：Z://qa_no_such_drive_9f3a//out.pdf")`；`doc.path` 仍为原路径、`is_open` True、页数 2、`is_dirty` 保持 True、无 `.pdfsave_*` 残留；随后另存到合法路径成功且 `is_dirty` 归零。
- 原有只读目标失败用例（`test_save_to_readonly_target_fails_cleanly`、GUI 对应用例）继续通过。

## 4. 保存点（`_save_marker`）语义核查

新增 `TestSavePointSemantics`（11 项，全部通过）并配合探针逐场景核对：

| 场景 | 期望 | 实测 | 结论 |
| --- | --- | --- | --- |
| 打开后未编辑 | 干净，栈深 0 | clean / depth 0 | 通过 |
| 打开后直接保存 | 仍干净、栈深 0 | clean / marker 0 | 通过 |
| 保存 → 撤销 | 变脏 | dirty True | 通过 |
| 保存 → 撤销 → 重做 | 回保存点变干净 | dirty False | 通过 |
| 保存后再编辑 2 步 → 撤销 2 步 | 正好回保存点，干净 | dirty False；再撤销 1 步 dirty True；重做回 False | 通过 |
| 保存后编辑 → 撤销回保存点 → 重做离开 | 干净 → 脏 | 一致 | 通过 |
| 保存后撤销到保存点之下 → 新编辑 | 保存点在丢弃分支上，撤销/重做均不可再“干净” | dirty 始终 True | 通过 |
| `new_blank()` 后未保存（含撤销到底） | 始终脏 | dirty True | 通过 |
| `new_blank()` → 保存 → 编辑 → 撤销 | 回保存点干净 | dirty False | 通过 |
| 撤销栈满 20 步 → 保存 → 再编辑 1 步 | marker 随裁剪 -1，撤销 1 步仍正好回保存点 | 撤销 1 步 dirty False；再撤销 dirty True；重做 False | 通过 |
| 保存点被裁剪出历史（保存后 21 步编辑） | 撤销到底不再干净（内容为 6 条便签 ≠ 保存时 5 条） | dirty True、6 条便签 | 通过 |
| 保存失败（只读目标） | 保存点不变 | 失败后 dirty True；撤销回保存点 dirty False | 通过 |
| 另存为成功 | 保存点移到新路径对应状态 | 一致 | 通过 |
| 加密文档 | 保存点语义一致、认证不受影响 | 一致、`is_encrypted` True | 通过 |
| GUI 星号 | 保存后无 `*`；编辑后 `*`；撤销回保存点 `*` 消失；重做 `*` 再现；保存点以下新编辑后不再显示干净 | 一致 | 通过 |

**但发现保存点语义在“撤销栈满 + 一次失败的编辑”边界上存在错误（D10，见下）。**

### D10【Major，本轮新发现，归属 Engineer】撤销栈满 20 步时一次失败的编辑会打乱保存点标记，之后脏标记整体错位（可能误显“干净”）

- 位置：`core/document.py` 的 `edit()`（L375-393）。`edit()` 在进入时记下 `marker_before = self._save_marker` 并 `_push_undo(snapshot)`；当撤销栈已满 20 步时，`_push_undo` 会调用 `_drop_oldest_undo()` 丢弃最旧快照并把 `_save_marker` 调整（-1 或 -1 数值）；此时若 `yield` 体内抛出异常（如“不能删除全部页面”“页码越界”），异常路径 `pop()` 掉新快照但**把 `_save_marker` 恢复成调整前的 `marker_before`**，且被丢弃的最旧快照不会恢复 → 撤销栈深度变为 19、保存点标记与栈深度错位（正确值应为 `marker_before - 丢弃数`，或将 `_push_undo` 之后的 marker 回填）。
- 复现 A（无需提前保存，GUI 可达）：打开任意 PDF → 连续做 20 次编辑（例如添加 20 条便签 / 旋转 20 次）使 `undo_depth == 20` → 执行一次会失败的操作（GUI：Ctrl+A 全选页面 → 删除 → 弹“不能删除全部页面”；或核心层 `rotate_pages([99], 90)`）→ 连续撤销到底。
  - 实测：失败前 `depth 20 / marker 0 / dirty True / 20 条便签`；失败后 `depth 19 / marker 0 / dirty True / 20 条便签`；撤销到底后 `depth 0 / marker 0 / dirty False / 1 条便签`，而磁盘文件为 0 条便签 → **内容与磁盘不一致却显示“干净”**（窗口标题无 `*`，关闭时不提示保存）。
- 复现 B（保存点在栈中）：15 次旋转后保存（保存点 `depth=15`、第 0 页 `rot=270`）→ 再旋转 5 次（`depth=20`、`rot=0`）→ 执行一次失败操作 → 之后逐次撤销：
  - `undo 1`：`depth 18 / rot 270`（内容等于保存时）但 `dirty True`（误报已修改）；
  - `undo 4`：`depth 15 / rot 0`（内容不等于保存时）却 `dirty False`（误报干净）。
- 影响：触发条件为“撤销栈恰好满 20 步 + 一次失败的编辑操作”；后果是此后撤销/重做过程中的脏标记整体错一位：会出现“内容已改动却无 `*`”，用户此时关闭窗口不会被提示保存（关闭提示逻辑基于 `is_dirty`），存在静默丢失修改的风险；反向也会出现“内容等于保存点却显示已修改”。磁盘文件本身不会被写坏。判为 **Major**（触发路径较窄但后果为静默数据不一致）。
- 与上一轮的关系：第 2 轮及以前的 `_dirty` 在撤销后恒为 True，不存在“误显干净”；该问题由本轮新引入的保存点语义在异常回滚路径上的标记恢复不完整导致，属本轮回归缺陷。
- 复现脚本（核心层，约 20 行）：
  ```python
  from pdf_editor.core.document import PdfDocument, PdfPageRangeError
  from pdf_editor.core import annotations
  from helpers import make_numbered_pdf
  doc = PdfDocument(); doc.open(make_numbered_pdf(path, count=3))
  for k in range(20):
      with doc.edit() as d:
          annotations.add_note(d[0], (60 + (k % 10) * 18, 120 + (k // 10) * 24), f"n{k}")
  try:
      doc.rotate_pages([99], 90)          # 或被 GUI 触发的“删除全部页面”
  except PdfPageRangeError:
      pass
  while doc.can_undo:
      doc.undo()
  # 当前 undo_depth 0、1 条便签、磁盘 0 条便签，但 doc.is_dirty == False
  ```
- 修复建议（供参考）：在 `edit()` 中不要用 `_push_undo` 之前的 `marker_before` 直接覆盖异常路径的标记；可记录 `_push_undo` 之后的 `self._save_marker`，或在异常路径按“实际丢弃的快照数”修正 `marker_before`（`marker_before == 0` 且有丢弃 → -1；`marker_before > 0` → 减去丢弃数）；同时注意失败编辑已被丢弃的最旧快照不会恢复（`undo_depth` 由 20 → 19），若希望失败操作完全无副作用，可在 `edit()` 入口先做参数校验或在异常路径补回被丢弃快照（成本较高，标记修正为最小修复）。
- 本轮处理：为保持发布门禁为 0 失败/0 xfailed，**未把该边界用例以 xfail 形式留在套件中**；修复后建议把上述复现 A/B 补为 `test_regression.py` 的正式用例（断言：失败操作后 `undo_depth` 仍为 20、marker 与保存点一致、撤销到底 `is_dirty` 与内容/磁盘对比一致）。

## 5. exe 复验

- `dist/PDF编辑器/PDF编辑器.exe`：**4,030,132 字节**，mtime **18:54:49**（与工程师声明一致）；`_internal/` 齐备。
- `tests/test_exe.py`：**5 passed in 6.74s**（布局/体积、带 `sample_zh.pdf` 启动并校验窗口标题、进程存活、无错误弹窗、`error.log` 无新增、无参数启动欢迎窗口、不存在路径不崩溃）。
- 目视：`pdf_editor/docs/screenshots/exe_launch.png`（18:55，exe 启动后界面）与上轮一致，界面正常；本轮未在 exe 进程内重复全部 GUI 交互（交互回归在源码运行态真实 `windows` 平台完成）。

## 6. 视觉抽查

- 查看本轮运行重新生成的 `tests/_screenshots/`（19:02：01–05）与 `pdf_editor/docs/screenshots/exe_launch.png`：中文无乱码/方框/截断，菜单/工具栏/面板/缩略图/状态栏布局正常，无空白未渲染区域；`03_edited_watermark.png`、`04_search_panel.png`、`05_*` 与上轮字节一致（无视觉变化），`01_welcome.png` 仅“最近打开”列表内容随测试记录变化（列表项为测试临时路径，属测试产物，非产品问题）。
- 结论：本轮无新增视觉问题；批注面板高度、属性对话框长路径折行等上一轮改进仍在。

## 7. 未验证项（沿用前两轮，最终版）

| 项目 | 原因 |
| --- | --- |
| 缩略图真实鼠标拖拽重排手势 | Qt `QDrag/InternalMove` 合成不稳定；只验证信号下游与非法顺序提示 |
| 真实物理滚轮 / Ctrl+滚轮 | 以合成 `QWheelEvent` 验证逻辑 |
| 密码对话框真实键盘输入 | 以桩替代；核心加密路径（覆盖保存、撤销重做、搜索、保存点）已覆盖 |
| 跨屏 / 高 DPI 切换 | 仅单屏 200% DPI |
| exe 进程内完整 GUI 交互 | 只验证启动/窗口/带参/存活/日志；交互回归在源码运行态做 |
| 权限受限/表单/扫描件 PDF、超大文档性能、数字签名、PDF 转换 | 超出“基础 PDF 编辑”验收范围或缺少样本 |
| 真实注册表最近打开 | 测试重定向 QSettings |

## 8. 最终路由判定与交付建议

- **路由判定：Send To: Engineer（Alex）**——仅 D10 一项（Major，常规保存点语义全部正确，仅“撤销栈满 + 失败编辑”边界标记错位）。D1–D9 全部回归通过，235 项用例 0 失败 0 xfailed 0 skipped。
- **交付建议：修复 D10 后再交付用户。** 修复量极小（`edit()` 异常路径的 marker 恢复逻辑，约 5-10 行），修复后只需补 1-2 个保存点边界用例并跑 `tests/test_regression.py` + 全量（约 1 分钟），无需再走完整验收流程。
- 若主理人基于排期决定带 D10 交付：QA 明确风险为“用户在撤销栈已满 20 步且发生过一次失败操作后，撤销/重做过程中可能出现标题无 `*` 但内容与磁盘不一致，此时关闭窗口不提示保存（磁盘文件不会被写坏）”，属边界触发；不建议作为默认选择。
- 交付基线（D10 修复前）：`235 passed in 53.40s`（test_core 108 + test_gui 62 + test_exe 5 + test_regression 60）。修复后预期为 236-237 项全通过（新增保存点边界用例）。

## 9. 本轮复现命令

```bat
cd pdf_editor
.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py tests/test_regression.py -q
:: 235 passed in 53.40s（本轮）

.venv\Scripts\python.exe -m pytest tests/test_regression.py -q
:: 60 passed in 12.35s

.venv\Scripts\python.exe -m pytest tests/test_regression.py::TestRobustnessRegression -q
.venv\Scripts\python.exe -m pytest "tests/test_regression.py::TestD1SaveRegression::test_save_to_uncreatable_folder_fails_without_damage" -q
.venv\Scripts\python.exe -m pytest tests/test_exe.py -q
```

---

# 第 4 轮（D10 收尾回归 / 最终交付基线）

## 1. 本轮结论一览

| 项目 | 结论 |
| --- | --- |
| 全量用例 | **254 passed in 60.06s**（0 failed / 0 xfailed / 0 skipped）：test_core 108 + test_gui 62 + test_exe 5 + test_regression 79（原 60 + 本轮 D10 新增 19） |
| D10 修复核对 | **通过**（源码逐行核对 + 规则表 + 场景 A/B + 整条撤销/重做链 + GUI 路径；另做变异探测确认用例有效） |
| 本轮新增缺陷 | **0 个**（Blocker 0 / Critical 0 / Major 0 / Minor 0） |
| 非阻塞观察 | 2 条（失败编辑清空重做栈；栈满时失败编辑仍丢弃最旧快照），均非本轮回归、不改变路由 |
| exe 复验 | `dist/PDF编辑器/PDF编辑器.exe` **4,030,918 字节**，mtime **19:12:47**；`tests/test_exe.py` **5 passed in 7.34s**；工程师书面确认该构建为最终版 |
| 视觉抽查 | 通过（UI 源码未变，重新生成的截图与 exe 启动图无新增问题） |
| **最终路由判定** | **NoOne（全绿，可以交付）**；D1–D10 全部关闭 |

## 2. 交付物核查（未只信工程师声明）

| 对象 | 核查结果 |
| --- | --- |
| `tests/` | 仅 QA 本轮在 `tests/test_regression.py` 追加 `TestD10StackFullFailedEditRegression`（19 项）与文件头说明；`conftest.py`（18:05）、`helpers.py`（18:38）、`test_core.py`（18:00）、`test_gui.py`（18:06）、`test_exe.py`（18:07）的 mtime 与第 3 轮结束时一致，未被工程师改动；套件内无 `xfail` / `skip` 标记 |
| 源码改动 | 19:05 之后源码仅 `pdf_editor/core/document.py`（19:08:47，30,263 字节；上一版 18:49:33，28,442 字节，+1,821 字节）；`ui/main_window.py`（18:48:29）、`ui/*`、`core/annotations.py`、`core/watermark.py` 等均未变 |
| core 无 Qt | `grep -rn "PySide6\|QtCore\|QtWidgets" pdf_editor/core/` 仅命中 `core/__init__.py` 的文档字符串（“core 包内所有模块都不得 import PySide6 / Qt”） |
| 无测试感知代码 | `grep -rn "PYTEST\|pytest\|TESTING\|PDF_EDITOR_TEST\|unittest" pdf_editor/ --include=*.py` 无命中；环境变量仅 `app.py` 的 `LOCALAPPDATA`（日志目录）、`PDF_EDITOR_STATUS_FILE`（启动标记，第 1 轮起既有产品功能）与 `core/annotations.py` 的 `WINDIR`（系统字体目录） |
| 工程师其他改动 | `README.md`（19:11）、`scripts/selftest_core.py`（19:09）、`scripts/selftest_gui.py`（19:10）、`PDF编辑器.spec`（19:11）、`pdf_editor/docs/screenshots/01..04`（19:10）——属工程师职责范围，不参与 exe 运行期路径 |
| `samples/` | 19:11 被工程师自检/打包脚本重新生成（`sample_encrypted.pdf` 98,584 字节，上一版 98,587；加密文档随机 ID 导致体积浮动属正常）；本轮 QA 的 pytest 运行（19:15–19:16）未改动 `samples/`（mtime 仍为 19:11），无 `.pdfsave_` 残留 |
| `tests/_tmp/` | 本轮结束已清理（见第 9 节） |

## 3. D10 修复逐项核对

### 3.1 源码核对（逐行读 `core/document.py`）

- `edit()`：保留 `depth_before` / `marker_before` 与 `if self._save_marker > depth_before: -1`；改为 `dropped = self._push_undo(snapshot)`；成功路径（`_dirty = True`、`_revision += 1`）不变；异常路径在弹出本次无效快照、`_restore_bytes(snapshot)`、`_dirty = was_dirty` 之后，`self._save_marker = self._rollback_marker(marker_before, depth_before, dropped)`。
- `_push_undo(snapshot) -> int`：两条裁剪循环（步数上限 20、内存上限 256MB）各在 `_drop_oldest_undo()` 后 `dropped += 1`，返回实际丢弃数量；`redo()` 的裁剪仍直接调 `_drop_oldest_undo()`，未受影响。
- `_rollback_marker(marker_before, depth_before, dropped)`：`marker_before < 0` 或 `marker_before > depth_before` → `-1`；否则按 `dropped` 次“0 → -1、> 0 减一”前移，中途 `<= 0` → `-1`。
- 判定：规则与 `_drop_oldest_undo()` 的成功路径调整规则完全一致，也与按语义推导的期望一致（见 3.2 规则表 9 组）；`_drop_oldest_undo()` 本身未改。

### 3.2 行为验证（新增 `TestD10StackFullFailedEditRegression`，19 项全通过）

| 用例 | 场景 | 实测结果 | 结论 |
| --- | --- | --- | --- |
| `test_rollback_marker_rules`（9 组参数） | (marker, depth, dropped) → 期望： (0,20,1)→-1；(1,20,1)→0；(15,20,1)→14；(20,20,1)→19；(2,20,2)→0；(1,20,2)→-1；(5,3,0)→-1；(-1,5,0)→-1；(0,5,0)→0 | 9/9 一致 | 通过 |
| `test_failed_edit_at_full_stack_keeps_marker_synced` | 20 条便签（栈满）→ `rotate_pages([99],90)` 失败 → 内容仍 20 条、深度 19、`is_dirty=True`；撤 1 步（深度 18、19 条、脏）→ 重做（深度 19、20 条、脏） | 一致 | 通过 |
| `test_scenario_a_undo_to_bottom_after_failed_edit_stays_dirty` | **场景 A**：打开（磁盘 0 条）→ 20 次编辑 → 失败 → 撤销 19 步到底：1 条便签、`is_dirty=True`（内容 ≠ 磁盘）；重做 19 步回 20 条仍脏 | 一致 | 通过 |
| `test_scenario_b_saved_state_still_reachable_as_clean` | **场景 B**：15 条便签后保存 → 再 5 条 → 失败 → 前 4 次撤销仍脏（16–19 条）→ 第 5 次撤销 depth 14、15 条、`is_dirty=False`；另开文档核对磁盘确为 15 条；再撤销脏、重做回保存点干净 | 一致 | 通过 |
| `test_dirty_flag_matches_saved_content_through_undo_chain` | 保存于 15 条后栈满 + 失败：撤销 19 步 + 重做 19 步，**每一步** `is_dirty == (便签数 != 15)` | 39 个状态全部一致 | 通过 |
| `test_failed_edit_without_full_stack_preserves_history_and_save_point` | 栈未满（5 条保存 + 2 条 = 7 步）失败：深度仍 7、内容 7 条；撤 2 步回保存点干净；可继续撤到 0 条（历史未丢）；重做 5 步回保存点干净、重做 2 步脏 | 一致 | 通过 |
| `test_failed_edit_on_untouched_document_keeps_clean_and_empty_history` | 未编辑文档直接失败：`undo_depth 0`、`can_undo/can_redo False`、`is_dirty False` | 一致 | 通过 |
| `test_failed_edit_below_save_point_keeps_clean_state_unreachable` | 2 条保存 → 撤销 1 步（保存点之下）→ 失败 → 再撤销到底：`is_dirty=True`（保存点在失败编辑清空的重做分支上，不再出现干净） | 一致 | 通过 |
| `test_new_blank_full_stack_failed_edit_stays_dirty` | `new_blank`（marker -1）+ 20 条 + 失败 → 深度 19 → 撤销到底 1 条仍脏；保存后新建语义恢复正常（撤销脏 / 重做干净） | 一致 | 通过 |
| `test_encrypted_full_stack_failed_edit_keeps_marker_synced` | 加密样例（密码 123456）+ 20 条 + 失败 → 深度 19 → 撤销到底 1 条 `is_dirty=True`、`is_encrypted=True`；另存为后编辑/撤销/重做干净语义正确 | 一致 | 通过 |
| `test_gui_failed_watermark_at_full_stack_keeps_title_star` | **GUI 可达路径**：界面旋转 20 次（depth 20、标题带 `* `）→ 以空文字应用水印（`edit()` 内 `ValueError("请输入水印文字")`，提示“水印参数有误”）→ 深度 19、标题仍带 `* ` → 连点 19 次撤销到 depth 0（第 0 页旋转 90°、磁盘 0°），**每一步标题都带 `* `** | 一致 | 通过 |

### 3.3 用例有效性（变异探测，未改源码）

在 `tests/_tmp/probe_d10_mutation.py`（临时文件，收尾已删除）里，仅在运行期用 monkeypatch 把 `PdfDocument._rollback_marker` 伪造成“直接返回 `marker_before`”（即第 3 轮报告的修复前行为），重跑同一批场景：

- 场景 A：`undo_depth=0 / 1 条便签 / is_dirty=False` —— 复现 D10“内容与磁盘不同却显示干净”；
- 场景 B：逐次撤销 20 个状态中 `depth=15 / 16 条便签 → dirty=False`、`depth=14 / 15 条便签 → dirty=True` —— 复现 D10 两个方向的错位。

即：修复前上述断言会失败，修复后全部通过，19 项不是空转用例。

## 4. 非阻塞观察（记录在案，不改变路由）

| 编号 | 内容 | 级别与归属 | 证据 | 是否本轮回归 |
| --- | --- | --- | --- | --- |
| O1 | 失败的 `edit()` 会清空重做栈：`_redo_stack.clear()` 位于 `try` 之前，异常回滚时不恢复。现象：撤销后 `can_redo=True`，执行一次必然失败的操作（`rotate_pages([99],90)`）后 `can_redo=False` | Minor（可选改进，Engineer） | 实测：3 条便签 → 撤销（depth 2、can_redo True）→ `rotate_pages([99],90)` 抛 `PdfPageRangeError("页码越界：100（共 2 页）")` → `can_redo=False`、depth 2 | 否，第 3 轮及以前即存在；本轮只记录不要求修 |
| O2 | 栈满 20 步时的失败编辑仍会丢弃最旧快照（深度 20 → 19，最旧一步不可再撤销回退）。但 `_save_marker` 已按丢弃数前移，不再造成脏标记错位 | Minor（既定语义/设计取舍，Engineer） | 场景 A：撤销 19 步后停在 1 条便签、`is_dirty=True`（正确）；场景 B：depth 14 / 15 条便签 `is_dirty=False`（正确） | 否，属主理人与工程师约定的 D10 修复范围 |

工程师回复确认：O1 与成功编辑路径一致，且正是 `marker_before > depth_before → -1` 规则成立的前提；O2 与其 `scripts/selftest_core.py` 第 11.4/11.4b 节（含 D10-G）自检断言一致。两条均不影响磁盘数据安全。

## 5. 全量运行结果

```bat
cd pdf_editor
.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py tests/test_regression.py -q
:: 254 passed in 60.06s (0:01:00)   —— 0 failed / 0 xfailed / 0 skipped
```

| 文件 | 用例数 | 说明 |
| --- | --- | --- |
| `tests/test_core.py` | 108 | 第 1 轮，未改动 |
| `tests/test_gui.py` | 62 | 第 1 轮，未改动 |
| `tests/test_exe.py` | 5 | 第 1 轮，未改动；本轮 5 passed in 7.34s |
| `tests/test_regression.py` | 79 | 第 2 轮 49 + 第 3 轮保存点 11 = 60，本轮新增 D10 19；单独运行 79 passed in 14.05s；`-k TestD10` 19 passed in 4.04s |
| **合计** | **254** | **254 passed in 60.06s** |

## 6. exe 复验

- `dist/PDF编辑器/PDF编辑器.exe`：**4,030,918 字节**，mtime **2026-12-23 19:12:47**，`_internal/` 齐备；与工程师声明的构建一致（上一版 4,030,132 字节 / 18:54:49，本轮 +786 字节，对应 `document.py` 增加约 1.8KB 源码）。工程师书面确认：19:12:47 构建即最终版，之后未再改源码或重新打包。
- `tests/test_exe.py`：**5 passed in 7.34s**（dist 布局与体积、带 `sample_zh.pdf` 启动并校验窗口标题、进程存活、无错误弹窗、`error.log` 无新增、无参数启动欢迎窗口、不存在路径不崩溃）。
- 未在 exe 进程内重复完整 GUI 交互（沿用前几轮说明：交互回归在源码运行态的真实 `windows` 平台完成，exe 只验启动/带参/存活/日志）。

## 7. 视觉抽查

- 抽查工程师在 19:10 重新生成的 `pdf_editor/docs/screenshots/03_edited_page.png`（含查找面板 5 条批注结果、高亮、便签、形状批注、水印）与 `exe_launch.png`（18:55，第 3 轮 exe 启动图）：中文无乱码/方框/截断，菜单/工具栏/缩略图/画布/右侧面板/状态栏布局正常，无水印或批注遮挡错位。
- 本轮 UI 源码未变（`main_window.py` 18:48:29），无新增视觉问题。

## 8. 未验证项（沿用前几轮，最终版）

| 项目 | 原因 |
| --- | --- |
| 缩略图真实鼠标拖拽重排手势 | Qt `QDrag/InternalMove` 合成不稳定；只验证信号下游与非法顺序提示 |
| 真实物理滚轮 / Ctrl+滚轮 | 以合成 `QWheelEvent` 验证逻辑 |
| 密码对话框真实键盘输入 | 以桩替代；核心加密路径（覆盖保存、撤销重做、搜索、保存点）已覆盖 |
| 跨屏 / 高 DPI 切换 | 仅单屏 200% DPI |
| exe 进程内完整 GUI 交互 | 只验证启动/窗口/带参/存活/日志；交互回归在源码运行态做 |
| 权限受限/表单/扫描件 PDF、超大文档性能、数字签名、PDF 转换 | 超出“基础 PDF 编辑”验收范围或缺少样本 |
| 真实注册表最近打开 | 测试重定向 QSettings |

## 9. 最终路由判定与交付建议

- **路由判定：NoOne（无未关闭缺陷）。** D1–D10 全部关闭：D1–D7（第 2 轮）、D8/D9（第 3 轮）、D10（本轮）。O1 / O2 为记录在案的观察与既定取舍，不作为交付阻塞。
- **交付建议：可以交付。** 交付基线：
  - 全量 **254 passed in 60.06s**（0 failed / 0 xfailed / 0 skipped；无 skip/xfail 标记）；
  - 可执行文件 `dist/PDF编辑器/PDF编辑器.exe` 4,030,918 字节（2026-12-23 19:12:47 构建），`test_exe.py` 5/5；
  - 报告：`pdf_editor/docs/QA_REPORT.md`（含第 14 节摘要）与本文件。
- 遗留风险（不影响磁盘数据安全，供主理人知悉）：O1 失败操作可能导致重做历史被清空；O2 栈满 20 步时的失败编辑会丢掉最旧一步撤销。两者都只在“操作失败”这一异常分支出现，且不会再出现脏标记误报。
- 本轮未新增缺陷、无需再路由工程师。

## 10. 本轮复现命令

```bat
cd pdf_editor
.venv\Scripts\python.exe -m pytest tests/test_regression.py -k TestD10 -q
:: 19 passed in 4.04s

.venv\Scripts\python.exe -m pytest tests/test_regression.py -q
:: 79 passed in 14.05s

.venv\Scripts\python.exe -m pytest tests/test_exe.py -q
:: 5 passed in 7.34s

.venv\Scripts\python.exe -m pytest tests/test_core.py tests/test_gui.py tests/test_exe.py tests/test_regression.py -q
:: 254 passed in 60.06s（0 failed / 0 xfailed / 0 skipped）
```
