# -*- coding: utf-8 -*-
"""自定义词库管理与分页浏览。词库文件始终在后台读取。"""
from __future__ import annotations

import copy
import uuid
import weakref
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from ..core.bg import run_bg
from ..core.config import cfg
from ..services import dictionary_catalog as catalog
from .theme import G, theme, ui_font
from .widgets import IconButton, Label, LineEdit, PillButton, hbox, vbox

Qt = QtCore.Qt


def _guard(widget, callback):
    """后台回调只访问仍然存在的窗口。"""
    reference = weakref.ref(widget)
    alive = widget._alive

    def deliver(value):
        owner = reference()
        if owner is not None and alive["value"]:
            callback(owner, value)
    return deliver


def _watch_lifetime(widget):
    widget._alive = {"value": True}
    alive = widget._alive
    widget.destroyed.connect(lambda: alive.update(value=False))


def _style_dialog(dialog):
    background, foreground, selection = theme.menu_qss()
    dialog.setStyleSheet(
        f"QDialog{{background:{background};color:{foreground}}}"
        f"QCheckBox{{color:{foreground};spacing:8px}}"
        f"QCheckBox::indicator:checked{{background:{selection};border-radius:4px}}")


class _DictionaryCombo(QtWidgets.QComboBox):
    def __init__(self, manager):
        super().__init__()
        self.manager = manager
        self.setFont(ui_font(11.5))
        self.setMinimumWidth(100)
        self.setFixedHeight(30)

    def showPopup(self):
        island = self.manager.island()
        if island is not None:
            island.locks.add("dictionary-menu")
        super().showPopup()

    def hidePopup(self):
        super().hidePopup()
        island = self.manager.island()
        if island is not None:
            island.locks.discard("dictionary-menu")


class DictionaryEditor(QtWidgets.QDialog):
    """先验证文件，再返回待保存的词库配置，不改动词库源文件。"""
    def __init__(self, descriptor=None, parent=None):
        super().__init__(parent)
        _watch_lifetime(self)
        self.setWindowTitle("编辑词库" if descriptor else "添加词库")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setMinimumWidth(470)
        self.original = dict(descriptor or {})
        self.result_dictionary = None
        self._validation_id = 0
        self._dismissed = False
        self.finished.connect(self._dismiss)
        self.name = LineEdit("词库名称，如 英中常用词")
        self.source = LineEdit("来源语言，如 ja、英语或 Français")
        self.target = LineEdit("目标语言，如 zh-CN、中文或 English")
        self.path = LineEdit("选择 JSON、CSV 或 TSV 词库")
        self.name.setText(str(self.original.get("name") or ""))
        self.source.setText(str(self.original.get("source_label") or self.original.get("source_language") or "ja"))
        self.target.setText(str(self.original.get("target_label") or self.original.get("target_language") or "zh-CN"))
        self.path.setText(str(self.original.get("path") or ""))
        browse = PillButton("选择文件", G.OPEN, height=30)
        browse.clicked.connect(self.choose_file)
        self.enabled = QtWidgets.QCheckBox("启用此词库")
        self.enabled.setChecked(bool(self.original.get("enabled", True)))
        self.note = Label("支持 JSON 的词条与释义对应表，或 CSV / TSV 的词条、释义两列。\n"
                          "语言名称和代码均可自填；其他语言词库用于查词，不改变日语语音识别。", 11, level=3, wrap=True)
        self.status = Label("", 11.5, level=3, wrap=True)
        self.save_button = PillButton("验证并保存", G.CHECK, height=32, primary=True)
        self.save_button.clicked.connect(self.validate_file)
        cancel = PillButton("取消", height=32)
        cancel.clicked.connect(self.reject)
        self.setLayout(vbox(Label("词库名称", 11.5), self.name,
                            hbox(Label("来源语言", 11.5), (self.source, 1),
                                 Label("目标语言", 11.5), (self.target, 1), spacing=8),
                            hbox((self.path, 1), browse, spacing=8), self.enabled, self.note, self.status,
                            hbox(None, cancel, self.save_button, spacing=8),
                            spacing=10, margins=(18, 16, 18, 16)))
        theme.changed.connect(self._style)
        self._style()

    def _style(self):
        _style_dialog(self)

    def choose_file(self):
        path, _kind = QtWidgets.QFileDialog.getOpenFileName(
            self, "选择词库", self.path.text(), "词库文件 (*.json *.csv *.tsv);;所有文件 (*)")
        if path:
            self.path.setText(path)
            if not self.name.text().strip():
                self.name.setText(Path(path).stem)

    def validate_file(self):
        if self._dismissed:
            return
        candidate = {"id": str(self.original.get("id") or uuid.uuid4().hex),
                     "name": self.name.text().strip(), "source_language": self.source.text().strip(),
                     "target_language": self.target.text().strip(), "path": self.path.text().strip(),
                     "enabled": self.enabled.isChecked()}
        if not all(candidate[key] for key in ("name", "source_language", "target_language", "path")):
            self.status.setText("请填写名称、来源语言、目标语言并选择词库文件。")
            return
        self.save_button.setEnabled(False)
        self.status.setText("正在验证词库…")
        self._validation_id += 1
        request_id = self._validation_id
        run_bg(lambda: catalog.read_dictionary_file(candidate["path"]),
               on_done=_guard(self, lambda owner, entries: owner._validated(request_id, candidate, entries)),
               on_error=_guard(self, lambda owner, error: owner._validation_failed(error, request_id)))

    def _dismiss(self, _result):
        self._dismissed = True
        self._validation_id += 1

    def _validation_failed(self, error, request_id=None):
        if self._dismissed or (request_id is not None and request_id != self._validation_id):
            return
        self.save_button.setEnabled(True)
        self.status.setText(str(error))

    def _validated(self, request_id, candidate, entries):
        if self._dismissed or request_id != self._validation_id:
            return
        current = (self.name.text().strip(), self.source.text().strip(), self.target.text().strip(),
                   self.path.text().strip(), self.enabled.isChecked())
        submitted = tuple(candidate[key] for key in ("name", "source_language", "target_language", "path", "enabled"))
        if current != submitted:
            self._validation_failed("内容已修改，请重新验证并保存。")
            return
        if not entries:
            self._validation_failed("词库中没有可用词条，请检查文件内容。")
            return
        self.result_dictionary = candidate
        self.accept()


class DictionaryManager(QtWidgets.QWidget):
    """显示内置及已配置词库，搜索和每页最多 50 条的原始内容。"""
    focus_wanted = QtCore.Signal()
    PAGE_SIZE = 50

    def __init__(self, parent=None, owner=None):
        super().__init__(parent)
        _watch_lifetime(self)
        self.owner = owner
        self._descriptors = []
        self._request_id = 0
        self._offset = 0
        self._matched = 0
        self._dirty = True
        self._items = []
        self.selector = _DictionaryCombo(self)
        self.selector.currentIndexChanged.connect(self._selected)
        self.add_button = PillButton("添加", G.ADD, height=30)
        self.edit_button = PillButton("编辑", height=30)
        self.toggle_button = PillButton("停用", height=30)
        self.remove_button = PillButton("移除", height=30)
        self.add_button.clicked.connect(self.add_dictionary)
        self.edit_button.clicked.connect(self.edit_dictionary)
        self.toggle_button.clicked.connect(self.toggle_dictionary)
        self.remove_button.clicked.connect(self.remove_dictionary)
        self.search = LineEdit("搜索当前词库的词条或释义")
        self.search.setFixedHeight(30)
        self.search.focus_wanted.connect(self.focus_wanted)
        self.search.textChanged.connect(self._search_changed)
        self.refresh_button = IconButton(G.REFRESH, 30, 12, "重新读取词库文件")
        self.refresh_button.clicked.connect(self.reload_files)
        self.info = Label("", 10.5, level=3)
        self.status = Label("", 11, level=3)
        self.table = QtWidgets.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["词条", "释义"])
        self.table.setFont(ui_font(11.5))
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(0, 150)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.table.itemSelectionChanged.connect(self._show_entry)
        self.detail = QtWidgets.QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setFont(ui_font(11.5))
        self.detail.setFixedHeight(58)
        self.detail.setPlaceholderText("选择词条查看完整内容")
        self.detail.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.previous = PillButton("上一页", height=28)
        self.next = PillButton("下一页", height=28)
        self.previous.clicked.connect(lambda: self._page(-1))
        self.next.clicked.connect(lambda: self._page(1))
        self.page_info = Label("", 10.5, level=3)
        self.setLayout(vbox(hbox((self.selector, 1), self.add_button, self.edit_button,
                                self.toggle_button, self.remove_button, spacing=6),
                            hbox((self.search, 1), self.refresh_button, spacing=6),
                            self.info, (self.table, 1), self.detail,
                            hbox((self.status, 1), self.page_info, self.previous, self.next, spacing=6),
                            spacing=5))
        self._search_timer = QtCore.QTimer(self, singleShot=True, interval=180, timeout=self._load_page)
        cfg.changed.connect(self._config_changed)
        theme.changed.connect(self._style)
        self._style()

    def island(self):
        return getattr(self.owner, "island", None)

    def _style(self):
        foreground = theme.qss_color(theme.text())
        secondary = theme.qss_color(theme.text2())
        background = theme.qss_color(theme.card())
        selected = theme.qss_color(theme.active_pill())
        selected_text = theme.qss_color(theme.pill_text())
        self.table.setStyleSheet(
            f"QTableWidget{{background:{background};color:{foreground};border:none;border-radius:10px}}"
            f"QTableWidget::item{{padding:4px 8px}}QTableWidget::item:selected{{background:{selected};color:{selected_text}}}"
            f"QHeaderView::section{{background:{background};color:{secondary};border:none;padding:4px 8px}}")
        self.detail.setStyleSheet(f"QPlainTextEdit{{background:{background};color:{foreground};border:none;border-radius:8px;padding:4px}}")
        menu_background, menu_text, menu_selected = theme.menu_qss()
        self.selector.setStyleSheet(
            f"QComboBox{{background:{background};color:{foreground};border:none;border-radius:12px;padding:4px 8px}}"
            f"QComboBox QAbstractItemView{{background:{menu_background};color:{menu_text};selection-background-color:{menu_selected}}}")

    def showEvent(self, event):
        super().showEvent(event)
        if self._dirty:
            self.refresh()

    def _config_changed(self):
        self._dirty = True
        self._request_id += 1
        if self.isVisible():
            self.refresh()

    def current_dictionary(self):
        key = self.selector.currentData()
        return next((item for item in self._descriptors if item["id"] == key), None)

    def refresh(self):
        self._dirty = False
        selected = self.selector.currentData()
        self._descriptors = catalog.list_dictionaries()
        self.selector.blockSignals(True)
        self.selector.clear()
        for item in self._descriptors:
            state = "" if item.get("enabled", True) else " · 已停用"
            self.selector.addItem(f'{item["name"]} · {item["source_language"]} → {item["target_language"]}{state}', item["id"])
        position = self.selector.findData(selected)
        self.selector.setCurrentIndex(max(0, position))
        self.selector.blockSignals(False)
        self._offset = 0
        self._selected()

    def reload_files(self):
        catalog.refresh_dictionaries()
        cfg.changed.emit()

    def _selected(self, *_args):
        self._offset = 0
        item = self.current_dictionary()
        editable = item is not None and not item.get("builtin")
        for button in (self.edit_button, self.toggle_button, self.remove_button):
            button.setEnabled(editable)
        self.toggle_button.set_text("停用" if item and item.get("enabled", True) else "启用")
        self._load_page()

    def _search_changed(self, *_args):
        self._offset = 0
        self._request_id += 1
        self._search_timer.start()

    def _load_page(self):
        item = self.current_dictionary()
        self._request_id += 1
        request_id = self._request_id
        self.table.setRowCount(0)
        self.detail.clear()
        self._items = []
        if item is None:
            self.info.setText("尚未配置词库")
            return
        key, query, offset = item["id"], self.search.text().strip(), self._offset
        self.info.setText(f'{item["source_language"]} → {item["target_language"]} · ' +
                          ("内置词库" if item.get("builtin") else "自定义词库") +
                          (" · 已停用，仍可浏览" if not item.get("enabled", True) else ""))
        self.info.setToolTip(str(item.get("path") or "随程序内置"))
        self.status.setText("正在读取…")
        self.status.setToolTip("")
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        run_bg(lambda: catalog.browse_dictionary(key, query=query, offset=offset, limit=self.PAGE_SIZE),
               on_done=_guard(self, lambda owner, result: owner._loaded(request_id, result)),
               on_error=_guard(self, lambda owner, error: owner._load_failed(request_id, error)))

    def _load_failed(self, request_id, error):
        if request_id != self._request_id:
            return
        self.status.setText("读取失败，请检查文件或编辑配置")
        self.status.setToolTip(str(error))
        self.detail.setPlainText(str(error))
        self.page_info.setText("")

    def _loaded(self, request_id, result):
        if request_id != self._request_id:
            return
        self._items = result["items"]
        self._matched = result["matched"]
        self.table.setRowCount(len(self._items))
        for row, entry in enumerate(self._items):
            for column, key in enumerate(("term", "meaning")):
                cell = QtWidgets.QTableWidgetItem(entry[key])
                cell.setToolTip(entry[key])
                self.table.setItem(row, column, cell)
            self.table.setRowHeight(row, 28)
        self.status.setText(f'共 {result["total"]:,} 条' + (f' · 匹配 {self._matched:,} 条' if self.search.text().strip() else ""))
        start = self._offset + 1 if self._items else 0
        self.page_info.setText(f"{start}–{self._offset + len(self._items)} / {self._matched:,}")
        self.previous.setEnabled(self._offset > 0)
        self.next.setEnabled(self._offset + len(self._items) < self._matched)
        if self._items:
            self.table.selectRow(0)

    def _show_entry(self):
        row = self.table.currentRow()
        if 0 <= row < len(self._items):
            entry = self._items[row]
            self.detail.setPlainText(entry["term"] + "\n" + entry["meaning"])

    def _page(self, step):
        self._offset = max(0, self._offset + step * self.PAGE_SIZE)
        self._load_page()

    def _custom_index(self, descriptor):
        values = copy.deepcopy(cfg.get("dictionary.custom") or [])
        def matches(item):
            if not isinstance(item, dict):
                return False
            if item.get("id"):
                return item["id"] == descriptor["id"]
            return (item.get("path") == descriptor.get("path")
                    and item.get("name") == descriptor.get("name")
                    and catalog.normalize_language(item.get("source_language") or "ja") == descriptor["source_language"]
                    and catalog.normalize_language(item.get("target_language") or "zh-CN") == descriptor["target_language"])
        position = descriptor.get("config_index")
        if isinstance(position, int) and 0 <= position < len(values) and matches(values[position]):
            return values, position
        for index, item in enumerate(values):
            if matches(item):
                return values, index
        return values, None

    def _save_custom(self, values, selected=None):
        previous = copy.deepcopy(cfg.get("dictionary.custom") or [])
        try:
            cfg.set("dictionary.custom", values)
        except Exception as error:
            cfg.set("dictionary.custom", previous, save=False)
            self.status.setText("词库配置保存失败")
            self.detail.setPlainText(str(error))
            return
        cfg.changed.emit()
        if selected is not None:
            position = self.selector.findData(selected)
            if position >= 0:
                self.selector.setCurrentIndex(position)

    def _edit(self, descriptor=None):
        island = self.island()
        if island is not None:
            island.locks.add("dictionary-edit")
        try:
            dialog = DictionaryEditor(descriptor, self)
            # 模态返回后仍需读取结果，因此由这里统一释放。
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
            if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
                candidate = dialog.result_dictionary
                values, index = self._custom_index(descriptor) if descriptor else (copy.deepcopy(cfg.get("dictionary.custom") or []), None)
                if descriptor is not None and index is None:
                    self.status.setText("词库配置已改变，请刷新后重新编辑")
                elif index is None:
                    values.append(candidate)
                    self._save_custom(values, candidate["id"])
                else:
                    values[index] = candidate
                    self._save_custom(values, candidate["id"])
            dialog.deleteLater()
        finally:
            if island is not None:
                island.locks.discard("dictionary-edit")

    def add_dictionary(self):
        self._edit()

    def edit_dictionary(self):
        item = self.current_dictionary()
        if item is not None and not item.get("builtin"):
            self._edit(item)

    def toggle_dictionary(self):
        item = self.current_dictionary()
        if item is None or item.get("builtin"):
            return
        values, index = self._custom_index(item)
        if index is not None:
            values[index]["enabled"] = not item.get("enabled", True)
            self._save_custom(values, item["id"])

    def remove_dictionary(self):
        item = self.current_dictionary()
        if item is None or item.get("builtin"):
            return
        values, index = self._custom_index(item)
        if index is not None:
            values.pop(index)
            self._save_custom(values)
            self.status.setText("已移除词库配置，源文件保留")


def open_dictionary_manager(parent=None):
    """设置入口与翻译页共用同一管理界面，修改会立即保存。"""
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle("词典与自定义词库")
    dialog.resize(760, 520)
    dialog.setMinimumSize(600, 410)
    manager = DictionaryManager(dialog)
    close = PillButton("完成", G.CHECK, height=30)
    close.clicked.connect(dialog.accept)
    dialog.setLayout(vbox(Label("词典与自定义词库", 15),
                         Label("词库配置修改后立即保存。停用或移除配置不会删除源文件。", 11, level=3),
                         (manager, 1), hbox(None, close), spacing=8, margins=(16, 14, 16, 14)))
    _style_dialog(dialog)
    dialog.exec()
    dialog.deleteLater()
