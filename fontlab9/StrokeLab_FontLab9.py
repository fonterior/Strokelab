# -*- coding: utf-8 -*-
"""
StrokeLab for FontLab 9
Native FontLab 9 script adaptation of StrokeLab v0.2 (source main SHA recorded below).

This first native build preserves the vector analysis and stroke-axis engine, reads the
currently open FontLab document, and writes generated geometry into separate glyph layers.
It does not open or save external font files. No pip packages are required.

Source: https://github.com/fonterior/Strokelab
Source blob: 2f588ea2d581557239a319f02e9c9e7ebd9ac57b
FontLab scripting reference: https://github.com/Fontlab/aidus-kit

Required Notice: Copyright (c) 2026 Andrey Kudryavtsev
Required Notice: StrokeLab - https://github.com/fonterior/strokelab
License: PolyForm Noncommercial License 1.0.0
https://polyformproject.org/licenses/noncommercial/1.0.0
"""
from __future__ import annotations

import math
import os
import gc
import time
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional, Tuple

import fontlab as fl
from PythonQt import QtCore, QtGui

BUILD_ID = "2026-12-22.51"
STROKELAB_PANEL_ID = 1398037570

# Persistent diagnostic file: remains available even if FontLab crashes.
_DIAG_LOG_PATH = os.path.join(
    os.environ.get("TEMP") or os.environ.get("TMP") or os.path.expanduser("~"),
    "StrokeLab_FontLab9_diagnostic.log"
)


def _diag_log(stage, detail=""):
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        line = "[%s] %s" % (stamp, str(stage))
        if detail:
            line += " | " + str(detail)
        with open(_DIAG_LOG_PATH, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")
            stream.flush()
    except Exception:
        pass


# Keep FontGate owners alive while their copied packages remain open in FontLab.
_STROKELAB_RETAINED_FONT_PACKAGES = []

_diag_log("script loaded", "build=%s; log=%s" % (BUILD_ID, _DIAG_LOG_PATH))

# The native script intentionally has no boolean-path dependency.
HAVE_PATHOPS = False
pathops = None


def _member_value(obj, name, default=None):
    """Read a FontLab/Qt property that may be exposed as a value or zero-arg method."""
    try:
        value = getattr(obj, name)
        return value() if callable(value) else value
    except Exception:
        return default


def _shape_geometry_stats(shape):
    """Return (contours, nodes) using live FontLab flShape objects."""
    contours = list(_member_value(shape, "contours", []) or [])
    nodes = 0
    for contour in contours:
        nodes += len(list(_member_value(contour, "nodes", []) or []))
    return len(contours), nodes


def _layer_geometry_stats(layer):
    """Return (shapes, contours, nodes) for a FontLab flLayer."""
    shapes = list(_member_value(layer, "shapes", []) or []) if layer else []
    contours = nodes = 0
    for shape in shapes:
        shape_contours, shape_nodes = _shape_geometry_stats(shape)
        contours += shape_contours
        nodes += shape_nodes
    return len(shapes), contours, nodes


def _duplicate_fonts_ui_control():
    """Locate FontLab's native Duplicate Fonts command in the live UI."""
    main_window = fl.MainWindow()
    if main_window is None:
        raise RuntimeError("FontLab main window is unavailable.")

    roots = [main_window]
    try:
        for widget in list(QtGui.QApplication.topLevelWidgets()):
            if widget is not None and all(widget is not root for root in roots):
                roots.append(widget)
    except Exception:
        pass

    classes = []
    # QAbstractButton is a base class of QToolButton/QPushButton. Searching
    # it separately reports the same native widget a second time (PythonQt
    # can create distinct wrappers for that same C++ QObject).
    for class_name in ("QAction", "QToolButton", "QPushButton"):
        candidate_class = getattr(QtGui, class_name, None)
        if candidate_class is not None and candidate_class not in classes:
            classes.append(candidate_class)

    matches = []
    seen = set()
    for root in roots:
        for qt_class in classes:
            try:
                objects = list(root.findChildren(qt_class))
            except Exception:
                continue
            for obj in objects:
                expanded = [(obj, qt_class.__name__)]
                try:
                    default_action = _member_value(obj, "defaultAction", None)
                    if default_action is not None:
                        expanded.insert(0, (default_action, "QAction"))
                except Exception:
                    pass

                for candidate, kind in expanded:
                    values = []
                    for attr in (
                        "text", "toolTip", "statusTip", "accessibleName",
                        "objectName", "whatsThis"
                    ):
                        value = _member_value(candidate, attr, "")
                        if value:
                            values.append(str(value))
                    description = " | ".join(values)
                    low = description.lower()
                    is_duplicate_fonts = (
                        ("duplicate" in low and "font" in low) or
                        ("дублир" in low and "шрифт" in low)
                    )
                    if not is_duplicate_fonts:
                        continue

                    try:
                        if not bool(_member_value(candidate, "isEnabled", True)):
                            continue
                    except Exception:
                        pass

                    # Deduplicate the same command when it is exposed from
                    # more than one widget tree. Prefer the QAction when present;
                    # otherwise keep the most specific button class.
                    object_name = str(_member_value(candidate, "objectName", "") or "")
                    unique_key = (description, object_name)
                    if unique_key in seen:
                        continue
                    seen.add(unique_key)
                    matches.append((candidate, description, kind))

    # Prefer the native QAction if the same command is exposed through both
    # an action and its toolbar button.
    action_matches = [item for item in matches if item[2] == "QAction"]
    button_matches = [item for item in matches if item[2] != "QAction"]
    chosen_pool = action_matches if action_matches else button_matches
    if len(chosen_pool) != 1:
        diagnostic = [
            "%s: %s" % (kind, description)
            for _obj, description, kind in matches[:20]
        ]
        _diag_log("duplicate fonts: UI command matches",
                  diagnostic if diagnostic else "none")
        raise RuntimeError(
            "Cannot identify exactly one native Duplicate Fonts command. "
            "Found %d candidates. UI matches: %s" %
            (len(chosen_pool), "; ".join(diagnostic) if diagnostic else "none")
        )

    control, description, kind = chosen_pool[0]
    return control, kind, description


def _package_id(package):
    value = _member_value(package, "id", None)
    try:
        return int(value)
    except Exception:
        return None


def _clone_font_package(source_package, purpose, return_font_owner=False):
    """Create an independent FontLab package using explicit copy APIs.

    In some FontLab 9 builds, the generic flObject.clone()/cloneObject()
    bindings return None even for valid objects. Use package.assignData()
    first, then fgFont.copyFrom() as a fallback.
    """
    _diag_log("clone: begin", purpose)
    errors = []
    source_id = _member_value(source_package, "id", None)
    _diag_log("clone: source package id read", source_id)
    source_font = _member_value(source_package, "fgPackage", None)
    _diag_log("clone: source fgPackage obtained", type(source_font).__name__ if source_font is not None else "None")
    if source_font is None:
        raise RuntimeError("Source FontLab package has no fgPackage.")

    try:
        _diag_log("clone: reading source glyph names")
        source_names = set(str(name) for name in list(source_font.keys()))
        _diag_log("clone: source glyph names read", len(source_names))
    except Exception as ex:
        raise RuntimeError("Cannot read source glyph names before copy: %s" % ex)

    source_masters = [str(v) for v in
                      list(_member_value(source_package, "masters", []) or [])]
    if not source_masters:
        source_masters = [str(v) for v in
                          list(_member_value(source_package, "fontLayerOrder", []) or [])]

    def validate(candidate, method_name):
        if candidate is None:
            raise RuntimeError("%s produced None" % method_name)

        candidate_id = _member_value(candidate, "id", None)
        if source_id not in (None, 0, "") and candidate_id not in (None, 0, ""):
            if int(source_id) == int(candidate_id):
                raise RuntimeError("%s returned the source package, not a copy" % method_name)

        candidate_font = _member_value(candidate, "fgPackage", None)
        if candidate_font is None:
            raise RuntimeError("%s produced a package without fgPackage" % method_name)

        candidate_names = set(str(name) for name in list(candidate_font.keys()))
        if candidate_names != source_names:
            raise RuntimeError(
                "%s produced an incomplete glyph set (source %d, copy %d)" %
                (method_name, len(source_names), len(candidate_names))
            )

        candidate_masters = [str(v) for v in
                             list(_member_value(candidate, "masters", []) or [])]
        if not candidate_masters:
            candidate_masters = [str(v) for v in
                                 list(_member_value(candidate, "fontLayerOrder", []) or [])]
        if source_masters and candidate_masters != source_masters:
            raise RuntimeError(
                "%s did not preserve masters/order (source=%s, copy=%s)" %
                (method_name, source_masters, candidate_masters)
            )

        # Verify both layer structure and actual master outlines. A matching glyph-name
        # table alone is not proof that FontGate copied the document drawing data.
        if source_names:
            sample_name = sorted(source_names)[0]
            source_glyph = source_package.findName(sample_name)
            candidate_glyph = candidate.findName(sample_name)
            if source_glyph is None or candidate_glyph is None:
                raise RuntimeError("%s lost representative glyph %s" %
                                   (method_name, sample_name))
            source_layers = [str(_member_value(layer, "name", "")) for layer in
                             list(_member_value(source_glyph, "layers", []) or [])]
            candidate_layers = [str(_member_value(layer, "name", "")) for layer in
                                list(_member_value(candidate_glyph, "layers", []) or [])]
            if source_layers and candidate_layers != source_layers:
                raise RuntimeError(
                    "%s did not preserve glyph layers for %s (source=%s, copy=%s)" %
                    (method_name, sample_name, source_layers, candidate_layers)
                )

            if source_masters:
                master_name = source_masters[0]
                geometry_samples = []
                if ".notdef" in source_names:
                    geometry_samples.append(".notdef")
                for candidate_name in sorted(source_names):
                    if candidate_name in geometry_samples:
                        continue
                    source_sample = source_package.findName(candidate_name)
                    source_master_layer = (
                        source_sample.findLayer(master_name) if source_sample else None
                    )
                    source_stats = _layer_geometry_stats(source_master_layer)
                    if source_stats[1] > 0 and len(geometry_samples) < 5:
                        geometry_samples.append(candidate_name)
                    if len(geometry_samples) >= 5:
                        break

                for geometry_name in geometry_samples:
                    source_sample = source_package.findName(geometry_name)
                    copied_sample = candidate.findName(geometry_name)
                    source_master_layer = (
                        source_sample.findLayer(master_name) if source_sample else None
                    )
                    copied_master_layer = (
                        copied_sample.findLayer(master_name) if copied_sample else None
                    )
                    source_stats = _layer_geometry_stats(source_master_layer)
                    copied_stats = _layer_geometry_stats(copied_master_layer)
                    if source_stats != copied_stats:
                        raise RuntimeError(
                            "%s did not preserve master geometry for %s/%s "
                            "(source=%s, copy=%s)" %
                            (method_name, geometry_name, master_name,
                             source_stats, copied_stats)
                        )
        return candidate

    # Preferred: allocate a new editor package, then copy the full package data.
    try:
        _diag_log("assignData: before fl.flPackage()")
        new_package = fl.flPackage()
        _diag_log("assignData: fl.flPackage() returned", type(new_package).__name__ if new_package is not None else "None")
        if new_package is None:
            raise RuntimeError("fl.flPackage() returned None")
        assign_data = getattr(new_package, "assignData", None)
        if not callable(assign_data):
            raise RuntimeError("flPackage.assignData is not available")
        _diag_log("assignData: entering native assignData")
        assign_data(source_package)
        _diag_log("assignData: native assignData returned")
        _diag_log("assignData: before package.update()")
        new_package.update()
        _diag_log("assignData: package.update returned")
        candidate = validate(new_package, "flPackage().assignData(source_package)")
        _diag_log("assignData: candidate validated")
        if return_font_owner:
            # Keep the underlying FontGate font wrapper alive in the caller.
            owner = _member_value(candidate, "fgPackage", None)
            _diag_log("assignData: retaining FontGate owner",
                      type(owner).__name__ if owner is not None else "None")
            return candidate, owner
        return candidate
    except Exception as ex:
        _diag_log("assignData: failed", "%s: %s" % (type(ex).__name__, ex))
        errors.append("flPackage().assignData: %s: %s" %
                      (type(ex).__name__, ex))

    # Fallback: construct a fresh FontGate font using the exact runtime
    # class of CurrentFont(). The fgFont type is not exported as fl.fgFont
    # in every FontLab 9 PythonQt build.
    try:
        _diag_log("copyFrom fallback: resolving runtime FontGate type")
        font_type = type(source_font)
        _diag_log("copyFrom fallback: runtime type", getattr(font_type, "__name__", repr(font_type)))
        _diag_log("copyFrom fallback: constructing new empty font")
        new_font = font_type()
        _diag_log("copyFrom fallback: empty font constructed", type(new_font).__name__ if new_font is not None else "None")
        if new_font is None:
            raise RuntimeError("%s() returned None" % getattr(font_type, "__name__", "fgFont"))

        copy_from = getattr(new_font, "copyFrom", None)
        if not callable(copy_from):
            raise RuntimeError(
                "Runtime FontGate font class %s has no copyFrom(source_font)" %
                getattr(font_type, "__name__", repr(font_type))
            )

        _diag_log("copyFrom fallback: ENTER copyFrom(source_font)")
        copy_from(source_font)
        _diag_log("copyFrom fallback: copyFrom RETURNED")
        try:
            _diag_log("copyFrom fallback: before new_font.update()")
            new_font.update()
            _diag_log("copyFrom fallback: new_font.update returned")
        except Exception:
            pass

        _diag_log("copyFrom fallback: before fl.flPackage(new_font)")
        candidate = fl.flPackage(new_font)
        _diag_log("copyFrom fallback: package wrapper created", type(candidate).__name__ if candidate is not None else "None")
        if candidate is None:
            raise RuntimeError("fl.flPackage(copied FontGate font) returned None")

        # Restore package-level editor metadata not owned by fgFont.
        for field_name in (
            "name", "fontLayerOrder", "axes", "instances", "variationPackages",
            "packageLib", "masterLib", "ascender_value", "descender_value",
            "xHeight_value", "capsHeight_value", "italicAngle_value",
            "underlinePosition_value", "underlineThickness_value",
            "versionMajor", "versionMinor", "weight", "width", "psn", "sgn",
            "tfn", "ffn", "tsn"
        ):
            try:
                value = _member_value(source_package, field_name, None)
                if value is not None:
                    setattr(candidate, field_name, value)
            except Exception:
                pass

        try:
            source_master = str(_member_value(source_package, "master", "") or
                                _member_value(source_package, "defaultMaster", "") or "")
            if source_master:
                candidate.setMaster(source_master)
        except Exception:
            pass

        try:
            candidate.update()
        except Exception:
            pass

        # Restore master names through the FontLab package API: fgFont.copyFrom
        # can leave the new wrapper with its default master name, usually Regular.
        candidate_masters = [str(v) for v in
                             list(_member_value(candidate, "masters", []) or [])]
        if not candidate_masters:
            candidate_masters = [str(v) for v in
                                 list(_member_value(candidate, "fontLayerOrder", []) or [])]

        _diag_log("copyFrom fallback: before master-name reconciliation",
                  "source=%s; copy=%s" % (source_masters, candidate_masters))

        if source_masters and len(candidate_masters) == len(source_masters):
            for copied_name, source_name in zip(candidate_masters, source_masters):
                if copied_name != source_name:
                    rename_master = getattr(candidate, "renameMaster", None)
                    if not callable(rename_master):
                        raise RuntimeError(
                            "FontLab cannot rename copied master %s to %s: "
                            "renameMaster is unavailable." % (copied_name, source_name)
                        )
                    _diag_log("copyFrom fallback: renaming master",
                              "%s -> %s" % (copied_name, source_name))
                    rename_result = rename_master(copied_name, source_name)
                    _diag_log("copyFrom fallback: renameMaster returned", rename_result)
            try:
                candidate.setMaster(source_masters[0])
            except Exception as ex:
                _diag_log("copyFrom fallback: setMaster after rename failed", ex)
            candidate.update()
            candidate_masters = [str(v) for v in
                                 list(_member_value(candidate, "masters", []) or [])]
            if not candidate_masters:
                candidate_masters = [str(v) for v in
                                     list(_member_value(candidate, "fontLayerOrder", []) or [])]
            _diag_log("copyFrom fallback: masters after rename", candidate_masters)
        elif source_masters:
            _diag_log("copyFrom fallback: cannot map masters due to count mismatch",
                      "source=%s; copy=%s" % (source_masters, candidate_masters))

        candidate = validate(
            candidate,
            "type(source_fgFont)().copyFrom(source_fgFont), package metadata"
        )
        if return_font_owner:
            # flPackage(fgFont) does not reliably keep the PythonQt fgFont
            # wrapper alive after this helper returns. Retain the exact object
            # passed to flPackage() for as long as the cloned package is used.
            _diag_log("copyFrom fallback: returning package with retained fgFont owner",
                      type(new_font).__name__)
            return candidate, new_font
        return candidate
    except Exception as ex:
        _diag_log("copyFrom fallback: failed", "%s: %s" % (type(ex).__name__, ex))
        errors.append("runtime fgFont type + copyFrom: %s: %s" %
                      (type(ex).__name__, ex))

    raise RuntimeError(
        "FontLab could not create a valid independent copy for %s. Attempts: %s" %
        (purpose, "; ".join(errors))
    )

def _qt_transform_point(point, transform):
    """Map contour-local coordinates through a Qt-like affine transform."""
    if transform is None:
        return point
    try:
        a = float(_member_value(transform, "m11", 1.0))
        b = float(_member_value(transform, "m12", 0.0))
        c = float(_member_value(transform, "m21", 0.0))
        d = float(_member_value(transform, "m22", 1.0))
        tx = float(_member_value(transform, "dx", 0.0))
        ty = float(_member_value(transform, "dy", 0.0))
        x, y = point
        return (a * x + c * y + tx, b * x + d * y + ty)
    except Exception:
        return point


def _midpoint(a, b):
    return ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)


def _quadratic_as_cubic(p0, q, p1):
    """Convert a quadratic Bezier to an exactly equivalent cubic Bezier."""
    c1 = (p0[0] + (2.0 / 3.0) * (q[0] - p0[0]),
          p0[1] + (2.0 / 3.0) * (q[1] - p0[1]))
    c2 = (p1[0] + (2.0 / 3.0) * (q[0] - p1[0]),
          p1[1] + (2.0 / 3.0) * (q[1] - p1[1]))
    return (p0, c1, c2, p1)


def _contour_nodes_to_segments(native_contour, shape_transform=None):
    """
    Convert native FontLab nodes to StrokeLab L/C segments.

    Native node types:
      on    endpoint
      curve cubic control point
      off   quadratic control point

    TrueType implied on-curve points between consecutive off-curve nodes are
    reconstructed as midpoints. Shape and contour transforms are applied to
    the coordinates before analysis.
    """
    native_nodes = list(native_contour.nodes())
    if not native_nodes:
        return []

    contour_transform = _member_value(native_contour, "transform", None)
    items = []
    for node in native_nodes:
        x = float(_member_value(node, "x", 0.0))
        y = float(_member_value(node, "y", 0.0))
        point = _qt_transform_point((x, y), contour_transform)
        point = _qt_transform_point(point, shape_transform)
        kind = str(_member_value(node, "type", "on")).lower()
        kind = kind.rsplit(".", 1)[-1]
        if kind not in ("on", "curve", "off"):
            raise ValueError("Unsupported FontLab node type: " + kind)
        items.append((kind, point))

    is_closed = bool(_member_value(native_contour, "closed", True))
    on_indices = [i for i, item in enumerate(items) if item[0] == "on"]
    segments = []

    if not on_indices:
        if not is_closed or not all(item[0] == "off" for item in items):
            raise ValueError("Contour has no on-curve nodes and cannot be reconstructed safely.")
        count = len(items)
        if count < 2:
            return []
        for i in range(count):
            prev_pt = items[(i - 1) % count][1]
            control = items[i][1]
            next_pt = items[(i + 1) % count][1]
            p0, p1 = _midpoint(prev_pt, control), _midpoint(control, next_pt)
            segments.append(("C", _quadratic_as_cubic(p0, control, p1)))
        return segments

    pairs = []
    if is_closed:
        for pos, start_index in enumerate(on_indices):
            end_index = on_indices[(pos + 1) % len(on_indices)]
            pairs.append((start_index, end_index, True))
    else:
        for start_index, end_index in zip(on_indices, on_indices[1:]):
            pairs.append((start_index, end_index, False))

    n = len(items)
    for start_index, end_index, wraps in pairs:
        p0 = items[start_index][1]
        p1 = items[end_index][1]
        between = []
        if wraps and start_index == end_index:
            # A closed contour with a single on-curve node.
            idx = (start_index + 1) % n
            while idx != start_index:
                between.append(items[idx])
                idx = (idx + 1) % n
        elif wraps or end_index < start_index:
            idx = (start_index + 1) % n
            while idx != end_index:
                between.append(items[idx])
                idx = (idx + 1) % n
        else:
            between = items[start_index + 1:end_index]

        if not between:
            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-7:
                segments.append(("L", (p0, p1)))
            continue

        kinds = [item[0] for item in between]
        controls = [item[1] for item in between]
        if all(k == "curve" for k in kinds):
            if len(controls) != 2:
                raise ValueError("A cubic segment must have exactly two curve handles.")
            segments.append(("C", (p0, controls[0], controls[1], p1)))
        elif all(k == "off" for k in kinds):
            current = p0
            for ci, control in enumerate(controls):
                if ci + 1 < len(controls):
                    end = _midpoint(control, controls[ci + 1])
                else:
                    end = p1
                segments.append(("C", _quadratic_as_cubic(current, control, end)))
                current = end
        else:
            raise ValueError("Mixed or unsupported handle types inside one contour segment.")

    # The original StrokeLab contour pen closed every source contour. Keep that
    # behavior for an unusual open outline, but never fabricate a zero-length edge.
    if not is_closed and segments:
        first = segments[0][1][0]
        last_seg = segments[-1]
        last = last_seg[1][-1]
        if math.hypot(last[0] - first[0], last[1] - first[1]) > 1e-6:
            segments.append(("L", (last, first)))
    return segments


@dataclass
class RawGlyph:
    name: str
    contours: List[List[Segment]]
    advance: float

    def bbox(self):
        xs, ys = [], []
        for contour in self.contours:
            for _kind, points in contour:
                for point in points:
                    xs.append(point[0])
                    ys.append(point[1])
        if not xs:
            return None
        return (min(xs), min(ys), max(xs), max(ys))


class FontStore:
    """Read-only adapter from the open FontLab font to StrokeLab RawGlyph data."""

    def __init__(self):
        self.font = fl.CurrentFont()
        if self.font is None:
            raise RuntimeError("Open a font in FontLab before launching StrokeLab.")
        self.package = fl.flPackage(self.font)
        self.title = str(_member_value(self.package, "name", "") or "")
        self.path = str(_member_value(self.package, "path", "") or "")
        if not self.title:
            self.title = os.path.basename(self.path) if self.path else "Current Font"
        self.upm = max(1, int(round(float(_member_value(self.package, "upm", 1000.0) or 1000.0))))
        self.ascent = float(_member_value(self.package, "ascender_value", 0.8 * self.upm) or 0.8 * self.upm)
        self.descent = float(_member_value(self.package, "descender_value", -0.2 * self.upm) or -0.2 * self.upm)
        self.display_order = [str(name) for name in self.font.keys()]
        self.char_of = {}
        self.cp_of = {}
        self._cache = {}
        # Lazily-created private copy used only for FontLab's native Remove Overlap action.
        # Keeping it separate guarantees that overlap removal never edits the open source font.
        self._overlap_package = None

        try:
            current_fg = fl.CurrentGlyph()
            current_name = str(_member_value(current_fg, "name", "") or "")
            current_editor = self.package.findName(current_name) if current_name else None
            active_layer = _member_value(current_editor, "activeLayer", None) if current_editor else None
            active_name = str(_member_value(active_layer, "name", "") or "") if active_layer else ""
        except Exception:
            active_name = ""

        masters_data = list(_member_value(self.package, "masters", []) or [])
        if not masters_data:
            masters_data = list(_member_value(self.package, "fontLayerOrder", []) or [])
        masters = [str(v) for v in masters_data]
        master_default = str(_member_value(self.package, "master", "") or
                             _member_value(self.package, "defaultMaster", "") or "")
        if active_name in masters:
            self.layer_name = active_name
        elif master_default in masters:
            self.layer_name = master_default
        elif masters:
            self.layer_name = masters[0]
        else:
            raise RuntimeError("FontLab did not report a master layer for this font.")

        for name in self.display_order:
            try:
                editor_glyph = self.package.findName(name)
                fg_glyph = _member_value(editor_glyph, "fgGlyph", None)
                codes = list(_member_value(fg_glyph, "unicodes", []) or [])
                for code in codes:
                    cp = int(code)
                    if cp > 0 and cp <= 0x10FFFF:
                        self.char_of[name] = chr(cp)
                        self.cp_of[name] = cp
                        break
            except Exception:
                pass

    def describe(self, name):
        ch = self.char_of.get(name)
        if ch:
            return "%s  (U+%04X %s)" % (name, ord(ch), ch)
        return name

    def _native_overlap_glyph(self, name):
        """Return the glyph from a private package clone after native Remove Overlap."""
        if self._overlap_package is None:
            try:
                self._overlap_package = _clone_font_package(
                    self.package, "Remove Overlap"
                )
            except Exception:
                self._overlap_package = None
                raise

        package = self._overlap_package
        try:
            package.setMaster(self.layer_name)
        except Exception as ex:
            raise RuntimeError(
                "FontLab cannot select master %s in the private copy: %s" %
                (self.layer_name, ex)
            )

        glyph = package.findName(name)
        if not glyph:
            raise RuntimeError("Glyph %s is missing from the private overlap copy." % name)

        # "Edit > Edit Across Elements" is exposed as editorAcrossShapes in FL9.
        # Without it Remove Overlap sees only the current element and can leave
        # the other element rows untouched. Enable it for this private-copy
        # operation only, then restore the user's application preference.
        preferences = None
        previous_across_elements = None
        try:
            preferences = fl.flPreferences.instance()
            previous_across_elements = _member_value(
                preferences, "editorAcrossShapes", None
            )
            if previous_across_elements is None:
                raise RuntimeError(
                    "FontLab does not expose editorAcrossShapes; "
                    "cross-element overlap removal cannot be enabled."
                )
            preferences.editorAcrossShapes = True
            # FontLab's action engine; layer mode 0 is the selected/current master.
            package.runActions([glyph], ['{"id":"remove_overlap"}'], 0, False)
        except Exception as ex:
            raise RuntimeError(
                "FontLab native Remove Overlap across elements failed for %s "
                "(master %s): %s" % (name, self.layer_name, ex)
            )
        finally:
            if preferences is not None and previous_across_elements is not None:
                try:
                    preferences.editorAcrossShapes = bool(previous_across_elements)
                except Exception:
                    pass
        return glyph

    def raw(self, name, remove_overlaps=False):
        key = (str(name), bool(remove_overlaps))
        if key not in self._cache:
            self._cache[key] = self._load(str(name), bool(remove_overlaps))
        return self._cache[key]

    def _load(self, name, remove_overlaps=False):
        glyph = (self._native_overlap_glyph(name) if remove_overlaps
                 else self.package.findName(name))
        if not glyph:
            raise ValueError("Glyph not found in current font: " + name)
        layer = glyph.findLayer(self.layer_name)
        if not layer:
            raise ValueError("Glyph %s has no layer named %s." % (name, self.layer_name))
        contours = []
        unsupported_components = []
        shapes = list(_member_value(layer, "shapes", []) or [])
        for shape_index, shape in enumerate(shapes):
            is_component = bool(_member_value(shape, "isComponent", False))
            is_composite = bool(_member_value(shape, "isComposite", False))
            if is_component or is_composite:
                unsupported_components.append(shape_index)
                continue
            shape_transform = _member_value(shape, "transform", None)
            for contour in list(_member_value(shape, "contours", []) or []):
                segments = _contour_nodes_to_segments(contour, shape_transform)
                if segments:
                    contours.append(segments)
        if unsupported_components:
            raise RuntimeError(
                "Glyph %s contains component/composite shapes at indices %s. "
                "This build deliberately does not decompose or edit components; "
                "test with a simple-outline glyph first." %
                (name, ", ".join(str(i) for i in unsupported_components))
            )
        if not contours:
            raise RuntimeError("Glyph %s has no readable closed outline contours." % name)
        advance = float(_member_value(layer, "advanceWidth", _member_value(glyph, "advanceWidth", 0.0)) or 0.0)
        return RawGlyph(name, contours, advance)


PARAM_LABELS = {
    "smooth_deg": "Порог гладкого узла, °",
    "flat_tol": "Допуск прямолинейности кривой",
    "split_extrema": "Разрезать в экстремумах",
    "split_inflections": "Разрезать в точках перегиба",
    "remove_overlaps": "Удалять наложения (штатная операция FontLab)",
    "max_dev": "Максимальное отклонение нормалей, °",
    "disc_slack": "Строгость проверки пустого круга",
    "merge_deg": "Угол склейки дуговых осей, °",
    "line_merge_deg": "Угол склейки прямых осей, °",
    "merge_max_deg": "Максимальный поворот входной дуги, °",
    "merge_first": "Сначала пробовать вход по касательной",
    "link_parts": "Соединять отдельные части буквы",
    "through_exact": "Учитывать естественный выступ угла",
    "cap_stop_corner": "Старый параметр обрезки по углу",
    "cap_terminal": "Доводить прямые оси до торцов",
    "node_merge": "Слияние близких узлов, в толщинах",
    "line_merge_off": "Боковой допуск склейки прямых, в толщинах",
    "gap_factor": "Максимальный разрыв при склейке, в толщинах",
    "blob_ratio": "Порог короткого штриха-пятна",
    "allow_mixed": "Разрешить пары «прямая + дуга»",
    "dot_ratio": "Порог распознавания точек",
    "smooth_joints": "Сглаживать стыки частей оси",
    "snap_deg": "Привязка касательных к H/V, °",
    "join_axes": "Соединять оси в общую ось",
    "ext_factor": "Продление оси к стыку, в толщинах",
    "min_support": "Минимум вогнутых углов-опор",
    "term_factor": "Порог распознавания торца",
    "cap_factor": "Достраивать свободный конец до торца",
    "thin_ratio": "Толщина тонкого начертания, доля",
    "arm_continue": "Продолжать чашу дугой в стойку",
    "arm_angle": "Угол входа дуги в стойку, °",
    "through_gap": "Максимальный разрыв сквозного X, в толщинах",
    "through_deg": "Угол сквозного X, °",
    "medial_joints": "Стыки по середине контура",
    "fair_axes": "Выравнивать кривизну осей у стыков",
    "fair_tol": "Максимальный сдвиг при выравнивании",
    "fair_len": "Длина выравнивания, в толщинах",
}
PARAM_LIMITS = {
    "smooth_deg": (0, 180), "flat_tol": (0, 100), "max_dev": (0, 90),
    "disc_slack": (0, 3), "merge_deg": (0, 180), "line_merge_deg": (0, 90),
    "merge_max_deg": (0, 180), "node_merge": (0, 5), "line_merge_off": (0, 5),
    "gap_factor": (0, 30), "blob_ratio": (0, 10), "dot_ratio": (0, 10),
    "snap_deg": (0, 90), "ext_factor": (0, 10), "min_support": (0, 20),
    "term_factor": (0, 5), "cap_factor": (0, 10), "thin_ratio": (0.05, 1.0),
    "arm_angle": (0, 90), "through_gap": (0, 20), "through_deg": (0, 90),
    "fair_tol": (0, 0.5), "fair_len": (0.1, 10),
}


def _new_native_node(point, node_type):
    """Create an flNode through the scalar overload, avoiding Qt wrapper mismatches."""
    x, y = float(point[0]), float(point[1])
    try:
        return fl.flNode(x, y, nodeType=node_type)
    except Exception as scalar_error:
        # Fallback to the QPointF overload documented by FontLab.
        try:
            return fl.flNode(QtCore.QPointF(x, y), nodeType=node_type)
        except Exception as point_error:
            raise RuntimeError(
                "Cannot create FontLab node type=%s at (%.3f, %.3f). "
                "Scalar overload: %s; QPointF overload: %s" %
                (node_type, x, y, scalar_error, point_error)
            )


def _native_nodes_from_segments(segments, closed):
    """Create an ordered native node sequence from L/C segments."""
    if not segments:
        return []
    first = segments[0][1][0]
    nodes = [_new_native_node(first, "on")]
    for kind, points in segments:
        if kind == "L":
            endpoint = points[1]
            nodes.append(_new_native_node(endpoint, "on"))
        else:
            p1, p2, endpoint = points[1], points[2], points[3]
            nodes.append(_new_native_node(p1, "curve"))
            nodes.append(_new_native_node(p2, "curve"))
            nodes.append(_new_native_node(endpoint, "on"))
    if closed and len(nodes) > 1:
        last = nodes[-1]
        if str(_member_value(last, "type", "on")).lower().endswith("on"):
            lx = float(_member_value(last, "x", 0.0))
            ly = float(_member_value(last, "y", 0.0))
            if math.hypot(lx - first[0], ly - first[1]) < 1e-5:
                nodes.pop()
    return nodes

def _segments_path(contours, close=True):
    path = QtGui.QPainterPath()
    for segments in contours:
        if not segments:
            continue
        start = segments[0][1][0]
        path.moveTo(float(start[0]), float(start[1]))
        for kind, points in segments:
            if kind == "L":
                path.lineTo(float(points[1][0]), float(points[1][1]))
            else:
                path.cubicTo(float(points[1][0]), float(points[1][1]),
                             float(points[2][0]), float(points[2][1]),
                             float(points[3][0]), float(points[3][1]))
        if close:
            path.closeSubpath()
    return path


class StrokeLabPreview(QtGui.QWidget):
    """Small independent preview; drawing only reads cached geometry."""
    def __init__(self, parent=None):
        super(StrokeLabPreview, self).__init__(parent)
        self.setMinimumSize(420, 300)
        self.raw = None
        self.analysis = None
        self.predicted = []
        self.axes = []

    def set_data(self, raw, analysis, predicted, axes):
        self.raw, self.analysis = raw, analysis
        self.predicted = predicted or []
        self.axes = axes or []
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        except Exception:
            pass
        painter.fillRect(_member_value(self, "rect"), QtGui.QColor(250, 250, 250))
        if self.raw is None:
            painter.setPen(QtGui.QColor(110, 110, 110))
            painter.drawText(_member_value(self, "rect"), QtCore.Qt.AlignCenter, "Выберите глиф и нажмите «Анализировать».")
            painter.end()
            return
        bbox = self.raw.bbox()
        if not bbox:
            painter.end()
            return
        x0, y0, x1, y1 = bbox
        w = max(1.0, x1 - x0)
        h = max(1.0, y1 - y0)
        # Fit both large and small glyphs into the preview viewport.
        view_w = max(1.0, float(_member_value(self, "width", 420)) - 36.0)
        view_h = max(1.0, float(_member_value(self, "height", 300)) - 36.0)
        sx = view_w / w
        sy = view_h / h
        scale = max(0.001, min(sx, sy, 32.0))
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        painter.save()
        painter.translate(_member_value(self, "width", 420) * 0.5, _member_value(self, "height", 300) * 0.5)
        painter.scale(scale, -scale)
        painter.translate(-cx, -cy)

        original_path = _segments_path(self.raw.contours, True)
        painter.fillPath(original_path, QtGui.QColor(225, 226, 230))
        try:
            painter.setBrush(QtCore.Qt.NoBrush)
        except Exception:
            pass
        painter.setPen(QtGui.QPen(QtGui.QColor(35, 37, 42), 1.4 / scale))
        painter.drawPath(original_path)

        if self.predicted:
            thin_path = _segments_path(self.predicted, True)
            painter.fillPath(thin_path, QtGui.QColor(45, 112, 220, 82))
            painter.setPen(QtGui.QPen(QtGui.QColor(35, 92, 195), 0.9 / scale))
            painter.drawPath(thin_path)

        if self.axes:
            axis_path = _segments_path(self.axes, False)
            painter.setPen(QtGui.QPen(QtGui.QColor(160, 35, 145), 2.0 / scale))
            painter.drawPath(axis_path)
        painter.restore()
        painter.end()


class StrokeLabDialog(QtGui.QDialog):
    """Resizable modeless StrokeLab window with standard minimize/maximize controls."""
    def __init__(self):
        parent = None
        try:
            parent = fl.MainWindow()
        except Exception:
            pass
        super(StrokeLabDialog, self).__init__(parent)
        self.store = FontStore()
        self.profiles = {"straight": Params(), "curved": Params()}
        self.profiles["straight"].remove_overlaps = False
        self.profiles["curved"].remove_overlaps = False
        self.analysis = None
        self.raw = None
        self.current_name = ""
        self.predicted = []
        self.axes = []
        self.param_widgets = {}
        self._signal_callbacks = []
        self._batch_running = False
        self._batch_cancel_requested = False
        self.setWindowTitle("StrokeLab — FontLab 9 — build " + BUILD_ID)
        self.setWindowFlags(
            QtCore.Qt.Window |
            QtCore.Qt.WindowMinimizeButtonHint |
            QtCore.Qt.WindowMaximizeButtonHint |
            QtCore.Qt.WindowCloseButtonHint
        )
        self.setSizeGripEnabled(True)
        self.setMinimumSize(680, 480)
        self.resize(1000, 780)

        root = QtGui.QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        font_info = QtGui.QLabel(
            "%s    |    UPM %d    |    исходный слой: %s    |    глифов: %d" %
            (self.store.title, self.store.upm, self.store.layer_name, len(self.store.display_order))
        )
        root.addWidget(font_info)

        # The left/right split is resizable by the user. A 3:2 stretch ratio
        # gives the glyph preview roughly 60% and the controls roughly 40%.
        splitter = QtGui.QSplitter(QtCore.Qt.Horizontal)
        try:
            splitter.setChildrenCollapsible(False)
            splitter.setHandleWidth(6)
        except Exception:
            pass
        root.addWidget(splitter, 1)
        self.main_splitter = splitter

        # LEFT: glyph selector and clean original-outline preview.
        preview_panel = QtGui.QWidget()
        preview_layout = QtGui.QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(2, 2, 6, 2)
        preview_layout.setSpacing(6)

        glyph_row = QtGui.QHBoxLayout()
        glyph_row.addWidget(QtGui.QLabel("Глиф:"))
        self.glyph_combo = QtGui.QComboBox()
        self.glyph_combo.addItems(self.store.display_order)
        glyph_row.addWidget(self.glyph_combo, 1)
        preview_layout.addLayout(glyph_row)

        current_fg = fl.CurrentGlyph()
        current_name = str(_member_value(current_fg, "name", "") or "")
        if current_name in self.store.display_order:
            self.glyph_combo.setCurrentIndex(self.store.display_order.index(current_name))

        self.preview = StrokeLabPreview(preview_panel)
        self.preview.setMinimumSize(280, 240)
        preview_layout.addWidget(self.preview, 1)
        splitter.addWidget(preview_panel)

        # RIGHT: settings, actions and diagnostics inside a scrollable column.
        controls_scroll = QtGui.QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setMinimumWidth(270)
        controls_panel = QtGui.QWidget()
        controls_layout = QtGui.QVBoxLayout(controls_panel)
        controls_layout.setContentsMargins(6, 2, 2, 2)
        controls_layout.setSpacing(6)

        self.param_tabs = QtGui.QTabWidget()
        self.param_tabs.addTab(self._build_profile_page("straight"), "Прямые")
        self.param_tabs.addTab(self._build_profile_page("curved"), "Кривые")
        controls_layout.addWidget(self.param_tabs, 1)

        self.analyze_button = QtGui.QPushButton("Анализировать")
        self.thin_button = QtGui.QPushButton("Создать слой StrokeLab Thin")
        self.axes_button = QtGui.QPushButton("Создать слой StrokeLab Axes")
        self.close_button = QtGui.QPushButton("Закрыть")
        controls_layout.addWidget(self.analyze_button)
        controls_layout.addWidget(self.thin_button)
        controls_layout.addWidget(self.axes_button)

        self.all_thin_button = QtGui.QPushButton("Thin — весь шрифт")
        self.all_axes_button = QtGui.QPushButton("Axes — весь шрифт")
        controls_layout.addWidget(self.all_thin_button)
        controls_layout.addWidget(self.all_axes_button)

        self.new_font_thin_button = QtGui.QPushButton("Новый шрифт — Thin")
        self.new_font_axes_button = QtGui.QPushButton("Новый шрифт — Axes")
        controls_layout.addWidget(self.new_font_thin_button)
        controls_layout.addWidget(self.new_font_axes_button)

        self.batch_status = QtGui.QLabel("Пакетная обработка не запущена.")
        self.batch_status.setWordWrap(True)
        controls_layout.addWidget(self.batch_status)

        self.batch_progress = QtGui.QProgressBar()
        self.batch_progress.setRange(0, 1)
        self.batch_progress.setValue(0)
        self.batch_progress.setTextVisible(True)
        controls_layout.addWidget(self.batch_progress)

        self.cancel_batch_button = QtGui.QPushButton("Остановить обработку")
        self.cancel_batch_button.setEnabled(False)
        controls_layout.addWidget(self.cancel_batch_button)

        self.info = QtGui.QPlainTextEdit()
        self.info.setReadOnly(True)
        self.info.setMinimumHeight(90)
        self.info.setMaximumHeight(190)
        controls_layout.addWidget(self.info)
        controls_layout.addWidget(self.close_button)

        controls_scroll.setWidget(controls_panel)
        splitter.addWidget(controls_scroll)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        try:
            splitter.setSizes([600, 400])
        except Exception:
            pass

        button_connections = [
            (self.glyph_combo, "currentIndexChanged", self.preview_current_glyph, "Выбор глифа"),
            (self.analyze_button, "clicked", self.analyze_current, "Анализировать"),
            (self.thin_button, "clicked", self.create_thin_layer, "Создать слой StrokeLab Thin"),
            (self.axes_button, "clicked", self.create_axes_layer, "Создать слой StrokeLab Axes"),
            (self.all_thin_button, "clicked", self.create_all_thin_layers, "Thin — весь шрифт"),
            (self.all_axes_button, "clicked", self.create_all_axes_layers, "Axes — весь шрифт"),
            (self.new_font_thin_button, "clicked", self.create_new_font_thin, "Новый шрифт — Thin"),
            (self.new_font_axes_button, "clicked", self.create_new_font_axes, "Новый шрифт — Axes"),
            (self.cancel_batch_button, "clicked", self.request_batch_cancel, "Остановить обработку"),
            (self.close_button, "clicked", self.close, "Закрыть"),
        ]
        connection_errors = []
        connected_count = 0
        for widget, signal, callback, label in button_connections:
            ok, detail = self._connect(widget, signal, callback, label)
            if ok:
                connected_count += 1
            else:
                connection_errors.append(label + ": " + detail)

        startup_text = (
            "StrokeLab использует геометрию открытого шрифта FontLab.\n"
            "Исходный мастер не изменяется. Результаты записываются в отдельные слои.\n"
            "Составные глифы в этой первой сборке пропускаются с диагностикой.\n"
            "Сборка: %s. Подключено элементов интерфейса: %d из %d." % (BUILD_ID, connected_count, len(button_connections))
        )
        if connection_errors:
            startup_text += "\nОшибки подключения сигналов:\n" + "\n".join(connection_errors)
        self.info.setPlainText(startup_text)
        self.preview_current_glyph()

    def _connect(self, widget, signal, callback, label):
        """Connect a PythonQt signal and verify that a connection was made."""
        errors = []
        signal_name = str(signal).split("(")[0]

        def guarded_slot(*args):
            try:
                return callback()
            except Exception:
                import traceback
                self.info.setPlainText(
                    "Ошибка обработчика «%s»:\n%s" %
                    (label, traceback.format_exc())
                )
                return None

        # Prefer the bound-signal API exposed by Qt/PythonQt.
        try:
            signal_object = getattr(widget, signal_name)
            signal_object.connect(guarded_slot)
            self._signal_callbacks.append(guarded_slot)
            return True, "bound signal"
        except Exception as ex:
            errors.append("bound signal: %s" % ex)

        # Fall back to Qt's string-based API. QPushButton exposes clicked(bool).
        signatures = ["clicked(bool)", "clicked()"] if signal_name == "clicked" else [str(signal)]
        for signature in signatures:
            try:
                connected = QtCore.QObject.connect(
                    widget, QtCore.SIGNAL(signature), guarded_slot
                )
                if connected is not False:
                    self._signal_callbacks.append(guarded_slot)
                    return True, signature
                errors.append("%s returned False" % signature)
            except Exception as ex:
                errors.append("%s: %s" % (signature, ex))

        return False, "; ".join(errors)

    def _build_profile_page(self, profile_key):
        page = QtGui.QWidget()
        page_layout = QtGui.QVBoxLayout(page)
        scroll = QtGui.QScrollArea()
        scroll.setWidgetResizable(True)
        form_widget = QtGui.QWidget()
        form = QtGui.QFormLayout(form_widget)
        prm = self.profiles[profile_key]

        for item in fields(Params):
            name = item.name
            default = getattr(prm, name)
            label = PARAM_LABELS.get(name, name)
            if isinstance(default, bool):
                widget = QtGui.QCheckBox()
                widget.setChecked(bool(default))
                form.addRow(label, widget)
            elif isinstance(default, int):
                widget = QtGui.QSpinBox()
                lo, hi = PARAM_LIMITS.get(name, (0, 100))
                widget.setRange(int(lo), int(hi))
                widget.setValue(int(default))
                form.addRow(label, widget)
            else:
                widget = QtGui.QDoubleSpinBox()
                lo, hi = PARAM_LIMITS.get(name, (0.0, max(10.0, float(default) * 5.0 + 1.0)))
                widget.setRange(float(lo), float(hi))
                widget.setDecimals(3)
                widget.setSingleStep(0.05 if float(default) < 1.0 else 0.5)
                widget.setValue(float(default))
                form.addRow(label, widget)
            if name == "remove_overlaps":
                widget.setEnabled(True)
                widget.setToolTip(
                    "Использует Remove Overlap со включённым Edit Across Elements "
                    "во временной копии документа. Операция обрабатывает отдельные "
                    "контурные элементы в выбранном мастере; исходный шрифт не изменяется."
                )
            self.param_widgets[(profile_key, name)] = widget

        scroll.setWidget(form_widget)
        page_layout.addWidget(scroll)
        return page

    def _save_profile_values(self):
        """Commit visible Qt editor text, then copy every control into its profile."""
        saved_profiles = {}
        for key, prm in self.profiles.items():
            saved_values = {}
            for item in fields(Params):
                name = item.name
                widget = self.param_widgets.get((key, name))
                if widget is None:
                    continue

                # QAbstractSpinBox may still hold uncommitted text in its line edit.
                # Interpret it explicitly before reading value(), especially when the
                # user clicks Analyze immediately after typing a new thickness value.
                try:
                    interpret_text = getattr(widget, "interpretText", None)
                    if callable(interpret_text):
                        interpret_text()
                except Exception:
                    pass

                current = getattr(prm, name)
                if isinstance(current, bool):
                    value = bool(_member_value(widget, "isChecked", False))
                elif isinstance(current, int):
                    value = int(_member_value(widget, "value", current))
                else:
                    value = float(_member_value(widget, "value", current))
                    if not math.isfinite(value):
                        value = float(current)

                setattr(prm, name, value)
                saved_values[name] = value

            saved_profiles[key] = saved_values

        self._last_saved_profile_values = saved_profiles
        return saved_profiles

    def _glyph_name(self):
        return str(_member_value(self.glyph_combo, "currentText", "") or "")

    def preview_current_glyph(self):
        """Show only the original glyph outline until the user runs analysis."""
        name = self._glyph_name()
        if not name:
            self.raw = None
            self.analysis = None
            self.current_name = ""
            self.predicted = []
            self.axes = []
            self.preview.set_data(None, None, [], [])
            return

        try:
            raw = self.store.raw(name, False)
            self.raw = raw
            self.analysis = None
            self.current_name = name
            self.predicted = []
            self.axes = []
            self.preview.set_data(raw, None, [], [])
            self.info.setPlainText(
                "%s\nИсходный контур без осей. Нажмите «Анализировать», "
                "чтобы построить оси и предсказанный тонкий контур.\n"
                "Сборка: %s." %
                (self.store.describe(name), BUILD_ID)
            )
        except Exception as ex:
            self.raw = None
            self.analysis = None
            self.current_name = name
            self.predicted = []
            self.axes = []
            self.preview.set_data(None, None, [], [])
            self.info.setPlainText(
                "Не удалось показать глиф %s:\n%s: %s" %
                (name, type(ex).__name__, ex)
            )

    def _analyze_glyph(self, name):
        """Analyze raw geometry, then repeat on native overlap-cleaned geometry if enabled."""
        raw = self.store.raw(name, False)
        result = analyze(raw, self.store.upm, self.profiles)
        initial_profile = self.profiles[result.glyph_class]
        if bool(initial_profile.remove_overlaps):
            raw = self.store.raw(name, True)
            result = analyze(raw, self.store.upm, self.profiles)
        return raw, result

    def analyze_current(self):
        try:
            self._save_profile_values()
            name = self._glyph_name()
            raw, result = self._analyze_glyph(name)
            active_profile = self.profiles[result.glyph_class]
            _diag_log(
                "analysis profile",
                "glyph=%s; profile=%s; thin_ratio=%.4f; max_dev=%.2f; "
                "disc_slack=%.3f; node_merge=%.3f; line_merge_off=%.3f; "
                "gap_factor=%.3f" % (
                    name, result.glyph_class, active_profile.thin_ratio,
                    active_profile.max_dev, active_profile.disc_slack,
                    active_profile.node_merge, active_profile.line_merge_off,
                    active_profile.gap_factor
                )
            )
            options = ExportOptions(mode="thin", thin_ratio=active_profile.thin_ratio,
                                    use_pathops=False)
            predicted = glyph_contours(result, options)
            axes = glyph_centerline_paths(result)
            self.raw, self.analysis = raw, result
            self.current_name = name
            self.predicted, self.axes = predicted, axes
            self.preview.set_data(raw, result, predicted, axes)
            counts = result.counts()
            lines = [
                self.store.describe(name),
                "Класс: %s; применён профиль: %s" %
                ("только прямые" if result.glyph_class == "straight" else "есть кривые", result.glyph_class),
                "Измеренная средняя толщина штриха: %.1f ед.; тонкое начертание: %.1f%% (≈ %.1f ед.)" %
                (result.mean_w, active_profile.thin_ratio * 100.0,
                 result.mean_w * active_profile.thin_ratio),
                "Контуров: %d; рёбер: %d (прямых %d, кривых %d)" %
                (counts["contours"], counts["edges"], counts["lines"], counts["curves"]),
                "Выпуклых углов: %d; вогнутых: %d; перегибов: %d" %
                (counts["convex"], counts["concave"], counts["inflection"]),
                "Штрихов: %d (прямых %d, дуг %d); пятен: %d; точек: %d" %
                (counts["s_line"] + counts["s_arc"], counts["s_line"], counts["s_arc"],
                 counts["s_blob"], counts["s_dot"]),
                "Соединения: T %d, L %d, Y %d, X %d, G1 %d; свободных концов: %d" %
                (counts["j_T"], counts["j_L"], counts["j_Y"], counts["j_X"], counts["j_G1"], counts["open_ends"]),
                "Проверка предсказания: совпадение %.1f%%; лишнее %.1f%%" %
                (result.scores.get("cover", 0.0) * 100.0, result.scores.get("over", 0.0) * 100.0),
            ]
            if result.stroke_error:
                lines.append("Ошибка поиска штрихов: " + result.stroke_error)
            if result.skeleton_error:
                lines.append("Ошибка соединения осей: " + result.skeleton_error)
            if not predicted:
                lines.append("Предсказанный тонкий контур не построен: найдено недостаточно осей.")
            self.info.setPlainText("\n".join(lines))
            return True
        except Exception as ex:
            self.analysis = None
            self.raw = None
            self.preview.set_data(None, None, [], [])
            self.info.setPlainText("Ошибка анализа %s:\n%s: %s" %
                                   (self._glyph_name(), type(ex).__name__, ex))
            return False

    def _ask_overwrite(self, layer_name, shape_count):
        if shape_count <= 0:
            return True
        try:
            answer = QtGui.QMessageBox.question(
                self, "Перезаписать слой?",
                "Слой «%s» уже содержит %d фигур. Заменить его содержимое?" %
                (layer_name, shape_count),
                QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
                QtGui.QMessageBox.No
            )
            return answer == QtGui.QMessageBox.Yes
        except Exception:
            self.info.setPlainText("Не удалось показать подтверждение перезаписи; слой не изменён.")
            return False

    def _write_layer(self, layer_name, segment_paths, closed, title, ask_overwrite=True, activate=True, save_profile_values=True, report=True):
        if not self.analysis or not self.current_name:
            if not self.analyze_current():
                return
        if save_profile_values:
            self._save_profile_values()
        package = self.store.package
        glyph = package.findName(self.current_name)
        if not glyph:
            raise RuntimeError("Target glyph disappeared from the current font.")
        layer = glyph.findLayer(layer_name)
        if layer and bool(_member_value(layer, "isMasterLayer", False)):
            raise RuntimeError("Refusing to overwrite a master layer.")
        existing_shapes = list(_member_value(layer, "shapes", []) or []) if layer else []
        if layer and bool(_member_value(layer, "isLocked", False)):
            raise RuntimeError("Output layer is locked. Unlock it in FontLab first.")
        if ask_overwrite and not self._ask_overwrite(layer_name, len(existing_shapes)):
            return False

        before = False
        try:
            fl.flItems.notifyChangesApplied(title, [glyph])
            before = True
            if layer is None:
                layer = glyph.findLayerCreate(layer_name)
            if not layer:
                raise RuntimeError("FontLab could not create output layer: " + layer_name)
            if bool(_member_value(layer, "isLocked", False)):
                raise RuntimeError("Output layer is locked.")
            for old_shape in list(_member_value(layer, "shapes", []) or []):
                layer.removeShape(old_shape)

            source_layer = glyph.findLayer(self.store.layer_name)
            if source_layer:
                try:
                    layer.advanceWidth = float(_member_value(source_layer, "advanceWidth", 0.0))
                except Exception:
                    pass

            created_shapes = 0
            skipped_paths = 0
            input_segments = 0
            input_nodes = 0
            # One FontLab element (flShape) can own several independent contours.
            # Keep all generated paths for this glyph inside one element so the
            # Elements panel does not split one glyph result into many rows.
            native_shape = fl.flShape()
            attached_contours = 0
            for path_index, segments in enumerate(segment_paths):
                input_segments += len(segments or [])
                nodes = _native_nodes_from_segments(segments, closed)
                input_nodes += len(nodes)
                if len(nodes) < (3 if closed else 2):
                    skipped_paths += 1
                    continue

                # Build contours incrementally. This avoids PythonQt selecting
                # the list(QPointF) overload for a Python list of flNode objects.
                native_contour = fl.flContour()
                for node_index, native_node in enumerate(nodes):
                    try:
                        native_contour.add(native_node)
                    except Exception as add_error:
                        raise RuntimeError(
                            "Cannot append node %d/%d to native contour: %s" %
                            (node_index + 1, len(nodes), add_error)
                        )
                native_contour.closed = bool(closed)
                contour_nodes_count = int(_member_value(native_contour, "nodesCount", 0) or 0)
                if contour_nodes_count != len(nodes):
                    raise RuntimeError(
                        "Native contour node count mismatch: expected %d, got %d." %
                        (len(nodes), contour_nodes_count)
                    )

                # Append each path as another contour of the same native element.
                contours_before = int(_member_value(native_shape, "contoursCount", 0) or 0)
                try:
                    native_shape.addContour(native_contour, False, True)
                except Exception as add_error:
                    raise RuntimeError(
                        "Cannot attach contour %d to the shared FontLab element: %s" %
                        (path_index + 1, add_error)
                    )
                contours_after = int(_member_value(native_shape, "contoursCount", 0) or 0)
                if contours_after <= contours_before:
                    raise RuntimeError(
                        "FontLab did not attach contour %d to the shared element "
                        "(nodes=%d, closed=%s)." %
                        (path_index + 1, len(nodes), bool(closed))
                    )
                attached_contours += 1

            overlap_applied = False
            if attached_contours:
                layer.addShape(native_shape)
                created_shapes = 1

                # Match the user's Ctrl+F10 (Contour > Remove Overlap) step.
                # Run only after every Thin contour has been attached to the
                # single output element.
                if closed and layer_name == "StrokeLab Thin":
                    previous_active_layer = _member_value(glyph, "activeLayer", None)
                    try:
                        glyph.activeLayer = layer
                        package.runActions(
                            [glyph], ['{"id":"remove_overlap"}'], 0, True
                        )
                        overlap_applied = True
                    except Exception as overlap_error:
                        raise RuntimeError(
                            "Thin element was created, but FontLab Remove Overlap "
                            "(Ctrl+F10) failed: %s" % overlap_error
                        )
                    finally:
                        if not activate and previous_active_layer is not None:
                            try:
                                glyph.activeLayer = previous_active_layer
                            except Exception:
                                pass

            readback = list(_member_value(layer, "shapes", []) or [])
            if len(readback) != created_shapes:
                raise RuntimeError(
                    "FontLab readback mismatch: created %d shapes, found %d." %
                    (created_shapes, len(readback))
                )

            readback_contours = 0
            readback_nodes = 0
            for shape in readback:
                readback_contours += int(_member_value(shape, "contoursCount", 0) or 0)
                shape_contours = list(_member_value(shape, "contours", []) or [])
                for contour in shape_contours:
                    contour_nodes = list(_member_value(contour, "nodes", []) or [])
                    readback_nodes += len(contour_nodes)

            if created_shapes <= 0 or readback_contours <= 0 or readback_nodes <= 0:
                raise RuntimeError(
                    "Output layer is empty after FontLab readback: input_paths=%d, "
                    "segments=%d, nodes=%d, shapes=%d, contours=%d, readback_nodes=%d, "
                    "skipped_paths=%d. No usable geometry was attached." %
                    (len(segment_paths), input_segments, input_nodes, created_shapes,
                     readback_contours, readback_nodes, skipped_paths)
                )

            # Make the newly populated layer immediately visible in the editor.
            try:
                layer.isVisible = True
            except Exception:
                pass
            if activate:
                try:
                    glyph.activeLayer = layer
                except Exception:
                    pass
            try:
                fl.Update(glyph)
            except Exception:
                pass
            if report:
                self.info.setPlainText(
                    "%s\nГлиф: %s\nСлой: %s (активирован)\nПутей на входе: %d\n"
                    "Сегментов: %d; узлов: %d\nЭлементов: %d; контуров: %d; узлов после чтения: %d\n"
                    "Remove Overlap (Ctrl+F10): %s\n"
                    "Пропущено путей: %d\nИсходный слой «%s» не изменялся.\n"
                    "Проверьте результат и Undo/Redo в FontLab." %
                    (title, self.current_name, layer_name, len(segment_paths), input_segments,
                     input_nodes, created_shapes, readback_contours, readback_nodes,
                     ("выполнен" if overlap_applied else "не применялся"),
                     skipped_paths, self.store.layer_name)
                )
        finally:
            if before:
                try:
                    fl.flItems.notifyChangesApplied(title, [layer, glyph] if layer else [glyph])
                except Exception as notify_error:
                    self.info.setPlainText(
                        "Изменение могло быть частично применено. Ошибка уведомления истории: %s" %
                        notify_error
                    )
        return True

    def _confirm_batch_overwrite(self, layer_name):
        """Ask once before replacing generated layers across the whole font."""
        existing = 0
        for name in self.store.display_order:
            try:
                glyph = self.store.package.findName(name)
                layer = glyph.findLayer(layer_name) if glyph else None
                if layer and list(_member_value(layer, "shapes", []) or []):
                    existing += 1
            except Exception:
                continue
        if existing <= 0:
            return True
        try:
            answer = QtGui.QMessageBox.question(
                self, "Перезаписать результаты?",
                "Слой «%s» уже содержит фигуры у %d глифов. "
                "Заменить их во всём шрифте?" % (layer_name, existing),
                QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
                QtGui.QMessageBox.No
            )
            return answer == QtGui.QMessageBox.Yes
        except Exception:
            self.info.setPlainText(
                "Не удалось показать подтверждение пакетной перезаписи. Ничего не изменено."
            )
            return False

    def _process_events(self):
        try:
            QtGui.QApplication.processEvents()
        except Exception:
            try:
                QtCore.QCoreApplication.processEvents()
            except Exception:
                pass

    def _set_batch_controls(self, running):
        controls = [
            self.glyph_combo, self.param_tabs,
            self.analyze_button, self.thin_button, self.axes_button,
            self.all_thin_button, self.all_axes_button,
            self.new_font_thin_button, self.new_font_axes_button
        ]
        for widget in controls:
            try:
                widget.setEnabled(not running)
            except Exception:
                pass
        try:
            self.close_button.setEnabled(not running)
            self.cancel_batch_button.setEnabled(running)
        except Exception:
            pass
        self._batch_running = bool(running)

    def _set_batch_progress(self, value, total, status):
        try:
            self.batch_progress.setRange(0, max(1, int(total)))
            self.batch_progress.setValue(max(0, min(int(value), max(1, int(total)))))
        except Exception:
            pass
        try:
            self.batch_status.setText(str(status))
        except Exception:
            pass
        self._process_events()

    def request_batch_cancel(self):
        if not self._batch_running:
            return
        self._batch_cancel_requested = True
        try:
            self.batch_status.setText(
                "Остановка запрошена. Текущий глиф будет завершён, затем обработка остановится."
            )
        except Exception:
            pass

    def _create_layers_for_all_glyphs(self, mode):
        """Generate Thin or Axes layers for every supported glyph in the selected master."""
        self._save_profile_values()
        if mode == "thin":
            layer_name = "StrokeLab Thin"
            title = "StrokeLab: пакетное создание Thin"
            closed = True
        else:
            layer_name = "StrokeLab Axes"
            title = "StrokeLab: пакетное создание Axes"
            closed = False

        names = list(self.store.display_order)
        if not names:
            self.info.setPlainText("FontLab не вернул список глифов.")
            return
        if not self._confirm_batch_overwrite(layer_name):
            self.info.setPlainText("Пакетная обработка отменена; существующие слои не изменены.")
            self.batch_status.setText("Отменено до начала обработки.")
            return

        old_state = (
            self.raw, self.analysis, self.current_name,
            list(self.predicted), list(self.axes)
        )
        done = 0
        no_geometry = 0
        skipped = 0
        failed = []
        processed = 0
        total = len(names)
        started = time.perf_counter()
        cancelled = False

        self._batch_cancel_requested = False
        self._set_batch_controls(True)
        self._set_batch_progress(
            0, total, "Подготовка: 0 / %d глифов" % total
        )
        self.info.setPlainText(
            "%s\nИсходный мастер: %s\nОбработка запущена." %
            (title, self.store.layer_name)
        )

        try:
            for index, name in enumerate(names):
                if self._batch_cancel_requested:
                    cancelled = True
                    break

                self._set_batch_progress(
                    index, total,
                    "Глиф %d / %d — %s: анализ" % (index + 1, total, name)
                )
                raw = None
                result = None
                paths = None
                try:
                    raw, result = self._analyze_glyph(name)

                    self._set_batch_progress(
                        index, total,
                        "Глиф %d / %d — %s: построение геометрии" %
                        (index + 1, total, name)
                    )
                    if mode == "thin":
                        prm = self.profiles[result.glyph_class]
                        paths = glyph_contours(
                            result,
                            ExportOptions(mode="thin", thin_ratio=prm.thin_ratio,
                                          use_pathops=False)
                        )
                    else:
                        paths = glyph_centerline_paths(result)

                    if not paths:
                        no_geometry += 1
                    else:
                        self.raw = raw
                        self.analysis = result
                        self.current_name = name

                        self._set_batch_progress(
                            index, total,
                            "Глиф %d / %d — %s: запись слоя" % (index + 1, total, name)
                        )
                        written = self._write_layer(
                            layer_name, paths, closed, title,
                            ask_overwrite=False, activate=False,
                            save_profile_values=False, report=False
                        )
                        if written:
                            done += 1
                        else:
                            skipped += 1
                    processed += 1

                except Exception as ex:
                    failed.append("%s: %s: %s" % (name, type(ex).__name__, ex))
                    processed += 1
                finally:
                    # FontStore.raw() caches each glyph. Release it after this
                    # iteration so a long font-wide run does not retain the
                    # complete font's outlines in Python memory.
                    try:
                        self.store._cache.pop((str(name), False), None)
                        self.store._cache.pop((str(name), True), None)
                    except Exception:
                        pass
                    raw = None
                    result = None
                    paths = None
                    self.raw = None
                    self.analysis = None
                    self.current_name = ""
                    self.predicted = []
                    self.axes = []

                self._set_batch_progress(
                    processed, total,
                    "Обработано %d / %d — готово: %d, без геометрии: %d, ошибок: %d" %
                    (processed, total, done, no_geometry, len(failed))
                )
                if processed % 12 == 0:
                    gc.collect()

                if self._batch_cancel_requested:
                    cancelled = True
                    break

        finally:
            self.raw, self.analysis, self.current_name = old_state[0], old_state[1], old_state[2]
            self.predicted, self.axes = old_state[3], old_state[4]
            self.preview.set_data(self.raw, self.analysis, self.predicted, self.axes)
            self._set_batch_controls(False)
            gc.collect()

        elapsed = max(0.0, time.perf_counter() - started)
        minutes = int(elapsed // 60)
        seconds = int(elapsed % 60)
        summary = [
            title,
            "Исходный мастер: %s" % self.store.layer_name,
            "Всего глифов: %d" % total,
            "Обработано: %d" % processed,
            "Слои созданы или обновлены: %d" % done,
            "Без подходящей геометрии: %d" % no_geometry,
            "Пропущено: %d" % skipped,
            "Ошибок: %d" % len(failed),
            "Время: %02d:%02d" % (minutes, seconds),
        ]
        if failed:
            summary.append("")
            summary.append("Первые ошибки:")
            summary.extend(failed[:30])
            if len(failed) > 30:
                summary.append("... и ещё %d" % (len(failed) - 30))
        if cancelled:
            summary.append("")
            summary.append("ОБРАБОТКА ОСТАНОВЛЕНА ПО ЗАПРОСУ.")
            self.batch_status.setText(
                "ОСТАНОВЛЕНО — обработано %d из %d. Можно закрыть окно." %
                (processed, total)
            )
        else:
            summary.append("")
            summary.append("ГОТОВО — обработка завершена. Можно закрыть окно.")
            self._set_batch_progress(
                total, total,
                "ГОТОВО — %d / %d глифов. Можно закрыть окно." % (processed, total)
            )
        self.info.setPlainText("\n".join(summary))

        try:
            QtGui.QMessageBox.information(
                self,
                "StrokeLab — пакетная обработка",
                ("Обработка остановлена.\n" if cancelled else "Обработка завершена.\n") +
                "Глифов обработано: %d из %d.\n"
                "Создано/обновлено слоёв: %d.\n"
                "Ошибок: %d.\n\n"
                "Окно StrokeLab можно закрыть." % (processed, total, done, len(failed))
            )
        except Exception:
            pass

    def _discard_generated_layer(self, target_package, glyph_name, layer_name):
        """Remove a temporary StrokeLab output layer from the derived font copy."""
        trace = bool(self.store.display_order) and glyph_name == self.store.display_order[0]
        if trace:
            _diag_log("transfer first glyph: discard layer begin", "%s / %s" % (glyph_name, layer_name))
            _diag_log("transfer first glyph: before package.findName")
        glyph = target_package.findName(glyph_name) if target_package else None
        if trace:
            _diag_log("transfer first glyph: package.findName returned", bool(glyph))
        if not glyph:
            return False
        if trace:
            _diag_log("transfer first glyph: before glyph.findLayer", layer_name)
        layer = glyph.findLayer(layer_name)
        if trace:
            _diag_log("transfer first glyph: glyph.findLayer returned", bool(layer))
        if not layer:
            return False
        before = False
        try:
            if trace:
                _diag_log("transfer first glyph: before notifyChangesApplied for layer removal")
            fl.flItems.notifyChangesApplied(
                "StrokeLab: удалить временный слой", [glyph]
            )
            before = True
            if trace:
                _diag_log("transfer first glyph: before glyph.removeLayer", layer_name)
            glyph.removeLayer(layer)
            if trace:
                _diag_log("transfer first glyph: glyph.removeLayer returned", layer_name)
                _diag_log("transfer first glyph: before layer-removal readback", layer_name)
            if glyph.findLayer(layer_name):
                raise RuntimeError(
                    "FontLab did not remove temporary layer %s from %s." %
                    (layer_name, glyph_name)
                )
            try:
                if trace:
                    _diag_log("transfer first glyph: before fl.Update after layer removal")
                fl.Update(glyph)
                if trace:
                    _diag_log("transfer first glyph: fl.Update after layer removal returned")
            except Exception as ex:
                if trace:
                    _diag_log("transfer first glyph: fl.Update after layer removal failed", ex)
            return True
        finally:
            if before:
                try:
                    if trace:
                        _diag_log("transfer first glyph: before final notifyChangesApplied for layer removal")
                    fl.flItems.notifyChangesApplied(
                        "StrokeLab: удалить временный слой", [glyph]
                    )
                except Exception:
                    pass

    def _discard_all_generated_layers(self, target_package, glyph_name):
        """Remove both temporary StrokeLab output layers from one glyph in the copy."""
        trace = bool(self.store.display_order) and glyph_name == self.store.display_order[0]
        if trace:
            _diag_log("transfer first glyph: discard all helper layers begin", glyph_name)
        removed = []
        for layer_name in ("StrokeLab Thin", "StrokeLab Axes"):
            if trace:
                _diag_log("transfer first glyph: discard helper layer", layer_name)
            if self._discard_generated_layer(target_package, glyph_name, layer_name):
                removed.append(layer_name)
            if trace:
                _diag_log("transfer first glyph: discard helper layer completed", layer_name)
        if trace:
            _diag_log("transfer first glyph: discard all helper layers complete", removed)
        return removed

    def _replace_master_outlines(self, target_package, glyph_name,
                                 source_layer_name, title):
        """Replace master outlines with independent FontLab flShape clones."""
        trace = bool(self.store.display_order) and glyph_name == self.store.display_order[0]
        if trace:
            _diag_log("transfer first glyph: flShape clone path entered", glyph_name)

        glyph = target_package.findName(glyph_name)
        if not glyph:
            raise RuntimeError("Copied font has no glyph: " + glyph_name)

        master_layer = glyph.findLayer(self.store.layer_name)
        if not master_layer:
            raise RuntimeError(
                "Copied glyph %s has no master layer %s." %
                (glyph_name, self.store.layer_name)
            )
        if bool(_member_value(master_layer, "isLocked", False)):
            raise RuntimeError("Master layer is locked: " + glyph_name)

        derived_layer = glyph.findLayer(source_layer_name)
        if not derived_layer:
            if trace:
                _diag_log("transfer first glyph: no prepared layer; master kept unchanged")
            return None

        derived_shapes = list(_member_value(derived_layer, "shapes", []) or [])
        replacement_sources = []
        expected_new_contours = 0
        expected_new_nodes = 0
        for source_shape in derived_shapes:
            contour_count, node_count = _shape_geometry_stats(source_shape)
            if contour_count <= 0 or node_count <= 0:
                continue
            replacement_sources.append((source_shape, contour_count, node_count))
            expected_new_contours += contour_count
            expected_new_nodes += node_count

        if trace:
            _diag_log(
                "transfer first glyph: prepared layer geometry",
                "shapes=%d; contours=%d; nodes=%d" %
                (len(replacement_sources), expected_new_contours, expected_new_nodes)
            )
        if not replacement_sources:
            return None

        # Keep the conservative protection for composite glyphs. We replace
        # contour shapes only; component-based glyphs are left untouched.
        master_shapes = list(_member_value(master_layer, "shapes", []) or [])
        old_outline_shapes = []
        old_outline_contours = 0
        old_outline_nodes = 0
        for shape_index, shape in enumerate(master_shapes):
            if (bool(_member_value(shape, "isComponent", False)) or
                    bool(_member_value(shape, "isComposite", False))):
                raise RuntimeError(
                    "Master glyph %s contains a component/composite shape at index %d; "
                    "it was left unchanged." % (glyph_name, shape_index)
                )
            contour_count, node_count = _shape_geometry_stats(shape)
            if contour_count > 0:
                old_outline_shapes.append(shape)
                old_outline_contours += contour_count
                old_outline_nodes += node_count

        before_stats = _layer_geometry_stats(master_layer)

        # cloneTopLevel() creates independent flShape objects. Do not use
        # fgGlyph/fgLayer snapshots or assignFgLayer(): those paths can raise
        # SeqBase length errors in FontLab 9.
        new_shapes = []
        for shape_index, (source_shape, contour_count, node_count) in enumerate(
                replacement_sources):
            cloned_shape = source_shape.cloneTopLevel()
            if cloned_shape is None:
                raise RuntimeError(
                    "FontLab returned an empty shape clone %d for %s." %
                    (shape_index + 1, glyph_name)
                )
            cloned_contours, cloned_nodes = _shape_geometry_stats(cloned_shape)
            if cloned_contours != contour_count or cloned_nodes != node_count:
                raise RuntimeError(
                    "Shape clone geometry mismatch for %s shape %d: "
                    "source=%d/%d, clone=%d/%d." %
                    (glyph_name, shape_index + 1, contour_count, node_count,
                     cloned_contours, cloned_nodes)
                )
            new_shapes.append(cloned_shape)

        # Prepare backups before touching the copied master. If removing any
        # old shape fails, the old outline can be reconstructed from these.
        old_shape_backups = []
        for shape_index, old_shape in enumerate(old_outline_shapes):
            backup = old_shape.cloneTopLevel()
            if backup is None:
                raise RuntimeError(
                    "Cannot prepare rollback copy of master shape %d for %s." %
                    (shape_index + 1, glyph_name)
                )
            old_shape_backups.append((old_shape, backup))

        before = False
        added_shapes = []
        removed_old_ids = set()
        try:
            if trace:
                _diag_log("transfer first glyph: before notifyChangesApplied")
            fl.flItems.notifyChangesApplied(title, [master_layer, glyph])
            before = True
            if trace:
                _diag_log("transfer first glyph: notifyChangesApplied returned")

            # Add and verify every replacement before deleting any original.
            for shape_index, cloned_shape in enumerate(new_shapes):
                live_shape = master_layer.addShape(cloned_shape)
                if live_shape is None:
                    live_shape = cloned_shape
                added_shapes.append(live_shape)
                if trace and shape_index == 0:
                    _diag_log("transfer first glyph: first cloned shape added")

            after_add_stats = _layer_geometry_stats(master_layer)
            expected_after_add = (
                before_stats[0] + len(new_shapes),
                before_stats[1] + expected_new_contours,
                before_stats[2] + expected_new_nodes,
            )
            if after_add_stats != expected_after_add:
                raise RuntimeError(
                    "Replacement append readback mismatch for %s: "
                    "expected=%s, got=%s." %
                    (glyph_name, expected_after_add, after_add_stats)
                )
            if trace:
                _diag_log("transfer first glyph: appended geometry verified",
                          "shapes=%d; contours=%d; nodes=%d" % after_add_stats)

            for old_shape in old_outline_shapes:
                old_shape_id = _member_value(old_shape, "id", None)
                master_layer.removeShape(old_shape)
                if old_shape_id is not None:
                    removed_old_ids.add(int(old_shape_id))

            final_stats = _layer_geometry_stats(master_layer)
            expected_final = (
                before_stats[0] - len(old_outline_shapes) + len(new_shapes),
                before_stats[1] - old_outline_contours + expected_new_contours,
                before_stats[2] - old_outline_nodes + expected_new_nodes,
            )
            if final_stats != expected_final:
                raise RuntimeError(
                    "Master replacement readback mismatch for %s: "
                    "expected=%s, got=%s." %
                    (glyph_name, expected_final, final_stats)
                )

            try:
                master_layer.update()
            except Exception as ex:
                if trace:
                    _diag_log("transfer first glyph: master_layer.update failed", ex)
            try:
                glyph.update()
            except Exception as ex:
                if trace:
                    _diag_log("transfer first glyph: glyph.update failed", ex)
            try:
                fl.Update(glyph)
            except Exception as ex:
                if trace:
                    _diag_log("transfer first glyph: fl.Update failed", ex)

            if trace:
                _diag_log("transfer first glyph: final master geometry verified",
                          "shapes=%d; contours=%d; nodes=%d" % final_stats)
                _diag_log("transfer first glyph: keeping helper service layers",
                          "Thin and Axes layers remain in the copied document")

            return {
                "shapes": len(new_shapes),
                "old_shapes_removed": len(old_outline_shapes),
                "contours": final_stats[1],
                "nodes": final_stats[2],
            }

        except Exception:
            # Best-effort rollback: remove added clones and restore any old
            # outline that was already removed. Helper layers are never deleted.
            try:
                current_shapes = list(_member_value(master_layer, "shapes", []) or [])
                current_ids = set(
                    int(_member_value(shape, "id", -1))
                    for shape in current_shapes
                    if _member_value(shape, "id", None) is not None
                )
            except Exception:
                current_ids = set()

            for added_shape in reversed(added_shapes):
                try:
                    added_id = _member_value(added_shape, "id", None)
                    if added_id is None or int(added_id) in current_ids:
                        master_layer.removeShape(added_shape)
                except Exception as rollback_error:
                    _diag_log("transfer rollback: cannot remove replacement shape",
                              "%s | %s" % (glyph_name, rollback_error))

            for original_shape, backup_shape in old_shape_backups:
                try:
                    original_id = _member_value(original_shape, "id", None)
                    if original_id is not None and int(original_id) in removed_old_ids:
                        master_layer.addShape(backup_shape)
                except Exception as rollback_error:
                    _diag_log("transfer rollback: cannot restore original outline",
                              "%s | %s" % (glyph_name, rollback_error))
            raise
        finally:
            if before:
                try:
                    fl.flItems.notifyChangesApplied(title, [master_layer, glyph])
                except Exception:
                    pass

    def _create_independent_font(self, mode):
        """Duplicate the open font through FontLab UI, then remove its active master layer."""
        if self._batch_running:
            return

        source_package = self.store.package
        if source_package is None:
            raise RuntimeError("StrokeLab has no source FontLab package.")

        source_master_name = str(self.store.layer_name or "").strip()
        if not source_master_name:
            raise RuntimeError("StrokeLab could not determine the source master layer.")

        names = list(self.store.display_order)
        if not names:
            raise RuntimeError("FontLab returned an empty glyph list.")

        # Resolve the actual native UI command before asking the user to proceed.
        control, control_kind, control_description = _duplicate_fonts_ui_control()
        source_id = _package_id(source_package)
        source_name = str(_member_value(source_package, "name", "") or "")
        all_fonts = getattr(fl, "AllFonts", None)
        set_current_font = getattr(fl, "SetCurrentFont", None)
        current_font = getattr(fl, "CurrentFont", None)
        if not callable(all_fonts) or not callable(set_current_font) or not callable(current_font):
            raise RuntimeError(
                "FontLab AllFonts(), SetCurrentFont(), or CurrentFont() is unavailable."
            )
        initial_fonts = list(all_fonts() or [])
        initial_font_count = len(initial_fonts)
        _diag_log(
            "duplicate fonts: source package captured",
            "id=%s; name=%s; open_fonts=%d" %
            (source_id, source_name, initial_font_count)
        )

        try:
            answer = QtGui.QMessageBox.question(
                self,
                "Создать копию шрифта?",
                "FontLab штатной командой Duplicate Fonts создаст точную копию "
                "открытого шрифта.\n\n"
                "В новой копии будет удалён слой «%s» во всех глифах.\n"
                "Исходный документ останется без изменений.\n"
                "Другие слои и содержимое глифов не изменяются.\n\n"
                "Название и структура мастеров пока не меняются." %
                source_master_name,
                QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
                QtGui.QMessageBox.No
            )
            if answer != QtGui.QMessageBox.Yes:
                return
        except Exception:
            self.info.setPlainText(
                "Не удалось показать подтверждение. Копия не создавалась."
            )
            return

        total = len(names)
        removed = 0
        missing = 0
        processed = 0
        target_package = None
        notify_started = False
        failed_glyph = ""
        started = time.perf_counter()

        self._batch_cancel_requested = False
        self._set_batch_controls(True)
        self._set_batch_progress(0, total, "Вызов Duplicate Fonts в FontLab…")
        self.info.setPlainText(
            "Создание копии штатной командой FontLab. Исходный шрифт не изменяется."
        )

        try:
            _diag_log(
                "duplicate fonts: invoking native UI command",
                "%s | %s | source package id=%s" %
                (control_kind, control_description, source_id)
            )

            trigger = getattr(control, "trigger", None)
            click = getattr(control, "click", None)
            if callable(trigger):
                trigger()
                _diag_log("duplicate fonts: QAction.trigger returned")
            elif callable(click):
                click()
                _diag_log("duplicate fonts: button.click returned")
            else:
                raise RuntimeError(
                    "Duplicate Fonts UI control has neither trigger() nor click()."
                )

            # Duplicate Fonts adds the new item at the bottom of the open-font
            # list. Activate that last item, equivalent to clicking it in the
            # Font panel, then wrap the active font for glyph/layer editing.
            target_package = None
            target_id = None
            for event_pass in range(8):
                self._process_events()
                open_fonts = list(all_fonts() or [])
                if len(open_fonts) > initial_font_count:
                    newest_font = open_fonts[-1]
                    set_current_font(newest_font)
                    self._process_events()

                    active_font = current_font()
                    if active_font is None:
                        raise RuntimeError(
                            "FontLab did not return an active font after selecting "
                            "the newest font in the Font panel."
                        )

                    target_package = fl.flPackage(active_font)
                    target_id = _package_id(target_package)
                    _diag_log(
                        "duplicate fonts: newest font activated",
                        "open_fonts=%d; target_id=%s; source_id=%s; name=%s" %
                        (len(open_fonts), target_id, source_id,
                         _member_value(target_package, "name", ""))
                    )
                    break

                if event_pass < 7:
                    time.sleep(0.10)

            if target_package is None:
                raise RuntimeError(
                    "Duplicate Fonts did not add a new font to the open-font list. "
                    "No layer was removed."
                )

            if source_id is not None and target_id == source_id:
                raise RuntimeError(
                    "The newest font is still the source document; "
                    "refusing to remove its layer."
                )

            _diag_log(
                "duplicate fonts: selected newest open font",
                "id=%s; name=%s" %
                (target_id, _member_value(target_package, "name", ""))
            )

            # Locate the exact source-master layer in the duplicate. First scan
            # all glyphs and collect handles; then perform one native batch edit.
            affected = []
            for name in names:
                glyph = target_package.findName(name)
                if glyph is None:
                    raise RuntimeError(
                        "Duplicated font is missing glyph %s; nothing was deleted." % name
                    )
                layer = glyph.findLayer(source_master_name)
                if layer:
                    affected.append((name, glyph, layer))
                else:
                    missing += 1

            if not affected:
                raise RuntimeError(
                    "The duplicate contains no layer named «%s». "
                    "Nothing was deleted." % source_master_name
                )

            _diag_log(
                "duplicate fonts: layer removal prepared",
                "layer=%s; found=%d; absent=%d; glyphs=%d" %
                (source_master_name, len(affected), missing, total)
            )

            change_title = "StrokeLab: удалить слой %s во всех глифах" % source_master_name
            change_glyphs = [glyph for _name, glyph, _layer in affected]
            fl.flItems.notifyChangesApplied(change_title, change_glyphs)
            notify_started = True

            for index, (name, glyph, layer) in enumerate(affected):
                if self._batch_cancel_requested:
                    raise RuntimeError(
                        "Layer removal was cancelled after %d glyphs." % removed
                    )
                failed_glyph = name
                glyph.removeLayer(layer)
                if glyph.findLayer(source_master_name):
                    raise RuntimeError(
                        "FontLab did not remove layer %s from glyph %s." %
                        (source_master_name, name)
                    )
                removed += 1
                processed += 1

                if processed == 1 or processed % 20 == 0 or processed == len(affected):
                    self._set_batch_progress(
                        processed, len(affected),
                        "Удаление слоя «%s»: %d / %d глифов" %
                        (source_master_name, processed, len(affected))
                    )

            try:
                fl.Update(target_package)
            except Exception as ex:
                _diag_log("duplicate fonts: fl.Update(package) failed", ex)
            try:
                fl.flItems.notifyPackageUpdated(target_package)
            except Exception as ex:
                _diag_log("duplicate fonts: notifyPackageUpdated failed", ex)

            # Final global verification: no glyph in the copy may still carry
            # the removed layer. This does not inspect or modify master metadata.
            leftovers = []
            for name in names:
                glyph = target_package.findName(name)
                if glyph is not None and glyph.findLayer(source_master_name):
                    leftovers.append(name)
                    if len(leftovers) >= 20:
                        break
            if leftovers:
                raise RuntimeError(
                    "Layer %s remains in duplicated glyphs: %s" %
                    (source_master_name, ", ".join(leftovers))
                )

            _diag_log(
                "duplicate fonts: layer removal verified",
                "removed=%d; absent_before=%d; total=%d" %
                (removed, missing, total)
            )

        except Exception as ex:
            _diag_log(
                "duplicate fonts: operation failed",
                "%s: %s; removed=%d; last_glyph=%s" %
                (type(ex).__name__, ex, removed, failed_glyph)
            )
            self.info.setPlainText(
                "Ошибка создания/обработки копии:\n"
                "%s: %s\n\n"
                "Исходный шрифт не изменялся.\n"
                "Новая копия могла остаться открытой с частичным результатом." %
                (type(ex).__name__, ex)
            )
            self._set_batch_progress(
                processed, max(1, len(names)),
                "ОШИБКА — удалено %d слоёв, последний глиф: %s" %
                (removed, failed_glyph or "не начат")
            )
            return
        finally:
            if notify_started:
                try:
                    fl.flItems.notifyChangesApplied(change_title, change_glyphs)
                except Exception as ex:
                    _diag_log("duplicate fonts: final notifyChangesApplied failed", ex)
            self._set_batch_controls(False)

        elapsed = max(0.0, time.perf_counter() - started)
        minutes, seconds = int(elapsed // 60), int(elapsed % 60)
        copy_name = str(_member_value(target_package, "name", "") or "")
        summary = [
            "Создана копия штатной командой FontLab Duplicate Fonts.",
            "Копия: %s" % (copy_name or "новый документ"),
            "Исходный документ: %s" % str(self.store.title),
            "Удалённый слой: %s" % source_master_name,
            "Удалено в глифах: %d" % removed,
            "Глифов без такого слоя: %d" % missing,
            "Всего глифов: %d" % total,
            "Время: %02d:%02d" % (minutes, seconds),
            "",
            "ГОТОВО — исходный шрифт не изменён.",
            "Мастера и их названия пока не изменялись.",
        ]
        self.info.setPlainText("\n".join(summary))
        self._set_batch_progress(
            total, total,
            "ГОТОВО — копия создана, слой «%s» удалён." % source_master_name
        )

        try:
            QtGui.QMessageBox.information(
                self,
                "Копия шрифта создана",
                "FontLab создал копию штатной командой.\n"
                "Слой «%s» удалён в %d глифах из %d.\n\n"
                "Исходный шрифт не изменён.\n"
                "Мастера пока не изменялись." %
                (source_master_name, removed, total)
            )
        except Exception:
            pass

    def create_new_font_thin(self):
        _diag_log("UI: create_new_font_thin clicked")
        try:
            self._create_independent_font("thin")
        except Exception:
            import traceback
            self.info.setPlainText(
                "Ошибка создания нового Thin-шрифта:\n" + traceback.format_exc()
            )
            self._set_batch_controls(False)

    def create_new_font_axes(self):
        _diag_log("UI: create_new_font_axes clicked")
        try:
            self._create_independent_font("axes")
        except Exception:
            import traceback
            self.info.setPlainText(
                "Ошибка создания нового Axes-шрифта:\n" + traceback.format_exc()
            )
            self._set_batch_controls(False)

    def create_all_thin_layers(self):
        try:
            self._create_layers_for_all_glyphs("thin")
        except Exception:
            import traceback
            self.info.setPlainText(
                "Ошибка пакетного создания Thin:\n" + traceback.format_exc()
            )

    def create_all_axes_layers(self):
        try:
            self._create_layers_for_all_glyphs("axes")
        except Exception:
            import traceback
            self.info.setPlainText(
                "Ошибка пакетного создания Axes:\n" + traceback.format_exc()
            )

    def create_thin_layer(self):
        self._save_profile_values()
        if not self.analyze_current():
            return
        try:
            prm = self.profiles[self.analysis.glyph_class]
            result = glyph_contours(
                self.analysis,
                ExportOptions(mode="thin", thin_ratio=prm.thin_ratio,
                              use_pathops=False)
            )
            if not result:
                self.info.setPlainText("Тонкий контур не построен: нет подходящих осей.")
                return
            self._write_layer("StrokeLab Thin", result, True, "StrokeLab: создать тонкий слой")
        except Exception as ex:
            self.info.setPlainText("Ошибка записи StrokeLab Thin:\n%s: %s" % (type(ex).__name__, ex))

    def create_axes_layer(self):
        self._save_profile_values()
        if not self.analyze_current():
            return
        try:
            result = glyph_centerline_paths(self.analysis)
            if not result:
                self.info.setPlainText("Открытые осевые пути не найдены.")
                return
            self._write_layer("StrokeLab Axes", result, False, "StrokeLab: создать слой осей")
        except Exception as ex:
            self.info.setPlainText("Ошибка записи StrokeLab Axes:\n%s: %s" % (type(ex).__name__, ex))


try:
    _STROKELAB_DIALOG
except NameError:
    _STROKELAB_DIALOG = None


def run_strokelab():
    global _STROKELAB_DIALOG
    try:
        # Reuse the existing modeless window if the script is run again.
        if _STROKELAB_DIALOG is not None:
            try:
                _STROKELAB_DIALOG.show()
                _STROKELAB_DIALOG.raise_()
                _STROKELAB_DIALOG.activateWindow()
                return _STROKELAB_DIALOG
            except Exception:
                _STROKELAB_DIALOG = None

        _STROKELAB_DIALOG = StrokeLabDialog()
        _STROKELAB_DIALOG.show()
        try:
            _STROKELAB_DIALOG.raise_()
            _STROKELAB_DIALOG.activateWindow()
        except Exception:
            pass
        return _STROKELAB_DIALOG
    except Exception as ex:
        try:
            QtGui.QMessageBox.critical(None, "StrokeLab", "%s: %s" % (type(ex).__name__, ex))
        except Exception:
            print("StrokeLab FontLab 9 error: %s: %s" % (type(ex).__name__, ex))
        return None



# --- StrokeLab original vector geometry primitives (preserved) ---

# ============================================================================
#  Часть 1. Геометрия (чистый Python, без Qt)
# ============================================================================

Pt = Tuple[float, float]
Cubic = Tuple[Pt, Pt, Pt, Pt]


def vsub(a: Pt, b: Pt) -> Pt:
    return (a[0] - b[0], a[1] - b[1])


def vdot(a: Pt, b: Pt) -> float:
    return a[0] * b[0] + a[1] * b[1]


def vcross(a: Pt, b: Pt) -> float:
    return a[0] * b[1] - a[1] * b[0]


def dist(a: Pt, b: Pt) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def vunit(v: Pt) -> Optional[Pt]:
    n = math.hypot(v[0], v[1])
    if n < 1e-9:
        return None
    return (v[0] / n, v[1] / n)


def lerp(a: Pt, b: Pt, t: float) -> Pt:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def angle_deg(u: Pt, v: Pt) -> float:
    """Знаковый угол от u к v в градусах, против часовой стрелки положительный
    (система координат шрифта: ось Y вверх)."""
    return math.degrees(math.atan2(vcross(u, v), vdot(u, v)))


def line_cubic(p0: Pt, p3: Pt) -> Cubic:
    """Отрезок, записанный как кубика (контрольные точки на хорде)."""
    return (p0, lerp(p0, p3, 1 / 3), lerp(p0, p3, 2 / 3), p3)


def bez_pt(p: Cubic, t: float) -> Pt:
    mt = 1.0 - t
    a, b, c, d = mt * mt * mt, 3 * mt * mt * t, 3 * mt * t * t, t * t * t
    return (
        a * p[0][0] + b * p[1][0] + c * p[2][0] + d * p[3][0],
        a * p[0][1] + b * p[1][1] + c * p[2][1] + d * p[3][1],
    )


def bez_deriv(p: Cubic, t: float) -> Pt:
    mt = 1.0 - t
    a, b, c = 3 * mt * mt, 6 * mt * t, 3 * t * t
    v1, v2, v3 = vsub(p[1], p[0]), vsub(p[2], p[1]), vsub(p[3], p[2])
    return (a * v1[0] + b * v2[0] + c * v3[0], a * v1[1] + b * v2[1] + c * v3[1])


def split_cubic(p: Cubic, t: float) -> Tuple[Cubic, Cubic]:
    p01, p12, p23 = lerp(p[0], p[1], t), lerp(p[1], p[2], t), lerp(p[2], p[3], t)
    p012, p123 = lerp(p01, p12, t), lerp(p12, p23, t)
    m = lerp(p012, p123, t)
    return (p[0], p01, p012, m), (m, p123, p23, p[3])


def sub_cubic(p: Cubic, t0: float, t1: float) -> Cubic:
    """Кусок кубики на отрезке параметра [t0, t1]."""
    if t1 < 1.0:
        p, _ = split_cubic(p, t1)
    if t0 > 0.0:
        _, p = split_cubic(p, t0 / t1)
    return p


def flatten(p: Cubic, n: int = 16) -> List[Pt]:
    return [bez_pt(p, i / n) for i in range(n + 1)]


def flatten_n(p: Cubic) -> int:
    """Число отрезков для ломаной: примерно по одному на 5° поворота ломаной управляющих точек."""
    vs = [vsub(p[1], p[0]), vsub(p[2], p[1]), vsub(p[3], p[2])]
    turn = 0.0
    for u, v in zip(vs, vs[1:]):
        if vunit(u) and vunit(v):
            turn += abs(angle_deg(u, v))
    return max(12, min(64, int(math.ceil(turn / 5.0))))


def quad_roots(a: float, b: float, c: float) -> List[float]:
    scale = abs(a) + abs(b) + abs(c)
    if scale == 0:
        return []
    if abs(a) <= 1e-9 * scale:
        return [] if abs(b) <= 1e-9 * scale else [-c / b]
    d = b * b - 4 * a * c
    if d < 0:
        return []
    s = math.sqrt(d)
    return [(-b - s) / (2 * a), (-b + s) / (2 * a)]


def critical_ts(p: Cubic, extrema: bool, inflections: bool) -> List[float]:
    """Параметры t внутри кубики, где она должна быть разрезана:
    экстремумы по X и Y и точки перегиба."""
    a, b, c = vsub(p[1], p[0]), vsub(p[2], p[1]), vsub(p[3], p[2])
    # B'(t)/3 = A t^2 + B t + C
    A = (a[0] - 2 * b[0] + c[0], a[1] - 2 * b[1] + c[1])
    B = (2 * (b[0] - a[0]), 2 * (b[1] - a[1]))
    C = a
    ts: List[float] = []
    if extrema:
        ts += quad_roots(A[0], B[0], C[0]) + quad_roots(A[1], B[1], C[1])
    if inflections:
        # cross(B'(t), B''(t)) = -cross(A,B) t^2 + 2 cross(C,A) t + cross(C,B)
        ts += quad_roots(-vcross(A, B), 2 * vcross(C, A), vcross(C, B))
    return sorted(t for t in ts if 1e-4 < t < 1 - 1e-4)


def is_flat(p: Cubic, tol: float) -> bool:
    chord = vsub(p[3], p[0])
    L = math.hypot(chord[0], chord[1])
    if L < 1e-9:
        return False
    d1 = abs(vcross(chord, vsub(p[1], p[0]))) / L
    d2 = abs(vcross(chord, vsub(p[2], p[0]))) / L
    return max(d1, d2) <= tol


def end_tangents(p: Cubic) -> Tuple[Pt, Pt]:
    t0 = vunit(vsub(p[1], p[0])) or vunit(vsub(p[2], p[0])) or vunit(vsub(p[3], p[0]))
    t1 = vunit(vsub(p[3], p[2])) or vunit(vsub(p[3], p[1])) or vunit(vsub(p[3], p[0]))
    return t0 or (1.0, 0.0), t1 or (1.0, 0.0)


def dist_to_polyline(pt: Pt, poly: List[Pt]) -> float:
    best = 1e18
    for a, b in zip(poly, poly[1:]):
        abx, aby = b[0] - a[0], b[1] - a[1]
        l2 = abx * abx + aby * aby
        t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((pt[0] - a[0]) * abx + (pt[1] - a[1]) * aby) / l2))
        d = math.hypot(pt[0] - (a[0] + abx * t), pt[1] - (a[1] + aby * t))
        if d < best:
            best = d
    return best


def winding_number(pt: Pt, polys: List[List[Pt]]) -> int:
    x, y = pt
    wn = 0
    for poly in polys:
        n = len(poly)
        for i in range(n):
            x0, y0 = poly[i]
            x1, y1 = poly[(i + 1) % n]
            is_left = (x1 - x0) * (y - y0) - (x - x0) * (y1 - y0)
            if y0 <= y:
                if y1 > y and is_left > 0:
                    wn += 1
            elif y1 <= y and is_left < 0:
                wn -= 1
    return wn


# ============================================================================
#  Часть 2. Чтение глифов из шрифта
# ============================================================================

Segment = Tuple[str, Tuple[Pt, ...]]  # ('L', (p0, p1)) или ('C', (p0, p1, p2, p3))




# --- FontLab-native RawGlyph adapter ---

@dataclass
class Params:
    smooth_deg: float = 45.0  # узел с изломом не больше этого угла считается гладким
    flat_tol: float = 2.0  # кривая, отклоняющаяся от хорды не больше, считается прямой (ед. шрифта)
    split_extrema: bool = False  # резать кривые в экстремумах
    split_inflections: bool = False  # резать кривые в точках перегиба
    remove_overlaps: bool = True  # удалять наложения контуров (нужен skia-pathops)
    max_dev: float = 22.0  # макс. отклонение нормалей двух сторон штриха, градусы
    disc_slack: float = 1.0  # строгость проверки пустого круга (0.5 мягко .. 1.0 строго)
    merge_deg: float = 22.0  # допуск угла при склейке осей-дуг, градусы
    line_merge_deg: float = 4.0  # допуск угла при склейке осей-прямых, градусы (меньше, иначе ветвь Y слипается со стойкой)
    merge_max_deg: float = 60.0  # макс. угол поворота дуги при плавном входе в стойку по касательной
    merge_first: bool = True  # плавный вход по касательной пробуется раньше середины контура
    link_parts: bool = True  # оторванная часть буквы (узел ножек у k) соединяется с ближайшей осью прямым отрезком в материале
    through_exact: bool = True  # штрих сквозной, только если за углом материала больше естественного выступа угла (z: перекладина кончается в углу)
    cap_stop_corner: bool = True  # устаревший параметр; сохранён для совместимости со старыми настройками
    cap_terminal: bool = True  # у торцевых концов прямых штрихов (контур ближе term_factor) ось тоже доводится до торца
    node_merge: float = 0.15  # узлы и концы осей, оказавшиеся ближе этого расстояния (в толщинах), сливаются в один узел; 0: выключено
    line_merge_off: float = 0.2  # допуск бокового смещения при склейке осей-прямых, в толщинах: куски, смещённые больше (ступенька в контуре, стойка Ц над перекладиной и хвост под ней), остаются двумя штрихами
    gap_factor: float = 6.0  # макс. разрыв при склейке, в толщинах штриха
    blob_ratio: float = 0.5  # штрих короче этого числа толщин считается пятном (0: не применять)
    allow_mixed: bool = True  # разрешить пары «прямая + дуга» (по умолчанию такие пары считаются ошибочными)
    dot_ratio: float = 1.5  # отдельная деталь не крупнее этого числа толщин: точка (i, j, двоеточие); 0: не искать
    smooth_joints: bool = True  # сглаживать стыки кусков оси (усы на одной прямой с узлом)
    snap_deg: float = 15.0  # касательная в стыке ближе этого угла к горизонтали или вертикали: точно по ней
    join_axes: bool = True  # соединять оси штрихов в общую ось
    ext_factor: float = 0.7  # макс. продление оси к стыку, в толщинах штриха
    min_support: int = 1  # сколько вогнутых углов контура должно быть рядом со стыком
    term_factor: float = 0.5  # конец штриха, перед которым торец ближе этой доли толщины, считается торцом
    cap_factor: float = 2.0  # свободный конец достраивается до видимого торца, если он ближе (в толщинах); 0: не достраивать
    thin_ratio: float = 0.4  # толщина предсказываемого тонкого начертания: доля от исходной
    arm_continue: bool = True  # чаша b, d, p, q: от вершины чаши ось идёт одной дугой окружности и садится на ось стойки под углом arm_angle
    arm_angle: float = 13.0  # угол входа этой дуги в ось стойки, градусы (меньше: положе и ниже в стойке, больше: круче и выше)
    through_gap: float = 4.5  # концы разных штрихов, смотрящие друг на друга, соединяются плавной связкой через зону пересечения (X); макс. разрыв в толщинах, 0: выключено
    through_deg: float = 20.0  # макс. угол между направлением конца и линией к противоположному концу, градусы
    medial_joints: bool = True  # стыки дуг: ось ведётся по настоящей середине контура (круг, касающийся двух сторон), а не по шаблонной кривой
    fair_axes: bool = True  # выравнивать кривизну осей у стыков: убрать S-изгибы, зигзаги и тугие завитки (концы, узлы и касательные в них не меняются)
    fair_tol: float = 0.08  # макс. сдвиг оси при выравнивании, доля местной толщины штриха (больше ~0.12: предсказанный контур начинает отходить от исходного)
    fair_len: float = 1.2  # на какой длине выравнивается кривизна, в толщинах штриха (больше: ровнее, меньше: ближе к измеренной оси)


@dataclass(eq=False)
class Edge:
    contour: int
    index: int  # номер ребра внутри контура
    gid: int  # сквозной номер ребра в глифе
    kind: str  # 'line' | 'curve'
    pts: Cubic  # для прямой контрольные точки лежат на хорде
    length: float
    t_in: Pt  # единичная касательная в начале
    t_out: Pt  # единичная касательная в конце
    turn: float  # полный поворот касательной, градусы, + против часовой
    poly: List[Pt]
    bbox: Tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    cover: List[Tuple[float, float]] = field(default_factory=list, repr=False)
    fill_left: bool = True  # материал слева от направления обхода?
    bulge: str = "straight"  # 'straight' | 'convex' | 'concave'
    v_start: Optional["Vertex"] = field(default=None, repr=False)
    v_end: Optional["Vertex"] = field(default=None, repr=False)

    def point(self, t: float) -> Pt:
        return bez_pt(self.pts, t)

    def uncovered(self, min_len: float = 2.0) -> List[Tuple[float, float]]:
        """Участки ребра (в долях t), не вошедшие ни в один штрих."""
        res, cur = [], 0.0
        for a, b in sorted(self.cover):
            if a > cur:
                res.append((cur, a))
            cur = max(cur, b)
        if cur < 1.0:
            res.append((cur, 1.0))
        return [(a, b) for a, b in res if (b - a) * self.length >= min_len]

    def tangent(self, t: float) -> Pt:
        if self.kind == "line":
            return self.t_in
        u = vunit(bez_deriv(self.pts, t))
        return u or (self.t_in if t < 0.5 else self.t_out)

    def normal(self, t: float) -> Pt:
        """Единичная нормаль, направленная внутрь материала."""
        tx, ty = self.tangent(t)
        return (-ty, tx) if self.fill_left else (ty, -tx)


@dataclass(eq=False)
class Vertex:
    pos: Pt
    angle: float  # излом касательной, градусы
    kind: str  # 'convex' | 'concave' | 'smooth' | 'inflection'
    contour: int
    edge_in: Edge = field(repr=False)
    edge_out: Edge = field(repr=False)


@dataclass
class Analysis:
    contours: List[List[Edge]]
    vertices: List[Vertex]
    raw_contours: List[List[Segment]]
    advance: float
    bbox: Tuple[float, float, float, float]
    edges: List[Edge] = field(default_factory=list)
    polys: List[List[Pt]] = field(default_factory=list)
    strokes: List["Stroke"] = field(default_factory=list)
    stroke_error: str = ""
    glyph_class: str = "curved"  # 'straight' (только прямые рёбра) | 'curved'
    joints: List["Joint"] = field(default_factory=list)
    end_marks: List[Tuple[Pt, str]] = field(default_factory=list)
    pred_orig: List[List[Pt]] = field(default_factory=list)  # ленты штрихов при исходной толщине
    pred_thin: List[List[Pt]] = field(default_factory=list)  # ленты при тонкой толщине
    scores: Dict[str, float] = field(default_factory=dict)
    skeleton_error: str = ""
    cn_strokes: List["Stroke"] = field(default_factory=list, repr=False)  # штрихи с осями (без точек и пятен)
    cn_corners: list = field(default_factory=list, repr=False)  # угловые стыки для среза митры
    mean_w: float = 0.0

    def counts(self) -> Dict[str, int]:
        c = {"contours": len(self.contours), "edges": len(self.edges)}
        c["lines"] = sum(1 for e in self.edges if e.kind == "line")
        c["curves"] = c["edges"] - c["lines"]
        for k in ("convex", "concave", "smooth", "inflection"):
            c[k] = sum(1 for v in self.vertices if v.kind == k)
        for k in ("line", "arc", "blob", "dot"):
            c["s_" + k] = sum(1 for s in self.strokes if s.kind == k)
        for k in ("T", "L", "Y", "X", "G1"):
            c["j_" + k] = sum(1 for j in self.joints if j.kind == k)
        c["open_ends"] = sum(1 for _, m in self.end_marks if m == "open")
        return c


def _merge_lines(items: List[Tuple[str, Cubic]], tol_deg: float = 0.5) -> List[Tuple[str, Cubic]]:
    """Склеивает соседние почти коллинеарные прямые (лишние узлы на прямой)."""
    sin_tol = math.sin(math.radians(tol_deg))

    def mergeable(a, b):
        if a[0] != "line" or b[0] != "line":
            return False
        u = vunit(vsub(a[1][3], a[1][0]))
        v = vunit(vsub(b[1][3], b[1][0]))
        return bool(u and v and vdot(u, v) > 0 and abs(vcross(u, v)) < sin_tol)

    res: List[Tuple[str, Cubic]] = []
    for it in items:
        if res and mergeable(res[-1], it):
            res[-1] = ("line", line_cubic(res[-1][1][0], it[1][3]))
        else:
            res.append(it)
    if len(res) > 1 and mergeable(res[-1], res[0]):
        res[0] = ("line", line_cubic(res[-1][1][0], res[0][1][3]))
        res.pop()
    return res


def _contour_items(segs: List[Segment], prm: Params, min_len: float) -> List[Tuple[str, Cubic]]:
    items: List[Tuple[str, Cubic]] = []
    for kind, pts in segs:
        if kind == "L":
            items.append(("line", line_cubic(pts[0], pts[1])))
            continue
        p: Cubic = pts  # type: ignore[assignment]
        if is_flat(p, prm.flat_tol):
            items.append(("line", line_cubic(p[0], p[3])))
            continue
        bounds = [0.0]
        for t in critical_ts(p, prm.split_extrema, prm.split_inflections):
            q = bez_pt(p, t)
            if dist(q, bez_pt(p, bounds[-1])) < min_len or dist(q, p[3]) < min_len:
                continue
            bounds.append(t)
        bounds.append(1.0)
        for a, b in zip(bounds, bounds[1:]):
            piece = sub_cubic(p, a, b)
            if max(dist(piece[0], q) for q in piece[1:]) < 1e-6:
                continue
            items.append(("curve", piece))
    return _merge_lines(items)


def _make_edge(kind: str, pts: Cubic, ci: int, idx: int) -> Edge:
    t_in, t_out = end_tangents(pts)
    if kind == "line":
        poly = [pts[0], pts[3]]
        length = dist(pts[0], pts[3])
        turn = 0.0
    else:
        poly = flatten(pts, flatten_n(pts))
        length = sum(dist(a, b) for a, b in zip(poly, poly[1:]))
        turn = angle_deg(t_in, t_out)
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    bbox = (min(xs) - 0.5, min(ys) - 0.5, max(xs) + 0.5, max(ys) + 0.5)
    return Edge(ci, idx, -1, kind, pts, length, t_in, t_out, turn, poly, bbox)


def _fill_is_left(edges: List[Edge], polys: List[List[Pt]], eps: float) -> bool:
    """Определяет, с какой стороны от направления обхода лежит материал.
    Проверка по правилу ненулевого числа оборотов на трёх самых длинных рёбрах."""
    score = 0
    for e in sorted(edges, key=lambda e: -e.length)[:3]:
        p = e.point(0.5)
        tx, ty = e.tangent(0.5)
        nl = (-ty, tx)
        left = winding_number((p[0] + nl[0] * eps, p[1] + nl[1] * eps), polys) != 0
        right = winding_number((p[0] - nl[0] * eps, p[1] - nl[1] * eps), polys) != 0
        if left and not right:
            score += 1
        elif right and not left:
            score -= 1
    return score >= 0


def analyze(raw: RawGlyph, upm: int, profiles) -> Analysis:
    """profiles: один Params или словарь {'straight': Params, 'curved': Params}.
    Рёбра строятся по настройкам набора «curved» (параметры рёбер общие для обоих наборов),
    затем по классу буквы выбирается набор для поиска штрихов и соединения осей."""
    if not isinstance(profiles, dict):
        profiles = {"straight": profiles, "curved": profiles}
    prm = profiles["curved"]
    min_len = max(0.3, upm * 0.0005)
    contours: List[List[Edge]] = []
    for segs in raw.contours:
        items = _contour_items(segs, prm, min_len)
        edges = [_make_edge(k, p, len(contours), i) for i, (k, p) in enumerate(items)]
        if edges:
            contours.append(edges)

    polys: List[List[Pt]] = []
    for edges in contours:
        poly: List[Pt] = []
        for e in edges:
            poly.extend(e.poly[:-1])
        polys.append(poly)

    eps = max(0.5, upm * 0.001)
    vertices: List[Vertex] = []
    gid = 0
    for ci, edges in enumerate(contours):
        fill_left = _fill_is_left(edges, polys, eps)
        side = 1.0 if fill_left else -1.0
        for e in edges:
            e.fill_left = fill_left
            e.gid = gid
            gid += 1
            if e.kind == "curve":
                e.bulge = "convex" if e.turn * side > 0 else "concave"
        n = len(edges)
        for i in range(n):
            e_in, e_out = edges[i - 1], edges[i]
            ang = angle_deg(e_in.t_out, e_out.t_in)
            if abs(ang) <= prm.smooth_deg:
                if (
                    e_in.kind == "curve"
                    and e_out.kind == "curve"
                    and e_in.turn * e_out.turn < 0
                    and min(abs(e_in.turn), abs(e_out.turn)) > 1.0
                ):
                    kind = "inflection"
                else:
                    kind = "smooth"
            else:
                kind = "convex" if ang * side > 0 else "concave"
            v = Vertex(e_out.pts[0], ang, kind, ci, e_in, e_out)
            e_in.v_end = v
            e_out.v_start = v
            vertices.append(v)

    all_edges = [e for c in contours for e in c]
    bb = raw.bbox() or (0.0, 0.0, raw.advance, 0.0)
    res = Analysis(contours, vertices, raw.contours, raw.advance, bb, all_edges, polys)
    res.glyph_class = "straight" if all(e.kind == "line" for e in all_edges) else "curved"
    sp = profiles[res.glyph_class]
    try:
        find_strokes(res, upm, sp)
    except Exception as ex:  # разбор на рёбра остаётся доступным при сбое поиска штрихов
        res.stroke_error = f"{type(ex).__name__}: {ex}"
        res.strokes = []
    try:
        connect_axes(res, upm, sp)
    except Exception as ex:
        res.skeleton_error = f"{type(ex).__name__}: {ex}"
        res.joints, res.end_marks, res.pred_orig, res.pred_thin, res.scores = [], [], [], [], {}
    return res


# ============================================================================
#  Часть 3б. Штрихи: пары противоположных рёбер, оси, склейка
# ============================================================================
#
#  Идея. У штриха две стороны. Из точки A(t) ребра A пускаем луч вдоль нормали
#  внутрь материала. Первое пересечение с контуром даёт точку B(s) на другом
#  ребре. Пара (A, B) годится как стороны штриха, если:
#    1. нормали сторон смотрят навстречу друг другу (угол не больше max_dev);
#    2. круг с диаметром A(t)-B(s) пуст: другие рёбра в него не заходят.
#       Это отсекает ложные пары через перемычки (стороны H через перекладину);
#    3. таких лучей подряд достаточно много (сторона не просто задета лучом).
#  Середины отрезков A(t)-B(s) образуют ось, длины дают профиль толщины.
#  Куски штриха, разорванные перемычкой (стойка H, перекладина T, диагонали x),
#  склеиваются, если их оси продолжают друг друга.

Sample = Tuple[float, float, Pt, Pt, float]  # (t на A, t на B, точка на A, точка на B, толщина)


@dataclass(eq=False)
class Piece:
    """Кусок штриха: участок стороны A и участок стороны B напротив него."""

    a: Edge
    b: Edge
    samples: List[Sample]
    kind: str  # 'line' | 'arc' | 'blob'
    axis: Cubic
    width: float  # средняя толщина
    length: float  # длина оси
    t_start: Pt
    t_end: Pt
    ta: Tuple[float, float]
    tb: Tuple[float, float]
    axis_parts: List[Cubic] = field(default_factory=list, repr=False)


@dataclass(eq=False)
class Stroke:
    sid: int
    kind: str  # 'line' (прямой) | 'arc' (дуга) | 'blob' (пятно без оси) | 'dot' (точка)
    pieces: List[Piece]
    axis: List[Cubic]  # пусто для пятна
    patches: List[List[Pt]]  # многоугольники для показа
    w_min: float
    w_max: float
    w_mean: float
    length: float
    closed: bool = False
    hue: float = 0.0
    contour: int = -1  # для точки: номер её контура
    caps: Dict[int, Tuple[Pt, Pt]] = field(default_factory=dict, repr=False)  # 0/1 -> (точка, направление торца)
    tags: List[str] = field(default_factory=list)  # по сегменту оси: 'fit' | 'bridge' | 'ext' | 'cap'
    prof: List[Tuple[Pt, float]] = field(default_factory=list, repr=False)  # (середина A-B, толщина)

    def edge_ids(self) -> List[int]:
        ids = set()
        for p in self.pieces:
            ids.add(p.a.gid)
            ids.add(p.b.gid)
        return sorted(ids)


def fit_axis(m: List[Pt], flat_tol: float) -> Tuple[str, Cubic]:
    """Аппроксимирует измеренные середины отрезков прямой или кубикой Безье.

    В отличие от прежней версии, короткий набор из трёх точек не превращается
    автоматически в прямую. Для кривых используется параметризация по длине
    измеренной ломаной и аппроксимация с учётом касательных на концах.
    """
    if not m:
        p = (0.0, 0.0)
        return "line", line_cubic(p, p)

    # Удаляем подряд идущие практически совпадающие измерения: они ухудшают
    # параметризацию и могут сделать систему аппроксимации вырожденной.
    pts: List[Pt] = [m[0]]
    for q in m[1:]:
        if dist(pts[-1], q) > 1e-7:
            pts.append(q)
    m = pts
    if len(m) == 1:
        return "line", line_cubic(m[0], m[0])

    p0, p3 = m[0], m[-1]
    chord_vec = vsub(p3, p0)
    chord = math.hypot(chord_vec[0], chord_vec[1])
    if chord < 1e-6:
        # Замкнувшийся короткий фрагмент не имеет надёжного направления.
        return "arc", (p0, m[len(m) // 3], m[(2 * len(m)) // 3], p3)
    if len(m) == 2:
        return "line", line_cubic(p0, p3)

    dev = max(abs(vcross(chord_vec, vsub(q, p0))) / chord for q in m)
    if dev <= max(flat_tol, 0.01 * chord):
        return "line", line_cubic(p0, p3)

    # Параметры точек по длине ломаной, а не по равномерному индексу.
    d = [0.0]
    for i in range(1, len(m)):
        d.append(d[-1] + dist(m[i - 1], m[i]))
    total = d[-1]
    if total < 1e-8:
        return "line", line_cubic(p0, p3)
    ts = [x / total for x in d]

    def max_fit_error(c: Cubic) -> float:
        return max(dist(bez_pt(c, t), q) for t, q in zip(ts, m))

    # При трёх точках строим квадратичную кривую, преобразованную в кубическую.
    # Она точно проходит через среднее измерение и не получает неустойчивые ручки.
    if len(m) == 3:
        t = ts[1]
        den = 2.0 * (1.0 - t) * t
        if den > 1e-9:
            mt = 1.0 - t
            qmid = ((m[1][0] - mt * mt * p0[0] - t * t * p3[0]) / den,
                    (m[1][1] - mt * mt * p0[1] - t * t * p3[1]) / den)
            q1 = (p0[0] + (2.0 / 3.0) * (qmid[0] - p0[0]),
                  p0[1] + (2.0 / 3.0) * (qmid[1] - p0[1]))
            q2 = (p3[0] + (2.0 / 3.0) * (qmid[0] - p3[0]),
                  p3[1] + (2.0 / 3.0) * (qmid[1] - p3[1]))
            return "arc", (p0, q1, q2, p3)

    # Касательные берутся по крайним измеренным участкам. Это сохраняет
    # направление оси в местах, где фрагмент заканчивается у перемычки.
    t0 = vunit(vsub(m[1], m[0])) or vunit(chord_vec) or (1.0, 0.0)
    t1 = vunit(vsub(m[-1], m[-2])) or vunit(chord_vec) or (1.0, 0.0)

    # Сначала строим кубику с управляющими точками на касательных:
    # P1 = P0 + alpha*T0, P2 = P3 - beta*T1.
    # alpha и beta подбираются совместно методом наименьших квадратов.
    a11 = a12 = a22 = r1 = r2 = 0.0
    tangent_dot = vdot(t0, t1)
    for t, q in zip(ts[1:-1], m[1:-1]):
        mt = 1.0 - t
        b0 = mt * mt * mt
        b1 = 3.0 * mt * mt * t
        b2 = 3.0 * mt * t * t
        b3 = t * t * t
        base = ((b0 + b1) * p0[0] + (b2 + b3) * p3[0],
                (b0 + b1) * p0[1] + (b2 + b3) * p3[1])
        residual = vsub(q, base)
        a11 += b1 * b1
        a12 -= b1 * b2 * tangent_dot
        a22 += b2 * b2
        r1 += b1 * vdot(t0, residual)
        r2 -= b2 * vdot(t1, residual)

    det = a11 * a22 - a12 * a12
    constrained: Optional[Cubic] = None
    if abs(det) > 1e-12:
        alpha = (r1 * a22 - r2 * a12) / det
        beta = (a11 * r2 - a12 * r1) / det
        # Не допускаем отрицательные или чрезмерно длинные ручки: они часто
        # означают, что несколько точек описывают сложную форму, а не одну дугу.
        handle_limit = 2.0 * total
        alpha = max(0.0, min(handle_limit, alpha))
        beta = max(0.0, min(handle_limit, beta))
        p1 = (p0[0] + t0[0] * alpha, p0[1] + t0[1] * alpha)
        p2 = (p3[0] - t1[0] * beta, p3[1] - t1[1] * beta)
        constrained = (p0, p1, p2, p3)

    # Обычная свободная кубическая аппроксимация остаётся запасным вариантом
    # для кривых, чьи крайние касательные оценены нестабильно.
    free: Optional[Cubic] = None
    if len(m) >= 4:
        f11 = f12 = f22 = 0.0
        fr1 = [0.0, 0.0]
        fr2 = [0.0, 0.0]
        for t, q in zip(ts, m):
            mt = 1.0 - t
            b0, b1, b2, b3 = mt ** 3, 3 * mt * mt * t, 3 * mt * t * t, t ** 3
            f11 += b1 * b1
            f12 += b1 * b2
            f22 += b2 * b2
            for k in (0, 1):
                residual = q[k] - b0 * p0[k] - b3 * p3[k]
                fr1[k] += b1 * residual
                fr2[k] += b2 * residual
        fdet = f11 * f22 - f12 * f12
        if abs(fdet) > 1e-12:
            fp1 = tuple((f22 * fr1[k] - f12 * fr2[k]) / fdet for k in (0, 1))
            fp2 = tuple((f11 * fr2[k] - f12 * fr1[k]) / fdet for k in (0, 1))
            free = (p0, fp1, fp2, p3)  # type: ignore[assignment]

    candidates = [c for c in (constrained, free) if c is not None]
    if not candidates:
        return "arc", (p0, lerp(p0, p3, 1 / 3), lerp(p0, p3, 2 / 3), p3)

    # Предпочитаем касательно-согласованную кривую, пока её ошибка не намного
    # больше ошибки свободной аппроксимации. Это уменьшает изломы между частями.
    errors = {id(c): max_fit_error(c) for c in candidates}
    best = min(candidates, key=lambda c: errors[id(c)])
    if constrained is not None and best is not constrained:
        constrained_error = errors[id(constrained)]
        best_error = errors[id(best)]
        if constrained_error <= best_error * 1.15 + max(0.25, flat_tol * 0.25):
            best = constrained
    return "arc", best


def fit_axis_segments(m: List[Pt], flat_tol: float, max_error: float,
                      max_depth: int = 4) -> List[Cubic]:
    """Адаптивно аппроксимирует срединную линию одной или несколькими кубиками.

    Сложный изгиб не заставляется помещаться в одну кубику: если максимальное
    отклонение от измеренных середин слишком велико, набор делится в наиболее
    проблемной внутренней точке. Соседние кубики при этом имеют общий узел.
    """
    if len(m) <= 4:
        return [fit_axis(m, flat_tol)[1]]

    kind, curve = fit_axis(m, flat_tol)
    if kind == "line":
        return [curve]

    distances = [0.0]
    for a, b in zip(m, m[1:]):
        distances.append(distances[-1] + dist(a, b))
    total = distances[-1]
    if total <= 1e-8:
        return [curve]
    params = [d / total for d in distances]
    errors = [dist(bez_pt(curve, t), q) for t, q in zip(params, m)]
    worst = max(range(1, len(m) - 1), key=lambda i: errors[i])
    if errors[worst] <= max_error or max_depth <= 0:
        return [curve]

    # Не допускаем вырожденные фрагменты из двух точек: обе части должны
    # содержать хотя бы три измерения, если исходных данных достаточно.
    split = max(2, min(len(m) - 3, worst))
    if split < 2 or split > len(m) - 3:
        return [curve]
    left = fit_axis_segments(m[:split + 1], flat_tol, max_error, max_depth - 1)
    right = fit_axis_segments(m[split:], flat_tol, max_error, max_depth - 1)
    return left + right


def close_gaps(chain: List[Cubic], closed: bool, tol: float) -> List[Cubic]:
    """Соседние кубики оси, концы которых разошлись не больше чем на tol, сводятся в общий
    узел (середина щели); усы сдвигаются вместе с концами."""
    n = len(chain)
    if n < 2:
        return list(chain)
    segs = [list(c) for c in chain]
    for j in (range(n) if closed else range(1, n)):
        a, b = segs[(j - 1) % n], segs[j % n]
        if 1e-9 < dist(a[3], b[0]) <= tol:
            node = lerp(a[3], b[0], 0.5)
            da = vsub(node, a[3])
            db = vsub(node, b[0])
            a[2] = (a[2][0] + da[0], a[2][1] + da[1])
            a[3] = node
            b[1] = (b[1][0] + db[0], b[1][1] + db[1])
            b[0] = node
    return [tuple(c) for c in segs]  # type: ignore[misc]


def smooth_chain(chain: List[Cubic], closed: bool, snap_deg: float) -> List[Cubic]:
    """Сглаживает стыки соседних кубик оси: «усы» по обе стороны узла ложатся на одну
    прямую с узлом (длины усов сохраняются). Если эта касательная ближе snap_deg к
    горизонтали или вертикали, то есть узел стоит в экстремуме, она берётся точно по ним."""
    n = len(chain)
    if n < 2:
        return list(chain)
    segs = [list(c) for c in chain]
    for j in (range(n) if closed else range(1, n)):
        a, b = segs[(j - 1) % n], segs[j % n]
        ta = end_tangents(tuple(a))[1]  # type: ignore[arg-type]
        tb = end_tangents(tuple(b))[0]  # type: ignore[arg-type]
        t = vunit((ta[0] + tb[0], ta[1] + tb[1])) or ta
        if snap_deg > 0:
            ang = math.degrees(math.atan2(t[1], t[0]))
            for target in (0.0, 90.0, 180.0, -90.0):
                if abs((ang - target + 180.0) % 360.0 - 180.0) <= snap_deg:
                    r = math.radians(target)
                    t = (math.cos(r), math.sin(r))
                    break
        la = dist(a[2], a[3]) or dist(a[0], a[3]) / 3.0
        lb = dist(b[0], b[1]) or dist(b[0], b[3]) / 3.0
        a[2] = (a[3][0] - t[0] * la, a[3][1] - t[1] * la)
        b[1] = (b[0][0] + t[0] * lb, b[0][1] + t[1] * lb)
    return [tuple(c) for c in segs]  # type: ignore[misc]


def convex_hull(points: List[Pt]) -> List[Pt]:
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def half(seq):
        h: List[Pt] = []
        for p in seq:
            while len(h) >= 2 and vcross(vsub(h[-1], h[-2]), vsub(p, h[-2])) <= 0:
                h.pop()
            h.append(p)
        return h

    lo, up = half(pts), half(reversed(pts))
    return lo[:-1] + up[:-1]


def _reverse_cubic(c: Cubic) -> Cubic:
    return (c[3], c[2], c[1], c[0])


def _cubic_len(c: Cubic) -> float:
    f = flatten(c, 12)
    return sum(dist(a, b) for a, b in zip(f, f[1:]))


def _ray_may_hit(o: Pt, d: Pt, bb) -> bool:
    tmin, tmax = 0.0, 1e18
    for oo, dd, lo, hi in ((o[0], d[0], bb[0], bb[2]), (o[1], d[1], bb[1], bb[3])):
        if abs(dd) < 1e-12:
            if oo < lo or oo > hi:
                return False
        else:
            ta, tb = (lo - oo) / dd, (hi - oo) / dd
            if ta > tb:
                ta, tb = tb, ta
            if ta > tmin:
                tmin = ta
            if tb < tmax:
                tmax = tb
            if tmin > tmax:
                return False
    return True


def _poly_eval_ascending(coeffs: List[float], x: float) -> float:
    """Вычисляет полином с коэффициентами в порядке возрастания степени."""
    value = 0.0
    for c in reversed(coeffs):
        value = value * x + c
    return value


def _poly_roots_interval(coeffs: List[float], lo: float = 0.0, hi: float = 1.0) -> List[float]:
    """Все вещественные корни полинома на [lo, hi], включая касательные корни.

    Для степеней до пяти используем рекурсивное разбиение по корням производной.
    Между соседними корнями производной полином монотонен, поэтому смена знака
    обнаруживает каждый простой корень, а проверка критических точек — кратные.
    Это надёжнее одиночного старта Ньютона около приблизительной точки пересечения.
    """
    if hi < lo:
        lo, hi = hi, lo
    c = [float(x) for x in coeffs]
    if not c:
        return []
    scale = max(abs(x) for x in c)
    if scale == 0.0:
        return []
    c = [x / scale for x in c]
    while len(c) > 1 and abs(c[-1]) <= 1e-14:
        c.pop()
    degree = len(c) - 1
    if degree <= 0:
        return []
    if degree == 1:
        x = -c[0] / c[1]
        return [min(hi, max(lo, x))] if lo - 1e-12 <= x <= hi + 1e-12 else []

    deriv = [i * c[i] for i in range(1, len(c))]
    critical = _poly_roots_interval(deriv, lo, hi)
    knots = [lo]
    for x in critical:
        if x - knots[-1] > 1e-10:
            knots.append(x)
    if hi - knots[-1] > 1e-10:
        knots.append(hi)
    elif knots[-1] != hi:
        knots[-1] = hi

    value_tol = 2e-10
    roots: List[float] = []
    values = [_poly_eval_ascending(c, x) for x in knots]
    for x, fx in zip(knots, values):
        if abs(fx) <= value_tol:
            roots.append(x)

    for a, b, fa, fb in zip(knots, knots[1:], values, values[1:]):
        if fa == 0.0 or fb == 0.0 or fa * fb > 0.0:
            continue
        left, right = a, b
        fl = fa
        for _ in range(64):
            mid = 0.5 * (left + right)
            fm = _poly_eval_ascending(c, mid)
            if abs(fm) <= 2e-15 or right - left <= 2e-14:
                left = right = mid
                break
            if fl * fm <= 0.0:
                right = mid
            else:
                left, fl = mid, fm
        roots.append(0.5 * (left + right))

    roots.sort()
    unique: List[float] = []
    for x in roots:
        x = min(hi, max(lo, x))
        if not unique or abs(x - unique[-1]) > 2e-7:
            unique.append(x)
        else:
            unique[-1] = 0.5 * (unique[-1] + x)
    return unique


def _cubic_power_coeffs(p: Cubic) -> Tuple[List[float], List[float]]:
    """Коэффициенты x(t), y(t) кубики Безье в степенном базисе."""
    def one(k: int) -> List[float]:
        p0, p1, p2, p3 = (q[k] for q in p)
        return [p0,
                3.0 * (p1 - p0),
                3.0 * (p0 - 2.0 * p1 + p2),
                -p0 + 3.0 * p1 - 3.0 * p2 + p3]
    return one(0), one(1)


def _cross_curve_poly(p: Cubic, origin: Pt, direction: Pt) -> List[float]:
    """Полином cross(B(t)-origin, direction)."""
    xs, ys = _cubic_power_coeffs(p)
    xs[0] -= origin[0]
    ys[0] -= origin[1]
    return [xs[i] * direction[1] - ys[i] * direction[0] for i in range(4)]


def _cubic_nearest_param(p: Cubic, point: Pt) -> Tuple[float, Pt, float]:
    """Глобально ближайшая точка кубики к point: (distance, point, t).

    Стационарные точки квадрата расстояния — корни полинома пятой степени
    (B(t)-point)·B'(t). Проверяем все корни и оба конца кривой.
    """
    xs, ys = _cubic_power_coeffs(p)
    xs[0] -= point[0]
    ys[0] -= point[1]
    dx = [xs[i] * i for i in range(1, 4)]
    dy = [ys[i] * i for i in range(1, 4)]
    poly = [0.0] * 6
    for a, da in ((xs, dx), (ys, dy)):
        for i, av in enumerate(a):
            for j, dv in enumerate(da):
                poly[i + j] += av * dv
    candidates = [0.0, 1.0] + _poly_roots_interval(poly, 0.0, 1.0)
    best_d = float("inf")
    best_q = p[0]
    best_t = 0.0
    for t in candidates:
        q = bez_pt(p, t)
        d = dist(point, q)
        if d < best_d:
            best_d, best_q, best_t = d, q, t
    return best_d, best_q, best_t


def _ray_edge(e: Edge, o: Pt, d: Pt, eps: float) -> Optional[Tuple[float, float]]:
    """Ближайшее пересечение луча o+s*d (s > eps) с ребром: (s, t).

    Для прямых используется точное пересечение отрезков. Для кубики решается
    уравнение пересечения прямой с Безье и проверяются ВСЕ корни, в том числе
    касательные. d обычно единичная нормаль, но поддерживается и произвольный d.
    """
    dd = vdot(d, d)
    if dd < 1e-20:
        return None
    if e.kind == "line":
        p0, p1 = e.pts[0], e.pts[3]
        hit = _seg_ray(o, d, p0, p1)
        if hit is None:
            return None
        s, u = hit
        if s <= eps or u < -1e-8 or u > 1.0 + 1e-8:
            return None
        return s, min(1.0, max(0.0, u))

    roots = _poly_roots_interval(_cross_curve_poly(e.pts, o, d), 0.0, 1.0)
    best: Optional[Tuple[float, float]] = None
    dlen = math.sqrt(dd)
    for t in roots:
        q = bez_pt(e.pts, t)
        delta = vsub(q, o)
        # Отсекаем численные корни, которые не лежат на прямой.
        if abs(vcross(delta, d)) / dlen > max(1e-7, e.length * 1e-10):
            continue
        along = vdot(delta, d) / dd
        if along <= eps:
            continue
        if best is None or along < best[0]:
            best = (along, t)
    return best


def _segment_edge_params(p: Pt, q: Pt, e: Edge) -> List[float]:
    """Параметры пересечения отрезка p-q с ребром контура (в координатах отрезка)."""
    r = vsub(q, p)
    rr = vdot(r, r)
    if rr < 1e-20:
        return []
    if (max(p[0], q[0]) < e.bbox[0] or min(p[0], q[0]) > e.bbox[2] or
            max(p[1], q[1]) < e.bbox[1] or min(p[1], q[1]) > e.bbox[3]):
        return []

    hits: List[float] = []
    if e.kind == "line":
        a, b = e.pts[0], e.pts[3]
        edge_v = vsub(b, a)
        den = vcross(r, edge_v)
        ap = vsub(a, p)
        scale = max(math.sqrt(rr), e.length, 1.0)
        tol = 1e-10 * scale
        if abs(den) > 1e-12 * scale * scale:
            u = vcross(ap, edge_v) / den
            v = vcross(ap, r) / den
            if -1e-8 <= u <= 1.0 + 1e-8 and -1e-8 <= v <= 1.0 + 1e-8:
                hits.append(min(1.0, max(0.0, u)))
        elif abs(vcross(ap, r)) <= tol:
            # Коллинеарное наложение: включаем границы общего участка.
            hits.extend((vdot(vsub(a, p), r) / rr, vdot(vsub(b, p), r) / rr))
        return [u for u in hits if -1e-8 <= u <= 1.0 + 1e-8]

    # cross(B(t)-p, q-p) = 0; кратные корни включаются решателем.
    roots = _poly_roots_interval(_cross_curve_poly(e.pts, p, r), 0.0, 1.0)
    for t in roots:
        x = bez_pt(e.pts, t)
        u = vdot(vsub(x, p), r) / rr
        if -1e-8 <= u <= 1.0 + 1e-8:
            hits.append(min(1.0, max(0.0, u)))
    return hits


def _segment_boundary_params(p: Pt, q: Pt, edges: List[Edge]) -> List[float]:
    values = [0.0, 1.0]
    for e in edges:
        values.extend(_segment_edge_params(p, q, e))
    values.sort()
    out: List[float] = []
    for u in values:
        u = min(1.0, max(0.0, u))
        if not out or u - out[-1] > 1e-7:
            out.append(u)
    return out


def _segment_inside(p: Pt, q: Pt, edges: List[Edge], polys: List[List[Pt]]) -> bool:
    """Точная по пересечениям проверка: каждый открытый интервал отрезка в материале."""
    if dist(p, q) < 1e-9:
        return winding_number(p, polys) != 0
    cuts = _segment_boundary_params(p, q, edges)
    for a, b in zip(cuts, cuts[1:]):
        if b - a <= 1e-8:
            continue
        # Несколько внутренних контрольных точек защищают от вырожденного касания
        # или численно почти совпавшей границы, не заменяя поиск пересечений.
        for f in (0.25, 0.5, 0.75):
            if winding_number(lerp(p, q, a + (b - a) * f), polys) == 0:
                return False
    return True


def _segment_exit_distance(p: Pt, d: Pt, limit: float,
                           edges: List[Edge], polys: List[List[Pt]]) -> float:
    """Первое расстояние, после которого луч покидает материал; касания не считаются выходом."""
    if limit <= 0.0 or winding_number(p, polys) == 0:
        return 0.0
    q = (p[0] + d[0] * limit, p[1] + d[1] * limit)
    cuts = _segment_boundary_params(p, q, edges)
    for a, b in zip(cuts, cuts[1:]):
        if b - a <= 1e-8:
            continue
        mid = (a + b) * 0.5
        if winding_number(lerp(p, q, mid), polys) == 0:
            return a * limit
    return limit


class _StrokeFinder:
    def __init__(self, a: "Analysis", upm: int, prm: Params):
        self.a, self.upm, self.prm = a, upm, prm
        self.edges = a.edges
        self.cos_dev = math.cos(math.radians(prm.max_dev))
        self.eps = max(0.05, upm * 0.00005)
        self._excl: Dict[Tuple[int, int], set] = {}
        self.w_est = self.estimate_width()

    def estimate_width(self) -> float:
        """Типичная толщина штриха глифа: нижняя квартиль первых попаданий лучей по нормалям.
        От неё зависит шаг выборки: короткие детали строчных (рука f, перекладина t) должны
        получать столько же лучей, сколько длинные детали прописных."""
        ws: List[float] = []
        for A in self.edges:
            for t in (0.25, 0.5, 0.75):
                o, d = A.point(t), A.normal(t)
                best = None
                for e in self.edges:
                    if e is A or not _ray_may_hit(o, d, e.bbox):
                        continue
                    h = _ray_edge(e, o, d, self.eps)
                    if h is not None and (best is None or h[0] < best[0]):
                        best = (h[0], e, h[1])
                if best is not None:
                    nB = best[1].normal(best[2])
                    if -(d[0] * nB[0] + d[1] * nB[1]) >= self.cos_dev:
                        ws.append(best[0])
        if not ws:
            return self.upm * 0.1
        ws.sort()
        return ws[len(ws) // 4]

    # --- лучи ------------------------------------------------------------------
    @staticmethod
    def _neighbors(e: Edge) -> set:
        res = {e.gid}
        if e.v_start:
            res.add(e.v_start.edge_in.gid)
        if e.v_end:
            res.add(e.v_end.edge_out.gid)
        return res

    def _excluded(self, A: Edge, B: Edge) -> set:
        key = (A.gid, B.gid)
        s = self._excl.get(key)
        if s is None:
            s = self._neighbors(A) | self._neighbors(B)
            self._excl[key] = s
        return s

    def probe(self, A: Edge, t: float):
        """Луч из A(t) внутрь материала. Возвращает (B, tB, a, b, толщина) или None."""
        o = A.point(t)
        d = A.normal(t)
        best = None
        for e in self.edges:
            if e is A or not _ray_may_hit(o, d, e.bbox):
                continue
            h = _ray_edge(e, o, d, self.eps)
            if h is not None and (best is None or h[0] < best[0]):
                best = (h[0], e, h[1])
        if best is None:
            return None
        _, B, tb = best
        if B.kind != A.kind and not self.prm.allow_mixed:
            return None  # прямая с дугой: ошибочный штрих, оси не делаем
        nB = B.normal(tb)
        if -(d[0] * nB[0] + d[1] * nB[1]) < self.cos_dev:
            return None  # стороны не обращены друг к другу
        b = B.point(tb)
        w = dist(o, b)
        if w < 2 * self.eps:
            return None
        # A и B замыкаются общими соседями в четырёхугольник, и обе короче расстояния между ними:
        # это два торца короткой стойки (i, l, перекладина), а не стороны штриха
        if max(A.length, B.length) < 0.9 * w and len((self._neighbors(A) & self._neighbors(B)) - {A.gid, B.gid}) >= 2:
            return None
        m = ((o[0] + b[0]) / 2, (o[1] + b[1]) / 2)
        thr = self.prm.disc_slack * w / 2.0
        thr2 = thr * thr
        excl = self._excluded(A, B)
        for e in self.edges:  # круг с диаметром o-b должен быть пуст
            if e.gid in excl:
                continue
            bb = e.bbox
            dx = max(bb[0] - m[0], 0.0, m[0] - bb[2])
            dy = max(bb[1] - m[1], 0.0, m[1] - bb[3])
            if dx * dx + dy * dy >= thr2:
                continue
            if dist_to_polyline(m, e.poly) < thr:
                return None
        return (B, tb, o, b, w)

    @staticmethod
    def _key(s) -> int:
        return -1 if s is None else s[0].gid

    def scan_edge(self, A: Edge) -> List[list]:
        """Серии подряд идущих лучей из A, попавших в одно и то же ребро."""
        step = self.w_est / (5.0 if A.kind == "line" else 6.0)  # шаг от толщины, а не от размера em
        n = max(6, min(60, int(math.ceil(A.length / step))))
        ts = [i / n for i in range(n + 1)]
        st = [self.probe(A, t) for t in ts]
        seq = []
        for i in range(n + 1):
            seq.append((ts[i], st[i]))
            if i < n and self._key(st[i]) != self._key(st[i + 1]):
                lo, slo, hi, shi = ts[i], st[i], ts[i + 1], st[i + 1]
                klo = self._key(slo)
                for _ in range(8):  # уточняем границу делением пополам
                    tm = (lo + hi) / 2
                    sm = self.probe(A, tm)
                    if self._key(sm) == klo:
                        lo, slo = tm, sm
                    else:
                        hi, shi = tm, sm
                seq.append((lo, slo))
                seq.append((hi, shi))
        runs, cur = [], []
        for t, s in seq:
            k = self._key(s)
            if k < 0 or (cur and self._key(cur[-1][1]) != k):
                if len(cur) > 1:
                    runs.append(cur)
                cur = []
            if k >= 0:
                cur.append((t, s))
        if len(cur) > 1:
            runs.append(cur)
        return runs

    # --- куски -------------------------------------------------------------------
    def make_piece(self, A: Edge, run: list) -> Optional[Piece]:
        B = run[0][1][0]
        samples: List[Sample] = [(t, s[1], s[2], s[3], s[4]) for t, s in run]
        m = [((s[2][0] + s[3][0]) / 2, (s[2][1] + s[3][1]) / 2) for s in samples]
        W = sum(s[4] for s in samples) / len(samples)
        La = sum(dist(m[i], m[i + 1]) for i in range(len(m) - 1))
        kind, axis = fit_axis(m, self.prm.flat_tol)
        axis_parts = ([axis] if kind == "line" else
                      fit_axis_segments(m, self.prm.flat_tol, max(1.5 * self.prm.flat_tol, 0.05 * W)))
        # короткий кусок обычно пятно (середины лучей круглой точки сливаются, направление оси
        # неизвестно). Но у пары почти параллельных прямых сторон направление оси известно точно,
        # поэтому зажатая между стойками диагональ (и, й, N) остаётся штрихом
        parallel = A.kind == "line" and B.kind == "line" and abs(vcross(A.t_in, B.t_in)) < 0.26
        if La < (0.1 if parallel else 0.3) * W:
            kind = "blob"
        extent = max(A.length * (samples[-1][0] - samples[0][0]),
                     B.length * (max(s[1] for s in samples) - min(s[1] for s in samples)))
        if kind == "blob" and extent < 0.2 * W:
            return None  # шум: лучи у самой границы рёбер
        t0 = end_tangents(axis_parts[0])[0]
        t1 = end_tangents(axis_parts[-1])[1]
        tbs = [s[1] for s in samples]
        return Piece(A, B, samples, kind, axis, W, La, t0, t1,
                     (samples[0][0], samples[-1][0]), (min(tbs), max(tbs)), axis_parts)

    def collect(self) -> List[Piece]:
        pieces: List[Piece] = []
        for A in self.edges:
            for run in self.scan_edge(A):
                p = self.make_piece(A, run)
                if p is not None:
                    pieces.append(p)
        # (A->B) и (B->A) описывают один и тот же кусок: оставляем длинный
        order = sorted(range(len(pieces)), key=lambda i: -pieces[i].length)
        keep = [True] * len(pieces)
        for ii, i in enumerate(order):
            if not keep[i]:
                continue
            P = pieces[i]
            for j in order[ii + 1:]:
                Q = pieces[j]
                if keep[j] and Q.a is P.b and Q.b is P.a:
                    lo, hi = max(P.ta[0], Q.tb[0]), min(P.ta[1], Q.tb[1])
                    short = min(P.ta[1] - P.ta[0], Q.tb[1] - Q.tb[0])
                    if hi - lo >= 0.5 * short:
                        keep[j] = False
        return [p for p, k in zip(pieces, keep) if k]

    # --- склейка -----------------------------------------------------------------
    @staticmethod
    def _outward(P: Piece, which: int) -> Pt:
        return (-P.t_start[0], -P.t_start[1]) if which == 0 else P.t_end

    @staticmethod
    def _turn(P: Piece) -> int:
        c = vcross(P.t_start, P.t_end)
        return 0 if abs(c) < 0.02 else (1 if c > 0 else -1)

    def _gap_inside(self, p: Pt, q: Pt) -> bool:
        """Проверяет весь предполагаемый мост, а не только три фиксированные точки.

        Шаг выборки привязан к оценённой толщине штриха: узкая полость или вырез
        между тремя прежними контрольными точками больше не остаётся незамеченным.
        """
        return _segment_inside(p, q, self.a.edges, self.a.polys)

    @staticmethod
    def _adjacent_side_join(P: Piece, Q: Piece, max_angle: float = 8.0) -> bool:
        """Проверяет два коротких фрагмента одной стойки.

        Допуск склейки немного расширяется только в частном случае:
        - оба фрагмента являются прямыми срединными участками;
        - они имеют одну общую длинную прямую сторону контура;
        - противоположные стороны являются соседними кривыми одного контура;
        - соседние кривые соединены гладким узлом;
        - концы срединных участков практически совпадают;
        - оба направления осей согласованы с общей прямой стенкой.

        Это позволяет сохранить вертикальный штрих в g, где пара участков
        по отдельности короче порога blob_ratio. Общие угловые допуски не меняются.
        """
        shared = [edge for edge in (P.a, P.b) if edge is Q.a or edge is Q.b]
        if len(shared) != 1:
            return False

        shared_edge = shared[0]
        other_p = P.b if P.a is shared_edge else P.a
        other_q = Q.b if Q.a is shared_edge else Q.a

        if other_p.contour != other_q.contour:
            return False
        if shared_edge.kind != "line" or other_p.kind != "curve" or other_q.kind != "curve":
            return False
        if shared_edge.length < 2.0 * max(P.length, Q.length):
            return False

        shared_tangent = shared_edge.tangent(0.5)
        axis_p = vunit(vsub(P.axis[3], P.axis[0]))
        axis_q = vunit(vsub(Q.axis[3], Q.axis[0]))
        if axis_p is None or axis_q is None:
            return False
        limit = math.sin(math.radians(max_angle))
        if (abs(vcross(shared_tangent, axis_p)) > limit or
                abs(vcross(shared_tangent, axis_q)) > limit):
            return False

        common_vertices = [v for v in (other_p.v_start, other_p.v_end)
                           if v is not None and
                           (v is other_q.v_start or v is other_q.v_end)]
        if not common_vertices:
            return False
        if any(v.kind != "smooth" or abs(v.angle) > 10.0 for v in common_vertices):
            return False

        endpoint_gap = min(
            dist(P.axis[i], Q.axis[j])
            for i in (0, 3) for j in (0, 3)
        )
        return endpoint_gap <= max(0.5, 0.02 * max(P.width, Q.width))

    def compatible(self, P: Piece, Q: Piece, allow_stub: bool = False) -> bool:
        """allow_stub=False: склеиваются только прямая с прямой и дуга с дугой.
        allow_stub=True: допускается дуга с короткой прямой вставкой."""
        prm = self.prm
        wmax = max(P.width, Q.width)
        best = None
        for kp in (0, 1):
            pe = P.axis[0] if kp == 0 else P.axis[3]
            for kq in (0, 1):
                qe = Q.axis[0] if kq == 0 else Q.axis[3]
                d = dist(pe, qe)
                if best is None or d < best[0]:
                    best = (d, kp, kq, pe, qe)
        d, kp, kq, pe, qe = best
        # толщина должна быть непрерывной именно в месте стыка (у контрастных дуг
        # она вдоль штриха меняется в разы, поэтому средние значения не сравниваем)
        wp = P.samples[0][4] if kp == 0 else P.samples[-1][4]
        wq = Q.samples[0][4] if kq == 0 else Q.samples[-1][4]
        if max(wp, wq) > 1.5 * min(wp, wq):
            return False
        if P.kind == "line" and Q.kind == "line" and not allow_stub:
            u = vunit(vsub(P.axis[3], P.axis[0]))
            v = vunit(vsub(Q.axis[3], Q.axis[0]))
            if not u or not v:
                return False
            angle_error = math.degrees(math.atan2(abs(vcross(u, v)), abs(vdot(u, v))))
            if angle_error > prm.line_merge_deg and not self._adjacent_side_join(P, Q):
                return False
            uu = u if P.length >= Q.length else v
            g = vsub(qe, pe)
            if abs(vdot(g, uu)) > prm.gap_factor * wmax:
                return False
            ends4 = [P.axis[0], P.axis[3], Q.axis[0], Q.axis[3]]
            f0, f1 = max(((x, y) for x in ends4 for y in ends4), key=lambda xy: dist(xy[0], xy[1]))
            w = vunit(vsub(f1, f0))
            if not w or any(abs(vcross(vsub(q, f0), w)) > prm.line_merge_off * wmax for q in ends4):
                return False  # объединение не ложится на одну прямую (стороны V, A, M, ступенька Ц, Щ)
        else:  # дуга с дугой или (allow_stub) дуга с короткой прямой вставкой
            if (P.kind == "line") != (Q.kind == "line") and not allow_stub:
                return False
            if P.kind == "line" and Q.kind == "line":
                return False
            if d > wmax:
                return False
            if abs(angle_deg(self._outward(P, kp), (-self._outward(Q, kq)[0], -self._outward(Q, kq)[1]))) > prm.merge_deg:
                return False
            if P.kind == "arc" and Q.kind == "arc":
                sp = self._turn(P) * (1 if kp == 1 else -1)
                sq = self._turn(Q) * (1 if kq == 0 else -1)
                if sp * sq < 0:
                    return False
        if d > 0.25 * wmax and not self._gap_inside(pe, qe):
            return False
        return True

    @staticmethod
    def _chains(pieces: List[Piece], w: float, merge_deg: float = 45.0) -> List[Tuple[List[Piece], List[Cubic], List[Piece]]]:
        """Собирает только действительно примыкающие фрагменты одной дуги.

        Расстояние само по себе не считается достаточным основанием для склейки:
        дополнительно проверяются направление касательных и локальная толщина.
        Разрыв, который нельзя безопасно закрыть, остаётся отдельной осью и может
        быть обработан позднее общим соединителем.
        """
        rest = list(pieces)
        out: List[Tuple[List[Piece], List[Cubic], List[Piece]]] = []
        max_gap = 0.35 * max(w, 1e-6)
        angle_limit = max(1.0, merge_deg)

        def ends(p):
            return (p.axis[0], p.axis[3])

        def oriented_parts(p: Piece, reverse: bool = False) -> List[Cubic]:
            parts = p.axis_parts or [p.axis]
            return [_reverse_cubic(c) for c in reversed(parts)] if reverse else list(parts)

        def endpoint_width(p: Piece, at_start: bool) -> float:
            return p.samples[0][4] if at_start else p.samples[-1][4]

        while rest:
            if len(rest) == 1:
                # Не выбрасываем адаптивную аппроксимацию: одиночная кривая может
                # состоять из нескольких кубик, если одна кубика не укладывается в допуск.
                only = rest[0]
                out.append(([only], list(only.axis_parts or [only.axis]), []))
                break
            best = None
            for p in rest:  # начало цепочки: самый свободный конец
                for k, e in enumerate(ends(p)):
                    dm = min(dist(e, q) for r in rest if r is not p for q in ends(r))
                    if best is None or dm > best[0]:
                        best = (dm, p, k)
            _, start, k = best
            first_parts = oriented_parts(start, reverse=(k == 1))
            chain_p = [start]
            chain_c = list(first_parts)
            chain_end_width = endpoint_width(start, at_start=(k == 1))
            rest.remove(start)

            while True:
                E = chain_c[-1][3]
                tangent_end = end_tangents(chain_c[-1])[1]
                options = []
                for r in rest:
                    for kk, e in enumerate(ends(r)):
                        gap = dist(E, e)
                        if gap > max_gap:
                            continue
                        next_parts = oriented_parts(r, reverse=(kk == 1))
                        tangent_next = end_tangents(next_parts[0])[0]
                        turn = abs(angle_deg(tangent_end, tangent_next))
                        if turn > angle_limit:
                            continue
                        join_width = endpoint_width(r, at_start=(kk == 0))
                        far_width = endpoint_width(r, at_start=(kk == 1))
                        if min(chain_end_width, join_width) <= 1e-6:
                            continue
                        width_ratio = max(chain_end_width, join_width) / min(chain_end_width, join_width)
                        if width_ratio > 1.5:
                            continue
                        # Выбираем не просто ближайший фрагмент, а наиболее
                        # согласованный по расстоянию, касательной и толщине.
                        score = (gap / max(w, 1e-6)
                                 + 0.25 * turn / angle_limit
                                 + 0.15 * abs(math.log(width_ratio)))
                        options.append((score, r, kk, next_parts, far_width))
                if not options:
                    break
                _, r, kk, next_parts, far_width = min(options, key=lambda item: item[0])
                chain_c.extend(next_parts)
                chain_p.append(r)
                chain_end_width = far_width
                rest.remove(r)

            poly = [q for c in chain_c for q in flatten(c, 8)]
            dups = [r for r in rest if all(dist_to_polyline(e, poly) <= 0.7 * w for e in ends(r))]
            for r in dups:
                rest.remove(r)
            out.append((chain_p, chain_c, dups))
        return out

    @staticmethod
    def _patch(p: Piece) -> List[Pt]:
        return [s[2] for s in p.samples] + [s[3] for s in reversed(p.samples)]

    def build(self, pieces: List[Piece]) -> List[Stroke]:
        prm = self.prm
        cand = [p for p in pieces if p.kind != "blob"]
        parent = list(range(len(cand)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def collinear(idxs: List[int]) -> bool:
            """Концы осей всех кусков группы лежат около одной прямой."""
            pts = [e for k in idxs for e in (cand[k].axis[0], cand[k].axis[3])]
            f0, f1 = max(((x, y) for x in pts for y in pts), key=lambda xy: dist(xy[0], xy[1]))
            w = vunit(vsub(f1, f0))
            if not w:
                return True
            wm = sum(cand[k].width for k in idxs) / len(idxs)
            if not all(abs(vcross(vsub(q, f0), w)) <= 1.2 * self.prm.line_merge_off * wm for q in pts):
                return False
            # и ось каждого достаточно длинного куска смотрит в ту же сторону, что общая прямая
            # (на большом зазоре отклонение в 0.6 толщины почти не видно, а кусок уже повёрнут)
            lim = math.sin(math.radians(1.5 * self.prm.line_merge_deg))
            for k in idxs:
                dk = vunit(vsub(cand[k].axis[3], cand[k].axis[0]))
                if dk and cand[k].length >= 0.5 * cand[k].width and abs(vcross(dk, w)) > lim:
                    return False
            return True

        # проход 1: прямая с прямой, дуга с дугой. Пары по возрастанию зазора; объединение прямых
        # принимается, только если вся группа остаётся на одной прямой (иначе цепочка кусков,
        # каждый из которых чуть повёрнут к соседу, уходит по диагонали: перекладина f с завитком)
        pairs = []
        for i in range(len(cand)):
            for j in range(i + 1, len(cand)):
                if self.compatible(cand[i], cand[j]):
                    gap = min(dist(x, y) for x in (cand[i].axis[0], cand[i].axis[3])
                              for y in (cand[j].axis[0], cand[j].axis[3]))
                    pairs.append((gap, i, j))
        pairs.sort()
        members: Dict[int, List[int]] = {i: [i] for i in range(len(cand))}
        for _, i, j in pairs:
            ri, rj = find(i), find(j)
            if ri == rj:
                continue
            merged = members[ri] + members[rj]
            if all(cand[k].kind == "line" for k in merged) and not collinear(merged):
                continue
            parent[rj] = ri
            members[ri] = merged
            del members[rj]

        def group_stats(idxs):
            ps = [cand[i] for i in idxs]
            ws = [s[4] for p in ps for s in p.samples]
            if all(p.kind != "arc" for p in ps):
                pts = [e for p in ps for e in (p.axis[0], p.axis[3])]
                ln = max(dist(x, y) for x in pts for y in pts)
            else:
                ln = sum(p.length for p in ps)
            return ln, sum(ws) / len(ws)

        # проход 2: совсем короткая прямая между дугами (спинка S) входит в дугу
        by_root: Dict[int, List[int]] = {}
        for i in range(len(cand)):
            by_root.setdefault(find(i), []).append(i)

        # Группа из коротких прямых фрагментов может быть настоящей стойкой,
        # а не короткой вставкой между дугами. Если склейка подтверждена
        # общей длинной стенкой и гладким узлом контура, не поглощаем её
        # соседней дугой на следующем проходе.
        protected_roots = set()
        for root, idxs in by_root.items():
            group_pieces = [cand[i] for i in idxs]
            if len(group_pieces) < 2 or any(p.kind != "line" for p in group_pieces):
                continue
            if any(self._adjacent_side_join(group_pieces[i], group_pieces[j])
                   for i in range(len(group_pieces))
                   for j in range(i + 1, len(group_pieces))):
                protected_roots.add(root)

        for root, idxs in list(by_root.items()):
            if root in protected_roots:
                continue
            if any(cand[i].kind != "line" for i in idxs):
                continue
            ln, wm = group_stats(idxs)
            if ln > 1.0 * wm:
                continue
            best = None
            for i in idxs:
                for j in range(len(cand)):
                    if cand[j].kind == "line" or find(j) == find(i):
                        continue
                    if self.compatible(cand[i], cand[j], allow_stub=True):
                        gap = min(dist(x, y) for x in (cand[i].axis[0], cand[i].axis[3])
                                  for y in (cand[j].axis[0], cand[j].axis[3]))
                        if best is None or gap < best[0]:
                            best = (gap, j)
            if best is not None:
                parent[find(idxs[0])] = find(best[1])
        groups: Dict[int, List[Piece]] = {}
        for i, p in enumerate(cand):
            groups.setdefault(find(i), []).append(p)

        # микрокуски (очень короткие рёбра у экстремумов контрастных дуг) присоединяем
        # к ближайшему концу штриха, если толщина в месте стыка непрерывна
        loose: List[Piece] = []
        for p in pieces:
            if p.kind != "blob":
                continue
            best = None
            for i, q in enumerate(cand):
                for kp in (0, 1):
                    pe = p.axis[0] if kp == 0 else p.axis[3]
                    wp = p.samples[0][4] if kp == 0 else p.samples[-1][4]
                    for kq in (0, 1):
                        qe = q.axis[0] if kq == 0 else q.axis[3]
                        wq = q.samples[0][4] if kq == 0 else q.samples[-1][4]
                        d = dist(pe, qe)
                        if d <= 0.3 * max(wp, wq) and max(wp, wq) <= 1.5 * min(wp, wq) \
                                and (best is None or d < best[0]):
                            best = (d, i)
            if best is None:
                loose.append(p)
            else:
                groups[find(best[1])].append(p)
        pieces = [p for p in pieces if p.kind != "blob"] + loose

        strokes: List[Stroke] = []
        blobs: List[Tuple[List[Piece], List[Pt]]] = []  # (куски, точки)
        for ps in groups.values():
            ws = [s[4] for p in ps for s in p.samples]
            w_min, w_max, w_mean = min(ws), max(ws), sum(ws) / len(ws)
            if all(p.kind != "arc" for p in ps):
                kind = "line"
                pts = [e for p in ps if p.kind != "blob" for e in (p.axis[0], p.axis[3])]
                a0, a1 = max(((x, y) for x in pts for y in pts), key=lambda xy: dist(xy[0], xy[1]))
                axis = [line_cubic(a0, a1)]
                length = dist(a0, a1)
            else:
                blob_ps = [p for p in ps if p.kind == "blob"]
                for ci, (cp, cc, dups) in enumerate(
                        self._chains([p for p in ps if p.kind != "blob"], w_mean, prm.merge_deg)):
                    pcs = cp + dups + (blob_ps if ci == 0 else [])
                    cws = [q[4] for p in pcs for q in p.samples]
                    cmean = sum(cws) / len(cws)
                    clen = sum(_cubic_len(c) for c in cc)
                    if prm.blob_ratio > 0 and clen < prm.blob_ratio * cmean:
                        blobs.append((pcs, [q for p in pcs for sm in p.samples for q in (sm[2], sm[3])]))
                        continue
                    join_tolerance = 0.35 * cmean
                    closed = len(cc) > 1 and dist(cc[0][0], cc[-1][3]) <= join_tolerance
                    axis = close_gaps(cc, closed, join_tolerance)
                    if prm.smooth_joints:
                        axis = smooth_chain(axis, closed, prm.snap_deg)
                    strokes.append(Stroke(0, "arc", pcs, axis, [self._patch(p) for p in pcs],
                                          min(cws), max(cws), cmean, clen, closed))
                continue
            if prm.blob_ratio > 0 and length < prm.blob_ratio * w_mean:
                blobs.append((ps, [q for p in ps for s in p.samples for q in (s[2], s[3])]))
                continue
            strokes.append(Stroke(0, kind, ps, axis, [self._patch(p) for p in ps],
                                  w_min, w_max, w_mean, length, False))
        for p in pieces:
            if p.kind == "blob":
                blobs.append(([p], [q for s in p.samples for q in (s[2], s[3])]))

        # близкие пятна объединяем
        def bb(pts):
            xs, ys = [q[0] for q in pts], [q[1] for q in pts]
            return min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1

        bparent = list(range(len(blobs)))

        def bfind(i):
            while bparent[i] != i:
                bparent[i] = bparent[bparent[i]]
                i = bparent[i]
            return i

        boxes = [bb(b[1]) for b in blobs]
        for i in range(len(blobs)):
            for j in range(i + 1, len(blobs)):
                x0, y0 = max(boxes[i][0], boxes[j][0]), max(boxes[i][1], boxes[j][1])
                x1, y1 = min(boxes[i][2], boxes[j][2]), min(boxes[i][3], boxes[j][3])
                if x1 > x0 and y1 > y0:
                    ov = (x1 - x0) * (y1 - y0)
                    ar = lambda b: (b[2] - b[0]) * (b[3] - b[1])
                    if ov >= 0.3 * min(ar(boxes[i]), ar(boxes[j])):
                        bparent[bfind(j)] = bfind(i)
        bgroups: Dict[int, List[int]] = {}
        for i in range(len(blobs)):
            bgroups.setdefault(bfind(i), []).append(i)
        for idxs in bgroups.values():
            ps = [p for i in idxs for p in blobs[i][0]]
            pts = [q for i in idxs for q in blobs[i][1]]
            ws = [s[4] for p in ps for s in p.samples]
            strokes.append(Stroke(0, "blob", ps, [], [convex_hull(pts)],
                                  min(ws), max(ws), sum(ws) / len(ws), 0.0))

        # пятно, лежащее почти целиком внутри настоящего штриха (пара торцов
        # прямоугольника), только мешает: убираем
        solid = [patch for s in strokes if s.kind != "blob" for patch in s.patches if len(patch) >= 3]
        if solid:
            kept = []
            for s in strokes:
                if s.kind == "blob" and len(s.patches[0]) >= 3:
                    hull = s.patches[0]
                    cxy = (sum(q[0] for q in hull) / len(hull), sum(q[1] for q in hull) / len(hull))
                    probes = [lerp(cxy, q, 0.85) for q in hull] + [cxy]
                    inside = sum(1 for q in probes if any(winding_number(q, [pa]) != 0 for pa in solid))
                    if inside >= 0.75 * len(probes):
                        continue
                kept.append(s)
            strokes = kept

        def cx(s: Stroke) -> float:
            pts = [q for patch in s.patches for q in patch]
            return sum(q[0] for q in pts) / len(pts)

        strokes.sort(key=cx)
        for i, s in enumerate(strokes, 1):
            s.sid = i
            s.hue = ((i * 137.508) % 360.0) / 360.0
            s.tags = ["fit"] * len(s.axis)
            s.prof = [(((q[2][0] + q[3][0]) / 2, (q[2][1] + q[3][1]) / 2), q[4])
                      for p in s.pieces for q in p.samples]
        return strokes


def mark_dots(a: "Analysis", prm: Params) -> None:
    """Отдельная компактная деталь (точка над i и j, двоеточие, период), размер которой не больше
    dot_ratio толщин, это не набор штрихов, а точка. Штрихи внутри неё заменяются одним
    объектом вида 'dot'; тонкое начертание получает ту же точку, уменьшенную вокруг центра."""
    if prm.dot_ratio <= 0:
        return
    n = len(a.strokes)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: Dict[int, int] = {}
    for i, s in enumerate(a.strokes):
        for p in s.pieces:
            for c in (p.a.contour, p.b.contour):
                if c in owner:
                    parent[find(i)] = find(owner[c])
                else:
                    owner[c] = i
    groups: Dict[int, List[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    real = [s.w_mean for s in a.strokes if s.kind in ("line", "arc")]
    w_ref = sorted(real)[len(real) // 2] if real else None  # типичная толщина штриха этой буквы
    out: List[Stroke] = []
    for idxs in sorted(groups.values(), key=lambda g: g[0]):
        ss = [a.strokes[i] for i in idxs]
        conts = {c for s in ss for p in s.pieces for c in (p.a.contour, p.b.contour)}
        wm = sum(s.w_mean for s in ss) / len(ss)
        if len(conts) == 1:
            c = next(iter(conts))
            xs = [q[0] for q in a.polys[c]]
            ys = [q[1] for q in a.polys[c]]
            if max(max(xs) - min(xs), max(ys) - min(ys)) <= prm.dot_ratio * wm:
                d = Stroke(0, "dot", [p for s in ss for p in s.pieces], [], [list(a.polys[c])],
                           min(s.w_min for s in ss), max(s.w_max for s in ss), wm, 0.0)
                d.contour = c
                out.append(d)
                continue
        out.extend(ss)
    # контур, не принадлежащий ни одному штриху (круглая точка не даёт пар сторон), но компактный
    for c, poly in enumerate(a.polys):
        # Без найденного настоящего штриха нет масштаба, относительно которого
        # можно отличить типографскую точку от маленького самостоятельного глифа.
        if w_ref is None or c in owner or len(poly) < 3:
            continue
        xs = [q[0] for q in poly]
        ys = [q[1] for q in poly]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        if min(w, h) <= 0 or max(w, h) / min(w, h) > 2.0:
            continue
        if w_ref is not None and max(w, h) > prm.dot_ratio * w_ref:
            continue
        d = Stroke(0, "dot", [], [], [list(poly)], min(w, h), max(w, h), (w + h) / 2, 0.0)
        d.contour = c
        out.append(d)

    def cx(s: Stroke) -> float:
        pts = [q for patch in s.patches for q in patch]
        return sum(q[0] for q in pts) / len(pts)

    out.sort(key=cx)
    for i, s in enumerate(out, 1):
        s.sid = i
        s.hue = ((i * 137.508) % 360.0) / 360.0
    a.strokes = out


def find_strokes(a: "Analysis", upm: int, prm: Params) -> None:
    """Заполняет a.strokes и покрытие рёбер (Edge.cover)."""
    for e in a.edges:
        e.cover = []
    sf = _StrokeFinder(a, upm, prm)
    pieces = sf.collect()
    for p in pieces:
        p.a.cover.append(p.ta)
        p.b.cover.append(p.tb)
    a.strokes = sf.build(pieces)
    mark_dots(a, prm)


# ============================================================================
#  Часть 3в. Общая ось: соединение осей штрихов, предсказание контура
# ============================================================================
#
#  Опора на существующий контур (чтобы «то, что есть, имело вес»):
#   1. Конец штриха: луч вперёд сразу упирается в контур, значит, это настоящий торец,
#      и соединять его не с чем. Если вперёд идёт материал, это стык.
#   2. Соединение принимается только при опоре в контуре: рядом с точкой стыка должны
#      быть вогнутые углы контура (как у T, L, X, у стойки с аркой).
#   3. Продление оси идёт только внутри материала. Свободный конец, перед которым
#      виден торец, достраивается до этого торца.
#   4. Проверка: по осям и измеренной толщине строится «лента» штриха. При исходной
#      толщине она должна повторять существующий контур, а при тонкой даёт
#      предсказание тонкого начертания. Расхождение с контуром выводится числами.


@dataclass(eq=False)
class Joint:
    kind: str  # 'T' | 'L' | 'Y' | 'X' | 'G1'
    pos: Pt
    strokes: List["Stroke"]
    support: int  # число вогнутых углов контура рядом со стыком


@dataclass(eq=False)
class End:
    s: "Stroke"
    idx: int  # 0: начало оси, 1: конец оси
    pos: Pt
    t: Pt  # единичная касательная наружу
    w: float  # толщина штриха у конца
    terminal: bool = False
    used: bool = False
    mark: str = ""  # 'terminal' | 'cap' | 'open' | ''


def _cubic_poly(c: Cubic) -> List[Pt]:
    return [c[0], c[3]] if is_flat(c, 0.05) else flatten(c, 12)


def _nearest_on_segment(p: Pt, a: Pt, b: Pt) -> Pt:
    ex, ey = b[0] - a[0], b[1] - a[1]
    l2 = ex * ex + ey * ey
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * ex + (p[1] - a[1]) * ey) / l2))
    return (a[0] + ex * t, a[1] + ey * t)


def _axis_poly(s: "Stroke") -> List[Pt]:
    pts: List[Pt] = []
    for c in s.axis:
        f = _cubic_poly(c)
        if pts and dist(pts[-1], f[0]) < 1e-6:
            f = f[1:]
        pts.extend(f)
    return pts


def _axis_samples(s: "Stroke", step: float) -> List[Pt]:
    pts: List[Pt] = []
    for c in s.axis:
        n = max(2, int(math.ceil(_cubic_len(c) / step)))
        if not is_flat(c, 0.05):
            n = max(n, 8)
        f = flatten(c, n)
        if pts and dist(pts[-1], f[0]) < 1e-6:
            f = f[1:]
        pts.extend(f)
    return pts


def _widths_on_axis(s: "Stroke", pts: List[Pt]) -> List[float]:
    """Интерполирует измеренную толщину по длине оси, а не по евклидову расстоянию.

    Профиль Stroke.prof содержит реальные измерения толщины в точках середины A-B.
    Сначала каждое измерение проецируется на ближайший сегмент оси и получает координату
    вдоль её длины. Затем значения сортируются и интерполируются только между соседними
    участками профиля. Это не даёт близким в пространстве, но далёким вдоль оси частям
    петли или изгиба влиять на толщину друг друга.
    """
    if not pts:
        return []
    if len(pts) == 1:
        return [s.w_mean]
    if not s.prof:
        return [s.w_mean] * len(pts)

    cumulative = [0.0]
    for a_, b_ in zip(pts, pts[1:]):
        cumulative.append(cumulative[-1] + dist(a_, b_))
    if cumulative[-1] <= 1e-9:
        return [s.w_mean] * len(pts)

    projected = []
    for p, width in s.prof:
        try:
            width = float(width)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(width) or width <= 0.0:
            continue
        best_d2 = float("inf")
        best_u = 0.0
        for i, (a_, b_) in enumerate(zip(pts, pts[1:])):
            dx, dy = b_[0] - a_[0], b_[1] - a_[1]
            seg2 = dx * dx + dy * dy
            if seg2 <= 1e-12:
                continue
            t = max(0.0, min(1.0, ((p[0] - a_[0]) * dx + (p[1] - a_[1]) * dy) / seg2))
            px, py = a_[0] + t * dx, a_[1] + t * dy
            d2 = (p[0] - px) ** 2 + (p[1] - py) ** 2
            if d2 < best_d2:
                best_d2 = d2
                best_u = cumulative[i] + t * math.sqrt(seg2)
        if math.isfinite(best_d2):
            projected.append((best_u, width))

    if not projected:
        return [s.w_mean] * len(pts)

    projected.sort(key=lambda item: item[0])

    # Несколько измерений могут попасть почти в одну позицию оси. Объединяем
    # только такие совпадающие позиции медианой, не сглаживая весь профиль.
    merge_eps = max(0.05, min(0.5, abs(s.w_mean) * 0.02))
    groups = []
    for u, width in projected:
        if not groups or u - groups[-1][-1][0] > merge_eps:
            groups.append([])
        groups[-1].append((u, width))

    profile = []
    for group in groups:
        us = sorted(item[0] for item in group)
        ws = sorted(item[1] for item in group)
        mid = len(ws) // 2
        median_width = ws[mid] if len(ws) % 2 else 0.5 * (ws[mid - 1] + ws[mid])
        profile.append((us[len(us) // 2], median_width))

    if len(profile) == 1:
        return [profile[0][1]] * len(pts)

    widths = []
    j = 0
    for u in cumulative:
        if u <= profile[0][0]:
            widths.append(profile[0][1])
            continue
        if u >= profile[-1][0]:
            widths.append(profile[-1][1])
            continue
        while j < len(profile) - 2 and profile[j + 1][0] < u:
            j += 1
        u0, w0 = profile[j]
        u1, w1 = profile[j + 1]
        if u1 - u0 <= 1e-9:
            widths.append(w1)
        else:
            t = (u - u0) / (u1 - u0)
            widths.append(w0 + (w1 - w0) * t)
    return widths


def _width_at(s: "Stroke", pt: Pt) -> float:
    """Толщина штриха в точке оси: по двум ближайшим измеренным отрезкам A-B."""
    prof = s.prof
    if not prof:
        return s.w_mean
    best = sorted(prof, key=lambda m: (m[0][0] - pt[0]) ** 2 + (m[0][1] - pt[1]) ** 2)[:2]
    if len(best) == 1:
        return best[0][1]
    d0, d1 = dist(best[0][0], pt), dist(best[1][0], pt)
    if d0 + d1 < 1e-9:
        return best[0][1]
    return (best[0][1] * d1 + best[1][1] * d0) / (d0 + d1)


def _seg_ray(p: Pt, d: Pt, a: Pt, b: Pt) -> Optional[Tuple[float, float]]:
    """Луч p + s*d и отрезок a-b: (s, u) или None."""
    ex, ey = b[0] - a[0], b[1] - a[1]
    den = d[0] * ey - d[1] * ex
    if abs(den) < 1e-12:
        return None
    wx, wy = a[0] - p[0], a[1] - p[1]
    return (wx * ey - wy * ex) / den, (wx * d[1] - wy * d[0]) / den


def _orient(poly: List[Pt], ccw: bool) -> List[Pt]:
    area = sum(poly[i][0] * poly[(i + 1) % len(poly)][1] - poly[(i + 1) % len(poly)][0] * poly[i][1]
               for i in range(len(poly))) / 2.0
    return poly if (area >= 0) == ccw else poly[::-1]


def _resample(poly: List[Pt], step: float) -> List[Pt]:
    """Точки через равные промежутки вдоль замкнутой ломаной."""
    out: List[Pt] = []
    n = len(poly)
    acc = 0.0
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        L = dist(a, b)
        pos = acc
        while pos < L:
            out.append(lerp(a, b, pos / L))
            pos += step
        acc = pos - L
    return out



# ----------------------------------------------------------------------------
#  Срединная ось по настоящему контуру.
#  Точка оси в стыке — центр круга, который касается контура с двух сторон. Расстояние до
#  контура считается по векторным рёбрам (прямые и кубики, с уточнением Ньютоном), так что
#  вогнутые углы стыка (вырез между стойкой и чашей) работают как отдельные точки-опоры.
#  Ось ведётся шагами: предсказание по касательной, затем поправка вдоль линии между
#  ближайшими точками контура слева и справа, пока расстояния не сравняются.
#  Растр и диаграмма Вороного не нужны.
# ----------------------------------------------------------------------------


def _bez_d2(p: Cubic, t: float) -> Pt:
    mt = 1.0 - t
    a = (p[2][0] - 2 * p[1][0] + p[0][0], p[2][1] - 2 * p[1][1] + p[0][1])
    b = (p[3][0] - 2 * p[2][0] + p[1][0], p[3][1] - 2 * p[2][1] + p[1][1])
    return (6.0 * (mt * a[0] + t * b[0]), 6.0 * (mt * a[1] + t * b[1]))


def _edge_nearest(e: "Edge", c: Pt) -> Tuple[float, Pt]:
    """Ближайшая к c точка ребра: (расстояние, точка). Для кривой уточняется по настоящей кубике."""
    poly = e.poly
    n = len(poly) - 1
    best_d, best_q, best_t = 1e18, poly[0], 0.0
    for i in range(n):
        a, b = poly[i], poly[i + 1]
        abx, aby = b[0] - a[0], b[1] - a[1]
        l2 = abx * abx + aby * aby
        u = 0.0 if l2 == 0 else max(0.0, min(1.0, ((c[0] - a[0]) * abx + (c[1] - a[1]) * aby) / l2))
        q = (a[0] + abx * u, a[1] + aby * u)
        d = math.hypot(c[0] - q[0], c[1] - q[1])
        if d < best_d:
            best_d, best_q, best_t = d, q, (i + u) / n
    if e.kind == "curve":
        t = best_t
        for _ in range(4):
            B = bez_pt(e.pts, t)
            D1 = bez_deriv(e.pts, t)
            D2 = _bez_d2(e.pts, t)
            f = (B[0] - c[0]) * D1[0] + (B[1] - c[1]) * D1[1]
            fp = D1[0] * D1[0] + D1[1] * D1[1] + (B[0] - c[0]) * D2[0] + (B[1] - c[1]) * D2[1]
            if abs(fp) < 1e-9:
                break
            t2 = min(1.0, max(0.0, t - f / fp))
            B2 = bez_pt(e.pts, t2)
            d2 = math.hypot(c[0] - B2[0], c[1] - B2[1])
            if d2 > best_d + 1e-9:
                break
            t, best_q, best_d = t2, B2, d2
    return best_d, best_q


def _fit_path(pts: List[Pt], t_start: Optional[Pt], t_end: Optional[Pt], tol: float) -> List[Cubic]:
    """Кубики Безье вдоль трассы. t_start, t_end: касательные вперёд по пути (None: по точкам)."""
    p: List[Pt] = [pts[0]]
    for q in pts[1:]:
        if dist(q, p[-1]) > 1e-6:
            p.append(q)
    if len(p) < 2:
        return []
    chord = vsub(p[-1], p[0])
    L = math.hypot(chord[0], chord[1])
    straight = len(p) == 2 or (
        L > 1e-9 and all(abs(vcross(chord, vsub(q, p[0]))) / L <= tol for q in p[1:-1]))
    if straight and L > 1e-9:
        u = (chord[0] / L, chord[1] / L)
        if (t_start is None or abs(vcross(t_start, u)) < 0.05) and (t_end is None or abs(vcross(t_end, u)) < 0.05):
            return [line_cubic(p[0], p[-1])]
    t1 = t_start or vunit(vsub(p[1], p[0])) or (1.0, 0.0)
    te = t_end or vunit(vsub(p[-1], p[-2])) or (1.0, 0.0)
    out: List[Cubic] = []
    _fit_cubic(p, t1, (-te[0], -te[1]), tol, out)
    return out


def _resample_open(pts: List[Pt], n: int) -> List[Pt]:
    """n+1 точек, равномерно по длине вдоль открытой ломаной (концы сохраняются)."""
    cum = [0.0]
    for a_, b_ in zip(pts, pts[1:]):
        cum.append(cum[-1] + dist(a_, b_))
    L = cum[-1]
    if L < 1e-9:
        return [pts[0]] * (n + 1)
    out: List[Pt] = []
    j = 0
    for i in range(n + 1):
        s = L * i / n
        while j < len(pts) - 2 and cum[j + 1] < s:
            j += 1
        seg = cum[j + 1] - cum[j]
        f = 0.0 if seg < 1e-9 else (s - cum[j]) / seg
        out.append((pts[j][0] + (pts[j + 1][0] - pts[j][0]) * f, pts[j][1] + (pts[j + 1][1] - pts[j][1]) * f))
    out[0], out[-1] = pts[0], pts[-1]
    return out


def _arc_cubics(C: Pt, rho: float, P: Pt, t: Pt, sigma: int, theta: float) -> List[Cubic]:
    """Дуга окружности (центр C, радиус rho) от точки P с касательной t, поворот на theta (sigma=+-1: сторона)."""
    n = max(1, int(math.ceil(theta / (math.pi / 2) - 1e-9)))
    d = theta / n
    k = 4.0 / 3.0 * math.tan(d / 4.0) * rho
    ca, sa = math.cos(sigma * d), math.sin(sigma * d)
    out: List[Cubic] = []
    p0, t0 = P, t
    for _ in range(n):
        r = (p0[0] - C[0], p0[1] - C[1])
        p3 = (C[0] + r[0] * ca - r[1] * sa, C[1] + r[0] * sa + r[1] * ca)
        t3 = (t0[0] * ca - t0[1] * sa, t0[0] * sa + t0[1] * ca)
        out.append((p0, (p0[0] + t0[0] * k, p0[1] + t0[1] * k), (p3[0] - t3[0] * k, p3[1] - t3[1] * k), p3))
        p0, t0 = p3, t3
    return out


@dataclass(eq=False)
class _Link:
    """Готовый участок оси, соединяющий конец штриха со стыком."""
    cubics: List[Cubic]
    tag: str = "ext"
    prof: List[Tuple[Pt, float]] = field(default_factory=list)  # (точка оси, толщина) по радиусу вписанного круга
    cut: Optional[Pt] = None  # перед присоединением ось штриха обрезается в этой точке (участок заменяется)
    how: str = ""  # способ: 'oval' (дуга чаши до стойки) или 'medial' (середина контура)

    @property
    def end(self) -> Pt:
        return self.cubics[-1][3]


# ----------------------------------------------------------------------------------------------
#  Выравнивание кривизны осей у стыков (v23)
#
#  Ось в стыке строится по срединной трассе и «мостам», а концы и касательные заданы узлами,
#  поэтому весь поворот нередко сжимается в короткий завиток или S-изгиб, хотя контур гладкий.
#  Здесь ось выравнивается в области угла наклона касательной: угол как функция длины
#  сглаживается пентадиагональным сплайном. Дуга окружности (угол линеен по длине) и прямая при
#  этом не меняются, исчезают только зигзаги кривизны. Концы и касательные в них закреплены.
# ----------------------------------------------------------------------------------------------
def _solve_pentadiagonal(a0: List[float], a1: List[float], a2: List[float], b: List[float]) -> List[float]:
    """Симметричная пятидиагональная система A x = b (разложение LDL^T).
    a0: диагональ, a1[i] = A[i, i+1], a2[i] = A[i, i+2]."""
    n = len(b)
    d = [0.0] * n
    l1 = [0.0] * n
    l2 = [0.0] * n
    for i in range(n):
        di = a0[i]
        if i >= 1:
            di -= l1[i - 1] * l1[i - 1] * d[i - 1]
        if i >= 2:
            di -= l2[i - 2] * l2[i - 2] * d[i - 2]
        if di < 1e-12:
            di = 1e-12
        d[i] = di
        if i + 1 < n:
            v = a1[i]
            if i >= 1:
                v -= l2[i - 1] * d[i - 1] * l1[i - 1]
            l1[i] = v / di
        if i + 2 < n:
            l2[i] = a2[i] / di
    y = [0.0] * n
    for i in range(n):
        v = b[i]
        if i >= 1:
            v -= l1[i - 1] * y[i - 1]
        if i >= 2:
            v -= l2[i - 2] * y[i - 2]
        y[i] = v
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        v = y[i] / d[i]
        if i + 1 < n:
            v -= l1[i] * x[i + 1]
        if i + 2 < n:
            v -= l2[i] * x[i + 2]
        x[i] = v
    return x


def _smooth_tangent_angles(theta: List[float], th_a: float, th_b: float, lam: float) -> List[float]:
    """Сглаживает углы сегментов theta. th_a, th_b: закреплённые углы до первого и после последнего.
    Минимум суммы (x - theta)^2 + lam * сумма вторых разностей x в квадрате; линейный по длине угол
    (дуга окружности) остаётся без изменений."""
    n = len(theta)
    a0 = [0.0] * n
    a1 = [0.0] * n
    a2 = [0.0] * n
    b = list(theta)
    for k in range(n):
        a0[k] = 1.0 + lam * ((1.0 if k >= 1 else 0.0) + 4.0 + (1.0 if k + 1 < n else 0.0))
        if k + 1 < n:
            a1[k] = -4.0 * lam
        if k + 2 < n:
            a2[k] = lam
    b[0] += 2.0 * lam * th_a
    if n > 1:
        b[1] -= lam * th_a
        b[n - 2] -= lam * th_b
    b[n - 1] += 2.0 * lam * th_b
    return _solve_pentadiagonal(a0, a1, a2, b)


def _smootherstep(u: float) -> float:
    u = 0.0 if u < 0.0 else (1.0 if u > 1.0 else u)
    return u * u * u * (u * (6.0 * u - 15.0) + 10.0)


def _segment_angles(P: List[Pt], ref: float) -> List[float]:
    """Углы сегментов ломаной, развёрнутые непрерывно, начиная от угла ref."""
    out: List[float] = []
    prev = ref
    for p, q in zip(P, P[1:]):
        a = math.atan2(q[1] - p[1], q[0] - p[0])
        while a - prev > math.pi:
            a -= 2.0 * math.pi
        while a - prev < -math.pi:
            a += 2.0 * math.pi
        out.append(a)
        prev = a
    return out


def _turn_stats(th: List[float], th_a: float, th_b: float) -> Tuple[float, float, int]:
    """По углам сегментов: шероховатость, наибольший поворот на шаге (рад), число S-изгибов.
    S-изгиб: смена знака кривизны между двумя долями, каждая из которых поворачивает не меньше ~3°."""
    seq = [th_a] + list(th) + [th_b]
    turns = [seq[i + 1] - seq[i] for i in range(len(seq) - 1)]
    rough = sum((turns[i + 1] - turns[i]) ** 2 for i in range(len(turns) - 1))
    mx = max((abs(t) for t in turns[1:-1]), default=0.0)
    runs: List[List[float]] = []
    k = len(turns)
    for i in range(k):
        v = sum(turns[max(0, i - 1):min(k, i + 2)])  # окно в 3 шага гасит шум дискретизации
        if abs(v) < 1e-4:
            continue
        sg = 1.0 if v > 0 else -1.0
        if runs and runs[-1][0] == sg:
            runs[-1][1] += turns[i]
        else:
            runs.append([sg, turns[i]])
    big = [r for r in runs if abs(r[1]) >= 0.05]
    sb = sum(1 for i in range(1, len(big)) if big[i][0] != big[i - 1][0])
    return rough, mx, sb


def _fair_polyline(P: List[Pt], t0: Pt, t1: Pt, lam: float) -> Tuple[List[Pt], Tuple[float, float, int], Tuple[float, float, int]]:
    """P: N+1 точка, равномерная по длине. Возвращает выровненную ломаную с теми же концами и теми же
    касательными в них, а также статистику поворотов (шероховатость, пик, S-изгибы) до и после."""
    N = len(P) - 1
    th_a = math.atan2(t0[1], t0[0])
    th = _segment_angles(P, th_a)
    while th[0] - th_a > math.pi:
        th_a += 2.0 * math.pi
    while th[0] - th_a < -math.pi:
        th_a -= 2.0 * math.pi
    th_b = math.atan2(t1[1], t1[0])
    while th_b - th[-1] > math.pi:
        th_b -= 2.0 * math.pi
    while th_b - th[-1] < -math.pi:
        th_b += 2.0 * math.pi
    x = _smooth_tangent_angles(th, th_a, th_b, lam)
    L = sum(dist(p, q) for p, q in zip(P, P[1:]))
    hs = L / N
    Q = [P[0]]
    for a in x:
        q = Q[-1]
        Q.append((q[0] + hs * math.cos(a), q[1] + hs * math.sin(a)))
    # Невязка конца распределяется плавно (производные на концах не меняются: касательные целы).
    ex, ey = P[-1][0] - Q[-1][0], P[-1][1] - Q[-1][1]
    for i in range(N + 1):
        f = _smootherstep(i / N)
        Q[i] = (Q[i][0] + ex * f, Q[i][1] + ey * f)
    thq = _segment_angles(Q, th_a)
    return Q, _turn_stats(th, th_a, th_b), _turn_stats(thq, th_a, th_b)


def _proper_cross(p: Pt, q: Pt, r: Pt, s: Pt, margin: float = 0.5) -> bool:
    """Отрезки pq и rs пересекаются, и концы каждого лежат по разные стороны другого не ближе margin."""
    lp = dist(p, q)
    lr = dist(r, s)
    if lp < 1e-9 or lr < 1e-9:
        return False
    d1 = vcross(vsub(q, p), vsub(r, p)) / lp
    d2 = vcross(vsub(q, p), vsub(s, p)) / lp
    d3 = vcross(vsub(s, r), vsub(p, r)) / lr
    d4 = vcross(vsub(s, r), vsub(q, r)) / lr
    return d1 * d2 < 0 and abs(d1) > margin and abs(d2) > margin and d3 * d4 < 0 and abs(d3) > margin and abs(d4) > margin


def _count_crossings(A: List[Pt], others: List[List[Pt]], skip: int = 3) -> int:
    """Число пересечений ломаной A с ломаными others; по skip сегментов у концов не проверяются
    (там ось по построению касается стыка)."""
    if len(A) < 2 * skip + 3:
        return 0
    core = A[skip:len(A) - skip]
    bx0, bx1 = min(p[0] for p in core), max(p[0] for p in core)
    by0, by1 = min(p[1] for p in core), max(p[1] for p in core)
    n = 0
    for B in others:
        if len(B) < 2:
            continue
        if max(p[0] for p in B) < bx0 or min(p[0] for p in B) > bx1 \
                or max(p[1] for p in B) < by0 or min(p[1] for p in B) > by1:
            continue
        for i in range(len(core) - 1):
            p, q = core[i], core[i + 1]
            lo_x, hi_x = min(p[0], q[0]), max(p[0], q[0])
            lo_y, hi_y = min(p[1], q[1]), max(p[1], q[1])
            for j in range(len(B) - 1):
                r, s = B[j], B[j + 1]
                if max(r[0], s[0]) < lo_x or min(r[0], s[0]) > hi_x \
                        or max(r[1], s[1]) < lo_y or min(r[1], s[1]) > hi_y:
                    continue
                if _proper_cross(p, q, r, s):
                    n += 1
    return n


class _Connector:
    G1_DEG = 20.0  # концы почти продолжают друг друга: плавное соединение

    def __init__(self, a: "Analysis", upm: int, prm: Params):
        self.a, self.upm, self.prm = a, upm, prm
        self.strokes = [s for s in a.strokes if s.axis]
        self.joints: List[Joint] = []
        self.corners: List[Tuple[Pt, End, End]] = []
        self.polys: Dict[int, List[Pt]] = {}
        self.ink = {id(s): {c for p in s.pieces for c in (p.a.contour, p.b.contour)} for s in self.strokes}
        self._memo: Dict[tuple, Optional[_Link]] = {}  # результаты трассировки: plan() зовётся несколько раз
        self._medial_join_targets: set = set()  # стойки, к которым уже найден плавный вход по средней линии
        self._multi_arm_t_targets: Dict[int, List[Tuple[int, int]]] = {}  # (id дуги, сторона стойки), рукава для каждой прямой стойки

    def _medial_fit_tolerance(self, width: float) -> float:
        """Допуск аппроксимации трассы средней линии: небольшая доля локальной толщины.

        Старый допуск 0.0005 em (обычно 0.5 единицы) заставлял _fit_path повторять
        малые колебания последовательности snap-точек. Новый предел остаётся малым
        относительно ширины штриха и ограничен сверху, чтобы не срезать реальные изгибы.
        """
        return max(1.0, min(4.0, 0.015 * max(width, 1.0)))

    def record_cap(self, e: "End", h) -> None:
        """Торец, в который упирается конец оси: лента режется по его линии, а не перпендикулярно оси."""
        d = h[1].tangent(h[2])
        e.s.caps[e.idx] = (h[3], d)

    # --- опора в контуре ---------------------------------------------------------
    def inside(self, p: Pt) -> bool:
        return winding_number(p, self.a.polys) != 0

    def seg_inside(self, p: Pt, q: Pt, n: int = 4) -> bool:
        # n оставлен в сигнатуре для совместимости со всеми существующими вызовами.
        return _segment_inside(p, q, self.a.edges, self.a.polys)

    def _signed_side_of_line(self, p: Pt, stroke: "Stroke") -> float:
        """Знаковое боковое смещение точки относительно оси прямого штриха.

        Знак задаёт сторону стойки и позволяет отличить два рукава,
        входящие в неё с противоположных сторон, от двух деталей,
        подходящих к одной и той же стороне (например, перекладина и чаша R).
        """
        poly = self.polys.get(id(stroke), [])
        if len(poly) < 2:
            return 0.0
        axis_dir = vunit(vsub(poly[-1], poly[0]))
        if axis_dir is None:
            return 0.0
        nearest = min(
            (_nearest_on_segment(p, a_, b_) for a_, b_ in zip(poly, poly[1:])),
            key=lambda q: dist(p, q),
        )
        return vcross(axis_dir, vsub(p, nearest))

    def near_ink(self, X: Pt, tol: float) -> bool:
        """Точка стыка лежит в материале или не дальше tol от контура (вершина V за обрезанным основанием не годится)."""
        if self.inside(X):
            return True
        for e in self.a.edges:
            bb = e.bbox
            if bb[0] - tol <= X[0] <= bb[2] + tol and bb[1] - tol <= X[1] <= bb[3] + tol \
                    and dist_to_polyline(X, e.poly) <= tol:
                return True
        return False

    def support(self, X: Pt, w1: float, w2: float, sin_t: float = 1.0) -> int:
        """Опора в контуре: сколько вогнутых углов рядом со стыком. У острого стыка углы
        лежат дальше, поэтому радиус растёт как 1/sin угла между осями."""
        R = 1.0 * math.hypot(w1, w2) / max(sin_t, 0.4)
        return sum(1 for v in self.a.vertices if v.kind == "concave" and dist(v.pos, X) <= R)

    def same_ink(self, s1: "Stroke", s2: "Stroke") -> bool:
        """Штрихи лежат на одном и том же контуре, то есть в одной связной части буквы."""
        return bool(self.ink[id(s1)] & self.ink[id(s2)])

    def ahead(self, p: Pt, t: Pt):
        """Первое пересечение луча из p вперёд с контуром: (расстояние, ребро, t, точка)."""
        o = (p[0] - t[0], p[1] - t[1])  # отступаем на 1 ед. назад, чтобы быть внутри материала
        best = None
        for e in self.a.edges:
            if not _ray_may_hit(o, t, e.bbox):
                continue
            h = _ray_edge(e, o, t, 0.05)
            if h is not None and (best is None or h[0] < best[0]):
                best = (h[0], e, h[1])
        if best is None:
            return None
        s, e, tb = best
        return s - 1.0, e, tb, e.point(tb)

    def ink_ahead(self, P: Pt, d: Pt, limit: float) -> float:
        """Сколько материала идёт из P вперёд до limit; границы ищутся по точным пересечениям."""
        return _segment_exit_distance(P, d, limit, self.a.edges, self.a.polys)

    def hits(self, o: Pt, d: Pt, limit: float) -> List[float]:
        """Расстояния до последовательных пересечений луча с контуром (до limit)."""
        res: List[float] = []
        cur, total = o, 0.0
        for _ in range(6):
            best = None
            for e in self.a.edges:
                if not _ray_may_hit(cur, d, e.bbox):
                    continue
                h = _ray_edge(e, cur, d, 0.05)
                if h is not None and (best is None or h[0] < best):
                    best = h[0]
            if best is None or total + best > limit:
                break
            total += best
            res.append(total)
            cur = (cur[0] + d[0] * (best + 0.1), cur[1] + d[1] * (best + 0.1))
            total += 0.1
        return res

    def corridor_center(self, q: Pt, n: Pt, reach: float) -> Optional[float]:
        """Середина ближайшего к q куска чернил на прямой q + u*n (u от -reach до reach)."""
        bounds = sorted([-h for h in self.hits(q, (-n[0], -n[1]), reach)] + self.hits(q, n, reach))
        edges = [-reach] + bounds + [reach]
        state = self.inside(q)
        # состояние внутри промежутка, содержащего u=0
        k = sum(1 for b in bounds if b < 0)
        best = None
        for i in range(len(edges) - 1):
            ink = state if (i == k) else (state == ((i - k) % 2 == 0))
            if not ink:
                continue
            lo, hi = edges[i], edges[i + 1]
            gap = 0.0 if lo <= 0.0 <= hi else min(abs(lo), abs(hi))
            if hi - lo > 1.0 and (best is None or gap < best[0]):
                best = (gap, (lo + hi) / 2.0)
        return None if best is None else best[1]

    def corridor_path(self, e: End, X: Pt, target: "Stroke") -> Optional[Cubic]:
        """Путь от конца e к оси target по середине прохода между контурами (шейка у выреза)."""
        d = vunit(vsub(X, e.pos))
        if d is None:
            return None
        n = (-d[1], d[0])
        pts: List[Pt] = [e.pos]
        D = dist(e.pos, X)
        f_edge = 1.0 - 0.5 * _width_at(target, X) / max(D, 1e-9)  # дальше начинается тело самой цели
        fs = [f for f in (0.15, 0.3, 0.45, 0.6, 0.75, 0.9) if f <= f_edge - 0.1] or [0.5]
        for f in fs:
            q = lerp(e.pos, X, f)
            u = self.corridor_center(q, n, 1.2 * e.w)
            if u is None:
                return None
            pts.append((q[0] + n[0] * u, q[1] + n[1] * u))
        poly = self.polys[id(target)]
        end = min((_nearest_on_segment(pts[-1], a_, b_) for a_, b_ in zip(poly, poly[1:])),
                  key=lambda c: dist(c, pts[-1]))
        pts.append(end)
        # гладкая кривая: касательная в начале по концу штриха, в конце по направлению подхода;
        # по точкам центра прохода она только проверяется (МНК давал волну у стойки)
        t_end = vunit(vsub(end, pts[-2])) or e.t
        h = 0.4 * dist(e.pos, end)
        c: Cubic = (e.pos, (e.pos[0] + e.t[0] * h, e.pos[1] + e.t[1] * h),
                    (end[0] - t_end[0] * h, end[1] - t_end[1] * h), end)
        if all(self.inside(q) for q in flatten(c, 10)[1:-1]):
            return c
        kind, c = fit_axis(pts, self.prm.flat_tol)  # запасной вариант: подгонка по точкам прохода
        h = max(dist(c[0], c[1]), dist(c[0], c[3]) / 3.0)
        c = (c[0], (c[0][0] + e.t[0] * h, c[0][1] + e.t[1] * h), c[2], c[3])
        if not all(self.inside(q) for q in flatten(c, 10)[1:-1]):
            return None
        return c


    # --- срединная ось по настоящему контуру -----------------------------------------
    def _sites(self, c: Pt, cap: float):
        """Ближайшие к c точки контура по одной на ребро: [(расстояние, точка, ребро)] по возрастанию."""
        res = []
        for e in self.a.edges:
            bb = e.bbox
            dx = max(bb[0] - c[0], 0.0, c[0] - bb[2])
            dy = max(bb[1] - c[1], 0.0, c[1] - bb[3])
            if dx * dx + dy * dy > cap * cap:
                continue
            d, q = _edge_nearest(e, c)
            if d <= cap:
                res.append((d, q, e))
        res.sort(key=lambda s: s[0])
        return res

    def _snap(self, c: Pt, t: Pt, cap: float, iters: int = 8):
        """Сдвигает c вдоль линии «правая точка контура - левая точка контура», пока расстояния
        до контура слева и справа от направления t не сравняются: (c, dl, dr, sites) или None."""
        for _ in range(iters):
            S = self._sites(c, cap)
            left = right = None
            for d, q, _e in S:
                cr = vcross(t, vsub(q, c))
                if abs(cr) < 0.25 * d:  # точка впереди или позади, а не сбоку
                    continue
                if cr > 0:
                    if left is None:
                        left = (d, q)
                elif right is None:
                    right = (d, q)
                if left is not None and right is not None:
                    break
            if left is None or right is None:
                return None
            dl, ql = left
            dr, qr = right
            if abs(dl - dr) < 0.03:
                return c, dl, dr, S
            u = vunit(vsub(ql, qr))
            if u is None:
                return None
            den = vdot(u, vsub(ql, c)) / dl + vdot(u, vsub(c, qr)) / dr
            if den < 0.15:
                return None
            step = max(-0.35 * cap, min(0.35 * cap, (dl - dr) / den))
            c = (c[0] + u[0] * step, c[1] + u[1] * step)
        S = self._sites(c, cap)
        left = right = None
        for d, q, _e in S:
            cr = vcross(t, vsub(q, c))
            if abs(cr) < 0.25 * d:
                continue
            if cr > 0 and left is None:
                left = d
            elif cr < 0 and right is None:
                right = d
        if left is None or right is None or abs(left - right) > 0.3:
            return None
        return c, left, right, S

    @staticmethod
    def _wall_ahead(S, c: Pt, nt: Pt, r: float) -> bool:
        """Круг радиуса r с центром c упёрся в контур впереди (развилка или торец)."""
        for d, q, _e in S:
            if d > 1.02 * r + 0.2:
                break
            if vdot(vsub(q, c), nt) > 0.75 * d:
                return True
        return False

    def trace_medial(self, start: Pt, t: Pt, w: float, maxlen: float, stop=None):
        """Ведёт ось от start по направлению t по настоящей середине контура.
        Возвращает (точки, причина, радиусы): 'fork' (впереди стенка: стык или торец), 'stop'
        (сработал stop(c, касательная)), 'len' (длина исчерпана) или 'fail' (середина потеряна).
        Радиус вписанного круга в каждой точке даёт настоящую толщину штриха в стыке."""
        cap = 1.7 * w
        h = max(1.5, 0.05 * w)
        s0 = self._snap(start, t, cap)
        if s0 is None:
            return [], "fail", []
        c, dl, dr, _S = s0
        r = 0.5 * (dl + dr)
        pts: List[Pt] = [c]
        rad: List[float] = [r]
        length = 0.0
        while length < maxlen:
            pred = (c[0] + t[0] * h, c[1] + t[1] * h)
            s1 = self._snap(pred, t, cap)
            if s1 is None:
                return pts, "fail", rad
            c1, dl, dr, S = s1
            nt = vunit(vsub(c1, c))
            r1 = 0.5 * (dl + dr)
            if nt is None or vdot(nt, t) < 0.7 or abs(r1 - r) > 1.3 * h or not self.inside(c1):
                return pts, "fail", rad  # перескочили на другую ветвь или вышли из материала
            if length >= 0.6 * r and self._wall_ahead(S, c1, nt, r1):
                lo, hi, r_hi = c, c1, r1  # уточняем место, где круг касается стенки
                for _ in range(6):
                    sm = self._snap(lerp(lo, hi, 0.5), t, cap)
                    if sm is None:
                        break
                    if self._wall_ahead(sm[3], sm[0], nt, 0.5 * (sm[1] + sm[2])):
                        hi, r_hi = sm[0], 0.5 * (sm[1] + sm[2])
                    else:
                        lo = sm[0]
                pts.append(hi)
                rad.append(r_hi)
                return pts, "fork", rad
            pts.append(c1)
            rad.append(r1)
            length += dist(c, c1)
            c, t, r = c1, nt, r1
            if stop is not None and stop(c, t):
                return pts, "stop", rad
        return pts, "len", rad


    # --- продолжение кривой чаши до оси стойки ---------------------------------------
    def _inward_points(self, e: "End", W: float, ends: Optional[List["End"]]) -> List[Pt]:
        """Точки оси от конца e вглубь штриха на длину W. Короткий штрих (кусок чаши между узлами контура)
        продолжается на соседний, если стык с ним почти гладкий."""
        pts: List[Pt] = [e.pos]
        length = 0.0
        cur = e
        seen = {id(e.s)}
        for _hop in range(4):
            poly = self.polys[id(cur.s)]
            seq = list(reversed(poly)) if cur.idx == 1 else list(poly)
            for q in seq[1:]:
                length += dist(pts[-1], q)
                pts.append(q)
                if length >= W:
                    return pts
            far = next((x for x in (ends or []) if x.s is cur.s and x.idx != cur.idx), None)
            if far is None:
                break
            nxt, best = None, 1e18
            for x in ends or []:
                if x.s is cur.s or id(x.s) in seen or x.used:
                    continue
                g = dist(x.pos, far.pos)
                if g > 0.7 * max(far.w, x.w) or abs(angle_deg(far.t, (-x.t[0], -x.t[1]))) > 35.0:
                    continue
                if g > 1e-6 and vdot(far.t, vsub(x.pos, far.pos)) < -0.1 * g:
                    continue
                if g < best:
                    nxt, best = x, g
            if nxt is None:
                break
            seen.add(id(nxt.s))
            cur = nxt
        return pts

    def continue_arm(self, e: "End", s2: "Stroke", ends: Optional[List["End"]]) -> Optional[_Link]:
        key = ("cont", id(e), id(s2))
        if key not in self._memo:
            self._memo[key] = self._continue_arm(e, s2, ends)
        return self._memo[key]

    def _continue_arm(self, e: "End", s2: "Stroke", ends: Optional[List["End"]]) -> Optional[_Link]:
        """Чаша b, d, p, q: от вершины чаши (где ось идёт перпендикулярно стойке) ось продолжается одной
        дугой окружности и садится на ось стойки под углом prm.arm_angle. Участок оси от вершины до
        конца дуги заменяется: у выреза измеренная ось закручивается внутрь (вырез тянет середину
        между контурами), а чаша, как её рисует человек, остаётся овалом. Замена допускается,
        пока дуга отходит от измеренной оси не больше чем на 0.2 толщины."""
        prm = self.prm
        poly = self.polys[id(s2)]
        if dist_to_polyline(e.pos, poly) < 0.25 * e.w:
            return None
        A1 = poly[0]
        ul = vunit(vsub(poly[-1], poly[0]))
        if ul is None:
            return None
        nl = (-ul[1], ul[0])
        Ls = dist(poly[0], poly[-1])
        own = self.polys[id(e.s)]
        chain = self._inward_points(e, 4.0 * e.w, ends)
        if len(chain) < 8:
            return None
        # вершина чаши: первая точка пути от конца, где ход оси становится перпендикулярным стойке
        g = [vdot(vsub(chain[i + 1], chain[i]), ul) for i in range(len(chain) - 1)]
        apex = None
        for i in range(1, len(g)):
            if g[i] * g[0] <= 0.0:
                apex = i
                break
        if apex is None:
            return None
        Q = chain[apex]
        if dist_to_polyline(Q, own) > 0.5:
            return None  # вершина на соседнем штрихе (чаша разорвана): отрезать нечего
        old = chain[:apex + 1]  # заменяемый участок: от конца дуги до вершины
        if sum(dist(a_, b_) for a_, b_ in zip(old, old[1:])) > 2.5 * e.w:
            return None
        tq = vunit(vsub(chain[apex - 1], chain[min(apex + 1, len(chain) - 1)]))  # ход в сторону конца дуги
        if tq is None:
            return None
        # к центру кривизны: сторона, куда изгибается чаша за вершиной
        n0 = (-tq[1], tq[0])
        far = chain[min(len(chain) - 1, apex + 6)]
        n = n0 if vdot(vsub(far, Q), n0) >= 0 else (-n0[0], -n0[1])
        sigma = 1 if vcross(tq, n) > 0 else -1
        sdq = vdot(vsub(Q, A1), nl)
        # угол поворота: на оси стойки ход составляет с ней угол arm_angle
        target = math.sin(math.radians(max(10.0, min(80.0, prm.arm_angle))))

        def f_inc(th: float) -> float:
            h = (tq[0] * math.cos(th) + n[0] * math.sin(th), tq[1] * math.cos(th) + n[1] * math.sin(th))
            return abs(vdot(h, nl)) - target

        lo, hi = 0.0, math.radians(100.0)
        if f_inc(lo) <= 0.0 or f_inc(hi) >= 0.0:
            return None  # вершина уже положе нужного угла или повернуть до него нельзя
        for _ in range(40):
            mid = 0.5 * (lo + hi)
            if f_inc(mid) > 0.0:
                lo = mid
            else:
                hi = mid
        theta = 0.5 * (lo + hi)
        den = math.sin(theta) * vdot(tq, nl) + (1.0 - math.cos(theta)) * vdot(n, nl)
        if abs(den) < 1e-9 or -sdq / den <= 0.0:
            return None
        rho = -sdq / den
        if not (0.5 * e.w <= rho <= 25.0 * e.w):
            return None
        C = (Q[0] + n[0] * rho, Q[1] + n[1] * rho)
        cubics = _arc_cubics(C, rho, Q, tq, sigma, theta)
        X = (Q[0] + rho * (math.sin(theta) * tq[0] + (1 - math.cos(theta)) * n[0]),
             Q[1] + rho * (math.sin(theta) * tq[1] + (1 - math.cos(theta)) * n[1]))
        cubics[-1] = (cubics[-1][0], cubics[-1][1], cubics[-1][2], X)
        al = vdot(vsub(X, A1), ul)
        if not (-0.02 * Ls <= al <= 1.02 * Ls):
            return None
        w2 = _width_at(s2, X)
        if rho * theta > 3.0 * max(e.w, w2):
            return None
        samples = [q for c in cubics for q in flatten(c, 16)]
        # дуга не должна уходить от измеренной оси (на заменяемом участке) дальше 0.15 толщины
        if max(dist_to_polyline(q, samples) for q in old) > 0.2 * e.w:
            return None
        if not all(self.inside(q) for q in samples[1:-1]):
            return None
        return _Link(cubics, "mid", [(q, e.w) for q in samples[1::2]], cut=Q, how="oval")


    def medial_arm(self, e: "End", s2: "Stroke") -> Optional[_Link]:
        """Конец дуги e доводится до оси прямой стойки s2 по середине контура. Ось дуги идёт
        вдоль настоящей срединной линии между вырезом и чашей, затем по касательной входит в
        ось стойки. Если середина теряется, возвращает None (останутся прежние способы)."""
        key = ("arm", id(e), id(s2))
        if key not in self._memo:
            self._memo[key] = self._medial_arm(e, s2)
        return self._memo[key]

    def _medial_arm(self, e: "End", s2: "Stroke") -> Optional[_Link]:
        poly = self.polys[id(s2)]
        if dist_to_polyline(e.pos, poly) < 0.25 * e.w:
            return None  # конец уже лежит на оси цели (дуга продолжает стойку): это G1, а не T
        w2 = _width_at(s2, e.pos)
        wmax = max(e.w, w2)
        pts, why, rad = self.trace_medial(e.pos, e.t, wmax, 3.0 * wmax,
                                          lambda c, nt: dist_to_polyline(c, poly) <= 0.25)
        if why not in ("fork", "stop") or len(pts) < 2:
            return None
        if dist(pts[0], e.pos) > 0.2 * e.w:
            return None  # ось дуги у конца ушла от середины: доверять трассе нельзя
        F = pts[-1]
        dF = dist_to_polyline(F, poly)
        if dF > 0.4 * w2 + 1.0:
            return None  # круг упёрся в стенку не у этой стойки
        X = F
        if dF > 0.25:
            tF = vunit(vsub(pts[-1], pts[max(0, len(pts) - 3)])) or e.t
            best = None
            for a_, b_ in zip(poly, poly[1:]):  # продолжение по касательной до оси стойки
                r_ = _seg_ray(F, tF, a_, b_)
                if r_ is not None and 0.0 <= r_[1] <= 1.0 and r_[0] >= 0.0 and (best is None or r_[0] < best[0]):
                    best = r_
            if best is not None and best[0] <= 0.5 * w2 + 1.0:
                X = (F[0] + tF[0] * best[0], F[1] + tF[1] * best[0])
            else:
                X = min((_nearest_on_segment(F, a_, b_) for a_, b_ in zip(poly, poly[1:])),
                        key=lambda q: dist(q, F))
            if dist(F, X) > 0.5 * w2 or not self.seg_inside(F, X, 3):
                return None
        path = [e.pos] + pts[1:] + ([X] if dist(X, F) > 0.05 else [])
        cubics = _fit_path(path, e.t, None, self._medial_fit_tolerance(wmax))
        if not cubics or not all(self.inside(q) for c in cubics for q in flatten(c, 10)[1:-1]):
            return None
        prof = [(q, 2.0 * r) for q, r in zip(pts[1:], rad[1:])]
        if dist(X, F) > 0.05:
            prof.append((X, 2.0 * rad[-1]))
        return _Link(cubics, "mid", prof, how="medial")

    def _fork_partner(self, e1: "End", e2: "End", X: Pt, ends: Optional[List["End"]]) -> bool:
        """Есть ли у узла L третий свободный конец (перекладина e, ножка k): тогда узел остаётся
        развилкой Y, а не гладким мостом между двумя дугами."""
        for e3 in ends or []:
            if e3.used or e3.terminal or e3.s in (e1.s, e2.s):
                continue
            g = vsub(X, e3.pos)
            along, perp = vdot(g, e3.t), abs(vcross(g, e3.t))
            if -0.3 * e3.w <= along <= self.prm.ext_factor * max(e3.w, e1.w, e2.w) / 0.5 and perp <= 0.4 * e3.w:
                return True
        return False

    def medial_bridge(self, e1: "End", e2: "End") -> Optional[_Link]:
        """Два конца дуг одной чаши (разрыв у узла контура): ось ведётся от e1 по середине контура
        до e2. Это замена угла L и «усов» G1, когда обе дуги лежат на одной срединной линии."""
        key = ("bridge", id(e1), id(e2))
        if key not in self._memo:
            self._memo[key] = self._medial_bridge(e1, e2)
        return self._memo[key]

    def _medial_bridge(self, e1: "End", e2: "End") -> Optional[_Link]:
        wmax = max(e1.w, e2.w)
        target = e2.pos
        h = max(1.5, 0.05 * wmax)

        def stop(c, nt):
            return dist(c, target) <= 1.5 * h or vdot(vsub(target, c), nt) <= 0.0

        pts, why, rad = self.trace_medial(e1.pos, e1.t, wmax, 2.5 * wmax + dist(e1.pos, e2.pos), stop)
        if why != "stop" or len(pts) < 2:
            return None
        if dist(pts[0], e1.pos) > 0.2 * e1.w or dist(pts[-1], target) > 0.35 * wmax:
            return None
        tin = vunit(vsub(target, pts[-1])) or e2.t
        if abs(angle_deg(tin, (-e2.t[0], -e2.t[1]))) > 30.0:
            return None  # подход к e2 не вдоль её оси: это другая ветвь
        cubics = _fit_path([e1.pos] + pts[1:] + [target], e1.t, (-e2.t[0], -e2.t[1]),
                           self._medial_fit_tolerance(wmax))
        if not cubics or not all(self.inside(q) for c in cubics for q in flatten(c, 10)[1:-1]):
            return None
        return _Link(cubics, "mid", [(q, 2.0 * r) for q, r in zip(pts[1:], rad[1:])])

    @staticmethod
    def trim_axis(e: "End", Q: Pt) -> None:
        """Обрезает ось штриха с конца e в точке Q (деление кубики де Кастельжо)."""
        axis, tags = e.s.axis, e.s.tags
        best = None
        for i, c in enumerate(axis):
            d, _q, u = _cubic_nearest_param(c, Q)
            if best is None or d < best[0]:
                best = (d, i, u)
        d, i, u = best
        c = axis[i]
        # де Кастельжо: левая (0..u) и правая (u..1) части
        p01, p12, p23 = lerp(c[0], c[1], u), lerp(c[1], c[2], u), lerp(c[2], c[3], u)
        p012, p123 = lerp(p01, p12, u), lerp(p12, p23, u)
        m_ = lerp(p012, p123, u)
        left, right = (c[0], p01, p012, m_), (m_, p123, p23, c[3])
        def tiny(q: Cubic) -> bool:
            return dist(q[0], q[3]) < 0.5 and dist(q[0], q[1]) < 0.5 and dist(q[0], q[2]) < 0.5

        if e.idx == 1:
            keep = [] if tiny(left) else [left]
            e.s.axis = axis[:i] + keep
            e.s.tags = tags[:i] + [tags[i]] * len(keep)
        else:
            keep = [] if tiny(right) else [right]
            e.s.axis = keep + axis[i + 1:]
            e.s.tags = [tags[i]] * len(keep) + tags[i + 1:]

    @staticmethod
    def apply_link(e: "End", link: _Link) -> None:
        """Приставляет участок link (от e.pos наружу) к оси штриха на нужном конце.
        Толщина вдоль участка (радиус вписанного круга) дописывается в профиль штриха."""
        e.s.prof.extend(link.prof)
        if link.cut is not None:
            _Connector.trim_axis(e, link.cut)
        if e.idx == 1:
            for c in link.cubics:
                e.s.axis.append(c)
                e.s.tags.append(link.tag)
        else:
            for c in link.cubics:
                e.s.axis.insert(0, _reverse_cubic(c))
                e.s.tags.insert(0, link.tag)


    # --- сквозное соединение концов, смотрящих друг на друга ------------------------------
    @staticmethod
    def _bend_energy(pts: List[Pt]) -> float:
        """Изгибная энергия ломаной: сумма квадратов поворота на единицу длины (меньше: плавнее)."""
        e = 0.0
        for i in range(1, len(pts) - 1):
            a, b = vsub(pts[i], pts[i - 1]), vsub(pts[i + 1], pts[i])
            la, lb = math.hypot(a[0], a[1]), math.hypot(b[0], b[1])
            if la < 1e-9 or lb < 1e-9:
                continue
            th = math.atan2(vcross(a, b), vdot(a, b))
            e += th * th / (0.5 * (la + lb))
        return e

    def _fair_hermite(self, P0: Pt, t0: Pt, P1: Pt, t1: Pt) -> Cubic:
        """Кубика от P0 (касательная t0) до P1 (касательная t1 вперёд) с самой плавной длиной «усов»."""
        D = dist(P0, P1)
        chord = vunit(vsub(P1, P0)) or t0
        best = None
        for k1 in (0.25, 0.33, 0.42, 0.52, 0.62):
            for k2 in (0.25, 0.33, 0.42, 0.52, 0.62):
                c = (P0, (P0[0] + t0[0] * D * k1, P0[1] + t0[1] * D * k1),
                     (P1[0] - t1[0] * D * k2, P1[1] - t1[1] * D * k2), P1)
                pts = flatten(c, 24)
                if any(vdot(vsub(pts[i + 1], pts[i]), chord) <= 0.0 for i in range(len(pts) - 1)):
                    continue  # петля или откат назад
                en = self._bend_energy(pts)
                if best is None or en < best[0]:
                    best = (en, c)
        if best is None:
            return line_cubic(P0, P1)
        return best[1]

    def through_link(self, e1: "End", e2: "End") -> Optional[_Link]:
        key = ("thru", id(e1), id(e2))
        if key not in self._memo:
            self._memo[key] = self._through_link(e1, e2)
        return self._memo[key]

    def _through_link(self, e1: "End", e2: "End") -> Optional[_Link]:
        """Плавная связка между двумя концами: самая плавная кубика Эрмита, затем подправка по
        середине контура там, где контур есть с обеих сторон (ось идёт между контурами, а не поверх)."""
        P0, P1 = e1.pos, e2.pos
        t0, t1 = e1.t, (-e2.t[0], -e2.t[1])
        wm = max(e1.w, e2.w)
        cub = self._fair_hermite(P0, t0, P1, t1)
        pts = flatten(cub, 40)
        if not all(self.inside(q) for q in pts[1:-1]):
            return None
        cubics = [cub]
        refined = self._refine_link(pts, t0, t1, wm)
        if refined is not None:
            cubics = refined
        samples = [q for c in cubics for q in flatten(c, 20)]
        tot = max(1e-9, sum(dist(a_, b_) for a_, b_ in zip(samples, samples[1:])))
        run_ = 0.0
        prof = []
        for a_, b_ in zip(samples, samples[1:]):
            run_ += dist(a_, b_)
            prof.append((b_, e1.w + (e2.w - e1.w) * run_ / tot))
        return _Link(cubics, "mid", prof[::2], how="through")

    def merge_link(self, e: "End", X: Pt, s2: "Stroke") -> Optional[_Link]:
        """Дуга e входит в ось цели s2 по её касательной, самой плавной кубикой (развилка Y, как у буквы y).
        Не подходит, если дуга приходит к цели почти поперёк (больше 70 градусов к её оси)."""
        key = ("merge", id(e), id(s2))
        if key in self._memo:
            return self._memo[key]
        res = None
        poly = self.polys[id(s2)]
        best = None
        for a_, b_ in zip(poly, poly[1:]):
            q = _nearest_on_segment(X, a_, b_)
            d = dist(q, X)
            if best is None or d < best[0]:
                best = (d, vunit(vsub(b_, a_)))
        P0 = e.pos
        chord = vunit(vsub(X, P0))
        if best is not None and best[1] is not None and chord is not None and dist(P0, X) > 0.3 * e.w:
            u = best[1]
            tX = u if vdot(u, chord) >= 0 else (-u[0], -u[1])
            if abs(angle_deg(e.t, tX)) <= 70.0 and abs(angle_deg(e.t, chord)) <= 60.0:
                cub = self._fair_hermite(P0, e.t, X, tX)
                pts = flatten(cub, 30)
                if all(self.inside(q) for q in pts[1:-1]):
                    w2 = _width_at(s2, X)
                    prof = [(q, e.w + (w2 - e.w) * i / (len(pts) - 1)) for i, q in enumerate(pts)][::2]
                    res = _Link([cub], "ext", prof, how="merge")
        self._memo[key] = res
        return res

    def smooth_link(self, link: _Link, e: "End") -> _Link:
        """Связка, построенная шаблонным способом (дуга по касательной, середина прохода), подправляется
        по контуру: ось идёт между контурами, а не поверх шаблона. Принимается, только если стала плавнее."""
        pts = [q for c in link.cubics for q in flatten(c, 24)]
        if len(pts) < 8 or dist(pts[0], pts[-1]) < 0.8 * e.w * 0.5:
            return link
        cubics = self._refine_link(pts, e.t, None, e.w, strict=True)
        if cubics is None:
            return link
        return _Link(cubics, link.tag, link.prof, link.cut, link.how)

    def _refine_link(self, pts: List[Pt], t0: Pt, t1: Optional[Pt], wm: float, strict: bool = False) -> Optional[List[Cubic]]:
        h = max(2.0, 0.06 * wm)
        # равномерная выборка вдоль связки
        L = sum(dist(a_, b_) for a_, b_ in zip(pts, pts[1:]))
        n = max(8, int(L / h))
        pol = _resample_open(pts, n)
        cap = 1.7 * wm
        delta: List[Pt] = [(0.0, 0.0)] * len(pol)
        ok = 0
        for i in range(1, len(pol) - 1):
            tl = vunit(vsub(pol[i + 1], pol[i - 1]))
            if tl is None:
                continue
            s = self._snap(pol[i], tl, cap, iters=6)
            if s is None:
                continue
            d = vsub(s[0], pol[i])
            if math.hypot(d[0], d[1]) <= 0.18 * wm:
                delta[i] = d
                ok += 1
        if ok < 0.6 * (len(pol) - 2):
            return None  # контур вдоль связки есть не везде: остаётся самая плавная кубика
        for _ in range(3):  # сглаживание поправок вдоль связки
            delta = [delta[0]] + [((delta[i - 1][0] + 2 * delta[i][0] + delta[i + 1][0]) / 4.0,
                                   (delta[i - 1][1] + 2 * delta[i][1] + delta[i + 1][1]) / 4.0)
                                  for i in range(1, len(delta) - 1)] + [delta[-1]]
        m = len(pol) - 1
        new: List[Pt] = []
        for i, q in enumerate(pol):
            s_ = i / m
            wgt = min(1.0, s_ / 0.25, (1.0 - s_) / 0.25)  # у концов поправка гаснет: положение и касательная целы
            wgt = wgt * wgt * (3.0 - 2.0 * wgt)
            new.append((q[0] + delta[i][0] * wgt, q[1] + delta[i][1] * wgt))
        cubics = _fit_path(new, t0, t1, self._medial_fit_tolerance(wm))
        if not cubics:
            return None
        smp = [q for c in cubics for q in flatten(c, 16)]
        if not all(self.inside(q) for q in smp[1:-1]):
            return None
        lim = 1.0 if strict else 2.0
        if self._bend_energy(smp) > lim * self._bend_energy(pts) + 1e-4:
            return None  # подправка сделала ось менее плавной
        return cubics

    def remaining(self, e: End) -> float:
        """Сколько самой длинной стороны штриха осталось за концом оси. Если ребро-сторона идёт
        дальше конца оси (стойка b, d, p, q ниже чаши), штрих идёт дальше, и угол L с ним
        неверен: это T на сквозной штрих."""
        best = None
        for p in e.s.pieces:
            if p.kind == "blob":
                continue
            for k, pt in enumerate((p.axis[0], p.axis[3])):
                d = dist(pt, e.pos)
                if best is None or d < best[0]:
                    best = (d, p, k)
        if best is None:
            return 0.0
        _, p, k = best
        sa = p.samples
        ta0, ta1, tb0, tb1 = sa[0][0], sa[-1][0], sa[0][1], sa[-1][1]
        fwd = tb1 >= tb0  # B идёт в ту же сторону по t, что и A
        if k == 1:
            ra = (1.0 - ta1) * p.a.length
            rb = (1.0 - tb1) * p.b.length if fwd else tb1 * p.b.length
        else:
            ra = ta0 * p.a.length
            rb = tb0 * p.b.length if fwd else (1.0 - tb0) * p.b.length
        return max(ra, rb)

    def end_curvature(self, e: End) -> float:
        """Знаковая кривизна оси у конца e в направлении наружу (плюс: поворот против часовой)."""
        idxs = range(len(e.s.axis) - 1, -1, -1) if e.idx == 1 else range(len(e.s.axis))
        for i in idxs:
            if e.s.tags[i] != "fit":
                continue
            P0, P1, P2, P3 = e.s.axis[i]
            if e.idx == 1:
                d1 = (3 * (P3[0] - P2[0]), 3 * (P3[1] - P2[1]))
                d2 = (6 * (P3[0] - 2 * P2[0] + P1[0]), 6 * (P3[1] - 2 * P2[1] + P1[1]))
                sign = 1.0
            else:
                d1 = (3 * (P1[0] - P0[0]), 3 * (P1[1] - P0[1]))
                d2 = (6 * (P2[0] - 2 * P1[0] + P0[0]), 6 * (P2[1] - 2 * P1[1] + P0[1]))
                sign = -1.0  # наружу значит назад по кубике
            n1 = math.hypot(d1[0], d1[1])
            return sign * vcross(d1, d2) / n1 ** 3 if n1 > 1e-9 else 0.0
        return 0.0

    def tangent_merge(self, e: End, target: "Stroke") -> Optional[Cubic]:
        """Дуга входит в прямую стойку по касательной: кривая идёт от конца дуги к основанию
        перпендикуляра на ось стойки и приходит туда вдоль стойки, в сторону поворота дуги.
        Так чаша b, d, p, q покидает стойку вверху и внизу, а стойка между ними служит левой
        стороной кольца."""
        poly = self.polys[id(target)]
        best = None
        for a_, b_ in zip(poly, poly[1:]):
            q = _nearest_on_segment(e.pos, a_, b_)
            dd = dist(q, e.pos)
            if best is None or dd < best[0]:
                best = (dd, q, vunit(vsub(b_, a_)))
        if best is None or best[2] is None:
            return None
        D, F, u = best
        w2 = _width_at(target, F)
        if D > 0.5 * w2 + 1.5 * self.prm.ext_factor * e.w or abs(vcross(e.t, u)) < 0.2:
            return None
        k = self.end_curvature(e)
        if abs(k) * e.w > 1e-3:
            d_t = u if vcross(e.t, u) * k > 0 else (-u[0], -u[1])
        else:
            d_t = u if vdot(u, e.t) >= 0 else (-u[0], -u[1])
        # настоящая дуга окружности: поворот на угол theta до параллели со стойкой на расстоянии D,
        # радиус R = D / (1 - cos theta); точка входа смещена вдоль стойки на R sin theta,
        # иначе кривой пришлось бы сначала спуститься, а потом вернуться (волна)
        cos_t = max(-1.0, min(1.0, vdot(e.t, d_t)))
        theta = math.acos(cos_t)
        # Круговая конструкция устойчива только в умеренном диапазоне углов.
        # Вне него вызывающий код пробует corridor_path(), а не прямой fallback.
        if theta < math.radians(8) or theta > math.radians(self.prm.merge_max_deg):
            return None
        R = D / (1.0 - cos_t)
        sh = R * math.sin(theta)
        exact = sh <= 1.5 * D + 0.3 * e.w
        sh = min(sh, 1.5 * D + 0.3 * e.w)  # конец, идущий почти вдоль стойки, сходится к ней плавно, а не по идеальной окружности
        F2 = (F[0] + d_t[0] * sh, F[1] + d_t[1] * sh)
        if dist_to_polyline(F2, poly) > 0.15 * w2:
            return None  # точка входа вышла за ось стойки
        h = 4.0 / 3.0 * math.tan(theta / 4.0) * R if exact else 0.4 * dist(e.pos, F2)
        c: Cubic = (e.pos, (e.pos[0] + e.t[0] * h, e.pos[1] + e.t[1] * h),
                    (F2[0] - d_t[0] * h, F2[1] - d_t[1] * h), F2)
        if not all(self.inside(q) for q in flatten(c, 10)[1:-1]):
            return None
        return c

    def foot_link(self, e: End, target: "Stroke") -> Optional[Cubic]:
        """Кратчайшая прямая от конца до оси цели (основание перпендикуляра), если она лежит в материале."""
        poly = self.polys[id(target)]
        best = None
        for a_, b_ in zip(poly, poly[1:]):
            q = _nearest_on_segment(e.pos, a_, b_)
            dd = dist(q, e.pos)
            if best is None or dd < best[0]:
                best = (dd, q)
        if best is None:
            return None
        D, F = best
        if D < 0.5 or D > 0.5 * _width_at(target, F) + 1.5 * self.prm.ext_factor * e.w:
            return None
        if not self.seg_inside(e.pos, F, 4):
            return None
        return line_cubic(e.pos, F)

    def through_extend(self, e: End, rem: float = 1e9) -> bool:
        """Сквозной штрих: ось достраивается до торца, который виден в контуре, но не дальше, чем
        продолжается его сторона (остаток ребра rem) плюс полтолщины."""
        h = self.ahead(e.pos, e.t)
        if h is None or h[0] < 0.05 * e.w or h[0] > max(rem + 0.5 * e.w, 4.0 * e.w):
            return False
        n = h[1].normal(h[2])
        if -(e.t[0] * n[0] + e.t[1] * n[1]) < math.cos(math.radians(50)) or not self.seg_inside(e.pos, h[3], 4):
            return False
        self.extend(e, h[3], "cap")
        self.record_cap(e, h)
        e.pos = h[3]
        e.terminal = True
        e.mark = "terminal"
        return True

    # --- шаги -----------------------------------------------------------------------
    def bridge_gaps(self):
        """Щели внутри цепочки осей (стык с другим штрихом) закрываются плавным мостом."""
        for s in self.strokes:
            n = len(s.axis)
            if n < 2 and not s.closed:
                continue
            axis: List[Cubic] = []
            tags: List[str] = []
            for j in range(n):
                axis.append(s.axis[j])
                tags.append(s.tags[j])
                if j == n - 1 and not s.closed:
                    break
                nxt = s.axis[(j + 1) % n]
                gap = dist(s.axis[j][3], nxt[0])
                chord = vsub(nxt[0], s.axis[j][3])
                ta = end_tangents(s.axis[j])[1]
                tb = end_tangents(nxt)[0]
                # мост короче 1.5 толщины, а его «усы» смотрят вперёд: иначе ось заворачивается назад
                if 0.5 < gap <= 1.5 * s.w_mean and vdot(ta, chord) > 0.1 * gap and vdot(tb, chord) > 0.1 * gap \
                        and self.seg_inside(s.axis[j][3], nxt[0]):
                    h = gap / 3.0
                    axis.append((s.axis[j][3],
                                 (s.axis[j][3][0] + ta[0] * h, s.axis[j][3][1] + ta[1] * h),
                                 (nxt[0][0] - tb[0] * h, nxt[0][1] - tb[1] * h), nxt[0]))
                    tags.append("bridge")
            s.axis, s.tags = axis, tags

    def make_ends(self) -> List[End]:
        ends: List[End] = []
        for s in self.strokes:
            if s.closed:
                continue
            c0, c1 = s.axis[0], s.axis[-1]
            t0 = end_tangents(c0)[0]
            t1 = end_tangents(c1)[1]
            ends.append(End(s, 0, c0[0], (-t0[0], -t0[1]), _width_at(s, c0[0])))
            ends.append(End(s, 1, c1[3], t1, _width_at(s, c1[3])))
        for e in ends:
            h = self.ahead(e.pos, e.t)
            e.terminal = h is not None and h[0] <= self.prm.term_factor * e.w
            if e.terminal:
                self.record_cap(e, h)
        return ends

    def extend(self, e: End, X: Pt, tag: str = "ext"):
        if dist(e.pos, X) < 0.5:
            return
        if e.idx == 1:
            e.s.axis.append(line_cubic(e.pos, X))
            e.s.tags.append(tag)
        else:
            e.s.axis.insert(0, line_cubic(X, e.pos))
            e.s.tags.insert(0, tag)

    def _contour_dist(self, P: Pt, cap: float) -> float:
        """Расстояние от P до ближайшего ребра контура (не дальше cap)."""
        best = cap
        for e in self.a.edges:
            bb = e.bbox
            dx = max(bb[0] - P[0], 0.0, P[0] - bb[2])
            dy = max(bb[1] - P[1], 0.0, P[1] - bb[3])
            if dx * dx + dy * dy > best * best:
                continue
            d, _q = _edge_nearest(e, P)
            best = min(best, d)
        return best

    def _corner_ends_here(self, e1: End, e2: End, X: Pt, sin_t: float) -> bool:
        """Угол L в точке X допустим, только если штрих-прямая в нём действительно кончается.
        Прямой к прямой почти под прямым углом: внешняя вершина угла (X плюс полтолщины вдоль каждого
        штриха) лежит на контуре. Иначе (и для угла с дугой): материал за X вдоль прямого штриха идёт не
        дальше, чем нужно для угла (полтолщины второго штриха, у острого угла больше). Если штрих идёт
        дальше (перекладина д, Д тянется за стойку), это не угол, а T на сквозной штрих."""
        lines = [(e, o) for e, o in ((e1, e2), (e2, e1)) if e.s.kind == "line"]
        wmax = max(e1.w, e2.w)
        if not lines:
            return True
        if e1.s.kind == "line" and e2.s.kind == "line" and sin_t >= 0.85:
            O = (X[0] + 0.5 * e2.w * e1.t[0] + 0.5 * e1.w * e2.t[0], X[1] + 0.5 * e2.w * e1.t[1] + 0.5 * e1.w * e2.t[1])
            if self._contour_dist(O, 0.5 * wmax) <= 0.25 * wmax:
                return True
        for e, o in lines:
            exp = 0.5 * o.w / max(sin_t, 0.35)
            if self.ink_ahead(X, e.t, exp + 0.8 * e.w) > exp + 0.25 * e.w:
                return False
        return True

    def candidates(self, ends: List[End], strict_corner: bool = True, allow_beyond: bool = False) -> list:
        """Кандидаты в соединения: (вид, цена, конец1, конец2, точка, штрих-цель, толщина, sin угла)."""
        prm = self.prm
        cands = []
        free = [e for e in ends if not e.terminal]
        for e in free:  # продление до оси другого штриха (T)
            for s2 in self.strokes:
                if s2 is e.s:
                    continue
                best = None
                poly = self.polys[id(s2)]
                nseg = len(poly) - 1
                for k, (a_, b_) in enumerate(zip(poly, poly[1:])):
                    r = _seg_ray(e.pos, e.t, a_, b_)
                    if r is None or r[0] < -0.3 * e.w:
                        continue
                    if not (0.0 <= r[1] <= 1.0):
                        # прямая цель чуть короче, чем нужно: T на её продолжение (до 0.35 толщины за концом)
                        sl = dist(a_, b_)
                        slack = 0.35 * s2.w_mean / max(sl, 1e-9)
                        if not (allow_beyond and s2.kind == "line" and sl > 1e-6 and
                                ((k == nseg - 1 and 1.0 < r[1] <= 1.0 + slack) or (k == 0 and -slack <= r[1] < 0.0))):
                            continue
                        beyond = True
                    else:
                        beyond = False
                    u = vunit(vsub(b_, a_))
                    sin_t = abs(vcross(e.t, u)) if u else 1.0
                    X = (e.pos[0] + e.t[0] * r[0], e.pos[1] + e.t[1] * r[0])
                    w2 = _width_at(s2, X)
                    # конец штриха упирается в край цели (полтолщины) плюс непокрытый участок стыка
                    # дуга, идущая к прямой почти вдоль неё (острый угол): продление по касательной даёт длинную
                    # диагональ, которой в контуре нет; такой T допустим только вплотную к цели
                    floor = 0.8 if (e.s.kind == "arc" and s2.kind == "line") else 0.5
                    if r[0] <= (0.5 * w2 + prm.ext_factor * e.w) / max(sin_t, floor) and (best is None or r[0] < best[0]):
                        best = (r[0], X, w2, sin_t, beyond)
                if best:
                    sd, X, w2, sin_t, beyond = best
                    # T за концом цели дороже: пусть раньше выбираются гладкое продолжение G1 и обычные стыки
                    cands.append(("T", max(sd, 0.0) / max(e.w, w2) + (1.0 if beyond else 0.0), e, None, X, s2, w2, sin_t))
        for i in range(len(free)):  # два конца: угол (L) или плавное продолжение (G1)
            for j in range(i + 1, len(free)):
                e1, e2 = free[i], free[j]
                if e1.s is e2.s:
                    continue
                wm = max(e1.w, e2.w)
                g = vsub(e2.pos, e1.pos)
                ang = abs(angle_deg(e1.t, (-e2.t[0], -e2.t[1])))
                near_g1 = False
                if ang <= self.G1_DEG:
                    along, perp = vdot(g, e1.t), abs(vcross(g, e1.t))
                    near_g1 = -0.3 * wm <= along <= prm.ext_factor * wm and perp <= 0.4 * wm
                if prm.through_gap > 0.0 and not near_g1:
                    # концы смотрят друг на друга: оси соединяются продлением дальних концов, а не углом ближних
                    D = math.hypot(g[0], g[1])
                    if 0.25 * wm < D <= prm.through_gap * wm:
                        cdir = (g[0] / D, g[1] / D)
                        a1 = abs(angle_deg(e1.t, cdir))
                        a2 = abs(angle_deg(e2.t, (-cdir[0], -cdir[1])))
                        if a1 <= prm.through_deg and a2 <= prm.through_deg:
                            # F идёт раньше T и L; среди F первым берётся ближайший, лучше всего соосный партнёр
                            cands.append(("F", -10.0 + (a1 + a2) / prm.through_deg + 0.5 * D / wm, e1, e2,
                                          lerp(e1.pos, e2.pos, 0.5), None, wm, 1.0))
                if ang <= self.G1_DEG:
                    if near_g1:
                        along, perp = vdot(g, e1.t), abs(vcross(g, e1.t))
                        cands.append(("G1", (abs(along) + perp) / wm, e1, e2, lerp(e1.pos, e2.pos, 0.5), None, wm, 1.0))
                    continue
                cr = vcross(e1.t, e2.t)
                if abs(cr) < 1e-6:
                    continue
                s1, s2 = vcross(g, e2.t) / cr, vcross(g, e1.t) / cr
                k = max(abs(cr), 0.35)
                if s1 < -0.3 * e1.w or s2 < -0.3 * e2.w:
                    continue
                if s1 > (0.5 * e2.w + prm.ext_factor * e1.w) / k or s2 > (0.5 * e1.w + prm.ext_factor * e2.w) / k:
                    continue
                X = (e1.pos[0] + e1.t[0] * s1, e1.pos[1] + e1.t[1] * s1)
                if strict_corner and (e1.s.kind == "line" or e2.s.kind == "line") \
                        and not self._corner_ends_here(e1, e2, X, abs(cr)):
                    continue  # материал идёт за узлом дальше: штрих сквозной, это T, а не угол
                # острый угол прямой с дугой даёт диагональ, которой в контуре нет: такой L дороже прямого угла
                pen = 2.5 * (0.6 - abs(cr)) if (e1.s.kind == "line" or e2.s.kind == "line") and abs(cr) < 0.6 else 0.0
                cands.append(("L", max(s1, 0) / e1.w + max(s2, 0) / e2.w + pen, e1, e2, X, None, wm, abs(cr)))
        # F не отбирает концы у гладкого продолжения G1 (очень близкие соосные концы)
        g1_ends = {id(c[2]) for c in cands if c[0] == "G1"} | {id(c[3]) for c in cands if c[0] == "G1"}
        cands = [c for c in cands if not (c[0] == "F" and (id(c[2]) in g1_ends or id(c[3]) in g1_ends))]
        # сквозная связка нужна только в X: у пары должна быть вторая пара, чья линия её пересекает
        # (иначе это обычный стык арки со стойкой или развилка Y, их строят прежние способы)
        fs = [c for c in cands if c[0] == "F"]

        def crosses(c1, c2) -> bool:
            if len({id(c1[2]), id(c1[3]), id(c2[2]), id(c2[3])}) < 4:
                return False
            p, r = c1[2].pos, vsub(c1[3].pos, c1[2].pos)
            q, s = c2[2].pos, vsub(c2[3].pos, c2[2].pos)
            den = vcross(r, s)
            if abs(den) < 1e-9:
                return False
            qp = vsub(q, p)
            t_ = vcross(qp, s) / den
            u_ = vcross(qp, r) / den
            return 0.05 < t_ < 0.95 and 0.05 < u_ < 0.95

        pairs = [c for c in cands if c[0] in ("F", "G1")]  # партнёром по X может быть и гладкое продолжение G1
        keep = {id(c) for c in fs if any(crosses(c, d) for d in pairs if d is not c)}
        cands = [c for c in cands if c[0] != "F" or id(c) in keep]
        cands.sort(key=lambda c: c[1])
        return cands

    def plan(self, cands: list, banned: set, ends: Optional[List[End]] = None) -> list:
        """Выбор соединений без изменения осей. Дешёвые идут первыми; конец служит одному соединению."""
        prm = self.prm
        used: set = set()
        res = []
        for c in cands:
            kind, cost, e1, e2, X, s2, wm, sin_t = c
            prefer_medial = False

            # Дугообразный рукав может подходить к концу прямой стойки чуть за её
            # измеренным осевым отрезком. Если оба конца направлены к одной точке,
            # а выход за конец стойки не превышает примерно половины её толщины,
            # это не угловой L, а плавный вход дуги в стойку. Переклассифицируем
            # только такую пару и сразу отмечаем оба конца, чтобы второй проход
            # не построил обратное дублирующее соединение.
            if kind == "L" and e2 is not None and {e1.s.kind, e2.s.kind} == {"arc", "line"}:
                arc_end = e1 if e1.s.kind == "arc" else e2
                line_end = e1 if e1.s.kind == "line" else e2
                to_x_line = vsub(X, line_end.pos)
                line_along = vdot(to_x_line, line_end.t)
                line_perp = abs(vcross(to_x_line, line_end.t))
                to_x_arc = vsub(X, arc_end.pos)
                arc_along = vdot(to_x_arc, arc_end.t)
                arc_perp = abs(vcross(to_x_arc, arc_end.t))
                line_tol = 0.52 * line_end.w
                arc_tol = 1.5 * arc_end.w
                own_side = self._signed_side_of_line(arc_end.pos, line_end.s)
                sibling_arm = any(
                    sid != id(arc_end.s) and own_side * side < 0.0
                    for sid, side in self._multi_arm_t_targets.get(id(line_end.s), [])
                )
                # Симметричная конструкция может быть не только у одной стойки
                # с двумя рукавами по разным сторонам (например, B), но и у дуги,
                # соединяющей ДВЕ разные параллельные стойки (левая арка m).
                # Если другой конец этой же дуги уже получил настоящий medial-T
                # вход в первую стойку, допускаем такой же medial-T для второго
                # конца во вторую стойку. Не срабатывает для P (та же стойка)
                # и для R (вторая цель — наклонная ножка, не параллельная стойка).
                paired_medial_arm = False
                for prev in res:
                    if (prev[0] != "T" or prev[9] is None or prev[9].how != "medial"
                            or prev[2].s is not arc_end.s or prev[2].idx == arc_end.idx
                            or prev[5] is None or prev[5] is line_end.s or prev[5].kind != "line"):
                        continue
                    prev_poly = self.polys.get(id(prev[5]), [])
                    cur_poly = self.polys.get(id(line_end.s), [])
                    prev_dir = vunit(vsub(prev_poly[-1], prev_poly[0])) if len(prev_poly) >= 2 else None
                    cur_dir = vunit(vsub(cur_poly[-1], cur_poly[0])) if len(cur_poly) >= 2 else None
                    if (prev_dir is not None and cur_dir is not None
                            and abs(vcross(prev_dir, cur_dir)) <= math.sin(math.radians(12.0))):
                        paired_medial_arm = True
                        break
                if ((sibling_arm or paired_medial_arm) and not line_end.terminal
                        and 0.0 < line_along <= line_tol
                        and line_perp <= max(2.0, 0.06 * line_end.w)
                        and -0.05 * arc_end.w <= arc_along <= arc_tol
                        and arc_perp <= max(2.0, 0.08 * arc_end.w)
                        and self.seg_inside(arc_end.pos, X, 3)):
                    kind = "T"
                    e1, e2 = arc_end, line_end
                    s2 = line_end.s
                    wm = max(arc_end.w, line_end.w)
                    sin_t = abs(vcross(arc_end.t, line_end.t))
                    cost = max(0.0, arc_along) / max(arc_end.w, line_end.w)
                    prefer_medial = True

            if id(e1) in used or (e2 is not None and id(e2) in used) or (id(e1), id(e2)) in banned:
                continue
            sup = self.support(X, e1.w, wm if e2 is None else e2.w, sin_t)
            path: Optional[_Link] = None
            if kind == "F":
                path = self.through_link(e1, e2)
                if path is None:
                    continue
                kind, X = "G1", lerp(e1.pos, e2.pos, 0.5)
            elif kind in ("L", "G1") and prm.medial_joints and e2 is not None \
                    and e1.s.kind == "arc" and e2.s.kind == "arc" \
                    and not self._fork_partner(e1, e2, X, ends):
                # две дуги одной чаши, разорванные у узла контура: ось по середине контура вместо «уса»
                path = self.medial_bridge(e1, e2)
                if path is not None:
                    kind, X = "G1", lerp(e1.pos, e2.pos, 0.5)
            if kind != "G1" and sup < prm.min_support:
                continue  # нет опоры в существующем контуре (у гладкого продолжения G1 углов нет)
            if kind == "T":
                # Т-стык с участием дуги должен быть плавным. Раньше прямая e1->X
                # проходила проверку seg_inside(), после чего extend() добавлял её
                # даже при неудаче tangent_merge(). Отсюда появлялись прямые участки
                # между чашей и стойкой в b/d/p/q.
                curved_join = e1.s.kind == "arc" or s2.kind == "arc"
                arc_to_stem = e1.s.kind == "arc" and s2.kind == "line"
                if path is None and arc_to_stem and prefer_medial:
                    path = self.medial_arm(e1, s2)  # у соединения за концом стойки предпочитаем измеренную середину прохода
                    if path is not None:
                        self._medial_join_targets.add(id(s2))
                if path is None and arc_to_stem and id(s2) in self._medial_join_targets:
                    path = self.merge_link(e1, X, s2)  # второй рукав входит в ту же стойку отдельной плавной дугой
                if path is None and arc_to_stem and prm.arm_continue:
                    path = self.continue_arm(e1, s2, ends)  # продолжение кривой чаши
                if path is None and arc_to_stem and prm.merge_first:
                    cub = self.tangent_merge(e1, s2)
                    path = _Link([cub]) if cub is not None else None
                if path is None and arc_to_stem and prm.medial_joints:
                    path = self.medial_arm(e1, s2)  # ось по настоящей середине контура
                if path is None and arc_to_stem:
                    cub = self.tangent_merge(e1, s2)
                    path = _Link([cub]) if cub is not None else None
                if path is None and curved_join:
                    path = self.merge_link(e1, X, s2)  # вход по касательной цели, самая плавная кубика
                if path is None and curved_join:
                    cub = self.corridor_path(e1, X, s2)
                    path = _Link([cub]) if cub is not None else None
                if curved_join:
                    # Не подменяем неудачную кривую прямым отрезком. Лучше оставить
                    # конец открытым, чем экспортировать геометрически неверное ребро.
                    if path is None:
                        continue
                    if not path.how:
                        path = self.smooth_link(path, e1)
                    X = path.end
                elif not self.seg_inside(e1.pos, X, 3):
                    # Прямой штрих к прямому: если в контуре нет диагоналей, их нет и в оси. Продление идёт
                    # только вдоль самого штриха; не лежит в материале: конец остаётся свободным.
                    if e1.s.kind == "line" and s2.kind == "line":
                        continue
                    cub = self.foot_link(e1, s2) or self.corridor_path(e1, X, s2)
                    if cub is None:
                        continue
                    path = _Link([cub])
                    X = path.end
            elif path is not None:
                pass
            elif kind == "G1":
                if not self.seg_inside(e1.pos, e2.pos):
                    continue
            elif not self.seg_inside(e1.pos, X, 3) or (e2 is not None and not self.seg_inside(e2.pos, X, 3)):
                continue
            if kind != "G1" and path is None and not self.near_ink(X, 0.15 * min(e1.w, wm)):
                continue  # точка стыка вне буквы
            used.add(id(e1))
            if e2 is not None:
                used.add(id(e2))
            res.append((kind, cost, e1, e2, X, s2, wm, sin_t, sup, path))
        # два рукава на одну стойку (верх и низ чаши) строятся одним способом: иначе чаша несимметрична
        by_stem: Dict[int, List[int]] = {}
        for i, r in enumerate(res):
            if r[0] == "T" and r[9] is not None and r[9].how in ("oval", "medial"):
                by_stem.setdefault(id(r[5]), []).append(i)
        for idxs in by_stem.values():
            if len({res[i][9].how for i in idxs}) > 1:
                for i in idxs:
                    kind, cost, e1, e2, X, s2, wm, sin_t, sup, path = res[i]
                    if path.how == "oval":
                        alt = self.medial_arm(e1, s2)
                        if alt is not None:
                            res[i] = (kind, cost, e1, e2, alt.end, s2, wm, sin_t, sup, alt)
        return res

    def reroute(self, plan: list, cands: list) -> set:
        """Угол L двух штрихов, рядом с которым проходит ось третьего штриха той же части
        буквы (рука и нога k рядом со стойкой), заменяется двумя T на этот третий штрих."""
        banned = set()
        has_T = {(id(c[2]), id(c[5])) for c in cands if c[0] == "T"}
        for kind, cost, e1, e2, X, s2, wm, sin_t, sup, path in plan:
            if kind != "L":
                continue
            for s3 in self.strokes:
                if s3 is e1.s or s3 is e2.s or not self.same_ink(e1.s, s3):
                    continue
                d3 = dist_to_polyline(X, self.polys[id(s3)])
                w3 = _width_at(s3, X)
                if d3 > 0.5 * w3 and (id(e1), id(s3)) in has_T and (id(e2), id(s3)) in has_T:
                    banned.add((id(e1), id(e2)))
                    break
        return banned

    def apply_plan(self, plan: list, ends: List[End]) -> None:
        """Применяет выбранные соединения: продления осей, мосты, стыки."""
        prm = self.prm
        for kind, cost, e1, e2, X, s2, wm, sin_t, sup, path in plan:
            if kind == "G1":
                if path is not None:  # ось по середине контура между двумя дугами
                    self.apply_link(e1, path)
                else:
                    h = dist(e1.pos, e2.pos) / 3.0
                    c = (e1.pos, (e1.pos[0] + e1.t[0] * h, e1.pos[1] + e1.t[1] * h),
                         (e2.pos[0] + e2.t[0] * h, e2.pos[1] + e2.t[1] * h), e2.pos)
                    self.apply_link(e1, _Link([c], "bridge"))
                e1.used = e2.used = True
                self.joints.append(Joint("G1", X, [e1.s, e2.s], sup))
                continue
            if path is not None:
                self.apply_link(e1, path)
            else:
                self.extend(e1, X)
            e1.used = True
            if kind == "L":
                self.extend(e2, X)
                e2.used = True
                j = Joint("L", X, [e1.s, e2.s], sup)
                # третий свободный конец, чья линия проходит через этот же узел (развилка Y)
                for e3 in ends:
                    if e3.used or e3.terminal or e3.s in (e1.s, e2.s):
                        continue
                    g = vsub(X, e3.pos)
                    along, perp = vdot(g, e3.t), abs(vcross(g, e3.t))
                    # третий конец идёт к узлу строго вдоль своего направления: продление не может быть диагональю
                    if -0.3 * e3.w <= along <= prm.ext_factor * max(e3.w, e1.w, e2.w) / 0.5 and perp <= max(0.06 * e3.w, 2.0) \
                            and self.seg_inside(e3.pos, X, 3):
                        self.extend(e3, (e3.pos[0] + e3.t[0] * along, e3.pos[1] + e3.t[1] * along))
                        e3.used = True
                        j.strokes.append(e3.s)
                        j.kind = "Y"
                if j.kind == "L":
                    self.corners.append((X, e1, e2))
                self.joints.append(j)
            else:
                self.stretch_target(s2, X)
                if e2 is not None:
                    e2.used = True
                self.joints.append(Joint("T", X, [e1.s, s2], sup))

    def stretch_target(self, s2: Stroke, X: Pt) -> None:
        """Точка T лежит за концом прямой цели (до 0.35 толщины): цель достраивается прямо до X."""
        poly = self.polys[id(s2)]
        if dist_to_polyline(X, poly) <= 0.5 or s2.kind != "line":
            return
        p0, p1 = s2.axis[0][0], s2.axis[-1][3]
        if dist(X, p1) <= dist(X, p0):
            s2.axis.append(line_cubic(p1, X))
            s2.tags.append("ext")
        else:
            s2.axis.insert(0, line_cubic(X, p0))
            s2.tags.insert(0, "ext")

    def _cap_through_line_junctions(self, ends: List[End]) -> bool:
        """Продлевает прямую стойку через T-развилку до её настоящего торца.

        Иногда конец измеренной прямой совпадает с концом боковой дуги. Если считать
        его обычным свободным концом, планировщик тратит его на T и отрезает саму стойку
        в месте ответвления. Здесь проверяется, что по касательной прямой ещё есть
        существенный участок материала до торцевого контура. Тогда прямая продлевается
        до контура, а T-развилка регистрируется в старой точке без изменения геометрии дуги.
        Плавное G1-продолжение не трогаем.
        """
        changed = False
        cos_cap = math.cos(math.radians(50.0))
        for line_end in ends:
            if line_end.s.kind != "line" or line_end.terminal:
                continue
            arc_matches = []
            for arc_end in ends:
                if arc_end.s.kind != "arc" or arc_end.terminal or arc_end.s is line_end.s:
                    continue
                tol = max(2.0, 0.08 * min(line_end.w, arc_end.w))
                if dist(line_end.pos, arc_end.pos) > tol:
                    continue
                # Если концы продолжают друг друга по касательной, это G1, а не T.
                continuation = abs(angle_deg(line_end.t,
                                             (-arc_end.t[0], -arc_end.t[1])))
                if continuation <= self.G1_DEG:
                    continue
                arc_matches.append(arc_end)
            if not arc_matches:
                continue

            hit = self.ahead(line_end.pos, line_end.t)
            if hit is None or self.prm.cap_factor <= 0:
                continue
            if not (max(self.prm.term_factor, 0.45) * line_end.w < hit[0]
                    <= max(self.prm.cap_factor, self.prm.term_factor) * line_end.w):
                continue
            n = hit[1].normal(hit[2])
            near_convex = any(v.kind == "convex" and dist(v.pos, hit[3]) <= 0.8 * line_end.w
                              for v in self.a.vertices)
            if (-(line_end.t[0] * n[0] + line_end.t[1] * n[1]) < cos_cap
                    or not near_convex or not self.seg_inside(line_end.pos, hit[3], 3)):
                continue

            old_pos = line_end.pos
            self.extend(line_end, hit[3], "cap")
            self.record_cap(line_end, hit)
            line_end.pos = hit[3]
            line_end.terminal = True
            line_end.mark = "terminal"
            for arc_end in arc_matches:
                # Фиксируем существующую геометрическую развилку: вершину не создаём,
                # ось дуги не двигаем и не подгоняем к пересечению касательных.
                arc_end.terminal = True
                arc_end.mark = "terminal"
                support = self.support(old_pos, line_end.w, arc_end.w, 1.0)
                self.joints.append(Joint("T", old_pos, [arc_end.s, line_end.s], support))
            changed = True
        if changed:
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        return changed

    def _cap_consumed_t_stems(self, ends: List[End]) -> bool:
        """Продлевает прямую стойку через T-развилку, если её конечный узел был занят дугой.

        В отличие от свободного конца, конец прямой может быть помечен used=True самим
        соединением T. Это не должно обрывать сквозную стойку: если по её направлению
        внутри материала остаётся участок до видимого торца, он достраивается, а точка T
        остаётся на прежнем месте.
        """
        changed = False
        cos_cap = math.cos(math.radians(50.0))
        for e in ends:
            if not e.used or e.s.kind != "line" or e.terminal:
                continue
            # Конец должен быть именно узлом T между прямой стойкой и дуговым штрихом.
            is_t_branch = any(
                j.kind == "T"
                and any(s is e.s for s in j.strokes)
                and any(s.kind == "arc" for s in j.strokes if s is not e.s)
                and dist(e.pos, j.pos) <= max(2.0, 0.08 * e.w)
                for j in self.joints
            )
            if not is_t_branch:
                continue
            hit = self.ahead(e.pos, e.t)
            if hit is None or self.prm.cap_factor <= 0:
                continue
            if not (0.05 * e.w < hit[0]
                    <= max(self.prm.cap_factor, self.prm.term_factor) * e.w):
                continue
            n = hit[1].normal(hit[2])
            near_convex = any(
                v.kind == "convex" and dist(v.pos, hit[3]) <= 0.8 * e.w
                for v in self.a.vertices
            )
            if (-(e.t[0] * n[0] + e.t[1] * n[1]) < cos_cap
                    or not near_convex
                    or not self.seg_inside(e.pos, hit[3], 3)):
                continue
            self.extend(e, hit[3], "cap")
            self.record_cap(e, hit)
            e.pos = hit[3]
            e.terminal = True
            e.mark = "cap"
            changed = True
        if changed:
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        return changed

    def _smooth_medial_axes(self) -> int:
        """Аккуратно сглаживает внутренние колебания осей, созданных по срединной трассе.

        Перестраиваются только открытые криволинейные штрихи, содержащие medial/bridge
        сегменты. Концы, их касательные и топология стыков фиксированы. Новая цепочка
        принимается только при ограниченном двустороннем отклонении от старой, полном
        нахождении внутри материала и уменьшении изгибной энергии.
        """
        changed = 0
        for stroke in self.strokes:
            if (stroke.closed or stroke.kind != "arc" or len(stroke.axis) < 2
                    or not any(tag in ("mid", "bridge") for tag in stroke.tags)):
                continue
            old_axis = list(stroke.axis)
            old_tags = list(stroke.tags)
            widths = sorted(w for _p, w in stroke.prof if w > 1e-6)
            width_ref = widths[len(widths) // 2] if widths else max(stroke.w_mean, 1.0)
            # Допуск не превышает 3% типичной местной толщины и абсолютный предел 5 units.
            tol = max(0.75, min(5.0, 0.03 * width_ref))

            old_poly: List[Pt] = []
            for c in old_axis:
                n = max(12, min(96, int(math.ceil(_cubic_len(c) / max(2.0, 0.045 * width_ref)))))
                part = flatten(c, n)
                if old_poly and dist(old_poly[-1], part[0]) < 1e-6:
                    part = part[1:]
                old_poly.extend(part)
            if len(old_poly) < 6:
                continue

            t0 = end_tangents(old_axis[0])[0]
            t1 = end_tangents(old_axis[-1])[1]
            candidate = _fit_path(old_poly, t0, t1, tol)
            if not candidate:
                continue
            new_poly: List[Pt] = []
            for c in candidate:
                n = max(24, min(128, int(math.ceil(_cubic_len(c) / max(1.5, 0.025 * width_ref)))))
                part = flatten(c, n)
                if new_poly and dist(new_poly[-1], part[0]) < 1e-6:
                    part = part[1:]
                new_poly.extend(part)

            # Фиксируем терминальные узлы и не допускаем сглаживания через вырез.
            if dist(candidate[0][0], old_axis[0][0]) > 1e-5 or dist(candidate[-1][3], old_axis[-1][3]) > 1e-5:
                continue
            max_old_to_new = max(dist_to_polyline(q, new_poly) for q in old_poly)
            max_new_to_old = max(dist_to_polyline(q, old_poly) for q in new_poly)
            if max(max_old_to_new, max_new_to_old) > 1.25 * tol:
                continue
            if not all(self.inside(q) for q in new_poly[1:-1]):
                continue
            old_energy = self._bend_energy(old_poly)
            new_energy = self._bend_energy(new_poly)
            if new_energy >= old_energy * 0.98:
                continue

            # Сохраняем концевые типы сегментов для дальнейшего редактирования/экспорта;
            # новые внутренние участки помечаем как построенные по средней линии.
            new_tags = ["mid"] * len(candidate)
            if len(candidate) > 1:
                new_tags[0] = old_tags[0]
                new_tags[-1] = old_tags[-1]
            elif old_tags[0] == "fit" or old_tags[-1] == "fit":
                new_tags[0] = "fit"
            else:
                new_tags[0] = old_tags[0]
            stroke.axis = candidate
            stroke.tags = new_tags
            changed += 1
        if changed:
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        return changed

    # --- выравнивание кривизны осей у стыков (v23) ---------------------------------------------
    def _fair_axes(self) -> int:
        """Убирает зигзаги кривизны, S-изгибы и тугие завитки осей у стыков штрихов.

        Ось режется на группы между закреплёнными узлами: концы штриха, места, где на ось садятся
        другие штрихи или лежит узел стыка, и настоящие углы (излом касательной больше corner_deg).
        Внутри группы угол наклона касательной выравнивается сплайном (см. _fair_polyline). Положение
        и касательные в закреплённых узлах не меняются. Результат принимается только если ось
        стала заметно ровнее, сдвиг нигде не превысил fair_tol местных толщин, ось осталась внутри
        материала и не получила новых пересечений с другими осями.
        """
        prm = self.prm
        if not prm.fair_axes or prm.fair_tol <= 0 or prm.fair_len <= 0:
            return 0
        changed = 0
        for s in self.strokes:
            try:
                if self._fair_stroke(s):
                    changed += 1
            except Exception:  # выравнивание: необязательная косметика, ошибка не должна ронять разбор буквы
                continue
        if changed:
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        return changed

    def _fair_stroke(self, s: Stroke, corner_deg: float = 25.0) -> bool:
        prm = self.prm
        if s.closed or not s.axis:
            return False
        if len(s.axis) == 1 and is_flat(s.axis[0], 0.05):
            return False
        chain, tags = list(s.axis), list(s.tags or ["fit"] * len(s.axis))
        if len(tags) != len(chain):
            tags = (tags + ["fit"] * len(chain))[:len(chain)]
        ws = sorted(w for _p, w in s.prof if w > 1e-6)
        w_ref = ws[len(ws) // 2] if ws else max(s.w_mean, 1.0)
        # --- закреплённые места на оси: узлы стыков и концы других осей, лежащие на этой оси
        # G1 не закрепляем: его точка лишь середина между концами двух осей, а концы и так на месте.
        cand: List[Pt] = [j.pos for j in self.joints if j.kind != "G1" and any(t is s for t in j.strokes)]
        for s2 in self.strokes:
            if s2 is not s and s2.axis:
                cand.append(s2.axis[0][0])
                cand.append(s2.axis[-1][3])
        inner: Dict[int, List[float]] = {}
        pin_pts: List[Pt] = []
        for X in cand:
            best = (1e18, 0, 0.0)
            for ci, c in enumerate(chain):
                d, _q, t = _cubic_nearest_param(c, X)  # возвращает (расстояние, точка, t)
                if d < best[0]:
                    best = (d, ci, t)
            d, ci, t = best
            if d > 1.5:
                continue
            pin_pts.append(X)
            c = chain[ci]
            if dist(X, c[0]) >= 1.0 and dist(X, c[3]) >= 1.0 and 0.002 < t < 0.998:
                inner.setdefault(ci, []).append(t)
        # --- режем кубики в закреплённых местах
        cut: List[Cubic] = []
        cut_tags: List[str] = []
        for ci, c in enumerate(chain):
            ts = sorted(set(inner.get(ci, [])))
            rest, t_prev = c, 0.0
            for t in ts:
                a_, b_ = split_cubic(rest, (t - t_prev) / (1.0 - t_prev))
                cut.append(a_)
                cut_tags.append(tags[ci])
                rest, t_prev = b_, t
            cut.append(rest)
            cut_tags.append(tags[ci])
        chain, tags = cut, cut_tags
        n = len(chain)
        hard = {0, n}
        for i in range(1, n):
            node = chain[i][0]
            if any(dist(node, X) < 1.5 for X in pin_pts):
                hard.add(i)
                continue
            ta = end_tangents(chain[i - 1])[1]
            tb = end_tangents(chain[i])[0]
            if abs(angle_deg(ta, tb)) > corner_deg:
                hard.add(i)
        idx = sorted(hard)
        h = max(1.5, min(5.0, 0.035 * w_ref))
        lam = (prm.fair_len * w_ref / (2.0 * math.pi * h)) ** 4
        others = [self.polys[id(o)] for o in self.strokes if o is not s and id(o) in self.polys]
        new_chain: List[Cubic] = []
        new_tags: List[str] = []
        any_change = False
        for g0, g1 in zip(idx, idx[1:]):
            grp, gtags = chain[g0:g1], tags[g0:g1]
            res = self._fair_group(s, grp, gtags, w_ref, h, lam, others)
            if res is None:
                new_chain.extend(grp)
                new_tags.extend(gtags)
            else:
                new_chain.extend(res[0])
                new_tags.extend(res[1])
                any_change = True
        if not any_change:
            return False
        s.axis, s.tags = new_chain, new_tags
        return True

    def _fair_group(self, s: Stroke, grp: List[Cubic], gtags: List[str], w_ref: float, h: float,
                    lam: float, others: List[List[Pt]]) -> Optional[Tuple[List[Cubic], List[str]]]:
        prm = self.prm
        poly: List[Pt] = []
        for c in grp:
            part = flatten(c, max(6, int(math.ceil(_cubic_len(c) / 1.0))))
            if poly and dist(poly[-1], part[0]) < 1e-6:
                part = part[1:]
            poly.extend(part)
        L = sum(dist(p, q) for p, q in zip(poly, poly[1:]))
        N = int(round(L / h))
        if N < 12:
            return None
        P = _resample_open(poly, N)
        t0 = end_tangents(grp[0])[0]
        t1 = end_tangents(grp[-1])[1]
        # Ограничение сдвига: по нормали к исходной оси не больше fair_tol местных толщин.
        wl = [min(_width_at(s, q), w_ref) for q in P]  # не больше медианной толщины: у контрастных шрифтов утолщения иначе дают слишком большой допуск
        nrm: List[Pt] = []
        for i in range(N + 1):
            a_, b_ = P[max(0, i - 1)], P[min(N, i + 1)]
            u = vunit(vsub(b_, a_)) or (1.0, 0.0)
            nrm.append((-u[1], u[0]))

        def worst(Qx: List[Pt]) -> float:
            r = 0.0
            for i in range(1, N):
                dx, dy = Qx[i][0] - P[i][0], Qx[i][1] - P[i][1]
                r = max(r, abs(dx * nrm[i][0] + dy * nrm[i][1]) / max(1e-6, prm.fair_tol * wl[i]))
            return r

        # Если сдвиг упирается в допуск, длина выравнивания уменьшается: мелкие волны убираются
        # целиком, а крупная форма остаётся нетронутой (пропорциональное ослабление оставляло бы
        # часть дрожания).
        Q = None
        st0 = st1 = (0.0, 0.0, 0)
        for k in range(8):
            Qk, st0, st1 = _fair_polyline(P, t0, t1, lam * (0.8 ** (4 * k)))
            if worst(Qk) <= 1.0:
                Q = Qk
                break
        if Q is None:
            return None
        # Принимаем, только если ось заметно ровнее и выравнивание не создало ничего нового:
        # ни более острого поворота, ни лишних S-изгибов.
        if st0[0] < 1e-4 or st1[0] > 0.8 * st0[0] or st1[1] > 1.02 * st0[1] or st1[2] > st0[2]:
            return None
        if not all(self.inside(q) for q in Q[1:-1]):
            return None
        fit = _fit_path(Q, t0, t1, max(0.8, min(1.8, 0.01 * w_ref)))
        if not fit or dist(fit[0][0], grp[0][0]) > 1e-5 or dist(fit[-1][3], grp[-1][3]) > 1e-5:
            return None
        new_poly: List[Pt] = []
        for c in fit:
            part = flatten(c, max(8, int(math.ceil(_cubic_len(c) / 2.0))))
            if new_poly and dist(new_poly[-1], part[0]) < 1e-6:
                part = part[1:]
            new_poly.extend(part)
        if _count_crossings(new_poly, others) > _count_crossings(poly, others):
            return None
        out_tags: List[str] = []
        for c in fit:
            mid = bez_pt(c, 0.5)
            k = min(range(len(grp)), key=lambda q: dist(mid, bez_pt(grp[q], 0.5)))
            out_tags.append(gtags[k])
        return fit, out_tags

    def run(self):
        prm = self.prm
        self._medial_join_targets.clear()
        self.bridge_gaps()
        self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        ends = self.make_ends()
        self._cap_through_line_junctions(ends)
        for _ in range(2):  # сквозные штрихи: угол L с ними заменяется на T
            changed = False
            for c in self.candidates(ends, strict_corner=False):  # сквозные штрихи ищем по всем углам
                if c[0] != "L":
                    continue
                e1, e2 = c[2], c[3]
                r1, r2 = self.remaining(e1), self.remaining(e2)
                t1 = r1 > 1.0 * e2.w + 0.35 * e1.w
                t2 = r2 > 1.0 * e1.w + 0.35 * e2.w
                if prm.through_exact:
                    # материал за углом сверх естественного выступа (полтолщины другого штриха, у острого угла больше)
                    sn = max(c[7], 0.35)
                    t1 = t1 and (r1 - dist(e1.pos, c[4])) > 0.5 * e2.w / sn + 0.35 * e1.w
                    t2 = t2 and (r2 - dist(e2.pos, c[4])) > 0.5 * e1.w / sn + 0.35 * e2.w
                for e, mine, other, rem in ((e1, t1, t2, r1), (e2, t2, t1, r2)):
                    if mine and not other and not e.terminal and self.through_extend(e, rem):
                        changed = True
            if not changed:
                break
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        # Отмечаем стойки, к которым подходит ещё одна отдельная дуга. Это
        # позволяет отличить внутренний рукав многодугового глифа (m, B, R)
        # от одиночного замкнутого контура с хвостом (Q) или обычного угла.
        self._multi_arm_t_targets = {}
        for c in self.candidates(ends, allow_beyond=True):
            if c[0] == "T" and c[5] is not None and c[5].kind == "line" and c[2].s.kind == "arc":
                side_value = self._signed_side_of_line(c[2].pos, c[5])
                # Почти нулевое смещение не задаёт надёжную сторону стойки.
                if abs(side_value) >= 0.05 * max(c[5].w_mean, 1.0):
                    side = 1 if side_value > 0.0 else -1
                    self._multi_arm_t_targets.setdefault(id(c[5]), []).append((id(c[2].s), side))
        cands = self.candidates(ends)
        banned: set = set()
        plan = self.plan(cands, banned, ends)
        for _ in range(3):
            more = self.reroute(plan, cands) - banned
            if not more:
                break
            banned |= more
            plan = self.plan(cands, banned, ends)
        self.apply_plan(plan, ends)
        # второй проход: оси уже продлены (угол L, мост); у оставшихся свободных концов могут появиться
        # T на продлённую часть (стойка у д садится на перекладину, которая дотянулась до ножки)
        for _ in range(2):
            rest = [e for e in ends if not e.used and not e.terminal]
            if not rest:
                break
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
            # T за концом прямой цели берём только теперь: к этому времени перекладины и стойки достроены,
            # и у конца есть выбор получше диагонали к ближайшему торцу
            cands2 = [c for c in self.candidates(rest, allow_beyond=True) if c[0] == "T"]
            # Если один рукав уже вошёл по средней линии в прямую стойку,
            # второй рукав того же узла должен продолжить вход в эту же стойку.
            # Не позволяем более короткому T на соседнюю дугу перехватить конец:
            # иначе дуги соединяются друг с другом, а вертикальная стойка остаётся
            # короче нужного и получается ложная диагональная топология.
            preferred_line_targets = {
                id(c[2]): id(c[5])
                for c in cands2
                if c[5] is not None and c[5].kind == "line"
                and id(c[5]) in self._medial_join_targets
            }
            if preferred_line_targets:
                cands2 = [
                    c for c in cands2
                    if id(c[2]) not in preferred_line_targets
                    or (c[5] is not None and id(c[5]) == preferred_line_targets[id(c[2])])
                ]
            plan2 = self.plan(cands2, set(), ends)
            if not plan2:
                break
            self.apply_plan(plan2, ends)
        # T-стык может занять конец прямой стойки, хотя она продолжается внутри материала.
        # Возвращаем стойке сквозную геометрию до торца, не перемещая сам узел T.
        self._cap_consumed_t_stems(ends)
        # свободные концы: достраиваем до торца, который виден в контуре
        cos_cap = math.cos(math.radians(50))
        for e in ends:
            if e.used:
                continue
            if e.terminal and not (prm.cap_terminal and e.s.kind == "line"):
                e.mark = "terminal"  # торец дуги (e, a, s): ось кончается там, где кончается штрих
                continue
            h = self.ahead(e.pos, e.t)
            if h is not None and prm.cap_factor > 0 and 0.05 * e.w < h[0] <= max(prm.cap_factor, prm.term_factor) * e.w:
                n = h[1].normal(h[2])
                near_convex = any(v.kind == "convex" and dist(v.pos, h[3]) <= 0.8 * e.w for v in self.a.vertices)
                if -(e.t[0] * n[0] + e.t[1] * n[1]) >= cos_cap and near_convex:
                    # Конец оси только обрезается по настоящей границе контура.
                    # Близость конца другой оси не является основанием создавать L-стык:
                    # такое соединение меняет топологию и может изломать обе оси.
                    self.extend(e, h[3], "cap")
                    self.record_cap(e, h)
                    e.mark = "cap"
                    continue
            e.mark = "terminal" if e.terminal else "open"
        self.merge_nodes()
        self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        self.crossings()
        if prm.link_parts:
            self.link_components()
            self.polys = {id(s): _axis_poly(s) for s in self.strokes}
        # Сглаживаем только трассируемые срединные оси; концы и найденные стыки остаются на месте.
        self._smooth_medial_axes()
        # Затем выравниваем кривизну у стыков: контур гладкий, и ось не должна «ходить волной».
        self._fair_axes()
        for s in self.strokes:
            s.length = sum(_cubic_len(c) for c in s.axis)
        self.a.joints = self.joints
        self.a.end_marks = [(e.pos, e.mark) for e in ends if e.mark in ("open", "cap")]


    # --- слияние близких узлов ------------------------------------------------------------
    @staticmethod
    def _end_tangent(s: Stroke, idx: int) -> Pt:
        c = s.axis[-1] if idx == 1 else s.axis[0]
        t = vunit(vsub(c[3], c[2])) if idx == 1 else vunit(vsub(c[0], c[1]))
        if t is None:
            t = vunit(vsub(c[3], c[0])) if idx == 1 else vunit(vsub(c[0], c[3]))
        return t or (1.0, 0.0)

    @staticmethod
    def _move_end(s: Stroke, idx: int, M: Pt) -> None:
        """Переносит конец оси штриха в точку M: прямое продление перестраивается, кривая сдвигается за концом."""
        axis, tags = s.axis, s.tags
        c = axis[-1] if idx == 1 else axis[0]
        end = c[3] if idx == 1 else c[0]
        if dist(end, M) < 0.05:
            return
        tag = tags[-1] if idx == 1 else tags[0]
        if tag == "fit":  # конец измеренной оси: достраиваем коротким прямым участком
            if idx == 1:
                axis.append(line_cubic(end, M))
                tags.append("ext")
            else:
                axis.insert(0, line_cubic(M, end))
                tags.insert(0, "ext")
            return
        chord = vunit(vsub(c[3], c[0]))
        straight = chord is not None and all(abs(vcross(chord, vsub(q, c[0]))) <= 0.25 for q in (c[1], c[2]))
        if straight:
            new = line_cubic(c[0], M) if idx == 1 else line_cubic(M, c[3])
        else:
            d = vsub(M, end)
            new = (c[0], c[1], (c[2][0] + d[0], c[2][1] + d[1]), M) if idx == 1 else \
                (M, (c[1][0] + d[0], c[1][1] + d[1]), c[2], c[3])
        if idx == 1:
            axis[-1] = new
        else:
            axis[0] = new

    def link_components(self) -> None:
        """Буква распалась на части, не связанные узлами (у k ножки сходятся в узел, но не соединены со стойкой):
        меньшая часть соединяется с ближайшей осью другой части. Звено: прямой отрезок от узла части до оси,
        он лежит в материале и не длиннее 1.5 толщины. Если такого отрезка нет, части остаются как есть."""
        prm = self.prm
        for _ in range(3):
            idx = {id(s): i for i, s in enumerate(self.strokes)}
            parent = list(range(len(self.strokes)))

            def find(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            for j in self.joints:
                ids = [idx[id(s)] for s in j.strokes if id(s) in idx]
                for k in ids[1:]:
                    parent[find(ids[0])] = find(k)
            comps: Dict[int, List[Stroke]] = {}
            for i, s in enumerate(self.strokes):
                comps.setdefault(find(i), []).append(s)
            if len(comps) < 2:
                return
            clen = {r: sum(sum(_cubic_len(c) for c in s.axis) for s in ss) for r, ss in comps.items()}
            best = None  # (длина, P, Q, штрих узла, штрих цели)
            for r, ss in comps.items():
                if r == max(clen, key=clen.get):
                    continue
                nodes = []  # узлы части (углы и развилки): к ним, а не к свободным концам, крепится звено
                for j in self.joints:
                    if j.kind not in ("L", "Y"):
                        continue
                    for s in j.strokes:
                        if any(s is t for t in ss):
                            for pt in (s.axis[0][0], s.axis[-1][3]):
                                if dist(pt, j.pos) <= 1.5:
                                    nodes.append((j.pos, s))
                            break
                for P, sP in nodes:
                    for r2, ss2 in comps.items():
                        if r2 == r:
                            continue
                        for s2 in ss2:
                            poly = self.polys[id(s2)]
                            for a_, b_ in zip(poly, poly[1:]):
                                Q = _nearest_on_segment(P, a_, b_)
                                d = dist(P, Q)
                                lim = 1.5 * max(sP.w_mean, s2.w_mean)
                                if 0.05 < d <= lim and (best is None or d < best[0]) and self.seg_inside(P, Q, 3):
                                    best = (d, P, Q, sP, s2)
            if best is None:
                return
            d, P, Q, sP, s2 = best
            # звено дописывается к тому концу оси штриха, где лежит узел
            if dist(P, sP.axis[-1][3]) <= dist(P, sP.axis[0][0]):
                sP.axis.append(line_cubic(P, Q))
                sP.tags.append("ext")
            else:
                sP.axis.insert(0, line_cubic(Q, P))
                sP.tags.insert(0, "ext")
            self.joints.append(Joint("T", Q, [sP, s2], 1.0))

    def merge_nodes(self) -> None:
        """Узлы L, T, Y и концы осей, подходящие к ним, ближе prm.node_merge толщины сливаются в один узел.
        Без этого у Y, К, ж две ветви садятся в точки в нескольких единицах друг от друга (два узла вместо одного).
        Новая точка узла: пересечение направлений подходящих осей по методу наименьших квадратов (оси остаются
        почти прямыми), для T она ещё и ложится на ось сквозного штриха."""
        prm = self.prm
        if prm.node_merge <= 0.0:
            return
        js = [j for j in self.joints if j.kind in ("L", "T", "Y")]
        if not js:
            return

        def dm_of(*strokes) -> float:
            return prm.node_merge * max(max(s.w_mean for s in strokes), 1.0)

        # Полная связь (complete-link), а не транзитивная цепочка A-B-C:
        # все узлы двух объединяемых групп должны быть попарно достаточно близки.
        parent = list(range(len(js)))
        members: Dict[int, List[int]] = {i: [i] for i in range(len(js))}

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        pairs = sorted((dist(js[i].pos, js[k].pos), i, k)
                       for i in range(len(js)) for k in range(i + 1, len(js)))
        for _distance, i, k in pairs:
            ri, rk = find(i), find(k)
            if ri == rk:
                continue
            left, right = members[ri], members[rk]
            valid = True
            for ai in left:
                for bi in right:
                    limit = dm_of(*(js[ai].strokes + js[bi].strokes))
                    if dist(js[ai].pos, js[bi].pos) > limit:
                        valid = False
                        break
                if not valid:
                    break
            if valid:
                parent[rk] = ri
                members[ri] = left + right
                del members[rk]
        groups: Dict[int, List[int]] = {}
        for root, idxs in members.items():
            groups[find(root)] = idxs
        dead: List[Joint] = []
        for idxs in groups.values():
            members = [js[i] for i in idxs]
            strokes = []
            for j in members:
                for s in j.strokes:
                    if all(s is not t for t in strokes):
                        strokes.append(s)
            dm = dm_of(*strokes)
            P = (sum(j.pos[0] for j in members) / len(members), sum(j.pos[1] for j in members) / len(members))
            # концы осей, подходящие к узлу, и сквозные штрихи (ось проходит через узел)
            eps: List[Tuple[Stroke, int]] = []
            through: List[Stroke] = []
            for s in strokes:
                p0, p1 = s.axis[0][0], s.axis[-1][3]
                d0, d1 = min(dist(p0, j.pos) for j in members), min(dist(p1, j.pos) for j in members)
                idx, d = (0, d0) if d0 <= d1 else (1, d1)
                if d <= dm:
                    eps.append((s, idx))
                else:
                    through.append(s)
            if len(members) == 1 and not any(dist((s.axis[0][0] if i == 0 else s.axis[-1][3]), P) > 0.05 for s, i in eps):
                continue  # все концы уже ровно в узле
            # точка узла: наименьшие квадраты по направлениям подходящих осей
            M = P
            if len(eps) >= 2:
                a11 = a12 = a22 = b1 = b2 = 0.0
                for s, i in eps:
                    E = s.axis[0][0] if i == 0 else s.axis[-1][3]
                    t = self._end_tangent(s, i)
                    n = (-t[1], t[0])
                    a11 += n[0] * n[0]
                    a12 += n[0] * n[1]
                    a22 += n[1] * n[1]
                    nE = n[0] * E[0] + n[1] * E[1]
                    b1 += n[0] * nE
                    b2 += n[1] * nE
                det = a11 * a22 - a12 * a12
                if det > 0.05 * len(eps) * len(eps) * 0.25:  # направления не почти параллельны
                    Q = ((a22 * b1 - a12 * b2) / det, (-a12 * b1 + a11 * b2) / det)
                    if dist(Q, P) <= dm:
                        M = Q
            # узел T лежит на оси сквозного штриха
            for s in through:
                poly = _axis_poly(s)
                if len(poly) >= 2:
                    Qp = min((_nearest_on_segment(M, a_, b_) for a_, b_ in zip(poly, poly[1:])), key=lambda q: dist(q, M))
                    if dist(Qp, M) <= dm:
                        M = Qp
            for s, i in eps:
                self._move_end(s, i, M)
            keep = members[0]
            keep.pos = M
            keep.strokes = strokes
            keep.support = max(j.support for j in members)
            if len(strokes) >= 3:
                keep.kind = "Y" if not through else keep.kind
            dead.extend(members[1:])
            for k, (X, e1, e2) in enumerate(self.corners):
                if any(dist(X, j.pos) < 1e-6 or dist(X, j0) < 1e-6 for j in members for j0 in [j.pos]) or \
                        any(dist(X, P0) < 1e-6 for P0 in [m_.pos for m_ in members]):
                    self.corners[k] = (M, e1, e2)
        if dead:
            self.joints = [j for j in self.joints if all(j is not d for d in dead)]

    def crossings(self):
        """Оси двух штрихов пересекаются вдали от концов: узел X (скажем, диагонали x)."""
        for i, s1 in enumerate(self.strokes):
            p1 = self.polys[id(s1)]
            b1 = (min(q[0] for q in p1), min(q[1] for q in p1), max(q[0] for q in p1), max(q[1] for q in p1))
            for s2 in self.strokes[i + 1:]:
                p2 = self.polys[id(s2)]
                b2 = (min(q[0] for q in p2), min(q[1] for q in p2), max(q[0] for q in p2), max(q[1] for q in p2))
                if b1[0] > b2[2] or b2[0] > b1[2] or b1[1] > b2[3] or b2[1] > b1[3]:
                    continue
                for a_, b_ in zip(p1, p1[1:]):
                    d = vsub(b_, a_)
                    L = math.hypot(d[0], d[1])
                    if L < 1e-9:
                        continue
                    u1 = (d[0] / L, d[1] / L)
                    for c_, e_ in zip(p2, p2[1:]):
                        r = _seg_ray(a_, u1, c_, e_)
                        if r is None or not (0.0 <= r[0] <= L) or not (0.0 <= r[1] <= 1.0):
                            continue
                        X = (a_[0] + u1[0] * r[0], a_[1] + u1[1] * r[0])
                        w1, w2 = _width_at(s1, X), _width_at(s2, X)
                        lim = 0.5 * max(w1, w2)
                        if any(dist(X, q) < lim for q in (p1[0], p1[-1], p2[0], p2[-1])):
                            continue
                        if any(dist(X, j.pos) < lim for j in self.joints):
                            continue
                        self.joints.append(Joint("X", X, [s1, s2], self.support(X, w1, w2)))


def _outside_ink(a: "Analysis", pt: Pt, tol: float) -> bool:
    """Точка вне материала и дальше tol от контура."""
    if winding_number(pt, a.polys) != 0:
        return False
    for e in a.edges:
        bb = e.bbox
        if bb[0] - tol <= pt[0] <= bb[2] + tol and bb[1] - tol <= pt[1] <= bb[3] + tol \
                and dist_to_polyline(pt, e.poly) <= tol:
            return False
    return True


def _clamp_to_ink(a: "Analysis", side: List[Pt], end_i: int, prev_i: int) -> None:
    """Угол ленты, выступивший за контур, возвращается по своей стороне к границе материала."""
    c, p0 = side[end_i], side[prev_i]
    if not _outside_ink(a, c, 1.0) or winding_number(p0, a.polys) == 0:
        return
    lo, hi = 0.0, 1.0
    for _ in range(14):
        mid = (lo + hi) / 2
        if winding_number(lerp(p0, c, mid), a.polys) != 0:
            lo = mid
        else:
            hi = mid
    side[end_i] = lerp(p0, c, lo)


def _build_ribbons(a: "Analysis", strokes: List["Stroke"], corners, factor: float, step: float,
                   abs_width: Optional[float] = None, fit_ink: bool = True,
                   include_dots: bool = True, axis_width_profile: bool = False) -> List[List[Pt]]:
    """«Ленты» штрихов вокруг осей с толщиной factor * измеренная (или постоянной abs_width).
    Объединение лент даёт предсказанный контур. Для замкнутого штриха внешний контур идёт против
    часовой, внутренний по часовой, поэтому дыра остаётся дырой. fit_ink: торцы режутся по
    исходному контуру, торчащие углы подрезаются (для осей постоянной ширины это отключается)."""
    polys: List[List[Pt]] = []
    ends: Dict[Tuple[int, int], Tuple[Pt, Pt]] = {}

    def wf(w: float) -> float:
        return abs_width if abs_width else factor * w

    for s in (a.strokes if include_dots else []):  # точки: тот же контур, уменьшенный вокруг центра
        if s.kind == "dot" and s.patches:
            pts = s.patches[0]
            cx = sum(q[0] for q in pts) / len(pts)
            cy = sum(q[1] for q in pts) / len(pts)
            polys.append(_orient([(cx + (q[0] - cx) * factor, cy + (q[1] - cy) * factor) for q in pts], True))
    for s in strokes:
        pts = _axis_samples(s, step)
        closed = s.closed and len(pts) > 3
        if closed and dist(pts[0], pts[-1]) < 1.0:
            pts = pts[:-1]
        n = len(pts)
        # Новый расчёт включается только для тонкого варианта с пропорциональной толщиной.
        # Исходный контур и замкнутые штрихи сохраняют прежний способ интерполяции.
        widths = (_widths_on_axis(s, pts) if axis_width_profile and not closed
                  else [_width_at(s, q) for q in pts])
        left: List[Pt] = []
        right: List[Pt] = []
        for k, q in enumerate(pts):
            a_ = pts[(k - 1) % n] if closed else pts[max(k - 1, 0)]
            b_ = pts[(k + 1) % n] if closed else pts[min(k + 1, n - 1)]
            t = vunit(vsub(b_, a_)) or (1.0, 0.0)
            hw = 0.5 * wf(widths[k])
            left.append((q[0] - t[1] * hw, q[1] + t[0] * hw))
            right.append((q[0] + t[1] * hw, q[1] - t[0] * hw))
        if closed:
            outer, inner = (left, right) if abs(sum(vcross(left[i], left[(i + 1) % n]) for i in range(n))) >= \
                abs(sum(vcross(right[i], right[(i + 1) % n]) for i in range(n))) else (right, left)
            polys.append(_orient(outer, True))
            polys.append(_orient(inner, False))
        else:
            for idx, (L_i, R_i, k0, k1) in ((0, (0, 0, 0, 1)), (1, (-1, -1, -1, -2))):
                cap = s.caps.get(idx) if fit_ink else None
                if cap is None:
                    continue
                H, dc = cap
                t_out = vunit(vsub(pts[k0], pts[k1]))  # касательная наружу у этого конца
                if t_out is None:
                    continue
                for side in (left, right):
                    den = vcross(t_out, dc)
                    if abs(den) < 0.25:
                        continue  # торец почти параллелен оси: оставляем перпендикулярный срез
                    lam = vcross(vsub(H, side[L_i]), dc) / den
                    lim = 1.5 * wf(widths[k0]) + 1.0
                    if abs(lam) <= lim:
                        side[L_i] = (side[L_i][0] + t_out[0] * lam, side[L_i][1] + t_out[1] * lam)
            if fit_ink and len(left) >= 2:
                for side in (left, right):
                    _clamp_to_ink(a, side, 0, 1)
                    _clamp_to_ink(a, side, -1, -2)
            polys.append(_orient(left + right[::-1], True))
            ends[(id(s), 0)] = (left[0], right[0])
            ends[(id(s), 1)] = (left[-1], right[-1])
    # угловые стыки: косой срез недостающего угла (митра)
    for X, e1, e2 in corners:
        if (id(e1.s), e1.idx) not in ends or (id(e2.s), e2.idx) not in ends:
            continue
        d1 = (-e1.t[0], -e1.t[1])
        d2 = (-e2.t[0], -e2.t[1])
        den = vcross(d1, d2)
        if abs(den) < 1e-6:
            continue
        best = None
        for c1 in ends[(id(e1.s), e1.idx)]:
            for c2 in ends[(id(e2.s), e2.idx)]:
                g = vsub(c2, c1)
                s_, u_ = vcross(g, d2) / den, vcross(g, d1) / den
                if s_ <= 1e-6 and u_ <= 1e-6 and (best is None or -(s_ + u_) < best[0]):
                    best = (-(s_ + u_), c1, c2, s_, u_)
        if best:
            _, c1, c2, s_, u_ = best
            lim = 2.0 * wf(max(e1.w, e2.w))
            M = (c1[0] + d1[0] * s_, c1[1] + d1[1] * s_)
            if abs(s_) <= lim and abs(u_) <= lim and winding_number(M, a.polys) != 0:
                polys.append(_orient([c1, M, c2, X], True))  # косой срез внешнего угла (при исходной толщине: если он внутри контура)
            else:
                polys.append(_orient([c1, c2, X], True))
    return polys


def _score(a: "Analysis", polys: List[List[Pt]], mean_w: float) -> Dict[str, float]:
    """Насколько предсказанный контур (ленты при исходной толщине) совпадает с существующим."""
    tol = max(3.0, 0.12 * mean_w)
    closed = [p + [p[0]] for p in polys if len(p) >= 3]
    boxes = [(min(q[0] for q in p) - tol, min(q[1] for q in p) - tol,
              max(q[0] for q in p) + tol, max(q[1] for q in p) + tol) for p in closed]

    def near_ribbon(pt: Pt) -> bool:
        for p, bb in zip(closed, boxes):
            if bb[0] <= pt[0] <= bb[2] and bb[1] <= pt[1] <= bb[3] and dist_to_polyline(pt, p) <= tol:
                return True
        return False

    spacing = max(4.0, mean_w / 8.0)
    tot = ok = 0
    for e in a.edges:
        n = max(1, int(e.length / spacing))
        for i in range(n):
            tot += 1
            if near_ribbon(e.point((i + 0.5) / n)):
                ok += 1
    sp2 = max(8.0, mean_w / 4.0)
    tot2 = over = 0
    for p in closed:
        for q in _resample(p[:-1], sp2):
            tot2 += 1
            if winding_number(q, a.polys) == 0 and min(dist_to_polyline(q, e.poly) for e in a.edges) > tol:
                over += 1
    return {"cover": ok / tot if tot else 1.0, "over": over / tot2 if tot2 else 0.0}


def connect_axes(a: "Analysis", upm: int, prm: Params) -> None:
    """Соединяет оси штрихов в общую ось и строит предсказанный контур."""
    a.joints, a.end_marks, a.pred_orig, a.pred_thin, a.scores = [], [], [], [], {}
    a.cn_strokes, a.cn_corners, a.mean_w = [], [], 0.0
    cn = _Connector(a, upm, prm)
    dots = [s for s in a.strokes if s.kind == "dot"]
    if not cn.strokes and not dots:
        return
    if cn.strokes and prm.join_axes:
        cn.run()
    allw = [s.w_mean for s in cn.strokes + dots]
    mean_w = sum(allw) / len(allw)
    a.cn_strokes, a.cn_corners, a.mean_w = cn.strokes, cn.corners, mean_w
    step = max(3.0, mean_w / 6.0)  # шаг по оси от толщины штриха, а не от размера em
    a.pred_orig = _build_ribbons(a, cn.strokes, cn.corners, 1.0, step)
    a.pred_thin = _build_ribbons(a, cn.strokes, cn.corners, prm.thin_ratio, step,
                               axis_width_profile=True)
    a.scores = _score(a, a.pred_orig, mean_w)


# ============================================================================
#  Часть 3г. Сохранение в OTF: оси и тонкое начертание
# ============================================================================
#
#  Оси можно сохранить двумя способами: как центральные линии (команды move/line/curve без
#  расширения) или как узкие залитые ленты. CFF/Type 2 не имеет семантики открытого контура:
#  при заливке под-контур автоматически замыкается. Центральный режим предназначен для импорта
#  путей в редактор шрифтов, а не для корректного отображения в наборе.
#  Тонкое начертание строится из лент штрихов. Сохранение поддерживается для OTF с контурами
#  CFF; advance-ширины и остальные таблицы шрифта не меняются.



# --- Original export result settings and pure vector reconstruction ---

@dataclass
class ExportOptions:
    mode: str = "thin"  # 'thin' | 'axes'
    thin_mode: str = "ratio"  # 'ratio': доля от исходной толщины | 'absolute': одинаковая толщина штрихов
    thin_ratio: float = 0.4
    thin_abs: float = 40.0  # ед. шрифта (для thin_mode == 'absolute')
    axis_width: float = 10.0  # ширина линии оси в ед. шрифта (для mode == 'axes' и axis_style == 'ribbon')
    axis_style: str = "ribbon"  # 'ribbon': прежние узкие ленты | 'centerline': исходные центральные пути
    fit_tol: float = 0.8  # допуск подгонки кривых, ед.
    corner_deg: float = 35.0  # излом ломаной не меньше этого угла считается углом
    use_pathops: bool = True  # объединять наложения (если установлен skia-pathops)
    name_suffix: str = ""  # добавляется к названию шрифта
    keep_unprocessed: bool = True  # глифы без найденных штрихов остаются как в исходном шрифте

    def __init__(self, mode="thin", thin_mode="ratio", thin_ratio=0.4,
                 thin_abs=40.0, axis_width=10.0, axis_style="ribbon",
                 fit_tol=0.8, corner_deg=35.0, use_pathops=True,
                 name_suffix="", keep_unprocessed=True):
        # Explicit constructor avoids relying on dataclass code generation in
        # FontLab's embedded PythonQt environment.
        self.mode = mode
        self.thin_mode = thin_mode
        self.thin_ratio = thin_ratio
        self.thin_abs = thin_abs
        self.axis_width = axis_width
        self.axis_style = axis_style
        self.fit_tol = fit_tol
        self.corner_deg = corner_deg
        self.use_pathops = use_pathops
        self.name_suffix = name_suffix
        self.keep_unprocessed = keep_unprocessed


@dataclass
class ExportReport:
    total: int = 0
    done: int = 0
    skipped: List[str] = field(default_factory=list)  # нет штрихов: оставлены как есть
    failed: List[str] = field(default_factory=list)  # ошибка обработки: оставлены как есть
    warnings: List[str] = field(default_factory=list)
    cancelled: bool = False


def _chord_params(pts: List[Pt]) -> List[float]:
    u = [0.0]
    for i in range(1, len(pts)):
        u.append(u[-1] + dist(pts[i - 1], pts[i]))
    tot = u[-1] or 1.0
    return [x / tot for x in u]


def _gen_bezier(pts: List[Pt], u: List[float], t1: Pt, t2: Pt) -> Cubic:
    p0, p3 = pts[0], pts[-1]
    c00 = c01 = c11 = x0 = x1 = 0.0
    for ui, p in zip(u, pts):
        b0, b1, b2, b3 = (1 - ui) ** 3, 3 * ui * (1 - ui) ** 2, 3 * ui * ui * (1 - ui), ui ** 3
        a1 = (t1[0] * b1, t1[1] * b1)
        a2 = (t2[0] * b2, t2[1] * b2)
        c00 += vdot(a1, a1)
        c01 += vdot(a1, a2)
        c11 += vdot(a2, a2)
        tmp = (p[0] - (p0[0] * (b0 + b1) + p3[0] * (b2 + b3)), p[1] - (p0[1] * (b0 + b1) + p3[1] * (b2 + b3)))
        x0 += vdot(a1, tmp)
        x1 += vdot(a2, tmp)
    det = c00 * c11 - c01 * c01
    al = (x0 * c11 - x1 * c01) / det if abs(det) > 1e-12 else 0.0
    ar = (c00 * x1 - c01 * x0) / det if abs(det) > 1e-12 else 0.0
    seg = dist(p0, p3)
    if al < 1e-6 * seg or ar < 1e-6 * seg:  # вырожденное решение: ручки по трети хорды
        al = ar = seg / 3.0
    return (p0, (p0[0] + t1[0] * al, p0[1] + t1[1] * al), (p3[0] + t2[0] * ar, p3[1] + t2[1] * ar), p3)


def _max_err(pts: List[Pt], bez: Cubic, u: List[float]) -> Tuple[float, int]:
    mx, split = 0.0, len(pts) // 2
    for i in range(1, len(pts) - 1):
        d = dist(bez_pt(bez, u[i]), pts[i])
        if d >= mx:
            mx, split = d, i
    return mx, split


def _reparam(pts: List[Pt], bez: Cubic, u: List[float]) -> List[float]:
    res = []
    for p, ui in zip(pts, u):
        q = bez_pt(bez, ui)
        d1 = bez_deriv(bez, ui)
        P0, P1, P2, P3 = bez
        d2 = (6 * ((1 - ui) * (P2[0] - 2 * P1[0] + P0[0]) + ui * (P3[0] - 2 * P2[0] + P1[0])),
              6 * ((1 - ui) * (P2[1] - 2 * P1[1] + P0[1]) + ui * (P3[1] - 2 * P2[1] + P1[1])))
        num = (q[0] - p[0]) * d1[0] + (q[1] - p[1]) * d1[1]
        den = d1[0] ** 2 + d1[1] ** 2 + (q[0] - p[0]) * d2[0] + (q[1] - p[1]) * d2[1]
        res.append(ui if abs(den) < 1e-12 else max(0.0, min(1.0, ui - num / den)))
    return res


def _fit_cubic(pts: List[Pt], t1: Pt, t2: Pt, err: float, out: List[Cubic], depth: int = 0) -> None:
    """Подгонка кубик Безье к точкам (алгоритм Шнайдера). t1, t2: единичные касательные у концов:
    t1 вперёд по кривой, t2 назад, к кривой."""
    n = len(pts)
    if n == 2:
        d = dist(pts[0], pts[1]) / 3.0
        out.append((pts[0], (pts[0][0] + t1[0] * d, pts[0][1] + t1[1] * d),
                    (pts[1][0] + t2[0] * d, pts[1][1] + t2[1] * d), pts[1]))
        return
    u = _chord_params(pts)
    bez = _gen_bezier(pts, u, t1, t2)
    emax, split = _max_err(pts, bez, u)
    if emax < err:
        out.append(bez)
        return
    if emax < err * 8:
        for _ in range(5):
            u = _reparam(pts, bez, u)
            bez = _gen_bezier(pts, u, t1, t2)
            emax, split = _max_err(pts, bez, u)
            if emax < err:
                out.append(bez)
                return
    if depth > 30 or n < 4:
        out.append(bez)
        return
    split = max(1, min(n - 2, split))
    ct = vunit(vsub(pts[split - 1], pts[split + 1])) or t1
    _fit_cubic(pts[:split + 1], t1, ct, err, out, depth + 1)
    _fit_cubic(pts[split:], (-ct[0], -ct[1]), t2, err, out, depth + 1)


def _run_to_segments(run: List[Pt], tol: float, t1: Optional[Pt] = None, t2: Optional[Pt] = None) -> List[Segment]:
    """Участок между двумя углами: прямая, если точки лежат на хорде, иначе кубики."""
    if len(run) == 2:
        return [("L", (run[0], run[1]))]
    chord = vsub(run[-1], run[0])
    L = math.hypot(chord[0], chord[1])
    if L > 1e-9 and all(abs(vcross(chord, vsub(q, run[0]))) / L <= tol for q in run[1:-1]) \
            and vdot(vsub(run[len(run) // 2], run[0]), chord) > 0:
        return [("L", (run[0], run[-1]))]
    t1 = t1 or vunit(vsub(run[1], run[0])) or (1.0, 0.0)
    t2 = t2 or vunit(vsub(run[-2], run[-1])) or (-1.0, 0.0)
    cubs: List[Cubic] = []
    _fit_cubic(run, t1, t2, tol, cubs)
    return [("C", c) for c in cubs]


def fit_polygon(pts: List[Pt], tol: float, corner_deg: float) -> List[Segment]:
    """Замкнутая ломаная в контур из отрезков и кубик: углы остаются углами."""
    p: List[Pt] = [pts[0]]
    for q in pts[1:]:
        if dist(q, p[-1]) > 1e-6:
            p.append(q)
    if len(p) > 1 and dist(p[0], p[-1]) < 1e-6:
        p.pop()
    n = len(p)
    if n < 3:
        return []

    def turn(i: int) -> float:
        a_, b_ = vsub(p[i], p[i - 1]), vsub(p[(i + 1) % n], p[i])
        return abs(angle_deg(a_, b_)) if vunit(a_) and vunit(b_) else 0.0

    corners = [i for i in range(n) if turn(i) >= corner_deg]
    segs: List[Segment] = []
    if not corners:  # гладкое кольцо: начало берём в точке 0, касательная по соседям
        t1 = vunit(vsub(p[1], p[-1])) or (1.0, 0.0)
        return _run_to_segments(p + [p[0]], tol, t1, (-t1[0], -t1[1]))
    k0 = corners[0]
    p = p[k0:] + p[:k0]
    cs = sorted((c - k0) % n for c in corners)
    bounds = cs + [n]
    for a_, b_ in zip(bounds, bounds[1:]):
        run = p[a_:b_ + 1] if b_ < n else p[a_:] + [p[0]]
        if len(run) >= 2:
            segs.extend(_run_to_segments(run, tol))
    return segs


def _sample_curve(op: str, args: tuple, start: Pt) -> List[Pt]:
    if op == "curveTo":
        c = (start, args[0], args[1], args[2])
        return flatten(c, 8)[1:]
    if op == "qCurveTo":  # кривые TrueType: цепочка внеконтурных точек, конец последний
        pts = [start] + list(args)
        out: List[Pt] = []
        cur = start
        offs = list(args[:-1])
        end = args[-1]
        for i, off in enumerate(offs):
            nxt = end if i == len(offs) - 1 else lerp(off, offs[i + 1], 0.5)
            for k in range(1, 7):
                t = k / 6
                out.append(((1 - t) ** 2 * cur[0] + 2 * (1 - t) * t * off[0] + t * t * nxt[0],
                            (1 - t) ** 2 * cur[1] + 2 * (1 - t) * t * off[1] + t * t * nxt[1]))
            cur = nxt
        return out
    return [args[-1]]


def union_polygons(polys: List[List[Pt]]) -> List[List[Pt]]:
    """Объединение лент по правилу ненулевой намотки (skia-pathops). Внешние контуры идут против
    часовой стрелки, дыры по часовой."""
    path = pathops.Path()
    pen = path.getPen()
    for poly in polys:
        pen.moveTo(poly[0])
        for q in poly[1:]:
            pen.lineTo(q)
        pen.closePath()
    path.simplify(fix_winding=True, keep_starting_points=False)
    rec = RecordingPen()
    path.draw(rec)
    out: List[List[Pt]] = []
    cur: List[Pt] = []
    for op, args in rec.value:
        if op == "moveTo":
            cur = [args[0]]
        elif op == "lineTo":
            cur.append(args[0])
        elif op in ("curveTo", "qCurveTo") and cur:
            cur.extend(_sample_curve(op, args, cur[-1]))
        elif op in ("closePath", "endPath"):
            if len(cur) > 2:
                out.append(cur)
            cur = []
    return out


def circle_segments(cx: float, cy: float, r: float) -> List[Segment]:
    k = 0.5522847498 * r
    return [
        ("C", ((cx + r, cy), (cx + r, cy + k), (cx + k, cy + r), (cx, cy + r))),
        ("C", ((cx, cy + r), (cx - k, cy + r), (cx - r, cy + k), (cx - r, cy))),
        ("C", ((cx - r, cy), (cx - r, cy - k), (cx - k, cy - r), (cx, cy - r))),
        ("C", ((cx, cy - r), (cx + k, cy - r), (cx + r, cy - k), (cx + r, cy))),
    ]


def glyph_centerline_paths(a: "Analysis") -> List[List[Segment]]:
    """Возвращает найденные оси как отдельные открытые пути из L/C-сегментов.

    Геометрия берётся непосредственно из a.cn_strokes[*].axis: без расширения,
    смещения, построения лент, объединения pathops и повторной подгонки полигонов.
    Разрывы между соседними кубиками не соединяются искусственно.
    """
    paths: List[List[Segment]] = []
    for stroke in a.cn_strokes:
        chain: List[Segment] = []
        last: Optional[Pt] = None
        for cubic in stroke.axis:
            if last is not None and dist(last, cubic[0]) > 0.01:
                if chain:
                    paths.append(chain)
                chain = []
            # У прямых осей контрольные точки лежат на хорде; записываем их как L,
            # чтобы не раздувать количество команд в CFF.
            if is_flat(cubic, 1e-4):
                seg: Segment = ("L", (cubic[0], cubic[3]))
            else:
                seg = ("C", cubic)
            if not chain:
                chain = [seg]
            else:
                chain.append(seg)
            last = cubic[3]
        if chain:
            paths.append(chain)
    return paths


def _centerline_path_is_straight(path: List[Segment], tol: float = 1e-4) -> bool:
    """Проверяет, что весь путь состоит из прямых на одной общей линии."""
    if not path or any(kind != "L" for kind, _ in path):
        return False
    points = [path[0][1][0]] + [pts[1] for _kind, pts in path]
    if len(points) < 3:
        return True
    chord = vsub(points[-1], points[0])
    length = math.hypot(chord[0], chord[1])
    if length < 1e-9:
        return all(dist(points[0], q) <= tol for q in points[1:])
    return all(abs(vcross(chord, vsub(q, points[0]))) / length <= tol for q in points[1:-1])


def centerlines_to_charstring(paths: List[List[Segment]], width: float, glyph_set, private, global_subrs):
    """Пишет оси в CFF CharString без построения лент.

    В Type 2 нет семантики открытого контура: каждый subpath автоматически замыкается.
    Прямые оси оставляются одиночными путями: их автоматическое замыкание совпадает с той же
    линией. Для кривых и ломаных путь возвращается по себе в обратном направлении, чтобы
    закрывающей хорды и залитой области не появлялось. Поэтому у криволинейных осей в редакторе
    будут совпадающие проходы вперёд и назад — ограничение CFF/OTF без открытых контуров.
    """
    pen = T2CharStringPen(width, glyph_set, roundTolerance=0.0)
    for path in paths:
        if not path:
            continue
        first = path[0][1][0]
        pen.moveTo(first)
        for kind, pts in path:
            if kind == "L":
                pen.lineTo(pts[1])
            else:
                pen.curveTo(pts[1], pts[2], pts[3])
        if not _centerline_path_is_straight(path):
            # Возврат точно по той же геометрии: не появляется закрывающая хорда.
            for kind, pts in reversed(path):
                if kind == "L":
                    pen.lineTo(pts[0])
                else:
                    pen.curveTo(pts[2], pts[1], pts[0])
    return pen.getCharString(private, global_subrs)


def glyph_contours(a: "Analysis", opts: ExportOptions, warn: Optional[List[str]] = None) -> List[List[Segment]]:
    """Контуры (отрезки и кубики) для сохранения: оси или тонкое начертание этого глифа."""
    dots = [s for s in a.strokes if s.kind == "dot"]
    if not a.cn_strokes and not dots:
        return []
    mean_w = a.mean_w or 100.0
    contours: List[List[Segment]] = []
    if opts.mode == "axes":
        polys = _build_ribbons(a, a.cn_strokes, [], 1.0, max(2.0, opts.axis_width), opts.axis_width,
                               fit_ink=False, include_dots=False)
        for d in dots:  # точка: маленький круг в её центре
            pts = d.patches[0]
            contours.append(circle_segments(sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts),
                                            opts.axis_width))
    else:
        absw = opts.thin_abs if opts.thin_mode == "absolute" else None
        factor = opts.thin_ratio if absw is None else 1.0
        polys = _build_ribbons(a, a.cn_strokes, a.cn_corners, factor, max(2.0, mean_w / 14.0), absw,
                               fit_ink=True, include_dots=False, axis_width_profile=(absw is None))
        for d in dots:  # точка: её контур, уменьшенный вокруг центра
            if d.contour < 0:
                continue
            pts = d.patches[0]
            cx, cy = sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts)
            k = factor if absw is None else max(0.05, min(1.0, 1.1 * absw / max(d.w_mean, 1.0)))
            sc = lambda q: (cx + (q[0] - cx) * k, cy + (q[1] - cy) * k)
            contours.append([("L", (sc(e.pts[0]), sc(e.pts[3]))) if e.kind == "line"
                             else ("C", tuple(sc(q) for q in e.pts)) for e in a.contours[d.contour]])
    polys = [pl for pl in polys if len(pl) >= 3]
    if opts.use_pathops and HAVE_PATHOPS and polys:
        try:
            polys = union_polygons(polys)
        except Exception as ex:  # без объединения: наложения остаются отдельными контурами
            if warn is not None:
                warn.append(f"объединение наложений не удалось: {ex}")
    for pl in polys:
        segs = fit_polygon(pl, opts.fit_tol, opts.corner_deg)
        if segs:
            contours.append(segs)
    return contours




# --- Launch inside FontLab's existing PythonQt application ---

run_strokelab()
