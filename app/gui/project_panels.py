from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from pathlib import Path

from PySide6.QtCore import QEvent, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QImageReader, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.core.history import HistorySnapshot
from app.core.citation_syntax import parse_bibliography
from app.core.reference_search import ReferenceEntry, reference_entries, matching_references
from app.core.ui_labels import format_reference_secondary, template_badge
from app.core.image_assets import ImageAsset
from app.core.latex_insertions import all_templates
from app.core.latex_tools import LaTeXEngine
from app.core.magic_comments import parse_magic_comments
from app.core.project_profile import ProjectProfile
from app.core.latex_outline import OutlineItem
from app.core.project_search import ProjectSearchResult
from app.core.project_tools import (BibEntrySpec, LabelInfo, ProjectInitSpec,
                                    initialize_project, sanitize_project_name)
from app.gui.responsive.helpers import ButtonFlowLayout
from app.gui.table_navigation import enable_table_key_activation
from app.gui.dialog_combo_box import DialogComboBox
from app.gui.theme import (
    COLOR_BORDER_SOFT,
    COLOR_HOVER,
    COLOR_SELECTED,
    COLOR_TEXT,
    COLOR_TEXT_MUTED,
    PRIMARY_BUTTON_STATE_STYLE,
)
from app.gui.assets import asset_path
from app.gui.insert_panel import scrollable_panel


class _ReferenceCardDelegate(QStyledItemDelegate):
    """Paint two-line reference cards in narrow docks while keeping all 5 columns."""

    def __init__(self, table: QTableWidget) -> None:
        super().__init__(table)
        self._table = table
        self.compact = False

    def sizeHint(self, option, index):
        if not self.compact or index.column() != 0:
            return super().sizeHint(option, index)
        metrics = option.fontMetrics
        height = max(46, metrics.height() * 2 + 14)
        return QSize(max(120, self._table.viewport().width()), height)

    def paint(self, painter: QPainter, option, index) -> None:
        if not self.compact or index.column() != 0:
            super().paint(painter, option, index)
            return
        row = index.row()
        key_item = self._table.item(row, 0)
        title_item = self._table.item(row, 1)
        author_item = self._table.item(row, 2)
        year_item = self._table.item(row, 3)
        key = key_item.text() if key_item else ""
        title = (title_item.text().strip() if title_item else "") or key
        author = author_item.text() if author_item else ""
        year = year_item.text() if year_item else ""
        secondary = format_reference_secondary(author, year, key if title != key else "")

        painter.save()
        rect = option.rect
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, QColor(COLOR_SELECTED))
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(rect, QColor(COLOR_HOVER))
        painter.setPen(QColor(COLOR_BORDER_SOFT))
        painter.drawLine(rect.left() + 8, rect.bottom(), rect.right() - 8, rect.bottom())

        inner = rect.adjusted(10, 6, -10, -6)
        half = max(14, inner.height() // 2)
        top_rect = QRect(inner.left(), inner.top(), inner.width(), half)
        bottom_rect = QRect(inner.left(), inner.top() + half + 1, inner.width(), max(12, inner.height() - half - 1))

        title_font = QFont(option.font)
        title_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(QColor(COLOR_TEXT))
        title_text = painter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, top_rect.width())
        painter.drawText(top_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title_text)

        if secondary:
            meta_font = QFont(option.font)
            if meta_font.pointSizeF() > 0:
                meta_font.setPointSizeF(max(9.0, meta_font.pointSizeF() - 1.5))
            painter.setFont(meta_font)
            painter.setPen(QColor(COLOR_TEXT_MUTED))
            meta_text = painter.fontMetrics().elidedText(secondary, Qt.TextElideMode.ElideRight, bottom_rect.width())
            painter.drawText(bottom_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, meta_text)
        painter.restore()


_IMAGE_THUMBNAIL_SIZE = QSize(44, 44)
_IMAGE_THUMBNAIL_CACHE_LIMIT = 128


class _ImageThumbnailCache:
    """Decode small image previews once without retaining source-size pixels."""

    def __init__(self, *, max_entries: int, target_size: QSize) -> None:
        self._max_entries = max(1, max_entries)
        self._target_size = QSize(target_size)
        self._entries: OrderedDict[tuple[str, int, int], QIcon] = OrderedDict()

    def icon_for(self, path: Path) -> QIcon:
        try:
            resolved = path.expanduser().resolve()
            stat = resolved.stat()
        except OSError:
            return QIcon()

        path_key = str(resolved)
        key = (path_key, stat.st_mtime_ns, stat.st_size)
        cached = self._entries.get(key)
        if cached is not None:
            self._entries.move_to_end(key)
            return cached

        # Drop an older version of the same file immediately instead of
        # waiting for normal LRU eviction after an on-disk edit.
        for existing_key in tuple(self._entries):
            if existing_key[0] == path_key:
                self._entries.pop(existing_key)

        icon = self._decode_icon(resolved)
        self._entries[key] = icon
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return icon

    def _decode_icon(self, path: Path) -> QIcon:
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        source_size = reader.size()
        if source_size.isValid():
            scaled_size = source_size.scaled(self._target_size, Qt.AspectRatioMode.KeepAspectRatio)
            scaled_size.setWidth(max(1, scaled_size.width()))
            scaled_size.setHeight(max(1, scaled_size.height()))
        else:
            scaled_size = self._target_size
        reader.setScaledSize(scaled_size)
        image = reader.read()
        if image.isNull():
            return QIcon()
        if image.width() > self._target_size.width() or image.height() > self._target_size.height():
            image = image.scaled(
                self._target_size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return QIcon(QPixmap.fromImage(image))


class ProjectWizardDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("新建 LaTeX 项目")
        self.resize(840, 610)
        self.created_project = None
        self._templates = {template.key: template for template in all_templates()}
        self.parent_edit = QLineEdit(str(Path.home()))
        self.name_edit = QLineEdit("LaTeX 项目")
        self.template_combo = DialogComboBox()
        self.template_list = QListWidget()
        self.template_list.setObjectName("wizardTemplateList")
        self.template_list.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.template_list.setFixedHeight(124)
        self.template_list.setAccessibleName("模板快速列表")
        self.language_combo = DialogComboBox()
        self.language_combo.addItems(["全部语言", *dict.fromkeys(t.language for t in self._templates.values())])
        self.engine_combo = DialogComboBox()
        for engine in LaTeXEngine:
            self.engine_combo.addItem("自动选择（推荐）" if engine is LaTeXEngine.AUTO else engine.display_name, engine.value)
        self.engine_combo.setCurrentIndex(self.engine_combo.findData(LaTeXEngine.AUTO.value))
        self.profile_enabled = QCheckBox("保存可编辑的项目配置（不设课程字数限制）")
        self.profile_enabled.setChecked(True)
        self.open_new_window = QCheckBox("在新窗口打开（保留当前工作区）")
        self.open_new_window.setChecked(bool(parent and hasattr(parent, "current_tab") and
                                            (parent.current_tab() or getattr(parent, "block_session", None))))
        self.destination = QLabel()
        self.destination.setObjectName("panelHint")
        self.destination.setTextFormat(Qt.TextFormat.PlainText)
        self.destination.setWordWrap(True)
        self.template_hint = QLabel()
        self.template_hint.setObjectName("panelHint")
        self.template_hint.setWordWrap(True)
        self.template_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.preview = QTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setTabChangesFocus(True)
        self.preview.setAccessibleName("新项目模板源码预览")
        self.preview.setMaximumHeight(140)
        self.source_toggle = QPushButton("查看模板源码")
        self.source_toggle.setCheckable(True)
        self.source_toggle.setAutoDefault(False)
        self.source_toggle.toggled.connect(self.preview.setVisible)
        self.preview.hide()
        self.layout_preview = QLabel("选择模板后查看排版示例")
        self.layout_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.layout_preview.setWordWrap(True)
        self.layout_preview.setMinimumHeight(200)
        self.layout_preview.setAccessibleName("模板排版示例（非当前项目编译结果）")
        self.advanced_toggle = QPushButton("高级设置")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setAutoDefault(False)
        try:
            self._preview_hashes = json.loads(asset_path("template-previews/manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._preview_hashes = {}
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self._build()
        self.parent_edit.textChanged.connect(self._update_destination)
        self.name_edit.textChanged.connect(self._update_destination)
        self.template_combo.currentIndexChanged.connect(self._update_template)
        self.template_list.currentItemChanged.connect(self._on_template_list_changed)
        self.language_combo.currentIndexChanged.connect(self._filter_templates)
        self.engine_combo.currentIndexChanged.connect(self._update_engine_hint)
        self._update_destination()
        self._filter_templates()

    def _filter_templates(self) -> None:
        previous = self.template_combo.currentData()
        language = self.language_combo.currentText()
        self.template_combo.blockSignals(True)
        self.template_list.blockSignals(True)
        self.template_combo.clear()
        self.template_list.clear()
        self.template_combo.addItem("请选择要写的内容…", None)
        for template in self._templates.values():
            if language == "全部语言" or template.language == language:
                self.template_combo.addItem(f"{template.title} · {template.language}", template.key)
                badge = template_badge(template.key)
                item = QListWidgetItem(f"{template.title}   [{badge}] · {template.language}")
                item.setData(Qt.ItemDataRole.UserRole, template.key)
                item.setToolTip(template.description)
                self.template_list.addItem(item)
        self.template_combo.setCurrentIndex(max(0, self.template_combo.findData(previous)))
        self.template_combo.blockSignals(False)
        self.template_list.blockSignals(False)
        self._update_template()

    def _on_template_list_changed(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        if current is None:
            return
        key = current.data(Qt.ItemDataRole.UserRole)
        index = self.template_combo.findData(key)
        if index >= 0 and self.template_combo.currentIndex() != index:
            self.template_combo.setCurrentIndex(index)

    def _sync_template_list(self, key: str | None) -> None:
        self.template_list.blockSignals(True)
        matched = False
        for row in range(self.template_list.count()):
            item = self.template_list.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == key:
                self.template_list.setCurrentRow(row)
                matched = True
                break
        if not matched:
            self.template_list.clearSelection()
            self.template_list.setCurrentRow(-1)
        self.template_list.blockSignals(False)

    def values(self) -> ProjectInitSpec:
        key = str(self.template_combo.currentData())
        if key not in self._templates:
            raise ValueError("请先选择要写的内容，再创建项目。")
        suggested = parse_magic_comments(self._templates[key].text).program
        engine = self.selected_engine()
        profile = ProjectProfile(template=key, engine=(suggested.value if suggested else "")
                                 if engine is LaTeXEngine.AUTO else engine.value)
        return ProjectInitSpec(
            parent_dir=Path(self.parent_edit.text().strip() or str(Path.home())),
            project_name=self.name_edit.text().strip(),
            template_key=key,
            profile=profile if self.profile_enabled.isChecked() else None,
        )

    def selected_engine(self) -> LaTeXEngine:
        return LaTeXEngine(self.engine_combo.currentData())

    def _update_destination(self) -> None:
        self.error.clear()
        name = sanitize_project_name(self.name_edit.text())
        parent = Path(self.parent_edit.text().strip() or str(Path.home())).expanduser()
        changed = name != self.name_edit.text().strip()
        self.destination.setText(f"创建位置：{parent / name}\n"
                                 + (f"名称将调整为：{name}。" if changed else "")
                                 + "目标必须是新目录；已有文件夹不会覆盖。")

    def _update_template(self) -> None:
        """Template selection owns source/hash/image work; engine changes do not."""
        current_key = self.template_combo.currentData()
        self._sync_template_list(str(current_key) if current_key is not None else None)
        template = self._templates.get(str(current_key))
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(template is not None)
        self.layout_preview.clear()
        if template is None:
            self.preview.clear()
            self._update_engine_hint()
            self.layout_preview.setText("在左侧选择一个模板，\n即可预览首页排版样式")
            return
        self.preview.setPlainText(template.text)
        preview_file = asset_path(f"template-previews/{template.key}.png")
        digest = hashlib.sha256(template.text.encode("utf-8")).hexdigest()
        if self._preview_hashes.get(template.key) == digest:
            pixmap = QPixmap(str(preview_file))
            if not pixmap.isNull():
                ratio = self.devicePixelRatioF()
                pixmap = pixmap.scaled(round(290 * ratio), round(220 * ratio), Qt.AspectRatioMode.KeepAspectRatio,
                                      Qt.TransformationMode.SmoothTransformation)
                pixmap.setDevicePixelRatio(ratio)
                self.layout_preview.setPixmap(pixmap)
        if self.layout_preview.pixmap().isNull():
            self.layout_preview.setText("此模板暂无排版示例，可展开查看源码。\n创建后主动编译即可查看实际 PDF。")
        self._update_engine_hint()

    def _update_engine_hint(self) -> None:
        """Update availability copy without resetting preview selection or scroll."""
        template = self._templates.get(str(self.template_combo.currentData()))
        if template is None:
            self.template_hint.setText("先选择写作语言与模板。没有 LaTeX 环境也可以创建和编辑。")
            return
        suggested = parse_magic_comments(template.text).program
        engine = self.selected_engine()
        effective = suggested if engine is LaTeXEngine.AUTO and suggested else engine
        tools = getattr(self.parentWidget(), "toolchain", None)
        ready = tools.supports_engine(effective) if tools else False
        self.template_hint.setText(
            f"{template.description}\n"
            + ("本机已检测到可用工具。" if ready else "工具尚未就绪也可创建和编辑；之后通过环境医生查看安装指引。")
            + "创建不会运行编译器。首次编译由你主动触发。")

    def accept(self) -> None:
        try:
            self.created_project = initialize_project(self.values())
        except (OSError, ValueError) as exc:
            message = ("保存位置不存在，请选择已有文件夹。" if isinstance(exc, FileNotFoundError) else
                       "无法写入保存位置，请选择有写入权限的文件夹。" if isinstance(exc, PermissionError) else
                       str(exc))
            self.error.setText(f"未创建项目：{message}\n请检查保存位置或更换项目名称；当前输入已保留。")
            return
        super().accept()

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        intro = QLabel("选择要写的内容，创建后修改标题，再点击“正式编译”查看 PDF。")
        intro.setObjectName("panelHint")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        body = QWidget()
        columns = QHBoxLayout(body)
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(16)

        left = QWidget()
        form = QFormLayout(left)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.addRow("写作语言", self.language_combo)
        form.addRow("我要写", self.template_combo)
        form.addRow(self.template_list)
        form.addRow("保存位置", self._folder_row())
        form.addRow("项目名称", self.name_edit)
        form.addRow(self.destination)
        form.addRow(self.open_new_window)
        form.addRow(self.advanced_toggle)
        self.advanced = QWidget()
        advanced_form = QFormLayout(self.advanced)
        advanced_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        advanced_form.setContentsMargins(0, 4, 0, 0)
        advanced_form.addRow("编译器", self.engine_combo)
        advanced_form.addRow(self.profile_enabled)
        form.addRow(self.advanced)
        self.advanced.hide()
        self.advanced_toggle.toggled.connect(self.advanced.setVisible)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)
        preview_card = QFrame()
        preview_card.setObjectName("wizardPreviewCard")
        card_layout = QVBoxLayout(preview_card)
        card_layout.setContentsMargins(12, 10, 12, 10)
        card_layout.setSpacing(6)
        preview_title = QLabel("首页排版示例")
        preview_title.setObjectName("settingsGroupTitle")
        note = QLabel("模板首页的静态示例（非当前项目 PDF），创建后请主动编译。")
        note.setObjectName("panelHint")
        note.setWordWrap(True)
        card_layout.addWidget(preview_title)
        card_layout.addWidget(self.layout_preview, 1)
        card_layout.addWidget(note)
        right_layout.addWidget(preview_card)
        right_layout.addWidget(self.template_hint)
        right_layout.addWidget(self.source_toggle)
        right_layout.addWidget(self.preview)
        right_layout.addStretch()

        columns.addWidget(left, 5)
        columns.addWidget(right, 4)

        scroll = scrollable_panel(body)
        scroll.setObjectName("projectWizardScroll")
        scroll.followReadOnlyText(self.preview)
        layout.addWidget(scroll, 1)
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setText("创建项目")
        ok_button.setObjectName("primaryButton")
        ok_button.setStyleSheet(PRIMARY_BUTTON_STATE_STYLE)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        QWidget.setTabOrder(self.language_combo, self.template_combo)
        QWidget.setTabOrder(self.template_combo, self.parent_edit)

    def _folder_row(self) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        button = QPushButton("浏览")
        button.clicked.connect(self._browse_parent)
        layout.addWidget(self.parent_edit)
        layout.addWidget(button)
        return row

    def _browse_parent(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择保存位置", self.parent_edit.text())
        if folder:
            self.parent_edit.setText(folder)


class BibEntryDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("添加引用")
        self.type_combo = QComboBox()
        self.type_combo.addItems(["article", "book", "misc", "online"])
        self.key_edit = QLineEdit()
        self.author_edit = QLineEdit()
        self.title_edit = QLineEdit()
        self.year_edit = QLineEdit()
        self.journal_edit = QLineEdit()
        self.publisher_edit = QLineEdit()
        self.url_edit = QLineEdit()
        self._build()

    def values(self) -> BibEntrySpec:
        return BibEntrySpec(
            entry_type=self.type_combo.currentText(),
            key=self.key_edit.text().strip(),
            author=self.author_edit.text().strip(),
            title=self.title_edit.text().strip(),
            year=self.year_edit.text().strip(),
            journal=self.journal_edit.text().strip(),
            publisher=self.publisher_edit.text().strip(),
            url=self.url_edit.text().strip(),
        )

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.addRow("类型", self.type_combo)
        form.addRow("Bib key", self.key_edit)
        form.addRow("作者", self.author_edit)
        form.addRow("标题", self.title_edit)
        form.addRow("年份", self.year_edit)
        form.addRow("期刊", self.journal_edit)
        form.addRow("出版社", self.publisher_edit)
        form.addRow("URL", self.url_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class BibImportDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("快速导入引用")
        self.input_edit = QTextEdit()
        self.input_edit.setPlaceholderText("粘贴 BibTeX、DOI、arXiv ID、URL 或文献标题")
        self.input_edit.setMinimumHeight(180)
        self.online_check = QCheckBox("联网获取真实元数据（仅 DOI/arXiv，需要联网）")
        self._build()

    def text(self) -> str:
        return self.input_edit.toPlainText().strip()

    def online(self) -> bool:
        return self.online_check.isChecked()

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        hint = QLabel("默认离线：DOI/arXiv/URL 会先生成可编辑 BibTeX 骨架。勾选下方选项可联网抓取真实元数据，只会发送你输入的标识符。")
        hint.setObjectName("panelHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addWidget(self.input_edit)
        layout.addWidget(self.online_check)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class ReferencesPanel(QWidget):
    loadRequested = Signal()
    addReferenceRequested = Signal()
    importReferenceRequested = Signal()
    refreshRequested = Signal()
    citeRequested = Signal(str)
    checkRequested = Signal()
    cancelCheckRequested = Signal()
    locationRequested = Signal(int, int)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("referencesPanel")
        self._quick_entries = ()
        self._project_entries = None
        self._quick_identity = None
        self._library_hint = "快捷库：未加载"
        self._quick_hint = self._library_hint
        outer = QVBoxLayout(self)
        self.reference_tabs = QTabWidget()
        outer.addWidget(self.reference_tabs)
        library = QWidget()
        layout = QVBoxLayout(library)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        buttons = ButtonFlowLayout()
        self.add_button = QPushButton("添加")
        self.import_button = QPushButton("导入")
        self.refresh_button = QPushButton("刷新")
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.import_button)
        buttons.addWidget(self.refresh_button)
        layout.addLayout(buttons)

        self.load_button = QPushButton("加载项目文献")
        self.load_button.setToolTip("只读加载项目声明的文献库及未保存的 BibTeX；不联网、不保存、不编译。")
        self.load_button.clicked.connect(self.loadRequested.emit)
        layout.addWidget(self.load_button)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索标题、作者、年份或 Bib key")
        self.search_edit.setAccessibleName("本地文献检索")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._filter_references)
        layout.addWidget(self.search_edit)

        self.library_path = QLineEdit()
        self.library_path.setReadOnly(True)
        self.library_path.setAccessibleName("当前文献检索范围的实际读取路径")
        self.library_path.setPlaceholderText("打开已保存文档后显示快捷库路径")
        layout.addWidget(self.library_path)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Bib key", "标题", "作者", "年份", "来源"])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(130)
        self._card_delegate = _ReferenceCardDelegate(self.table)
        self.table.setItemDelegateForColumn(0, self._card_delegate)
        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        layout.addWidget(self.table, 1)
        self.reference_detail = QPlainTextEdit()
        self.reference_detail.setReadOnly(True)
        self.reference_detail.setAccessibleName("所选文献的完整信息")
        self.reference_detail.setMaximumHeight(96)
        self.table.itemSelectionChanged.connect(self._show_reference_detail)
        layout.addWidget(self.reference_detail)

        self.status_label = QLabel("未加载引用")
        self.status_label.setObjectName("panelHint")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.insert_button = QPushButton("插入引用")
        self.insert_button.setToolTip("在当前正文光标处插入 \\cite{...}")
        self.insert_button.setObjectName("primaryButton")
        self.insert_button.setStyleSheet(PRIMARY_BUTTON_STATE_STYLE)
        layout.addWidget(self.insert_button)

        self.check_button = QPushButton("检查引用")
        self.check_button.setToolTip("只读检查当前项目引用；不保存、不编译、不联网。")
        self.check_button.clicked.connect(self.checkRequested.emit)
        layout.addWidget(self.check_button)
        self.reference_tabs.addTab(library, "文献检索")
        QWidget.setTabOrder(self.table, self.insert_button)
        QWidget.setTabOrder(self.insert_button, self.reference_detail)
        QWidget.setTabOrder(self.reference_detail, self.check_button)
        self._update_table_presentation()

        health = QWidget()
        health_layout = QVBoxLayout(health)
        health_buttons = ButtonFlowLayout()
        self.check_refresh_button = QPushButton("重新检查")
        self.check_refresh_button.clicked.connect(self.checkRequested.emit)
        self.check_cancel_button = QPushButton("取消")
        self.check_cancel_button.clicked.connect(self.cancelCheckRequested.emit)
        health_buttons.addWidget(self.check_refresh_button)
        health_buttons.addWidget(self.check_cancel_button)
        health_layout.addLayout(health_buttons)
        self.check_status = QLabel("尚未检查；不保存、不编译、不联网。")
        self.check_status.setTextFormat(Qt.TextFormat.PlainText)
        self.check_status.setWordWrap(True)
        health_layout.addWidget(self.check_status)
        self.health_table = QTableWidget(0, 3)
        self.health_table.setHorizontalHeaderLabels(["状态", "规则", "Bib key"])
        self.health_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.health_table.setTabKeyNavigation(False)
        self.health_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.health_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.health_table.setWordWrap(False)
        self.health_table.verticalHeader().setVisible(False)
        self.health_table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.health_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.health_table.itemSelectionChanged.connect(self._show_citation_detail)
        health_layout.addWidget(self.health_table)
        self.check_detail = QPlainTextEdit()
        self.check_detail.setReadOnly(True)
        self.check_detail.setMinimumHeight(100)
        health_layout.addWidget(self.check_detail)
        self.check_locations = QListWidget()
        self.check_locations.itemActivated.connect(lambda _item: self._locate_citation())
        health_layout.addWidget(self.check_locations)
        self.check_locate_button = QPushButton("定位所选位置")
        self.check_locate_button.clicked.connect(self._locate_citation)
        health_layout.addWidget(self.check_locate_button)
        self.reference_tabs.addTab(health, "引用检查")
        self.citation_report = None
        self._citation_scope = None
        self._citation_checked_at = ""
        self.set_check_pending("尚未检查；不保存、不编译、不联网。")

        self.add_button.clicked.connect(self.addReferenceRequested.emit)
        self.import_button.clicked.connect(self.importReferenceRequested.emit)
        self.refresh_button.clicked.connect(self.refreshRequested.emit)
        self.insert_button.clicked.connect(self._emit_cite)
        self.table.cellDoubleClicked.connect(lambda _row, _column: self._emit_cite())

    def set_references(self, keys: list[str], undefined: set[str] | None = None, *,
                       library_path: Path | None = None, bib_text: str = "") -> None:
        if self._project_entries is None:
            self.library_path.setText(str(library_path) if library_path is not None else "")
        identity = (tuple(keys), library_path, bib_text)
        changed = identity != self._quick_identity
        if changed:
            self._quick_identity = identity
            scan = parse_bibliography(bib_text)
            rows = reference_entries(scan.entries, library_path) if library_path else ()
            known = {row.key for row in rows}
            self._quick_entries = rows + tuple(ReferenceEntry(key, source=library_path) for key in keys if key not in known)
            self._quick_hint = ("快捷库：当前文件目录的 references.bib；点击“加载项目文献”或“检查引用”查看项目声明的文献库。"
                                + ("未读取到条目不代表项目没有引用。" if not self._quick_entries else "")
                                + ("部分 BibTeX 未解析，仅显示已识别条目。" if not scan.complete else ""))
        if self._project_entries is None and changed:
            self._library_hint = self._quick_hint
            self._filter_references()

    def _show_reference_detail(self):
        row = self.table.currentRow()
        if row < 0 or not self.table.selectedItems():
            self.reference_detail.clear()
            return
        values = [self.table.item(row, column).text() for column in range(5)]
        self.reference_detail.setPlainText("\n".join(
            f"{label}：{value}" for label, value in zip(("Bib key", "标题", "作者", "年份", "来源"), values)))

    def eventFilter(self, watched, event):
        if watched in (self.table, self.table.viewport()) and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._update_table_presentation()
        return super().eventFilter(watched, event)

    def _update_table_presentation(self) -> None:
        width = self.table.viewport().width() if self.table.viewport().width() > 0 else self.table.width()
        compact = width < 420
        self._card_delegate.compact = compact
        self.table.horizontalHeader().setVisible(not compact)
        for column in range(1, 5):
            self.table.setColumnHidden(column, compact)
        if compact:
            self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            row_height = max(46, self.table.fontMetrics().height() * 2 + 14)
            self.table.verticalHeader().setDefaultSectionSize(row_height)
            for row in range(self.table.rowCount()):
                self.table.setRowHeight(row, row_height)
        else:
            self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            self.table.horizontalHeader().setStretchLastSection(True)
            row_height = max(28, self.table.fontMetrics().height() + 10)
            self.table.verticalHeader().setDefaultSectionSize(row_height)
            for row in range(self.table.rowCount()):
                self.table.setRowHeight(row, row_height)
        self.table.viewport().update()

    def _filter_references(self, *_args) -> None:
        entries = self._quick_entries if self._project_entries is None else self._project_entries
        rows = matching_references(entries, self.search_edit.text())
        blocked = self.table.blockSignals(True)
        self.table.setRowCount(0)
        for row, entry in enumerate(rows):
            self.table.insertRow(row)
            source = f"{entry.source}:{entry.line}" if entry.source else ""
            for column, value in enumerate((entry.key, entry.title, entry.author, entry.year, source)):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(row, column, item)
        self.table.blockSignals(blocked)
        self._update_table_presentation()
        self.reference_detail.clear()
        self.insert_button.setEnabled(bool(rows))
        if rows:
            self.table.selectRow(0)
        self.status_label.setText(f"{len(rows)} / {len(entries)} 条 · {self._library_hint} 字段按原文显示，不展开 BibTeX 宏。")
        self.status_label.setWordWrap(True)

    _CITATION_RULES = {
        "citation_missing": "未找到引用", "key_duplicate": "重复 key", "entry_unused": "未见静态使用（建议）",
        "entry_used": "已关联使用", "entry_usage_unknown": "使用范围未知", "bib_unparsed": "BibTeX 解析未完成",
        "citation_unparsed": "引用语法未解析", "dependency_unknown": "依赖范围未知",
        "input_unreadable": "输入不可读", "inputs_changed": "输入已变化", "root_unknown": "入口未知",
        "relation_missing": "未找到条目关联", "relation_unparsed": "条目关联未解析", "library_fallback": "约定位置回退库",
    }
    _CITATION_STATES = {"fail": "需处理", "unknown": "未知", "suggestion": "建议", "info": "信息"}
    _CITATION_HELP = {
        "citation_missing": "已读取的文献库未找到该 key；请定位使用处并核对拼写及文献库声明。",
        "key_duplicate": "多个条目使用同一个 key；请逐一核对定义，不会自动合并或删除。",
        "entry_unused": "在支持的静态语法中未见使用；这只是整理建议，请保留作者仍需要的文献。",
        "entry_used": "发现直接引用、nocite 或条目间关联；可定位定义及直接使用处。",
        "entry_usage_unknown": "检查范围不完整，不能据此认定该条目未使用。",
        "bib_unparsed": "部分 BibTeX 字段或结构未能解析；请查看技术原因并定位核对原文。",
        "citation_unparsed": "该处包含未支持或动态语法；不展开任意宏，也不据此判定编译失败。",
        "dependency_unknown": "无法确定完整的静态依赖范围；请核对入口、路径、动态声明及读取限制。",
        "input_unreadable": "相关输入缺失、受路径限制或无法安全读取；请选择仍可读取的关联源码位置。",
        "relation_missing": "未在已读取的文献库找到关联条目；请核对 crossref 等关联字段。",
        "relation_unparsed": "条目关联或别名未能静态解析，使用范围保持未知。",
        "library_fallback": "未找到明确的文献库声明，仅显示约定位置的快捷库，不能视为完整项目文献库。",
    }

    def set_check_pending(self, message, *, busy=False):
        self._project_entries = None
        quick_path = self._quick_identity[1] if self._quick_identity else None
        self.library_path.setText(str(quick_path) if quick_path else "")
        self._library_hint = self._quick_hint
        self._filter_references()
        self.citation_report = None
        self._citation_checked_at = ""
        self.health_table.setRowCount(0)
        self.check_detail.setPlainText(message)
        self.check_status.setText(message)
        self.check_status.setToolTip(message)
        self.check_locations.clear()
        self.check_locate_button.setEnabled(False)
        self.check_cancel_button.setEnabled(busy)

    def set_citation_report(self, report, scope, checked_at):
        self._citation_scope = scope
        self._citation_checked_at = checked_at
        self.citation_report = report
        self._project_entries = tuple(row for path, entry in report.bibliography
                                      for row in reference_entries((entry,), path))
        fallback = any(item.rule == "library_fallback" for item in report.items)
        coverage = "支持的静态声明" if report.complete else "范围不完整，仅列出已读取条目"
        self._library_hint = f"项目文献：{coverage}" + ("；使用约定位置回退库" if fallback else "")
        self.library_path.setText("；".join(str(path) for path in sorted({path for path, _entry in report.bibliography})))
        self._filter_references()
        self.health_table.blockSignals(True)
        self.health_table.clearSelection()
        self.health_table.setRowCount(len(report.items))
        for row, item in enumerate(report.items):
            for column, value in enumerate((self._CITATION_STATES.get(item.status, item.status),
                                            self._CITATION_RULES.get(item.rule, item.rule), item.key)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                self.health_table.setItem(row, column, cell)
        self.health_table.blockSignals(False)
        scope_label = "已检查支持的静态语法" if report.complete else "存在未解析或缺失输入"
        # Keep long timestamps/root names in the wrapping, copyable detail.
        # QLabel's longest-token minimum otherwise widens the whole dock.
        self.check_status.setText(f"检查完成 · {scope_label}；不是编译结果或学术合规证明。")
        self.check_status.setToolTip(f"检查记录：{checked_at}")
        self.check_cancel_button.setEnabled(False)
        self.check_detail.setPlainText(f"检查记录：{checked_at}\n输入身份：{report.input_id}\n选择规则查看位置。")
        self.check_locations.clear()
        self.check_locate_button.setEnabled(False)
        if report.items:
            self.health_table.selectRow(0)

    def _show_citation_detail(self):
        self.check_locations.clear()
        report = self.citation_report
        row = self.health_table.currentRow()
        if report is None or not 0 <= row < len(report.items):
            return
        item = report.items[row]
        title = self._CITATION_RULES.get(item.rule, item.rule)
        self.check_detail.setPlainText(
            f"{title} · {item.key}\n{self._CITATION_HELP.get(item.rule, title)}\n"
            f"技术记录：{item.message}\n检查记录：{self._citation_checked_at}\n输入身份：{report.input_id}\n"
            "只读检查；不展开任意宏，不评价文献真实性。未使用仅是静态建议，不自动删除。\n"
            "单文件 4 MiB、累计输入 32 MiB、2000 个输入；引用/条目、字段和关联各有 10000 项上限。\n"
            "缓冲区按本次内容检查，磁盘输入在结束前复核；这不是冻结备份。")
        modes = {path: kind for path, kind, _digest in report.inputs}
        for location in item.locations:
            label = location.path.relative_to(self._citation_scope).as_posix()
            mode = "缓冲区" if modes.get(location.path) == "buffer" else "磁盘/依赖位置"
            entry = QListWidgetItem(f"{label}:{location.line} · {mode}")
            entry.setToolTip(entry.text())
            self.check_locations.addItem(entry)
        self.check_locate_button.setEnabled(bool(item.locations))
        if item.locations:
            self.check_locations.setCurrentRow(0)

    def _locate_citation(self):
        row = self.health_table.currentRow()
        location = self.check_locations.currentRow()
        if self.citation_report is not None and row >= 0 and location >= 0:
            self.locationRequested.emit(row, location)

    def _emit_cite(self) -> None:
        row = self.table.currentRow()
        if row >= 0 and self.table.item(row, 0):
            self.citeRequested.emit(self.table.item(row, 0).text())


class OutlinePanel(QWidget):
    refreshRequested = Signal()
    jumpRequested = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("outlinePanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        self.refresh_button = QPushButton("刷新")
        layout.addWidget(self.refresh_button)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["标题", "类型", "行号"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table)

        self.status_label = QLabel("未加载大纲")
        self.status_label.setObjectName("panelHint")
        layout.addWidget(self.status_label)

        self.refresh_button.clicked.connect(self.refreshRequested.emit)
        self.table.cellDoubleClicked.connect(lambda row, _column: self._emit_jump(row))
        self.table.cellActivated.connect(lambda row, _column: self._emit_jump(row))
        enable_table_key_activation(self.table)
        self.table.setToolTip("方向键移动，空格选中当前行，Return/Enter 定位；Tab 切换控件。")

    def set_outline(self, items: list[OutlineItem]) -> None:
        current = self.table.item(self.table.currentRow(), 0)
        selected_line = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        scroll = self.table.verticalScrollBar().value()
        self.table.setRowCount(0)
        for item in items:
            row = self.table.rowCount()
            self.table.insertRow(row)
            title = QTableWidgetItem(f"{'  ' * max(0, item.level - 2)}{item.title}")
            title.setData(Qt.ItemDataRole.UserRole, item.line)
            title.setToolTip(f"{item.title}\n{item.command} · 第 {item.line} 行")
            self.table.setItem(row, 0, title)
            kind = {"part": "篇", "chapter": "章", "section": "节", "subsection": "小节",
                    "subsubsection": "三级节", "paragraph": "段", "subparagraph": "子段"}.get(item.command, item.command)
            self.table.setItem(row, 1, QTableWidgetItem(kind))
            self.table.setItem(row, 2, QTableWidgetItem(str(item.line)))
            if item.line == selected_line:
                self.table.setCurrentCell(row, 0)
        self.table.verticalScrollBar().setValue(scroll)
        self.status_label.setText(f"{len(items)} 个章节" if items else "未找到 section/subsection")

    def _emit_jump(self, row: int) -> None:
        item = self.table.item(row, 0)
        if item is None:
            return
        line = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(line, int):
            self.jumpRequested.emit(line)


class HistoryPanel(QWidget):
    compareRequested = Signal(str)
    refreshRequested = Signal()
    restoreRequested = Signal(str)
    checkpointRequested = Signal()
    checkpointRestoreRequested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("historyPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        buttons = ButtonFlowLayout()
        self.refresh_button = QPushButton("刷新")
        self.compare_button = QPushButton("与当前文本比较")
        self.compare_button.setEnabled(False)
        self.compare_button.setToolTip("只读比较所选历史与当前编辑器，包含未保存修改；不恢复、不保存、不编译。")
        self.compare_button.clicked.connect(self._emit_compare)
        self.restore_button = QPushButton("恢复")
        self.restore_button.setObjectName("primaryButton")
        self.restore_button.setStyleSheet(PRIMARY_BUTTON_STATE_STYLE)
        buttons.addWidget(self.refresh_button)
        buttons.addWidget(self.compare_button)
        buttons.addWidget(self.restore_button)
        layout.addLayout(buttons)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["时间", "类型", "大小"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table)

        self.status_label = QLabel("未加载历史")
        self.status_label.setObjectName("panelHint")
        layout.addWidget(self.status_label)

        self.checkpoint_button = QPushButton("创建项目检查点…")
        self.checkpoint_restore_button = QPushButton("检查点恢复为新目录…")
        layout.addWidget(self.checkpoint_button)
        layout.addWidget(self.checkpoint_restore_button)
        self.checkpoint_button.clicked.connect(self.checkpointRequested.emit)
        self.checkpoint_restore_button.clicked.connect(self.checkpointRestoreRequested.emit)
        self.refresh_button.clicked.connect(self.refreshRequested.emit)
        self.restore_button.clicked.connect(self._emit_restore)
        self.table.cellDoubleClicked.connect(lambda _row, _column: self._emit_restore())

    def set_snapshots(self, snapshots: list[HistorySnapshot], *, error: str = "") -> None:
        self.table.setRowCount(0)
        for snapshot in snapshots:
            row = self.table.rowCount()
            self.table.insertRow(row)
            time_item = QTableWidgetItem(snapshot.created_at.astimezone().strftime("%m-%d %H:%M"))
            time_item.setData(Qt.ItemDataRole.UserRole, str(snapshot.snapshot_path))
            self.table.setItem(row, 0, time_item)
            self.table.setItem(row, 1, QTableWidgetItem(snapshot.label))
            self.table.setItem(row, 2, QTableWidgetItem(f"{snapshot.size / 1024:.1f} KB"))
        self.status_label.setText(("历史不可用，原件保留：" + error) if error else (
            f"{len(snapshots)} 个文本快照（恢复时核对摘要）" if snapshots else "暂无文本快照"))
        self.status_label.setWordWrap(True)
        self.restore_button.setEnabled(bool(snapshots) and not error)
        self.compare_button.setEnabled(bool(snapshots) and not error)

    def _emit_compare(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            value = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            if isinstance(value, str):
                self.compareRequested.emit(value)

    def _emit_restore(self) -> None:
        selected = self.table.selectedItems()
        if not selected:
            return
        snapshot_path = self.table.item(selected[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        if isinstance(snapshot_path, str):
            self.restoreRequested.emit(snapshot_path)


class ProjectSearchPanel(QWidget):
    searchRequested = Signal(str, bool, bool)
    jumpRequested = Signal(str, int, int)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("projectSearchPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索当前项目")
        self.search_button = QPushButton("搜索")
        row.addWidget(self.search_edit)
        row.addWidget(self.search_button)
        layout.addLayout(row)

        options = QHBoxLayout()
        self.case_checkbox = QCheckBox("区分大小写")
        self.whole_word_checkbox = QCheckBox("全词")
        options.addWidget(self.case_checkbox)
        options.addWidget(self.whole_word_checkbox)
        options.addStretch()
        layout.addLayout(options)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["文件", "行号", "内容"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table)

        self.status_label = QLabel("未搜索")
        self.status_label.setObjectName("panelHint")
        layout.addWidget(self.status_label)

        self.search_button.clicked.connect(self._emit_search)
        self.search_edit.returnPressed.connect(self._emit_search)
        self.table.cellDoubleClicked.connect(lambda row, _column: self._emit_jump(row))
        self.table.cellActivated.connect(lambda row, _column: self._emit_jump(row))
        enable_table_key_activation(self.table)
        self.table.setToolTip("方向键移动，空格选中当前行，Return/Enter 定位；Tab 切换控件。")

    def set_results(self, project_dir: Path, results: list[ProjectSearchResult]) -> None:
        self.table.setRowCount(0)
        for result in results:
            row = self.table.rowCount()
            self.table.insertRow(row)
            try:
                label = result.file.relative_to(project_dir).as_posix()
            except ValueError:
                label = result.file.name
            file_item = QTableWidgetItem(label)
            file_item.setData(Qt.ItemDataRole.UserRole, str(result.file))
            file_item.setData(Qt.ItemDataRole.UserRole + 1, result.line)
            file_item.setData(Qt.ItemDataRole.UserRole + 2, result.column)
            self.table.setItem(row, 0, file_item)
            self.table.setItem(row, 1, QTableWidgetItem(str(result.line)))
            self.table.setItem(row, 2, QTableWidgetItem(result.excerpt))
        self.status_label.setText(f"{len(results)} 个结果" if results else "没有匹配")

    def _emit_search(self) -> None:
        self.searchRequested.emit(
            self.search_edit.text().strip(),
            self.case_checkbox.isChecked(),
            self.whole_word_checkbox.isChecked(),
        )

    def _emit_jump(self, row: int) -> None:
        item = self.table.item(row, 0)
        if item is None:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        line = item.data(Qt.ItemDataRole.UserRole + 1)
        column = item.data(Qt.ItemDataRole.UserRole + 2)
        if isinstance(path, str) and isinstance(line, int) and isinstance(column, int):
            self.jumpRequested.emit(path, line, column)


class ImagesPanel(QWidget):
    refreshRequested = Signal()
    insertRequested = Signal(str)
    checkRequested = Signal()
    cancelCheckRequested = Signal()
    locationRequested = Signal(int, int)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("imagesPanel")
        outer = QVBoxLayout(self)
        self.material_tabs = QTabWidget()
        outer.addWidget(self.material_tabs)
        inventory = QWidget()
        layout = QVBoxLayout(inventory)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        buttons = QHBoxLayout()
        self.refresh_button = QPushButton("刷新")
        self.insert_button = QPushButton("插入")
        self.insert_button.setObjectName("primaryButton")
        self.insert_button.setStyleSheet(PRIMARY_BUTTON_STATE_STYLE)
        buttons.addWidget(self.refresh_button)
        buttons.addWidget(self.insert_button)
        layout.addLayout(buttons)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["图片", "路径", "状态"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(54)
        self.table.setIconSize(_IMAGE_THUMBNAIL_SIZE)
        self._thumbnail_cache = _ImageThumbnailCache(
            max_entries=_IMAGE_THUMBNAIL_CACHE_LIMIT,
            target_size=self.table.iconSize(),
        )
        layout.addWidget(self.table)

        self.status_label = QLabel("未加载图片")
        self.status_label.setObjectName("panelHint")
        layout.addWidget(self.status_label)

        self.check_button = QPushButton("检查素材使用（只读）")
        self.check_button.clicked.connect(self.checkRequested.emit)
        layout.addWidget(self.check_button)
        self.material_tabs.addTab(inventory, "快捷浏览")
        health = QWidget()
        health_layout = QVBoxLayout(health)
        actions = QHBoxLayout()
        self.check_refresh_button = QPushButton("重新检查")
        self.check_refresh_button.clicked.connect(self.checkRequested.emit)
        self.check_cancel_button = QPushButton("取消")
        self.check_cancel_button.clicked.connect(self.cancelCheckRequested.emit)
        actions.addWidget(self.check_refresh_button)
        actions.addWidget(self.check_cancel_button)
        health_layout.addLayout(actions)
        self.check_status = QLabel()
        self.check_status.setWordWrap(True)
        health_layout.addWidget(self.check_status)
        self.health_table = QTableWidget(0, 2)
        self.health_table.setHorizontalHeaderLabels(["素材 / 引用", "状态"])
        self.health_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.health_table.setTabKeyNavigation(False)
        self.health_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.health_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.health_table.verticalHeader().setVisible(False)
        self.health_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.health_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.health_table.itemSelectionChanged.connect(self._show_material_detail)
        health_layout.addWidget(self.health_table)
        self.check_detail = QPlainTextEdit()
        self.check_detail.setReadOnly(True)
        self.check_detail.setMinimumHeight(100)
        health_layout.addWidget(self.check_detail)
        self.check_locations = QListWidget()
        self.check_locations.itemActivated.connect(lambda _item: self._locate_material())
        health_layout.addWidget(self.check_locations)
        self.check_locate_button = QPushButton("定位所选引用位置")
        self.check_locate_button.clicked.connect(self._locate_material)
        health_layout.addWidget(self.check_locate_button)
        self.material_tabs.addTab(health, "使用检查")
        self.material_report = None
        self._material_scope = None
        self.set_usage_pending("尚未检查；不保存、不编译、不联网。")

        self.refresh_button.clicked.connect(self.refreshRequested.emit)
        self.insert_button.clicked.connect(self._emit_insert)
        self.table.cellDoubleClicked.connect(lambda _row, _column: self._emit_insert())

    def set_assets(self, assets: list[ImageAsset]) -> None:
        self.table.setRowCount(0)
        for asset in assets:
            row = self.table.rowCount()
            self.table.insertRow(row)
            name_item = QTableWidgetItem(asset.path.name)
            name_item.setData(Qt.ItemDataRole.UserRole, asset.relative_path)
            icon = self._thumbnail_cache.icon_for(asset.path)
            if not icon.isNull():
                name_item.setIcon(icon)
            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, QTableWidgetItem(asset.relative_path))
            status = "使用待检查" if asset.used_count is None else f"{'已引用' if asset.used_count else '未引用'} ({asset.used_count})"
            self.table.setItem(row, 2, QTableWidgetItem(status))
        self.status_label.setText(f"{len(assets)} 张图片" if assets else "未找到图片资源")

    _MATERIAL_RULES = {
        "asset_present": "已找到引用位置", "asset_unused": "未见静态使用（建议）", "usage_unknown": "使用范围未知",
        "asset_changed": "内容有变化", "asset_missing": "引用文件缺失", "asset_candidate": "同内容候选",
        "asset_ambiguous": "多个候选", "asset_unknown": "素材状态未知", "source_unknown": "源码范围未知",
        "inputs_changed": "输入已变化",
    }
    _MATERIAL_STATES = {"info": "信息", "warning": "需核对", "fail": "需处理", "unknown": "未知", "suggestion": "建议"}

    def set_usage_pending(self, message, *, busy=False):
        self.material_report = None
        self.health_table.setRowCount(0)
        self.check_status.setText(message)
        self.check_detail.setPlainText(message)
        self.check_locations.clear()
        self.check_locate_button.setEnabled(False)
        self.check_cancel_button.setEnabled(busy)

    def set_material_report(self, report, scope, checked_at):
        self.material_report, self._material_scope = report, scope
        self.health_table.blockSignals(True)
        self.health_table.setRowCount(len(report.items))
        for row, item in enumerate(report.items):
            label = item.label[:512] or self._MATERIAL_RULES.get(item.rule, item.rule)
            for column, value in enumerate((label, self._MATERIAL_STATES.get(item.status, item.status))):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                self.health_table.setItem(row, column, cell)
        self.health_table.blockSignals(False)
        coverage = "已检查支持的静态路径" if report.complete else "存在未解析或不完整范围"
        self.check_status.setText(f"检查记录：{checked_at}\n{coverage}；位置数量不是 TeX 执行次数。")
        self.check_cancel_button.setEnabled(False)
        self.check_detail.setPlainText(f"输入身份：{report.input_id}\n选择素材查看说明和源码位置。")
        self.check_locations.clear()
        self.check_locate_button.setEnabled(False)
        if report.items:
            self.health_table.selectRow(0)

    def _show_material_detail(self):
        self.check_locations.clear()
        report, row = self.material_report, self.health_table.currentRow()
        if report is None or not 0 <= row < len(report.items):
            return
        item = report.items[row]
        title = self._MATERIAL_RULES.get(item.rule, item.rule)
        text = [f"{title} · {item.label[:2048]}", f"已发现的源码位置：{len(item.locations)} 处",
                "位置只按当前入口的受支持静态路径统计；未保存缓冲区替代相应磁盘源码。",
                "未使用仅为建议，不删除素材；同内容候选不证明移动，不自动改路径。"]
        if item.digest:
            text.append(f"本次内容 SHA-256：{item.digest}")
        if item.baseline:
            text.extend((f"本窗口上次可读记录：{item.baseline.observed_at}", f"此前 SHA-256：{item.baseline.digest}"))
        if item.candidates:
            text.append("候选：" + "、".join(path.relative_to(self._material_scope).as_posix() for path in item.candidates)[:2048])
        text.extend((f"技术记录：{item.message[:2048]}", f"输入身份：{report.input_id}",
                     "源码单文件 4 MiB、累计 32 MiB；素材单文件 64 MiB、累计 256 MiB。结束复核另有同额预算。",
                     "最多 2000 个输入/目录条目、10000 个静态引用；不展开任意宏，超限为未知。",
                     "这是可刷新、可失效的观察记录，不是冻结备份或图片格式有效性证明。"))
        self.check_detail.setPlainText("\n".join(text))
        modes = {path: kind for path, kind, _digest in report.sources}
        for location in item.locations:
            mode = "缓冲区" if modes.get(location.path) == "buffer" else "磁盘源码"
            self.check_locations.addItem(f"{location.path.relative_to(self._material_scope).as_posix()}:{location.line} · {mode}")
        self.check_locate_button.setEnabled(bool(item.locations))
        if item.locations:
            self.check_locations.setCurrentRow(0)

    def _locate_material(self):
        row, location = self.health_table.currentRow(), self.check_locations.currentRow()
        if self.material_report is not None and row >= 0 and location >= 0:
            self.locationRequested.emit(row, location)

    def _emit_insert(self) -> None:
        selected = self.table.selectedItems()
        if not selected:
            return
        rel_path = self.table.item(selected[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        if isinstance(rel_path, str):
            self.insertRequested.emit(rel_path)


class LabelsPanel(QWidget):
    refreshRequested = Signal()
    referenceRequested = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("labelsPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        self.refresh_button = QPushButton("刷新")
        layout.addWidget(self.refresh_button)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["标签", "类型", "行号"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table)

        self.status_label = QLabel("未加载标签")
        self.status_label.setObjectName("panelHint")
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.ref_button = QPushButton("ref")
        self.autoref_button = QPushButton("autoref")
        self.eqref_button = QPushButton("eqref")
        buttons.addWidget(self.ref_button)
        buttons.addWidget(self.autoref_button)
        buttons.addWidget(self.eqref_button)
        layout.addLayout(buttons)

        self.refresh_button.clicked.connect(self.refreshRequested.emit)
        self.ref_button.clicked.connect(lambda: self._emit_reference("ref"))
        self.autoref_button.clicked.connect(lambda: self._emit_reference("autoref"))
        self.eqref_button.clicked.connect(lambda: self._emit_reference("eqref"))
        self.table.cellDoubleClicked.connect(lambda _row, _column: self._emit_reference("ref"))

    def set_labels(self, labels: list[LabelInfo], duplicates: set[str], undefined: set[str]) -> None:
        self.table.setRowCount(0)
        for label in labels:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(label.name))
            self.table.setItem(row, 1, QTableWidgetItem(label.kind))
            self.table.setItem(row, 2, QTableWidgetItem(str(label.line)))
        parts = [f"{len(labels)} 个标签"]
        if duplicates:
            parts.append(f"重复：{', '.join(sorted(duplicates))}")
        if undefined:
            parts.append(f"未定义 refs：{', '.join(sorted(undefined))}")
        self.status_label.setText(" | ".join(parts))

    def _emit_reference(self, command: str) -> None:
        selected = self.table.selectedItems()
        if selected:
            self.referenceRequested.emit(selected[0].text(), command)
