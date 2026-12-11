# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2025 Ahmet Koca
# Author: Ahmet Koca <ahmetk7421@gmail.com>
# Created: 2025-09-06

bl_info = {
    "name": "Seç, seç!",
    "author": "Ahmet Koca",
    "version": (1, 10, 24),
    "blender": (3, 0, 0),
    "location": "3D View > Sidebar (N) > Seç, seç! and Pose menu",
    "description": "Select controllers by hierarchy and user-defined rules",
    "category": "Rigging",
}

from collections import deque
from dataclasses import replace
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty,
)
from bpy_extras.io_utils import ExportHelper, ImportHelper

from .focus import (
    DEFAULT_ZOOM,
    NEUTRAL_STRENGTH,
    STRENGTH_LIMIT,
    ZoomSettings,
    active_preview,
    begin_shortcut,
    prepare_previews_for_undo,
    refresh_evaluated_preview,
    restore_preview_gizmos,
    resume_previews_after_undo,
    set_zoom_settings,
    shortcut_is_active,
    stop_shortcuts,
    strength_for_gain,
)
from .rules import Rule, RuleLibrary


_library = None
_save_error = ""
_addon_keymaps = []


def _addon_preferences(context):
    addon = context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def _on_zoom_change(self, context):
    context.preferences.is_dirty = True
    if not self.zoom_on_hold:
        stop_shortcuts()


def _zoom_settings(prefs):
    if prefs is None:
        return DEFAULT_ZOOM
    return ZoomSettings(prefs.zoom_radius, prefs.zoom_level)


def _on_zoom_settings_change(self, context):
    context.preferences.is_dirty = True
    set_zoom_settings(_zoom_settings(self))


class RIGSEL_AP_preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    zoom_on_hold: BoolProperty(
        name="Activate Zoom",
        description="Hold the shortcut to zoom. Turn off to select controllers immediately",
        default=True,
        update=_on_zoom_change,
    )
    # Legacy settings used only when upgrading saved preferences.
    zoom_reverse: BoolProperty(options={"HIDDEN"})
    zoom_strength: IntProperty(default=100, min=-200, max=200, options={"HIDDEN"})
    zoom_radius: IntProperty(
        name="Radius",
        description="Pointer coverage in pixels at 100% UI scale",
        default=DEFAULT_ZOOM.radius,
        min=50,
        max=500,
        update=_on_zoom_settings_change,
    )
    zoom_level: FloatProperty(
        name="Strength",
        description=f"Drag right to increase zoom. {NEUTRAL_STRENGTH:g} is neutral. Lower values reverse zoom",
        default=DEFAULT_ZOOM.strength,
        min=-STRENGTH_LIMIT,
        max=STRENGTH_LIMIT,
        step=10,
        precision=1,
        update=_on_zoom_settings_change,
    )


def _active_armature(context):
    obj = context.active_object
    if obj and obj.type == "ARMATURE":
        return obj


def _ensure_pose_mode(context):
    if context.mode == "POSE":
        return True
    if bpy.ops.object.posemode_toggle.poll():
        try:
            return "FINISHED" in bpy.ops.object.posemode_toggle()
        except RuntimeError:
            return False
    return False


def _selected_names(context):
    if context.mode != "POSE":
        return ()
    bones = getattr(context, "selected_pose_bones_from_active_object", None)
    return tuple(bone.name for bone in bones or ())


def _is_selectable(obj, pose_bone):
    bone = pose_bone.bone
    if getattr(pose_bone, "hide", getattr(bone, "hide", False)) or bone.hide_select:
        return False

    layers = getattr(obj.data, "layers", None)
    if layers is not None:
        return any(visible and member for visible, member in zip(layers, bone.layers))

    collections = bone.collections
    return not collections or any(
        getattr(collection, "is_visible_effectively", collection.is_visible)
        for collection in collections
    )


def _available_names(obj, names):
    available = []
    for name in names:
        bone = obj.pose.bones.get(name)
        if bone and _is_selectable(obj, bone):
            available.append(name)
    return available


def _is_controller(pose_bone):
    name = pose_bone.name
    if pose_bone.custom_shape:
        return True
    if name.startswith(("DEF", "MCH", "ORG", "MECH", "DEFORM")):
        return False
    if "CTRL" in name or "Ctl" in name or name.endswith("_ctl") or not pose_bone.bone.use_deform:
        return True
    return any(token in name for token in (".x", ".l", ".r", "control", "ctrl", "fk", "ik"))


def _apply_selection(obj, names):
    for pose_bone in obj.pose.bones:
        # Blender 5 stores pose selection on PoseBone. Earlier versions use Bone.
        bone = pose_bone if hasattr(pose_bone, "select") else pose_bone.bone
        selected = pose_bone.name in names
        if bone.select != selected:
            bone.select = selected


def _build_adjacency(obj):
    adjacency = {bone.name: set() for bone in obj.pose.bones}
    for bone in obj.pose.bones:
        if bone.parent:
            adjacency[bone.parent.name].add(bone.name)
        for constraint in bone.constraints:
            subtarget = getattr(constraint, "subtarget", "")
            if subtarget:
                adjacency.setdefault(subtarget, set()).add(bone.name)
    return adjacency


def _downstream(adjacency, starts):
    visited = set(starts)
    queue = deque(starts)
    while queue:
        for name in adjacency.get(queue.popleft(), ()):
            if name not in visited:
                visited.add(name)
                queue.append(name)
    return visited - starts


def _selection_targets(obj, selected, rules):
    targets = selected.copy()
    hierarchy_starts = selected.copy()
    for rule in rules:
        triggers = selected.intersection(rule.triggers)
        if triggers:
            available = _available_names(obj, rule.targets)
            if available:
                targets.update(available)
                hierarchy_starts.difference_update(triggers)

    if hierarchy_starts:
        downstream = _downstream(_build_adjacency(obj), hierarchy_starts)
        available = _available_names(obj, downstream)
        controllers = {name for name in available if _is_controller(obj.pose.bones[name])}
        targets.update(controllers or available)
    return targets


def _rule_at(index):
    if 0 <= index < len(_library.rules):
        return _library.rules[index]


def _save_rules(rules, report=None):
    global _save_error
    try:
        _library.save(rules)
    except (OSError, ValueError) as error:
        _save_error = f"Could not save JSON ({error})."
        if report:
            report({"ERROR"}, _save_error)
        return False
    _save_error = ""
    return True


def _replace_rule(index, rule, report=None):
    rules = list(_library.rules)
    rules[index] = rule
    return _save_rules(tuple(rules), report)


def _rule_name(item):
    rule = _rule_at(item.rule_index)
    return rule.name if rule else ""


def _rename_rule(item, name):
    name = name.strip()
    rule = _rule_at(item.rule_index)
    if rule and name and name != rule.name:
        _replace_rule(item.rule_index, replace(rule, name=name))


def _select_rule(state, context):
    rule = _rule_at(state.selected_index)
    obj = _active_armature(context)
    if not rule or not obj or context.mode not in {"OBJECT", "POSE"}:
        return

    names = _available_names(obj, dict.fromkeys(rule.triggers + rule.targets))
    if names and _ensure_pose_mode(context):
        _apply_selection(obj, set(names))
        active = obj.data.bones.active
        if active is None or active.name not in names:
            try:
                obj.data.bones.active = obj.data.bones[names[0]]
            except (AttributeError, RuntimeError):
                # A linked armature can restrict changes to its active bone.
                pass


class RIGSEL_PG_rule_item(bpy.types.PropertyGroup):
    rule_index: IntProperty()
    title: StringProperty(name="Rule Name", get=_rule_name, set=_rename_rule)


def _json_path(filepath):
    filepath = filepath.strip()
    if filepath.startswith('"') and filepath.endswith('"'):
        filepath = filepath[1:-1]
    if not filepath:
        raise ValueError("Choose a JSON file.")
    path = Path(bpy.path.abspath(filepath)).expanduser().resolve()
    if path.suffix.lower() != ".json":
        raise ValueError("The file name must end in .json.")
    return path


def _open_json(path):
    global _save_error
    _library.open_file(path)
    _save_error = ""
    _refresh_rule_lists()


def _edit_json_path(_state, filepath):
    global _save_error
    try:
        path = _json_path(filepath)
        if path != _library.path:
            _open_json(path)
    except (OSError, ValueError, RuntimeError) as error:
        _save_error = f"Could not open JSON ({error})."
    else:
        _save_error = ""


class RIGSEL_PG_rule_ui(bpy.types.PropertyGroup):
    panel_tab: EnumProperty(
        name="Panel Tab",
        items=(
            ("SELECTION", "Selection", "Hierarchy selection and custom rules"),
            ("ZOOM", "Zoom", "Controller zoom settings"),
        ),
        default="SELECTION",
        options={"SKIP_SAVE"},
    )
    rows: CollectionProperty(type=RIGSEL_PG_rule_item)
    selected_index: IntProperty(default=-1)
    active_index: IntProperty(
        min=-1,
        get=lambda state: state.selected_index,
        set=lambda state, index: setattr(state, "selected_index", index),
        update=_select_rule,
    )
    json_path: StringProperty(
        name="JSON",
        description="Path to the active rules file. Enter a path to an existing JSON file to open it",
        get=lambda _state: str(_library.path),
        set=_edit_json_path,
    )


def _refresh_rule_lists(selected_index=0):
    count = len(_library.rules)
    for window_manager in bpy.data.window_managers:
        state = window_manager.rigsel_rule_ui
        for index in range(len(state.rows) - 1, count - 1, -1):
            state.rows.remove(index)
        for index in range(len(state.rows), count):
            state.rows.add().rule_index = index
        state.selected_index = min(selected_index, count - 1)


def _initialize_rule_lists():
    _refresh_rule_lists()


@persistent
def _refresh_after_file_load(_dummy):
    _refresh_rule_lists()


class RIGSEL_UL_rules(bpy.types.UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname):
        layout.prop(item, "title", text="", emboss=False)


class RIGSEL_OT_select_downstream(bpy.types.Operator):
    bl_idname = "rigsel.select_downstream_controllers"
    bl_label = "Sec, sec!"
    bl_description = (
        "Select controllers using the hierarchy and saved rules. "
        "Hold the shortcut to spread nearby controllers. Right-click to pin zoom"
    )
    bl_translation_context = "*"
    bl_options = {"REGISTER", "UNDO"}
    if bpy.app.version >= (4, 2, 0):
        bl_options.add("MODAL_PRIORITY")

    @classmethod
    def poll(cls, context):
        return _active_armature(context) is not None

    def invoke(self, context, event):
        if event.is_repeat or shortcut_is_active(context, event):
            return {"CANCELLED", "PASS_THROUGH"}
        prefs = _addon_preferences(context)
        if prefs is not None and not prefs.zoom_on_hold:
            return self.execute(context)
        self._shortcut = begin_shortcut(self, context, event, _is_selectable, _zoom_settings(prefs))
        if self._shortcut is None:
            return self.execute(context)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        result = self._shortcut.modal(self, context, event)
        if result & {"FINISHED", "CANCELLED"}:
            self._shortcut = None
        return result

    def cancel(self, _context):
        shortcut = getattr(self, "_shortcut", None)
        if shortcut is not None:
            shortcut.close()
            self._shortcut = None

    def execute(self, context):
        obj = _active_armature(context)
        if not obj or not _ensure_pose_mode(context):
            self.report({"WARNING"}, "Enter Pose Mode on an armature.")
            return {"CANCELLED"}

        selected = set(_selected_names(context))
        if not selected:
            self.report({"WARNING"}, "Select at least one controller.")
            return {"CANCELLED"}

        _apply_selection(obj, _selection_targets(obj, selected, _library.rules))
        return {"FINISHED"}


class RIGSEL_OT_add_rule(bpy.types.Operator):
    bl_idname = "rigsel.add_rule"
    bl_label = "Add Rule"
    bl_description = "Add an empty custom rule"

    def execute(self, _context):
        names = {rule.name for rule in _library.rules}
        name = "Rule"
        number = 2
        while name in names:
            name = f"Rule {number}"
            number += 1

        rules = _library.rules + (Rule(name),)
        if not _save_rules(rules, self.report):
            return {"CANCELLED"}
        _refresh_rule_lists(len(rules) - 1)
        return {"FINISHED"}


class RIGSEL_OT_remove_rule(bpy.types.Operator):
    bl_idname = "rigsel.remove_rule"
    bl_label = "Remove Rule"
    bl_description = "Remove the selected custom rule"

    @classmethod
    def poll(cls, context):
        return _rule_at(context.window_manager.rigsel_rule_ui.selected_index) is not None

    def execute(self, context):
        index = context.window_manager.rigsel_rule_ui.selected_index
        rules = _library.rules[:index] + _library.rules[index + 1:]
        if not _save_rules(rules, self.report):
            return {"CANCELLED"}
        _refresh_rule_lists(index)
        return {"FINISHED"}


class RIGSEL_OT_capture_bones(bpy.types.Operator):
    bl_idname = "rigsel.capture_bones"
    bl_label = "Assign Controllers"

    role: EnumProperty(items=(
        ("triggers", "Trigger", ""),
        ("targets", "Target", ""),
    ))

    @classmethod
    def description(cls, _context, properties):
        if properties.role == "triggers":
            return (
                "Replace this rule's triggers with the selected controls. "
                "Seç, seç! runs this rule when any trigger is selected"
            )
        return (
            "Replace this rule's targets with the selected controls. "
            "Seç, seç! selects these controls when the rule runs"
        )

    @classmethod
    def poll(cls, context):
        return (
            context.mode == "POSE"
            and _rule_at(context.window_manager.rigsel_rule_ui.selected_index) is not None
            and bool(_selected_names(context))
        )

    def execute(self, context):
        index = context.window_manager.rigsel_rule_ui.selected_index
        rule = _rule_at(index)
        if rule is None:
            self.report({"WARNING"}, "Select a rule from the list.")
            return {"CANCELLED"}

        names = _selected_names(context)
        if not names:
            self.report({"WARNING"}, "Select at least one controller in Pose Mode.")
            return {"CANCELLED"}

        if not _replace_rule(index, replace(rule, **{self.role: names}), self.report):
            return {"CANCELLED"}
        role_name = "trigger" if self.role == "triggers" else "target"
        self.report({"INFO"}, f"Controllers saved to the {role_name} field ({len(names)}).")
        return {"FINISHED"}


class RIGSEL_OT_import_rules(bpy.types.Operator, ImportHelper):
    bl_idname = "rigsel.import_rules"
    bl_label = "Import JSON"
    bl_description = "Open a rules JSON file and save later changes to it"

    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def invoke(self, context, event):
        if not self.filepath and _library.path.parent.is_dir():
            self.filepath = str(_library.path)
        return ImportHelper.invoke(self, context, event)

    def execute(self, context):
        try:
            _open_json(_json_path(self.filepath))
        except (OSError, ValueError, RuntimeError) as error:
            self.report({"ERROR"}, f"Could not import JSON ({error}).")
            return {"CANCELLED"}
        return {"FINISHED"}


class RIGSEL_OT_export_rules(bpy.types.Operator, ExportHelper):
    bl_idname = "rigsel.export_rules"
    bl_label = "Export JSON"
    bl_description = "Export the saved rules to a JSON file"

    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})
    make_active: BoolProperty(
        name="Use as Active JSON",
        description="Save subsequent rule changes to this file",
        options={"SKIP_SAVE"},
    )

    def draw(self, context):
        self.layout.prop(self, "make_active")

    def execute(self, context):
        try:
            path = _json_path(bpy.path.ensure_ext(self.filepath, self.filename_ext) if self.filepath else "")
            _library.export_file(path)
        except (OSError, ValueError, RuntimeError) as error:
            self.report({"ERROR"}, f"Could not export JSON ({error}).")
            return {"CANCELLED"}

        if self.make_active and path != _library.path:
            try:
                _open_json(path)
            except (OSError, ValueError, RuntimeError) as error:
                self.report({"WARNING"}, f"JSON exported. Could not make it active ({error}).")
        return {"FINISHED"}


def _shortcut_label(context):
    configs = context.window_manager.keyconfigs
    operator = RIGSEL_OT_select_downstream.bl_idname
    _, item = configs.find_item_from_operator(operator, context="INVOKE_REGION_WIN")
    if item is None or not item.active or item.type == "NONE":
        pose = configs.user.keymaps.get("Pose")
        item = next(
            (entry for entry in pose.keymap_items
             if entry.idname == operator and entry.active and entry.type != "NONE"),
            None,
        ) if pose else None
    return item.to_string(compact=True) if item else ""


def _zoom_hint(context, enabled):
    key = _shortcut_label(context)
    if not key:
        return "Set a shortcut in Keymap"
    if not enabled:
        return f"Press {key} to select"
    preview = active_preview(context)
    if preview is None:
        return f"{key} · Tap select / Hold zoom"
    if preview.frozen:
        return f"{key} · Tap select / Hold exit"
    return f"Right-click pins · Release {key} exits"


class RIGSEL_OT_reset_zoom(bpy.types.Operator):
    bl_idname = "rigsel.reset_zoom"
    bl_label = "Reset Zoom"
    bl_description = "Restore the default Activate Zoom, Radius, and Strength settings"

    @classmethod
    def poll(cls, context):
        return _addon_preferences(context) is not None

    def execute(self, context):
        prefs = _addon_preferences(context)
        prefs.property_unset("zoom_on_hold")
        prefs.property_unset("zoom_radius")
        prefs.property_unset("zoom_level")
        _on_zoom_settings_change(prefs, context)
        return {"FINISHED"}


class RIGSEL_PT_panel(bpy.types.Panel):
    bl_label = "Seç, seç!"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Seç, seç!"

    def draw(self, context):
        layout = self.layout
        state = context.window_manager.rigsel_rule_ui
        prefs = _addon_preferences(context)
        enabled = prefs is None or prefs.zoom_on_hold
        hint = _zoom_hint(context, enabled)

        layout.row(align=True).prop(state, "panel_tab", expand=True)
        if state.panel_tab == "ZOOM":
            if prefs is not None:
                layout.prop(prefs, "zoom_on_hold", toggle=0)
                settings = layout.column(align=True)
                settings.enabled = enabled
                settings.prop(prefs, "zoom_radius", slider=True)
                settings.prop(prefs, "zoom_level", slider=True)
                reset = layout.row()
                reset.alignment = "RIGHT"
                reset.operator(RIGSEL_OT_reset_zoom.bl_idname, text="Reset", icon="LOOP_BACK")
            layout.label(text=hint)
            return

        action = layout.row()
        action.operator_context = "EXEC_DEFAULT"
        action.operator("rigsel.select_downstream_controllers", text=bl_info["name"], icon="ARMATURE_DATA")
        layout.label(text=hint)

        layout.separator()
        layout.label(text="Custom Rules")
        row = layout.row()
        row.template_list("RIGSEL_UL_rules", "", state, "rows", state, "active_index", rows=3)
        actions = row.column(align=True)
        actions.operator_context = "EXEC_DEFAULT"
        actions.operator("rigsel.add_rule", text="", icon="ADD")
        actions.operator("rigsel.remove_rule", text="", icon="REMOVE")

        if not _library.rules:
            capture_hint = "Click + to add a rule"
        elif _rule_at(state.selected_index) is None:
            capture_hint = "Select a rule in the list"
        elif context.mode != "POSE":
            capture_hint = "Select controls in Pose Mode"
        else:
            capture_hint = "Select controls to assign as:"
        capture = layout.column(align=True)
        capture.label(text=capture_hint)
        row = capture.row(align=True)
        row.operator_context = "EXEC_DEFAULT"
        row.operator("rigsel.capture_bones", text="Trigger").role = "triggers"
        row.operator("rigsel.capture_bones", text="Target").role = "targets"

        layout.separator()
        row = layout.row(align=True)
        row.operator_context = "INVOKE_DEFAULT"
        row.prop(state, "json_path", text="JSON")
        row.operator("rigsel.import_rules", text="", icon="FILE_FOLDER")
        row.operator("rigsel.export_rules", text="", icon="EXPORT")

        error = _save_error or _library.load_error
        if error:
            layout.label(text=error, icon="ERROR")


def _pose_menu(self, context):
    action = self.layout.row()
    action.operator_context = "EXEC_DEFAULT"
    action.operator("rigsel.select_downstream_controllers", text=bl_info["name"], icon="ARMATURE_DATA")


_classes = (
    RIGSEL_AP_preferences,
    RIGSEL_PG_rule_item,
    RIGSEL_PG_rule_ui,
    RIGSEL_UL_rules,
    RIGSEL_OT_select_downstream,
    RIGSEL_OT_add_rule,
    RIGSEL_OT_remove_rule,
    RIGSEL_OT_capture_bones,
    RIGSEL_OT_import_rules,
    RIGSEL_OT_export_rules,
    RIGSEL_OT_reset_zoom,
    RIGSEL_PT_panel,
)


def _migrate_zoom_preferences(context):
    prefs = _addon_preferences(context)
    if prefs is None or not (prefs.is_property_set("zoom_reverse") or prefs.is_property_set("zoom_strength")):
        return
    if not prefs.is_property_set("zoom_level"):
        legacy_strength = -abs(prefs.zoom_strength) if prefs.zoom_reverse else prefs.zoom_strength
        if legacy_strength != 100:
            prefs.zoom_level = strength_for_gain(legacy_strength / 100.0)
    prefs.property_unset("zoom_reverse")
    prefs.property_unset("zoom_strength")
    context.preferences.is_dirty = True


def register():
    global _library, _save_error
    config = bpy.utils.user_resource("CONFIG", path="rig_hierarchy_selector")
    _library = RuleLibrary(Path(config) if config else Path.home() / ".rig_hierarchy_selector")
    _save_error = ""
    for cls in _classes:
        bpy.utils.register_class(cls)
    _migrate_zoom_preferences(bpy.context)
    bpy.types.WindowManager.rigsel_rule_ui = PointerProperty(type=RIGSEL_PG_rule_ui)
    bpy.types.VIEW3D_MT_pose.append(_pose_menu)
    bpy.app.handlers.load_pre.append(stop_shortcuts)
    bpy.app.handlers.save_pre.append(restore_preview_gizmos)
    bpy.app.handlers.depsgraph_update_post.append(refresh_evaluated_preview)
    bpy.app.handlers.frame_change_post.append(refresh_evaluated_preview)
    bpy.app.handlers.undo_pre.append(prepare_previews_for_undo)
    bpy.app.handlers.undo_post.append(resume_previews_after_undo)
    bpy.app.handlers.redo_pre.append(prepare_previews_for_undo)
    bpy.app.handlers.redo_post.append(resume_previews_after_undo)
    bpy.app.handlers.load_post.append(_refresh_after_file_load)
    bpy.app.timers.register(_initialize_rule_lists)

    window_manager = bpy.context.window_manager
    keyconfig = window_manager.keyconfigs.addon if window_manager else None
    if keyconfig:
        keymap = keyconfig.keymaps.new(name="Pose", space_type="EMPTY")
        item = keymap.keymap_items.new("rigsel.select_downstream_controllers", "NONE", "PRESS")
        _addon_keymaps.append((keymap, item))


def unregister():
    stop_shortcuts()
    bpy.app.handlers.load_pre.remove(stop_shortcuts)
    bpy.app.handlers.save_pre.remove(restore_preview_gizmos)
    bpy.app.handlers.depsgraph_update_post.remove(refresh_evaluated_preview)
    bpy.app.handlers.frame_change_post.remove(refresh_evaluated_preview)
    bpy.app.handlers.undo_pre.remove(prepare_previews_for_undo)
    bpy.app.handlers.undo_post.remove(resume_previews_after_undo)
    bpy.app.handlers.redo_pre.remove(prepare_previews_for_undo)
    bpy.app.handlers.redo_post.remove(resume_previews_after_undo)
    for keymap, item in _addon_keymaps:
        keymap.keymap_items.remove(item)
    _addon_keymaps.clear()
    if bpy.app.timers.is_registered(_initialize_rule_lists):
        bpy.app.timers.unregister(_initialize_rule_lists)
    bpy.app.handlers.load_post.remove(_refresh_after_file_load)
    bpy.types.VIEW3D_MT_pose.remove(_pose_menu)
    del bpy.types.WindowManager.rigsel_rule_ui
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
