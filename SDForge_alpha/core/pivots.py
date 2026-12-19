"""
SDForge: точки трансформации фигур, центр вращения выделения и привязки листов.

Локальные оси фигуры (L0) — пространство после translation/rotation, но до
repeat/scale/elongation (см. evalNodeSDF в sdf_frag_bake_volume.frag):
    world = translation + rotate_vec3_euler(local, -rotation)
    local = inverse_rotate_vec3_euler(world - translation, -rotation)

Редактируются всегда базовые translation/rotation фигуры; время t передаётся
только там, где точку нужно показать на экране (маркер).
"""

import json
import math
from typing import Any, Iterable

from .. import localization
from ..config import log_debug
from .data_classes import (
    ORIGIN_PIVOT, Figure, GroupOperation, Operation, TreeObject,
)
from .math_utils import (
    axis_angle_to_quat, euler_to_quat, figures_center, inverse_rotate_vec3_euler,
    quat_conjugate, quat_mul, quat_to_euler, rotate_vec3_euler,
)

# Коды недействительности привязки (тексты для UI — в localization)
ATTACH_OK = ""
ATTACH_TARGET_MISSING = "target_missing"
ATTACH_PIVOT_MISSING = "pivot_missing"
ATTACH_CYCLE = "cycle"
ATTACH_TRAJECTORY = "trajectory"


# ══════════════════════════════════════════════════════════════
#  БАЗОВЫЕ ХЕЛПЕРЫ
# ══════════════════════════════════════════════════════════════
def _floats3(value: Any, default: tuple[float, float, float] = (0.0, 0.0, 0.0)):
    try:
        return (float(value[0]), float(value[1]), float(value[2]))
    except (TypeError, ValueError, IndexError, KeyError):
        return default


def _neg3(v) -> tuple[float, float, float]:
    return (-v[0], -v[1], -v[2])


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _shader_quat(rot):
    """Кватернион мировой ориентации фигуры в конвенции шейдера.

    rotate3D в шейдере — это Rz(-z)·Ry(y)·Rx(-x): плоскость xz вращается
    матрицей mat2 * vec2, что для Y даёт прямой поворот, а не обратный.
    math_utils.figure_euler_to_quat инвертирует все три угла и с шейдером
    не совпадает, поэтому здесь своя пара.
    """
    return euler_to_quat(-rot[0], rot[1], -rot[2])


def _shader_euler(q) -> tuple[float, float, float]:
    """Euler фигуры (x, y, z) из кватерниона мировой ориентации (_shader_quat)."""
    pitch, yaw, roll = quat_to_euler(q)
    return (-pitch, yaw, -roll)


def _eval_trajectory(figure, pos, rot, t: float | None = None):
    """Позиция и поворот в момент t при базовых pos/rot — та же конвенция, что в Figure.to_node."""
    tfn = getattr(figure, "trajectory_fn", None)
    if t is None or not callable(tfn):
        return pos, rot
    try:
        params = getattr(figure, "trajectory_params", None) or {}
        new_pos, new_rot = tfn(float(t), list(pos), list(rot), **dict(params))
        return _floats3(new_pos, pos), _floats3(new_rot, rot)
    except Exception as exc:
        log_debug(localization.get_text(
            "pivots.figure_eval_pos_rot.trajectory_failed.log_debug", error=exc))
        return pos, rot


def figure_eval_pos_rot(figure, t: float | None = None):
    """Позиция и поворот фигуры в момент t (по её базовым translation/rotation)."""
    return _eval_trajectory(figure, _floats3(getattr(figure, "translation", None)),
                            _floats3(getattr(figure, "rotation", None)), t)


def figure_point_to_world(figure, local, pos=None, rot=None):
    """Локальная точка фигуры → мировые координаты."""
    if pos is None or rot is None:
        pos, rot = figure_eval_pos_rot(figure)
    v = rotate_vec3_euler(_floats3(local), _neg3(rot))
    return (pos[0] + v.x(), pos[1] + v.y(), pos[2] + v.z())


def world_to_figure_point(figure, world, pos=None, rot=None):
    """Мировая точка → локальные координаты фигуры."""
    if pos is None or rot is None:
        pos, rot = figure_eval_pos_rot(figure)
    w = _floats3(world)
    v = inverse_rotate_vec3_euler(
        (w[0] - pos[0], w[1] - pos[1], w[2] - pos[2]), _neg3(rot))
    return (v.x(), v.y(), v.z())


# ══════════════════════════════════════════════════════════════
#  ТОЧКИ ФИГУРЫ
# ══════════════════════════════════════════════════════════════
def pivot_local(figure, name) -> tuple[float, float, float] | None:
    """Локальные координаты точки фигуры; None, если такой точки нет."""
    if name == ORIGIN_PIVOT:
        return (0.0, 0.0, 0.0)
    pivots = getattr(figure, "pivots", None) or {}
    if name not in pivots:
        return None
    return _floats3(pivots[name])


def pivot_names(figure) -> list[str]:
    """Имена точек фигуры: origin первым, остальные по алфавиту."""
    pivots = getattr(figure, "pivots", None) or {}
    return [ORIGIN_PIVOT] + sorted(name for name in pivots if name != ORIGIN_PIVOT)


def next_pivot_name(figure) -> str:
    """Свободное имя для новой точки: pivot1, pivot2, ..."""
    pivots = getattr(figure, "pivots", None) or {}
    index = 1
    while f"pivot{index}" in pivots:
        index += 1
    return f"pivot{index}"


def figure_pivot_world(figure, name, t: float | None = None):
    """Мировая позиция точки фигуры; None, если точки нет."""
    local = pivot_local(figure, name)
    if local is None:
        return None
    pos, rot = figure_eval_pos_rot(figure, t)
    return figure_point_to_world(figure, local, pos, rot)


def active_pivot_world(figure, t: float | None = None):
    """Мировая позиция активной точки фигуры (удалённая точка → origin)."""
    name = getattr(figure, "pivot_active", ORIGIN_PIVOT) or ORIGIN_PIVOT
    point = figure_pivot_world(figure, name, t)
    if point is None:
        point = figure_pivot_world(figure, ORIGIN_PIVOT, t)
    return point


def set_rotation_about_pivot(figure, new_rotation, t: float | None = None) -> None:
    """Задать поворот фигуры так, чтобы активная точка осталась на месте.

    Точка берётся в момент t — та же, что показывает маркер. Перевод
    подбирается итеративно: траектория может зависеть от базовых
    translation/rotation, поэтому одного пересчёта мало; без траектории
    хватает одной итерации.
    """
    name = getattr(figure, "pivot_active", ORIGIN_PIVOT) or ORIGIN_PIVOT
    local = pivot_local(figure, name) or (0.0, 0.0, 0.0)
    pos_t, rot_t = figure_eval_pos_rot(figure, t)
    center = figure_point_to_world(figure, local, pos_t, rot_t)
    rot = _floats3(new_rotation, _floats3(getattr(figure, "rotation", None)))
    new_pos = _floats3(getattr(figure, "translation", None))
    for _ in range(4):
        pos_t, rot_t = _eval_trajectory(figure, new_pos, rot, t)
        offset = rotate_vec3_euler(local, _neg3(rot_t))
        new_pos = (center[0] - (pos_t[0] - new_pos[0]) - offset.x(),
                   center[1] - (pos_t[1] - new_pos[1]) - offset.y(),
                   center[2] - (pos_t[2] - new_pos[2]) - offset.z())
    figure.rotation = list(rot)
    figure.translation = list(new_pos)


# ══════════════════════════════════════════════════════════════
#  ДЕРЕВО
# ══════════════════════════════════════════════════════════════
def node_db_id(node) -> int | None:
    return getattr(node, "db_id", None)


def leaf_figure(node) -> Figure | None:
    if isinstance(node, TreeObject):
        return node.base_object.figure
    if isinstance(node, Operation):
        return node.figure
    return None


def iter_leaf_nodes(node):
    if isinstance(node, (TreeObject, Operation)):
        yield node
    elif isinstance(node, GroupOperation):
        for child in node.childs:
            yield from iter_leaf_nodes(child)


def iter_leaf_figures(node) -> list[Figure]:
    figures = []
    for leaf in iter_leaf_nodes(node):
        fig = leaf_figure(leaf)
        if fig is not None:
            figures.append(fig)
    return figures


def iter_group_nodes(node):
    if isinstance(node, GroupOperation):
        yield node
        for child in node.childs:
            yield from iter_group_nodes(child)


def find_node(root, db_id):
    """Узел по db_id в поддереве root (None, если не найден)."""
    if root is None or db_id is None:
        return None
    if node_db_id(root) == db_id:
        return root
    if isinstance(root, GroupOperation):
        for child in root.childs:
            found = find_node(child, db_id)
            if found is not None:
                return found
    return None


def find_node_by_figure(root, figure):
    """Лист, которому принадлежит фигура (по идентичности объекта)."""
    if root is None or figure is None:
        return None
    for leaf in iter_leaf_nodes(root):
        if leaf_figure(leaf) is figure:
            return leaf
    return None


# ══════════════════════════════════════════════════════════════
#  ЦЕНТР ВРАЩЕНИЯ ВЫДЕЛЕНИЯ
# ══════════════════════════════════════════════════════════════
def parse_pivot_ref(value) -> tuple[int | None, str | None]:
    """'{"leaf": db_id, "pivot": имя}' → (db_id, имя); иначе (None, None)."""
    if not value:
        return None, None
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    leaf = _int_or_none(data.get("leaf"))
    name = data.get("pivot")
    if leaf is None or not isinstance(name, str) or not name:
        return None, None
    return leaf, name


def format_pivot_ref(leaf_db_id, pivot_name) -> str:
    """Пустая строка — общий центр; иначе JSON со ссылкой на точку листа."""
    if leaf_db_id is None or not pivot_name:
        return ""
    return json.dumps({"leaf": int(leaf_db_id), "pivot": str(pivot_name)},
                      ensure_ascii=False)


def _figures_center_world(figures: Iterable[Figure], t: float | None = None):
    positions = [figure_eval_pos_rot(fig, t)[0] for fig in figures]
    if not positions:
        return None
    center = figures_center(positions)
    return (center.x(), center.y(), center.z())


def _group_pivot_world(group: GroupOperation, t: float | None = None):
    """Точка pivot_ref группы: лист из ссылки должен лежать внутри неё."""
    leaf_id, name = parse_pivot_ref(getattr(group, "pivot_ref", ""))
    if leaf_id is None:
        return None
    fig = leaf_figure(find_node(group, leaf_id))
    if fig is None:
        return None
    local = pivot_local(fig, name)
    if local is None:
        return None
    pos, rot = figure_eval_pos_rot(fig, t)
    return figure_point_to_world(fig, local, pos, rot), fig


def resolve_selection_pivot(scene_root, selected_node_ids, figures=None,
                            t: float | None = None):
    """Мировая точка трансформации выделения и фигура-владелец точки.

    - один лист: его активная точка;
    - одна группа: точка pivot_ref, иначе общий центр её листьев;
    - несколько узлов или плоский список операций: общий центр figures.

    При t точка берётся в этот момент времени (с траекторией) — так маркер
    стоит на фигуре и едет вместе с ней. Без t — по базовым трансформациям.

    Возвращает (point, owner_figure); point=None, если фигур нет.
    """
    nodes = []
    if scene_root is not None:
        for db_id in selected_node_ids or ():
            node = find_node(scene_root, db_id)
            if node is not None and node not in nodes:
                nodes.append(node)

    if len(nodes) == 1:
        node = nodes[0]
        fig = leaf_figure(node)
        if fig is not None:
            record = attachment_record(fig)
            if record and attachment_problem(scene_root, node) == ATTACH_OK:
                # У привязанного листа центр вращения — точка привязки: поворот
                # вокруг другой точки решатель всё равно вернул бы на место
                point = figure_pivot_world(fig, record.get("self_pivot"), t)
                if point is not None:
                    return point, fig
            return active_pivot_world(fig, t), fig
        if isinstance(node, GroupOperation):
            resolved = _group_pivot_world(node, t)
            if resolved is not None:
                return resolved
            if figures is None:
                figures = iter_leaf_figures(node)
    if not figures:
        # Список выбранных фигур может быть пустым при непустом выделении
        # (индексы операций устарели) — берём фигуры из выбранных узлов
        figures = [fig for node in nodes for fig in iter_leaf_figures(node)]
    return _figures_center_world(figures, t), None


# ══════════════════════════════════════════════════════════════
#  ПРИВЯЗКИ ЛИСТОВ
# ══════════════════════════════════════════════════════════════
def attachment_record(figure) -> dict:
    record = getattr(figure, "pivot_attach", None)
    return record if isinstance(record, dict) else {}


def is_attached(figure) -> bool:
    return bool(attachment_record(figure))


def clear_attachment(figure) -> None:
    figure.pivot_attach = {}


def make_attachment(figure, target_figure, target_db_id,
                    target_pivot: str, self_pivot: str) -> None:
    """Привязать точку листа к точке другого листа; rel_rotation — по текущим поворотам."""
    figure.pivot_attach = {
        "target_db_id": int(target_db_id),
        "target_pivot": str(target_pivot),
        "self_pivot": str(self_pivot),
        "rel_rotation": [0.0, 0.0, 0.0],
    }
    reanchor_attachment(figure, target_figure)


def reanchor_attachment(figure, target_figure) -> None:
    """Пересчитать rel_rotation по текущим абсолютным поворотам листа и цели."""
    record = attachment_record(figure)
    if not record:
        return
    q_rel = quat_mul(
        quat_conjugate(_shader_quat(_floats3(target_figure.rotation))),
        _shader_quat(_floats3(figure.rotation)),
    )
    record["rel_rotation"] = list(_shader_euler(q_rel))


def _attachment_maps(root):
    """(by_id, target_of) по листьям дерева: фигуры по db_id и цели привязок."""
    by_id: dict[int, Figure] = {}
    target_of: dict[int, int | None] = {}
    for leaf in iter_leaf_nodes(root):
        db_id = node_db_id(leaf)
        fig = leaf_figure(leaf)
        if db_id is None or fig is None:
            continue
        by_id[db_id] = fig
        record = attachment_record(fig)
        if record:
            target_of[db_id] = _int_or_none(record.get("target_db_id"))
    return by_id, target_of


def _attachment_problem(db_id: int, figure: Figure, by_id, target_of) -> str:
    """Код причины недействительности привязки листа ("" — привязка валидна)."""
    target_id = target_of.get(db_id)
    target = by_id.get(target_id) if target_id is not None else None
    if target is None or target is figure:
        return ATTACH_TARGET_MISSING
    record = attachment_record(figure)
    if pivot_local(figure, record.get("self_pivot")) is None:
        return ATTACH_PIVOT_MISSING
    if pivot_local(target, record.get("target_pivot")) is None:
        return ATTACH_PIVOT_MISSING
    if (getattr(figure, "trajectory_fn", None) is not None
            or getattr(target, "trajectory_fn", None) is not None):
        return ATTACH_TRAJECTORY
    # Цикл: цепочка целей возвращается к самому листу
    seen = {db_id}
    current = target_id
    while current is not None:
        if current in seen:
            return ATTACH_CYCLE
        seen.add(current)
        current = target_of.get(current)
    return ATTACH_OK


def _dependency_order(target_of: dict[int, int | None]) -> list[int]:
    """Порядок решения: цель раньше зависящего от неё листа."""
    order: list[int] = []
    seen: set[int] = set()
    for start in target_of:
        chain: list[int] = []
        node: int | None = start
        while node is not None and node in target_of and node not in seen:
            seen.add(node)
            chain.append(node)
            node = target_of.get(node)
        order.extend(reversed(chain))
    return order


def attachment_target_figure(root, node) -> Figure | None:
    """Фигура цели привязки листа (None, если привязки нет или цель не найдена)."""
    fig = leaf_figure(node)
    if fig is None:
        return None
    target_id = _int_or_none(attachment_record(fig).get("target_db_id"))
    return leaf_figure(find_node(root, target_id)) if target_id is not None else None


def attachment_problem(root, node) -> str:
    """Код причины недействительности привязки узла ("" — валидна или привязки нет)."""
    fig = leaf_figure(node)
    db_id = node_db_id(node)
    if fig is None or db_id is None:
        return ATTACH_OK
    by_id, target_of = _attachment_maps(root)
    if db_id not in target_of:
        return ATTACH_OK
    return _attachment_problem(db_id, fig, by_id, target_of)


def attachment_depends_on(root, node, db_id: int) -> bool:
    """Зависит ли привязка узла (транзитивно) от листа db_id."""
    current = node
    seen: set = set()
    while current is not None:
        current_id = node_db_id(current)
        if current_id == db_id:
            return True
        if current_id in seen:
            return False
        seen.add(current_id)
        target_id = _int_or_none(
            attachment_record(leaf_figure(current)).get("target_db_id"))
        current = find_node(root, target_id) if target_id is not None else None
    return False


def reanchor_attachments(root, figures) -> None:
    """После прямой правки поворота привязанных листьев: пересчитать rel_rotation.

    Вызывается до решателя: он выводит поворот листа из rel_rotation, поэтому
    без пересчёта правка пользователя была бы затёрта.
    """
    if root is None:
        return
    for fig in figures:
        node = find_node_by_figure(root, fig)
        if node is None or not is_attached(fig):
            continue
        if attachment_problem(root, node) != ATTACH_OK:
            continue
        reanchor_attachment(fig, attachment_target_figure(root, node))


def solve_attachments(root) -> dict[int, str]:
    """Пересчитать привязанные листья по целям.

    Поворот и позиция привязанного листа выводятся из цели и rel_rotation,
    поэтому повторный вызов ничего не меняет. Возвращает {db_id: код причины};
    пустая строка — привязка решена.
    """
    by_id, target_of = _attachment_maps(root)
    if not target_of:
        return {}

    status: dict[int, str] = {}
    for db_id in _dependency_order(target_of):
        fig = by_id[db_id]
        reason = _attachment_problem(db_id, fig, by_id, target_of)
        if reason:
            status[db_id] = reason
            continue
        record = attachment_record(fig)
        target = by_id[target_of[db_id]]
        q_self = quat_mul(
            _shader_quat(_floats3(target.rotation)),
            _shader_quat(_floats3(record.get("rel_rotation"))),
        )
        rot = _shader_euler(q_self)
        target_point = figure_point_to_world(
            target, pivot_local(target, record.get("target_pivot")))
        offset = rotate_vec3_euler(
            pivot_local(fig, record.get("self_pivot")), _neg3(rot))
        fig.rotation = list(rot)
        fig.translation = [target_point[0] - offset.x(),
                           target_point[1] - offset.y(),
                           target_point[2] - offset.z()]
        status[db_id] = ATTACH_OK
    return status


# ══════════════════════════════════════════════════════════════
#  ОТРАЖЕНИЕ
# ══════════════════════════════════════════════════════════════
_AXES = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}


def _unit3(v):
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if length < 1e-12:
        return None
    return (v[0] / length, v[1] / length, v[2] / length)


def mirror_plane_normal(axis: str, frame: str, owner_figure=None):
    """Нормаль плоскости отражения: мировая ось или ось объекта-владельца точки."""
    axis = _AXES.get(str(axis).lower())
    if axis is None:
        return None
    if frame == "object" and owner_figure is not None:
        _pos, rot = figure_eval_pos_rot(owner_figure)
        v = rotate_vec3_euler(axis, _neg3(rot))
        return (v.x(), v.y(), v.z())
    return axis


def reflect_point_across_plane(point, plane_point, normal):
    """Отражение точки относительно плоскости (plane_point, normal)."""
    n = _unit3(_floats3(normal))
    p = _floats3(point)
    if n is None:
        return p
    c = _floats3(plane_point)
    k = 2.0 * ((p[0] - c[0]) * n[0] + (p[1] - c[1]) * n[1] + (p[2] - c[2]) * n[2])
    return (p[0] - k * n[0], p[1] - k * n[1], p[2] - k * n[2])


def reflect_euler_across_plane(rotation, normal):
    """Поворот фигуры, отражённый относительно плоскости с нормалью normal.

    R' = M·R·D, где M = I − 2nnᵀ, D = diag(−1, 1, 1). M = −Rot(n, π),
    D = −Rot(e_x, π), поэтому R' = Rot(n, π)·R·Rot(e_x, π) — собственный
    поворот: локальная ось X новой фигуры смотрит в зеркальную сторону.
    """
    n = _unit3(_floats3(normal))
    rot = _floats3(rotation)
    if n is None:
        return rot
    q = quat_mul(
        quat_mul(axis_angle_to_quat(n, math.pi), _shader_quat(rot)),
        axis_angle_to_quat(_AXES["x"], math.pi),
    )
    return _shader_euler(q)


def reflect_figures(figures, plane_point, normal) -> None:
    """Отразить фигуры относительно плоскости: позиция, поворот, локальная X точек.

    Локальная X точек меняет знак вместе с осью X фигуры — иначе точка
    уехала бы из плоскости на 2·local.x вдоль зеркальной оси.
    """
    for fig in figures:
        fig.translation = list(reflect_point_across_plane(
            getattr(fig, "translation", None), plane_point, normal))
        fig.rotation = list(reflect_euler_across_plane(
            getattr(fig, "rotation", None), normal))
        pivots = getattr(fig, "pivots", None) or {}
        for name, local in pivots.items():
            value = _floats3(local)
            pivots[name] = [-value[0], value[1], value[2]]
