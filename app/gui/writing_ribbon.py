"""Rehouse existing writing controls in a compact, horizontal task ribbon."""
from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QMenu, QScrollArea, QTabBar, QTabWidget,
                               QToolBar, QToolButton, QVBoxLayout, QWidget)

from app.gui.icons import icon


class _CommandTabBar(QTabBar):
    """Keep tab-page geometry below the existing corner command toolbar."""
    def __init__(self, commands):
        super().__init__()
        self._commands = commands

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(max(hint.height(), self._commands.sizeHint().height()))
        return hint


class WritingRibbon(QToolBar):
    def __init__(self, window, formatting):
        super().__init__("写作功能", window)
        self._fit_pending = False
        self.setObjectName("writingRibbon")
        self.setMovable(False)
        self.layout().setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setTabBar(_CommandTabBar(window.main_toolbar))
        self.tabs.setObjectName("writingRibbonTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.setAccessibleName("写作功能：写作、插入、引用、检查、视图")
        self.tabs.tabBar().setExpanding(False)
        self.tabs.setMinimumWidth(0)
        format_page = QWidget()
        layout = QVBoxLayout(format_page)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(0)
        layout.addWidget(formatting.scope_bar)
        self.tabs.addTab(self._scroll(format_page), "写作")
        insertion = QWidget()
        row = QHBoxLayout(insertion)
        row.setContentsMargins(0, 0, 8, 0)
        row.setSpacing(4)
        row.addWidget(window.insert_panel)
        divider = QFrame(insertion)
        divider.setObjectName("ribbonDivider")
        divider.setFrameShape(QFrame.Shape.NoFrame)
        divider.setFixedHeight(28)
        row.addWidget(divider)
        # Templates are a secondary operation, not another permanent task tab.
        self.template_popup = self._popup(window, window.templates_panel)
        templates = QToolButton(insertion)
        templates.setText("模板")
        templates.setIcon(icon("layout-template", size=15))
        templates.setIconSize(QSize(15, 15))
        templates.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        templates.setToolTip("打开文档模板管理：新建、导入、导出或保存当前为模板")
        templates.clicked.connect(lambda: self._show_popup(self.template_popup, templates))
        row.addWidget(templates)
        row.addStretch(1)
        self.tabs.addTab(self._scroll(insertion), "插入")
        references = self._actions_page()
        for title, icon_name, index in (("文献与引用", "book-open", 5), ("标签与交叉引用", "tag", 6)):
            action = references.addAction(icon(icon_name, size=15), title)
            action.triggered.connect(lambda _checked=False, index=index: self.show_information(window, index))
        self.tabs.addTab(references, "引用")
        checks = self._actions_page()
        for action in (window.word_count_action, window.health_check_action,
                       window.submission_check_action, window.console_action):
            checks.addAction(action)
        window.console_button = checks.widgetForAction(window.console_action)
        self.tabs.addTab(checks, "检查")
        views = self._actions_page()
        for action in (window.toolbox_action, window.sync_pdf_action, window.settings_action):
            views.addAction(action)
        self.tabs.addTab(views, "视图")
        # Keep one QAction/one widget per persistent command. Reparenting the
        # existing toolbar preserves signals and auto-compile authorization.
        window.removeToolBar(window.main_toolbar)
        self.tabs.setCornerWidget(window.main_toolbar, Qt.Corner.TopRightCorner)
        window.main_toolbar.show()
        if hasattr(window, "_sync_stop_button"):
            window._sync_stop_button()
        export_menu = window.main_toolbar.widgetForAction(window.export_pdf_action).menu()
        export_menu.addSeparator()
        self.export_popup = self._popup(window, window.pdf_panel.export_status)
        export_menu.addAction("自动导出详情").triggered.connect(
            lambda: self._show_popup(self.export_popup, window.main_toolbar))
        self.addWidget(self.tabs)
        window.addToolBar(self)
        self.setVisible(False)
        self.tabs.currentChanged.connect(self._fit_page)

    @staticmethod
    def _popup(window, content):
        # A normal Qt parent/layout owns the reused widget for its full lifetime;
        # no QWidgetAction temporarily transfers ownership while menus open.
        popup = QWidget(window, Qt.WindowType.Popup)
        layout = QVBoxLayout(popup)
        layout.addWidget(content)
        return popup

    @staticmethod
    def _show_popup(popup, anchor):
        popup.move(anchor.mapToGlobal(QPoint(0, anchor.height())))
        popup.show()

    @staticmethod
    def show_information(window, index):
        window.sidebar_tabs.setCurrentIndex(index)
        window.source_panels.set_toolbox(True)

    @staticmethod
    def _actions_page():
        bar = QToolBar()
        bar.setMovable(False)
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        bar.layout().setContentsMargins(8, 2, 8, 2)
        return bar

    @staticmethod
    def _scroll(widget):
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setWidget(widget)
        return area

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.tabs.setFixedWidth(max(100, self.width()))
        self._fit_page()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange)
                and hasattr(self, "tabs") and not self._fit_pending):
            # Scale can change without a window resize. Child control hints
            # settle after the parent's style event; fit once at that boundary.
            self._fit_pending = True
            QTimer.singleShot(0, self, self._fit_page)

    def _fit_page(self, *_):
        """Size the active row with a steady single-row baseline to avoid tab jitter."""
        self._fit_pending = False
        page = self.tabs.currentWidget()
        content = page.widget() if isinstance(page, QScrollArea) else page
        manager = getattr(QApplication.instance(), "ui_scale_manager", None)
        scale = manager.scale if manager is not None else 1.0
        min_row = round(36 * scale)
        height = max(min_row, content.minimumSizeHint().height())
        if content.hasHeightForWidth():
            height = max(height, content.heightForWidth(max(100, self.tabs.width() - 8)))
        scroll = (page.horizontalScrollBar().sizeHint().height()
                  if isinstance(page, QScrollArea)
                  and content.minimumSizeHint().width() > self.tabs.width() - 4 else 0)
        # The scale manager assigns standalone toolbars a control-height floor.
        # A corner widget is positioned using sizeHint, so that separate minimum
        # would extend below the tab header. Its own controls already size it.
        self.tabs.cornerWidget(Qt.Corner.TopRightCorner).setMinimumHeight(0)
        header = max(self.tabs.tabBar().sizeHint().height(),
                     self.tabs.cornerWidget(Qt.Corner.TopRightCorner).sizeHint().height())
        # QTabWidget reads the tab bar's size hint, not its minimum height, to
        # position the page. The tab bar includes the taller corner controls.
        self.tabs.tabBar().updateGeometry()
        self.tabs.setFixedHeight(header + height + scroll + 4)
