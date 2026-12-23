# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 3D TEC <contacto@3dtec.pe>

"""
Server-side native C++ FreeCAD/OpenCASCADE to glTF 2.0 Binary (.glb) builder.

Pre-tessellates .FCStd and .STEP/.STP assemblies once on the server so web
clients load complex CAD models (including mixed STEP + STL-converted-to-BRep
solids) in seconds without running OpenCASCADE WASM in the browser.

Preserves:
- Full CAD object tree hierarchy (Assemblies, Parts, LinkGroups, Compounds, Bodies)
- App::Link geometry instancing (shared glTF meshes across multiple nodes)
- Per-object and per-face colors + transparency (FreeCAD V3 ShapeAppearance,
  DiffuseColor, ShapeColor, ShapeMaterial, DisplayModeBody Tip inheritance)
- Initial object visibility from GuiDocument.xml
- External XLink / KiCad SourceFile references and scalar CAD properties in node.extras
"""

import array
import json
import logging
import math
import os
import struct
import xml.etree.ElementTree as ET

import FreeCAD
import Part
try:
    import MeshPart
except ImportError:
    MeshPart = None

logger = logging.getLogger(__name__)

DEFAULT_RGB = (0.8, 0.8, 0.8)

EXCLUDE_TYPES = {
    "App::Plane",
    "App::Origin",
    "App::Line",
    "App::Point",
    "Part::Datum",
    "Part::DatumPlane",
    "Part::DatumLine",
    "Part::DatumPoint",
    "Sketcher::SketchObject",
    "App::VarSet",
    "Spreadsheet::Sheet",
    "TechDraw::DrawPage",
    "TechDraw::DrawViewPart",
}

CONTAINER_TYPES = {
    "Assembly::AssemblyObject",
    "Assembly::JointGroup",
    "Part::Compound",
    "Part::Compound2",
    "Part::CompoundFilter",
    "App::LinkGroup",
    "App::Part",
    "App::DocumentObjectGroup",
    "App::GeometryPython",
}

LINK_TYPES = {
    "App::Link",
    "Assembly::AssemblyLink",
    "App::LinkElement",
    "App::LinkPython",
}


def _srgb_to_linear(c: float) -> float:
    c = max(0.0, min(1.0, float(c)))
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _int_to_rgba(color_int: int):
    r = ((color_int >> 24) & 0xFF) / 255.0
    g = ((color_int >> 16) & 0xFF) / 255.0
    b = ((color_int >> 8) & 0xFF) / 255.0
    a = (color_int & 0xFF) / 255.0
    return (r, g, b, a)


def _rgb_to_hex(rgb):
    r = max(0, min(255, int(round(rgb[0] * 255))))
    g = max(0, min(255, int(round(rgb[1] * 255))))
    b = max(0, min(255, int(round(rgb[2] * 255))))
    return f"#{r:02x}{g:02x}{b:02x}"


def _read_shape_appearance_file(path: str):
    """Parse FreeCAD V3 ShapeAppearance binary MaterialList file."""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            buf = f.read()
        if len(buf) < 4:
            return []
        count = struct.unpack_from("<I", buf, 0)[0]
        entries = []
        if count > 0 and len(buf) >= 4 + count * 24:
            for i in range(count):
                off = 4 + i * 24
                # Packed little-endian uint32 [A, B, G, R]
                diff_b = buf[off + 5] / 255.0
                diff_g = buf[off + 6] / 255.0
                diff_r = buf[off + 7] / 255.0
                shininess, transparency = struct.unpack_from("<ff", buf, off + 16)
                if not math.isfinite(transparency):
                    transparency = 0.0
                transparency = max(0.0, min(1.0, transparency))
                entries.append(((diff_r, diff_g, diff_b), transparency))
        return entries
    except Exception as ex:
        logger.debug(f"Failed to parse ShapeAppearance {path}: {ex}")
        return []


def _read_color_list_file(path: str):
    """Parse FreeCAD DiffuseColor binary ColorList file."""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            buf = f.read()
        if len(buf) < 4:
            return []
        count = struct.unpack_from("<I", buf, 0)[0]
        entries = []
        for i in range(count):
            off = 4 + i * 4
            if off + 4 > len(buf):
                break
            packed = struct.unpack_from("<I", buf, off)[0]
            r, g, b, _ = _int_to_rgba(packed)
            entries.append(((r, g, b), 0.0))
        return entries
    except Exception as ex:
        logger.debug(f"Failed to parse DiffuseColor {path}: {ex}")
        return []


def _parse_gui_document(temp_dir: str):
    """Extract visibility, colors, per-face appearances, DisplayModeBody, and OverrideMaterial."""
    gui_info = {}
    if not temp_dir:
        return gui_info
    gui_path = os.path.join(temp_dir, "GuiDocument.xml")
    if not os.path.exists(gui_path):
        return gui_info

    try:
        tree = ET.parse(gui_path)
        root = tree.getroot()
    except Exception as ex:
        logger.warning(f"Could not parse GuiDocument.xml: {ex}")
        return gui_info

    for vp in root.iter("ViewProvider"):
        name = vp.get("name")
        if not name:
            continue
        info = {
            "visible": True,
            "color": None,
            "transparency": 0.0,
            "face_colors": [],
            "override_material": False,
            "display_mode_body": 0,  # 0 = Through (Tip appearance), 1 = Tip (Body appearance)
        }
        shape_app_color = None
        shape_color = None
        shape_mat_color = None

        for prop in vp.findall(".//Property"):
            pname = prop.get("name")
            if pname == "Visibility":
                b = prop.find("Bool")
                if b is not None:
                    info["visible"] = (b.get("value") == "true")
            elif pname == "OverrideMaterial":
                b = prop.find("Bool")
                if b is not None:
                    info["override_material"] = (b.get("value") == "true")
            elif pname == "DisplayModeBody":
                el = prop.find("Integer")
                if el is not None and el.get("value") is not None:
                    try:
                        info["display_mode_body"] = int(el.get("value"))
                    except ValueError:
                        pass
            elif pname == "Transparency":
                for tag in ("Integer", "Float", "PropertyPercent"):
                    el = prop.find(tag)
                    if el is not None and el.get("value") is not None:
                        try:
                            val = float(el.get("value"))
                            if val > 0:
                                info["transparency"] = max(0.0, min(1.0, val / 100.0))
                        except ValueError:
                            pass
                        break
            elif pname == "ShapeColor":
                el = prop.find("PropertyColor")
                if el is not None and el.get("value") is not None:
                    try:
                        r, g, b, _ = _int_to_rgba(int(el.get("value")))
                        shape_color = (r, g, b)
                    except ValueError:
                        pass
            elif pname == "ShapeMaterial":
                el = prop.find("PropertyMaterial")
                if el is not None:
                    if el.get("diffuseColor"):
                        try:
                            r, g, b, _ = _int_to_rgba(int(el.get("diffuseColor")))
                            shape_mat_color = (r, g, b)
                        except ValueError:
                            pass
                    if el.get("transparency") and info["transparency"] == 0.0:
                        try:
                            t = float(el.get("transparency"))
                            if t > 0:
                                info["transparency"] = max(0.0, min(1.0, t))
                        except ValueError:
                            pass
            elif pname == "ShapeAppearance":
                el = prop.find("MaterialList")
                if el is not None and el.get("file"):
                    entries = _read_shape_appearance_file(os.path.join(temp_dir, el.get("file")))
                    if entries:
                        info["face_colors"] = entries
                        shape_app_color = entries[0][0]
                        if entries[0][1] > 0 and info["transparency"] == 0.0:
                            info["transparency"] = entries[0][1]
            elif pname == "DiffuseColor" and not info["face_colors"]:
                el = prop.find("ColorList")
                if el is not None and el.get("file"):
                    entries = _read_color_list_file(os.path.join(temp_dir, el.get("file")))
                    if entries:
                        info["face_colors"] = entries
                        if shape_color is None:
                            shape_color = entries[0][0]

        info["color"] = shape_app_color or shape_color or shape_mat_color
        info["_has_shape_app_or_color"] = bool(shape_app_color or shape_color)
        info["_shape_mat_color"] = shape_mat_color
        gui_info[name] = info

    return gui_info


def _parse_doc_links_and_source(temp_dir: str):
    """Extract external XLink files and KiCad SourceFile properties from Document.xml."""
    linked_files = {}
    if not temp_dir:
        return linked_files
    doc_path = os.path.join(temp_dir, "Document.xml")
    if not os.path.exists(doc_path):
        return linked_files
    try:
        tree = ET.parse(doc_path)
        root = tree.getroot()
        for obj_el in root.findall(".//ObjectData/Object"):
            name = obj_el.get("name")
            if not name:
                continue
            for prop in obj_el.findall("./Properties/Property"):
                pname = prop.get("name")
                if pname == "LinkedObject":
                    xl = prop.find("XLink")
                    if xl is not None and xl.get("file"):
                        linked_files[name] = xl.get("file")
                elif pname == "SourceFile":
                    st = prop.find("String")
                    if st is not None and st.get("value"):
                        linked_files[name] = st.get("value")
    except Exception as ex:
        logger.debug(f"Failed to parse Document.xml links: {ex}")
    return linked_files


def _extract_scalar_properties(obj):
    """Extract concise scalar FreeCAD properties for the CAD Properties viewer panel."""
    skip = {
        "ExpressionEngine", "Label", "Label2", "Proxy", "Visibility",
        "Shape", "Group", "Links", "ElementList", "LinkedObject",
        "Placement", "LinkPlacement", "CustomPropertyGroups", "Tip",
        "BaseFeature", "Origin", "_Body",
    }
    props = []
    try:
        for pname in getattr(obj, "PropertiesList", []) or []:
            if pname in skip or pname.startswith("_"):
                continue
            try:
                ptype = obj.getTypeIdOfProperty(pname)
            except Exception:
                continue
            if ptype not in (
                "App::PropertyLength",
                "App::PropertyDistance",
                "App::PropertyAngle",
                "App::PropertyFloat",
                "App::PropertyInteger",
                "App::PropertyBool",
                "App::PropertyString",
                "App::PropertyEnumeration",
                "App::PropertyPercent",
            ):
                continue
            try:
                val = obj.getPropertyByName(pname)
                if val is None or val == "":
                    continue
                if isinstance(val, FreeCAD.Units.Quantity):
                    val_str = str(val)
                elif isinstance(val, float):
                    val_str = f"{val:.4g}"
                else:
                    val_str = str(val)
                if len(val_str) > 120:
                    val_str = val_str[:117] + "..."
                props.append({"name": pname, "value": val_str})
                if len(props) >= 24:
                    break
            except Exception:
                continue
    except Exception:
        pass
    return props


def _placement_to_gltf_matrix(placement, scale=None):
    """Convert FreeCAD Placement (+ optional scale) to column-major 16-float glTF matrix, or None if identity."""
    if placement is None and scale is None:
        return None
    try:
        m = placement.toMatrix() if placement is not None else FreeCAD.Matrix()
        if scale is not None:
            sx, sy, sz = scale
            if abs(sx - 1.0) > 1e-6 or abs(sy - 1.0) > 1e-6 or abs(sz - 1.0) > 1e-6:
                sm = FreeCAD.Matrix()
                sm.scale(sx, sy, sz)
                m = m.multiply(sm)
        # FreeCAD Matrix is row-major (A11..A44); glTF node.matrix is column-major
        col_major = [
            float(m.A11), float(m.A21), float(m.A31), float(m.A41),
            float(m.A12), float(m.A22), float(m.A32), float(m.A42),
            float(m.A13), float(m.A23), float(m.A33), float(m.A43),
            float(m.A14), float(m.A24), float(m.A34), float(m.A44),
        ]
        identity = [
            1.0, 0.0, 0.0, 0.0,
            0.0, 1.0, 0.0, 0.0,
            0.0, 0.0, 1.0, 0.0,
            0.0, 0.0, 0.0, 1.0,
        ]
        if all(abs(a - b) < 1e-7 for a, b in zip(col_major, identity)):
            return None
        return col_major
    except Exception:
        return None


def _get_link_scale(obj):
    try:
        sv = getattr(obj, "ScaleVector", None)
        if sv is not None:
            sx, sy, sz = float(sv.x), float(sv.y), float(sv.z)
            if abs(sx - 1.0) > 1e-6 or abs(sy - 1.0) > 1e-6 or abs(sz - 1.0) > 1e-6:
                return (sx, sy, sz)
        s = getattr(obj, "Scale", None)
        if s is not None:
            sf = float(s)
            if abs(sf - 1.0) > 1e-6:
                return (sf, sf, sf)
    except Exception:
        pass
    return None


def _shape_in_local_frame(obj, shape):
    """Return a shallow copy of shape with its top-level Placement stripped (O(1) TopLoc reset)."""
    pl = getattr(obj, "Placement", None)
    if pl is None:
        return shape, None
    mat = _placement_to_gltf_matrix(pl)
    if mat is None:
        return shape, None
    try:
        local_shape = shape.copy(False)
        local_shape.Placement = FreeCAD.Placement()
        return local_shape, mat
    except Exception:
        return shape, None


def _is_container(obj) -> bool:
    tid = getattr(obj, "TypeId", "")
    if tid == "PartDesign::Body":
        return False
    if tid in CONTAINER_TYPES:
        return True
    try:
        derived = set(obj.getAllDerivedFrom())
        if not derived.isdisjoint(CONTAINER_TYPES):
            return True
    except Exception:
        pass
    return False


def _is_link(obj) -> bool:
    if _is_container(obj):
        return False
    tid = getattr(obj, "TypeId", "")
    return tid in LINK_TYPES


def _is_bim_or_group_container(obj) -> bool:
    tid = getattr(obj, "TypeId", "")
    return (
        tid == "App::GeometryPython"
        or tid == "App::DocumentObjectGroup"
        or tid.startswith("Arch::")
        or tid.startswith("BIM::")
    )


def _get_container_children(obj):
    children = []
    seen = set()
    for attr in ("Group", "Links", "ElementList"):
        items = getattr(obj, attr, None)
        if items:
            for ch in items:
                if ch is not None and hasattr(ch, "Name") and ch.Name not in seen:
                    seen.add(ch.Name)
                    children.append(ch)
    return children


class GlbWriter:
    """Minimal, spec-compliant glTF 2.0 binary (.glb) writer with zero external deps."""

    def __init__(self):
        self.bin_chunks = []
        self.bin_length = 0
        self.buffer_views = []
        self.accessors = []
        self.materials = []
        self.material_cache = {}
        self.meshes = []
        self.nodes = []
        self.root_nodes = []

    def _append_bytes(self, raw_bytes: bytes, target: int) -> int:
        # 4-byte align start offset
        pad = (4 - (self.bin_length % 4)) % 4
        if pad:
            self.bin_chunks.append(b"\x00" * pad)
            self.bin_length += pad
        byte_offset = self.bin_length
        byte_length = len(raw_bytes)
        self.bin_chunks.append(raw_bytes)
        self.bin_length += byte_length

        bv_idx = len(self.buffer_views)
        bv = {
            "buffer": 0,
            "byteOffset": byte_offset,
            "byteLength": byte_length,
        }
        if target:
            bv["target"] = target
        self.buffer_views.append(bv)
        return bv_idx

    def get_or_create_material(self, rgb, transparency: float = 0.0) -> int:
        r, g, b = rgb
        t = max(0.0, min(0.95, float(transparency or 0.0)))
        key = (
            int(round(r * 255)),
            int(round(g * 255)),
            int(round(b * 255)),
            int(round(t * 100)),
        )
        if key in self.material_cache:
            return self.material_cache[key]

        alpha = 1.0 - t
        mat = {
            "pbrMetallicRoughness": {
                "baseColorFactor": [
                    _srgb_to_linear(r),
                    _srgb_to_linear(g),
                    _srgb_to_linear(b),
                    alpha,
                ],
                "metallicFactor": 0.12,
                "roughnessFactor": 0.55,
            },
            "doubleSided": t > 0.005,
        }
        if t > 0.005:
            mat["alphaMode"] = "BLEND"

        idx = len(self.materials)
        self.materials.append(mat)
        self.material_cache[key] = idx
        return idx

    def _add_primitive(self, positions_flat, indices_flat, material_idx: int):
        num_verts = len(positions_flat) // 3
        num_indices = len(indices_flat)
        if num_verts == 0 or num_indices == 0:
            return None

        # Compute exact bounding box min/max required by glTF 2.0 spec
        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        for i in range(0, len(positions_flat), 3):
            x = positions_flat[i]
            y = positions_flat[i + 1]
            z = positions_flat[i + 2]
            if x < min_x: min_x = x
            if x > max_x: max_x = x
            if y < min_y: min_y = y
            if y > max_y: max_y = y
            if z < min_z: min_z = z
            if z > max_z: max_z = z

        pos_arr = array.array("f", positions_flat)
        if pos_arr.itemsize != 4:
            pos_bytes = struct.pack(f"<{len(positions_flat)}f", *positions_flat)
        else:
            pos_bytes = pos_arr.tobytes()

        pos_bv = self._append_bytes(pos_bytes, 34962)  # ARRAY_BUFFER
        pos_acc = len(self.accessors)
        self.accessors.append({
            "bufferView": pos_bv,
            "componentType": 5126,  # FLOAT
            "count": num_verts,
            "type": "VEC3",
            "min": [min_x, min_y, min_z],
            "max": [max_x, max_y, max_z],
        })

        if num_verts < 65536:
            idx_arr = array.array("H", indices_flat)
            idx_bytes = idx_arr.tobytes()
            idx_comp_type = 5123  # UNSIGNED_SHORT
        else:
            idx_arr = array.array("I", indices_flat)
            idx_bytes = idx_arr.tobytes()
            idx_comp_type = 5125  # UNSIGNED_INT

        idx_bv = self._append_bytes(idx_bytes, 34963)  # ELEMENT_ARRAY_BUFFER
        idx_acc = len(self.accessors)
        self.accessors.append({
            "bufferView": idx_bv,
            "componentType": idx_comp_type,
            "count": num_indices,
            "type": "SCALAR",
        })

        return {
            "attributes": {"POSITION": pos_acc},
            "indices": idx_acc,
            "material": material_idx,
            "mode": 4,  # TRIANGLES
        }

    def _add_line_primitive(self, positions_flat, indices_flat):
        """Append a glTF 2.0 LINES (mode=1) primitive for exact CAD B-Rep topological edges."""
        num_verts = len(positions_flat) // 3
        num_indices = len(indices_flat)
        if num_verts == 0 or num_indices < 2:
            return None

        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        for i in range(0, len(positions_flat), 3):
            x = positions_flat[i]
            y = positions_flat[i + 1]
            z = positions_flat[i + 2]
            if x < min_x: min_x = x
            if x > max_x: max_x = x
            if y < min_y: min_y = y
            if y > max_y: max_y = y
            if z < min_z: min_z = z
            if z > max_z: max_z = z

        pos_arr = array.array("f", positions_flat)
        if pos_arr.itemsize != 4:
            pos_bytes = struct.pack(f"<{len(positions_flat)}f", *positions_flat)
        else:
            pos_bytes = pos_arr.tobytes()

        pos_bv = self._append_bytes(pos_bytes, 34962)  # ARRAY_BUFFER
        pos_acc = len(self.accessors)
        self.accessors.append({
            "bufferView": pos_bv,
            "componentType": 5126,  # FLOAT
            "count": num_verts,
            "type": "VEC3",
            "min": [min_x, min_y, min_z],
            "max": [max_x, max_y, max_z],
        })

        if num_verts < 65536:
            idx_arr = array.array("H", indices_flat)
            idx_bytes = idx_arr.tobytes()
            idx_comp_type = 5123  # UNSIGNED_SHORT
        else:
            idx_arr = array.array("I", indices_flat)
            idx_bytes = idx_arr.tobytes()
            idx_comp_type = 5125  # UNSIGNED_INT

        idx_bv = self._append_bytes(idx_bytes, 34963)  # ELEMENT_ARRAY_BUFFER
        idx_acc = len(self.accessors)
        self.accessors.append({
            "bufferView": idx_bv,
            "componentType": idx_comp_type,
            "count": num_indices,
            "type": "SCALAR",
        })

        return {
            "attributes": {"POSITION": pos_acc},
            "indices": idx_acc,
            "mode": 1,  # LINES
        }

    def _build_brep_edges_primitive(self, shape, n_faces: int, diag: float, hd_mode: bool = False):
        """
        Extract real CAD B-Rep topological edges (excluding degenerate & closed-surface seam edges)
        so Flat Lines & Wireframe modes render exact FreeCAD-grade edges (chamfers, fillets, gear teeth)
        with zero client-side EdgesGeometry guesswork.
        """
        # Skip STL-converted-to-BRep shapes (>5000 faces) to avoid triangular spiderweb edges
        if n_faces > 5000:
            return None
        try:
            n_edges = shape.countElement("Edge") if hasattr(shape, "countElement") else len(shape.Edges)
            if n_edges == 0 or n_edges > 12000:
                return None
            edges = shape.Edges
        except Exception:
            return None

        if hd_mode:
            edge_defl = max(0.015, min(0.06, diag * 0.00018))
        elif n_faces > 1000:
            edge_defl = max(0.15, min(0.5, diag * 0.0015))
        else:
            edge_defl = max(0.05, min(0.25, diag * 0.0005))

        pos_flat = []
        idx_flat = []
        v_count = 0

        for edge in edges:
            try:
                if getattr(edge, "Degenerated", False):
                    continue
                # Filter internal seam edges of closed periodic surfaces (cylinders, cones, spheres, toroids)
                adj = shape.ancestorsOfType(edge, Part.Face)
                if len(adj) == 1:
                    try:
                        if edge.isSeam(adj[0]):
                            continue
                    except Exception:
                        pass

                curve_name = type(edge.Curve).__name__
                if curve_name == "Line" and len(edge.Vertexes) >= 2:
                    p0 = edge.Vertexes[0].Point
                    p1 = edge.Vertexes[-1].Point
                    pos_flat.extend((p0.x, p0.y, p0.z, p1.x, p1.y, p1.z))
                    idx_flat.extend((v_count, v_count + 1))
                    v_count += 2
                else:
                    pts = edge.discretize(Deflection=edge_defl)
                    n_pts = len(pts)
                    if n_pts < 2:
                        continue
                    base = v_count
                    for pt in pts:
                        pos_flat.append(pt.x)
                        pos_flat.append(pt.y)
                        pos_flat.append(pt.z)
                    for k in range(n_pts - 1):
                        idx_flat.append(base + k)
                        idx_flat.append(base + k + 1)
                    v_count += n_pts
            except Exception:
                continue

        if not idx_flat:
            return None
        return self._add_line_primitive(pos_flat, idx_flat)

    def add_mesh_from_shape(self, name: str, shape, base_rgb, base_transparency: float = 0.0, face_colors=None, hd_mode: bool = False):
        """Tessellate a FreeCAD Part.Shape in C++ and append as a glTF mesh."""
        if shape is None or shape.isNull():
            return None

        # Use O(1) C++ face counter so we NEVER allocate 30,000+ Python Part.Face wrappers on STL-in-BRep solids!
        try:
            n_faces = shape.countElement("Face") if hasattr(shape, "countElement") else len(shape.Faces)
        except Exception:
            n_faces = 0
        if n_faces == 0:
            return None

        try:
            bb = shape.BoundBox
            diag = bb.DiagonalLength if bb.isValid() else 100.0
            if not math.isfinite(diag) or diag <= 0:
                diag = 100.0
        except Exception:
            diag = 100.0

        primitives = []

        # Per-face colored mesh (only when face_colors matches n_faces and has >1 distinct appearance)
        use_per_face = False
        if face_colors and len(face_colors) == n_faces and n_faces <= 1500:
            distinct = set()
            for rgb, tr in face_colors:
                distinct.add((int(round(rgb[0] * 255)), int(round(rgb[1] * 255)), int(round(rgb[2] * 255)), int(round(tr * 100))))
                if len(distinct) > 1:
                    use_per_face = True
                    break

        if use_per_face:
            faces = shape.Faces
            tol = max(0.015, min(0.08, diag * 0.00015)) if hd_mode else max(0.05, min(0.35, diag * 0.0005))
            buckets = {}  # mat_idx -> [positions_flat, indices_flat, vert_count]
            for f_idx, face in enumerate(faces):
                try:
                    verts, facets = face.tessellate(tol)
                except Exception:
                    continue
                if not verts or not facets:
                    continue
                f_rgb, f_tr = face_colors[f_idx]
                eff_tr = f_tr if f_tr > 0.005 else base_transparency
                mat_idx = self.get_or_create_material(f_rgb, eff_tr)
                bucket = buckets.get(mat_idx)
                if bucket is None:
                    bucket = [[], [], 0]
                    buckets[mat_idx] = bucket
                pos_list, idx_list, v_off = bucket
                for v in verts:
                    pos_list.append(v.x)
                    pos_list.append(v.y)
                    pos_list.append(v.z)
                for tri in facets:
                    idx_list.append(v_off + tri[0])
                    idx_list.append(v_off + tri[1])
                    idx_list.append(v_off + tri[2])
                bucket[2] = v_off + len(verts)

            for mat_idx, (pos_list, idx_list, _) in buckets.items():
                prim = self._add_primitive(pos_list, idx_list, mat_idx)
                if prim is not None:
                    primitives.append(prim)
        else:
            # Fast multithreaded C++ tessellation via MeshPart.meshFromShape (engineering-grade adaptive tiers)
            verts = None
            facets = None
            if MeshPart is not None:
                try:
                    if hd_mode:
                        if 500 < n_faces <= 10000:
                            # Dense perforated filter/screen with 1000+ micro-holes: stay RAM-safe while still sharper
                            lin_defl, ang_defl, rel = 0.15, 0.15, True
                        else:
                            # True HD engineering precision (~157 segments/circle, <= 0.02-0.08mm chord error)
                            lin_defl = max(0.02, min(0.08, diag * 0.00015))
                            ang_defl = 0.04
                            rel = False
                    else:
                        rel = True
                        if n_faces > 10000:
                            # STL-converted-to-BRep solids (>10k faces): 99.9% are already flat planar triangles,
                            # so using fine angular deflection (0.15 rad ~= 42 segs/circle) costs almost zero extra
                            # triangles while keeping any real analytical cylinders/radii completely round!
                            lin_defl, ang_defl = 0.15, 0.15
                        elif n_faces > 500:
                            # Dense perforated/patterned CAD parts (e.g. filters/screens with 1000+ micro-cylinders):
                            # moderate angular deflection prevents millions of micro-hole triangles & RAM spikes.
                            lin_defl, ang_defl = 0.45, 0.32
                        else:
                            # Standard CAD parts (<= 500 faces): ~45 segments/circle for crisp holes, shafts & fillets.
                            lin_defl, ang_defl = 0.12, 0.14
                    mesh_obj = MeshPart.meshFromShape(
                        Shape=shape,
                        LinearDeflection=lin_defl,
                        AngularDeflection=ang_defl,
                        Relative=rel,
                    )
                    verts, facets = mesh_obj.Topology
                except Exception as ex:
                    logger.warning(f"MeshPart.meshFromShape failed for {name}, falling back to shape.tessellate: {ex}")
                    verts = None
                    facets = None

            if not verts or not facets:
                tol = max(0.35, min(2.5, diag * 0.002)) if n_faces > 1500 else max(0.05, min(1.0, diag * 0.0015))
                try:
                    verts, facets = shape.tessellate(tol)
                except Exception as ex:
                    logger.warning(f"shape.tessellate failed for {name}: {ex}")
                    return None

            if not verts or not facets:
                return None

            pos_list = []
            for v in verts:
                pos_list.append(v.x)
                pos_list.append(v.y)
                pos_list.append(v.z)
            idx_list = []
            for tri in facets:
                idx_list.append(tri[0])
                idx_list.append(tri[1])
                idx_list.append(tri[2])

            mat_idx = self.get_or_create_material(base_rgb, base_transparency)
            prim = self._add_primitive(pos_list, idx_list, mat_idx)
            if prim is not None:
                primitives.append(prim)

        if not primitives:
            return None

        # Append native B-Rep topological edges as a glTF LINES primitive (mode=1)
        edge_prim = self._build_brep_edges_primitive(shape, n_faces, diag, hd_mode=hd_mode)
        if edge_prim is not None:
            primitives.append(edge_prim)

        mesh_idx = len(self.meshes)
        self.meshes.append({
            "name": name,
            "primitives": primitives,
        })
        return mesh_idx

    def add_node(self, name: str, mesh_idx=None, matrix=None, extras=None) -> int:
        node = {"name": name}
        if mesh_idx is not None:
            node["mesh"] = mesh_idx
        if matrix is not None:
            node["matrix"] = matrix
        if extras:
            node["extras"] = extras
        idx = len(self.nodes)
        self.nodes.append(node)
        return idx

    def write_glb(self, output_path: str):
        # Pad BIN buffer to 4-byte boundary
        pad = (4 - (self.bin_length % 4)) % 4
        if pad:
            self.bin_chunks.append(b"\x00" * pad)
            self.bin_length += pad
        bin_data = b"".join(self.bin_chunks)

        gltf = {
            "asset": {
                "version": "2.0",
                "generator": "3DTEC Lens FreeCAD GLB Builder",
            },
            "scene": 0,
            "scenes": [{"nodes": self.root_nodes}],
            "nodes": self.nodes,
        }
        if self.meshes:
            gltf["meshes"] = self.meshes
        if self.materials:
            gltf["materials"] = self.materials
        if self.accessors:
            gltf["accessors"] = self.accessors
        if self.buffer_views:
            gltf["bufferViews"] = self.buffer_views
        if self.bin_length > 0:
            gltf["buffers"] = [{"byteLength": self.bin_length}]

        json_bytes = json.dumps(gltf, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        json_pad = (4 - (len(json_bytes) % 4)) % 4
        if json_pad:
            json_bytes += b" " * json_pad

        total_len = 12 + 8 + len(json_bytes)
        if bin_data:
            total_len += 8 + len(bin_data)

        with open(output_path, "wb") as f:
            # GLB Header: magic, version=2, total length
            f.write(struct.pack("<III", 0x46546C67, 2, total_len))
            # JSON chunk
            f.write(struct.pack("<II", len(json_bytes), 0x4E4F534A))
            f.write(json_bytes)
            # BIN chunk
            if bin_data:
                f.write(struct.pack("<II", len(bin_data), 0x004E4942))
                f.write(bin_data)


def build_glb_from_freecad_doc(doc, output_glb_path: str, temp_dir: str = None, extra_gui_info: dict = None) -> dict:
    """
    Build a pre-tessellated .glb from an already-open FreeCAD document.
    Returns stats dict: {meshes, nodes, size_bytes}.
    """
    gui_info = _parse_gui_document(temp_dir) if temp_dir else {}
    if extra_gui_info:
        for k, v in extra_gui_info.items():
            if k not in gui_info:
                gui_info[k] = v
    linked_files = _parse_doc_links_and_source(temp_dir) if temp_dir else {}

    all_objs = list(doc.Objects)
    by_name = {o.Name: o for o in all_objs}

    # Build parent map & detect internal PartDesign features inside PartDesign::Body
    parent_map = {}
    body_internal = set()
    for obj in all_objs:
        tid = getattr(obj, "TypeId", "")
        if tid == "PartDesign::Body":
            for ch in getattr(obj, "Group", []) or []:
                if ch is not None and hasattr(ch, "Name"):
                    body_internal.add(ch.Name)
        elif _is_container(obj):
            for ch in _get_container_children(obj):
                parent_map[ch.Name] = obj.Name

    # Resolve PartDesign::Body Tip appearance when DisplayModeBody == 0 ('Through')
    for obj in all_objs:
        if getattr(obj, "TypeId", "") == "PartDesign::Body":
            info = gui_info.setdefault(obj.Name, {
                "visible": True, "color": None, "transparency": 0.0,
                "face_colors": [], "override_material": False, "display_mode_body": 0,
            })
            tip = getattr(obj, "Tip", None)
            if info.get("display_mode_body", 0) == 0 and tip is not None and tip.Name in gui_info:
                tip_info = gui_info[tip.Name]
                if tip_info.get("face_colors"):
                    info["face_colors"] = tip_info["face_colors"]
                if tip_info.get("color"):
                    info["color"] = tip_info["color"]
                if tip_info.get("transparency", 0.0) > 0:
                    info["transparency"] = tip_info["transparency"]

    # Determine which shapes are referenced by App::Link objects (must be tessellated even if hidden)
    link_targets = set()
    for obj in all_objs:
        if _is_link(obj):
            target = getattr(obj, "LinkedObject", None)
            if isinstance(target, (tuple, list)) and target:
                target = target[0]
            if target is not None and hasattr(target, "Name"):
                link_targets.add(target.Name)

    def get_effective_color_and_trans(obj_name: str):
        cur = obj_name
        depth = 0
        while cur and depth < 12:
            info = gui_info.get(cur)
            if info and info.get("color") is not None:
                return info["color"], info.get("transparency", 0.0)
            cur = parent_map.get(cur)
            depth += 1
        return DEFAULT_RGB, 0.0

    def is_inside_compound(obj_name: str) -> bool:
        cur = parent_map.get(obj_name)
        depth = 0
        while cur and depth < 12:
            pobj = by_name.get(cur)
            if pobj is not None:
                ptid = getattr(pobj, "TypeId", "")
                if ptid.startswith("Part::Compound"):
                    return True
            cur = parent_map.get(cur)
            depth += 1
        return False

    def is_effective_visible(obj_name: str) -> bool:
        cur = obj_name
        depth = 0
        while cur and depth < 12:
            if not is_inside_compound(cur):
                info = gui_info.get(cur)
                if info is not None and not info.get("visible", True):
                    return False
            cur = parent_map.get(cur)
            depth += 1
        return True

    writer = GlbWriter()
    shape_mesh_map = {}      # obj.Name -> glTF mesh index (in local unplaced frame!)
    shape_placements = {}    # obj.Name -> FreeCAD.Placement
    obj_node_map = {}        # obj.Name -> glTF node index

    # Pass 1: Tessellate unique convertible shapes in their local unplaced frame
    # so App::Link instances can share the exact same glTF mesh with exact placements.
    for obj in all_objs:
        name = obj.Name
        tid = getattr(obj, "TypeId", "")

        if tid in EXCLUDE_TYPES or name in body_internal:
            continue
        if tid.startswith("PartDesign::") and tid != "PartDesign::Body":
            continue
        if "Part2D" in tid:
            continue
        if _is_link(obj):
            continue

        is_cont = _is_container(obj)
        children = _get_container_children(obj) if is_cont else []
        if is_cont and len(children) > 0:
            continue

        if not hasattr(obj, "Shape"):
            continue
        shape = getattr(obj, "Shape", None)
        if shape is None or shape.isNull():
            continue

        local_shape, node_matrix = _shape_in_local_frame(obj, shape)
        info = gui_info.get(name, {})
        rgb, trans = get_effective_color_and_trans(name)
        face_colors = info.get("face_colors") or None
        mesh_idx = writer.add_mesh_from_shape(name, local_shape, rgb, trans, face_colors)
        if mesh_idx is not None:
            shape_mesh_map[name] = mesh_idx
            shape_placements[name] = getattr(obj, "Placement", None)
            visible = True if is_inside_compound(name) else info.get("visible", True)
            extras = {
                "realName": name,
                "label": getattr(obj, "Label", name) or name,
                "fcType": tid,
                "nodeKind": "Shape",
                "visible": bool(visible),
                "colorHex": _rgb_to_hex(rgb),
                "transparency": round(float(trans), 3),
                "linkedFile": linked_files.get(name, ""),
                "fcProperties": _extract_scalar_properties(obj),
            }
            node_idx = writer.add_node(extras["label"], mesh_idx=mesh_idx, matrix=node_matrix, extras=extras)
            obj_node_map[name] = node_idx

    # Pass 2: Create container nodes
    for obj in all_objs:
        name = obj.Name
        tid = getattr(obj, "TypeId", "")
        if tid in EXCLUDE_TYPES or name in body_internal or name in obj_node_map:
            continue
        if not _is_container(obj):
            continue
        children = _get_container_children(obj)
        if len(children) == 0:
            continue

        info = gui_info.get(name, {})
        rgb, trans = get_effective_color_and_trans(name)
        visible = True if is_inside_compound(name) else info.get("visible", True)
        matrix = None
        if not _is_bim_or_group_container(obj):
            matrix = _placement_to_gltf_matrix(getattr(obj, "Placement", None))
        extras = {
            "realName": name,
            "label": getattr(obj, "Label", name) or name,
            "fcType": tid,
            "nodeKind": "Assembly" if tid == "Assembly::AssemblyObject" else "Group",
            "visible": bool(visible),
            "colorHex": _rgb_to_hex(rgb),
            "transparency": round(float(trans), 3),
            "linkedFile": linked_files.get(name, ""),
            "fcProperties": _extract_scalar_properties(obj),
        }
        node_idx = writer.add_node(extras["label"], mesh_idx=None, matrix=matrix, extras=extras)
        obj_node_map[name] = node_idx

    # Pass 3: Create App::Link nodes (sharing mesh_idx with target, or cloning container subtree!)
    def resolve_link_target(obj, depth=0):
        if obj is None or depth > 10:
            return None
        target = getattr(obj, "LinkedObject", None)
        if isinstance(target, (tuple, list)) and target:
            target = target[0]
        if target is None:
            return None
        if _is_link(target):
            return resolve_link_target(target, depth + 1)
        return target

    def instantiate_container_children(container_obj, override_hex="", depth=0):
        """Recursively instantiate a linked container's subtree referencing shared glTF meshes."""
        if container_obj is None or depth > 8:
            return []
        child_node_indices = []
        for ch in _get_container_children(container_obj):
            if ch is None or not hasattr(ch, "Name"):
                continue
            ch_name = ch.Name
            ch_tid = getattr(ch, "TypeId", "")
            if ch_tid in EXCLUDE_TYPES:
                continue
            ch_info = gui_info.get(ch_name, {})
            ch_vis = True if is_inside_compound(ch_name) else ch_info.get("visible", True)
            if ch_name in shape_mesh_map:
                c_rgb, c_trans = get_effective_color_and_trans(ch_name)
                c_mat = _placement_to_gltf_matrix(shape_placements.get(ch_name))
                c_extras = {
                    "realName": ch_name,
                    "label": getattr(ch, "Label", ch_name) or ch_name,
                    "fcType": ch_tid,
                    "nodeKind": "Shape",
                    "visible": bool(ch_vis),
                    "colorHex": override_hex or _rgb_to_hex(c_rgb),
                    "overrideColorHex": override_hex,
                    "transparency": round(float(c_trans), 3),
                    "linkedFile": linked_files.get(ch_name, ""),
                    "fcProperties": [],
                }
                c_idx = writer.add_node(c_extras["label"], mesh_idx=shape_mesh_map[ch_name], matrix=c_mat, extras=c_extras)
                child_node_indices.append(c_idx)
            elif _is_container(ch):
                sub_children = instantiate_container_children(ch, override_hex=override_hex, depth=depth + 1)
                if sub_children:
                    c_mat = None if _is_bim_or_group_container(ch) else _placement_to_gltf_matrix(getattr(ch, "Placement", None))
                    c_extras = {
                        "realName": ch_name,
                        "label": getattr(ch, "Label", ch_name) or ch_name,
                        "fcType": ch_tid,
                        "nodeKind": "Group",
                        "visible": bool(ch_vis),
                        "colorHex": override_hex or _rgb_to_hex(DEFAULT_RGB),
                        "transparency": 0.0,
                        "linkedFile": linked_files.get(ch_name, ""),
                        "fcProperties": [],
                    }
                    c_idx = writer.add_node(c_extras["label"], mesh_idx=None, matrix=c_mat, extras=c_extras)
                    writer.nodes[c_idx]["children"] = sub_children
                    child_node_indices.append(c_idx)
        return child_node_indices

    for obj in all_objs:
        name = obj.Name
        if not _is_link(obj) or name in obj_node_map:
            continue
        tid = getattr(obj, "TypeId", "")
        info = gui_info.get(name, {})
        target_obj = resolve_link_target(obj)
        target_name = target_obj.Name if target_obj is not None and hasattr(target_obj, "Name") else None

        override_rgb = info.get("color") if info.get("override_material") else None
        override_hex = _rgb_to_hex(override_rgb) if override_rgb else ""
        if override_rgb:
            rgb, trans = override_rgb, info.get("transparency", 0.0)
        elif target_name:
            rgb, trans = get_effective_color_and_trans(target_name)
        else:
            rgb, trans = get_effective_color_and_trans(name)

        link_placement = getattr(obj, "Placement", None) or getattr(obj, "LinkPlacement", None)
        link_transform = bool(getattr(obj, "LinkTransform", False))
        link_scale = _get_link_scale(obj)

        mesh_idx = shape_mesh_map.get(target_name) if target_name else None
        instanced_children = []
        matrix = None

        if mesh_idx is not None:
            eff_pl = link_placement
            if link_transform and target_name in shape_placements and shape_placements[target_name] is not None:
                eff_pl = (link_placement or FreeCAD.Placement()).multiply(shape_placements[target_name])
            matrix = _placement_to_gltf_matrix(eff_pl, scale=link_scale)
        elif target_obj is not None and _is_container(target_obj):
            instanced_children = instantiate_container_children(target_obj, override_hex=override_hex)
            eff_pl = link_placement
            target_pl = getattr(target_obj, "Placement", None)
            if link_transform and target_pl is not None:
                eff_pl = (link_placement or FreeCAD.Placement()).multiply(target_pl)
            matrix = _placement_to_gltf_matrix(eff_pl, scale=link_scale)
        else:
            # External App::Link or computed shape not present in current document
            ext_shape = getattr(obj, "Shape", None)
            if ext_shape is None or ext_shape.isNull():
                try:
                    ext_shape = Part.getShape(obj)
                except Exception:
                    ext_shape = None
            if ext_shape is not None and not ext_shape.isNull():
                mesh_idx = writer.add_mesh_from_shape(name, ext_shape, rgb, trans, info.get("face_colors") or None)

        visible = True if is_inside_compound(name) else info.get("visible", True)
        extras = {
            "realName": name,
            "label": getattr(obj, "Label", name) or name,
            "fcType": tid,
            "nodeKind": "Link",
            "visible": bool(visible),
            "colorHex": _rgb_to_hex(rgb),
            "overrideColorHex": override_hex,
            "transparency": round(float(trans), 3),
            "linkedFile": linked_files.get(name, ""),
            "fcProperties": _extract_scalar_properties(obj),
        }
        node_idx = writer.add_node(extras["label"], mesh_idx=mesh_idx, matrix=matrix, extras=extras)
        if instanced_children:
            writer.nodes[node_idx]["children"] = instanced_children
            # Mark instanced child nodes as attached so they are not duplicated at root
            # (attached set is built in Pass 4 below — we also mark them right after Pass 4)
        obj_node_map[name] = node_idx

    # Pass 4: Wire parent-child hierarchy cleanly (preventing duplicate attachment)
    attached = set()
    # Any child nodes already wired into nodes (e.g. from instanced container links) are already attached
    for node in writer.nodes:
        for ch_idx in node.get("children", []):
            attached.add(ch_idx)

    for obj in all_objs:
        name = obj.Name
        if name not in obj_node_map or not _is_container(obj):
            continue
        p_idx = obj_node_map[name]
        child_indices = []
        for ch in _get_container_children(obj):
            c_idx = obj_node_map.get(ch.Name)
            if c_idx is not None and c_idx != p_idx and c_idx not in attached:
                child_indices.append(c_idx)
                attached.add(c_idx)
        if child_indices:
            writer.nodes[p_idx]["children"] = child_indices

    # Root nodes are all nodes not attached under a container
    for idx in range(len(writer.nodes)):
        if idx not in attached:
            writer.root_nodes.append(idx)

    # Hide pure definition groups if an Assembly::AssemblyObject is present (matches importerfcstd.js)
    has_assembly = any(getattr(o, "TypeId", "") == "Assembly::AssemblyObject" for o in all_objs)
    if has_assembly:
        for obj in all_objs:
            if _is_container(obj) and getattr(obj, "TypeId", "") != "Assembly::AssemblyObject":
                children = _get_container_children(obj)
                if children and all(c.Name in link_targets for c in children):
                    idx = obj_node_map.get(obj.Name)
                    if idx is not None and "extras" in writer.nodes[idx]:
                        writer.nodes[idx]["extras"]["visible"] = False

    if len(writer.meshes) == 0:
        raise ValueError("GLB builder produced 0 meshes")

    writer.write_glb(output_glb_path)
    return {
        "meshes": len(writer.meshes),
        "nodes": len(writer.nodes),
        "size_bytes": os.path.getsize(output_glb_path),
    }


def _parse_step_import_colors(import_result):
    """Parse optional [(obj, [(r,g,b,a), ...]), ...] returned by headless Import.insert."""
    step_gui = {}
    if not isinstance(import_result, (list, tuple)):
        return step_gui
    for item in import_result:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        obj, colors = item[0], item[1]
        if obj is None or not hasattr(obj, "Name") or not colors:
            continue
        face_entries = []
        for col in colors:
            if isinstance(col, (list, tuple)) and len(col) >= 3:
                r, g, b = float(col[0]), float(col[1]), float(col[2])
                # FreeCAD Import.insert returns alpha or transparency in 4th slot (0=opaque or 1=opaque depending on version)
                # Keep opaque unless explicitly translucent
                face_entries.append(((r, g, b), 0.0))
        if face_entries:
            step_gui[obj.Name] = {
                "visible": True,
                "color": face_entries[0][0],
                "transparency": 0.0,
                "face_colors": face_entries,
                "override_material": False,
                "display_mode_body": 0,
            }
    return step_gui


def build_glb_from_step_file(step_file_path: str, output_glb_path: str) -> dict:
    """Import a .STEP/.STP file in headless FreeCAD C++ and emit a pre-tessellated .glb."""
    import Import

    doc_name = "StepToGlbDoc"
    if doc_name in FreeCAD.listDocuments():
        FreeCAD.closeDocument(doc_name)
    doc = FreeCAD.newDocument(doc_name)
    try:
        FreeCAD.setActiveDocument(doc.Name)
        # Import.insert preserves STEP assembly structure (App::Part + Part::Feature), labels,
        # and returns [(obj, [(r,g,b,a), ...]), ...] with STEP colors in headless FreeCAD!
        ret = Import.insert(str(step_file_path), doc.Name)
        step_gui = _parse_step_import_colors(ret)
        return build_glb_from_freecad_doc(doc, output_glb_path, temp_dir=None, extra_gui_info=step_gui)
    finally:
        if doc.Name in FreeCAD.listDocuments():
            FreeCAD.closeDocument(doc.Name)


def build_hd_glb_for_parts(doc, target_names: list, output_glb_path: str, temp_dir: str = None, extra_gui_info: dict = None, max_shapes: int = 24) -> dict:
    """
    Build a high-precision (.02-.08mm / 0.04rad) mini-.glb containing ONLY the requested CAD
    part(s) or group leaf shapes, in their exact local unplaced frames for zero-drift hot-swap.
    """
    gui_info = _parse_gui_document(temp_dir) if temp_dir else {}
    if extra_gui_info:
        for k, v in extra_gui_info.items():
            if k not in gui_info:
                gui_info[k] = v

    all_objs = list(doc.Objects)
    by_name = {o.Name: o for o in all_objs}
    by_label = {}
    for o in all_objs:
        lbl = getattr(o, "Label", "")
        if lbl and lbl not in by_label:
            by_label[lbl] = o

    # Resolve Body Tip appearances
    for obj in all_objs:
        if getattr(obj, "TypeId", "") == "PartDesign::Body":
            info = gui_info.setdefault(obj.Name, {
                "visible": True, "color": None, "transparency": 0.0,
                "face_colors": [], "override_material": False, "display_mode_body": 0,
            })
            tip = getattr(obj, "Tip", None)
            if info.get("display_mode_body", 0) == 0 and tip is not None and tip.Name in gui_info:
                tip_info = gui_info[tip.Name]
                if tip_info.get("face_colors"):
                    info["face_colors"] = tip_info["face_colors"]
                if tip_info.get("color"):
                    info["color"] = tip_info["color"]
                if tip_info.get("transparency", 0.0) > 0:
                    info["transparency"] = tip_info["transparency"]

    def resolve_link_target(obj, depth=0):
        if obj is None or depth > 10:
            return None
        target = getattr(obj, "LinkedObject", None)
        if isinstance(target, (tuple, list)) and target:
            target = target[0]
        if target is None:
            return None
        if _is_link(target):
            return resolve_link_target(target, depth + 1)
        return target

    # Map resolved shape obj.Name -> set of requested aliases (including App::Link names)
    resolved_shapes = {}  # shape_name -> (shape_obj, set_of_aliases)

    def collect_targets(obj, alias_name=None, depth=0):
        if obj is None or depth > 8 or len(resolved_shapes) >= max_shapes:
            return
        tid = getattr(obj, "TypeId", "")
        if tid in EXCLUDE_TYPES:
            return
        if _is_link(obj):
            target = resolve_link_target(obj)
            if target is not None:
                collect_targets(target, alias_name=alias_name or obj.Name, depth=depth + 1)
                # Also record obj.Name as alias on resolved shapes
                if target.Name in resolved_shapes:
                    resolved_shapes[target.Name][1].add(obj.Name)
                return
        if _is_container(obj):
            children = _get_container_children(obj)
            if children:
                for ch in children:
                    if len(resolved_shapes) >= max_shapes:
                        break
                    collect_targets(ch, alias_name=None, depth=depth + 1)
                return
        shape = getattr(obj, "Shape", None)
        if shape is not None and not shape.isNull():
            entry = resolved_shapes.get(obj.Name)
            if entry is None:
                aliases = {obj.Name}
                if alias_name:
                    aliases.add(alias_name)
                resolved_shapes[obj.Name] = (obj, aliases)
            elif alias_name:
                entry[1].add(alias_name)

    for raw_name in (target_names or []):
        if not raw_name:
            continue
        obj = by_name.get(raw_name) or by_label.get(raw_name)
        if obj is not None:
            collect_targets(obj, alias_name=raw_name)

    if not resolved_shapes:
        raise ValueError(f"No convertible CAD shapes found for target(s): {target_names}")

    writer = GlbWriter()
    resolved_target_names = []
    for shape_name, (obj, aliases) in resolved_shapes.items():
        shape = obj.Shape
        local_shape, _ = _shape_in_local_frame(obj, shape)
        info = gui_info.get(shape_name, {})
        rgb = info.get("color") or DEFAULT_RGB
        trans = info.get("transparency", 0.0)
        face_colors = info.get("face_colors") or None
        mesh_idx = writer.add_mesh_from_shape(shape_name, local_shape, rgb, trans, face_colors, hd_mode=True)
        if mesh_idx is not None:
            extras = {
                "realName": shape_name,
                "aliases": sorted(aliases),
                "label": getattr(obj, "Label", shape_name) or shape_name,
                "hdRefined": True,
                "colorHex": _rgb_to_hex(rgb),
                "transparency": round(float(trans), 3),
            }
            node_idx = writer.add_node(extras["label"], mesh_idx=mesh_idx, matrix=None, extras=extras)
            writer.root_nodes.append(node_idx)
            resolved_target_names.append(shape_name)

    if len(writer.meshes) == 0:
        raise ValueError("HD GLB builder produced 0 meshes")

    writer.write_glb(output_glb_path)
    return {
        "meshes": len(writer.meshes),
        "nodes": len(writer.nodes),
        "resolvedTargets": resolved_target_names,
        "size_bytes": os.path.getsize(output_glb_path),
    }


def build_hd_glb_from_step(step_file_path: str, target_names: list, output_glb_path: str) -> dict:
    """Import a .STEP/.STP file in headless FreeCAD C++ and emit an HD mini-.glb for target part(s)."""
    import Import

    doc_name = "StepHdRefineDoc"
    if doc_name in FreeCAD.listDocuments():
        FreeCAD.closeDocument(doc_name)
    doc = FreeCAD.newDocument(doc_name)
    try:
        FreeCAD.setActiveDocument(doc.Name)
        ret = Import.insert(str(step_file_path), doc.Name)
        step_gui = _parse_step_import_colors(ret)
        return build_hd_glb_for_parts(doc, target_names, output_glb_path, temp_dir=None, extra_gui_info=step_gui)
    finally:
        if doc.Name in FreeCAD.listDocuments():
            FreeCAD.closeDocument(doc.Name)
