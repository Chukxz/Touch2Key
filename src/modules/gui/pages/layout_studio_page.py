"""
HUD Layout Editor hosting the visual Plotter canvas, Profile Management, and SQLite layout synchronization.
"""

from __future__ import annotations

import logging
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from PIL import Image
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from modules.core.pipeline import PipelineConfig
from modules.database import (
    delete_unreferenced_desktop_image,
    reset_layout_zones_to_app_settings,
    store,
)
from modules.database.config_io import (
    export_bundle,
    export_layout_json,
    export_settings_toml,
    import_any,
    safe_filename,
)
from modules.database.repositories import DuplicateNameError
from modules.gui.widgets.layouts_plotter_widget import LayoutsPlotterWidget
from modules.scripts.adb_screen_capture import capture_android_screen
from modules.utils import (
    CIRCLE,
    DEADZONE_MAX,
    DEADZONE_MIN,
    HYSTERESIS_MAX,
    HYSTERESIS_MIN,
    IMAGES_FOLDER,
    JSONS_FOLDER,
    MAX_BEZEL_DP,
    MAX_PRIORITY,
    MIN_BEZEL_DP,
    MIN_PRIORITY,
    MOUSE_WHEEL_SIMULATOR_CODE,
    PROFILES_FOLDER,
    RECTANGLE,
    SENSITIVITY_MAX,
    SENSITIVITY_MIN,
    SPRINT_DISTANCE_CODE,
    MapperEvent,
    make_copy_name,
)

if TYPE_CHECKING:
    from modules.utils import MapperEventDispatcher

logger = logging.getLogger("modules.gui.layout_studio_page")

STATIC_HELP = (
    "<b>Help:</b> "
    "<span style='color: palette(highlight);'>Ctrl+S</span> / <span style='color: palette(highlight);'>F12</span> Save | "
    "<span style='color: palette(highlight);'>Ctrl+Shift+S</span> Save As Copy | "
    "<span style='color: palette(highlight);'>Ctrl+F</span> Find | "
    "<span style='color: palette(highlight);'>Esc</span> Cancel/Reset | "
    "<span style='color: palette(highlight);'>F4</span> Overlays | "
    "<span style='color: palette(highlight);'>F6</span> Circle | "
    "<span style='color: palette(highlight);'>F7</span> Rect | "
    "<span style='color: palette(highlight);'>F8</span> Discard Changes | "
    "<span style='color: palette(highlight);'>F9</span> Print Shapes | "
    "<span style='color: palette(highlight);'>F10</span> Desktop View | "
    "<span style='color: palette(highlight);'>F11</span> Delete All | "
    "<span style='color: palette(highlight);'>Del</span> Delete | "
    "<span style='color: palette(highlight);'>[</span> Bind Sprint | "
    "<span style='color: palette(highlight);'>]</span> Bind Mousewheel | "
    "<span style='color: palette(highlight);'>Arrows</span> Nudge"
)

_DIRTY_BADGE = " *"


def _help_html() -> str:
    color = QApplication.palette().highlight().color().name()
    return STATIC_HELP.replace("palette(highlight)", color)


def _format_timestamp(raw_ts: Optional[str]) -> str:
    """Formats an SQLite timestamp string (YYYY-MM-DD HH:MM:SS) to YYYY-MM-DD HH:MM."""
    if not raw_ts or not raw_ts.strip():
        return "Unknown"
    clean = raw_ts.replace("T", " ").strip()
    return clean[:16] if len(clean) >= 16 else clean


def _get_relative_time_and_recency(
    timestamp_str: Optional[str], threshold_hours: int = 24
) -> tuple[str, bool]:
    """Returns a short human-readable relative string and a boolean flag if within threshold."""
    if not timestamp_str or not timestamp_str.strip():
        return "Unknown", False

    clean_ts = timestamp_str.replace("T", " ").strip()
    try:
        dt = datetime.strptime(clean_ts[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        now = datetime.now(timezone.utc)
        diff = now - dt

        total_seconds = int(diff.total_seconds())
        if total_seconds < 0:
            return "Just now", True

        is_recent = total_seconds < (threshold_hours * 3600)

        if total_seconds < 60:
            return "Just now", is_recent
        if total_seconds < 3600:
            return f"{total_seconds // 60}m ago", is_recent
        if total_seconds < 86400:
            return f"{total_seconds // 3600}h ago", is_recent
        if total_seconds < 604800:
            return f"{total_seconds // 86400}d ago", is_recent

        return clean_ts[:10], is_recent
    except Exception:
        return clean_ts[:16], False


class LayoutStudioPage(QWidget):
    """Unified Layout Editor, Profile Manager, and Pipeline Inspector."""

    title = "Layout Studio"

    def __init__(
        self,
        dispatcher: Optional[MapperEventDispatcher] = None,
        parent: Optional[QWidget] = None,
        standalone=False,
    ):
        super().__init__(parent)
        self.has_loaded_before = False
        self.dispatcher = dispatcher
        self.standalone = standalone

        # Remembered per-panel widths (never overwritten with a collapsed 0 width).
        self._profiles_width = 240
        self._inspector_width = 280

        # Sidebar controls stay visible when the panels are collapsed.
        self.profiles_toggle_btn = QToolButton()
        self.profiles_toggle_btn.setText("◀ Profiles")
        self.profiles_toggle_btn.setCheckable(True)
        self.profiles_toggle_btn.setChecked(True)
        self.profiles_toggle_btn.setToolTip("Show or hide the Profiles panel")

        self.inspector_toggle_btn = QToolButton()
        self.inspector_toggle_btn.setText("Inspector ▶")
        self.inspector_toggle_btn.setCheckable(True)
        self.inspector_toggle_btn.setChecked(True)
        self.inspector_toggle_btn.setToolTip("Show or hide the Inspector panel")

        self.profiles_toggle_btn.toggled.connect(self._toggle_profiles)
        self.inspector_toggle_btn.toggled.connect(self._toggle_inspector)

        # Left toggle | Main workspace | Right toggle
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(5)

        toggle_bar = QHBoxLayout()
        toggle_bar.addWidget(self.profiles_toggle_btn)
        toggle_bar.addStretch()
        toggle_bar.addWidget(self.inspector_toggle_btn)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(4)

        main_layout.addLayout(toggle_bar)
        main_layout.addWidget(self.splitter, 1)

        self._setup_left_sidebar()
        self._setup_center_canvas()
        self._setup_right_inspector()

        self.splitter.setSizes([self._profiles_width, 560, self._inspector_width])
        self._current_inspected_uid: Optional[int] = None

        self._wire_signals()
        self.load_profiles()
        self._load_bezel_thicknesses_to_ui()
        self._update_enabled_state()
        self._update_dirty_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    @staticmethod
    def _make_scrollable(content: QWidget) -> QScrollArea:
        """Panels scroll instead of pinning the window's minimum height."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setMinimumWidth(content.minimumWidth() + 20)  # room for the v-scrollbar
        area.setWidget(content)
        return area

    def _setup_left_sidebar(self) -> None:
        self.sidebar_widget = QWidget()
        self.sidebar_widget.setMinimumWidth(200)

        sidebar_layout = QVBoxLayout(self.sidebar_widget)
        sidebar_layout.setContentsMargins(0, 0, 8, 0)

        profiles_group = QGroupBox("Profiles")
        profiles_layout = QVBoxLayout(profiles_group)

        # Sort Mode Selector
        sort_row = QHBoxLayout()
        sort_row.addWidget(QLabel("Sort:"))
        self.sort_combo = QComboBox()
        self.sort_combo.addItems(
            ["Recently Modified", "Name (A-Z)", "Created (Newest)"]
        )
        sort_row.addWidget(self.sort_combo, stretch=1)
        profiles_layout.addLayout(sort_row)

        # Real-time Search Input
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter profiles... (Ctrl+F)")
        self.search_input.setClearButtonEnabled(True)
        profiles_layout.addWidget(self.search_input)

        self.profile_list = QListWidget()
        self.profile_list.setMinimumHeight(120)
        profiles_layout.addWidget(self.profile_list, stretch=1)

        self.details_label = QLabel("Select a profile to view details.")
        self.details_label.setStyleSheet(
            "color: palette(placeholder-text); padding: 4px;"
        )
        self.details_label.setWordWrap(True)
        self.details_label.setAlignment(Qt.AlignmentFlag.AlignTop)

        details_scroll_area = QScrollArea()
        details_scroll_area.setWidget(self.details_label)
        details_scroll_area.setWidgetResizable(True)
        details_scroll_area.setMinimumHeight(55)
        details_scroll_area.setMaximumHeight(100)

        profiles_layout.addWidget(details_scroll_area)

        # Profile Actions: 2x2 grid prevents pushing sidebar past 240px
        btn_grid_1 = QHBoxLayout()
        self.activate_btn = QPushButton("Set Active")
        self.activate_btn.setStyleSheet("font-weight: bold;")
        self.new_btn = QPushButton("New")
        btn_grid_1.addWidget(self.activate_btn)
        btn_grid_1.addWidget(self.new_btn)
        profiles_layout.addLayout(btn_grid_1)

        btn_grid_2 = QHBoxLayout()
        self.rename_btn = QPushButton("Rename")
        self.duplicate_btn = QPushButton("Duplicate")
        btn_grid_2.addWidget(self.rename_btn)
        btn_grid_2.addWidget(self.duplicate_btn)
        profiles_layout.addLayout(btn_grid_2)

        sidebar_layout.addWidget(profiles_group)

        io_group = QGroupBox("Import & Export")
        io_layout = QVBoxLayout(io_group)
        self.import_btn = QPushButton("Import (.json / .toml / Bundle)")

        export_row = QHBoxLayout()
        self.export_json_btn = QPushButton("JSON")
        self.export_toml_btn = QPushButton("TOML")
        self.export_bundle_btn = QPushButton("Bundle")

        export_row.addWidget(self.export_json_btn)
        export_row.addWidget(self.export_toml_btn)
        export_row.addWidget(self.export_bundle_btn)

        io_layout.addWidget(self.import_btn)
        io_layout.addLayout(export_row)
        sidebar_layout.addWidget(io_group)

        maintenance_group = QGroupBox("Maintenance")
        maintenance_layout = QHBoxLayout(maintenance_group)
        self.clear_zones_btn = QPushButton("Clear Zones")
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setStyleSheet("color: #d9534f;")

        maintenance_layout.addWidget(self.clear_zones_btn)
        maintenance_layout.addWidget(self.delete_btn)
        sidebar_layout.addWidget(maintenance_group)

        self.sidebar_scroll = self._make_scrollable(self.sidebar_widget)
        self.splitter.addWidget(self.sidebar_scroll)

    def _setup_center_canvas(self) -> None:
        self.canvas_widget = QWidget()
        self.canvas_widget.setMinimumWidth(320)

        canvas_layout = QVBoxLayout(self.canvas_widget)
        canvas_layout.setContentsMargins(4, 0, 4, 0)
        canvas_layout.setSpacing(4)

        status_box = QWidget()
        status_layout = QVBoxLayout(status_box)
        status_layout.setContentsMargins(0, 0, 0, 2)
        status_layout.setSpacing(2)

        status_row = QHBoxLayout()
        self.canvas_status_label = QLabel("Initializing...")
        self.canvas_status_label.setStyleSheet(
            "font-size: 13px; font-weight: bold; color: palette(highlight);"
        )
        self.unsaved_label = QLabel("● Unsaved changes")
        self.unsaved_label.setStyleSheet("font-size: 12px; color: #d9a441;")
        self.unsaved_label.setVisible(False)
        status_row.addWidget(self.canvas_status_label, stretch=1)
        status_row.addWidget(self.unsaved_label)

        self.canvas_help_label = QLabel(_help_html())
        self.canvas_help_label.setStyleSheet("font-size: 11px;")
        self.canvas_help_label.setWordWrap(True)
        self.canvas_help_label.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.canvas_help_toggle = QToolButton()
        self.canvas_help_toggle.setText("Help ▼")
        self.canvas_help_toggle.setCheckable(True)
        self.canvas_help_toggle.setChecked(False)
        self.canvas_help_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly
        )
        self.canvas_help_toggle.setToolTip("Show or hide keyboard help")

        self.canvas_help_label.setVisible(False)
        self.canvas_help_label.setMaximumHeight(0)

        self.canvas_help_toggle.toggled.connect(self._toggle_canvas_help)

        status_layout.addLayout(status_row)
        status_layout.addWidget(self.canvas_help_toggle)
        status_layout.addWidget(self.canvas_help_label)

        canvas_layout.addWidget(status_box)

        # Toolbar Row 1: Image management & overlay toggles & cancel & discard
        tools_row_1 = QHBoxLayout()
        self.select_image_btn = QPushButton("Select Image")
        self.capture_btn = QPushButton("Capture Screenshot")
        self.toggle_overlays_btn = QPushButton("Toggle Overlays (F4)")
        self.cancel_action_btn = QPushButton("Cancel/Reset (Esc)")
        self.discard_btn = QPushButton("Discard Changes (F8)")
        self.discard_btn.setToolTip("Revert the canvas to the last saved state")

        tools_row_1.addWidget(self.select_image_btn)
        tools_row_1.addWidget(self.capture_btn)
        tools_row_1.addWidget(self.toggle_overlays_btn)
        tools_row_1.addWidget(self.cancel_action_btn)
        tools_row_1.addWidget(self.discard_btn)
        tools_row_1.addStretch()
        canvas_layout.addLayout(tools_row_1)

        # Toolbar Row 2: Drawing shapes & persistence
        tools_row_2 = QHBoxLayout()
        self.add_circle_btn = QPushButton("Add Circle (F6)")
        self.add_rect_btn = QPushButton("Add Rectangle (F7)")
        self.save_btn = QPushButton("Save (Ctrl+S/F12)")
        self.save_btn.setStyleSheet("font-weight: bold; color: palette(highlight);")
        self.save_as_btn = QPushButton("Save As Copy… (Ctrl+Shift+S)")
        self.save_as_btn.setStyleSheet("font-weight: bold; color: palette(highlight);")

        tools_row_2.addWidget(self.add_circle_btn)
        tools_row_2.addWidget(self.add_rect_btn)
        tools_row_2.addWidget(self.save_btn)
        tools_row_2.addWidget(self.save_as_btn)
        tools_row_2.addStretch()
        canvas_layout.addLayout(tools_row_2)

        # Toolbar Row 3: Desktop View Toggle
        tools_row_3 = QHBoxLayout()
        self.desktop_view_btn = QPushButton("Desktop View (F10)")
        self.desktop_view_btn.setCheckable(True)
        self.desktop_view_btn.setToolTip(
            "Show the desktop screenshot behind the overlays to check overlap "
            "with the PC game UI"
        )
        self.desktop_image_btn = QPushButton("Desktop Image…")
        self.desktop_clear_btn = QPushButton("Remove Desktop Image")
        tools_row_3.addWidget(self.desktop_view_btn)
        tools_row_3.addWidget(self.desktop_image_btn)
        tools_row_3.addWidget(self.desktop_clear_btn)
        tools_row_3.addStretch()
        canvas_layout.addLayout(tools_row_3)

        self.plotter_widget = LayoutsPlotterWidget(self, standalone=self.standalone)
        canvas_layout.addWidget(self.plotter_widget, stretch=1)

        self.splitter.addWidget(self.canvas_widget)

    def _setup_right_inspector(self) -> None:
        self.inspector_widget = QWidget()
        self.inspector_widget.setMinimumWidth(220)

        inspector_layout = QVBoxLayout(self.inspector_widget)
        inspector_layout.setContentsMargins(8, 0, 0, 0)

        self.inspector_stack = QStackedWidget()

        # Page 0: Global Layout Settings
        page_layout_settings = QWidget()
        layout_form = QVBoxLayout(page_layout_settings)
        layout_form.setContentsMargins(0, 0, 0, 0)

        lbl_global = QLabel(
            "<b>Layout Settings</b><br>Click any shape (except bezel zones) on the canvas to inspect it."
        )
        lbl_global.setWordWrap(True)
        layout_form.addWidget(lbl_global)
        layout_form.addSpacing(10)

        bezels_group = QGroupBox("Bezels")
        bezels_form = QFormLayout(bezels_group)
        self.top_bezel_spin = QDoubleSpinBox()
        self.top_bezel_spin.setRange(MIN_BEZEL_DP, MAX_BEZEL_DP)
        self.top_bezel_spin.setSuffix(" dp")

        self.bottom_bezel_spin = QDoubleSpinBox()
        self.bottom_bezel_spin.setRange(MIN_BEZEL_DP, MAX_BEZEL_DP)
        self.bottom_bezel_spin.setSuffix(" dp")

        bezels_form.addRow("Top Bezel:", self.top_bezel_spin)
        bezels_form.addRow("Bottom Bezel:", self.bottom_bezel_spin)
        layout_form.addWidget(bezels_group)

        actions_group = QGroupBox("Layout Actions")
        actions_vbox = QVBoxLayout(actions_group)
        self.reset_all_zones_btn = QPushButton("Reset All Zones to Defaults")
        actions_vbox.addWidget(self.reset_all_zones_btn)
        layout_form.addWidget(actions_group)
        layout_form.addStretch()

        self.inspector_stack.addWidget(page_layout_settings)

        # Page 1: Zone Pipeline Settings
        page_zone_settings = QWidget()
        zone_layout = QVBoxLayout(page_zone_settings)
        zone_layout.setContentsMargins(0, 0, 0, 0)

        self.insp_name_label = QLabel("<b>Zone: Unset</b>")
        zone_layout.addWidget(self.insp_name_label)

        self.insp_ignore_app_settings = QCheckBox("Ignore Global App Settings")
        zone_layout.addWidget(self.insp_ignore_app_settings)

        region_group = QGroupBox("Region")
        region_form = QFormLayout(region_group)
        self.insp_priority = QSpinBox()
        self.insp_priority.setRange(MIN_PRIORITY, MAX_PRIORITY)
        region_form.addRow("Priority Value:", self.insp_priority)
        zone_layout.addWidget(region_group)

        transform_group = QGroupBox("Transformation")
        transform_form = QFormLayout(transform_group)

        self.insp_sens_x = QDoubleSpinBox()
        self.insp_sens_x.setRange(SENSITIVITY_MIN, SENSITIVITY_MAX)
        self.insp_sens_x.setSingleStep(0.1)

        self.insp_sens_y = QDoubleSpinBox()
        self.insp_sens_y.setRange(SENSITIVITY_MIN, SENSITIVITY_MAX)
        self.insp_sens_y.setSingleStep(0.1)

        wrapper = QWidget()
        row = QHBoxLayout(wrapper)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.insp_sens_x)
        row.addWidget(self.insp_sens_y)
        transform_form.addRow("Sens (X, Y):", wrapper)

        self.insp_deadzone = QDoubleSpinBox()
        self.insp_deadzone.setRange(DEADZONE_MIN, DEADZONE_MAX)
        self.insp_deadzone.setSingleStep(0.01)

        self.insp_hysteresis = QDoubleSpinBox()
        self.insp_hysteresis.setRange(HYSTERESIS_MIN, HYSTERESIS_MAX)
        self.insp_hysteresis.setSingleStep(1.0)
        self.insp_hysteresis.setSuffix("°")

        transform_form.addRow("Deadzone:", self.insp_deadzone)
        transform_form.addRow("Hysteresis:", self.insp_hysteresis)
        zone_layout.addWidget(transform_group)

        semantic_group = QGroupBox("Semantics & Output")
        semantic_form = QFormLayout(semantic_group)
        self.insp_pointer = QCheckBox("Output is Pointer Button")
        semantic_form.addRow("Pointer:", self.insp_pointer)
        zone_layout.addWidget(semantic_group)

        self.insp_reset_zone_btn = QPushButton("Reset Zone to Defaults")
        zone_layout.addWidget(self.insp_reset_zone_btn)

        zone_layout.addStretch()
        self.inspector_stack.addWidget(page_zone_settings)
        inspector_layout.addWidget(self.inspector_stack)

        self.inspector_scroll = self._make_scrollable(self.inspector_widget)
        self.splitter.addWidget(self.inspector_scroll)

    # ------------------------------------------------------------------
    # Page lifecycle
    # ------------------------------------------------------------------
    def on_page_shown(self) -> None:
        self.load_profiles()

        active = store.get_active_layout()
        active_id = active.id if active else None

        if not self.has_loaded_before:
            self._reload_plotter()
        elif self.plotter_widget.loaded_layout_id != active_id:
            # The active layout was changed elsewhere; never save the old canvas into it.
            if not self._confirm_unsaved("switching to the newly active layout"):
                return
            # A "Save" in the prompt re-activates the layout that was just saved; restore the
            # layout that was activated elsewhere.
            if active_id is not None and store.layouts.get(active_id) is not None:
                if store.settings.get().active_layout_id != active_id:
                    store.settings.update(active_layout_id=active_id)
                    self._notify_engine_reload()
            self.load_profiles()
            self._reload_plotter()
        else:
            self._load_bezel_thicknesses_to_ui()

        self._update_enabled_state()
        self._update_dirty_ui()
        self.has_loaded_before = True

    def _reload_plotter(self, img=None, image_params=None) -> bool:
        ok = self.plotter_widget.reload_active_layout(img, image_params)
        self._current_inspected_uid = None
        self.inspector_stack.setCurrentIndex(0)
        self._load_bezel_thicknesses_to_ui()
        self._update_enabled_state()
        self._update_dirty_ui()
        return ok

    def _wire_signals(self) -> None:
        # Search shortcut & key navigation
        self.search_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self.search_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.search_shortcut.activated.connect(self._focus_search)

        # Save shortcuts (the canvas has its own F12 -> save_requested)
        self.save_shortcut = QShortcut(QKeySequence("Ctrl+S"), self)
        self.save_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.save_shortcut.activated.connect(self._save)

        self.save_as_shortcut = QShortcut(QKeySequence("Ctrl+Shift+S"), self)
        self.save_as_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.save_as_shortcut.activated.connect(self._save_as_copy)

        self.search_input.returnPressed.connect(self._on_search_return_pressed)
        self.search_input.textChanged.connect(self._filter_profiles)

        # Profile selection & sorting
        self.sort_combo.currentTextChanged.connect(self._on_sort_order_changed)
        self.profile_list.itemSelectionChanged.connect(self._on_selection_changed)
        self.activate_btn.clicked.connect(self._on_set_active)
        self.new_btn.clicked.connect(self._on_new_profile)
        self.rename_btn.clicked.connect(self._on_rename)
        self.duplicate_btn.clicked.connect(self._on_duplicate)

        # Import & Export
        self.import_btn.clicked.connect(self._on_import_clicked)
        self.export_json_btn.clicked.connect(self._on_export_json_clicked)
        self.export_toml_btn.clicked.connect(self._on_export_toml_clicked)
        self.export_bundle_btn.clicked.connect(self._on_export_bundle_clicked)

        # maintenance
        self.clear_zones_btn.clicked.connect(self._on_clear_zones)
        self.delete_btn.clicked.connect(self._on_delete)

        # Canvas tools
        self.select_image_btn.clicked.connect(self._select_background_image)
        self.capture_btn.clicked.connect(self._trigger_screenshot_capture)
        self.add_circle_btn.clicked.connect(lambda: self._start_draw_mode(CIRCLE, 3))
        self.add_rect_btn.clicked.connect(lambda: self._start_draw_mode(RECTANGLE, 4))
        self.toggle_overlays_btn.clicked.connect(self.plotter_widget.toggle_visibility)
        self.cancel_action_btn.clicked.connect(self.plotter_widget.reset_state)
        self.discard_btn.clicked.connect(self._on_discard_requested)
        self.save_btn.clicked.connect(self._save)
        self.save_as_btn.clicked.connect(self._save_as_copy)
        self.desktop_view_btn.toggled.connect(self._on_desktop_view_toggled)
        self.desktop_image_btn.clicked.connect(self._select_desktop_image)
        self.desktop_clear_btn.clicked.connect(self._clear_desktop_image)

        # Plotter canvas bridge
        self.plotter_widget.layout_saved.connect(self._on_layout_saved)
        self.plotter_widget.zone_selected.connect(self._on_canvas_zone_selected)
        self.plotter_widget.status_updated.connect(self.canvas_status_label.setText)
        self.plotter_widget.send_message.connect(self._on_plotter_message_received)
        self.plotter_widget.dirty_changed.connect(self._on_dirty_changed)
        self.plotter_widget.save_requested.connect(self._save)
        self.plotter_widget.discard_requested.connect(self._on_discard_requested)
        self.plotter_widget.desktop_view_toggle_requested.connect(
            self._on_desktop_view_toggle_requested
        )

        # Inspector controls
        self.top_bezel_spin.valueChanged.connect(
            lambda v: self._on_bezel_thickness_changed(True, v)
        )
        self.bottom_bezel_spin.valueChanged.connect(
            lambda v: self._on_bezel_thickness_changed(False, v)
        )
        self.reset_all_zones_btn.clicked.connect(self._on_reset_all_zones)

        self.insp_ignore_app_settings.toggled.connect(self._on_inspector_value_changed)
        self.insp_priority.valueChanged.connect(self._on_inspector_value_changed)
        self.insp_sens_x.valueChanged.connect(self._on_inspector_value_changed)
        self.insp_sens_y.valueChanged.connect(self._on_inspector_value_changed)
        self.insp_deadzone.valueChanged.connect(self._on_inspector_value_changed)
        self.insp_hysteresis.valueChanged.connect(self._on_inspector_value_changed)
        self.insp_pointer.toggled.connect(self._on_pointer_toggled)
        self.insp_reset_zone_btn.clicked.connect(self._on_reset_single_zone)

    # ------------------------------------------------------------------
    # Panels
    # ------------------------------------------------------------------
    def _toggle_profiles(self, visible: bool) -> None:
        sizes = self.splitter.sizes()

        if not visible:
            if sizes[0] > 0:
                self._profiles_width = sizes[0]

            self.sidebar_scroll.hide()
            self.profiles_toggle_btn.setText("▶ Profiles")

            # Give the available space to the canvas.
            self.splitter.setSizes([0, max(1, sizes[1] + sizes[0]), sizes[2]])
        else:
            self.sidebar_scroll.show()
            self.profiles_toggle_btn.setText("◀ Profiles")

            width = self._profiles_width
            self.splitter.setSizes([width, max(1, sizes[1] - width), sizes[2]])

    def _toggle_inspector(self, visible: bool) -> None:
        sizes = self.splitter.sizes()

        if not visible:
            if sizes[2] > 0:
                self._inspector_width = sizes[2]

            self.inspector_scroll.hide()
            self.inspector_toggle_btn.setText("Inspector ◀")

            self.splitter.setSizes([sizes[0], max(1, sizes[1] + sizes[2]), 0])
        else:
            self.inspector_scroll.show()
            self.inspector_toggle_btn.setText("Inspector ▶")

            width = self._inspector_width
            self.splitter.setSizes([sizes[0], max(1, sizes[1] - width), width])

    def _toggle_canvas_help(self, expanded: bool) -> None:
        self.canvas_help_label.setVisible(expanded)
        self.canvas_help_label.setMaximumHeight(16777215 if expanded else 0)

        self.canvas_help_toggle.setText("Help ▲" if expanded else "Help ▼")

    # ------------------------------------------------------------------
    # Dirty tracking, enabled state, prompts
    # ------------------------------------------------------------------
    def _on_dirty_changed(self, _dirty: bool) -> None:
        self._update_dirty_ui()

    def _update_dirty_ui(self) -> None:
        dirty = self.plotter_widget.is_dirty
        fatal = self.plotter_widget.is_fatal_state
        self.unsaved_label.setVisible(dirty)
        self.save_btn.setEnabled(dirty and not fatal)
        self.discard_btn.setEnabled(dirty and not fatal)

        loaded_id = self.plotter_widget.loaded_layout_id
        for index in range(self.profile_list.count()):
            item = self.profile_list.item(index)
            base = item.data(Qt.ItemDataRole.UserRole + 2)
            if base is None:
                continue
            is_loaded = item.data(Qt.ItemDataRole.UserRole) == loaded_id
            item.setText(base + (_DIRTY_BADGE if dirty and is_loaded else ""))

    def _update_enabled_state(self) -> None:
        fatal = self.plotter_widget.is_fatal_state
        has_active = store.get_active_layout() is not None

        for w in (
            self.add_circle_btn,
            self.add_rect_btn,
            self.cancel_action_btn,
            self.toggle_overlays_btn,
            self.save_as_btn,
            self.top_bezel_spin,
            self.bottom_bezel_spin,
            self.reset_all_zones_btn,
        ):
            w.setEnabled(not fatal)

        # Image buttons must stay usable in the "no image" state: they are the way out of it.
        self.select_image_btn.setEnabled(has_active)
        self.capture_btn.setEnabled(has_active)
        self.save_btn.setEnabled(self.plotter_widget.is_dirty and not fatal)
        self.discard_btn.setEnabled(self.plotter_widget.is_dirty and not fatal)

        loaded = self.plotter_widget.active_layout
        self.desktop_view_btn.setEnabled(not fatal)
        self.desktop_image_btn.setEnabled(not fatal and loaded is not None)
        self.desktop_clear_btn.setEnabled(bool(loaded and loaded.desktop_image_path))

    def _confirm_unsaved(
        self, action: str, discard_text: str = "Discard Changes"
    ) -> bool:
        """Save / Discard / Cancel prompt. True = safe to continue with `action`."""
        if not self.plotter_widget.is_dirty:
            return True

        layout = self.plotter_widget.active_layout
        name = layout.name if layout else "this layout"

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved Changes")
        box.setText(f"'{name}' has unsaved changes.")
        box.setInformativeText(f"Save them before {action}?")
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        discard_btn = box.button(QMessageBox.StandardButton.Discard)
        if discard_btn is not None:
            discard_btn.setText(discard_text)

        choice = box.exec()
        if choice == QMessageBox.StandardButton.Save:
            return self._save()
        return choice == QMessageBox.StandardButton.Discard

    def _prompt_unique_name(
        self,
        title: str,
        label: str,
        suggested: str,
        exclude_id: Optional[int] = None,
    ) -> Optional[str]:
        """Asks for a profile name until it is non-empty and unused. None = cancelled."""
        text = suggested
        while True:
            name, ok = QInputDialog.getText(self, title, label, text=text)
            if not ok:
                return None
            name = name.strip()
            if not name:
                QMessageBox.warning(self, "Invalid Name", "The name cannot be empty.")
                text = suggested
                continue
            try:
                taken = store.layouts.name_exists(name, exclude_id)
            except Exception:
                logger.exception("Name lookup failed")
                taken = False
            if taken:
                QMessageBox.warning(
                    self, "Name Conflict", f"A profile named '{name}' already exists."
                )
                text = name
                continue
            return name

    # ------------------------------------------------------------------
    # Save / Save As / Discard
    # ------------------------------------------------------------------
    def _save(self) -> bool:
        """Saves the canvas in place (no prompt). Returns True on success."""
        layout = self.plotter_widget.active_layout
        if self.plotter_widget.is_fatal_state or layout is None:
            self.plotter_widget.update_title("Nothing to save: no layout image loaded.")
            return False
        return self.plotter_widget.save_to_database(layout.name)

    def _save_as_copy(self) -> bool:
        layout = self.plotter_widget.active_layout
        if self.plotter_widget.is_fatal_state or layout is None:
            self.plotter_widget.update_title("Nothing to save: no layout image loaded.")
            return False

        suggested = make_copy_name(layout.name)
        while store.layouts.name_exists(suggested):
            suggested = make_copy_name(suggested)

        name = self._prompt_unique_name(
            "Save As Copy", "Name for the new profile:", suggested
        )
        if name is None:
            return False
        return self.plotter_widget.save_to_database(name, as_copy=True)

    def _on_discard_requested(self) -> None:
        """Asks for confirmation, then reverts the canvas to the last saved state."""
        if self.plotter_widget.is_fatal_state or not self.plotter_widget.is_dirty:
            self.plotter_widget.discard_changes()  # just shows the "nothing to discard" status
            return

        layout = self.plotter_widget.active_layout
        name = layout.name if layout else "this layout"
        confirm = QMessageBox.question(
            self,
            "Discard Changes",
            f"Discard all unsaved changes to '{name}'?\n"
            "The canvas will revert to the last saved state. This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm == QMessageBox.StandardButton.Yes:
            self.plotter_widget.discard_changes()

    def save_state(self, action: str = "closing") -> bool:
        """Called by MainWindow.save_all_pages (close, setup, uninstall).

        Prompts instead of silently saving. True = safe to continue.
        """
        try:
            if self.plotter_widget.is_fatal_state or not self.plotter_widget.is_dirty:
                return True

            if not self._confirm_unsaved(action):
                return False  # Cancel, or Save failed (it already showed why)

            # Discard was chosen: clear the flag so a second save_all_pages in
            # the same flow (Uninstall -> self.close()) doesn't prompt again.
            if self.plotter_widget.is_dirty:
                self.plotter_widget._set_dirty(False)
            return True
        except Exception as exc:
            logger.exception("Failed to save Layout Studio state.")
            QMessageBox.critical(
                self,
                "Save Error",
                f"Could not save Layout Studio changes:\n\n{exc}",
            )
            return False

    def _on_layout_saved(self, name: str, layout_id: int) -> None:
        logger.info("Layout '%s' (ID: %s) saved to database", name, layout_id)
        self.load_profiles()
        self._update_enabled_state()
        self._notify_engine_reload()

    def _on_plotter_message_received(self, title: str, text: str):
        QMessageBox.warning(self, title, text)

    # ------------------------------------------------------------------
    # Profile list
    # ------------------------------------------------------------------
    def _focus_search(self) -> None:
        """Focuses search bar and selects existing text for immediate overwrite."""
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _on_search_return_pressed(self) -> None:
        """Shifts keyboard focus to the profile list upon hitting Enter."""
        current_item = self.profile_list.currentItem()
        if current_item and not current_item.isHidden():
            self.profile_list.setFocus()

    def _on_sort_order_changed(self, sort_mode: str) -> None:
        """Persists selected profile sort mode to the database and re-sorts list."""
        try:
            store.settings.update(profile_sort_order=sort_mode)
            self.load_profiles()
        except Exception as exc:
            logger.exception("Failed to update profile sort order: %s", exc)

    def _sync_sort_combo_from_db(self) -> str:
        """Synchronizes QComboBox with database setting without firing duplicate change signals."""
        try:
            settings = store.settings.get()
            saved_mode = getattr(settings, "profile_sort_order", "Recently Modified")

            idx = self.sort_combo.findText(saved_mode)
            if idx != -1 and self.sort_combo.currentIndex() != idx:
                self.sort_combo.blockSignals(True)
                self.sort_combo.setCurrentIndex(idx)
                self.sort_combo.blockSignals(False)
            return saved_mode
        except Exception:
            return "Recently Modified"

    def _filter_profiles(self, text: Optional[str] = None) -> None:
        """Filters profile list in-place, preserving active selection or defaulting to active layout."""
        query = (self.search_input.text() if text is None else text).strip().lower()

        first_visible_item: Optional[QListWidgetItem] = None
        active_layout_item: Optional[QListWidgetItem] = None
        current_item = self.profile_list.currentItem()
        current_still_visible = False

        active_layout = store.get_active_layout()
        active_id = active_layout.id if active_layout else None

        for index in range(self.profile_list.count()):
            item = self.profile_list.item(index)
            # Match the profile NAME only, never the decorations ("zones", "(Active)", "*").
            raw_name = item.data(Qt.ItemDataRole.UserRole + 1) or ""
            item_layout_id = item.data(Qt.ItemDataRole.UserRole)
            matches = query in raw_name.lower()

            item.setHidden(not matches)

            if matches:
                if first_visible_item is None:
                    first_visible_item = item
                if item_layout_id == active_id:
                    active_layout_item = item
                if current_item is not None and item == current_item:
                    current_still_visible = True

        if current_still_visible:
            self._on_selection_changed()
        elif bool(query) and first_visible_item is not None:
            self.profile_list.setCurrentItem(first_visible_item)
        elif active_layout_item is not None:
            self.profile_list.setCurrentItem(active_layout_item)
        elif first_visible_item is not None:
            self.profile_list.setCurrentItem(first_visible_item)
        else:
            self.profile_list.clearSelection()
            self._on_selection_changed()

    def load_profiles(self) -> None:
        selected = self.profile_list.selectedItems()
        prev_selected_id = (
            selected[0].data(Qt.ItemDataRole.UserRole) if selected else None
        )

        self.profile_list.clear()
        try:
            layouts = store.layouts.list_all()
            zone_counts = (
                store.zones.count_by_layout()
            )  # one query, no auto-heal writes
            active_layout = store.get_active_layout()
            active_id = active_layout.id if active_layout else None

            sort_mode = self._sync_sort_combo_from_db()
            if sort_mode == "Recently Modified":
                layouts.sort(
                    key=lambda l: l.updated_at or l.created_at or "", reverse=True
                )
            elif sort_mode == "Created (Newest)":
                layouts.sort(key=lambda l: l.created_at or "", reverse=True)
            elif sort_mode == "Name (A-Z)":
                layouts.sort(key=lambda l: l.name.lower())

            for layout in layouts:
                zone_count = zone_counts.get(layout.id, 0)
                rel_time, is_recent = _get_relative_time_and_recency(
                    layout.updated_at, threshold_hours=24
                )

                recent_badge = " ●" if is_recent else ""
                display_text = (
                    f"{layout.name}  [{zone_count} zones]  ({rel_time}){recent_badge}"
                )
                if layout.id == active_id:
                    display_text = f"★ {display_text} (Active)"

                item = QListWidgetItem(display_text)
                item.setData(Qt.ItemDataRole.UserRole, layout.id)
                item.setData(Qt.ItemDataRole.UserRole + 1, layout.name)
                item.setData(Qt.ItemDataRole.UserRole + 2, display_text)

                created_str = _format_timestamp(layout.created_at)
                updated_str = _format_timestamp(layout.updated_at)
                img_info = Path(layout.image_path).name if layout.image_path else "None"
                desktop_info = (
                    Path(layout.desktop_image_path).name
                    if layout.desktop_image_path
                    else "None"
                )
                item.setToolTip(
                    f"<b>{layout.name}</b><br>"
                    f"Canvas: {layout.width}x{layout.height} ({layout.dpi} DPI)<br>"
                    f"Mapped Zones: {zone_count}<br>"
                    f"Image path: {img_info}<br>"
                    f"Desktop image: {desktop_info}<br>"
                    f"<b>Modified:</b> {updated_str} ({rel_time})<br>"
                    f"<b>Created:</b> {created_str}"
                )

                if layout.id == active_id:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                elif is_recent:
                    item.setToolTip(
                        item.toolTip() + "<br><i>Recently modified within 24h</i>"
                    )

                self.profile_list.addItem(item)

            self._filter_profiles()

            if prev_selected_id is not None:
                for index in range(self.profile_list.count()):
                    item = self.profile_list.item(index)
                    if (
                        item.data(Qt.ItemDataRole.UserRole) == prev_selected_id
                        and not item.isHidden()
                    ):
                        self.profile_list.setCurrentItem(item)
                        break

            self._on_selection_changed()
            self._update_dirty_ui()
        except Exception as exc:
            logger.exception("Failed to load layout profiles from database")
            QMessageBox.critical(
                self, "Database Error", f"Could not load profiles:\n{exc}"
            )

    def _get_selected_layout_id(self) -> Optional[int]:
        selected = self.profile_list.selectedItems()
        if not selected:
            QMessageBox.warning(
                self, "Selection Required", "Please select a profile from the list."
            )
            return None
        return selected[0].data(Qt.ItemDataRole.UserRole)

    def _on_selection_changed(self) -> None:
        selected = self.profile_list.selectedItems()
        if not selected:
            self.details_label.setText("Select a profile to view details.")
            return

        layout_id = selected[0].data(Qt.ItemDataRole.UserRole)
        try:
            layout = store.layouts.get(layout_id)
            if not layout:
                return

            zone_count = store.zones.count_by_layout().get(layout.id, 0)
            img_info = Path(layout.image_path).name if layout.image_path else "None"
            desktop_part = (
                f" | Desktop: {Path(layout.desktop_image_path).name}"
                if layout.desktop_image_path
                else ""
            )

            self.details_label.setText(
                f"Canvas: {layout.width} x {layout.height} @ {layout.dpi} DPI\n"
                f"Zones: {zone_count} | Image: {img_info}{desktop_part}"
            )
        except Exception:
            logger.exception("Failed to fetch details for layout ID %s", layout_id)

    def _notify_engine_reload(self) -> None:
        if self.dispatcher is not None:
            self.dispatcher.dispatch(MapperEvent(action="ON_RELOAD"))

    # ------------------------------------------------------------------
    # Profile actions
    # ------------------------------------------------------------------
    def _on_set_active(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None:
            return

        # Already active AND loaded on the canvas: nothing to do. Reloading here would
        # silently discard unsaved edits.
        active = store.get_active_layout()
        if (
            active is not None
            and active.id == layout_id
            and layout_id == self.plotter_widget.loaded_layout_id
        ):
            return

        if (
            layout_id != self.plotter_widget.loaded_layout_id
            and not self._confirm_unsaved("switching profiles")
        ):
            return

        try:
            store.settings.update(active_layout_id=layout_id)
            self.load_profiles()
            self._reload_plotter()
            self._notify_engine_reload()

            logger.info("Activated profile ID %s", layout_id)
        except Exception as exc:
            logger.exception("Failed to set active profile ID %s", layout_id)
            QMessageBox.critical(
                self, "Database Error", f"Could not activate profile:\n{exc}"
            )

    def _on_new_profile(self) -> None:
        if not self._confirm_unsaved("creating a new profile"):
            return

        name = self._prompt_unique_name("New Profile", "Enter profile name:", "")
        if name is None:
            return

        try:
            settings = store.settings.get()
            new_layout = store.layouts.create(
                name=name,
                width=settings.json_dev_width,
                height=settings.json_dev_height,
                dpi=settings.json_dev_dpi,
            )
            store.settings.update(active_layout_id=new_layout.id)
            self.load_profiles()
            self._reload_plotter()
            self._notify_engine_reload()

            logger.info("Created new profile '%s' (ID: %s)", name, new_layout.id)
        except DuplicateNameError:
            QMessageBox.warning(
                self, "Name Conflict", f"Profile '{name}' already exists."
            )
        except Exception as exc:
            logger.exception("Failed to create new profile '%s'", name)
            QMessageBox.critical(
                self, "Database Error", f"Could not create profile:\n{exc}"
            )

    def _on_rename(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None:
            return

        try:
            layout = store.layouts.get(layout_id)
            if not layout:
                return

            target_name = self._prompt_unique_name(
                "Rename Profile", "Enter new name:", layout.name, exclude_id=layout_id
            )
            if target_name is None or target_name == layout.name:
                return

            store.layouts.update(layout_id, name=target_name)

            # Keep the canvas' snapshot in sync, otherwise the next Save would see a
            # name mismatch.
            if layout_id == self.plotter_widget.loaded_layout_id:
                self.plotter_widget.active_layout = store.layouts.get(layout_id)

            self.load_profiles()
            # self._notify_engine_reload()

            logger.info("Renamed profile ID %s to '%s'", layout_id, target_name)
        except DuplicateNameError:
            QMessageBox.warning(
                self, "Name Conflict", "A profile with that name already exists."
            )
        except Exception as exc:
            logger.exception("Failed to rename profile ID %s", layout_id)
            QMessageBox.critical(self, "Error", f"Could not rename profile:\n{exc}")

    def _on_duplicate(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None:
            return

        # Duplicate copies what is in the DATABASE; offer to save pending edits first.
        if (
            layout_id == self.plotter_widget.loaded_layout_id
            and not self._confirm_unsaved(
                "duplicating", discard_text="Duplicate Without Changes"
            )
        ):
            return

        try:
            source = store.layouts.get(layout_id)
            if source is None:
                return

            suggested = make_copy_name(source.name)
            while store.layouts.name_exists(suggested):
                suggested = make_copy_name(suggested)

            target_name = self._prompt_unique_name(
                "Duplicate Profile", "New profile name:", suggested
            )
            if target_name is None:
                return

            new_layout = store.layouts.duplicate(layout_id, target_name)
            self.load_profiles()
            logger.info(
                "Duplicated profile ID %s to '%s' (ID: %s)",
                layout_id,
                target_name,
                new_layout.id,
            )
        except DuplicateNameError:
            QMessageBox.warning(
                self, "Name Conflict", "A profile with that name already exists."
            )
        except Exception as exc:
            logger.exception("Failed to duplicate profile ID %s", layout_id)
            QMessageBox.critical(self, "Error", f"Could not duplicate profile:\n{exc}")

    def _on_clear_zones(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None:
            return

        confirm = QMessageBox.question(
            self,
            "Clear Zones",
            "Are you sure you want to remove all touch zones for this profile?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm == QMessageBox.StandardButton.Yes:
            try:
                # Keep the bezels: deleting them would reset their thickness to the
                # default when the layout is next auto-healed.
                store.zones.clear_non_bezel_zones(layout_id)

                self.load_profiles()
                active = store.get_active_layout()
                is_active = bool(active and active.id == layout_id)
                if is_active or layout_id == self.plotter_widget.loaded_layout_id:
                    self._reload_plotter()
                if is_active:
                    self._notify_engine_reload()

                logger.info("Cleared all zones for profile ID %s", layout_id)
            except Exception as exc:
                logger.exception("Failed to clear zones for profile ID %s", layout_id)
                QMessageBox.critical(
                    self, "Database Error", f"Could not clear zones:\n{exc}"
                )

    def _on_delete(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None:
            return

        confirm = QMessageBox.question(
            self,
            "Confirm Delete",
            "Delete this profile and all its mapped zones?\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        try:
            active_layout = store.get_active_layout()
            is_active = bool(active_layout and active_layout.id == layout_id)

            doomed = store.layouts.get(layout_id)
            old_desktop = doomed.desktop_image_path if doomed else None

            if not store.layouts.delete_profile(layout_id):
                return

            delete_unreferenced_desktop_image(old_desktop)

            if is_active:
                self._reload_plotter()
                self._notify_engine_reload()
            elif layout_id == self.plotter_widget.loaded_layout_id:
                self._reload_plotter()

            self.load_profiles()
            logger.info("Deleted profile ID %s", layout_id)
        except Exception as exc:
            logger.exception("Failed to delete profile ID %s", layout_id)
            QMessageBox.critical(
                self, "Database Error", f"Could not delete profile:\n{exc}"
            )

    # ------------------------------------------------------------------
    # Import / Export
    # ------------------------------------------------------------------
    def _on_import_clicked(self) -> None:
        if not self._confirm_unsaved("importing"):
            return

        PROFILES_FOLDER.mkdir(parents=True, exist_ok=True)
        file_path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Import Profile / Layout / Config",
            str(PROFILES_FOLDER),
            "Supported Files (*.json *.toml);;JSON Layouts (*.json);;TOML Configs (*.toml);;All files (*.*)",
        )
        if not file_path_str:
            return

        file_path = Path(file_path_str)
        try:
            if import_any(file_path):
                self.load_profiles()
                self._reload_plotter()
                self._notify_engine_reload()

                logger.info("Imported configuration from '%s'", file_path.name)
                QMessageBox.information(
                    self, "Success", f"Imported '{file_path.stem}' successfully."
                )
            else:
                QMessageBox.warning(
                    self,
                    "Import Failed",
                    f"Could not import {file_path.name}. Check logs.",
                )
        except Exception as exc:
            logger.exception("Unexpected error while importing '%s'", file_path.name)
            QMessageBox.critical(self, "Import Error", f"Failed to import:\n{exc}")

    def _export_allowed(self, layout_id: int) -> bool:
        """Exports read the database, so pending edits of the loaded layout would be missing."""
        if layout_id != self.plotter_widget.loaded_layout_id:
            return True
        return self._confirm_unsaved("exporting", discard_text="Export Without Changes")

    def _on_export_json_clicked(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None or not self._export_allowed(layout_id):
            return

        layout = store.layouts.get(layout_id)
        if layout is None:
            return

        JSONS_FOLDER.mkdir(parents=True, exist_ok=True)
        default_save_path = str(JSONS_FOLDER / f"{safe_filename(layout.name)}.json")

        save_path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Save Layout JSON As",
            default_save_path,
            "JSON files (*.json);;All files (*.*)",
        )
        if not save_path_str:
            return

        try:
            out_file = export_layout_json(layout_id, Path(save_path_str))
            logger.info("Exported profile %s to %s", layout_id, out_file)
            QMessageBox.information(
                self, "Export Successful", f"Exported layout to:\n{out_file.name}"
            )
        except Exception as exc:
            logger.exception("Failed to export profile JSON")
            QMessageBox.critical(self, "Export Failed", str(exc))

    def _on_export_toml_clicked(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None or not self._export_allowed(layout_id):
            return

        layout = store.layouts.get(layout_id)
        if layout is None:
            return

        PROFILES_FOLDER.mkdir(parents=True, exist_ok=True)
        default_save_path = str(PROFILES_FOLDER / f"{safe_filename(layout.name)}.toml")

        save_path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Save Settings TOML As",
            default_save_path,
            "TOML files (*.toml);;All files (*.*)",
        )
        if not save_path_str:
            return

        try:
            json_path = JSONS_FOLDER / f"{safe_filename(layout.name)}.json"
            export_layout_json(layout_id, json_path)
            out_file = export_settings_toml(
                Path(save_path_str), linked_json_path=json_path, layout=layout
            )

            logger.info(
                "Exported settings TOML for profile %s to %s", layout.name, out_file
            )
            QMessageBox.information(
                self,
                "Export Successful",
                f"Exported settings TOML to:\n{out_file.name}",
            )
        except Exception as exc:
            logger.exception("Failed to export settings TOML")
            QMessageBox.critical(self, "Export Failed", str(exc))

    def _on_export_bundle_clicked(self) -> None:
        layout_id = self._get_selected_layout_id()
        if layout_id is None or not self._export_allowed(layout_id):
            return

        layout = store.layouts.get(layout_id)
        if layout is None:
            return

        PROFILES_FOLDER.mkdir(parents=True, exist_ok=True)
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Target Folder for Profile Bundle",
            str(PROFILES_FOLDER),
        )
        if not folder:
            return

        try:
            t_file, j_file = export_bundle(
                Path(folder), profile_name=layout.name, layout_id=layout_id
            )
            logger.info("Exported bundle for %s", layout.name)
            QMessageBox.information(
                self,
                "Bundle Exported",
                f"Exported configuration bundle:\n- {t_file.name}\n- {j_file.name}",
            )
        except Exception as exc:
            logger.exception("Failed to export bundle")
            QMessageBox.critical(self, "Export Failed", str(exc))

    # ------------------------------------------------------------------
    # Canvas tools
    # ------------------------------------------------------------------
    def _start_draw_mode(self, shape_type: str, clicks: int) -> None:
        if store.get_active_layout() is None:
            QMessageBox.warning(
                self,
                "No Active Profile",
                "Please create or select an active profile in the sidebar first.",
            )
            return
        self.plotter_widget.start_mode(shape_type, clicks)

    def _select_background_image(self) -> None:
        active = store.get_active_layout()
        if active is None:
            QMessageBox.warning(
                self,
                "No Active Layout",
                "Please select or create an active layout in the profiles sidebar before setting an image.",
            )
            return

        if not self._confirm_unsaved("changing the image"):
            return

        IMAGES_FOLDER.mkdir(parents=True, exist_ok=True)
        file_path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Select Background Image from Folder",
            str(IMAGES_FOLDER),
            "Images (*.png *.jpg *.jpeg *.bmp);;All files (*.*)",
        )
        if not file_path_str:
            return

        img_path = Path(file_path_str)

        try:
            self._apply_image(active, img_path)
            logger.info(
                "Updated active layout ID %s background image to '%s'",
                active.id,
                img_path.name,
            )
        except Exception as exc:
            logger.exception("Failed to update background image")
            QMessageBox.critical(
                self, "Error", f"Failed to set background image:\n{exc}"
            )

    def _apply_image(self, active, img_path: Path) -> bool:
        """Stores the image on the layout (DB rescales zones atomically) and reloads the canvas."""
        img, image_params = self.plotter_widget.get_image_params(active, img_path)
        if img is None or image_params is None:
            QMessageBox.warning(
                self, "Image Error", f"Could not load image:\n{img_path.name}"
            )
            return False

        self.load_profiles()
        self._reload_plotter(img, image_params)
        self._notify_engine_reload()
        return True

    def _trigger_screenshot_capture(self) -> None:
        active = store.get_active_layout()
        if active is None:
            QMessageBox.warning(
                self,
                "No Active Layout",
                "Please select or create an active layout in the profiles sidebar before capturing a screenshot.",
            )
            return

        if not self._confirm_unsaved("capturing a screenshot"):
            return

        try:
            img_path = capture_android_screen(parent=self)
            if not img_path:
                return  # cancelled / nothing captured: leave everything untouched

            if self._apply_image(active, Path(img_path)):
                logger.info(
                    "Screenshot '%s' captured and linked to active layout ID %s",
                    Path(img_path).name,
                    active.id,
                )
                QMessageBox.information(
                    self, "Screenshot", "Reference screenshot captured and linked."
                )

        except Exception as exc:
            logger.exception("Screenshot capture failed")
            QMessageBox.critical(self, "Capture Failed", str(exc))

    def _on_desktop_view_toggle_requested(self) -> None:
        self.desktop_view_btn.toggle()

    def _on_desktop_view_toggled(self, checked: bool) -> None:
        if not self.plotter_widget.set_desktop_view(checked):
            self.desktop_view_btn.blockSignals(True)
            self.desktop_view_btn.setChecked(not checked)
            self.desktop_view_btn.blockSignals(False)

    def _select_desktop_image(self) -> None:
        layout = self.plotter_widget.active_layout
        if self.plotter_widget.is_fatal_state or layout is None:
            return

        IMAGES_FOLDER.mkdir(parents=True, exist_ok=True)
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Select Desktop Image (game window screenshot)",
            str(IMAGES_FOLDER),
            "Images (*.png *.jpg *.jpeg *.bmp *.webp);;All files (*.*)",
        )
        if not path_str:
            return

        src = Path(path_str)
        dest: Optional[Path] = None
        try:
            with Image.open(src) as im:
                im.load()  # reject corrupt files before touching the DB
            dest = (
                IMAGES_FOLDER
                / f"desktop_{layout.id}_{time.time_ns()}{src.suffix.lower()}"
            )
            shutil.copyfile(src, dest)
            old = layout.desktop_image_path
            store.layouts.update(layout.id, desktop_image_path=dest.name)
        except Exception as exc:
            if dest is not None:
                try:
                    dest.unlink(missing_ok=True)
                except OSError:
                    pass
            logger.exception("Failed to set desktop image")
            QMessageBox.warning(
                self, "Image Error", f"Could not use '{src.name}':\n{exc}"
            )
            return

        self._after_desktop_image_change(old)
        self.desktop_view_btn.setChecked(True)

    def _clear_desktop_image(self) -> None:
        layout = self.plotter_widget.active_layout
        if layout is None or not layout.desktop_image_path:
            return
        old = layout.desktop_image_path
        store.layouts.update(layout.id, desktop_image_path=None)
        self._after_desktop_image_change(old)

    def _after_desktop_image_change(self, old_name: Optional[str]) -> None:
        delete_unreferenced_desktop_image(old_name)
        self.plotter_widget.refresh_desktop_image()
        self.load_profiles()
        self._update_enabled_state()

    # ------------------------------------------------------------------
    # Inspector
    # ------------------------------------------------------------------
    def _load_bezel_thicknesses_to_ui(self) -> None:
        """Shows the canvas' in-memory bezel thicknesses (saved together with the layout)."""
        self.top_bezel_spin.blockSignals(True)
        self.bottom_bezel_spin.blockSignals(True)

        self.top_bezel_spin.setValue(self.plotter_widget.top_bezel_dp)
        self.bottom_bezel_spin.setValue(self.plotter_widget.bottom_bezel_dp)

        self.top_bezel_spin.blockSignals(False)
        self.bottom_bezel_spin.blockSignals(False)

    def _on_bezel_thickness_changed(self, is_top: bool, val: float) -> None:
        # In-memory edit + dirty flag, like every other canvas edit. It is written to the
        # database (and the engine notified) on Save.
        self.plotter_widget.set_bezel_dp(is_top, val)

    def _on_reset_all_zones(self) -> None:
        active = store.get_active_layout()
        if not active:
            return
        reply = QMessageBox.question(
            self,
            "Reset All Zones",
            f"Reset all zones in layout '{active.name}' to default AppSettings?\n"
            "Unsaved edits on the canvas will be discarded.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            count = reset_layout_zones_to_app_settings(active.id)
            self._reload_plotter()
            self._notify_engine_reload()

            QMessageBox.information(
                self, "Success", f"Reset {count} zones to default AppSettings."
            )

    def _on_canvas_zone_selected(self, uid: int) -> None:
        if uid == -1 or uid not in self.plotter_widget.shapes:
            self.inspector_stack.setCurrentIndex(0)
            self._current_inspected_uid = None
            self._load_bezel_thicknesses_to_ui()
            return

        self._current_inspected_uid = uid
        self.inspector_stack.setCurrentIndex(1)

        shape_data = self.plotter_widget.shapes[uid]
        shape_scancode = int(shape_data["scancode"])
        is_pointer = bool(shape_data.get("pointer", False))

        self.insp_name_label.setText(f"<b>Zone:</b> {shape_data['key_name']}")

        inspector_widgets = [
            self.insp_ignore_app_settings,
            self.insp_priority,
            self.insp_sens_x,
            self.insp_sens_y,
            self.insp_deadzone,
            self.insp_hysteresis,
            self.insp_pointer,
        ]
        for w in inspector_widgets:
            w.blockSignals(True)

        self.insp_ignore_app_settings.setChecked(
            shape_data.get("ignore_app_settings", False)
        )
        self.insp_priority.setValue(shape_data.get("priority", 0))

        p_cfg = PipelineConfig()
        p_cfg.set_pipeline_config_from_json(shape_data.get("pipeline_json", "{}"))
        _, _, sx, sy, dz, hys = p_cfg.get_transform_config()

        is_wheel = shape_scancode == MOUSE_WHEEL_SIMULATOR_CODE
        sens_enabled = is_pointer or is_wheel

        self.insp_sens_x.setValue(sx)
        self.insp_sens_x.setEnabled(sens_enabled)
        self.insp_sens_y.setValue(sy)
        self.insp_sens_y.setEnabled(sens_enabled)

        self.insp_hysteresis.setValue(hys)
        self.insp_hysteresis.setEnabled(is_wheel)

        self.insp_deadzone.setValue(dz)
        self.insp_deadzone.setEnabled(is_wheel)

        self.insp_pointer.setEnabled(
            shape_scancode not in (MOUSE_WHEEL_SIMULATOR_CODE, SPRINT_DISTANCE_CODE)
        )
        self.insp_pointer.setChecked(is_pointer)

        for w in inspector_widgets:
            w.blockSignals(False)

    def _on_pointer_toggled(self, checked: bool) -> None:
        self._on_inspector_value_changed()

        if self._current_inspected_uid is None:
            return
        shape_data = self.plotter_widget.shapes.get(self._current_inspected_uid)
        if shape_data is None:
            return

        shape_scancode = int(shape_data["scancode"])
        is_pointer = bool(shape_data.get("pointer", False))
        sens_enabled = is_pointer or shape_scancode == MOUSE_WHEEL_SIMULATOR_CODE

        for spin in (self.insp_sens_x, self.insp_sens_y):
            spin.blockSignals(True)
            spin.setEnabled(sens_enabled)
            spin.blockSignals(False)

        self.plotter_widget.on_pointer_marked(self._current_inspected_uid)

    def _on_inspector_value_changed(self, *_args: Any) -> None:
        if self._current_inspected_uid is None:
            return
        uid = self._current_inspected_uid
        shape = self.plotter_widget.shapes.get(uid)
        if not shape:
            return

        ign = self.insp_ignore_app_settings.isChecked()
        prio = self.insp_priority.value()
        ptr = self.insp_pointer.isChecked()

        shape["ignore_app_settings"] = ign
        shape["priority"] = prio
        shape["pointer"] = ptr

        p_cfg = PipelineConfig()
        p_cfg.set_pipeline_config_from_json(shape.get("pipeline_json", "{}"))

        r_idx, r_mode, b_dp, _ = p_cfg.get_region_config()
        p_cfg.set_region_config(r_idx, b_dp, prio)

        # Only write back widgets that are enabled. Disabled spin boxes show clamped
        # placeholder values (e.g. sens 0 -> 0.01) that must never overwrite stored data.
        t_idx, t_mode, cur_sx, cur_sy, cur_dz, cur_hys = p_cfg.get_transform_config()
        sx = self.insp_sens_x.value() if self.insp_sens_x.isEnabled() else cur_sx
        sy = self.insp_sens_y.value() if self.insp_sens_y.isEnabled() else cur_sy
        dz = self.insp_deadzone.value() if self.insp_deadzone.isEnabled() else cur_dz
        hys = (
            self.insp_hysteresis.value()
            if self.insp_hysteresis.isEnabled()
            else cur_hys
        )
        p_cfg.set_transform_config(t_idx, sx, sy, dz, hys)

        s_idx, s_mode, _ = p_cfg.get_semantic_config()
        p_cfg.set_semantic_config(s_idx, ptr)

        shape["pipeline_json"] = p_cfg.get_pipeline_json_from_config()
        self.plotter_widget.mark_dirty()
        self.plotter_widget.update_title(
            f"INSPECTING: {shape['key_name']} (Prio: {prio})", True
        )

    def _on_reset_single_zone(self) -> None:
        if self._current_inspected_uid is None:
            return
        settings = store.settings.get()
        widgets = [
            self.insp_ignore_app_settings,
            self.insp_sens_x,
            self.insp_sens_y,
            self.insp_deadzone,
            self.insp_hysteresis,
        ]
        for w in widgets:
            w.blockSignals(True)

        self.insp_ignore_app_settings.setChecked(False)
        self.insp_sens_x.setValue(settings.sensitivity_x)
        self.insp_sens_y.setValue(settings.sensitivity_y)
        self.insp_deadzone.setValue(settings.deadzone)
        self.insp_hysteresis.setValue(settings.hysteresis)

        for w in widgets:
            w.blockSignals(False)

        self._on_inspector_value_changed()

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def changeEvent(self, event: QEvent) -> None:
        if hasattr(self, "canvas_help_label") and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
        ):
            self.canvas_help_label.setText(_help_html())
        super().changeEvent(event)
