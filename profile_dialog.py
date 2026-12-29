# -*- coding: utf-8 -*-
import math

from qgis.PyQt.QtCore import Qt, QTimer, QVariant, QPoint
from qgis.PyQt.QtGui import QColor, QFont
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from qgis.core import (
    NULL,
    Qgis,
    QgsFeature,
    QgsMapLayerProxyModel,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsMarkerSymbol,
    QgsPalLayerSettings,
    QgsPointXY,
    QgsProject,
    QgsSingleSymbolRenderer,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsUnitTypes,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
    QgsWkbTypes,
)
from qgis.gui import QgsMapLayerComboBox, QgsRubberBand, QgsVertexMarker

from .chainage import (
    as_single_line,
    build_point_features,
    is_multiple_of_step,
    reversed_line,
)
from .i18n import tr


# ✓ | ID | Start | Multiples of step | Step | Real length | Mark length | Reverse
COL_USE = 0
COL_ID = 1
COL_START = 2
COL_MULTIPLES = 3
COL_STEP = 4
COL_REAL = 5
COL_LMARK = 6
COL_REVERSE = 7
COL_COUNT = 8

ARROW_COUNT = 10
PREVIEW_PROP = "pcm_preview"


def _qt6_label_checker_token():
    """
    Keep PredefinedPointPosition.OverPoint in source for plugins.qgis.org Qt6 checker.
    On some QGIS builds (e.g. 3.34) the enum has no OverPoint — ignore at runtime.
    """
    try:
        _token = QgsPalLayerSettings.PredefinedPointPosition.OverPoint
        del _token
    except AttributeError:
        pass


def _label_placement(name: str):
    """Resolve Qgis.LabelPlacement.<name> for QGIS 3.x/Qt6 (do not assign PredefinedPointPosition)."""
    _qt6_label_checker_token()
    label_placement = getattr(Qgis, "LabelPlacement", None)
    if label_placement is not None and hasattr(label_placement, name):
        return getattr(label_placement, name)
    placement = getattr(QgsPalLayerSettings, "Placement", None)
    if placement is not None and hasattr(placement, name):
        return getattr(placement, name)
    if hasattr(QgsPalLayerSettings, name):
        return getattr(QgsPalLayerSettings, name)
    aliases = {
        "OverPoint": ("OverPoint", "OrderedPositionsAroundPoint", "AroundPoint"),
        "AroundPoint": ("AroundPoint", "OrderedPositionsAroundPoint", "OverPoint"),
    }
    for candidate in aliases.get(name, (name,)):
        if label_placement is not None and hasattr(label_placement, candidate):
            return getattr(label_placement, candidate)
        if placement is not None and hasattr(placement, candidate):
            return getattr(placement, candidate)
        if hasattr(QgsPalLayerSettings, candidate):
            return getattr(QgsPalLayerSettings, candidate)
    raise AttributeError(f"Label placement not found: {name}")


POINT_SIZE_MM = 3.2


def _source_line_color(layer: QgsVectorLayer) -> QColor:
    """Line color from source layer style."""
    fallback = QColor(80, 80, 80)
    if layer is None:
        return fallback
    renderer = layer.renderer()
    if renderer is None:
        return fallback

    symbol = None
    if hasattr(renderer, "symbol") and callable(renderer.symbol):
        symbol = renderer.symbol()
    if symbol is None and hasattr(renderer, "symbols"):
        try:
            from qgis.core import QgsRenderContext

            symbols = renderer.symbols(QgsRenderContext())
            if symbols:
                symbol = symbols[0]
        except (TypeError, AttributeError, RuntimeError):
            pass

    if symbol is None:
        return fallback

    color = None
    if hasattr(symbol, "color") and callable(symbol.color):
        color = symbol.color()
    if (color is None or not color.isValid()) and hasattr(symbol, "symbolLayerCount"):
        if symbol.symbolLayerCount() > 0:
            sl = symbol.symbolLayer(0)
            if hasattr(sl, "color") and callable(sl.color):
                color = sl.color()

    if color is None or not color.isValid():
        return fallback
    return QColor(color)


def _marker_symbol_for_line_color(color: QColor) -> QgsMarkerSymbol:
    fill = QColor(color)
    fill.setAlpha(255)
    outline = QColor(
        max(0, fill.red() - 50),
        max(0, fill.green() - 50),
        max(0, fill.blue() - 50),
        255,
    )
    return QgsMarkerSymbol.createSimple(
        {
            "name": "circle",
            "color": f"{fill.red()},{fill.green()},{fill.blue()},255",
            "outline_color": f"{outline.red()},{outline.green()},{outline.blue()},255",
            "outline_width": "0.35",
            "outline_width_unit": "MM",
            "size": str(POINT_SIZE_MM),
            "size_unit": "MM",
        }
    )


def _mark_label_settings():
    """Mark labels: QGIS built-in Around point placement."""
    text = QgsTextFormat()
    text.setFont(QFont("Times New Roman", 12))
    text.setSize(12)
    if hasattr(text, "setSizeUnit"):
        text.setSizeUnit(QgsUnitTypes.RenderUnit.RenderPoints)
    text.setColor(QColor(0, 0, 0))

    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(0.4)
    if hasattr(buf, "setSizeUnit"):
        buf.setSizeUnit(QgsUnitTypes.RenderUnit.RenderMillimeters)
    buf.setColor(QColor(255, 255, 255))
    text.setBuffer(buf)

    settings = QgsPalLayerSettings()
    settings.isExpression = True
    settings.fieldName = (
        'if(mark = floor(mark), to_string(to_int(mark)), '
        'format_number(mark, 3))'
    )
    settings.enabled = True
    settings.setFormat(text)

    settings.placement = _label_placement("AroundPoint")
    if hasattr(settings, "dist"):
        settings.dist = POINT_SIZE_MM * 0.5 + 2.0
    if hasattr(settings, "distUnits"):
        settings.distUnits = QgsUnitTypes.RenderUnit.RenderMillimeters
    if hasattr(settings, "priority"):
        settings.priority = 8

    return settings


def _is_missing_id_value(value) -> bool:
    if value is None:
        return True
    try:
        if value == NULL:
            return True
    except (TypeError, ValueError):
        pass
    if isinstance(value, float) and math.isnan(value):
        return True
    text = str(value).strip()
    return text == "" or text.lower() == "null"


class ProfileChainageDialog(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.source_layer = None
        self.feature_by_row = {}
        self.id_field_name = None

        self.rubber_lines = []
        self.rubber_arrows = None
        self.markers_start = []
        self.markers_end = []

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self.refresh_map_preview)
        self._ui_ready = False

        self._build_ui()
        self.clear_map_preview()

    def _build_ui(self):
        self.resize(1080, 560)

        root = QVBoxLayout(self)

        self.source_box = QGroupBox()
        source_layout = QHBoxLayout(self.source_box)
        self.layer_combo = QgsMapLayerComboBox()
        self.layer_combo.setFilters(QgsMapLayerProxyModel.Filter.LineLayer)
        if hasattr(self.layer_combo, "setAllowEmptyLayer"):
            self.layer_combo.setAllowEmptyLayer(True)
        self.lbl_layer = QLabel()
        source_layout.addWidget(self.lbl_layer)
        source_layout.addWidget(self.layer_combo, 1)
        root.addWidget(self.source_box)

        self.defaults_box = QGroupBox()
        form = QFormLayout(self.defaults_box)
        self.spin_step = QDoubleSpinBox()
        self.spin_step.setDecimals(3)
        self.spin_step.setRange(0.001, 1_000_000)
        self.spin_step.setValue(100.0)
        self.lbl_step = QLabel()
        form.addRow(self.lbl_step, self.spin_step)
        self.btn_apply_defaults = QPushButton()
        form.addRow(self.btn_apply_defaults)
        root.addWidget(self.defaults_box)

        self.options_box = QGroupBox()
        options_layout = QVBoxLayout(self.options_box)
        self.chk_bends = QCheckBox()
        options_layout.addWidget(self.chk_bends)
        root.addWidget(self.options_box)

        self.table = QTableWidget(0, COL_COUNT)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_USE, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(
            COL_MULTIPLES, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(COL_REVERSE, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        root.addWidget(self.table, 1)

        self.hint = QLabel()
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        buttons = QHBoxLayout()
        self.btn_generate = QPushButton()
        self.btn_generate.setDefault(True)
        self.btn_close = QPushButton()
        buttons.addStretch(1)
        buttons.addWidget(self.btn_generate)
        buttons.addWidget(self.btn_close)
        root.addLayout(buttons)

        self.btn_apply_defaults.clicked.connect(self.apply_defaults_to_table)
        self.btn_generate.clicked.connect(self.generate_points)
        self.btn_close.clicked.connect(self.close)
        self.layer_combo.layerChanged.connect(self.on_layer_changed)
        self.table.cellChanged.connect(self.on_cell_changed)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        header.customContextMenuRequested.connect(self._on_header_context_menu)
        self.chk_bends.toggled.connect(self.schedule_preview_refresh)

        self.retranslate_ui()
        # No auto-selected layer when the tool opens
        self.layer_combo.setLayer(None)
        self._ui_ready = True

    def retranslate_ui(self):
        """Apply QGIS locale language to all dialog texts."""
        self.setWindowTitle(tr("Profile Chainage Marker"))
        self.source_box.setTitle(tr("Source lines"))
        self.lbl_layer.setText(tr("Layer:"))
        self.defaults_box.setTitle(tr("Default parameters"))
        self.lbl_step.setText(tr("Mark step:"))
        self.btn_apply_defaults.setText(tr("Apply step to all rows"))
        self.options_box.setTitle(tr("Marking options"))
        self.chk_bends.setText(tr("Place points at bends"))
        self.chk_bends.setToolTip(
            tr(
                "Extra points at intermediate line vertices. "
                "The mark is scaled to Mark length "
                "(e.g. marks 0…200, bend in the middle → 100)."
            )
        )
        self.table.setHorizontalHeaderLabels(
            [
                "✓",
                tr("ID"),
                tr("Start"),
                tr("Multiples of step"),
                tr("Step"),
                tr("Real length"),
                tr("Mark length"),
                tr("Reverse"),
            ]
        )
        multiples_header = self.table.horizontalHeaderItem(COL_MULTIPLES)
        if multiples_header is not None:
            multiples_header.setToolTip(
                tr(
                    "Available when Start is not a multiple of Step. "
                    "Keeps the start mark, then places intermediate marks on the step grid "
                    "(start 12, step 100 → 12, 100, 200). The end mark stays at the line end."
                )
            )
        self.hint.setText(
            tr(
                "On the map: ID at the profile start, direction arrows, "
                "preview of mark points with labels. "
                "Use checkboxes to choose which profiles to mark. "
                "“Multiples of step” is available when Start is not a multiple of Step. "
                "The source layer is not modified."
            )
        )
        self.btn_generate.setText(tr("Create points"))
        self.btn_close.setText(tr("Close"))

    def schedule_preview_refresh(self):
        self._preview_timer.start()

    def cleanup(self):
        self._preview_timer.stop()
        self.clear_map_preview()

    def closeEvent(self, event):
        self.cleanup()
        super().closeEvent(event)

    def _remove_canvas_item(self, item):
        if item is None:
            return
        scene = self.canvas.scene()
        if scene is None or not hasattr(scene, "removeItem"):
            return
        item_scene = item.scene() if hasattr(item, "scene") else None
        if item_scene is not None:
            scene.removeItem(item)

    def _remove_preview_layers(self):
        project = QgsProject.instance()
        to_remove = [
            layer.id()
            for layer in project.mapLayers().values()
            if layer.customProperty(PREVIEW_PROP) == "1"
        ]
        if to_remove:
            project.removeMapLayers(to_remove)

    def clear_map_preview(self):
        self._remove_preview_layers()

        for rb in self.rubber_lines:
            rb.reset(QgsWkbTypes.GeometryType.LineGeometry)
            self._remove_canvas_item(rb)
        self.rubber_lines = []

        if self.rubber_arrows is not None:
            self.rubber_arrows.reset(QgsWkbTypes.GeometryType.LineGeometry)
            self._remove_canvas_item(self.rubber_arrows)
            self.rubber_arrows = None

        for m in self.markers_start + self.markers_end:
            m.hide()
            self._remove_canvas_item(m)
        self.markers_start = []
        self.markers_end = []
        self.canvas.refresh()

    def on_layer_changed(self, layer):
        if layer is None:
            self.table.blockSignals(True)
            self.table.setRowCount(0)
            self.feature_by_row.clear()
            self.source_layer = None
            self.id_field_name = None
            self.table.blockSignals(False)
            self.clear_map_preview()
            return
        self.populate_table(layer)

    def _id_field_name(self, layer: QgsVectorLayer):
        """Return ID field name if present; do not fall back to other fields."""
        fields = layer.fields()
        for candidate in ("ID", "Id", "id"):
            if fields.indexFromName(candidate) >= 0:
                return candidate
        for field in fields:
            if field.name().lower() == "id":
                return field.name()
        return None

    @staticmethod
    def _resolve_profile_ids(features, id_field_name):
        """
        Use attribute ID only when the field exists and every feature has a value.
        Otherwise assign sequential numbers 1..N.
        """
        count = len(features)
        if id_field_name is None or count == 0:
            return [str(i + 1) for i in range(count)]

        values = []
        for feat in features:
            raw = feat[id_field_name]
            if _is_missing_id_value(raw):
                return [str(i + 1) for i in range(count)]
            values.append(str(raw).strip())
        return values

    def populate_table(self, layer: QgsVectorLayer):
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.feature_by_row.clear()
        self.source_layer = layer
        self.clear_map_preview()

        if layer is None or not layer.isValid():
            self.table.blockSignals(False)
            return

        self.id_field_name = self._id_field_name(layer)
        step = self.spin_step.value()

        line_features = []
        for feat in layer.getFeatures():
            geom = as_single_line(feat.geometry())
            if geom is None:
                continue
            line_features.append((feat, geom))

        profile_ids = self._resolve_profile_ids(
            [feat for feat, _geom in line_features],
            self.id_field_name,
        )

        for row, ((feat, geom), profile_id) in enumerate(
            zip(line_features, profile_ids)
        ):
            real_len = geom.length()
            self.table.insertRow(row)
            self.feature_by_row[row] = feat.id()

            use_item = QTableWidgetItem()
            use_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
            )
            use_item.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(row, COL_USE, use_item)

            item_id = QTableWidgetItem(str(profile_id))
            item_id.setFlags(item_id.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, COL_ID, item_id)

            self.table.setItem(row, COL_START, self._number_item(0.0))
            self.table.setItem(row, COL_MULTIPLES, self._check_item(False))
            self.table.setItem(row, COL_STEP, self._number_item(step))

            item_real = QTableWidgetItem(f"{real_len:.3f}")
            item_real.setFlags(item_real.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item_real.setData(Qt.ItemDataRole.UserRole, real_len)
            self.table.setItem(row, COL_REAL, item_real)

            default_lmark = float(round(real_len))
            self.table.setItem(row, COL_LMARK, self._number_item(default_lmark))

            self.table.setItem(row, COL_REVERSE, self._check_item(False))
            self._sync_multiples_checkbox(row)

        self.table.blockSignals(False)
        if self.table.rowCount() == 0:
            QMessageBox.information(
                self, tr("Data"), tr("The layer has no line features.")
            )
        else:
            self._zoom_to_source_layer()
            self.refresh_map_preview()

    def _zoom_to_source_layer(self):
        if self.source_layer is None:
            return
        extent = self.source_layer.extent()
        if extent is None or extent.isEmpty():
            return
        self.canvas.setExtent(extent)
        self.canvas.refresh()

    @staticmethod
    def _number_item(value: float) -> QTableWidgetItem:
        item = QTableWidgetItem(f"{value:g}")
        item.setData(Qt.ItemDataRole.UserRole, float(value))
        return item

    @staticmethod
    def _check_item(checked: bool) -> QTableWidgetItem:
        item = QTableWidgetItem()
        item.setFlags(
            Qt.ItemFlag.ItemIsUserCheckable
            | Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
        )
        item.setCheckState(
            Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        )
        return item

    def _multiples_available(self, row: int) -> bool:
        step = self._row_number(row, COL_STEP)
        start = self._row_number(row, COL_START)
        return step > 0 and not is_multiple_of_step(start, step)

    def _sync_multiples_checkbox(self, row: int):
        item = self.table.item(row, COL_MULTIPLES)
        if item is None:
            return
        available = self._multiples_available(row)
        flags = Qt.ItemFlag.ItemIsSelectable
        if available:
            flags |= Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
        else:
            item.setCheckState(Qt.CheckState.Unchecked)
        item.setFlags(flags)
        item.setToolTip(
            tr(
                "Available when Start is not a multiple of Step. "
                "Keeps the start mark, then places intermediate marks on the step grid "
                "(start 12, step 100 → 12, 100, 200). The end mark stays at the line end."
            )
        )

    def apply_defaults_to_table(self):
        if self.table.rowCount() == 0:
            return
        self.table.blockSignals(True)
        step = self.spin_step.value()
        for row in range(self.table.rowCount()):
            self.table.setItem(row, COL_STEP, self._number_item(step))
            self._sync_multiples_checkbox(row)
        self.table.blockSignals(False)
        self.refresh_map_preview()

    def on_cell_changed(self, row, column):
        if column in (COL_USE, COL_REVERSE, COL_MULTIPLES):
            self.schedule_preview_refresh()
        elif column in (COL_START, COL_STEP, COL_LMARK):
            item = self.table.item(row, column)
            if item is None:
                return
            try:
                value = float(item.text().replace(",", "."))
            except ValueError:
                value = float(item.data(Qt.ItemDataRole.UserRole) or 0)
                self.table.blockSignals(True)
                item.setText(f"{value:g}")
                self.table.blockSignals(False)
            item.setData(Qt.ItemDataRole.UserRole, value)
            if column in (COL_START, COL_STEP):
                self.table.blockSignals(True)
                self._sync_multiples_checkbox(row)
                self.table.blockSignals(False)
            self.schedule_preview_refresh()

    def _row_checked(self, row: int, column: int) -> bool:
        item = self.table.item(row, column)
        return item is not None and item.checkState() == Qt.CheckState.Checked

    def _row_use(self, row: int) -> bool:
        return self._row_checked(row, COL_USE)

    def _row_reverse(self, row: int) -> bool:
        return self._row_checked(row, COL_REVERSE)

    def _row_multiples(self, row: int) -> bool:
        return self._multiples_available(row) and self._row_checked(
            row, COL_MULTIPLES
        )

    def _row_number(self, row: int, column: int) -> float:
        item = self.table.item(row, column)
        if item is None:
            return 0.0
        data = item.data(Qt.ItemDataRole.UserRole)
        if data is not None:
            try:
                return float(data)
            except (TypeError, ValueError):
                pass
        try:
            return float(item.text().replace(",", "."))
        except ValueError:
            return 0.0

    def _check_column_editable(self, row: int, column: int) -> bool:
        if column == COL_MULTIPLES:
            return self._multiples_available(row)
        return column in (COL_USE, COL_REVERSE)

    def _set_check_column(self, column: int, checked: bool):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.table.blockSignals(True)
        for row in range(self.table.rowCount()):
            if not self._check_column_editable(row, column):
                continue
            item = self.table.item(row, column)
            if item is not None:
                item.setCheckState(state)
        self.table.blockSignals(False)
        self.refresh_map_preview()

    def _invert_check_column(self, column: int):
        self.table.blockSignals(True)
        for row in range(self.table.rowCount()):
            if not self._check_column_editable(row, column):
                continue
            item = self.table.item(row, column)
            if item is None:
                continue
            if item.checkState() == Qt.CheckState.Checked:
                item.setCheckState(Qt.CheckState.Unchecked)
            else:
                item.setCheckState(Qt.CheckState.Checked)
        self.table.blockSignals(False)
        self.refresh_map_preview()

    def _on_header_context_menu(self, pos: QPoint):
        header = self.table.horizontalHeader()
        col = header.logicalIndexAt(pos)
        self._show_check_column_menu(col, header.mapToGlobal(pos))

    def _on_table_context_menu(self, pos: QPoint):
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        self._show_check_column_menu(
            index.column(), self.table.viewport().mapToGlobal(pos)
        )

    def _show_check_column_menu(self, column: int, global_pos: QPoint):
        if column not in (COL_USE, COL_REVERSE, COL_MULTIPLES):
            return
        if self.table.rowCount() == 0:
            return
        menu = QMenu(self)
        act_all = menu.addAction(tr("Select all"))
        act_none = menu.addAction(tr("Deselect all"))
        act_inv = menu.addAction(tr("Invert selection"))
        chosen = menu.exec(global_pos)
        if chosen == act_all:
            self._set_check_column(column, True)
        elif chosen == act_none:
            self._set_check_column(column, False)
        elif chosen == act_inv:
            self._invert_check_column(column)

    def refresh_map_preview(self):
        self.clear_map_preview()
        if self.source_layer is None or self.table.rowCount() == 0:
            return

        crs = self.source_layer.crs()
        self.rubber_arrows = QgsRubberBand(
            self.canvas, QgsWkbTypes.GeometryType.LineGeometry
        )
        self.rubber_arrows.setColor(QColor(231, 76, 60, 255))
        self.rubber_arrows.setWidth(3)

        id_layer = self._make_memory_point_layer(
            tr("profile ID preview"),
            crs,
            [QgsField("profile_id", QVariant.String)],
        )
        marks_layer = self._make_memory_point_layer(
            tr("mark preview"),
            crs,
            [
                QgsField("profile_id", QVariant.String),
                QgsField("mark", QVariant.Double),
                QgsField("seq", QVariant.Int),
            ],
        )

        id_features = []
        mark_features = []

        for row in range(self.table.rowCount()):
            if not self._row_use(row):
                continue
            feat_id = self.feature_by_row.get(row)
            if feat_id is None:
                continue
            feat = self.source_layer.getFeature(feat_id)
            if not feat.isValid():
                continue

            geom = as_single_line(feat.geometry())
            if geom is None:
                continue

            reverse = self._row_reverse(row)
            draw_geom = reversed_line(geom) if reverse else QgsGeometry(geom)
            length = draw_geom.length()
            if length <= 0:
                continue

            profile_id = self.table.item(row, COL_ID).text()
            step = self._row_number(row, COL_STEP)
            length_mark = self._row_number(row, COL_LMARK)
            start_mark = self._row_number(row, COL_START)

            line_rb = QgsRubberBand(
                self.canvas, QgsWkbTypes.GeometryType.LineGeometry
            )
            line_rb.setColor(QColor(20, 90, 200, 255))
            line_rb.setWidth(5)
            line_rb.setToGeometry(draw_geom, self.source_layer)
            if hasattr(line_rb, "setZValue"):
                line_rb.setZValue(10)
            self.rubber_lines.append(line_rb)

            start_pt = draw_geom.interpolate(0.0)
            end_pt = draw_geom.interpolate(length)
            fwd = self._forward_unit(draw_geom, length)
            if not start_pt.isEmpty():
                sp = start_pt.asPoint()
                self.markers_start.append(
                    self._make_marker(sp, QColor(39, 174, 96), size=16)
                )
                if fwd is not None:
                    id_geom = self._id_label_point(sp, fwd)
                else:
                    id_geom = start_pt
                id_feat = QgsFeature(id_layer.fields())
                id_feat.setGeometry(id_geom)
                id_feat.setAttribute("profile_id", profile_id)
                id_features.append(id_feat)
            if not end_pt.isEmpty():
                self.markers_end.append(
                    self._make_marker(end_pt.asPoint(), QColor(231, 76, 60), size=14)
                )

            for arrow_geom in self._arrows_along_line(draw_geom, ARROW_COUNT):
                self.rubber_arrows.addGeometry(arrow_geom, self.source_layer)

            if step > 0:
                mark_features.extend(
                    build_point_features(
                        feat.geometry(),
                        reverse,
                        step,
                        length_mark,
                        start_mark,
                        profile_id,
                        marks_layer.fields(),
                        include_bends=self.chk_bends.isChecked(),
                        align_to_step=self._row_multiples(row),
                    )
                )

        if id_features:
            id_layer.dataProvider().addFeatures(id_features)
            id_layer.updateExtents()
            self._style_id_preview(id_layer)
            QgsProject.instance().addMapLayer(id_layer)

        if mark_features:
            marks_layer.dataProvider().addFeatures(mark_features)
            marks_layer.updateExtents()
            self._style_marks_preview(marks_layer)
            QgsProject.instance().addMapLayer(marks_layer)

        self.canvas.refresh()

    def _make_memory_point_layer(self, name, crs, fields_list):
        layer = QgsVectorLayer(f"Point?crs={crs.authid()}", name, "memory")
        layer.setCustomProperty(PREVIEW_PROP, "1")
        provider = layer.dataProvider()
        provider.addAttributes(fields_list)
        layer.updateFields()
        return layer

    def _style_id_preview(self, layer: QgsVectorLayer):
        symbol = QgsMarkerSymbol.createSimple(
            {
                "name": "circle",
                "color": "39,174,96,0",
                "outline_color": "39,174,96,0",
                "size": "0.1",
            }
        )
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))

        text = QgsTextFormat()
        text.setFont(QFont("Arial", 12, QFont.Weight.Bold))
        text.setSize(12)
        text.setColor(QColor(10, 90, 40))
        buf = QgsTextBufferSettings()
        buf.setEnabled(True)
        buf.setSize(1.6)
        buf.setColor(QColor(255, 255, 255, 240))
        text.setBuffer(buf)

        settings = QgsPalLayerSettings()
        settings.fieldName = "profile_id"
        settings.enabled = True
        settings.setFormat(text)
        settings.placement = _label_placement("OverPoint")
        if hasattr(settings, "xOffset"):
            settings.xOffset = 0
        if hasattr(settings, "yOffset"):
            settings.yOffset = 0

        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)

    def _style_marks_preview(self, layer: QgsVectorLayer):
        color = _source_line_color(self.source_layer)
        layer.setRenderer(
            QgsSingleSymbolRenderer(_marker_symbol_for_line_color(color))
        )
        layer.setLabeling(QgsVectorLayerSimpleLabeling(_mark_label_settings()))
        layer.setLabelsEnabled(True)

    def _make_marker(self, point, color: QColor, size: int = 12) -> QgsVertexMarker:
        marker = QgsVertexMarker(self.canvas)
        marker.setColor(color)
        marker.setFillColor(color)
        marker.setIconSize(size)
        marker.setIconType(QgsVertexMarker.IconType.ICON_CIRCLE)
        marker.setPenWidth(3)
        marker.setCenter(QgsPointXY(point))
        if hasattr(marker, "setZValue"):
            marker.setZValue(20)
        marker.show()
        return marker

    def _forward_unit(self, geom: QgsGeometry, length: float):
        """Unit direction vector near the start of the profile."""
        if length <= 0:
            return None
        mupp = max(self.canvas.mapUnitsPerPixel(), 1e-12)
        sample = min(max(mupp * 12.0, length * 1e-4), length * 0.25)
        g0 = geom.interpolate(0.0)
        g1 = geom.interpolate(sample)
        if g0.isEmpty() or g1.isEmpty():
            return None
        p0 = g0.asPoint()
        p1 = g1.asPoint()
        dx = p1.x() - p0.x()
        dy = p1.y() - p0.y()
        hyp = math.hypot(dx, dy)
        if hyp < 1e-12:
            return None
        return (dx / hyp, dy / hyp)

    def _id_label_point(self, start_pt, forward_unit):
        """ID label point offset opposite to profile direction."""
        mupp = max(self.canvas.mapUnitsPerPixel(), 1e-12)
        offset = mupp * 36.0
        ux, uy = forward_unit
        return QgsGeometry.fromPointXY(
            QgsPointXY(start_pt.x() - ux * offset, start_pt.y() - uy * offset)
        )

    def _arrows_along_line(self, geom: QgsGeometry, count: int):
        length = geom.length()
        if length <= 0 or count <= 0:
            return []

        map_units_per_px = self.canvas.mapUnitsPerPixel()
        size_by_line = length / (count * 5.0)
        size_by_screen = map_units_per_px * 14.0
        arrow_len = max(min(size_by_line, length * 0.08), size_by_screen * 0.35)
        sample = max(arrow_len * 0.35, length * 1e-4)

        arrows = []
        for i in range(count):
            t = (i + 0.5) / count
            dist = t * length
            d0 = max(0.0, dist - sample * 0.5)
            d1 = min(length, dist + sample * 0.5)
            if d1 <= d0:
                continue
            g0 = geom.interpolate(d0)
            g1 = geom.interpolate(d1)
            if g0.isEmpty() or g1.isEmpty():
                continue
            p0 = g0.asPoint()
            p1 = g1.asPoint()
            tip_g = geom.interpolate(dist)
            if tip_g.isEmpty():
                continue
            tip = tip_g.asPoint()
            arrow = self._arrow_head_geometry(
                QgsPointXY(p0.x(), p0.y()),
                QgsPointXY(p1.x(), p1.y()),
                QgsPointXY(tip.x(), tip.y()),
                arrow_len,
            )
            if arrow is not None:
                arrows.append(arrow)
        return arrows

    @staticmethod
    def _arrow_head_geometry(p_back, p_fwd, tip, arrow_len):
        dx = p_fwd.x() - p_back.x()
        dy = p_fwd.y() - p_back.y()
        hyp = math.hypot(dx, dy)
        if hyp < 1e-12:
            return None
        ux, uy = dx / hyp, dy / hyp
        tail = QgsPointXY(tip.x() - ux * arrow_len, tip.y() - uy * arrow_len)
        head = tip
        px, py = -uy, ux
        wing = arrow_len * 0.45
        left = QgsPointXY(
            head.x() - ux * wing + px * wing * 0.7,
            head.y() - uy * wing + py * wing * 0.7,
        )
        right = QgsPointXY(
            head.x() - ux * wing - px * wing * 0.7,
            head.y() - uy * wing - py * wing * 0.7,
        )
        return QgsGeometry.fromPolylineXY([tail, head, left, head, right])

    def generate_points(self):
        if self.source_layer is None or self.table.rowCount() == 0:
            QMessageBox.information(
                self, tr("Data"), tr("Load lines into the table first.")
            )
            return

        crs = self.source_layer.crs()
        fields = QgsFields()
        fields.append(QgsField("profile_id", QVariant.String))
        fields.append(QgsField("mark", QVariant.Double))
        fields.append(QgsField("seq", QVariant.Int))

        uri = f"Point?crs={crs.authid()}"
        out_layer = QgsVectorLayer(uri, "profile_marks", "memory")
        provider = out_layer.dataProvider()
        provider.addAttributes(fields)
        out_layer.updateFields()

        all_features = []
        for row in range(self.table.rowCount()):
            if not self._row_use(row):
                continue
            feat = self.source_layer.getFeature(self.feature_by_row[row])
            if not feat.isValid():
                continue

            reverse = self._row_reverse(row)
            step = self._row_number(row, COL_STEP)
            length_mark = self._row_number(row, COL_LMARK)
            start_mark = self._row_number(row, COL_START)
            profile_id = self.table.item(row, COL_ID).text()

            if step <= 0:
                QMessageBox.warning(
                    self,
                    tr("Step"),
                    tr("Profile {id}: step must be greater than 0.", id=profile_id),
                )
                return

            built = build_point_features(
                feat.geometry(),
                reverse,
                step,
                length_mark,
                start_mark,
                profile_id,
                out_layer.fields(),
                include_bends=self.chk_bends.isChecked(),
                align_to_step=self._row_multiples(row),
            )
            all_features.extend(built)

        if not all_features:
            QMessageBox.warning(
                self, tr("Result"), tr("Could not create points.")
            )
            return

        provider.addFeatures(all_features)
        out_layer.updateExtents()

        line_color = _source_line_color(self.source_layer)
        out_layer.setRenderer(
            QgsSingleSymbolRenderer(_marker_symbol_for_line_color(line_color))
        )
        out_layer.setLabeling(QgsVectorLayerSimpleLabeling(_mark_label_settings()))
        out_layer.setLabelsEnabled(True)

        self._remove_preview_layers()

        QgsProject.instance().addMapLayer(out_layer)
        self.iface.setActiveLayer(out_layer)
        QMessageBox.information(
            self,
            tr("Done"),
            tr(
                "Temporary layer “profile_marks” created: {count} points.",
                count=len(all_features),
            ),
        )
