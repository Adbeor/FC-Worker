# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2024 Ondsel <development@ondsel.com>

import pathlib

import FreeCAD

from .generic_utils import get_shape_objs


def export_model(doc: FreeCAD.ActiveDocument, export_file_path: pathlib.Path, selected_names: list = None):
    suffix = export_file_path.suffix.upper()
    export_objs = None

    if selected_names and len(selected_names) > 0:
        targets = []
        name_set = set(selected_names)
        for obj in doc.Objects:
            if obj.Name in name_set or getattr(obj, "Label", None) in name_set:
                targets.append(obj)

        if targets:
            shape_objs = []
            for t in targets:
                if hasattr(t, "Shape") and not t.Shape.isNull():
                    shape_objs.append(t)
                elif hasattr(t, "Group"):
                    for child in t.Group:
                        if hasattr(child, "Shape") and not child.Shape.isNull():
                            shape_objs.append(child)
                elif hasattr(t, "OutList"):
                    for child in t.OutList:
                        if hasattr(child, "Shape") and not child.Shape.isNull():
                            shape_objs.append(child)
                else:
                    shape_objs.append(t)

            seen = set()
            deduped = []
            for o in shape_objs:
                if o.Name not in seen:
                    seen.add(o.Name)
                    deduped.append(o)
            if deduped:
                export_objs = deduped

    if export_objs is None:
        export_objs = get_shape_objs(doc)

    if suffix == ".FCSTD":
        if selected_names and export_objs:
            temp_doc_name = f"Export_{doc.Name}"
            temp_doc = FreeCAD.newDocument(temp_doc_name)
            try:
                for obj in export_objs:
                    temp_doc.copyObject(obj, True)
                temp_doc.recompute()
                temp_doc.saveAs(str(export_file_path))
            finally:
                FreeCAD.closeDocument(temp_doc_name)
        else:
            doc.saveAs(str(export_file_path))
    elif suffix == ".STEP":
        import Import
        Import.export(export_objs, str(export_file_path))
    elif suffix == ".STL":
        import Mesh
        Mesh.export(export_objs, str(export_file_path))
    elif suffix == ".OBJ":
        from ..freecad_libs import importOBJ
        importOBJ.export(export_objs, str(export_file_path))
    else:
        raise ValueError(f"Give export format {export_file_path} not implemented yet.")


