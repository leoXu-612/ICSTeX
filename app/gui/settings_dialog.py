from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app.core.latex_tools import LaTeXEngine
from app.core.settings import AppPreferences
from app.core.ui_labels import format_ocr_status
from app.gui.theme import PRIMARY_BUTTON_STATE_STYLE


class SettingsDialog(QDialog):
    def __init__(self, preferences: AppPreferences, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.engine_combo = QComboBox()
        for engine in LaTeXEngine:
            self.engine_combo.addItem(engine.display_name, engine.value)
        index = self.engine_combo.findData(preferences.default_engine.value)
        self.engine_combo.setCurrentIndex(max(index, 0))

        self.auto_compile_check = QCheckBox("开启自动编译")
        self.auto_compile_check.setChecked(preferences.auto_compile)
        self.fast_preview_check = QCheckBox("自动编译使用快速图片预览")
        self.fast_preview_check.setToolTip("仅预览使用本地代理图；手动编译和导出始终使用原图。")
        self.fast_preview_check.setChecked(preferences.fast_preview)
        self.save_debounce_spin = _spin(200, 5000, preferences.save_debounce_ms, 100, " ms")
        self.compile_debounce_spin = _spin(300, 10000, preferences.compile_debounce_ms, 100, " ms")
        self.font_size_spin = _spin(9, 28, preferences.editor_font_size, 1, " pt")
        self.auto_item_check = QCheckBox("自动续写 \\item")
        self.auto_item_check.setChecked(preferences.auto_item)
        self.auto_environment_check = QCheckBox("自动补全 \\begin / \\end")
        self.auto_environment_check.setChecked(preferences.auto_environment)
        self.auto_pairs_check = QCheckBox("自动配对括号")
        self.auto_pairs_check.setChecked(preferences.auto_pairs)
        self.snippets_check = QCheckBox("启用 snippets")
        self.snippets_check.setChecked(preferences.snippets)
        self.soft_wrap_check = QCheckBox("源码自动换行")
        self.soft_wrap_check.setToolTip("长行接近源码窗口边缘时自动折行，避免左右拖动查看代码。")
        self.soft_wrap_check.setChecked(preferences.soft_wrap)
        self._ocr_mgr = None
        self._build()

    def values(self) -> AppPreferences:
        return AppPreferences(
            default_engine=LaTeXEngine(str(self.engine_combo.currentData())),
            auto_compile=self.auto_compile_check.isChecked(),
            fast_preview=self.fast_preview_check.isChecked(),
            save_debounce_ms=self.save_debounce_spin.value(),
            compile_debounce_ms=self.compile_debounce_spin.value(),
            editor_font_size=self.font_size_spin.value(),
            auto_item=self.auto_item_check.isChecked(),
            auto_environment=self.auto_environment_check.isChecked(),
            auto_pairs=self.auto_pairs_check.isChecked(),
            snippets=self.snippets_check.isChecked(),
            soft_wrap=self.soft_wrap_check.isChecked(),
        )

    def _build(self) -> None:
        self.resize(520, 540)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        compile_title = QLabel("编译与预览")
        compile_title.setObjectName("settingsGroupTitle")
        layout.addWidget(compile_title)
        compile_form = QFormLayout()
        compile_form.setHorizontalSpacing(14)
        compile_form.setVerticalSpacing(8)
        compile_form.addRow("默认编译器", self.engine_combo)
        compile_form.addRow("自动保存延迟", self.save_debounce_spin)
        compile_form.addRow("自动编译延迟", self.compile_debounce_spin)
        layout.addLayout(compile_form)
        compile_checks = QHBoxLayout()
        compile_checks.setSpacing(18)
        compile_checks.addWidget(self.auto_compile_check)
        compile_checks.addWidget(self.fast_preview_check)
        compile_checks.addStretch()
        layout.addLayout(compile_checks)

        editor_title = QLabel("编辑体验")
        editor_title.setObjectName("settingsGroupTitle")
        layout.addWidget(editor_title)
        editor_form = QFormLayout()
        editor_form.setHorizontalSpacing(14)
        editor_form.setVerticalSpacing(8)
        editor_form.addRow("编辑器字号", self.font_size_spin)
        layout.addLayout(editor_form)
        editor_checks = QGridLayout()
        editor_checks.setContentsMargins(0, 2, 0, 4)
        editor_checks.setHorizontalSpacing(18)
        editor_checks.setVerticalSpacing(6)
        editor_checks.addWidget(self.auto_item_check, 0, 0)
        editor_checks.addWidget(self.auto_environment_check, 0, 1)
        editor_checks.addWidget(self.auto_pairs_check, 1, 0)
        editor_checks.addWidget(self.snippets_check, 1, 1)
        editor_checks.addWidget(self.soft_wrap_check, 2, 0)
        layout.addLayout(editor_checks)

        ocr_card = QFrame()
        ocr_card.setObjectName("wizardPreviewCard")
        ocr_layout = QVBoxLayout(ocr_card)
        ocr_layout.setContentsMargins(12, 10, 12, 10)
        ocr_layout.setSpacing(6)
        ocr_title = QLabel("可选本地识别")
        ocr_title.setObjectName("settingsGroupTitle")
        ocr_hint = QLabel("不影响核心写作与本地编译功能；模型与识别均在本机运行。")
        ocr_hint.setObjectName("panelHint")
        ocr_hint.setWordWrap(True)
        self.ocr_status = QLabel("公式识别 (pix2tex)：检测中…")
        self.ocr_status.setWordWrap(True)
        self.text_ocr_status = QLabel("文字识别 (RapidOCR)：检测中…")
        self.text_ocr_status.setWordWrap(True)
        self.ocr_install_button = QPushButton("安装（约 1.2GB 依赖 + 116MB 模型）")
        self.ocr_remove_button = QPushButton("移除")
        self.ocr_install_button.clicked.connect(self._ocr_install)
        self.ocr_remove_button.clicked.connect(self._ocr_remove)
        ocr_row = QHBoxLayout()
        ocr_row.addWidget(self.ocr_install_button)
        ocr_row.addWidget(self.ocr_remove_button)
        ocr_row.addStretch()
        license_label = QLabel("模型权重许可 CC BY-NC-SA；仅本地使用，不随项目/导出包分发。")
        license_label.setObjectName("panelHint")
        license_label.setWordWrap(True)
        ocr_layout.addWidget(ocr_title)
        ocr_layout.addWidget(ocr_hint)
        ocr_layout.addWidget(self.ocr_status)
        ocr_layout.addWidget(self.text_ocr_status)
        ocr_layout.addLayout(ocr_row)
        ocr_layout.addWidget(license_label)
        layout.addWidget(ocr_card)
        self._refresh_ocr_status()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if ok_button is not None:
            ok_button.setText("保存设置")
            ok_button.setObjectName("primaryButton")
            ok_button.setStyleSheet(PRIMARY_BUTTON_STATE_STYLE)
        if cancel_button is not None:
            cancel_button.setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _get_ocr_manager(self):
        if self._ocr_mgr is None:
            from app.optional_tools.pix2tex.manager import OcrManager

            self._ocr_mgr = OcrManager(self)
            self._ocr_mgr.status_changed.connect(lambda _state: self._refresh_ocr_status())
            self._ocr_mgr.install_finished.connect(lambda _ok, _state: self._refresh_ocr_status())
        return self._ocr_mgr

    def _refresh_ocr_status(self) -> None:
        manager = self._get_ocr_manager()
        status_text = format_ocr_status(manager.status()) if manager else "未安装"
        self.ocr_status.setText(f"公式识别 (pix2tex)：{status_text}")
        from app.services.recognition.runtime_manager import detect

        detected = detect()
        rapid = detected.get("rapidocr", {})
        self.text_ocr_status.setText(
            f"文字识别 (RapidOCR)：{'已安装' if rapid.get('installed') else '未安装'}"
            + ("（模型缺失）" if rapid.get("installed") and not rapid.get("manifest") else "")
        )

    def _ocr_install(self) -> None:
        self._get_ocr_manager().install(with_models=True)
        self.ocr_status.setText("公式识别 (pix2tex)：安装中…")

    def _ocr_remove(self) -> None:
        self._get_ocr_manager().remove()
        self.ocr_status.setText("公式识别 (pix2tex)：移除中…")


def _spin(low: int, high: int, value: int, step: int, suffix: str) -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(low, high)
    spin.setValue(value)
    spin.setSingleStep(step)
    spin.setSuffix(suffix)
    return spin
