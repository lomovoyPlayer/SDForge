"""
SDForge: инспектор — параметры выделенного узла, включая текстурные слоты.

Независимый блок: получает (params, controller). Правки мутируют объект
узла в памяти и сохраняются через controller.commit_node (1 строка в БД +
перерисовка). Текстуры хранятся в fig.texture_slots по имени файла;
runtime id резолвится контроллером при коммите.
"""

from PyQt5 import QtCore, QtWidgets
from ...core.data_classes import GroupOperation, Operation, TreeObject
from ...core.math_utils import (
    figures_center,
    rotate_figures_around_point_euler,
    translate_figures,
    vec3,
)
from ...defaults import BINARY_OP_TYPE_NAMES, UNARY_OP_TYPE_NAMES, OP_TYPE_NAMES
from .texture_picker_panel import TextureSlotsWidget
from .forms import Form, FormField, AttrBinding, Binding

from ..scene_controller import SceneController
from ..render_previewer import RenderPreviewParams
from ... import localization


def _same_value(a, b) -> bool:
    """Сравнение значений атрибутов для подсказки «значения различаются»."""
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same_value(x, y) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


class _MultiAttrBinding(Binding):
    """Атрибут нескольких объектов: чтение из первого (активного), запись во все.

    targets — callable без аргументов, возвращающий актуальный список
    объектов: цели пересоздаются при структурных изменениях дерева.
    """

    def __init__(self, targets, attr, commit=None, transform=None):
        self._targets = targets
        self._attr = attr
        self._transform = transform
        super().__init__(self._read, self._write, commit)

    def _objects(self):
        return [obj for obj in (self._targets() or ()) if obj is not None]

    def _read(self):
        objs = self._objects()
        if not objs:
            return None
        value = getattr(objs[0], self._attr, None)
        if value is not None and self._transform is not None:
            value = self._transform(value)
        return value

    def _write(self, value):
        for obj in self._objects():
            setattr(obj, self._attr, value)




class InspectorPanel(QtWidgets.QScrollArea):
    """Панель инспектора: параметры выделенного узла."""
    def __init__(self, params: "RenderPreviewParams", controller: "SceneController", parent=None):
        super().__init__(parent)
        self.params = params
        self.controller = controller
        self.setWidgetResizable(True)
        self.form = Form(self, sync=True)
        self.form.add_header(localization.get_text("inspector_panel.header"))
        self.setWidget(self.form)


        self._history_field = None

        self._wheel_history_field = None
        self._wheel_history_timer = QtCore.QTimer(self)
        self._wheel_history_timer.setSingleShot(True)
        self._wheel_history_timer.timeout.connect(self._finish_wheel_history)

        QtWidgets.QApplication.instance().focusChanged.connect(
            self._on_history_focus_changed
        )
        self._mat_field = None

        # Узлы-цели текущего режима и признак мульти-режима
        self._targets: list = []
        self._multi = False
        # Поля мульти-режима для подсказки «значения различаются»: (field, targets, attr)
        self._mixed_fields: list = []

        controller.selection_changed.connect(lambda _id: self.rebuild())
        controller.node_structure_changed.connect(self.rebuild)
        controller.tree_loaded.connect(lambda _id: self.rebuild())
        controller.materials_changed.connect(self._on_materials_changed)

        self.setMinimumSize(420, 200)
        self.rebuild()

    # ------------------------------------------------------------------
    # Построение формы
    # ------------------------------------------------------------------
    #region
    @staticmethod
    def _op_items():
        """Список операций."""
        # Наложение листа и клей группы — всегда бинарная операция
        return [(name, i) for i, name in enumerate(BINARY_OP_TYPE_NAMES)]

    @staticmethod
    def _unary_items():
        """Список унарных операций."""
        # Унарный модификатор; -1 = нет
        offset = len(BINARY_OP_TYPE_NAMES)
        return [("None", -1)] + [
            (name, offset + i) for i, name in enumerate(UNARY_OP_TYPE_NAMES)
        ]

    def _material_items(self):
        """Список материалов."""
        return [(m["name"] or f"Material {i}", i)
                for i, m in enumerate(self.controller.materials())]

    def _on_materials_changed(self):
        """Обновить список материалов в форме, если он изменился."""
        if self._mat_field is None:
            return
        try:
            self._mat_field.set_items(self._material_items())
        except RuntimeError:
            self._mat_field = None  # форму уже перестроили

    def _finish_wheel_history(self):
        """Завершить серию прокруток одного поля."""
        self._wheel_history_timer.stop()
        if self._wheel_history_field is None:
            return

        self._wheel_history_field = None
        self.params.end_scene_change()

    def eventFilter(self, obj, event):
        """Отслеживать события колеса мыши на виджетах формы, чтобы объединять их в одно действие в журнале изменений."""
        if event.type() == QtCore.QEvent.Wheel:
            field = self._field_for_widget(obj)

            if field is not None and field is not self._history_field:
                if self._wheel_history_field is not field:
                    self._finish_wheel_history()
                    self.params.begin_scene_change()
                    self._wheel_history_field = field

                # Каждое новое событие колеса продлевает ту же правку.
                self._wheel_history_timer.start(200)

        return super().eventFilter(obj, event)

    def _install_history_wheel_filters(self):
        """Следить и за основной формой, и за вложенными формами слотов."""
        for widget_type in (
            QtWidgets.QAbstractSpinBox,
            QtWidgets.QAbstractSlider,
        ):
            for widget in self.form.findChildren(widget_type):
                widget.installEventFilter(self)

    def _field_for_widget(self, widget):
        """Найти поле инспектора, которому принадлежит виджет с фокусом."""
        while widget is not None:
            if isinstance(widget, FormField):
                return widget if self.form.isAncestorOf(widget) else None
            widget = widget.parentWidget()
        return None

    def _finish_history_edit(self):
        """Завершить составную правку предыдущего поля."""
        if self._history_field is None:
            return
        self._history_field = None
        self.params.end_scene_change()

    def _on_history_focus_changed(self, old, new):
        """При переходе к другому полю закончить прежнюю правку."""
        field = self._field_for_widget(new)
        if field is self._history_field:
            return

        self._finish_history_edit()

        if self._wheel_history_field is not None:
            if self._wheel_history_field is not field:
                self._finish_wheel_history()

        if field is not None:
            self.params.begin_scene_change()
            self._history_field = field

    def rebuild(self):
        """Перестроить форму под текущее выделение."""
        self._finish_history_edit()
        self._finish_wheel_history()
        self.form.clear()
        self._mat_field = None
        self._mixed_fields = []
        self._targets = []
        self._multi = False

        nodes = self._selected_nodes()
        if not nodes:
            self.form.add_widget(QtWidgets.QLabel(localization.get_text("inspector_panel.no_selection")))
            return

        if len(nodes) > 1:
            # Смешанный выбор считаем выбором листьев: группы игнорируются
            leaves = [node for node in nodes if isinstance(node, (TreeObject, Operation))]
            self._multi = True
            self.form.add_widget(QtWidgets.QLabel(
                localization.get_text("inspector_panel.selected_count", count=len(nodes))))
            if not leaves:
                self.form.add_widget(QtWidgets.QLabel(
                    localization.get_text("inspector_panel.group_hint")))
                return
            self.form.add_widget(QtWidgets.QLabel(
                localization.get_text("inspector_panel.multi_hint")))
            self._targets = self._active_first(leaves)
            self._build_figure_fields()
            self._refresh_mixed_tooltips()
            self._install_history_wheel_filters()
            return

        node = nodes[0]
        self._targets = [node]
        if isinstance(node, GroupOperation):
            self.form.add_text(localization.get_text("inspector_panel.node_name"), self._bind_attr(self._node, "name"))
            self._build_group_fields(node)
            # Трансформации группы действуют на всех наследников,
            # как если бы они были выделены все
            leaf_nodes = SceneController._iter_leaf_nodes(node)
            self._build_transform_fields(
                lambda: self._figures_of_nodes(leaf_nodes),
                lambda: self.controller.commit_nodes(leaf_nodes),
            )
        else:
            self.form.add_text(localization.get_text("inspector_panel.node_name"), self._bind_attr(self._node, "name"))
            self._build_figure_fields(node)
        self._install_history_wheel_filters()

    # ------------------------------------------------------------------
    # Цели и режимы
    # ------------------------------------------------------------------
    #region
    def _selected_nodes(self) -> list:
        """Узлы текущего выделения без потерянных db_id."""
        db_ids = list(getattr(self.controller, "selected_node_ids", None) or [])
        if not db_ids:
            # после удаления узла список пуст, а активный узел остаётся
            primary = self.controller.selected_node_id
            if primary is not None and primary >= 0:
                db_ids = [primary]

        nodes = []
        for db_id in db_ids:
            node = self.controller.find_node(db_id)
            if node is not None:
                nodes.append(node)
        return nodes

    def _active_first(self, nodes: list) -> list:
        """Активный (последний выделенный) узел — первым."""
        active_id = self.controller.selected_node_id
        return sorted(nodes, key=lambda node: 0 if getattr(node, "db_id", None) == active_id else 1)

    @staticmethod
    def _bases_of_nodes(nodes) -> list:
        bases = []
        for node in nodes:
            base = node.base_object if isinstance(node, TreeObject) else node
            if base is not None:
                bases.append(base)
        return bases

    @classmethod
    def _figures_of_nodes(cls, nodes) -> list:
        return [base.figure for base in cls._bases_of_nodes(nodes) if base.figure is not None]

    def _target_bases(self):
        """Базовые операции целей; активная — первой."""
        return self._bases_of_nodes(self._targets)

    def _target_figures(self):
        """Фигуры целей; активная — первой."""
        return self._figures_of_nodes(self._targets)

    def _leaf_unary_enabled(self, node) -> bool:
        if self._multi:
            return any(isinstance(n, TreeObject) and n.unary_op is not None for n in self._targets)
        return isinstance(node, TreeObject) and node.unary_op is not None

    def _track_mixed(self, field, objs, attr):
        """Запомнить поле мульти-режима для подсказки «значения различаются»."""
        if self._multi:
            self._mixed_fields.append((field, objs, attr))
        return field

    def _refresh_mixed_tooltips(self):
        """Обновить подсказки «значения различаются» на полях мульти-режима."""
        for field, objs, attr in self._mixed_fields:
            values = [getattr(obj, attr, None) for obj in (objs() or ())]
            mixed = len(values) > 1 and any(not _same_value(v, values[0]) for v in values[1:])
            field.setToolTip(localization.get_text("inspector_panel.mixed_values") if mixed else "")

    #endregion

    def _operand_targets(self):
        """Объекты-источники операндов бинарной операции (активный — первым)."""
        if self._multi:
            return self._target_bases()
        node = self._node()
        if node is None:
            return []
        return [node.base_object if isinstance(node, TreeObject) else node]

    def _bind_operand(self, index):
        """Привязка операндов бинарной операции"""
        # Операнды бинарной операции: у группы — на самом узле,
        # у листа — на base_object обёртки TreeObject
        def get():
            objs = self._operand_targets()
            if not objs:
                return None
            ops = getattr(objs[0], "operands", None)
            return None if ops is None else (list(ops) + [0.0] * 4)[index]
        def set_(v):
            for obj in self._operand_targets():
                ops = list(getattr(obj, "operands", [])) + [0.0] * 4
                ops[index] = v
                obj.operands = ops[:4]
        return Binding(get, set_, commit=self._commit)

    def _unary_holders(self) -> list:
        """Узлы с унарным модификатором: (узел, операнды, это группа)."""
        if self._multi:
            nodes = self._targets
        else:
            node = self._node()
            nodes = [node] if node is not None else []

        holders = []
        for node in nodes:
            if isinstance(node, GroupOperation):
                holders.append((node, node.unary_operands, True))
            elif isinstance(node, TreeObject) and node.unary_op is not None:
                holders.append((node, node.unary_op.operands, False))
        return holders

    def _bind_unary_operand(self, index):
        """Привязка операндов унарного модификатора"""
        # Операнды унарной операции: у группы — unary_operands,
        # у листа — unary_op.operands
        def get():
            holders = self._unary_holders()
            if not holders:
                return None
            return (list(holders[0][1]) + [0.0] * 4)[index]
        def set_(v):
            for node, ops, is_group in self._unary_holders():
                values = list(ops) + [0.0] * 4
                values[index] = v
                if is_group:
                    node.unary_operands = values[:4]
                else:
                    node.unary_op.operands = values[:4]
        return Binding(get, set_, commit=self._commit)

    def _bind_leaf_unary_type(self):
        """Привязка типа унарного модификатора у листа."""
        # -1 = снять унарную операцию с листа
        def nodes():
            if self._multi:
                return [node for node in self._targets if isinstance(node, TreeObject)]
            node = self._node()
            return [node] if isinstance(node, TreeObject) else []
        def get():
            objs = nodes()
            if not objs:
                return None
            return objs[0].unary_op.op_type if objs[0].unary_op is not None else -1
        def set_(v):
            for node in nodes():
                if v == -1:
                    node.unary_op = None
                elif node.unary_op is not None:
                    node.unary_op.op_type = v
                else:
                    node.unary_op = Operation(v)
        return Binding(get, set_, commit=self._commit)

    @staticmethod
    def _repeat_of(fig) -> list:
        """repeat фигуры как список из 4 float (nx, ny, nz, w)."""
        return (list(getattr(fig, "repeat", None) or ()) + [0.0] * 4)[:4]

    @staticmethod
    def _repeat_default_step(fig) -> float:
        """Шаг при включении повтора: две ширины фигуры, чтобы копии не перекрывались."""
        elong = getattr(fig, "elongation", (1.0, 1.0, 1.0))
        size = max(float(elong[0]), float(elong[1]), float(elong[2]), 1.0) * abs(float(getattr(fig, "scale", 1.0)))
        return 2.0 * size

    def _bind_repeat_mode(self):
        """Режим повтора: 0 — выключен, 1 — линейный (w > 0), 2 — кольцо (w < 0)."""
        def get():
            figs = self._target_figures()
            if not figs:
                return None
            w = float(self._repeat_of(figs[0])[3])
            return 0 if w == 0.0 else (1 if w > 0.0 else 2)
        def set_(v):
            mode = int(v)
            for fig in self._target_figures():
                rep = self._repeat_of(fig)
                w = float(rep[3])
                if mode == 0:
                    rep[3] = 0.0
                else:
                    rep[3] = (1.0 if mode == 1 else -1.0) * (abs(w) if w != 0.0 else self._repeat_default_step(fig))
                fig.repeat = rep
        return Binding(get, set_, commit=self._commit)

    def _bind_repeat_count(self, index):
        """Число копий по оси: 0 — ось выключена, -1 — бесконечно, N — ровно N копий."""
        def get():
            figs = self._target_figures()
            if not figs:
                return None
            return int(round(float(self._repeat_of(figs[0])[index])))
        def set_(v):
            for fig in self._target_figures():
                rep = self._repeat_of(fig)
                rep[index] = float(int(v))
                fig.repeat = rep
        return Binding(get, set_, commit=self._commit)

    def _bind_repeat_step(self):
        """Шаг (линейный) или радиус и шаг (кольцо); знак w задаётся режимом."""
        def get():
            figs = self._target_figures()
            if not figs:
                return None
            w = float(self._repeat_of(figs[0])[3])
            return abs(w) if w != 0.0 else self._repeat_default_step(figs[0])
        def set_(v):
            for fig in self._target_figures():
                rep = self._repeat_of(fig)
                w = float(rep[3])
                rep[3] = (-1.0 if w < 0.0 else 1.0) * max(float(v), 0.001)
                fig.repeat = rep
        return Binding(get, set_, commit=self._commit)

    def _bind_center_position(self, figures, commit):
        """Позиция общего центра: правка сдвигает все фигуры на одну дельту."""
        def get():
            figs = figures()
            if not figs:
                return None
            center = figures_center([fig.translation for fig in figs])
            return [center.x(), center.y(), center.z()]
        def set_(v):
            figs = figures()
            if not figs:
                return
            positions = [fig.translation for fig in figs]
            delta = vec3(v[0], v[1], v[2]) - figures_center(positions)
            for fig, pos in zip(figs, translate_figures(positions, delta)):
                fig.translation = [pos.x(), pos.y(), pos.z()]
        return Binding(get, set_, commit=commit)

    def _bind_center_rotation(self, figures, commit):
        """Вращение вокруг общего центра: поле показывает 0 и задаёт дельту."""
        def get():
            return [0.0, 0.0, 0.0] if figures() else None
        def set_(v):
            figs = figures()
            if not figs:
                return
            positions = [fig.translation for fig in figs]
            rotations = [fig.rotation for fig in figs]
            new_positions, new_rotations = rotate_figures_around_point_euler(
                positions, rotations, figures_center(positions), v)
            for fig, pos, rot in zip(figs, new_positions, new_rotations):
                fig.translation = [pos.x(), pos.y(), pos.z()]
                fig.rotation = [rot.x(), rot.y(), rot.z()]
        return Binding(get, set_, commit=commit)

    def _build_transform_fields(self, figures, commit):
        """Трансформации группы целей относительно общего центра.

        Позиция — общий центр (запись сдвигает все фигуры на одну дельту),
        вращение — дельта вокруг центра (поле всегда показывает 0),
        масштаб и элонгация — абсолютное значение активной фигуры для всех.
        """
        self.form.add_header(localization.get_text("inspector_panel.build_figure_fields.transformations"))
        self.form.add_vec3(localization.get_text("inspector_panel.build_figure_fields.position"),
                           self._bind_center_position(figures, commit))
        self.form.add_angle_vec3(localization.get_text("inspector_panel.build_figure_fields.rotation"),
                                 self._bind_center_rotation(figures, commit))
        self.form.add_vec3(localization.get_text("inspector_panel.build_figure_fields.elongation"),
                           _MultiAttrBinding(figures, "elongation", commit=commit, transform=list))
        self.form.add_float(localization.get_text("inspector_panel.build_figure_fields.scale"),
                            _MultiAttrBinding(figures, "scale", commit=commit),
                            minimum=0.001, maximum=1000.0, step=0.01)

    def _build_group_fields(self, node):
        """Сборка полей для группы операций."""
        op_field = self.form.add_combo(
            localization.get_text("inspector_panel.build_group_fields.operation"), self._op_items(),
            self._bind_attr(self._node, "op_type"))
        smooth = self.form.add_float(
            localization.get_text("inspector_panel.build_group_fields.radius_or_coeff"), self._bind_operand(2),
            minimum=-1000.0, maximum=1000.0, step=0.01)
        smooth.setEnabled(node.op_type >= 3)
        op_field.changed.connect(lambda v: smooth.setEnabled(v >= 3))

        unary_field = self.form.add_combo(
            localization.get_text("inspector_panel.build_group_fields.modifier"), self._unary_items(),
            self._bind_attr(self._node, "unary_op_type"))
        unary_k = self.form.add_float(
            localization.get_text("inspector_panel.build_group_fields.unary_k"), self._bind_unary_operand(2),
            minimum=-1000.0, maximum=1000.0, step=0.01)
        unary_k.setEnabled(node.unary_op_type != -1)
        unary_field.changed.connect(lambda v: unary_k.setEnabled(v != -1))

    def _build_figure_fields(self, node=None):
        """Сборка полей листа; в мульти-режиме — для всех целей (активная — первая)."""
        if self._multi:
            bases = self._target_bases()
            base = bases[0] if bases else None
            has_figure = bool(self._target_figures())
        else:
            base = node.base_object if isinstance(node, TreeObject) else node
            has_figure = base is not None and base.figure is not None

        if not has_figure:
            self.form.add_widget(QtWidgets.QLabel(localization.get_text("inspector_panel.build_figure_fields.no_figure")))
            return

        # Тип фигуры (из реестра sdf_types; fallback — встроенные)
        sdf_types = self.controller.sdf_types()
        items = ([(t["name"], t["id"]) for t in sdf_types]
                 or [("Sphere", 0), ("Box", 1)])
        self._track_mixed(
            self.form.add_combo(localization.get_text("inspector_panel.build_figure_fields.type"), items,
                                self._fig_attr("type")),
            self._target_figures, "type")

        # Наложение листа — та же связка, что и у группы
        op_field = self._track_mixed(
            self.form.add_combo(localization.get_text("inspector_panel.build_figure_fields.operation"), self._op_items(),
                                self._base_attr("op_type")),
            self._target_bases, "op_type")
        smooth = self.form.add_float(localization.get_text("inspector_panel.build_figure_fields.radius_or_coeff"),
                                     self._bind_operand(2),
                                     minimum=-1000.0, maximum=1000.0, step=0.01)
        smooth.setEnabled(base.op_type >= 3)
        op_field.changed.connect(lambda v: smooth.setEnabled(v >= 3))

        # Унарная операция над SDF листа (round/shell)
        if self._multi or isinstance(node, TreeObject):
            unary_field = self.form.add_combo(
                localization.get_text("inspector_panel.build_figure_fields.unary_op"), self._unary_items(),
                self._bind_leaf_unary_type())
            unary_k = self.form.add_float(
                localization.get_text("inspector_panel.build_figure_fields.unary_k"), self._bind_unary_operand(2),
                minimum=-1000.0, maximum=1000.0, step=0.01)
            unary_k.setEnabled(self._leaf_unary_enabled(node))
            unary_field.changed.connect(lambda v: unary_k.setEnabled(v != -1))

        # Материал
        self._mat_field = self._track_mixed(
            self.form.add_combo(
                localization.get_text("inspector_panel.build_figure_fields.material"), self._material_items(),
                self._fig_attr("material_id")),
            self._target_figures, "material_id")

        # Цвет
        self._track_mixed(
            self.form.add_color(localization.get_text("inspector_panel.build_figure_fields.albedo"),
                                self._fig_attr("albedo", transform=list), krita=True),
            self._target_figures, "albedo")

        # Трансформации
        if self._multi:
            self._build_transform_fields(self._target_figures, self._commit)
        else:
            self.form.add_header(localization.get_text("inspector_panel.build_figure_fields.transformations"))
            self.form.add_vec3(localization.get_text("inspector_panel.build_figure_fields.position"),   self._fig_attr("translation", transform=list))
            self.form.add_angle_vec3(localization.get_text("inspector_panel.build_figure_fields.rotation"),  self._fig_attr("rotation",    transform=list))
            self.form.add_vec3(localization.get_text("inspector_panel.build_figure_fields.elongation"), self._fig_attr("elongation",  transform=list))
            self.form.add_float(localization.get_text("inspector_panel.build_figure_fields.scale"),  self._fig_attr("scale"),
                                minimum=0.001, maximum=1000.0, step=0.01)

        # Повтор
        self._build_repeat_fields()

        # Текстуры
        self.form.add_header(localization.get_text("inspector_panel.build_figure_fields.textures"))
        if self._multi:
            self.form.add_widget(TextureSlotsWidget(
                self.params, self.controller, base, commit=self._commit,
                targets=self._target_bases))
        else:
            self.form.add_widget(TextureSlotsWidget(
                self.params, self.controller, base, commit=self._commit))

    def _build_repeat_fields(self):
        """Поля повтора: режим, число копий по осям, шаг (в кольце — радиус и шаг)."""
        self.form.add_header(localization.get_text("inspector_panel.build_figure_fields.repeat"))
        mode_field = self.form.add_combo(
            localization.get_text("inspector_panel.build_figure_fields.repeat_mode"),
            [(localization.get_text("inspector_panel.build_figure_fields.repeat_mode.off"), 0),
             (localization.get_text("inspector_panel.build_figure_fields.repeat_mode.linear"), 1),
             (localization.get_text("inspector_panel.build_figure_fields.repeat_mode.ring"), 2)],
            self._bind_repeat_mode())
        for index, axis in enumerate(("x", "y", "z")):
            self.form.add_int(
                localization.get_text(f"inspector_panel.build_figure_fields.repeat_count_{axis}"),
                self._bind_repeat_count(index), minimum=-1, maximum=10000, step=1)
        step = self.form.add_float(
            localization.get_text("inspector_panel.build_figure_fields.repeat_step"),
            self._bind_repeat_step(), minimum=0.001, maximum=1000.0, step=0.05)
        step.setEnabled(mode_field.value() != 0)
        mode_field.changed.connect(lambda v: (step.setEnabled(v != 0), step.refresh()))

    #endregion

    # ------------------------------------------------------------------
    # Provider'ы и единый коммит
    # ------------------------------------------------------------------
    #region
    def _node(self):
        """Provider: актуальный выделенный узел."""
        return self.controller.selected_node()

    def _base(self):
        """Provider: актуальный базовый узел."""
        node = self._node()
        if isinstance(node, TreeObject):
            return node.base_object
        return node if isinstance(node, Operation) else None

    def _figure(self):
        """Provider: актуальная фигура (SDF) выделенного узла."""
        base = self._base()
        return base.figure if base is not None else None

    def _commit(self):
        """Сохранить изменения в выделенных узлах через контроллер."""
        if self._multi:
            self.controller.commit_nodes(self._targets)
        else:
            node = self._node()
            if node is not None:
                self.controller.commit_node(node)
        self._refresh_mixed_tooltips()

    def _bind_attr(self, target, attr, **kw):
        """Привязка атрибута объекта к полю формы."""
        return AttrBinding(target, attr, commit=self._commit, **kw)

    def _fig_attr(self, attr, **kw):
        """Атрибут фигуры: одиночный режим — provider, мульти — все цели."""
        if self._multi:
            return _MultiAttrBinding(self._target_figures, attr, commit=self._commit, **kw)
        return self._bind_attr(self._figure, attr, **kw)

    def _base_attr(self, attr, **kw):
        """Атрибут базовой операции листа."""
        if self._multi:
            return _MultiAttrBinding(self._target_bases, attr, commit=self._commit, **kw)
        return self._bind_attr(self._base, attr, **kw)

    #endregion