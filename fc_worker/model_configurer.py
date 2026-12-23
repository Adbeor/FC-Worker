# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2024 Ondsel <development@ondsel.com>
# SPDX-FileCopyrightText: 2026 Amritpal Singh <amrit3701@gmail.com>

import pathlib
import json
import logging
import xml.etree.ElementTree as ET
import zipfile
import tempfile
import os
import uuid

import requests
import FreeCAD
import Part

from .api_utils import trace_error_log, load_user
from .errors import MissingAssembliesError, UserNotAllowedToRecomputeAssembliesError
from .config import UPLOAD_ENDPOINT, MODEL_ENDPOINT
from .assemblies_handler import download_assemblies, download_kicad_models
from .kicad_converter import convert_kicad_pcb
from .utils.generic_utils import get_property_bag_obj, get_app_varset_obj, get_property_data, update_model, get_visible_objects, is_obj_have_part_file
from .utils.project_utility import createDocument
from .utils.glb_builder import build_glb_from_freecad_doc, build_glb_from_step_file

logger = logging.getLogger(__name__)

NUM_OF_PARENT_DIRECTORY_STEPS = 10

@trace_error_log
def model_configurer_command(event, context):
    attributes = event.get("attributes", {})

    # Getting signed url to download the file
    _id = event.get("id")
    access_token = event.get("accessToken")
    is_shared_model = event.get("isSharedModel", None)
    file_name = pathlib.Path(event.get("fileName"))
    headers = {
        "Authorization": f"Bearer {access_token}"
    }

    res = requests.get(
        url=f"{UPLOAD_ENDPOINT}/{file_name}",
        headers=headers
    )
    if not res.ok:
        raise Exception("Failed to generate signed url")

    # download file from signed url
    res = requests.get(
        url=res.json().get("url"),
    )
    if not res.ok:
        raise Exception("Failed to download file from signed url")
    file_data = b""
    for chunk in res.iter_content(chunk_size=1024):
        if chunk:
            file_data += chunk

    with tempfile.TemporaryDirectory() as tmp_dir:

        glb_output_file = f"{tmp_dir}/{_id}_generated.GLB"
        fcstd_output_file = f"{tmp_dir}/{_id}_generated.FCSTD"
        step_output_file = f"{tmp_dir}/{_id}_generated.STEP"
        output_file = fcstd_output_file
        generated_ext = "FCSTD"
        file_suffix = file_name.suffix.upper()
        warnings = None

        if file_suffix == ".OBJ":
            output_file = fcstd_output_file
            generated_ext = "FCSTD"
            with open(output_file, "wb") as ff:
                ff.write(file_data)
        elif file_suffix in (".STEP", ".STP"):
            input_file = f"{tmp_dir}/{file_name.name}"
            with open(input_file, "wb") as f:
                f.write(file_data)
            try:
                logger.info(f"Pre-tessellating STEP to GLB for {_id}")
                stats = build_glb_from_step_file(input_file, glb_output_file)
                logger.info(f"STEP->GLB succeeded for {_id}: {stats}")
                output_file = glb_output_file
                generated_ext = "GLB"
            except Exception as ex:
                logger.warning(f"STEP->GLB failed for {_id}, falling back to raw STEP: {ex}")
                with open(step_output_file, "wb") as ff:
                    ff.write(file_data)
                output_file = step_output_file
                generated_ext = "STEP"
        elif file_suffix == ".KICAD_PCB":
            relative_nested_dir_path = "/".join([str(uuid.uuid4()) for _ in range(NUM_OF_PARENT_DIRECTORY_STEPS)])
            nested_dir_path = f"{tmp_dir}/{relative_nested_dir_path}"
            os.makedirs(nested_dir_path)
            input_file = f"{nested_dir_path}/{file_name.name}"
            with open(input_file, "wb") as f:
                f.write(file_data)

            linked_files, files_available, files_not_available = download_kicad_models(_id, input_file, nested_dir_path, headers)
            logger.debug(f"Linked Files: {str(linked_files)}")
            logger.debug(f"Files Available: {str(files_available)}")
            logger.debug(f"Files not available: {str(files_not_available)}")
            user = load_user(event)

            if linked_files:
                if not (user and user.get("tier") in ("Peer", "Enterprise")):
                    raise UserNotAllowedToRecomputeAssembliesError()
            converted = f"{nested_dir_path}/{_id}_from_kicad.FCStd"
            stats = convert_kicad_pcb(input_file, converted)
            if stats["missingModels"]:
                warnings = {"missingModels": stats["missingModels"]}
            attributes, generated_ext = model_configure(converted, attributes, glb_output_file, fcstd_output_file, [])
            output_file = glb_output_file if generated_ext == "GLB" else fcstd_output_file
        elif file_suffix == ".FCSTD":
            # Create nested directories to handle ".." path in linked files
            relative_nested_dir_path = "/".join([str(uuid.uuid4()) for _ in range(NUM_OF_PARENT_DIRECTORY_STEPS)])
            nested_dir_path = f"{tmp_dir}/{relative_nested_dir_path}"
            os.makedirs(nested_dir_path)
            logger.info(f"Directory prefix: {nested_dir_path}")
            input_file = f"{nested_dir_path}/{file_name}"
            with open(input_file, "wb") as f:
                f.write(file_data)

            linked_files, files_available, files_not_available = download_assemblies(_id, input_file, nested_dir_path, headers)
            logger.debug(f"Linked Files: {str(linked_files)}")
            logger.debug(f"Files Available: {str(files_available)}")
            logger.debug(f"Files not available: {str(files_not_available)}")
            user = load_user(event)

            if linked_files:
                if not (user and user.get("tier") in ("Peer", "Enterprise")):
                    raise UserNotAllowedToRecomputeAssembliesError()

            if files_not_available:
                raise MissingAssembliesError({
                    "linkedFiles": linked_files,
                    "filesAvailable": [f.split("/").pop() for f in files_available],
                    "filesNotAvailable": files_not_available
                })
            attributes, generated_ext = model_configure(input_file, attributes, glb_output_file, fcstd_output_file, files_available)
            output_file = glb_output_file if generated_ext == "GLB" else fcstd_output_file
        else:
            raise Exception("Give input file format not supported yet.")

        logger.debug(f"Uploading generated model ({generated_ext}): {output_file}")
        with open(output_file, "rb") as f:
            res = requests.post(
                url=UPLOAD_ENDPOINT,
                headers=headers,
                files={"file": f}
            )
        if not res.ok:
            logger.debug("Request is not OK")
            logger.debug(str(res.text))
            raise Exception("Failed to upload generated file")
        else:
            logger.debug("Request is OK")
            logger.debug(str(res.text))

        data = {
            "isObjGenerationInProgress": False,
            "isObjGenerated": True,
            "attributes": attributes,
            "generationWarnings": warnings,
            "generatedFileExtensionForViewer": generated_ext,
        }

        headers["Content-Type"] = "application/json"
        logger.debug(json.dumps(data))
        r = requests.patch(
            url=f"{MODEL_ENDPOINT}/{_id}" if is_shared_model is None else f"{MODEL_ENDPOINT}/{_id}?isSharedModel={str(is_shared_model).lower()}",
            headers=headers,
            data=json.dumps(data),
        )
        if r.ok:
            logger.info(f"Data pushed for {_id} (viewer ext: {generated_ext})")

    return {"Status": "OK"}


def model_configure(freecad_file_path: str, attributes: dict, glb_file_path: str, fcstd_fallback_path: str, link_files: list):
    exclude_objs = [
        "App::Plane",
        "App::Origin",
        "App::Line",
        "App::Point",
        "Part::Datum",
        "Part::DatumPlane",
        "Part::DatumLine",
        "Part::DatumPoint",
        "Sketcher::SketchObject",
        "App::Link",
    ]
    initial_attributes = {}
    generated_ext = "FCSTD"
    try:
        logger.info(f"Link Files: {str(link_files)}")
        doc = FreeCAD.openDocument(str(freecad_file_path))
        FreeCAD.setActiveDocument(doc.Name)
        with tempfile.TemporaryDirectory() as root_temp_dir:
            # Create nested directories to handle ".." path in linked files
            relative_nested_dir_path = "/".join([str(uuid.uuid4()) for _ in range(NUM_OF_PARENT_DIRECTORY_STEPS)])
            temp_dir = f"{root_temp_dir}/{relative_nested_dir_path}"
            os.makedirs(temp_dir)
            with zipfile.ZipFile(freecad_file_path, "r") as zip_ref:
                zip_ref.extractall(temp_dir)

            attribute_obj = get_app_varset_obj(doc) or get_property_bag_obj(doc)
            if attribute_obj:
                initial_attributes = get_property_data(attribute_obj)
                if attributes:
                    update_model(attribute_obj, initial_attributes, attributes)
                    # Re-extract updated Document.xml / BRep files if attributes modified the document
                    try:
                        logger.debug("Before saving doc")
                        doc.save()
                        logger.debug("Doc successfully saved.")
                        with zipfile.ZipFile(freecad_file_path, "r") as zip_ref:
                            zip_ref.extractall(temp_dir)
                    except Exception as ex:
                        logger.error(str(ex))

            # Fast path: Pre-tessellate directly in C++ into glTF 2.0 binary (.GLB)
            try:
                logger.info("Building pre-tessellated GLB for viewer")
                glb_stats = build_glb_from_freecad_doc(doc, str(glb_file_path), temp_dir=temp_dir)
                logger.info(f"GLB generated for viewer: {glb_stats}")
                generated_ext = "GLB"
                return (attributes if attributes else initial_attributes), generated_ext
            except Exception as glb_ex:
                logger.warning(f"GLB generation failed, falling back to FCSTD viewer output: {glb_ex}")

            # Fallback path: package lightweight .FCSTD for browser WASM importer
            gui_doc_path = f"{temp_dir}/GuiDocument.xml"
            xml_root = ET.parse(f"{temp_dir}/Document.xml")

            if os.path.exists(gui_doc_path):
                xml_root_gui = ET.parse(gui_doc_path)
                visible_objects_names = get_visible_objects(xml_root_gui)
            else:
                # GuiDocument.xml absent (headless-saved file) — treat all objects as visible
                visible_objects_names = [obj.Name for obj in doc.Objects]
            logger.debug(f"Visible objects: {visible_objects_names}")
            container_types = ["Part::Compound", "Part::Compound2", "App::LinkGroup", "App::Part", "App::DocumentObjectGroup", "Assembly::AssemblyObject"]
            objs_without_brps = []
            for obj_name in visible_objects_names:
                obj = doc.getObject(obj_name)
                if not obj:
                    continue
                is_container = not set(obj.getAllDerivedFrom()).isdisjoint(set(container_types))
                has_children = bool(getattr(obj, "Links", None) or getattr(obj, "ElementList", None) or getattr(obj, "Group", None))
                if is_container and has_children:
                    continue
                if hasattr(obj, "Shape") and set(obj.getAllDerivedFrom()).isdisjoint(set(exclude_objs)) and is_obj_have_part_file(obj_name, xml_root) is False:
                    objs_without_brps.append(obj)

            logger.debug(f"Objects without brep: {[i.Name for i in objs_without_brps]}")

            brep_folder = os.path.join(temp_dir, "breps")
            os.mkdir(brep_folder)
            for obj in objs_without_brps:
                Part.export([Part.show(obj.Shape)], os.path.join(brep_folder, f"lens_{obj.Name}.brp"))

            for file in link_files:
                file_path = file.split("/", 3 + NUM_OF_PARENT_DIRECTORY_STEPS)
                relative_file_path = pathlib.Path(file_path[-1])
                new_file_path = f"{temp_dir}/{relative_file_path.parent}"
                if not os.path.exists(new_file_path):
                    os.makedirs(new_file_path)
                os.symlink(
                    file,
                    f"{temp_dir}/{relative_file_path}"
                )

            logger.debug("Before generating fcstd file for viewer")
            createDocument(os.path.join(temp_dir, "Document.xml"), str(fcstd_fallback_path))
            logger.debug("File successfully generated for viewer")
    finally:
        if FreeCAD.ActiveDocument is not None:
            FreeCAD.closeDocument(FreeCAD.ActiveDocument.Name)

    logger.debug("model_configure function completed")
    return (attributes if attributes else initial_attributes), generated_ext
