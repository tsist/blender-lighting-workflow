# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender 5.3 Linux CPU lighting acceptance using its actual goal solver."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import bpy
from mathutils import Vector

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
if (sys.platform != "linux" or bpy.app.version != (5, 3, 0) or bpy.app.build_hash != b"02f0899d78e3"
        or not bpy.app.background or bpy.app.online_access or bpy.context.preferences.filepaths.use_scripts_auto_execute):
    raise RuntimeError("Run on Linux Blender 5.3.0 (02f0899d78e3) with background, offline, factory and disable-autoexec flags")
from lighting_workflow_addon import goals

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = 'BLENDER_EEVEE'
scene.render.resolution_x, scene.render.resolution_y = 96, 48
scene.render.resolution_percentage = 80
scene.render.filepath = '/not-a-real-output/frame'
scene.view_settings.exposure = -.5
world = bpy.data.worlds.new("Neutral World")
scene.world = world
world.use_nodes = True
world.node_tree.nodes.get("Background").inputs[0].default_value = (.12,.12,.12,1)
world.node_tree.nodes.get("Background").inputs[1].default_value = .18

bpy.ops.object.camera_add(location=(0,-7,1.7))
camera = bpy.context.object
camera.rotation_euler = (Vector((0,0,0)) - camera.location).to_track_quat('-Z','Y').to_euler()
camera.data.type = 'ORTHO'
camera.data.ortho_scale = 5
scene.camera = camera

for name, x, index in [('Subject', -1.05, 71), ('Protection Card', 1.05, 72)]:
    bpy.ops.mesh.primitive_uv_sphere_add(segments=20, ring_count=12, radius=.65, location=(x,0,0))
    obj = bpy.context.object
    obj.name, obj.pass_index = name, index
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs['Base Color'].default_value = (.46,.46,.46,1)
    if name == 'Protection Card':
        bsdf.inputs['Emission Color'].default_value = (.65,.65,.65,1)
        bsdf.inputs['Emission Strength'].default_value = 1.2
    obj.data.materials.append(mat)

def area(name, power, point):
    data = bpy.data.lights.new(name, 'AREA')
    data.energy, data.shape, data.size = power, 'DISK', 2
    obj = bpy.data.objects.new(name, data)
    scene.collection.objects.link(obj)
    obj.location = point
    obj.rotation_euler = (Vector((-1.05,0,0)) - obj.location).to_track_quat('-Z','Y').to_euler()
    return obj

key = area('Key', 90, (-1.4,-2.3,2.5))
fill = area('Fill', 45, (-.2,-2.8,.7))
fixed = area('Fixed', 1.7, (2,-2.8,2))

def protected():
    return (scene.render.engine, scene.render.resolution_x, scene.render.resolution_y,
            scene.render.resolution_percentage, scene.render.filepath, scene.view_settings.exposure,
            scene.camera.name, scene.frame_current, bpy.data.objects['Subject'].pass_index,
            bpy.data.objects['Protection Card'].pass_index, fixed.data.energy)

bpy.context.view_layer.update()
guard = protected()
before = (key.data.energy, fill.data.energy)
request = {
    "scene":scene.name, "view_layer":bpy.context.view_layer.name, "apply":False,
    "lights":[{"name":"Key", "max_energy":500}, {"name":"Fill", "max_energy":250}],
    "exposure":[{"subject":"Subject", "stops":.4, "tolerance_stops":.1,
                 "protect":[{"object":"Protection Card", "tolerance_stops":.12}]}],
    "key_fill":[{"key":["Key"],"fill":["Fill"],"region":{"object":"Subject"},
                 "ratio":2., "tolerance_stops":.12}],
    "brightness":[{"roi":[.05,.28,.46,.72], "min":.255, "max":.33}],
    "sampling":{"width":96, "samples":16, "threads":2, "device":{"backend":"CPU"}}}
report = goals.tune(request)
assert report["status"] == "measured" and not report["applied"] and protected() == guard, report
assert (key.data.energy, fill.data.energy) == before
assert report["measurement_method"] == "successive_cpu_renders" and report["render_count"] >= 5
assert {row["kind"] for row in report["constraints"]} == {"subject","protect","key_fill","brightness"}
assert all(row["passed"] for row in report["constraints"])
reject = deepcopy(request)
reject.update(apply=True)
reject["exposure"][0].update(stops=5,tolerance_stops=.03)
reject["lights"] = [{"name":"Key", "max_energy":90}, {"name":"Fill", "max_energy":45}]
invalid = goals.tune(reject)
assert invalid["status"] == "unsatisfied" and not invalid["applied"] and protected() == guard, invalid
assert (key.data.energy, fill.data.energy) == before
# Exercise the same background worker used by the add-on UI. Its result is a proposal
# for the calling process, not a publishable project and not a write to the snapshot.
with TemporaryDirectory(prefix="lighting CPU 测试-") as tmp:
    root = Path(tmp)
    source = root / "Fixture Snapshot.blend"
    assert bpy.ops.wm.save_as_mainfile(filepath=str(source), copy=True) == {"FINISHED"}
    so = hashlib.sha256(source.read_bytes()).hexdigest()
    (root / "request.json").write_text(json.dumps(dict(request, apply=True, _device_mode="CPU")), encoding="utf-8")
    launcher = [bpy.app.binary_path, "--background", "--threads", "2", "--factory-startup",
                "--disable-autoexec", "--offline-mode", str(source),
                "--python", str(TOOLS / "lighting_workflow_addon/gpu_solve_worker.py"), "--", str(TOOLS),
                str(root / "request.json"), str(root / "status.json"), str(root / "result.json")]
    worker = subprocess.run(launcher, capture_output=True, text=True, timeout=180)
    assert worker.returncode == 0 and (root / "result.json").is_file(), worker.stdout + worker.stderr
    payload = json.loads((root / "result.json").read_bytes())
    assert payload["ok"] and payload["device_used"] == {"backend":"CPU"}, payload
    assert payload["result"]["applied"] and all(row["passed"] for row in payload["result"]["constraints"])
    assert payload["result"]["protection"]["status"] == "pass"
    assert so == hashlib.sha256(source.read_bytes()).hexdigest() and not list(root.glob("*.blend1"))

result = goals.tune(dict(request,apply=True))
assert result["status"] == "applied" and result["applied"] and protected() == guard, result
assert (key.data.energy, fill.data.energy) != before and all(x["passed"] for x in result["constraints"])
print("LIGHTING_CPU", json.dumps({k:result[k] for k in ["device","measurement_method","render_count","constraints","lights","protection"]}))
