# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 3D TEC <contacto@3dtec.pe>

"""On-demand HD single-part / group GLB refinement task."""

import logging
import os
import pathlib
import tempfile
import zipfile

import FreeCAD
import requests

from .config import UPLOAD_ENDPOINT
from .utils.glb_builder import build_hd_glb_for_parts, build_hd_glb_from_step

logger = logging.getLogger(__name__)


def refine_part_command(event, context=None) -> dict:
    """
    Download the original CAD file (.FCStd or .STEP/.STP), tessellate ONLY the requested
    target part(s) at HD engineering precision (0.02-0.08mm / 0.04rad), and upload the
    resulting cached mini-GLB as `hdFileName`.
    """
    file_name = pathlib.Path(event["fileName"])
    hd_file_name = event["hdFileName"]
    target_names = event.get("targetNames") or []
    if event.get("realName") and event["realName"] not in target_names:
        target_names = [event["realName"], *target_names]
    access_token = event.get("accessToken") or ""
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}

    res = requests.get(url=f"{UPLOAD_ENDPOINT}/{file_name}", headers=headers, timeout=15)
    if not res.ok:
        raise RuntimeError(f"Failed to get signed URL for {file_name}: {res.status_code}")

    dl = requests.get(url=res.json().get("url"), timeout=60)
    if not dl.ok:
        raise RuntimeError(f"Failed to download source file: {dl.status_code}")

    suffix = file_name.suffix.upper()
    with tempfile.TemporaryDirectory() as tmp_dir:
        src_path = os.path.join(tmp_dir, file_name.name)
        with open(src_path, "wb") as f:
            f.write(dl.content)

        out_glb = os.path.join(tmp_dir, hd_file_name)

        if suffix in (".STEP", ".STP"):
            stats = build_hd_glb_from_step(src_path, target_names, out_glb)
        elif suffix == ".FCSTD":
            extract_dir = os.path.join(tmp_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            with zipfile.ZipFile(src_path, "r") as zf:
                zf.extractall(extract_dir)
            doc = FreeCAD.openDocument(src_path)
            try:
                FreeCAD.setActiveDocument(doc.Name)
                stats = build_hd_glb_for_parts(doc, target_names, out_glb, temp_dir=extract_dir)
            finally:
                if doc.Name in FreeCAD.listDocuments():
                    FreeCAD.closeDocument(doc.Name)
        else:
            raise ValueError(f"HD refinement not supported for format {suffix}")

        with open(out_glb, "rb") as f:
            up = requests.post(url=UPLOAD_ENDPOINT, headers=headers, files={"file": f}, timeout=30)
        if not up.ok:
            raise RuntimeError(f"Failed to upload HD part GLB ({hd_file_name}): {up.status_code} {up.text}")

    logger.info(f"HD refinement completed for {hd_file_name}: {stats}")
    return {
        "status": "ok",
        "fileName": hd_file_name,
        "resolvedTargets": stats.get("resolvedTargets", []),
        "stats": stats,
    }
