# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2025 Ahmet Koca

from array import array
from collections import defaultdict
from dataclasses import dataclass
from math import exp, floor, hypot, isfinite
from time import monotonic

import bpy
from bpy.app import timers
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector


HOLD_TIME = 0.24
UPDATE_INTERVAL = 1 / 60
ENTRY_TIME = 0.08
FOLLOW_TIME = 0.035
MIN_SCALE = 0.25
MAX_SCALE = 1.60
MAX_SPREAD = 56.0
OVERLAP_DISTANCE = 4.0
STRENGTH_LIMIT = 10.0
NEUTRAL_STRENGTH = -4.0
DEFAULT_GAIN = 1.25
MAX_GAIN = 2.0
_SHAPE_PROPERTIES = ("custom_shape_scale_xyz", "custom_shape_translation")
_POINTER_MOVES = {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}
_MOUSE_CLICKS = {"LEFTMOUSE", "MIDDLEMOUSE", "RIGHTMOUSE"}
_NOT_HOLDABLE = _MOUSE_CLICKS | {"WHEELUPMOUSE", "WHEELDOWNMOUSE", "WHEELINMOUSE", "WHEELOUTMOUSE"}
_MODIFIER_KEYS = {"LEFT_SHIFT", "RIGHT_SHIFT", "LEFT_CTRL", "RIGHT_CTRL", "LEFT_ALT", "RIGHT_ALT", "OSKEY", "HYPER"}
_GESTURE_EVENTS = {"TRACKPADPAN", "TRACKPADZOOM", "MOUSESMARTZOOM", "NDOF_MOTION"}
_CURSOR_MODAL_OPTIONS = {"BLOCKING", "GRAB_CURSOR", "GRAB_CURSOR_X", "GRAB_CURSOR_Y", "MACRO"}
_GROUP_SELECT_OPERATORS = {"VIEW3D_OT_select_box", "VIEW3D_OT_select_circle", "VIEW3D_OT_select_lasso"}
_active_shortcuts = set()


@dataclass(frozen=True, slots=True)
class ZoomSettings:
    radius: int
    strength: float


DEFAULT_ZOOM = ZoomSettings(radius=205, strength=0.0)


@dataclass(frozen=True, slots=True)
class _PinnedLayout:
    armature_id: int | str
    settings: ZoomSettings
    effects: dict[str, tuple[float, float, float]]


def zoom_gain(strength):
    if strength < NEUTRAL_STRENGTH:
        return MAX_GAIN * (strength - NEUTRAL_STRENGTH) / (STRENGTH_LIMIT + NEUTRAL_STRENGTH)
    if strength < 0.0:
        return DEFAULT_GAIN * (1.0 - strength / NEUTRAL_STRENGTH)
    return DEFAULT_GAIN + (MAX_GAIN - DEFAULT_GAIN) * strength / STRENGTH_LIMIT


def strength_for_gain(gain):
    if gain < 0.0:
        return NEUTRAL_STRENGTH + gain * (STRENGTH_LIMIT + NEUTRAL_STRENGTH) / MAX_GAIN
    if gain < DEFAULT_GAIN:
        return NEUTRAL_STRENGTH * (1.0 - gain / DEFAULT_GAIN)
    return STRENGTH_LIMIT * (gain - DEFAULT_GAIN) / (MAX_GAIN - DEFAULT_GAIN)


def _focus_amount(x, y, radius, spread, overlap_x, far_scale, near_scale):
    distance = hypot(x, y)
    if distance >= radius:
        return far_scale, 0.0, 0.0

    blend = 1.0 - distance / radius
    blend = blend * blend * (3.0 - 2.0 * blend)
    radial = spread * blend / max(distance, radius * 0.32)
    dx = x * radial + overlap_x * blend
    dy = y * radial
    length = hypot(dx, dy)
    if length > spread:
        dx *= spread / length
        dy *= spread / length
    scale_blend = blend * (0.70 + 0.30 * blend)
    return far_scale + (near_scale - far_scale) * scale_blend, dx, dy


def _bounds_center(shape):
    bounds = shape.bound_box
    if all(tuple(point) == (-1.0, -1.0, -1.0) for point in bounds):
        return Vector((0.0, 0.0, 0.0))
    return Vector(tuple(sum(point[axis] for point in bounds) / len(bounds) for axis in range(3)))


@dataclass(slots=True)
class _ProjectedShape:
    index: int
    x: float
    y: float
    clip: Vector
    center: Vector
    center_offset: Vector
    inverse_axes: Matrix
    overlap_x: float = 0.0


def _spread_overlapping_shapes(projected, distance, spread):
    buckets = defaultdict(list)
    groups = []
    distance_squared = distance * distance
    for shape in projected:
        col, row = floor(shape.x / distance), floor(shape.y / distance)
        nearest = None
        nearest_distance = distance_squared
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for group in buckets.get((col + dx, row + dy), ()):
                    anchor = group[0][0]
                    gap = (shape.x - anchor.x) ** 2 + (shape.y - anchor.y) ** 2
                    if gap <= nearest_distance:
                        nearest, nearest_distance = group, gap
        if nearest is None:
            nearest = []
            buckets[col, row].append(nearest)
            groups.append(nearest)
            nearest_distance = 0.0
        weight = (1.0 - nearest_distance / distance_squared) ** 2
        nearest.append((shape, weight))

    # Fade the fan to zero at the edge of an overlap so a small orbit cannot move a control abruptly.
    for group in groups:
        if len(group) > 1:
            total = sum(weight for _, weight in group)
            step = spread / max(1.0, total - 1.0)
            position = -total * 0.5
            for shape, weight in group:
                shape.overlap_x = (position + weight * 0.5) * step * weight
                position += weight


class _ShapePreview:
    def __init__(self, depsgraph, armature, selectable, ui_scale, settings):
        self.armature = armature
        self.armature_id = getattr(armature, "session_uid", armature.name_full)
        self.depsgraph = depsgraph
        self.selectable = selectable
        self.overlap_distance = OVERLAP_DISTANCE * ui_scale
        self.pose_pointer = None
        self.names = ()
        self.original = None
        self.applied = None
        self.projected = ()
        self.shape_sources = set()
        self.far_values = None
        self.unproject = None
        self.effects = {}
        self.settling = False
        self.configure(settings, ui_scale)

    def configure(self, settings, ui_scale):
        self.settings = settings
        gain = zoom_gain(settings.strength)
        magnitude = abs(gain)
        self.radius = settings.radius * ui_scale
        self.spread = MAX_SPREAD * ui_scale * magnitude
        self.overlap_spread = min(self.spread * 0.45, 24.0 * ui_scale)
        scales = MIN_SCALE ** magnitude, MAX_SCALE ** magnitude
        self.far_scale, self.near_scale = scales[::-1] if gain < 0.0 else scales
        self.effect_strength = 0.0

    def _evaluated_armature(self):
        obj = self.armature.evaluated_get(self.depsgraph)
        if not obj.is_evaluated or obj == self.armature or obj.pose is None:
            raise RuntimeError("An evaluated pose is unavailable in this viewport.")
        return obj

    @staticmethod
    def _read(bones):
        size = 3 * len(bones)
        values = tuple(array("f", [0.0]) * size for _ in _SHAPE_PROPERTIES)
        for prop, buffer in zip(_SHAPE_PROPERTIES, values):
            bones.foreach_get(prop, buffer)
        return values

    def _baseline(self, names, current):
        if self.applied is None:
            return current
        if names == self.names:
            if current == tuple(self.applied):
                return self.original
            if current == self.original:
                return current

        # A view-layer evaluation may have replaced some or all of the previous preview.
        indices = {name: index * 3 for index, name in enumerate(self.names)}
        baseline = tuple(values[:] for values in current)
        for values, restored, previous, original in zip(current, baseline, self.applied, self.original):
            for index, name in enumerate(names):
                old_index = indices.get(name)
                if old_index is not None:
                    offset = index * 3
                    if values[offset:offset + 3] == previous[old_index:old_index + 3]:
                        restored[offset:offset + 3] = original[old_index:old_index + 3]
        return baseline

    def _project_shapes(self, obj, bones, baseline, view, width, height):
        visible = {bone.name for bone in self.armature.pose.bones
                   if bone.custom_shape is not None and self.selectable(self.armature, bone)}
        scales, translations = baseline
        centers = {}
        sources = set()
        projected = []
        for index, bone in enumerate(bones):
            shape = bone.custom_shape
            if shape is None or bone.name not in visible:
                continue
            if any(bone.is_property_readonly(prop) for prop in _SHAPE_PROPERTIES):
                continue
            shape_id = shape.as_pointer()
            if shape_id not in centers:
                centers[shape_id] = _bounds_center(shape)
                source = shape.original or shape
                sources.add(source.as_pointer())
                if source.data is not None:
                    sources.add(source.data.as_pointer())
            center = centers[shape_id]
            offset = index * 3
            length = bone.bone.length if bone.use_custom_shape_bone_size else 1.0
            center_offset = bone.custom_shape_rotation_euler.to_matrix() @ Vector(
                tuple(center[axis] * scales[offset + axis] * length for axis in range(3))
            )
            transform = obj.matrix_world @ (bone.custom_shape_transform or bone).matrix
            world_center = transform @ (Vector(translations[offset:offset + 3]) + center_offset)
            clip = view @ Vector((world_center.x, world_center.y, world_center.z, 1.0))
            if clip.w <= 0.000001 or not all(isfinite(value) for value in clip):
                continue
            x = (1.0 + clip.x / clip.w) * width * 0.5
            y = (1.0 + clip.y / clip.w) * height * 0.5
            projection = _ProjectedShape(
                offset, x, y, clip, world_center, center_offset, transform.to_3x3().inverted_safe()
            )
            projected.append(projection)
        self.shape_sources = sources
        if self.overlap_spread:
            _spread_overlapping_shapes(projected, self.overlap_distance, self.overlap_spread)
        return projected

    def projection_changed(self):
        rig = self.armature.as_pointer()
        data = self.armature.data.as_pointer()
        for update in self.depsgraph.updates:
            datablock = update.id
            pointer = (datablock.original or datablock).as_pointer()
            if pointer in self.shape_sources:
                return True
            if pointer in (rig, data) and (update.is_updated_transform or update.is_updated_geometry):
                return True
        return False

    def _far_display(self, baseline):
        scales, translations = (values[:] for values in baseline)
        for shape in self.projected:
            for axis in range(3):
                offset = shape.index + axis
                scales[offset] *= self.far_scale
                translations[offset] += shape.center_offset[axis] * (1.0 - self.far_scale)
        return scales, translations

    def _far_effect(self, strength):
        factor = self.far_scale if strength == 1.0 else 1.0 + (self.far_scale - 1.0) * strength
        return factor, 0.0, 0.0

    def pinned_layout(self):
        far = self._far_effect(self.effect_strength)
        effects = {self.names[shape.index // 3]: far for shape in self.projected}
        effects.update((self.names[index // 3], effect) for index, effect in self.effects.items())
        return _PinnedLayout(self.armature_id, self.settings, effects)

    def update(self, mouse, strength, view, width, height, reproject, retention, *,
               keep_effects=False, saved_effects=None):
        obj = self._evaluated_armature()
        pose = obj.pose
        bones = pose.bones
        pose_pointer = pose.as_pointer()
        pose_changed = pose_pointer != self.pose_pointer
        current = self._read(bones)
        names = self.names
        if reproject or pose_changed or len(bones) != len(names):
            names = tuple(bone.name for bone in bones)
        baseline = current if pose_changed else self._baseline(names, current)
        if reproject or pose_changed or names != self.names or baseline != self.original:
            self.projected = self._project_shapes(obj, bones, baseline, view, width, height)
            self.far_values = self._far_display(baseline)
            self.unproject = view.inverted_safe()
        if not self.projected:
            return False, False

        steady = strength == 1.0
        far = self._far_effect(strength)
        same_layout = self.applied is not None and self.effect_strength == strength and names == self.names
        previous = self.effects if same_layout else {}
        smooth = retention > 0.0 and steady and same_layout
        keep_effects = keep_effects and same_layout
        effects = previous if keep_effects else {}
        settling = False
        scales, translations = (values[:] for values in (self.far_values if steady else baseline))
        base_scales, base_translations = baseline
        mx, my = mouse
        radius_squared = self.radius * self.radius
        for shape in self.projected:
            saved = saved_effects.get(names[shape.index // 3]) if saved_effects is not None else None
            if saved is not None:
                target = saved
            elif keep_effects:
                target = previous.get(shape.index, far)
            else:
                x, y = shape.x - mx, shape.y - my
                if steady and x*x + y*y >= radius_squared:
                    if shape.index not in previous:
                        continue
                    target = far
                else:
                    factor, dx, dy = _focus_amount(
                        x, y, self.radius, self.spread, shape.overlap_x, self.far_scale, self.near_scale
                    )
                    target = (1.0 + (factor - 1.0) * strength, dx * strength, dy * strength)

            effect = target
            if smooth:
                old_factor, old_x, old_y = previous.get(shape.index, far)
                residual_factor = (old_factor - target[0]) * retention
                residual_x = (old_x - target[1]) * retention
                residual_y = (old_y - target[2]) * retention
                if abs(residual_factor) > 0.001 or hypot(residual_x, residual_y) > 0.15:
                    effect = (target[0] + residual_factor, target[1] + residual_x, target[2] + residual_y)
                    settling = True
            if effect != far:
                effects[shape.index] = effect
            elif steady:
                continue

            factor, dx, dy = effect
            translation = shape.center_offset * (1.0 - factor)
            if dx or dy:
                clip = shape.clip.copy()
                clip.x += 2.0 * dx * clip.w / width
                clip.y += 2.0 * dy * clip.w / height
                displaced = self.unproject @ clip
                if abs(displaced.w) > 0.000001:
                    world_delta = displaced.to_3d() / displaced.w - shape.center
                    translation += shape.inverse_axes @ world_delta
            for axis in range(3):
                offset = shape.index + axis
                scales[offset] = base_scales[offset] * factor
                translations[offset] = base_translations[offset] + translation[axis]

        # Apply only to evaluated draw data. The collection writes leave the original rig
        # alone and avoid per-bone geometry updates from assigning RNA properties directly.
        self.pose_pointer = pose_pointer
        self.names = names
        self.original = baseline
        self.applied = list(current)
        self.effects = effects
        self.effect_strength = strength
        self.settling = settling
        changed = False
        for index, (prop, values) in enumerate(zip(_SHAPE_PROPERTIES, (scales, translations))):
            if values != current[index]:
                self.applied[index] = values
                bones.foreach_set(prop, values)
                changed = True
        return True, changed

    def replay(self):
        if self.applied is None:
            return False
        pose = self._evaluated_armature().pose
        bones = pose.bones
        current = self._read(bones)
        pose_pointer = pose.as_pointer()
        if pose_pointer == self.pose_pointer and current == tuple(self.applied):
            return None

        # Selection can rebuild the evaluated pose before the next viewport draw.
        names = tuple(bone.name for bone in bones)
        if names != self.names:
            return False
        baseline = current if pose_pointer != self.pose_pointer else self._baseline(names, current)
        if baseline != self.original:
            return False

        self.pose_pointer = pose_pointer
        for prop, applied, value in zip(_SHAPE_PROPERTIES, self.applied, current):
            if applied != value:
                bones.foreach_set(prop, applied)
        return True

    def restore(self):
        if self.applied is None:
            return
        pose = self._evaluated_armature().pose
        if pose.as_pointer() != self.pose_pointer:
            self.applied = None
            return
        bones = pose.bones
        names = tuple(bone.name for bone in bones)
        actual = self._read(bones)
        baseline = self._baseline(names, actual)
        for prop, values, current in zip(_SHAPE_PROPERTIES, baseline, actual):
            if values != current:
                bones.foreach_set(prop, values)
        self.applied = None


def _contains(area, mouse):
    x, y = mouse
    return area.x <= x < area.x + area.width and area.y <= y < area.y + area.height


def _modifiers(event):
    return event.shift, event.ctrl, event.alt, event.oskey


class _FocusShortcut:
    def __init__(self, context, event, selectable, settings):
        self.wm = context.window_manager
        self.window = context.window
        self.screen = context.screen
        self.area = context.area
        self.space = context.space_data
        self.region = context.region
        self.view = context.region_data
        if self.region is None or self.region.type != "WINDOW":
            self.region = next(r for r in self.area.regions if r.type == "WINDOW")
            self.view = self.space.region_3d
        self.ui_scale = context.preferences.system.ui_scale
        self.selectable = selectable
        self.settings = settings
        self.key = event.type
        self.modifiers = _modifiers(event)
        self.mouse = (event.mouse_x, event.mouse_y)
        self.display_mouse = self.mouse
        self.strength = 0.0
        self.last_step = None
        self.deadline = monotonic() + HOLD_TIME
        self.tap_pending = True
        self.key_down = True
        self.frozen = False
        self.pin_button_down = False
        self.group_selecting = False
        self.exit_deadline = None
        self.stopping = False
        self.preview = None
        self.gizmos_hidden = False
        self.undoing = False
        self.resume_preview = False
        self.undo_layout = None
        self.view_key = None
        self.dirty = True
        self.reproject = True
        self.clock = self._tick
        self.selection_timer = self._select_hierarchy
        self.operator_pointer = None

    def _same_area(self):
        return (
            self.window.screen == self.screen
            and self.area.type == "VIEW_3D"
            and self.area.spaces.active == self.space
        )

    def _redraw_status(self):
        for region in self.area.regions:
            if region.type == "UI":
                region.tag_redraw()

    def _hide_gizmos(self):
        if self.space.show_gizmo:
            self.space.show_gizmo = False
            self.gizmos_hidden = True

    def restore_gizmos(self):
        if self.gizmos_hidden:
            self.gizmos_hidden = False
            try:
                self.space.show_gizmo = True
            except ReferenceError:
                pass

    @property
    def display_locked(self):
        return self.frozen or self.group_selecting

    def start(self, operator):
        if not _contains(self.area, self.mouse) or self.view is None:
            return False
        self.operator_pointer = operator.as_pointer()
        if not self.wm.modal_handler_add(operator):
            return False
        _active_shortcuts.add(self)
        timers.register(self.clock, first_interval=HOLD_TIME)
        return True

    def _advance_display(self):
        now = monotonic()
        elapsed = UPDATE_INTERVAL if self.last_step is None else now - self.last_step
        self.last_step = now
        progress = min(1.0, max(0.0, (now - self.deadline) / ENTRY_TIME))
        strength = 1.0 - (1.0 - progress) ** 3
        changed = self.mouse != self.display_mouse or strength != self.strength
        self.display_mouse, self.strength = self.mouse, strength
        return changed, exp(-elapsed / FOLLOW_TIME)

    def _update_view(self, native_gesture, *, advance=True):
        layer = self.window.view_layer
        armature = layer.objects.active
        overlay = self.space.overlay
        if not (
            armature and armature.type == "ARMATURE" and armature.mode == "POSE"
            and overlay.show_overlays and overlay.show_bones and armature.data.show_bone_custom_shapes
        ):
            self.reset_preview()
            return

        settings_changed = self.preview is not None and self.preview.settings is not self.settings
        scene = self.window.scene
        view = self.view.perspective_matrix.copy()
        width, height = self.region.width, self.region.height
        key = (layer, armature, view, width, height, scene.frame_current, scene.frame_subframe)
        view_changed = key != self.view_key
        if (
            advance and self.display_locked and self.preview is not None
            and not settings_changed and not view_changed
            and self.preview.armature == armature and self.preview.depsgraph == layer.depsgraph
        ):
            return

        animated, retention = self._advance_display() if advance and not self.display_locked else (False, 0.0)
        settling = self.preview is not None and self.preview.settling
        reproject = self.reproject or view_changed or settings_changed
        if not (self.dirty or reproject or animated or settling) or min(width, height) < 2:
            return
        depsgraph = layer.depsgraph
        if self.preview is not None and (
            self.preview.armature != armature or self.preview.depsgraph != depsgraph
        ):
            self.reset_preview()
        new_preview = self.preview is None
        if new_preview:
            self.preview = _ShapePreview(depsgraph, armature, self.selectable, self.ui_scale, self.settings)
        elif settings_changed:
            self.preview.configure(self.settings, self.ui_scale)

        saved_effects = None
        layout = self.undo_layout
        restored_layout = self.frozen and layout is not None and layout.armature_id == self.preview.armature_id
        if restored_layout and layout.settings == self.settings:
            saved_effects = layout.effects
        mouse = (self.display_mouse[0] - self.region.x, self.display_mouse[1] - self.region.y)
        available, changed = self.preview.update(
            mouse, self.strength, view, width, height, reproject or native_gesture, retention,
            keep_effects=self.display_locked and not settings_changed, saved_effects=saved_effects,
        )
        if changed:
            self.region.tag_redraw()
        if not available:
            self._restore_view()
        else:
            if restored_layout:
                self.undo_layout = None
            if new_preview:
                self._redraw_status()
        self.view_key = key
        self.reproject = native_gesture and self.dirty
        self.dirty = False

    def _tick(self):
        if self.undoing:
            return UPDATE_INTERVAL
        try:
            if self.exit_deadline is not None and monotonic() >= self.exit_deadline:
                self.stopping = True
            if self.stopping or not self._same_area():
                self.stopping = True
                self._restore_view()
                return None
            native_gesture = self._cursor_operation_running()
            if not _contains(self.area, self.mouse):
                self.stopping = True
                self._restore_view()
                return None
            self.group_selecting = not self.frozen and self._group_selection_running()
            if not self.key_down and not self.display_locked:
                self.stopping = True
                self._restore_view()
                return None
            self._update_view(native_gesture)
            if self.preview is not None and not self.frozen:
                self._hide_gizmos()
        except ReferenceError:
            self.stopping = True
            self._restore_view()
            return None
        except (RuntimeError, TypeError, ValueError, AttributeError):
            self._restore_view()
            self.dirty = self.reproject = False
        return UPDATE_INTERVAL

    def _cursor_operation_running(self):
        try:
            return any(
                modal.as_pointer() != self.operator_pointer and bool(modal.bl_options & _CURSOR_MODAL_OPTIONS)
                for modal in getattr(self.window, "modal_operators", ())
            )
        except ReferenceError:
            return False

    def _group_selection_running(self):
        return any(
            modal.bl_idname in _GROUP_SELECT_OPERATORS for modal in getattr(self.window, "modal_operators", ())
        )

    def _pin_click(self, event):
        if self.frozen or self.preview is None or self.preview.applied is None:
            return False
        if event.value not in {"PRESS", "DOUBLE_CLICK", "CLICK"}:
            return True

        self.pin_button_down = event.value != "CLICK"
        self.frozen = True
        self.tap_pending = False
        self.restore_gizmos()
        self._redraw_status()
        return True

    def _finish(self):
        self.stopping = True
        if self.pin_button_down:
            return {"PASS_THROUGH"}
        if self._cursor_operation_running():
            # Blender releases the cursor grab when a modal operator finishes.
            return {"PASS_THROUGH"}
        self.close()
        return {"CANCELLED", "PASS_THROUGH"}

    def _select_hierarchy(self):
        try:
            if not self._same_area():
                return
            armature = self.window.view_layer.objects.active
            if armature is None or armature.mode != "POSE":
                return
            override = dict(window=self.window, area=self.area, region=self.region)
            select = bpy.ops.rigsel.select_downstream_controllers
            if hasattr(bpy.context, "temp_override"):
                with bpy.context.temp_override(**override):
                    select("EXEC_DEFAULT", True)
            else:
                select(override, "EXEC_DEFAULT", True)
        except (ReferenceError, RuntimeError):
            return

    def _shortcut_event(self, operator, context, event):
        if event.value == "RELEASE" and self.key_down:
            self.key_down = False
            now = monotonic()
            if self.frozen:
                if self.exit_deadline is None:
                    return {"PASS_THROUGH"}
                if now >= self.exit_deadline:
                    return self._finish()
                self.exit_deadline = None
                # Run outside the modal callback so Blender records a separate undo step.
                if not timers.is_registered(self.selection_timer):
                    timers.register(self.selection_timer, first_interval=0.0)
                return {"RUNNING_MODAL"}
            if self._group_selection_running():
                return {"PASS_THROUGH"}
            if self.tap_pending and now < self.deadline and not self._cursor_operation_running():
                self.close()
                return operator.execute(context)
            return self._finish()

        if (
            self.frozen and not self.key_down and not event.is_repeat
            and event.value in {"PRESS", "DOUBLE_CLICK"} and _modifiers(event) == self.modifiers
        ):
            self.key_down = True
            self.exit_deadline = monotonic() + HOLD_TIME
            return {"RUNNING_MODAL"}
        return {"PASS_THROUGH"}

    def modal(self, operator, context, event):
        try:
            if event.type == "RIGHTMOUSE" and self.pin_button_down:
                if event.value == "RELEASE":
                    self.pin_button_down = False
                return {"RUNNING_MODAL"}
            if event.type == "WINDOW_DEACTIVATE":
                self.pin_button_down = False
                return self._finish()
            if self.stopping or not self._same_area():
                return self._finish()

            if event.type == self.key:
                return self._shortcut_event(operator, context, event)

            # Observe movement here. Evaluate and redraw outside Blender's event dispatch.
            if event.type in _MOUSE_CLICKS:
                self.mouse = (event.mouse_x, event.mouse_y)
                if not _contains(self.area, self.mouse):
                    return self._finish()

            if event.type == "RIGHTMOUSE" and self._pin_click(event):
                return {"RUNNING_MODAL"}

            if event.type in _POINTER_MOVES:
                mouse = (event.mouse_x, event.mouse_y)
                if mouse != self.mouse:
                    self.mouse = mouse
                    self.dirty = True
                if not _contains(self.area, self.mouse):
                    return self._finish()
            elif not event.type.startswith("TIMER"):
                self.dirty = self.reproject = True
                if (event.value == "PRESS" and event.type not in _MODIFIER_KEYS) or event.type in _GESTURE_EVENTS:
                    self.tap_pending = False
        except ReferenceError:
            return self._finish()
        return {"PASS_THROUGH"}

    def reset_preview(self):
        self.group_selecting = False
        self._restore_view()
        self.view_key = None
        self.dirty = self.reproject = True

    def prepare_undo(self):
        self.undoing = True
        self.resume_preview = self.preview is not None
        if timers.is_registered(self.selection_timer):
            timers.unregister(self.selection_timer)
        if self.frozen and self.preview is not None and self.preview.applied is not None:
            if self.undo_layout is None or self.undo_layout.armature_id == self.preview.armature_id:
                self.undo_layout = self.preview.pinned_layout()
        # Evaluated objects and poses are rebuilt by undo. Keep only the numerical layout.
        self.reset_preview()

    def finish_undo(self):
        self.undoing = False
        try:
            if not self.stopping and self._same_area() and (self.resume_preview or self.frozen):
                self._update_view(False, advance=False)
                if self.preview is not None and not self.frozen:
                    self._hide_gizmos()
        except (ReferenceError, RuntimeError, TypeError, ValueError, AttributeError):
            self.reset_preview()

    def _restore_view(self):
        self.restore_gizmos()
        if self.preview is None:
            return
        try:
            self.preview.restore()
        except (ReferenceError, RuntimeError, TypeError, ValueError, AttributeError):
            # The evaluated copy may have been invalidated while using the viewport.
            try:
                self.preview.armature.update_tag(refresh={"DATA"})
            except (ReferenceError, RuntimeError, TypeError, ValueError):
                pass
        self.preview = None
        try:
            for area in self.window.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
        except ReferenceError:
            pass

    def close(self):
        self.stopping = True
        _active_shortcuts.discard(self)
        if timers.is_registered(self.clock):
            timers.unregister(self.clock)
        if timers.is_registered(self.selection_timer):
            timers.unregister(self.selection_timer)
        self._restore_view()


@persistent
def refresh_evaluated_preview(_scene, depsgraph):
    for shortcut in tuple(_active_shortcuts):
        preview = shortcut.preview
        if shortcut.stopping or shortcut.undoing or preview is None:
            continue
        try:
            if preview.depsgraph != depsgraph:
                continue
            replayed = False if preview.projection_changed() else preview.replay()
            if replayed is not None:
                shortcut.reproject = True
                if not replayed:
                    shortcut._update_view(False, advance=False)
        except (ReferenceError, RuntimeError, TypeError, ValueError, AttributeError):
            shortcut.reset_preview()


@persistent
def stop_shortcuts(_dummy=None):
    for shortcut in tuple(_active_shortcuts):
        shortcut.close()


@persistent
def prepare_previews_for_undo(_dummy=None):
    for shortcut in tuple(_active_shortcuts):
        shortcut.prepare_undo()


@persistent
def resume_previews_after_undo(_dummy=None):
    for shortcut in tuple(_active_shortcuts):
        shortcut.finish_undo()


@persistent
def restore_preview_gizmos(_dummy=None):
    for shortcut in tuple(_active_shortcuts):
        shortcut.restore_gizmos()


def shortcut_is_active(context, event):
    return any(
        not shortcut.stopping and shortcut.window == context.window and shortcut.key == event.type
        for shortcut in _active_shortcuts
    )


def active_preview(context):
    return next(
        (shortcut for shortcut in _active_shortcuts
         if not shortcut.stopping and shortcut.preview is not None
         and shortcut.window == context.window and shortcut.area == context.area),
        None,
    )


def set_zoom_settings(settings):
    for shortcut in tuple(_active_shortcuts):
        shortcut.settings = settings


def begin_shortcut(operator, context, event, selectable, settings):
    if (
        event.value != "PRESS"
        or event.type in _NOT_HOLDABLE
        or context.mode != "POSE"
        or context.area is None
        or context.area.type != "VIEW_3D"
        or context.window is None
    ):
        return None
    stop_shortcuts()
    try:
        shortcut = _FocusShortcut(context, event, selectable, settings)
    except (ReferenceError, StopIteration):
        return None
    try:
        return shortcut if shortcut.start(operator) else None
    except (ReferenceError, RuntimeError):
        shortcut.close()
        return None
