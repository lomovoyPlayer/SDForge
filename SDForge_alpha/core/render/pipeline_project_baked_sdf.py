"""
Реализация SDF-рендерера SDForge поверх модульного ядра pipeline_base.py.

Полностью повторяет внешний контракт и поведение GPURenderer из renderer_mgl.py
(чанки превью, кеширование текстур и TBP, сигнатуры сцены, траектории,
экспорт с HDR-накоплением и ACES-тонмаппингом), открывая доступ к динамическому
редактированию этапов пайплайна ("preview", "export"), дебаг-режиму и
опциональному запуску в отдельном потоке (use_thread=True).
"""

import ctypes
import hashlib
import math
import time
import os
import struct
from array import array
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import moderngl
from PyQt5.QtCore import QRect, Qt, pyqtSignal
from PyQt5.QtGui import QImage, QPainter

from ... import localization
from ...config import (
    DEBUG_LOG_ENABLED,
    DEFAULT_TEXTURE_MAX_SIZE,
    SDF_FRAG_FAST_PATH,
    SDF_FRAG_MODULAR_BAKED_BAKE_VOLUME_PATH,
    SDF_FRAG_MODULAR_BAKED_POSTPROCESS_PATH,
    SDF_FRAG_MODULAR_BAKED_PRIMARY_RAY_PATH,
    SDF_FRAG_MODULAR_BAKED_PRIMARY_SHADE_SURFACE_PATH,
    SDF_FRAG_MODULAR_BAKED_SECONDARY_RAY_PATH,
    SDF_FRAG_MODULAR_BAKED_CHEEP_SHADE_SURFACE_PATH,
    SDF_VERT_PATH,
    log_debug,
)
from .shader_builder import SDFShaderManager
from ..data_classes import Figure, Material, Node, Operation, RGBA
from ..math_utils import rotate_vec3_euler, vec3
from .pipeline_base import (
    BasePipelineRenderer,
    CPUStage,
    FragmentStage,
    PipelineContext,
    RenderDebugConfig,
    RenderPipeline,
    RepeatStage,
    UniformAccessor,
)


GOLDEN_ANGLE = 2.39996322972865332

# Полуразмер бокса узла с бесконечным повтором: после обрезки в окно клипмапа
# это означает полный перебейк окна.
_UNBOUNDED_AABB_HALF = 1.0e9

_MATERIAL_FIELDS = (
    "roughness",
    "metallic",
    "subsurface",
    "sssColor",
    "transmission",
    "ior",
    "emission",
)

_NODE_FIELDS = ("operationType", "figureType", "params")

_EXPECTED_UNIFORMS = [
    "u_resolution", "u_fovYDeg", "u_camPos", "u_camRot", "u_lightCount",
    "u_lights", "u_LightPowerScale", "u_ambientLightColor", "u_ambientLightIntensity",
    "u_showFloor", "u_transparentBackground", "u_maxReflectCount",
    "u_physGlass", "u_areaRayCount", "u_topLightCount", "u_ngonPhase",
    "u_fastMode", "u_TBP", "u_TBPWidth", "u_materialsCount", "u_nodesCount",
    "u_time", "u_textures",
]

# Битовая маска выделенных узлов в шейдере обводки: 4 слова по 32 бита
# (совпадает с _SDFPersistentState.NODES_MAX_LENGTH)
_OUTLINE_MASK_WORDS = 4
_OUTLINE_MAX_NODES = _OUTLINE_MASK_WORDS * 32


#region Иммутабельные снимки сцены для безопасной передачи между потоками

@dataclass(frozen=True)
class _FrozenTextureInput:
    """Обёртка QImage с сохранённым исходным cacheKey() до пересечения границы потока."""
    cache_key: int
    image: QImage

    def cacheKey(self) -> int:
        return self.cache_key

    def width(self) -> int:
        return self.image.width()

    def height(self) -> int:
        return self.image.height()


@dataclass(frozen=True)
class _FrozenTexSlot:
    id: int
    offset: tuple[float, float]
    rotation: float
    original_size: tuple[float, float]
    tiling_scale: float
    depth_scale: float = 0.0
    is_heightmap: bool = False


@dataclass(frozen=True)
class _FrozenMaterial:
    roughness: float
    metallic: float
    transmission: float
    subsurface: float
    sss_color: tuple[float, float, float]
    ior: float
    emission: float

    @classmethod
    def from_material(cls, mat: Material) -> "_FrozenMaterial":
        sc = mat.sss_color or (1.0, 0.5, 0.25)
        return cls(
            roughness=float(mat.roughness),
            metallic=float(mat.metallic),
            transmission=float(mat.transmission),
            subsurface=float(mat.subsurface),
            sss_color=(float(sc[0]), float(sc[1]), float(sc[2])),
            ior=float(mat.ior),
            emission=float(mat.emission),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "roughness": self.roughness,
            "metallic": self.metallic,
            "transmission": self.transmission,
            "subsurface": self.subsurface,
            "sssColor": self.sss_color,
            "ior": self.ior,
            "emission": self.emission,
        }


@dataclass(frozen=True)
class _FrozenFigure:
    type: int
    albedo: tuple[float, float, float]
    material_id: int
    translation: tuple[float, float, float]
    register_id: int
    rotation: tuple[float, float, float]
    elongation: tuple[float, float, float]
    scale: float
    node_textures: tuple[_FrozenTexSlot, _FrozenTexSlot, _FrozenTexSlot]
    extra_params: tuple[tuple[float, ...], ...]
    repeat: tuple[float, float, float, float]
    trajectory_fn_id: str
    trajectory_params: tuple[tuple[str, Any], ...]
    trajectory_fn: Any

    @classmethod
    def from_figure(cls, fig: Figure) -> "_FrozenFigure":
        slots = []
        for idx, tex in enumerate(fig.node_textures[:3]):
            has_depth = hasattr(tex, "depth_scale")
            slots.append(
                _FrozenTexSlot(
                    id=int(tex.id),
                    offset=(float(tex.offset[0]), float(tex.offset[1])),
                    rotation=float(tex.rotation),
                    original_size=(float(tex.original_size[0]), float(tex.original_size[1])),
                    tiling_scale=float(tex.tiling_scale),
                    depth_scale=float(getattr(tex, "depth_scale", 0.0)),
                    is_heightmap=(idx == 2 or has_depth),
                )
            )
        t_params = tuple(sorted((str(k), v) for k, v in (fig.trajectory_params or {}).items()))
        return cls(
            type=int(fig.type),
            albedo=(float(fig.albedo[0]), float(fig.albedo[1]), float(fig.albedo[2])),
            material_id=int(fig.material_id),
            translation=(float(fig.translation[0]), float(fig.translation[1]), float(fig.translation[2])),
            register_id=int(fig.register_id),
            rotation=(float(fig.rotation[0]), float(fig.rotation[1]), float(fig.rotation[2])),
            elongation=(float(fig.elongation[0]), float(fig.elongation[1]), float(fig.elongation[2])),
            scale=float(fig.scale),
            node_textures=(slots[0], slots[1], slots[2]),
            extra_params=tuple(tuple(float(x) for x in row) for row in (fig.extra_params or ())),
            repeat=tuple(float(v) for v in fig.repeat),
            trajectory_fn_id=str(fig.trajectory_fn_id or ""),
            trajectory_params=t_params,
            trajectory_fn=fig.trajectory_fn,
        )

    def to_node(self, t: float | None = None) -> Node:
        pos = list(self.translation)
        rot = list(self.rotation)

        if t is not None and self.trajectory_fn is not None and callable(self.trajectory_fn):
            try:
                pos, rot = self.trajectory_fn(
                    t, list(self.translation), list(self.rotation), **dict(self.trajectory_params)
                )
            except Exception as exc:
                log_debug(f"Error in frozen Figure trajectory_fn: {exc}")

        albedo_tex, normal_tex, height_tex = self.node_textures
        shift = 1
        albedo_shift = normal_shift = height_shift = 0
        if albedo_tex.id >= 0:
            albedo_shift = shift
            shift += 1
        if normal_tex.id >= 0:
            normal_shift = shift
            shift += 1
        if height_tex.id >= 0:
            height_shift = shift

        node_textures_id = [-1, -1, -1]
        texture_params = []
        if albedo_tex.id >= 0:
            node_textures_id[0] = albedo_shift * 100 + albedo_tex.id
            texture_params.append((albedo_tex.offset[0], albedo_tex.offset[1], albedo_tex.rotation, 0.0))
            texture_params.append((albedo_tex.original_size[0], albedo_tex.original_size[1], albedo_tex.tiling_scale, 0.0))
        if normal_tex.id >= 0:
            node_textures_id[1] = normal_shift * 100 + normal_tex.id
            texture_params.append((normal_tex.offset[0], normal_tex.offset[1], normal_tex.rotation, 0.0))
            texture_params.append((normal_tex.original_size[0], normal_tex.original_size[1], normal_tex.tiling_scale, 0.0))
        if height_tex.id >= 0:
            node_textures_id[2] = height_shift * 100 + height_tex.id
            texture_params.append((height_tex.offset[0], height_tex.offset[1], height_tex.rotation, 0.0))
            texture_params.append((height_tex.original_size[0], height_tex.original_size[1], height_tex.tiling_scale, height_tex.depth_scale))

        params = [
            RGBA(self.albedo[0], self.albedo[1], self.albedo[2], float(self.material_id)),
            RGBA(float(pos[0]), float(pos[1]), float(pos[2]), float(self.register_id)),
            RGBA(float(rot[0]), float(rot[1]), float(rot[2]), 0.0),
            RGBA(self.elongation[0], self.elongation[1], self.elongation[2], self.scale),
            RGBA(float(node_textures_id[0]), float(node_textures_id[1]), float(node_textures_id[2]), 0.0),
            RGBA(self.repeat[0], self.repeat[1], self.repeat[2], self.repeat[3]),
        ]
        for values in texture_params:
            params.append(RGBA(values[0], values[1], values[2], values[3]))
        for values in self.extra_params:
            if len(values) == 4:
                params.append(RGBA(values[0], values[1], values[2], values[3]))
        return Node(0, self.type, params)


@dataclass(frozen=True)
class _FrozenOperation:
    op_type: int
    operands: tuple[float, float, float, float]
    figure: _FrozenFigure | None

    @classmethod
    def from_operation(cls, op: Operation) -> "_FrozenOperation":
        ops = op.operands
        return cls(
            op_type=int(op.op_type),
            operands=(float(ops[0]), float(ops[1]), float(ops[2]), float(ops[3])),
            figure=_FrozenFigure.from_figure(op.figure) if op.figure is not None else None,
        )

    def to_node(self, t: float | None = None) -> Node:
        params = [RGBA(self.operands[0], self.operands[1], self.operands[2], self.operands[3])]
        fig_type = -1
        if self.figure is not None:
            fig_type = self.figure.type if self.figure.type >= 0 else -1
            params.extend(self.figure.to_node(t).params)
        return Node(self.op_type, fig_type, params)

#endregion


#region Кеш текстур и меж-кадровое состояние SDF-сцены

class _TextureFitCache:
    """LRU-кеш приведённых к размеру слоя QImage с бюджетом по байтам."""

    def __init__(self, max_bytes: int = 256 * 1024 * 1024):
        self._items: OrderedDict[tuple, QImage] = OrderedDict()
        self._bytes: int = 0
        self._max_bytes: int = max_bytes

    def get(self, key: tuple) -> QImage | None:
        img = self._items.get(key)
        if img is not None:
            self._items.move_to_end(key)
        return img

    def put(self, key: tuple, img: QImage) -> None:
        size = img.byteCount()
        if size > self._max_bytes:
            return
        old = self._items.pop(key, None)
        if old is not None:
            self._bytes -= old.byteCount()
        while self._bytes + size > self._max_bytes and self._items:
            _, evicted = self._items.popitem(last=False)
            self._bytes -= evicted.byteCount()
        self._items[key] = img
        self._bytes += size

    def clear(self) -> None:
        self._items.clear()
        self._bytes = 0


class _SDFPersistentState:
    """Состояние шейдеров, кешей текстур и ревизий сцены внутри потока контекста."""

    LIGHT_MAX_COUNT = 16
    MATERIALS_LIST_MAX_LENGTH = 64
    NODES_MAX_LENGTH = 128
    GLASS_MAX_COUNT = 32

    def __init__(self, dbg_fn):
        self._dbg = dbg_fn
        self.vert_code: str = ""
        self.frag_code: str = ""
        self.primary_ray_frag_code: str = ""
        self.shade_surface_frag_code: str = ""
        self.secondary_ray_frag_code: str = ""
        self.cheap_shade_frag_code: str = ""
        self.postprocess_frag_code: str = ""
        self.bake_volume_frag_code: str = ""

        self.fit_cache = _TextureFitCache()
        self.textures_signature: tuple | None = None
        self.texture_array_size: tuple[int, int, int] = (1, 1, 1)

        self.scene_signature: tuple | None = None
        self.has_trajectories: bool = False
        self.last_node_time: float | None = None

        self.materials_dicts: list[dict[str, Any]] = []
        self.nodes_dicts: list[dict[str, Any]] = []
        self.tbp_width: int = 1
        self.materials_rev: int = 0
        self.nodes_rev: int = 0
        self.program_synced_revs: dict[int, tuple[int, int]] = {}

        # Восстановление геометрии превью после экспорта
        self.saved_preview_metrics: tuple[float, float, float, int] | None = None

    def reset_scene_tracking(self) -> None:
        self.scene_signature = None
        self.has_trajectories = False
        self.last_node_time = None
        self.program_synced_revs.clear()

    def clear_all(self) -> None:
        self.fit_cache.clear()
        self.textures_signature = None
        self.reset_scene_tracking()
        self.materials_dicts.clear()
        self.nodes_dicts.clear()

    # --- Подготовка TextureArray ---

    def ensure_default_texture_array(self, pctx: PipelineContext) -> None:
        if "scene_textures" in pctx.pool.textures:
            return
        white = bytes([255, 255, 255, 255])
        pctx.pool.ensure_texture_array(
            "scene_textures",
            size=(1, 1, 1),
            components=4,
            data=white,
            dtype="f1",
            filter_mode=(moderngl.LINEAR, moderngl.LINEAR),
            repeat_x=True,
            repeat_y=True,
        )
        self.texture_array_size = (1, 1, 1)
        self._dbg("renderer_mgl._ensure_default_texture_array.created.log_debug")

    def update_texture_array(self, pctx: PipelineContext, images: list | None) -> None:
        if not images:
            self.textures_signature = None
            self.ensure_default_texture_array(pctx)
            return

        signature = (tuple(img.cacheKey() for img in images), len(images))
        if signature == self.textures_signature and "scene_textures" in pctx.pool.textures:
            return

        cap = int(DEFAULT_TEXTURE_MAX_SIZE)
        tw = min(max(img.width() for img in images), cap)
        th = min(max(img.height() for img in images), cap)

        layers_data = []
        for item in images:
            raw_qimg = item.image if isinstance(item, _FrozenTextureInput) else item
            ckey = item.cacheKey()
            layer = self._normalize_layer(raw_qimg, ckey, tw, th)
            layers_data.append(self._qimage_to_rgba8888_bytes(layer))

        depth = len(layers_data)
        blob = b"".join(layers_data)
        new_size = (tw, th, depth)

        if "scene_textures" in pctx.pool.textures and self.texture_array_size != new_size:
            self._dbg(
                "renderer_mgl.set_texture_array.resized.log_debug",
                old_size=self.texture_array_size,
                new_size=new_size,
            )

        _, created = pctx.pool.ensure_texture_array(
            "scene_textures",
            size=new_size,
            components=4,
            data=blob,
            dtype="f1",
            filter_mode=(moderngl.LINEAR, moderngl.LINEAR),
            repeat_x=True,
            repeat_y=True,
        )
        self.texture_array_size = new_size
        self.textures_signature = signature
        if created:
            self._dbg("renderer_mgl.set_texture_array.created.log_debug", size=new_size)
        else:
            self._dbg("renderer_mgl.set_texture_array.updated.log_debug", size=new_size)

    def _normalize_layer(self, image: QImage, cache_key: int, tw: int, th: int) -> QImage:
        key = (cache_key, tw, th)
        cached = self.fit_cache.get(key)
        if cached is not None:
            return cached
        fitted = self._downscale_oversize(image, tw, th)
        layer = self._pad_layer(fitted.convertToFormat(QImage.Format_RGBA8888), tw, th)
        self.fit_cache.put(key, layer)
        self._dbg(
            "renderer_mgl._normalize_layer.cache_miss.log_debug",
            src_w=image.width(),
            src_h=image.height(),
            tw=tw,
            th=th,
            content_w=fitted.width(),
            content_h=fitted.height(),
        )
        return layer

    @staticmethod
    def _downscale_oversize(img: QImage, tw: int, th: int) -> QImage:
        if img.width() <= tw and img.height() <= th:
            return img
        scale = min(tw / img.width(), th / img.height())
        fw = max(1, int(img.width() * scale + 0.5))
        fh = max(1, int(img.height() * scale + 0.5))
        cur = img.convertToFormat(QImage.Format_RGBA8888)
        while cur.width() // 2 >= fw and cur.height() // 2 >= fh:
            cur = cur.scaled(
                cur.width() // 2, cur.height() // 2, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
        if cur.width() == fw and cur.height() == fh:
            return cur
        return cur.scaled(fw, fh, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    @staticmethod
    def _pad_layer(img: QImage, tw: int, th: int) -> QImage:
        w, h = img.width(), img.height()
        if w == tw and h == th:
            return img
        canvas = QImage(tw, th, QImage.Format_RGBA8888)
        canvas.fill(0)
        p = QPainter(canvas)
        p.drawImage(0, 0, img)
        if w < tw:
            p.drawImage(QRect(w, 0, tw - w, h), img, QRect(w - 1, 0, 1, h))
        if h < th:
            p.drawImage(QRect(0, h, w, th - h), img, QRect(0, h - 1, w, 1))
        if w < tw and h < th:
            p.drawImage(QRect(w, h, tw - w, th - h), img, QRect(w - 1, h - 1, 1, 1))
        p.end()
        return canvas

    @staticmethod
    def _qimage_to_rgba8888_bytes(image: QImage) -> bytes:
        img = image.convertToFormat(QImage.Format_RGBA8888)
        bits = img.constBits()
        bits.setsize(img.byteCount())
        return bytes(bits)

    # --- Упаковка TBP и сигнатуры сцены ---

    def upload_tbp_and_nodes(self, pctx: PipelineContext, operations: list, time_val: float) -> None:
        nodes = [op.to_node(t=time_val) for op in operations]

        max_tex_w = 1000
        tbp_flat_data: list[float] = []
        total_pixels = 0
        for node in nodes:
            for rgba in node.params:
                tbp_flat_data.extend([rgba.r, rgba.g, rgba.b, rgba.a])
            total_pixels += len(node.params)

        if total_pixels == 0:
            tex_w, tex_h = 1, 1
            tbp_flat_data = [0.0, 0.0, 0.0, 0.0]
            padding_pixels = 0
        else:
            tex_w = min(total_pixels, max_tex_w)
            tex_h = math.ceil(total_pixels / max_tex_w)
            padding_pixels = (tex_w * tex_h) - total_pixels

        tbp_flat_data.extend([0.0] * (padding_pixels * 4))
        blob = struct.pack(f"{len(tbp_flat_data)}f", *tbp_flat_data)

        _, created = pctx.pool.ensure_texture_2d(
            "tbp",
            size=(tex_w, tex_h),
            components=4,
            data=blob,
            dtype="f4",
            filter_mode=(moderngl.NEAREST, moderngl.NEAREST),
            repeat_x=False,
            repeat_y=False,
        )
        if not created:
            self._dbg("renderer_mgl.compress_nodes_params_to_texture.updated.log_debug")

        nodes_data = []
        offset = 0
        for node in nodes:
            nodes_data.append({
                "operationType": int(node.operation_type),
                "figureType": int(node.figure_type),
                "params": (float(offset), float(offset + len(node.params))),
            })
            offset += len(node.params)

        self.tbp_width = int(tex_w)
        self.nodes_dicts = nodes_data
        self.last_node_time = time_val
        self.nodes_rev += 1

    def sync_scene_and_prepare_uniforms(self, pctx: PipelineContext, params: dict[str, Any]) -> None:
        materials = params["materials"]
        operations = params["operations"]
        time_val = float(params["time_val"])

        lights = []
        glasses = []
        for i, op in enumerate(operations):
            if op.figure is not None and 0 <= op.figure.material_id < len(materials):
                mat = materials[op.figure.material_id]
                if mat.emission > 0.0:
                    lights.append(i)
                if mat.transmission > 0.0:
                    glasses.append(i)

        if len(lights) > self.LIGHT_MAX_COUNT:
            self._dbg(
                "renderer_mgl._pass_all_parameters.lights_limited.log_debug",
                limit=self.LIGHT_MAX_COUNT,
                count=len(lights),
            )
            lights = lights[: self.LIGHT_MAX_COUNT]

        if len(glasses) > self.GLASS_MAX_COUNT:
            glasses = glasses[: self.GLASS_MAX_COUNT]

        scene_sig = self._build_scene_signature(materials, operations)
        if scene_sig != self.scene_signature:
            self.scene_signature = scene_sig
            self.has_trajectories = any(
                op.figure is not None and op.figure.trajectory_fn is not None
                for op in operations
            )
            self.materials_dicts = [mat.to_dict() for mat in materials]
            self.materials_rev += 1
            self.upload_tbp_and_nodes(pctx, operations, time_val)
        elif self.has_trajectories and time_val != self.last_node_time:
            self.upload_tbp_and_nodes(pctx, operations, time_val)

        cam_pos = params["cam_pos"]
        cam_rot = params["cam_rot"]
        ambient_color = params["ambient_color"]

        pctx.blackboard.uniforms.update({
            "u_resolution": (float(pctx.render_w), float(pctx.render_h)),
            "u_fovYDeg": float(params["camera_fov_deg"]),
            "u_camPos": (float(cam_pos[0]), float(cam_pos[1]), float(cam_pos[2])),
            "u_camRot": (float(cam_rot[0]), float(cam_rot[1]), float(cam_rot[2])),
            "u_ambientLightColor": (float(ambient_color[0]), float(ambient_color[1]), float(ambient_color[2])),
            "u_ambientLightIntensity": float(params["ambient_intensity"]),
            "u_skySunAzimuthDeg": float(params["sky_sun_azimuth_deg"]),
            "u_skySunElevationDeg": float(params["sky_sun_elevation_deg"]),
            "u_skySunAngRadius": float(params["sky_sun_ang_radius"]),
            "u_skyAirDensity": float(params["sky_air_density"]),
            "u_showFloor": int(params["show_floor"]),
            "u_transparentBackground": int(params["transparent_bg"]),
            "u_maxReflectCount": int(params["max_reflect_count"]),
            "u_physGlass": bool(params["phys_glass"]),
            "u_areaRayCount": int(params["area_ray_count"]),
            "u_topLightCount": int(params["top_light_count"]),
            "u_ngonPhase": float(params["ngon_phase"]),
            "u_sampleSeed": int(params["sample_seed"]),
            "u_dispersion": float(params["dispersion"]),
            "u_sampleCount": int(params["sample_count"]),
            "u_sampleId": int(params["sample_id"]),
            "u_outputLinear": bool(params["output_linear"]),
            "u_fastMode": bool(params["fast_mode"]),
            "u_time": time_val,
            "u_LightPowerScale": float(params["light_power_scale"]),
            "u_lightCount": int(len(lights)),
            "u_glassCount": int(len(glasses)),
            "u_TBPWidth": int(self.tbp_width),
        })
        pctx.blackboard.data["lights"] = lights
        pctx.blackboard.data["glasses"] = glasses

    def bind_uniforms_to_program(self, pctx: PipelineContext, uacc: UniformAccessor) -> None:
        for k, v in pctx.blackboard.uniforms.items():
            uacc.set_value(k, v)

        uacc.set_int_array(
            "u_lights",
            pctx.blackboard.data.get("lights", ()),
            fixed_size=self.LIGHT_MAX_COUNT,
            fill_value=0,
        )
        uacc.set_int_array(
            "u_glasses",
            pctx.blackboard.data.get("glasses", ()),
            fixed_size=self.GLASS_MAX_COUNT,
            fill_value=0,
        )

        # Загружаем тяжёлые массивы структур только если ревизия данных изменилась для этой программы
        prog_id = uacc.program.glo
        synced_mat_rev, synced_node_rev = self.program_synced_revs.get(prog_id, (-1, -1))

        if synced_mat_rev != self.materials_rev:
            uacc.set_value("u_materialsCount", int(len(self.materials_dicts)))
            uacc.set_struct_array(
                "u_materialsList",
                self.materials_dicts,
                self.MATERIALS_LIST_MAX_LENGTH,
                _MATERIAL_FIELDS,
            )

        if synced_node_rev != self.nodes_rev:
            uacc.set_value("u_nodesCount", int(len(self.nodes_dicts)))
            uacc.set_struct_array(
                "u_nodes",
                self.nodes_dicts,
                self.NODES_MAX_LENGTH,
                _NODE_FIELDS,
            )

        self.program_synced_revs[prog_id] = (self.materials_rev, self.nodes_rev)

    @staticmethod
    def _material_signature(materials: list) -> tuple:
        return tuple(
            (
                float(mat.roughness),
                float(mat.metallic),
                float(mat.transmission),
                float(mat.ior),
                float(mat.emission),
                float(mat.subsurface),
                tuple(float(v) for v in mat.sss_color),
            )
            for mat in materials
        )

    @staticmethod
    def _figure_signature(figure) -> tuple | None:
        if figure is None:
            return None

        def tex_sig(tex) -> tuple:
            return (
                int(tex.id),
                tuple(float(v) for v in tex.offset),
                float(tex.rotation),
                tuple(float(v) for v in tex.original_size),
                float(tex.tiling_scale),
                float(getattr(tex, "depth_scale", 0.0)),
            )

        t_params = (
            figure.trajectory_params
            if isinstance(figure.trajectory_params, tuple)
            else tuple(sorted(figure.trajectory_params.items()))
        )
        return (
            int(figure.type),
            tuple(float(v) for v in figure.albedo),
            int(figure.material_id),
            tuple(float(v) for v in figure.translation),
            int(figure.register_id),
            tuple(float(v) for v in figure.rotation),
            tuple(float(v) for v in figure.elongation),
            float(figure.scale),
            tuple(tuple(float(x) for x in values) for values in figure.extra_params),
            tuple(float(v) for v in figure.repeat),
            str(figure.trajectory_fn_id),
            t_params,
            tuple(tex_sig(tex) for tex in figure.node_textures),
        )

    @classmethod
    def _build_scene_signature(cls, materials: list, operations: list) -> tuple:
        return (
            cls._material_signature(materials),
            tuple(
                (
                    int(op.op_type),
                    tuple(float(v) for v in op.operands),
                    cls._figure_signature(op.figure),
                )
                for op in operations
            ),
        )

#endregion


#region Шейдеры GPU-накопления и тональной компрессии ACES (для экспорта)

_EXPORT_SANITIZE_ACCUM_FRAG = """#version 330
precision highp float;
uniform sampler2D u_sampleTex;
out vec4 fragColor;

float cleanChannel(float v) {
    return (isnan(v) || isinf(v)) ? 0.0 : v;
}

void main() {
    vec4 c = texelFetch(u_sampleTex, ivec2(gl_FragCoord.xy), 0);
    fragColor = vec4(cleanChannel(c.r), cleanChannel(c.g), cleanChannel(c.b), cleanChannel(c.a));
}
"""

_EXPORT_ACES_TONEMAP_FRAG = """#version 330
precision highp float;
uniform sampler2D u_accumTex;
uniform float u_invSampleCount;
out vec4 fragColor;

float acesFilm(float x) {
    return clamp((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0);
}

vec3 acesTonemap(vec3 c) {
    float peak = max(c.r, max(c.g, c.b));
    if (peak <= 1e-5) {
        return vec3(acesFilm(c.r), acesFilm(c.g), acesFilm(c.b));
    }
    float mapped = acesFilm(peak);
    float t = clamp((peak - 1.0) / 7.0, 0.0, 1.0);
    float desat = t * t * (3.0 - 2.0 * t) * 0.85;
    vec3 scaled = (c / peak) * mapped;
    return clamp(mix(scaled, vec3(mapped), desat), 0.0, 1.0);
}

void main() {
    vec4 avgColor = texelFetch(u_accumTex, ivec2(gl_FragCoord.xy), 0) * u_invSampleCount;
    vec3 ldr = acesTonemap(avgColor.rgb);
    fragColor = vec4(ldr, clamp(avgColor.a, 0.0, 1.0));
}
"""

#endregion


#region Реализация SDFPipelineRenderer (совместимая с GPURenderer)



_PREVIEW_REPROJECT_FRAG = """
#version 330 core
precision highp float;

in vec2 v_uv;

uniform sampler2D u_currColor;
uniform sampler2D u_currHitPosT;
uniform sampler2D u_currGeomNormal;
uniform sampler2D u_prevColor;
uniform sampler2D u_prevHitPosT;
uniform sampler2D u_prevGeomNormal;

uniform vec2  u_resolution;
uniform vec3  u_prevCamPos;
uniform vec3  u_prevCamRot;
uniform float u_prevFovYDeg;
uniform int   u_historyValid;
uniform float u_maxHistLen;

layout(location = 0) out vec4 outAccum; // rgb = accumulated HDR, a = history length (1..16)

mat2 rot2d(float a) {
    float s = sin(a), c = cos(a);
    return mat2(c, -s, s, c);
}

// Мир → камера. Камера в sdf_frag_primary_ray.frag вращается как v *= rotate(a)
// (X, затем Y, затем Z), поэтому обратный поворот — Z, Y, X с обратными знаками.
vec3 worldToCamera(vec3 p, vec3 angles) {
    p.xy *= rot2d(-angles.z);
    p.xz *= rot2d(-angles.y);
    p.yz *= rot2d(-angles.x);
    return p;
}

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    vec4 currCol = texelFetch(u_currColor, px, 0);
    vec4 currNorm = texelFetch(u_currGeomNormal, px, 0);
    vec4 currPosT = texelFetch(u_currHitPosT, px, 0);

    // Фон или сброс истории — без смешивания
    if (u_historyValid == 0 || currNorm.w < 0.5) {
        outAccum = vec4(currCol.rgb, 1.0);
        return;
    }

    // Репроекция hitPos в экранные координаты прошлого кадра
    vec3 pCam = worldToCamera(currPosT.xyz - u_prevCamPos, u_prevCamRot);
    if (pCam.z >= -1e-4) {
        outAccum = vec4(currCol.rgb, 1.0);
        return;
    }

    float focal = 1.0 / tan(0.5 * radians(u_prevFovYDeg));
    vec2 ndc = (pCam.xy / (-pCam.z)) * focal;
    ndc.x /= (u_resolution.x / max(u_resolution.y, 1.0));
    // Развёртка основного шейдера: v_uv = in_pos (clip, -1..1), uv = v_uv * 2.0 - 1.0,
    // поэтому доля экрана f = (uv + 3.0) / 4.0, а не uv * 0.5 + 0.5
    vec2 prevUV = (ndc + 3.0) * 0.25;

    if (any(lessThan(prevUV, vec2(0.001))) || any(greaterThan(prevUV, vec2(0.999)))) {
        outAccum = vec4(currCol.rgb, 1.0);
        return;
    }

    ivec2 prevPx = ivec2(clamp(prevUV * u_resolution, vec2(0.0), u_resolution - vec2(1.0)));
    vec4 prevNorm = texelFetch(u_prevGeomNormal, prevPx, 0);
    vec4 prevPosT = texelFetch(u_prevHitPosT, prevPx, 0);

    float posThresh = 0.04 * max(currPosT.w, 1.0);
    bool valid = (prevNorm.w > 0.5)
              && (dot(prevNorm.xyz, currNorm.xyz) > 0.90)
              && (length(prevPosT.xyz - currPosT.xyz) < posThresh);

    if (!valid) {
        outAccum = vec4(currCol.rgb, 1.0);
        return;
    }

    vec4 prevAcc = texture(u_prevColor, prevUV);
    float histLen = min(prevAcc.a + 1.0, max(u_maxHistLen, 1.0));
    float alpha = 1.0 / histLen;
    vec3 blended = mix(prevAcc.rgb, currCol.rgb, alpha);
    outAccum = vec4(blended, histLen);
}
"""

_PREVIEW_ATROUS_FRAG = """
#version 330 core
precision highp float;

uniform sampler2D u_inputColor;   // rgb = HDR, a = historyLen / alpha
uniform sampler2D u_hitPosT;
uniform sampler2D u_geomNormal;
uniform sampler2D u_albedo;

uniform int u_stepSize;
uniform int u_isFirstPass;
uniform int u_isLastPass;

layout(location = 0) out vec4 outColor;

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    ivec2 sz = textureSize(u_inputColor, 0);
    vec4 centerCol = texelFetch(u_inputColor, px, 0);
    vec4 centerNorm = texelFetch(u_geomNormal, px, 0);

    // Фон не фильтруем
    if (centerNorm.w < 0.5) {
        outColor = vec4(centerCol.rgb, 1.0);
        return;
    }

    vec4 centerPosT = texelFetch(u_hitPosT, px, 0);
    vec3 centerAlb = max(texelFetch(u_albedo, px, 0).rgb, vec3(0.03));

    vec3 cVal = (u_isFirstPass == 1) ? (centerCol.rgb / centerAlb) : centerCol.rgb;
    float cLum = dot(cVal, vec3(0.2126, 0.7152, 0.0722));

    const float k[3] = float[3](1.0, 2.0 / 3.0, 1.0 / 6.0);
    vec3 sum = cVal;
    float wSum = 1.0;

    float posSigma = 0.08 * max(centerPosT.w, 1.0);

    for (int dy = -1; dy <= 1; ++dy) {
        for (int dx = -1; dx <= 1; ++dx) {
            if (dx == 0 && dy == 0) continue;
            ivec2 q = clamp(px + ivec2(dx, dy) * u_stepSize, ivec2(0), sz - ivec2(1));
            vec4 qNorm = texelFetch(u_geomNormal, q, 0);
            if (qNorm.w < 0.5) continue;

            vec4 qPosT = texelFetch(u_hitPosT, q, 0);
            vec4 qCol = texelFetch(u_inputColor, q, 0);
            vec3 qVal = qCol.rgb;
            if (u_isFirstPass == 1) {
                vec3 qAlb = max(texelFetch(u_albedo, q, 0).rgb, vec3(0.03));
                qVal /= qAlb;
            }

            float wNorm = pow(max(dot(centerNorm.xyz, qNorm.xyz), 0.0), 32.0);
            float dPos = length(qPosT.xyz - centerPosT.xyz) / max(posSigma, 1e-4);
            float wPos = exp(-dPos * dPos);
            float qLum = dot(qVal, vec3(0.2126, 0.7152, 0.0722));
            float dLum = abs(cLum - qLum) / max(cLum * 0.5 + 0.15, 0.05);
            float wLum = exp(-dLum * dLum);

            float w = k[abs(dx)] * k[abs(dy)] * wNorm * wPos * wLum;
            sum += qVal * w;
            wSum += w;
        }
    }

    vec3 filtered = sum / max(wSum, 1e-5);
    if (u_isLastPass == 1) {
        filtered *= centerAlb;
    }
    outColor = vec4(filtered, 1.0);
}
"""

_PREVIEW_SAVE_PRIMARY_GBUF_FRAG = """
#version 330 core
precision highp float;

uniform sampler2D u_srcHitPosT;
uniform sampler2D u_srcGeomNormal;
uniform sampler2D u_srcAlbedo;

layout(location = 0) out vec4 outHitPosT;
layout(location = 1) out vec4 outGeomNormal;
layout(location = 2) out vec4 outAlbedo;

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    outHitPosT = texelFetch(u_srcHitPosT, px, 0);
    outGeomNormal = texelFetch(u_srcGeomNormal, px, 0);
    outAlbedo = texelFetch(u_srcAlbedo, px, 0);
}
"""

_PREVIEW_COPY_GBUF_FRAG = """
#version 330 core
precision highp float;

uniform sampler2D u_srcHitPosT;
uniform sampler2D u_srcGeomNormal;

layout(location = 0) out vec4 outHitPosT;
layout(location = 1) out vec4 outGeomNormal;

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    outHitPosT = texelFetch(u_srcHitPosT, px, 0);
    outGeomNormal = texelFetch(u_srcGeomNormal, px, 0);
}
"""

# Копия id узла первичного хита: после отскоков g_prev_a перезаписывается,
# поэтому обводке и пику нужен отдельный буфер, снятый сразу после primary ray.
_PREVIEW_NODEID_COPY_FRAG = """
#version 330 core
precision highp float;

uniform sampler2D u_srcRayDir_NodeId;

layout(location = 0) out vec4 outNodeId;

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    outNodeId = vec4(texelFetch(u_srcRayDir_NodeId, px, 0).w);
}
"""

# Копия мировой позиции первичного хита для пика точки трансформации: отдельный
# буфер, потому что g_prev_a перезаписывается отскоками, а в fast mode
# prev_prim_gbuf не обновляется.
_PREVIEW_PICKPOS_COPY_FRAG = """
#version 330 core
precision highp float;

uniform sampler2D u_srcHitPosT;

layout(location = 0) out vec4 outHitPosT;

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    outHitPosT = texelFetch(u_srcHitPosT, px, 0);
}
"""

_PREVIEW_OUTLINE_FRAG = """
#version 330 core
precision highp float;

uniform sampler2D u_nodeId;       // id узла во всех каналах, -1 = фон
uniform int  u_selectedMask[4];   // битовая маска выделенных узлов (128 бит)
uniform int  u_outlineRadius;     // радиус в пикселях рендера
uniform vec3 u_outlineColor;
uniform int  u_invert;

layout(location = 0) out vec4 outColor;

bool isSelected(int id) {
    if (id < 0 || id >= 128) {
        return false;
    }
    return ((u_selectedMask[id >> 5] >> (id & 31)) & 1) == 1;
}

int fetchId(ivec2 p, ivec2 size) {
    p = clamp(p, ivec2(0), size - ivec2(1));
    return int(floor(texelFetch(u_nodeId, p, 0).r + 0.5));
}

void main() {
    ivec2 px = ivec2(gl_FragCoord.xy);
    ivec2 size = textureSize(u_nodeId, 0);

    // Внешняя кромка: пиксель вне выделения, у которого есть выделенный сосед.
    // Остальные пиксели отбрасываем — blend не должен трогать кадр.
    if (isSelected(fetchId(px, size))) {
        discard;
    }

    for (int dy = -1; dy <= 1; ++dy) {
        for (int dx = -1; dx <= 1; ++dx) {
            if (dx == 0 && dy == 0) {
                continue;
            }
            if (isSelected(fetchId(px + ivec2(dx, dy) * u_outlineRadius, size))) {
                outColor = (u_invert == 1) ? vec4(1.0) : vec4(u_outlineColor, 1.0);
                return;
            }
        }
    }
    discard;
}
"""

# Маркер активной точки трансформации: диск в экранном пространстве поверх
# превью, без теста глубины — точка видна, даже если она внутри фигуры.
# Толщина линий осей маркера в пикселях экрана
_PIVOT_MARKER_LINE_PX = 2.0

# Маркер активной точки трансформации: точка и оси X/Y/Z в экранном пространстве
# поверх превью, без теста глубины — точка видна, даже если она внутри фигуры.
_PREVIEW_PIVOT_MARKER_FRAG = """#version 330 core
precision highp float;

uniform vec2  u_resolution;
uniform vec2  u_pivotCenter;      // центр в uv (y вверх)
uniform vec2  u_pivotAxisX;       // концы осей в uv
uniform vec2  u_pivotAxisY;
uniform vec2  u_pivotAxisZ;
uniform vec3  u_pivotAxisVisible; // 1 — ось нарисована
uniform float u_pivotRadius;      // радиус точки, пиксели рендера
uniform float u_pivotLineWidth;   // толщина линий, пиксели рендера
uniform vec3  u_pivotColor;

layout(location = 0) out vec4 outColor;

float segmentDistance(vec2 p, vec2 a, vec2 b) {
    vec2 ab = b - a;
    float len2 = dot(ab, ab);
    float t = (len2 > 1e-8) ? clamp(dot(p - a, ab) / len2, 0.0, 1.0) : 0.0;
    return distance(p, a + ab * t);
}

void main() {
    vec2 px = gl_FragCoord.xy;
    vec2 center = u_pivotCenter * u_resolution;

    float dist = distance(px, center);
    if (dist <= u_pivotRadius) {
        // Тёмная кайма — маркер читается и на светлом, и на тёмном фоне
        float border = max(1.0, u_pivotRadius * 0.3);
        outColor = (dist > u_pivotRadius - border) ? vec4(0.0, 0.0, 0.0, 1.0)
                                                   : vec4(u_pivotColor, 1.0);
        return;
    }

    // Оси, ушедшие за камеру, не рисуются. Скрытые оси получают заведомо
    // большое расстояние напрямую: mix() с 1e9 теряет точность float32
    // (результат квантуется с шагом 64), и порог перестаёт работать.
    vec3 axisDist = vec3(1e9);
    if (u_pivotAxisVisible.x > 0.5) {
        axisDist.x = segmentDistance(px, center, u_pivotAxisX * u_resolution);
    }
    if (u_pivotAxisVisible.y > 0.5) {
        axisDist.y = segmentDistance(px, center, u_pivotAxisY * u_resolution);
    }
    if (u_pivotAxisVisible.z > 0.5) {
        axisDist.z = segmentDistance(px, center, u_pivotAxisZ * u_resolution);
    }

    float nearest = min(axisDist.x, min(axisDist.y, axisDist.z));
    if (nearest > max(0.75, 0.5 * u_pivotLineWidth)) {
        discard;
    }
    vec3 axisColor = (nearest == axisDist.x) ? vec3(1.00, 0.25, 0.25)
                  : (nearest == axisDist.y) ? vec3(0.30, 0.90, 0.30)
                                            : vec3(0.35, 0.55, 1.00);
    outColor = vec4(axisColor, 1.0);
}
"""

_EXPORT_AVERAGE_FRAG = """#version 330 core
uniform sampler2D u_accumTex;
uniform float u_invSampleCount;
layout(location = 0) out vec4 out_Color;
void main()
{
    ivec2 px = ivec2(gl_FragCoord.xy);
    vec4 acc = texelFetch(u_accumTex, px, 0);
    out_Color = acc * u_invSampleCount;
}
"""


# OpenGL constants for GPU->GPU copy into GL_TEXTURE_3D
_GL_TEXTURE_3D = 0x806F


def _get_gl_copy_tex_sub_image_3d():
    """Возвращает функцию glCopyTexSubImage3D (PyOpenGL или ctypes fallback)."""
    try:
        from OpenGL.GL import glBindTexture, glCopyTexSubImage3D
        return glBindTexture, glCopyTexSubImage3D
    except Exception:
        pass
    try:
        lib = ctypes.windll.opengl32
        glBindTexture = lib.glBindTexture
        glBindTexture.argtypes = [ctypes.c_uint, ctypes.c_uint]
        glBindTexture.restype = None

        wglGetProcAddress = lib.wglGetProcAddress
        wglGetProcAddress.argtypes = [ctypes.c_char_p]
        wglGetProcAddress.restype = ctypes.c_void_p
        addr = wglGetProcAddress(b"glCopyTexSubImage3D")
        if not addr:
            return None, None
        proto = ctypes.WINFUNCTYPE(
            None,
            ctypes.c_uint, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int,
        )
        return glBindTexture, proto(addr)
    except Exception:
        return None, None


def _split_toroidal_range(w_min: int, w_max: int, res: int) -> list[tuple[int, int]]:
    """
    Разбивает воксельный диапазон [w_min..w_max] (включительно) на 1 или 2
    непересекающихся отрезка в пространстве тороидального слота [0..res-1].
    """
    length = w_max - w_min + 1
    if length <= 0:
        return []
    if length >= res:
        return [(0, res - 1)]
    s0 = w_min % res
    s1 = w_max % res
    if s0 <= s1:
        return [(s0, s1)]
    return [(s0, res - 1), (0, s1)]


class _ToroidalClipmap3D:
    """
    Тороидальный 3D-клипмап поверх GL_TEXTURE_3D (OpenGL 3.3 Core).
    Поддерживает:
      - частичное обновление крайних слоёв при движении камеры по бесконечной сцене;
      - частичное обновление dirty_box при сдвиге/редактировании отдельных примитивов;
      - полный rebake при первом кадре, телепорте или смене топологии.
    """

    def __init__(self, tex_name: str, grid_res: int, voxel_size: float, band_max: float):
        self.tex_name = tex_name
        self.grid_res = int(grid_res)
        self.voxel_size = float(voxel_size)
        self.band_max = float(band_max)
        self.origin_voxel: tuple[int, int, int] | None = None
        self.tex3d: moderngl.Texture3D | None = None

    def ensure_texture(self, pctx: PipelineContext) -> moderngl.Texture3D:
        if self.tex3d is None or self.tex_name not in pctx.pool.textures:
            tex = pctx.ctx.texture3d(
                (self.grid_res, self.grid_res, self.grid_res),
                components=4,
                dtype="f2",
            )
            tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
            tex.repeat_x = True
            tex.repeat_y = True
            tex.repeat_z = True
            pctx.pool.textures[self.tex_name] = tex
            self.tex3d = tex
            self.origin_voxel = None
        return self.tex3d

    def world_to_voxel(self, p: tuple[float, float, float]) -> tuple[int, int, int]:
        inv = 1.0 / self.voxel_size
        return (
            math.floor(p[0] * inv),
            math.floor(p[1] * inv),
            math.floor(p[2] * inv),
        )

    def desired_origin(self, cam_pos: tuple[float, float, float]) -> tuple[int, int, int]:
        half = self.grid_res // 2
        cv = self.world_to_voxel(cam_pos)
        return (cv[0] - half, cv[1] - half, cv[2] - half)

    def collect_camera_dirty_boxes(
        self, new_origin: tuple[int, int, int]
    ) -> tuple[bool, list[tuple[int, int, int, int, int, int]]]:
        """
        Возвращает (full_rebake, dirty_voxel_boxes), где каждый box =
        (wx_min, wy_min, wz_min, wx_max, wy_max, wz_max) в мировых вокселях.
        """
        res = self.grid_res
        if self.origin_voxel is None:
            self.origin_voxel = new_origin
            return True, [(
                new_origin[0], new_origin[1], new_origin[2],
                new_origin[0] + res - 1, new_origin[1] + res - 1, new_origin[2] + res - 1,
            )]

        old = self.origin_voxel
        dx = new_origin[0] - old[0]
        dy = new_origin[1] - old[1]
        dz = new_origin[2] - old[2]
        if dx == 0 and dy == 0 and dz == 0:
            return False, []

        if abs(dx) >= res // 2 or abs(dy) >= res // 2 or abs(dz) >= res // 2:
            self.origin_voxel = new_origin
            return True, [(
                new_origin[0], new_origin[1], new_origin[2],
                new_origin[0] + res - 1, new_origin[1] + res - 1, new_origin[2] + res - 1,
            )]

        boxes: list[tuple[int, int, int, int, int, int]] = []
        ox, oy, oz = new_origin
        if dx > 0:
            boxes.append((old[0] + res, oy, oz, ox + res - 1, oy + res - 1, oz + res - 1))
        elif dx < 0:
            boxes.append((ox, oy, oz, old[0] - 1, oy + res - 1, oz + res - 1))

        if dy > 0:
            boxes.append((ox, old[1] + res, oz, ox + res - 1, oy + res - 1, oz + res - 1))
        elif dy < 0:
            boxes.append((ox, oy, oz, ox + res - 1, old[1] - 1, oz + res - 1))

        if dz > 0:
            boxes.append((ox, oy, old[2] + res, ox + res - 1, oy + res - 1, oz + res - 1))
        elif dz < 0:
            boxes.append((ox, oy, oz, ox + res - 1, oy + res - 1, old[2] - 1))

        self.origin_voxel = new_origin
        return False, boxes

    def clamp_world_aabb_to_window(
        self, aabb_min: tuple[float, float, float], aabb_max: tuple[float, float, float]
    ) -> tuple[int, int, int, int, int, int] | None:
        if self.origin_voxel is None:
            return None
        ox, oy, oz = self.origin_voxel
        res = self.grid_res
        vmin = self.world_to_voxel(aabb_min)
        vmax = self.world_to_voxel(aabb_max)
        x0 = max(ox, vmin[0])
        y0 = max(oy, vmin[1])
        z0 = max(oz, vmin[2])
        x1 = min(ox + res - 1, vmax[0])
        y1 = min(oy + res - 1, vmax[1])
        z1 = min(oz + res - 1, vmax[2])
        if x0 > x1 or y0 > y1 or z0 > z1:
            return None
        return (x0, y0, z0, x1, y1, z1)

    def release(self, pctx: PipelineContext) -> None:
        if self.tex3d is not None:
            try:
                self.tex3d.release()
            except Exception:
                pass
            self.tex3d = None
        pctx.pool.textures.pop(self.tex_name, None)
        self.origin_voxel = None


def _make_gbuffer_attachments(prefix: str) -> tuple[tuple[str, int, str], ...]:
    """8 MRT-вложений (location 0..7) единого контракта G-Buffer (все f4 для совместимости с AMD)."""
    return (
        (f"{prefix}_color", 4, "f4"),
        (f"{prefix}_hit_pos_t", 4, "f4"),
        (f"{prefix}_bounce_state", 4, "f4"),
        (f"{prefix}_geom_normal", 4, "f4"),
        (f"{prefix}_ray_dir_node", 4, "f4"),
        (f"{prefix}_ray_origin_mat", 4, "f4"),
        (f"{prefix}_albedo", 4, "f4"),
        (f"{prefix}_throughput", 4, "f4"),
    )


def _make_gbuffer_samplers(base_samplers: dict[str, str], prefix: str) -> dict[str, str]:
    return {
        **base_samplers,
        "u_Color": f"{prefix}_color",
        "u_HitPos_T": f"{prefix}_hit_pos_t",
        "u_BounceState": f"{prefix}_bounce_state",
        "u_GeomNormal": f"{prefix}_geom_normal",
        "u_RayDir_NodeId": f"{prefix}_ray_dir_node",
        "u_RayOrigin_MatId": f"{prefix}_ray_origin_mat",
        "u_Albedo": f"{prefix}_albedo",
        "u_Throughput": f"{prefix}_throughput",
    }


_PREV_GBUF_A = _make_gbuffer_attachments("g_prev_a")
_PREV_GBUF_B = _make_gbuffer_attachments("g_prev_b")
_EXP_GBUF_A = _make_gbuffer_attachments("g_exp_a")
_EXP_GBUF_B = _make_gbuffer_attachments("g_exp_b")


def _read_text_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class BakedSDFPipelineRenderer(BasePipelineRenderer):
    """
    Модульный SDF-рендерер с двухуровневым тороидальным 3D-клипмапом (GL_TEXTURE_3D):
      - sdf_vol_coarse (32^3, full-range) — быстрые дальние шаги;
      - sdf_vol_fine   (128^3, narrow-band) — точные ближние шаги и частичный dirty-пересчёт
        при движении камеры по бесконечной сцене и при правке отдельных примитивов.
    """

    # (request_id, индекс узла в списке операций; -1 — промах/фон, мировая позиция хита
    # или None, время кадра, в котором сделан пик)
    pick_result = pyqtSignal(int, int, object, float)

    def __init__(
        self,
        parent=None,
        *,
        use_thread: bool = False,
        debug_config: RenderDebugConfig | None = None,
    ):
        super().__init__(parent, use_thread=use_thread, debug_config=debug_config)
        self._gl_bind_tex = None
        self._gl_copy_tex_sub_3d = None
        self._coarse_clipmap = _ToroidalClipmap3D(
            tex_name="sdf_vol_coarse",
            grid_res=32,
            voxel_size=0.5,
            band_max=1000.0,
        )
        self._fine_clipmap = _ToroidalClipmap3D(
            tex_name="sdf_vol_fine",
            grid_res=128,
            voxel_size=0.06,
            band_max=6.0 * 0.06,
        )
        self._prev_node_sigs: list[tuple] = []
        self._prev_node_aabbs: list[tuple[tuple[float, float, float], tuple[float, float, float]]] = []
        self._hist_idx: int = 0
        self._hist_valid: bool = False
        self._hist_frame_idx: int = 0
        self._prev_cam_pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._prev_cam_rot: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._prev_fov: float = 45.0
        self._prev_scene_sig: tuple | None = None
        self._prev_bake_time: float | None = None
        self._has_dynamic_scene: bool = False
        self._time_dep_fig_types: set[int] = {
            idx for idx, (_, code) in enumerate(SDFShaderManager.get_default_sdfs().items())
            if "u_time" in code
        }
        self._prof_frame_idx: int = 0
        self._prof_active: bool = False
        self._prof_t0: float = 0.0
        self._prof_acc: dict[str, float] = {}
        self._dbg("renderer_mgl.init.complete.log_debug")

    def _dbg(self, localization_key: str, **values) -> None:
        if not (self.debug_config.enabled or DEBUG_LOG_ENABLED):
            return
        log_debug(localization.get_text(localization_key, **values))

    @staticmethod
    def _state(pctx: PipelineContext) -> _SDFPersistentState:
        return pctx.custom_state["sdf"]

    @staticmethod
    def _load_and_build_modular_shaders(payload: dict) -> tuple[str, str, str, str, str, str, str]:
        vert_code = str(payload.get("vert_code") or "")
        if not vert_code:
            vert_code = _read_text_file(SDF_VERT_PATH)

        fast_code = ""
        try:
            fast_code = _read_text_file(SDF_FRAG_FAST_PATH)
        except OSError:
            fast_code = ""

        primary_raw = _read_text_file(SDF_FRAG_MODULAR_BAKED_PRIMARY_RAY_PATH)
        shade_raw = _read_text_file(SDF_FRAG_MODULAR_BAKED_PRIMARY_SHADE_SURFACE_PATH)
        secondary_raw = _read_text_file(SDF_FRAG_MODULAR_BAKED_SECONDARY_RAY_PATH)
        cheap_raw = _read_text_file(SDF_FRAG_MODULAR_BAKED_CHEEP_SHADE_SURFACE_PATH)
        postprocess_code = _read_text_file(SDF_FRAG_MODULAR_BAKED_POSTPROCESS_PATH)
        bake_raw = _read_text_file(SDF_FRAG_MODULAR_BAKED_BAKE_VOLUME_PATH)

        sdf_dict = payload.get("sdf_dict")

        _, primary_built = SDFShaderManager(base_shader=primary_raw, use_analytic_normals=True).update_shader(sdf_dict)
        _, shade_built = SDFShaderManager(base_shader=shade_raw, fast_render_code=fast_code, use_analytic_normals=True).update_shader(sdf_dict)
        _, secondary_built = SDFShaderManager(base_shader=secondary_raw, use_analytic_normals=True).update_shader(sdf_dict)
        _, cheap_built = SDFShaderManager(base_shader=cheap_raw, fast_render_code=fast_code, use_analytic_normals=True).update_shader(sdf_dict)
        _, bake_built = SDFShaderManager(base_shader=bake_raw, use_analytic_normals=True).update_shader(sdf_dict)

        return vert_code, primary_built, shade_built, secondary_built, cheap_built, postprocess_code, bake_built

    def get_warmup_shaders(self, payload: dict | None = None) -> list[dict]:
        """Программы для прогрева в отдельном процессе — те же, что компилирует handle_initialize."""
        (
            vert_code,
            primary_code,
            shade_code,
            secondary_code,
            cheap_code,
            post_code,
            bake_code,
        ) = self._load_and_build_modular_shaders(payload or {})

        # Ключи повторяют вызов ResourcePool.get_program, чтобы прогрев попал в тот же кеш драйвера.
        # _sdforge_name скрипт прогрева забирает до вызова ctx.program — имя нужно для лога.
        return [
            {
                "_sdforge_name": name,
                "vertex_shader": vert_code,
                "fragment_shader": frag_src,
                "geometry_shader": None,
                "varyings": [],
                "varyings_capture_mode": "interleaved",
            }
            for name, frag_src in (
                ("primary", primary_code),
                ("shade", shade_code),
                ("secondary", secondary_code),
                ("cheap", cheap_code),
                ("post", post_code),
                ("bake", bake_code),
            )
        ]

    def _bind_preview_primary_uniforms(self, pctx: PipelineContext, uacc: UniformAccessor) -> None:
        self._bind_all_uniforms(pctx, uacc)
        uacc.set_value("u_sampleSeed", 0)

    def _stage_preview_hist_commit(self, pctx: PipelineContext) -> None:
        params = pctx.blackboard.payload.get("params", {})
        if bool(params.get("fast_mode", False)):
            self._hist_valid = False
            return
        self._prev_cam_pos = tuple(float(v) for v in params.get("cam_pos", (0.0, 0.0, 0.0)))
        self._prev_cam_rot = tuple(float(v) for v in params.get("cam_rot", (0.0, 0.0, 0.0)))
        self._prev_fov = float(params.get("camera_fov_deg", 45.0))
        self._hist_idx = 1 - self._hist_idx
        self._hist_valid = True

    def _bind_all_uniforms(self, pctx: PipelineContext, uacc: UniformAccessor) -> None:
        self._state(pctx).bind_uniforms_to_program(pctx, uacc)
        for prefix_u, cm in (("u_coarse", self._coarse_clipmap), ("u_fine", self._fine_clipmap)):
            ov = cm.origin_voxel or (0, 0, 0)
            uacc.set_value(f"{prefix_u}OriginWorld", (ov[0] * cm.voxel_size, ov[1] * cm.voxel_size, ov[2] * cm.voxel_size))
            uacc.set_value(f"{prefix_u}VoxelSize", float(cm.voxel_size))
            uacc.set_value(f"{prefix_u}GridRes", int(cm.grid_res))
        uacc.set_value("u_fineBand", float(self._fine_clipmap.band_max))

    @staticmethod
    def _prepare_selection_and_outline(pctx: PipelineContext, params: dict[str, Any]) -> None:
        """Разбор выделения и настроек обводки в blackboard (до ветки fast_mode)."""
        selected: list[int] = []
        seen: set[int] = set()
        for raw_index in params.get("selected_nodes") or ():
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if 0 <= index < _OUTLINE_MAX_NODES and index not in seen:
                seen.add(index)
                selected.append(index)
        pctx.blackboard.data["selected_nodes"] = selected

        try:
            channels = list(params.get("outline_color") or ())[:3]
        except TypeError:
            channels = []
        color: list[float] = []
        for channel in channels:
            try:
                color.append(min(1.0, max(0.0, float(channel))))
            except (TypeError, ValueError):
                color.append(0.0)
        color.extend([0.0] * (3 - len(color)))

        try:
            thickness = float(params.get("outline_thickness", 2))
        except (TypeError, ValueError):
            thickness = 2.0
        scale = max(float(pctx.preview_scale), 1e-6)

        pctx.blackboard.data["outline"] = {
            "enabled": bool(params.get("outline_enabled", False)),
            "color": tuple(color),
            # толщина задаётся в пикселях экрана, буфер id — в пикселях рендера
            "radius_px": max(1, int(round(thickness / scale))),
            "invert": bool(params.get("outline_invert", False)),
        }

    @staticmethod
    def _prepare_pivot_marker(pctx: PipelineContext, params: dict[str, Any]) -> None:
        """Разбор маркера активной точки трансформации в blackboard.

        Экранные координаты (uv, y вверх) считает превьювер — он использует
        ту же модель камеры, что и основной шейдер.
        """
        def uv(value) -> tuple[float, float] | None:
            try:
                return (float(value[0]), float(value[1]))
            except (TypeError, ValueError, IndexError):
                return None

        marker = params.get("pivot_marker")
        center: tuple[float, float] | None = None
        axes: list[tuple[float, float] | None] = [None, None, None]
        if isinstance(marker, dict):
            center = uv(marker.get("center"))
            try:
                raw_axes = list(marker.get("axes") or ())[:3]
            except TypeError:
                raw_axes = []
            axes = [uv(item) for item in raw_axes] + [None] * (3 - len(raw_axes))

        try:
            channels = list(params.get("pivot_marker_color") or ())[:3]
        except TypeError:
            channels = []
        color: list[float] = []
        for channel in channels:
            try:
                color.append(min(1.0, max(0.0, float(channel))))
            except (TypeError, ValueError):
                color.append(0.0)
        color.extend([0.0] * (3 - len(color)))

        try:
            radius = float(params.get("pivot_marker_radius_px", 5.0))
        except (TypeError, ValueError):
            radius = 5.0
        scale = max(float(pctx.preview_scale), 1e-6)

        pctx.blackboard.data["pivot"] = {
            "enabled": bool(params.get("pivot_marker_enabled", False)) and center is not None,
            "center": center,
            "axes": axes,
            # размеры задаются в пикселях экрана, целевой буфер — в пикселях рендера
            "radius_px": max(1.0, radius / scale),
            "line_px": max(1.0, _PIVOT_MARKER_LINE_PX / scale),
            "color": tuple(color),
        }

    @staticmethod
    def _pivot_marker_active(pctx: PipelineContext) -> bool:
        return bool((pctx.blackboard.data.get("pivot") or {}).get("enabled"))

    @staticmethod
    def _want_pick_position(pctx: PipelineContext) -> bool:
        """Есть ли запрос пика, которому нужна мировая позиция хита."""
        for request in pctx.blackboard.payload.get("pick_requests") or ():
            if len(request) > 3 and request[3]:
                return True
        return False

    @staticmethod
    def _bind_pivot_uniforms(pctx: PipelineContext, uacc: UniformAccessor) -> None:
        pivot = pctx.blackboard.data.get("pivot") or {}
        axes = list(pivot.get("axes") or (None, None, None))
        uacc.set_value("u_resolution",
                       (float(pctx.render_w), float(pctx.render_h)))
        uacc.set_value("u_pivotCenter", tuple(pivot.get("center") or (0.0, 0.0)))
        uacc.set_value("u_pivotAxisX", tuple(axes[0] or (0.0, 0.0)))
        uacc.set_value("u_pivotAxisY", tuple(axes[1] or (0.0, 0.0)))
        uacc.set_value("u_pivotAxisZ", tuple(axes[2] or (0.0, 0.0)))
        uacc.set_value("u_pivotAxisVisible",
                       tuple(1.0 if axis is not None else 0.0 for axis in axes))
        uacc.set_value("u_pivotRadius", float(pivot.get("radius_px", 1.0)))
        uacc.set_value("u_pivotLineWidth", float(pivot.get("line_px", 1.0)))
        uacc.set_value("u_pivotColor", tuple(pivot.get("color", (1.0, 0.2, 0.2))))

    @staticmethod
    def _outline_active(pctx: PipelineContext) -> bool:
        outline = pctx.blackboard.data.get("outline") or {}
        return bool(outline.get("enabled")) and bool(pctx.blackboard.data.get("selected_nodes"))

    @staticmethod
    def _outline_invert(pctx: PipelineContext) -> bool:
        return bool((pctx.blackboard.data.get("outline") or {}).get("invert"))

    @staticmethod
    def _bind_outline_uniforms(pctx: PipelineContext, uacc: UniformAccessor) -> None:
        outline = pctx.blackboard.data.get("outline") or {}
        mask = [0] * _OUTLINE_MASK_WORDS
        for index in pctx.blackboard.data.get("selected_nodes") or ():
            mask[index >> 5] |= 1 << (index & 31)
        # int в GLSL знаковый 32-битный — старший бит слова приводим вручную
        mask = [value - (1 << 32) if value >= (1 << 31) else value for value in mask]

        uacc.set_int_array("u_selectedMask", mask, fixed_size=_OUTLINE_MASK_WORDS)
        uacc.set_value("u_outlineRadius", int(outline.get("radius_px", 1)))
        uacc.set_value("u_outlineColor", tuple(outline.get("color", (1.0, 0.667, 0.251))))
        uacc.set_value("u_invert", 1 if outline.get("invert") else 0)

    @staticmethod
    def _eval_fig_pos_rot(fig, time_val: float | None) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        base_pos = getattr(fig, "translation", getattr(fig, "position", (0.0, 0.0, 0.0)))
        base_rot = getattr(fig, "rotation", (0.0, 0.0, 0.0))
        pos = (float(base_pos[0]), float(base_pos[1]), float(base_pos[2]))
        rot = (float(base_rot[0]), float(base_rot[1]), float(base_rot[2]))
        tfn = getattr(fig, "trajectory_fn", None)
        if time_val is not None and tfn is not None and callable(tfn):
            try:
                tparams = getattr(fig, "trajectory_params", None) or {}
                if isinstance(tparams, tuple):
                    tparams = dict(tparams)
                p2, r2 = tfn(time_val, list(pos), list(rot), dict(tparams))
                pos = (float(p2[0]), float(p2[1]), float(p2[2]))
                rot = (float(r2[0]), float(r2[1]), float(r2[2]))
            except Exception:
                pass
        return pos, rot

    @classmethod
    def _estimate_node_aabb(cls, op_or_fig, time_val: float | None = None) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
        fig = getattr(op_or_fig, "figure", None)
        if fig is None:
            return None
        pos, rot = cls._eval_fig_pos_rot(fig, time_val)
        scale = abs(float(getattr(fig, "scale", 1.0)))
        elong = getattr(fig, "elongation", (1.0, 1.0, 1.0))
        rad = max(float(elong[0]), float(elong[1]), float(elong[2]), 1.0) * scale * 1.8

        rep = (list(getattr(fig, "repeat", None) or ()) + [0.0] * 4)[:4]
        w = float(rep[3])
        if w == 0.0:
            return (
                (pos[0] - rad, pos[1] - rad, pos[2] - rad),
                (pos[0] + rad, pos[1] + rad, pos[2] + rad),
            )

        counts = (float(rep[0]), float(rep[1]), float(rep[2]))
        step = abs(w)
        if w > 0.0:
            unbounded = min(counts) < 0.0
            ext = [rad + max(n - 1.0, 0.0) * step * 0.5 for n in counts]
        else:
            # Кольцо вокруг локальной Y: первое кольцо на радиусе step/2, кольца идут наружу с шагом step.
            unbounded = counts[1] < 0.0 or counts[2] < 0.0
            ring = rad + (max(counts[2], 1.0) - 0.5) * step
            ext = [ring, rad + max(counts[1] - 1.0, 0.0) * step * 0.5, ring]

        if unbounded:
            half = (_UNBOUNDED_AABB_HALF, _UNBOUNDED_AABB_HALF, _UNBOUNDED_AABB_HALF)
        else:
            # Сетка повтора повёрнута вместе с фигурой: мировые полуразмеры = |R| * ext.
            neg_rot = (-rot[0], -rot[1], -rot[2])
            ax = rotate_vec3_euler(vec3(1.0, 0.0, 0.0), neg_rot)
            ay = rotate_vec3_euler(vec3(0.0, 1.0, 0.0), neg_rot)
            az = rotate_vec3_euler(vec3(0.0, 0.0, 1.0), neg_rot)
            half = (
                abs(ax.x()) * ext[0] + abs(ay.x()) * ext[1] + abs(az.x()) * ext[2],
                abs(ax.y()) * ext[0] + abs(ay.y()) * ext[1] + abs(az.y()) * ext[2],
                abs(ax.z()) * ext[0] + abs(ay.z()) * ext[1] + abs(az.z()) * ext[2],
            )
        return (
            (pos[0] - half[0], pos[1] - half[1], pos[2] - half[2]),
            (pos[0] + half[0], pos[1] + half[1], pos[2] + half[2]),
        )

    def _bake_dirty_boxes(
        self,
        pctx: PipelineContext,
        clipmap: _ToroidalClipmap3D,
        dirty_boxes: list[tuple[int, int, int, int, int, int]],
    ) -> None:
        if not dirty_boxes or self._gl_copy_tex_sub_3d is None:
            return

        state = self._state(pctx)
        tex3d = clipmap.ensure_texture(pctx)
        res = clipmap.grid_res
        slice_rt = pctx.pool.ensure_target(
            "sdf_bake_slice_rt",
            size=(max(128, res), max(128, res)),
            components=4,
            dtype="f2",
            filter_mode=(moderngl.NEAREST, moderngl.NEAREST),
        )

        prog, uacc, _ = pctx.pool.get_program(
            vert_src=state.vert_code,
            frag_src=state.bake_volume_frag_code,
            dump_on_error=pctx.debug.dump_failed_shaders,
        )
        vbo = pctx.pool.ensure_quad_vbo()
        vao = pctx.ctx.vertex_array(prog, [(vbo, "2f", "in_pos")])

        try:
            # Привязываем TBP и scene_textures
            for slot, (u_name, res_name) in enumerate((("u_TBP", "tbp"), ("u_textures", "scene_textures"))):
                tex = pctx.pool.resolve_texture(res_name)
                if tex is not None:
                    tex.use(location=slot)
                    uacc.set_value(u_name, slot)

            state.bind_uniforms_to_program(pctx, uacc)
            uacc.set_value("u_originVoxel", clipmap.origin_voxel)
            uacc.set_value("u_voxelSize", float(clipmap.voxel_size))
            uacc.set_value("u_gridRes", int(res))
            uacc.set_value("u_bandMax", float(clipmap.band_max))

            slice_rt.fbo.use()
            pctx.ctx.viewport = (0, 0, res, res)
            pctx.ctx.disable(moderngl.BLEND | moderngl.DEPTH_TEST)

            self._gl_bind_tex(_GL_TEXTURE_3D, tex3d.glo)

            for x0, y0, z0, x1, y1, z1 in dirty_boxes:
                x_ranges = _split_toroidal_range(x0, x1, res)
                y_ranges = _split_toroidal_range(y0, y1, res)
                for wz in range(z0, z1 + 1):
                    slot_z = wz % res
                    uacc.set_value("u_sliceWorldZ", int(wz))
                    for sx0, sx1 in x_ranges:
                        w = sx1 - sx0 + 1
                        for sy0, sy1 in y_ranges:
                            h = sy1 - sy0 + 1
                            pctx.ctx.scissor = (sx0, sy0, w, h)
                            vao.render(moderngl.TRIANGLE_STRIP)
                            self._gl_copy_tex_sub_3d(
                                _GL_TEXTURE_3D, 0,
                                sx0, sy0, slot_z,
                                sx0, sy0, w, h,
                            )

            pctx.ctx.scissor = None
        finally:
            vao.release()

    def _stage_bake_volumes(self, pctx: PipelineContext) -> None:
        if self._gl_copy_tex_sub_3d is None:
            self._gl_bind_tex, self._gl_copy_tex_sub_3d = _get_gl_copy_tex_sub_image_3d()

        params = pctx.blackboard.payload.get("params", {})
        cam_pos = tuple(float(v) for v in params.get("cam_pos", (0.0, 0.0, 0.0)))
        ops = params.get("operations") or []

        # 1. Выявляем изменившиеся примитивы по per-node сигнатуре
        time_val = float(params.get("time_val", 0.0))
        time_changed = (self._prev_bake_time is None) or (time_val != self._prev_bake_time)
        self._prev_bake_time = time_val

        cur_sigs = []
        cur_aabbs = []
        has_dynamic = False
        for op in ops:
            fig = getattr(op, "figure", None)
            base_sig = _SDFPersistentState._figure_signature(fig)
            if fig is not None:
                is_traj = getattr(fig, "trajectory_fn", None) is not None
                is_time_shader = int(getattr(fig, "type", -1)) in self._time_dep_fig_types
                if is_traj or is_time_shader:
                    has_dynamic = True
                dyn_pos, dyn_rot = self._eval_fig_pos_rot(fig, time_val)
                t_tag = time_val if is_time_shader else 0.0
                cur_sigs.append((base_sig, dyn_pos, dyn_rot, t_tag))
            else:
                cur_sigs.append(base_sig)
            cur_aabbs.append(self._estimate_node_aabb(op, time_val))
        self._has_dynamic_scene = has_dynamic
        topology_changed = len(cur_sigs) != len(self._prev_node_sigs)

        dirty_world_aabbs: list[tuple[tuple[float, float, float], tuple[float, float, float]]] = []
        if not topology_changed:
            pad = self._fine_clipmap.band_max + 0.35
            for i, (old_s, new_s) in enumerate(zip(self._prev_node_sigs, cur_sigs)):
                if old_s != new_s:
                    a0 = self._prev_node_aabbs[i]
                    a1 = cur_aabbs[i]
                    if a0 and a1:
                        mn = (min(a0[0][0], a1[0][0]) - pad, min(a0[0][1], a1[0][1]) - pad, min(a0[0][2], a1[0][2]) - pad)
                        mx = (max(a0[1][0], a1[1][0]) + pad, max(a0[1][1], a1[1][1]) + pad, max(a0[1][2], a1[1][2]) + pad)
                        dirty_world_aabbs.append((mn, mx))
                    elif a1 or a0:
                        a = a1 or a0
                        mn = (a[0][0] - pad, a[0][1] - pad, a[0][2] - pad)
                        mx = (a[1][0] + pad, a[1][1] + pad, a[1][2] + pad)
                        dirty_world_aabbs.append((mn, mx))

        self._prev_node_sigs = cur_sigs
        self._prev_node_aabbs = cur_aabbs

        # 2. Обновляем грубый 32^3 клипмап (при любом изменении примитива — полный rebake за ~0.1 мс)
        coarse_origin = self._coarse_clipmap.desired_origin(cam_pos)
        if topology_changed or dirty_world_aabbs:
            self._coarse_clipmap.origin_voxel = None
        _, coarse_boxes = self._coarse_clipmap.collect_camera_dirty_boxes(coarse_origin)
        if coarse_boxes:
            self._bake_dirty_boxes(pctx, self._coarse_clipmap, coarse_boxes)

        # 3. Обновляем детальный 128^3 narrow-band клипмап (только dirty-слабы камеры + dirty-боксы примитивов)
        fine_origin = self._fine_clipmap.desired_origin(cam_pos)
        if topology_changed:
            self._fine_clipmap.origin_voxel = None
        full_fine, fine_boxes = self._fine_clipmap.collect_camera_dirty_boxes(fine_origin)
        if not full_fine and dirty_world_aabbs:
            for mn, mx in dirty_world_aabbs:
                box = self._fine_clipmap.clamp_world_aabb_to_window(mn, mx)
                if box is not None:
                    fine_boxes.append(box)
        if fine_boxes:
            self._bake_dirty_boxes(pctx, self._fine_clipmap, fine_boxes)

        if self._gl_copy_tex_sub_3d is None:
            log_debug("BAKE: glCopyTexSubImage3D is NONE! Texture3D is empty!")
        elif coarse_boxes or fine_boxes:
            log_debug(f"BAKE: coarse={len(coarse_boxes)} fine={len(fine_boxes)} topo={topology_changed} dirty_nodes={len(dirty_world_aabbs)}")

    def prepare_frame_payload(self, payload: dict, is_export: bool = False) -> dict:
        if not self._use_thread:
            return payload
        new_payload = dict(payload)
        raw_textures = payload.get("textures")
        if raw_textures is not None:
            new_payload["textures"] = [
                _FrozenTextureInput(cache_key=img.cacheKey(), image=img.copy())
                for img in raw_textures
            ]
        params = dict(payload.get("params", {}))
        if "materials" in params and params["materials"] is not None:
            params["materials"] = [_FrozenMaterial.from_material(m) for m in params["materials"]]
        if "operations" in params and params["operations"] is not None:
            params["operations"] = [_FrozenOperation.from_operation(op) for op in params["operations"]]
        new_payload["params"] = params
        return new_payload

    def _prof_begin(self, pctx: PipelineContext) -> None:
        self._prof_frame_idx += 1
        self._prof_active = (self._prof_frame_idx % 10 == 5)
        if self._prof_active:
            pctx.ctx.finish()
            self._prof_acc.clear()
            self._prof_t0 = time.perf_counter()

    def _prof_mark(self, pctx: PipelineContext, label: str) -> None:
        if not self._prof_active:
            return
        pctx.ctx.finish()
        now = time.perf_counter()
        dt_ms = (now - self._prof_t0) * 1000.0
        self._prof_acc[label] = self._prof_acc.get(label, 0.0) + dt_ms
        self._prof_t0 = now

    def _prof_end(self, pctx: PipelineContext) -> None:
        if not self._prof_active:
            return
        total = sum(self._prof_acc.values())
        parts = " | ".join(f"{k}={v:.1f}ms" for k, v in self._prof_acc.items())
        log_debug(f"PROF frame={self._prof_frame_idx} total={total:.1f}ms || {parts}")
        self._prof_active = False

    def setup_pipelines(self, pctx: PipelineContext) -> dict[str, RenderPipeline]:
        state = _SDFPersistentState(self._dbg)
        pctx.custom_state["sdf"] = state

        base_samplers = {
            "u_TBP": "tbp",
            "u_textures": "scene_textures",
            "u_sdfVolCoarse": "sdf_vol_coarse",
            "u_sdfVolFine": "sdf_vol_fine",
        }

        prev_read_a = _make_gbuffer_samplers(base_samplers, "g_prev_a")
        prev_read_b = _make_gbuffer_samplers(base_samplers, "g_prev_b")
        exp_read_a = _make_gbuffer_samplers(base_samplers, "g_exp_a")
        exp_read_b = _make_gbuffer_samplers(base_samplers, "g_exp_b")

        bounce_count = lambda c: (
            0
            if bool(c.blackboard.payload.get("params", {}).get("fast_mode", False))
            else max(0, int(c.blackboard.payload.get("params", {}).get("max_reflect_count", 0)))
        )

        # 1. Превью (chunked=False для высокого FPS + инкрементальный bake клипмапа)
        preview_pipe = RenderPipeline(
            "preview",
            stages=[
                CPUStage("sdf_preview_prof_begin", self._prof_begin),
                CPUStage("sdf_preview_sync", self._stage_preview_sync),
                CPUStage("sdf_preview_prof_sync", lambda c: self._prof_mark(c, "sync")),
                CPUStage("sdf_preview_bake", self._stage_bake_volumes),
                CPUStage("sdf_preview_prof_bake", lambda c: self._prof_mark(c, "bake")),
                FragmentStage(
                    "sdf_preview_primary_ray",
                    fragment_shader=lambda c: self._state(c).primary_ray_frag_code,
                    vertex_shader=lambda c: self._state(c).vert_code,
                    target="preview_gbuf_a",
                    target_attachments=_PREV_GBUF_A,
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers=base_samplers,
                    uniform_binder=self._bind_preview_primary_uniforms,
                    chunked=False,
                ),
                CPUStage("sdf_preview_prof_pray", lambda c: self._prof_mark(c, "primary_ray")),
                FragmentStage(
                    "sdf_preview_save_nodeid",
                    fragment_shader=_PREVIEW_NODEID_COPY_FRAG,
                    target="prev_prim_nodeid",
                    target_dtype="f4",
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers={"u_srcRayDir_NodeId": "g_prev_a_ray_dir_node"},
                    uniform_binder=lambda _c, _uacc: None,
                    chunked=False,
                    # буфер id нужен обводке и пику (пик работает и без выделения)
                    condition=lambda c: self._outline_active(c)
                    or bool(c.blackboard.payload.get("pick_requests")),
                ),
                FragmentStage(
                    "sdf_preview_save_pickpos",
                    fragment_shader=_PREVIEW_PICKPOS_COPY_FRAG,
                    target="prev_prim_pickpos",
                    target_dtype="f4",
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers={"u_srcHitPosT": "g_prev_a_hit_pos_t"},
                    uniform_binder=lambda _c, _uacc: None,
                    chunked=False,
                    condition=lambda c: self._want_pick_position(c),
                ),
                FragmentStage(
                    "sdf_preview_save_primary_gbuf",
                    fragment_shader=_PREVIEW_SAVE_PRIMARY_GBUF_FRAG,
                    target="prev_prim_gbuf",
                    target_attachments=(
                        ("prev_prim_hitpos", 4, "f4"),
                        ("prev_prim_normal", 4, "f4"),
                        ("prev_prim_albedo", 4, "f4"),
                    ),
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers={
                        "u_srcHitPosT": "g_prev_a_hitpos",
                        "u_srcGeomNormal": "g_prev_a_geomnormal",
                        "u_srcAlbedo": "g_prev_a_albedo",
                    },
                    uniform_binder=lambda _c, _uacc: None,
                    condition=lambda c: not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False)),
                ),
                FragmentStage(
                    "sdf_preview_shade_surface",
                    fragment_shader=lambda c: self._state(c).shade_surface_frag_code,
                    vertex_shader=lambda c: self._state(c).vert_code,
                    target="preview_gbuf_b",
                    target_attachments=_PREV_GBUF_B,
                    target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                    samplers=prev_read_a,
                    uniform_binder=self._bind_all_uniforms,
                    chunked=False,
                ),
                CPUStage("sdf_preview_prof_pshade", lambda c: self._prof_mark(c, "primary_shade")),
                RepeatStage(
                    "sdf_preview_bounces",
                    iterations=bounce_count,
                    stages=[
                        FragmentStage(
                            "sdf_preview_secondary_ray",
                            fragment_shader=lambda c: self._state(c).secondary_ray_frag_code,
                            vertex_shader=lambda c: self._state(c).vert_code,
                            target="preview_gbuf_a",
                            target_attachments=_PREV_GBUF_A,
                            target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                            samplers=prev_read_b,
                            uniform_binder=self._bind_all_uniforms,
                            chunked=False,
                        ),
                        CPUStage("sdf_preview_prof_sray", lambda c: self._prof_mark(c, "secondary_ray")),
                        FragmentStage(
                            "sdf_preview_cheap_shade",
                            fragment_shader=lambda c: self._state(c).cheap_shade_frag_code,
                            vertex_shader=lambda c: self._state(c).vert_code,
                            target="preview_gbuf_b",
                            target_attachments=_PREV_GBUF_B,
                            target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                            samplers=prev_read_a,
                            uniform_binder=self._bind_all_uniforms,
                            chunked=False,
                        ),
                        CPUStage("sdf_preview_prof_cshade", lambda c: self._prof_mark(c, "cheap_shade")),
                    ],
                ),
                FragmentStage(
                    "sdf_preview_reproject_0",
                    fragment_shader=_PREVIEW_REPROJECT_FRAG,
                    target="prev_hist_col_0",
                    target_dtype="f4",
                    target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                    samplers={
                        "u_currColor": "g_prev_b_color",
                        "u_currHitPosT": "prev_prim_hitpos",
                        "u_currGeomNormal": "prev_prim_normal",
                        "u_prevColor": "prev_hist_col_1",
                        "u_prevHitPosT": "prev_hist_hitpos",
                        "u_prevGeomNormal": "prev_hist_normal",
                    },
                    uniform_binder=lambda c, uacc: (
                        uacc.set_value("u_resolution", (float(c.render_w), float(c.render_h))),
                        uacc.set_value("u_prevCamPos", self._prev_cam_pos),
                        uacc.set_value("u_prevCamRot", self._prev_cam_rot),
                        uacc.set_value("u_prevFovYDeg", self._prev_fov),
                        uacc.set_value("u_historyValid", 1 if self._hist_valid else 0),
                        uacc.set_value("u_maxHistLen", 4.0 if self._has_dynamic_scene else 48.0),
                    ),
                    condition=lambda c: (not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False))) and (self._hist_idx == 0),
                ),
                FragmentStage(
                    "sdf_preview_reproject_1",
                    fragment_shader=_PREVIEW_REPROJECT_FRAG,
                    target="prev_hist_col_1",
                    target_dtype="f4",
                    target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                    samplers={
                        "u_currColor": "g_prev_b_color",
                        "u_currHitPosT": "prev_prim_hitpos",
                        "u_currGeomNormal": "prev_prim_normal",
                        "u_prevColor": "prev_hist_col_0",
                        "u_prevHitPosT": "prev_hist_hitpos",
                        "u_prevGeomNormal": "prev_hist_normal",
                    },
                    uniform_binder=lambda c, uacc: (
                        uacc.set_value("u_resolution", (float(c.render_w), float(c.render_h))),
                        uacc.set_value("u_prevCamPos", self._prev_cam_pos),
                        uacc.set_value("u_prevCamRot", self._prev_cam_rot),
                        uacc.set_value("u_prevFovYDeg", self._prev_fov),
                        uacc.set_value("u_historyValid", 1 if self._hist_valid else 0),
                        uacc.set_value("u_maxHistLen", 4.0 if self._has_dynamic_scene else 48.0),
                    ),
                    condition=lambda c: (not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False))) and (self._hist_idx == 1),
                ),
                FragmentStage(
                    "sdf_preview_atrous_0_from_0",
                    fragment_shader=_PREVIEW_ATROUS_FRAG,
                    target="prev_denoise_a",
                    target_dtype="f4",
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers={
                        "u_inputColor": "prev_hist_col_0",
                        "u_hitPosT": "prev_prim_hitpos",
                        "u_geomNormal": "prev_prim_normal",
                        "u_albedo": "prev_prim_albedo",
                    },
                    uniform_binder=lambda c, uacc: (
                        uacc.set_value("u_stepSize", 1),
                        uacc.set_value("u_isFirstPass", 1),
                        uacc.set_value("u_isLastPass", 0),
                    ),
                    condition=lambda c: (not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False))) and (self._hist_idx == 0),
                ),
                FragmentStage(
                    "sdf_preview_atrous_0_from_1",
                    fragment_shader=_PREVIEW_ATROUS_FRAG,
                    target="prev_denoise_a",
                    target_dtype="f4",
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers={
                        "u_inputColor": "prev_hist_col_1",
                        "u_hitPosT": "prev_prim_hitpos",
                        "u_geomNormal": "prev_prim_normal",
                        "u_albedo": "prev_prim_albedo",
                    },
                    uniform_binder=lambda c, uacc: (
                        uacc.set_value("u_stepSize", 1),
                        uacc.set_value("u_isFirstPass", 1),
                        uacc.set_value("u_isLastPass", 0),
                    ),
                    condition=lambda c: (not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False))) and (self._hist_idx == 1),
                ),
                FragmentStage(
                    "sdf_preview_atrous_1",
                    fragment_shader=_PREVIEW_ATROUS_FRAG,
                    target="prev_denoise_b",
                    target_dtype="f4",
                    target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                    samplers={
                        "u_inputColor": "prev_denoise_a",
                        "u_hitPosT": "prev_prim_hitpos",
                        "u_geomNormal": "prev_prim_normal",
                        "u_albedo": "prev_prim_albedo",
                    },
                    uniform_binder=lambda c, uacc: (
                        uacc.set_value("u_stepSize", 2),
                        uacc.set_value("u_isFirstPass", 0),
                        uacc.set_value("u_isLastPass", 1),
                    ),
                    condition=lambda c: not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False)),
                ),
                FragmentStage(
                    "sdf_preview_copy_hist_gbuf",
                    fragment_shader=_PREVIEW_COPY_GBUF_FRAG,
                    target="prev_hist_gbuf",
                    target_attachments=(("prev_hist_hitpos", 4, "f4"), ("prev_hist_normal", 4, "f4")),
                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                    samplers={
                        "u_srcHitPosT": "prev_prim_hitpos",
                        "u_srcGeomNormal": "prev_prim_normal",
                    },
                    uniform_binder=lambda _c, _uacc: None,
                    condition=lambda c: not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False)),
                ),
                CPUStage("sdf_preview_hist_commit", self._stage_preview_hist_commit),
                FragmentStage(
                    "sdf_preview_postprocess",
                    fragment_shader=lambda c: self._state(c).postprocess_frag_code,
                    vertex_shader=lambda c: self._state(c).vert_code,
                    target="preview_rt",
                    target_dtype="f1",
                    samplers={"u_inputColor": "prev_denoise_b"},
                    uniform_binder=lambda c, uacc: uacc.set_value(
                        "u_outputLinear",
                        bool(c.blackboard.payload.get("params", {}).get("output_linear", False)),
                    ),
                    condition=lambda c: not bool(c.blackboard.payload.get("params", {}).get("fast_mode", False)),
                ),
                FragmentStage(
                    "sdf_preview_postprocess_fast",
                    fragment_shader=lambda c: self._state(c).postprocess_frag_code,
                    vertex_shader=lambda c: self._state(c).vert_code,
                    target="preview_rt",
                    target_dtype="f1",
                    samplers={"u_inputColor": "g_prev_b_color"},
                    uniform_binder=lambda c, uacc: uacc.set_value(
                        "u_outputLinear",
                        bool(c.blackboard.payload.get("params", {}).get("output_linear", False)),
                    ),
                    condition=lambda c: bool(c.blackboard.payload.get("params", {}).get("fast_mode", False)),
                ),
                # Внешняя кромка выделенного: цвет накладывается смешиванием,
                # инверсия — blend'ом по формуле src * (1 - dst); остальные
                # пиксели шейдер отбрасывает (discard).
                FragmentStage(
                    "sdf_preview_outline",
                    fragment_shader=_PREVIEW_OUTLINE_FRAG,
                    target="preview_rt",
                    target_dtype="f1",
                    samplers={"u_nodeId": "prev_prim_nodeid"},
                    uniform_binder=self._bind_outline_uniforms,
                    chunked=False,
                    clear_color=None,
                    enable_flags=moderngl.BLEND,
                    blend_func=(moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA, moderngl.ONE, moderngl.ONE),
                    condition=lambda c: self._outline_active(c) and not self._outline_invert(c),
                ),
                FragmentStage(
                    "sdf_preview_outline_invert",
                    fragment_shader=_PREVIEW_OUTLINE_FRAG,
                    target="preview_rt",
                    target_dtype="f1",
                    samplers={"u_nodeId": "prev_prim_nodeid"},
                    uniform_binder=self._bind_outline_uniforms,
                    chunked=False,
                    clear_color=None,
                    enable_flags=moderngl.BLEND,
                    blend_func=(moderngl.ONE_MINUS_DST_COLOR, moderngl.ZERO, moderngl.ZERO, moderngl.ONE),
                    condition=lambda c: self._outline_active(c) and self._outline_invert(c),
                ),
                FragmentStage(
                    "sdf_preview_pivot_marker",
                    fragment_shader=_PREVIEW_PIVOT_MARKER_FRAG,
                    target="preview_rt",
                    target_dtype="f1",
                    uniform_binder=self._bind_pivot_uniforms,
                    chunked=False,
                    clear_color=None,
                    enable_flags=moderngl.BLEND,
                    blend_func=(moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA, moderngl.ONE, moderngl.ONE),
                    condition=lambda c: self._pivot_marker_active(c),
                ),
                CPUStage("sdf_preview_prof_post", lambda c: self._prof_mark(c, "post")),
                CPUStage("sdf_preview_readback", self._stage_preview_readback),
                CPUStage("sdf_preview_prof_rb", lambda c: self._prof_mark(c, "readback")),
                CPUStage("sdf_preview_prof_end", self._prof_end),
                CPUStage("sdf_preview_pick", self._stage_preview_pick),
            ],
        )

        # 2. Экспорт
        is_multi_sample = lambda c: max(1, int(c.blackboard.payload.get("accum_frames", 1))) > 1
        is_single_sample = lambda c: not is_multi_sample(c)

        export_pipe = RenderPipeline(
            "export",
            stages=[
                CPUStage("sdf_export_init", self._stage_export_init),
                RepeatStage(
                    "sdf_export_samples",
                    iterations=lambda c: max(1, int(c.blackboard.payload.get("accum_frames", 1))),
                    stages=[
                        CPUStage("sdf_export_sample_setup", self._stage_export_sample_setup),
                        CPUStage("sdf_export_bake", self._stage_bake_volumes),
                        FragmentStage(
                            "sdf_export_primary_ray",
                            fragment_shader=lambda c: self._state(c).primary_ray_frag_code,
                            vertex_shader=lambda c: self._state(c).vert_code,
                            target="export_gbuf_a",
                            target_attachments=_EXP_GBUF_A,
                            target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                            samplers=base_samplers,
                            uniform_binder=self._bind_all_uniforms,
                            chunked=True,
                        ),
                        FragmentStage(
                            "sdf_export_shade_surface",
                            fragment_shader=lambda c: self._state(c).shade_surface_frag_code,
                            vertex_shader=lambda c: self._state(c).vert_code,
                            target="export_gbuf_b",
                            target_attachments=_EXP_GBUF_B,
                            target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                            samplers=exp_read_a,
                            uniform_binder=self._bind_all_uniforms,
                            chunked=True,
                        ),
                        RepeatStage(
                            "sdf_export_bounces",
                            iterations=bounce_count,
                            stages=[
                                FragmentStage(
                                    "sdf_export_secondary_ray",
                                    fragment_shader=lambda c: self._state(c).secondary_ray_frag_code,
                                    vertex_shader=lambda c: self._state(c).vert_code,
                                    target="export_gbuf_a",
                                    target_attachments=_EXP_GBUF_A,
                                    target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                                    samplers=exp_read_b,
                                    uniform_binder=self._bind_all_uniforms,
                                    chunked=True,
                                ),
                                FragmentStage(
                                    "sdf_export_cheap_shade",
                                    fragment_shader=lambda c: self._state(c).cheap_shade_frag_code,
                                    vertex_shader=lambda c: self._state(c).vert_code,
                                    target="export_gbuf_b",
                                    target_attachments=_EXP_GBUF_B,
                                    target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                                    samplers=exp_read_a,
                                    uniform_binder=self._bind_all_uniforms,
                                    chunked=True,
                                ),
                            ],
                        ),
                        FragmentStage(
                            "sdf_export_sample_accum",
                            fragment_shader=_EXPORT_SANITIZE_ACCUM_FRAG,
                            target="export_accum_rt",
                            target_dtype="f4",
                            target_filter=(moderngl.NEAREST, moderngl.NEAREST),
                            samplers={"u_sampleTex": "g_exp_b_color"},
                            uniform_binder=lambda _c, _uacc: None,
                            clear_color=None,
                            enable_flags=moderngl.BLEND,
                            blend_func=(moderngl.ONE, moderngl.ONE),
                            condition=is_multi_sample,
                        ),
                    ],
                ),
                FragmentStage(
                    "sdf_export_average",
                    fragment_shader=_EXPORT_AVERAGE_FRAG,
                    target="export_avg_rt",
                    target_dtype="f4",
                    target_filter=(moderngl.LINEAR, moderngl.LINEAR),
                    samplers={"u_accumTex": "export_accum_rt"},
                    uniform_binder=lambda c, uacc: uacc.set_value(
                        "u_invSampleCount",
                        1.0 / float(max(1, int(c.blackboard.data.get("accum_total", 1)))),
                    ),
                    condition=is_multi_sample,
                ),
                FragmentStage(
                    "sdf_export_postprocess_multi",
                    fragment_shader=lambda c: self._state(c).postprocess_frag_code,
                    vertex_shader=lambda c: self._state(c).vert_code,
                    target="export_ldr_rt",
                    target_dtype="f1",
                    samplers={"u_inputColor": "export_avg_rt"},
                    uniform_binder=lambda _c, uacc: uacc.set_value("u_outputLinear", False),
                    condition=is_multi_sample,
                ),
                FragmentStage(
                    "sdf_export_postprocess_single",
                    fragment_shader=lambda c: self._state(c).postprocess_frag_code,
                    vertex_shader=lambda c: self._state(c).vert_code,
                    target="export_ldr_rt",
                    target_dtype="f1",
                    samplers={"u_inputColor": "g_exp_b_color"},
                    uniform_binder=lambda _c, uacc: uacc.set_value("u_outputLinear", False),
                    condition=is_single_sample,
                ),
                CPUStage("sdf_export_finalize", self._stage_export_finalize),
            ],
        )

        return {"preview": preview_pipe, "export": export_pipe}

    def _stage_preview_sync(self, pctx: PipelineContext) -> None:
        state = self._state(pctx)
        payload = pctx.blackboard.payload
        if payload.get("textures") is not None:
            state.update_texture_array(pctx, payload["textures"])
        else:
            state.ensure_default_texture_array(pctx)

        base_params = dict(payload["params"])
        self._prepare_selection_and_outline(pctx, base_params)
        self._prepare_pivot_marker(pctx, base_params)
        fast_mode = bool(base_params.get("fast_mode", False))
        if fast_mode:
            self._hist_valid = False
            self._hist_frame_idx = 0
            state.sync_scene_and_prepare_uniforms(pctx, base_params)
            return

        ops = base_params.get("operations") or []
        mats = base_params.get("materials") or []
        scene_sig = (
            pctx.render_w,
            pctx.render_h,
            _SDFPersistentState._build_scene_signature(mats, ops),
        )
        if scene_sig != self._prev_scene_sig:
            self._prev_scene_sig = scene_sig
            self._hist_valid = False
            self._hist_frame_idx = 0

        # Ensure ping-pong history targets exist before first read
        for name in ("prev_hist_col_0", "prev_hist_col_1"):
            pctx.pool.ensure_target(
                name,
                size=(pctx.render_w, pctx.render_h),
                components=4,
                dtype="f4",
                filter_mode=(moderngl.LINEAR, moderngl.LINEAR),
            )
        for name in ("prev_hist_hitpos", "prev_hist_normal"):
            pctx.pool.ensure_target(
                name,
                size=(pctx.render_w, pctx.render_h),
                components=4,
                dtype="f4",
                filter_mode=(moderngl.NEAREST, moderngl.NEAREST),
            )

        idx = self._hist_frame_idx
        self._hist_frame_idx = idx + 1
        base_phase = float(base_params.get("ngon_phase", 0.0))
        base_params["sample_seed"] = idx
        base_params["ngon_phase"] = base_phase + GOLDEN_ANGLE * idx
        state.sync_scene_and_prepare_uniforms(pctx, base_params)

    def _stage_preview_readback(self, pctx: PipelineContext) -> None:
        pctx.blackboard.output_image = pctx.pool.read_target_to_qimage(
            "preview_rt",
            flush_gpu=pctx.in_worker_thread,
            highlight_nan_inf=pctx.debug.highlight_nan_inf,
        )

    def _stage_preview_pick(self, pctx: PipelineContext) -> None:
        """Ответы на запросы пика: id узла в пикселе рендера под курсором.

        Этап идёт последним в превью-пайплайне: чтение FBO может сменить
        привязку кадрового буфера, за ним уже ничего не рисуется.
        """
        requests = pctx.blackboard.payload.get("pick_requests") or ()
        if not requests:
            return

        target = pctx.pool.targets.get("prev_prim_nodeid")
        pos_target = pctx.pool.targets.get("prev_prim_pickpos")
        # Позиция хита соответствует времени кадра, а не моменту клика
        frame_time = float(pctx.blackboard.payload.get("params", {}).get("time_val", 0.0))
        for request in requests:
            request_id, nx, ny = request[:3]
            want_position = len(request) > 3 and bool(request[3])
            node = -1
            position = None
            px = py = 0
            if target is not None:
                try:
                    px = min(max(int(float(nx) * pctx.render_w), 0), pctx.render_w - 1)
                    py = min(max(int((1.0 - float(ny)) * pctx.render_h), 0), pctx.render_h - 1)
                    raw = target.fbo.read(viewport=(px, py, 1, 1), components=1, dtype="f4")
                    node = int(struct.unpack("<f", raw)[0])
                except Exception as exc:
                    self._dbg("renderer_mgl._stage_preview_pick.read_failed.error.log_debug", error=exc)
                    node = -1
            if want_position and node >= 0 and pos_target is not None:
                try:
                    raw = pos_target.fbo.read(viewport=(px, py, 1, 1), components=4, dtype="f4")
                    position = struct.unpack("<4f", raw)[:3]
                except Exception as exc:
                    self._dbg("renderer_mgl._stage_preview_pick.read_failed.error.log_debug", error=exc)
                    position = None
            self.pick_result.emit(int(request_id), node, position, frame_time)

    def _stage_export_init(self, pctx: PipelineContext) -> None:
        state = self._state(pctx)
        state.ensure_default_texture_array(pctx)
        payload = pctx.blackboard.payload
        accum_total = max(1, int(payload.get("accum_frames", 1)))
        base_params = dict(payload["params"])
        pctx.blackboard.data["accum_total"] = accum_total
        pctx.blackboard.data["export_base_params"] = base_params
        pctx.blackboard.data["accum_base_phase"] = float(base_params.get("ngon_phase", 0.0))
        if accum_total > 1:
            accum_rt = pctx.pool.ensure_target(
                "export_accum_rt",
                size=(pctx.render_w, pctx.render_h),
                components=4,
                dtype="f4",
                filter_mode=(moderngl.NEAREST, moderngl.NEAREST),
            )
            accum_rt.fbo.use()
            pctx.ctx.scissor = None
            pctx.ctx.clear(0.0, 0.0, 0.0, 0.0)

    def _stage_export_sample_setup(self, pctx: PipelineContext) -> None:
        state = self._state(pctx)
        idx = int(pctx.blackboard.loop_indices.get("sdf_export_samples", 0))
        accum_total = int(pctx.blackboard.data["accum_total"])
        sample_params = dict(pctx.blackboard.data["export_base_params"])
        if accum_total > 1:
            base_phase = float(pctx.blackboard.data["accum_base_phase"])
            sample_params["output_linear"] = True
            sample_params["sample_count"] = accum_total
            sample_params["sample_seed"] = idx
            sample_params["sample_id"] = idx
            sample_params["ngon_phase"] = base_phase + GOLDEN_ANGLE * idx
        state.sync_scene_and_prepare_uniforms(pctx, sample_params)

    def _stage_export_finalize(self, pctx: PipelineContext) -> None:
        pctx.blackboard.output_image = pctx.pool.read_target_to_qimage(
            "export_ldr_rt",
            flush_gpu=True,
            highlight_nan_inf=pctx.debug.highlight_nan_inf,
        )

    def _on_context_created(self, pctx: PipelineContext) -> None:
        self._dbg("renderer_mgl._ensure_context.created.log_debug", version_code=pctx.ctx.version_code)

    def handle_initialize(self, pctx: PipelineContext, payload: dict) -> None:
        self._dbg("renderer_mgl.initialize_gl.begin.log_debug")
        self.set_test_shader_mode(False)
        state = self._state(pctx)

        # Кастомные SDF-типы приходят в payload: без них шейдеры собираются только из дефолтов.
        sdf_dict = payload.get("sdf_dict")
        pure_sdfs = (
            SDFShaderManager._unpack_sdf_dict(sdf_dict, {})[0]
            if sdf_dict is not None
            else SDFShaderManager.get_default_sdfs()
        )
        self._time_dep_fig_types = {
            idx for idx, code in enumerate(pure_sdfs.values()) if "u_time" in code
        }

        (
            vert_code,
            primary_code,
            shade_code,
            secondary_code,
            cheap_code,
            post_code,
            bake_code,
        ) = self._load_and_build_modular_shaders(payload)

        state.vert_code = vert_code
        state.primary_ray_frag_code = primary_code
        state.shade_surface_frag_code = shade_code
        state.secondary_ray_frag_code = secondary_code
        state.cheap_shade_frag_code = cheap_code
        state.postprocess_frag_code = post_code
        state.bake_volume_frag_code = bake_code
        state.frag_code = shade_code
        state.reset_scene_tracking()
        self._store_last_image(None)

        frag_sources = (
            ("primary", primary_code),
            ("shade", shade_code),
            ("secondary", secondary_code),
            ("cheap", cheap_code),
            ("post", post_code),
            ("bake", bake_code),
        )
        total = len(frag_sources)
        vert_hash = hashlib.md5(state.vert_code.encode("utf-8")).hexdigest()[:8]
        self.init_progress.emit(0, total)
        for index, (frag_name, frag_src) in enumerate(frag_sources, start=1):
            started_at = time.perf_counter()
            _, uacc, hit = pctx.pool.get_program(
                vert_src=state.vert_code,
                frag_src=frag_src,
                dump_on_error=pctx.debug.dump_failed_shaders,
            )
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            log_debug(
                f"SDForge.init: программа {index}/{total} ({frag_name}) собрана за {elapsed_ms:.0f} мс, "
                f"членов={len(uacc.names)}, cache_hit={hit}, "
                f"frag_hash={hashlib.md5(frag_src.encode('utf-8')).hexdigest()[:8]}, vert_hash={vert_hash}"
            )
            self._dbg("renderer_mgl.initialize_gl.program_compiled.log_debug", members=len(uacc.names))
            self.init_progress.emit(index, total)

        pctx.pool.ensure_quad_vbo()
        state.ensure_default_texture_array(pctx)
        self._coarse_clipmap.ensure_texture(pctx)
        self._fine_clipmap.ensure_texture(pctx)
        self.handle_resize(pctx, payload)
        pctx.pool.ensure_target("preview_rt", size=(pctx.render_w, pctx.render_h), components=4, dtype="f1")
        self._dbg("renderer_mgl.initialize_gl.done.log_debug")

    def handle_resize(self, pctx: PipelineContext, payload: dict) -> None:
        super().handle_resize(pctx, payload)
        pctx.pool.ensure_target("preview_rt", size=(pctx.render_w, pctx.render_h), components=4, dtype="f1")
        self._hist_valid = False
        self._hist_frame_idx = 0
        self._store_last_image(None)

    def before_export_start(self, pctx: PipelineContext, payload: dict) -> None:
        self.set_test_shader_mode(False)
        state = self._state(pctx)
        state.saved_preview_metrics = (pctx.widget_w, pctx.widget_h, pctx.preview_scale, pctx.chunk_size)
        pctx.set_viewport_metrics(
            w=payload["w"], h=payload["h"], preview_scale=1.0, chunk_size=int(payload["chunk_size"])
        )

    def after_export_finish(self, pctx: PipelineContext) -> None:
        for rt_name in ("export_gbuf_a", "export_gbuf_b", "export_accum_rt", "export_avg_rt", "export_ldr_rt"):
            pctx.pool.release_resource(rt_name)
        state = self._state(pctx)
        if state.saved_preview_metrics is not None:
            w, h, scale, cs = state.saved_preview_metrics
            pctx.set_viewport_metrics(w=w, h=h, preview_scale=scale, chunk_size=cs)
            state.saved_preview_metrics = None

    def on_release_custom_state(self, pctx: PipelineContext) -> None:
        self._coarse_clipmap.release(pctx)
        self._fine_clipmap.release(pctx)
        pctx.pool.release_resource("sdf_bake_slice_rt")
        state = pctx.custom_state.get("sdf")
        if state is not None:
            state.clear_all()
        super().on_release_custom_state(pctx)

    def _on_initialize_error(self, exc: Exception) -> None:
        super()._on_initialize_error(exc)
        self._dbg("renderer_mgl.initialize.failed.error.log_debug", error=exc)

    def _on_export_error(self, exc: Exception) -> None:
        super()._on_export_error(exc)
        self._dbg("renderer_mgl.start_export.failed.error.log_debug", error=exc)

    def _on_release_done(self) -> None:
        self._dbg("renderer_mgl.release_all.done.log_debug")


# Прямые алиасы для прозрачной подмены
SDFPipelineRenderer = BakedSDFPipelineRenderer
GPURenderer = BakedSDFPipelineRenderer
