"""Read OBJ8 dataref animations and bind them to an existing Blender assembly.

Run with Python for inventory, or with Blender in background for binding.
This module does not import OBJ8 geometry or write to the source blend.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import sys


@dataclass
class Operation:
    line: int
    kind: str
    ref: str = ""
    axis: tuple = ()
    keys: list = field(default_factory=list)
    period: float = 0.0
    limits: tuple = ()


@dataclass
class Draw:
    lines: list = field(default_factory=list)
    ranges: list = field(default_factory=list)

    @property
    def face_count(self):
        return sum(count // 3 for _, count in self.ranges)


@dataclass
class Obj8:
    path: Path
    vertices: list
    indices: list
    operations: dict
    operation_paths: dict
    draws: dict
    unsupported_render_directives: Counter

    def triangles(self, draw):
        for start, count in draw.ranges:
            for i in range(start, start + count, 3):
                yield tuple(self.vertices[j] for j in self.indices[i:i + 3])


def read_obj8(path, geometry=True):
    """Keep the ordered transform/visibility state at each TRIS command."""
    vertices, indices, stack, state = [], [], [], []
    operations, operation_paths, draws = {}, {}, {}
    other = Counter()
    channel = None

    def add(op):
        operations[op.line] = op
        state.append(op.line)
        operation_paths[op.line] = tuple(state)

    with path.open(encoding="utf-8-sig", errors="strict") as source:
        header = [next(source, "").strip() for _ in range(3)]
        if header[0] not in {"I", "A"} or header[1:] != ["800", "OBJ"]:
            raise ValueError(f"{path}: expected an OBJ8 header, got {header}")
        for line_no, raw in enumerate(source, 4):
            fields = raw.partition("#")[0].split()
            if not fields:
                continue
            cmd, *a = fields
            if cmd == "VT" and geometry:
                vertices.append(tuple(map(float, a[:3])))
            elif cmd in {"IDX", "IDX10"} and geometry:
                indices.extend(map(int, a))
            elif cmd == "ANIM_begin":
                stack.append(len(state))
            elif cmd == "ANIM_end":
                if not stack or channel is not None:
                    raise ValueError(f"{path}:{line_no}: unbalanced ANIM_end")
                del state[stack.pop():]
            elif cmd in {"ANIM_hide", "ANIM_show"}:
                add(Operation(line_no, cmd[5:], a[2], limits=tuple(sorted(map(float, a[:2])))))
            elif cmd in {"ANIM_trans", "ANIM_rotate"}:
                is_rot = cmd == "ANIM_rotate"
                width = 1 if is_rot else 3
                axis = tuple(map(float, a[:3])) if is_rot else ()
                start = 3 if is_rot else 0
                end = start + width * 2
                values = tuple(map(float, a[start:end]))
                ref = a[end + 2] if len(a) > end + 2 else ""
                if len(a) >= end + 2:
                    lo, hi = map(float, a[end:end + 2])
                elif values[:width] == values[width:]:
                    lo = hi = 0.0
                else:
                    raise ValueError(f"{path}:{line_no}: incomplete inline animation")
                keys = [(lo, values[:width]), (hi, values[width:])]
                add(Operation(line_no, "rotate" if is_rot else "translate", ref, axis, keys))
            elif cmd in {"ANIM_trans_begin", "ANIM_rotate_begin"}:
                if channel is not None:
                    raise ValueError(f"{path}:{line_no}: nested animation channels")
                is_rot = cmd == "ANIM_rotate_begin"
                channel = Operation(line_no, "rotate" if is_rot else "translate", a[-1],
                                    tuple(map(float, a[:3])) if is_rot else ())
            elif cmd in {"ANIM_trans_key", "ANIM_rotate_key"}:
                kind = "rotate" if cmd == "ANIM_rotate_key" else "translate"
                if channel is None or channel.kind != kind or len(a) != (2 if kind == "rotate" else 4):
                    raise ValueError(f"{path}:{line_no}: invalid key for the active channel")
                channel.keys.append((float(a[0]), tuple(map(float, a[1:]))))
            elif cmd == "ANIM_keyframe_loop":
                if channel is None or float(a[0]) <= 0:
                    raise ValueError(f"{path}:{line_no}: invalid keyframe loop")
                channel.period = float(a[0])
            elif cmd in {"ANIM_trans_end", "ANIM_rotate_end"}:
                kind = "rotate" if cmd == "ANIM_rotate_end" else "translate"
                if channel is None or channel.kind != kind or not channel.keys:
                    raise ValueError(f"{path}:{line_no}: unexpected {cmd}")
                add(channel)
                channel = None
            elif cmd == "TRIS":
                start, count = map(int, a[:2])
                if count % 3 or start < 0 or count < 0:
                    raise ValueError(f"{path}:{line_no}: invalid triangle range")
                group = draws.setdefault(tuple(state), Draw())
                group.ranges.append((start, count))
                group.lines.append(line_no)
            elif cmd.startswith("ANIM_"):
                raise ValueError(f"{path}:{line_no}: unsupported {cmd}")
            elif cmd.startswith("LIGHT_") or cmd.startswith("ATTR_light_level") or cmd.startswith("ATTR_manip"):
                other[cmd] += 1
    if stack or channel:
        raise ValueError(f"{path}: unterminated animation block or channel")
    if geometry and any(start + count > len(indices) for group in draws.values() for start, count in group.ranges):
        raise ValueError(f"{path}: TRIS range exceeds the index buffer")
    if geometry and any(i < 0 or i >= len(vertices) for i in indices):
        raise ValueError(f"{path}: index exceeds the vertex table")
    for op in operations.values():
        if op.keys:
            op.keys = sorted(dict(op.keys).items())
    return Obj8(path, vertices, indices, operations, operation_paths, draws, other)


def converted(vec):
    x, y, z = vec
    return x, -z, y


def driven(op):
    return bool(op.ref and op.ref.lower() != "none")


def evaluate(op, value):
    """Evaluate the piecewise-linear curve, including endpoint slopes."""
    if op.period:
        value %= op.period
    keys = op.keys
    if len(keys) == 1:
        return keys[0][1]
    for i, ((start, a), (end, b)) in enumerate(zip(keys, keys[1:])):
        if value <= end or i == len(keys) - 2:
            t = (value - start) / (end - start)
            return tuple(x + (y - x) * t for x, y in zip(a, b))


def inventory(files, root):
    return [{
        "obj": file.path.relative_to(root).as_posix(),
        "commands": [dict(asdict(op), parent_path=file.operation_paths[op.line][:-1]) for op in file.operations.values()],
        "draws": [{"operations": path, "lines": draw.lines, "triangles": draw.face_count,
                   "ranges": draw.ranges} for path, draw in file.draws.items()],
        "other_render_directives": dict(file.unsupported_render_directives),
    } for file in files]


def triangle_seeds(source_triangles, target_triangles):
    """Recover orientation seeds for meshes with near-degenerate covariance axes."""
    import numpy as np

    def index(triangles):
        result = {}
        for tri in triangles:
            pts = np.asarray(tri)
            lengths = [float(np.linalg.norm(pts[(i + 1) % 3] - pts[(i + 2) % 3])) for i in range(3)]
            order = np.argsort(lengths)
            signature = tuple(round(lengths[i], 5) for i in order)
            if len(set(signature)) != 3:
                continue
            area = float(np.linalg.norm(np.cross(pts[1] - pts[0], pts[2] - pts[0])))
            if area > 1e-7:
                result[signature] = None if signature in result else (pts[order], area)
        return result

    src, dst = index(source_triangles), index(target_triangles)
    shared = sorted((a[1], signature) for signature, a in src.items()
                    if a is not None and dst.get(signature) is not None)
    candidates = []
    for _, signature in shared[-24:]:
        a, b = src[signature][0], dst[signature][0]
        left, _, right = np.linalg.svd((a - a.mean(axis=0)).T @ (b - b.mean(axis=0)))
        correction = np.diag([1., 1., np.linalg.det(right.T @ left.T)])
        rotation = right.T @ correction @ left.T
        if not any(np.linalg.norm(rotation - old) < .002 for old in candidates):
            candidates.append(rotation)
    return candidates


def rigid_fit(source, target, preferred, tolerance, source_triangles=None, target_triangles=None):
    """Align distinct point clouds, reject mappings incompatible with the geometry."""
    import numpy as np
    from mathutils import Matrix, Vector
    from mathutils.kdtree import KDTree

    a, b = np.unique(np.round(source, 5), axis=0), np.unique(np.round(target, 5), axis=0)
    if min(len(a), len(b)) < 3:
        raise ValueError("too few points for rigid matching")
    if abs(len(a) - len(b)) > max(12, len(a) * .08):
        raise ValueError(f"point counts differ ({len(a)}/{len(b)})")
    ma, mb = a.mean(axis=0), b.mean(axis=0)
    x, y = a - ma, b - mb
    u = np.linalg.eigh(x.T @ x)[1]
    v = np.linalg.eigh(y.T @ y)[1]
    tree = KDTree(len(y))
    for index, point in enumerate(y):
        tree.insert(point, index)
    tree.balance()
    candidates = []
    expected = np.array(preferred)
    for mask in range(8):
        signs = [-1 if mask & (1 << i) else 1 for i in range(3)]
        rotation = v @ np.diag(signs) @ u.T
        if np.linalg.det(rotation) < 0:
            continue
        candidates.append(rotation)
    candidates.append(expected[:3,:3])
    if source_triangles is not None and target_triangles is not None:
        candidates.extend(triangle_seeds(source_triangles, target_triangles))
    trials = []
    for rotation in candidates:
        offset = mb - rotation @ ma
        # Refit once using nearby pairs to tolerate a few degenerate export triangles.
        initial = x @ rotation.T
        hits = [tree.find(p) for p in initial]
        distances = np.array([h[2] for h in hits])
        good = distances < max(tolerance * 6, .0008)
        if good.sum() >= len(a) * .90:
            qa = x[good]
            qb = y[[h[1] for h, keep in zip(hits, good) if keep]]
            aa, bb = qa.mean(axis=0), qb.mean(axis=0)
            l, _, right = np.linalg.svd((qa - aa).T @ (qb - bb))
            result = right.T @ l.T
            if np.linalg.det(result) > 0:
                rotation, offset = result, mb + bb - result @ (ma + aa)
        position = a @ rotation.T + offset
        errors = np.array([tree.find(p - mb)[2] for p in position])
        quality = float((errors <= tolerance).mean())
        p95 = float(np.quantile(errors, .95))
        preference = float(np.linalg.norm(rotation - expected[:3,:3]))
        trials.append((-quality, p95, preference, rotation, offset))
    quality, p95, _, rotation, offset = min(
        trials, key=lambda trial: (round(trial[0], 6), round(trial[1], 5), trial[2]))
    if -quality < .97 or p95 > tolerance:
        raise ValueError(f"geometry fit below threshold ({-quality:.1%}, p95 {p95 * 1000:.3f} mm)")
    matrix = Matrix(rotation.tolist()).to_4x4()
    matrix.translation = Vector(offset)
    return matrix, -quality, p95

def pose(file, path, values):
    from mathutils import Matrix, Vector
    matrix = Matrix.Identity(4)
    for line in path:
        op = file.operations[line]
        if op.kind == "translate":
            matrix @= Matrix.Translation(converted(evaluate(op, values.get(op.ref, 0.0))))
        elif op.kind == "rotate":
            angle = math.radians(evaluate(op, values.get(op.ref, 0.0))[0])
            if angle:
                matrix @= Matrix.Rotation(angle, 4, Vector(converted(op.axis)))
    return matrix


def property_table(files):
    controls = defaultdict(list)
    for file in files:
        for op in file.operations.values():
            if driven(op):
                controls[op.ref].extend(x for x, _ in op.keys)
                controls[op.ref].extend(op.limits)
    return {name: (min(xs), max(xs)) for name, xs in sorted(controls.items())}


def property_name(ref):
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", ref.rsplit("/", 1)[-1]).strip("_")
    return slug[:38] + "_" + hashlib.sha256(ref.encode()).hexdigest()[:8]


def number(value):
    return repr(float(value))


def driver_var(fcurve, control, key, identifier):
    variable = fcurve.driver.variables.new()
    variable.name = identifier
    variable.type = "SINGLE_PROP"
    variable.targets[0].id = control
    variable.targets[0].data_path = f'["{key}"]'


def set_curve(node, path, component, keys, op, control):
    if not driven(op) or len({y for _, y in keys}) == 1:
        getattr(node, path)[component] = keys[0][1]
        return
    fc = node.driver_add(path, component)
    fc.driver.type = "SCRIPTED"
    driver_var(fc, control, property_name(op.ref), "v")
    # Blender merges F-curve keys closer than its frame tolerance when updating.
    # Scale the input axis, not the dataref or the transform values.
    spacing = min(b[0] - a[0] for a, b in zip(keys, keys[1:]))
    scale = max(1.0, 0.1 / spacing)
    expression = f"v%{number(op.period)}" if op.period else "v"
    fc.driver.expression = f"({expression})*{number(scale)}" if scale != 1.0 else expression
    for modifier in list(fc.modifiers):
        fc.modifiers.remove(modifier)
    # Newly created Blender drivers can have two implicit identity keys.
    fc.keyframe_points.clear()
    fc.extrapolation = "LINEAR"
    fc.keyframe_points.add(len(keys))
    for point, (value, output) in zip(fc.keyframe_points, keys):
        point.co = (value * scale, output)
        point.interpolation = "LINEAR"
    fc.update()
    if len(fc.keyframe_points) != len(keys):
        raise RuntimeError(f"{node.name}: Blender dropped an OBJ8 key")


def one_operation(file, line, parent, collection, control):
    import bpy
    from mathutils import Vector
    op = file.operations[line]
    node = bpy.data.objects.new(f"{file.path.stem} | {op.kind} {line}", None)
    collection.objects.link(node)
    node.parent = parent
    node.empty_display_size = .04
    node["obj8_line"] = line
    node["dataref"] = op.ref
    if op.kind == "translate":
        keys = [(x, converted(v)) for x, v in op.keys]
        for c in range(3):
            set_curve(node, "location", c, [(x, v[c]) for x, v in keys], op, control)
    else:
        axis = Vector(converted(op.axis))
        if axis.length == 0 and any(a[0] for _, a in op.keys):
            raise ValueError(f"{file.path}:{line}: nonzero angle on a zero axis")
        axis = axis.normalized() if axis.length else Vector((1, 0, 0))
        node.rotation_mode = "AXIS_ANGLE"
        node.rotation_axis_angle = (0.0, *axis)
        keys = [(x, math.radians(v[0])) for x, v in op.keys]
        set_curve(node, "rotation_axis_angle", 0, keys, op, control)
    return node


def visibility(target, rules, control):
    if not rules:
        return
    hidden = "False"
    names = {ref: f"v{i}" for i, ref in enumerate(dict.fromkeys(rule.ref for rule in rules if driven(rule)))}
    for rule in rules:
        val = names.get(rule.ref, "0")
        lo, hi = map(number, rule.limits)
        result = "True" if rule.kind == "hide" else "False"
        hidden = f"({result} if {lo}<={val}<={hi} else {hidden})"
    if len(hidden) > 255:
        raise ValueError(f"{target.name}: visibility exceeds Blender driver expression length")
    for prop in ("hide_render", "hide_viewport"):
        f = target.driver_add(prop)
        f.driver.type = "SCRIPTED"
        for ref, name in names.items():
            driver_var(f, control, property_name(ref), name)
        f.driver.expression = hidden


def same_triangle(a, b, tolerance):
    return all(any((va - vb).length <= tolerance for vb in b) for va in a) and all(
        any((vb - va).length <= tolerance for va in a) for vb in b)


def match_subsets(obj, buckets, file, values, tolerance):
    """Find exact draw faces in a merged FBX without creating new source geometry."""
    from mathutils import Vector
    from mathutils.kdtree import KDTree

    if any(len(p.vertices) != 3 for p in obj.data.polygons):
        raise ValueError(f"{obj.name}: subset matching requires triangular faces")
    world = [obj.matrix_world @ v.co for v in obj.data.vertices]
    faces = [tuple(world[i] for i in p.vertices) for p in obj.data.polygons]
    tree = KDTree(len(faces))
    for i, points in enumerate(faces):
        tree.insert(sum(points, Vector()) / 3, i)
    tree.balance()
    result, used = {}, set()
    for path, draw in buckets:
        if any(driven(file.operations[line]) and file.operations[line].keys for line in path):
            raise ValueError(f"{obj.name}: choose a separate mesh for moving draw {draw.lines[0]}")
        transform = pose(file, path, values)
        ids, missing = [], 0
        for triangle in file.triangles(draw):
            points = tuple(transform @ Vector(converted(p)) for p in triangle)
            near = tree.find_range(sum(points, Vector()) / 3, tolerance * 2)
            candidates = sorted((dist, i) for _, i, dist in near
                                if i not in used and same_triangle(points, faces[i], tolerance))
            if candidates:
                _, pick = candidates[0]
                used.add(pick)
                ids.append(pick)
            else:
                missing += 1
        result[path] = (ids, missing)
    return result, sorted(set(range(len(faces))) - used)


def subset_mesh(obj, name, faces):
    """Copy selected FBX faces with material slots and unquantized corner attributes."""
    import bpy
    from array import array

    old = obj.data
    used = sorted({v for i in faces for v in old.polygons[i].vertices})
    remap = {v: i for i, v in enumerate(used)}
    old_edges = {tuple(sorted(e.vertices)): e for e in old.edges}
    new = bpy.data.meshes.new(name)
    new.from_pydata([old.vertices[i].co for i in used], [],
                    [[remap[v] for v in old.polygons[i].vertices] for i in faces], shade_flat=False)
    for mat in old.materials:
        new.materials.append(mat)
    loops = [j for i in faces for j in old.polygons[i].loop_indices]
    for a, i in zip(new.polygons, faces):
        a.material_index = old.polygons[i].material_index
        a.use_smooth = old.polygons[i].use_smooth
    for l in old.uv_layers:
        copy = new.uv_layers.new(name=l.name, do_init=False)
        copy.uv.foreach_set("vector", array("f", (x for j in loops for x in l.uv[j].vector)))
        copy.active_render = l.active_render
    if old.uv_layers:
        new.uv_layers.active_index = old.uv_layers.active_index
    if old.has_custom_normals:
        normals = new.attributes.new("custom_normal", "FLOAT_VECTOR", "CORNER")
        normals.data.foreach_set("vector", array("f", (x for j in loops for x in old.corner_normals[j].vector)))
    for edge in new.edges:
        key = tuple(sorted(used[v] for v in edge.vertices))
        original = old_edges[key]
        edge.use_seam = original.use_seam
        edge.use_edge_sharp = original.use_edge_sharp
    new.update()
    return new


def split_gather(file, profile, scene, values, tolerance):
    """Resolve explicit subset bindings before replacing the originals."""
    import bpy

    candidates = defaultdict(list)
    for path, draw in file.draws.items():
        choice = profile.get(str(draw.lines[0]), {})
        if "faces_of" in choice:
            candidates[choice["faces_of"]].append((path, draw))
    prepared = {}
    for name, groups in candidates.items():
        obj = scene.objects.get(name)
        if obj is None or obj.type != "MESH":
            raise ValueError(f"{file.path}: merged target {name!r} is missing")
        got, keep = match_subsets(obj, groups, file, values, tolerance)
        if not keep:
            raise ValueError(f"{name}: partial bindings consumed the entire mesh")
        initial = obj.data
        for path, draw in groups:
            selected, missing = got[path]
            part = None
            if selected:
                label = f"{name} | OBJ8 draw {draw.lines[0]}"
                part = bpy.data.objects.new(label, subset_mesh(obj, label, selected))
                for collection in obj.users_collection:
                    collection.objects.link(part)
                part.matrix_world = obj.matrix_world
            prepared[path] = (part, len(selected), missing)
        obj.data = subset_mesh(obj, initial.name + " | remainder", keep)
    return prepared


def preview_actions(controls):
    """Keep one unassigned, reusable timeline Action for every dataref input."""
    import bpy

    actions = {}
    for ref, (low, high) in controls.items():
        label = property_name(ref)
        action = bpy.data.actions.new(f"OBJ8 Preview | {label}")
        action.use_fake_user = True
        slot = action.slots.new(id_type="OBJECT", name="OBJ8 DataRefs")
        layer = action.layers.new("Dataref")
        strip = layer.strips.new(type="KEYFRAME")
        bag = strip.channelbag(slot, ensure=True)
        curve = bag.fcurves.new(data_path=f'["{label}"]')
        curve.keyframe_points.insert(1, low).interpolation = "LINEAR"
        curve.keyframe_points.insert(121, high).interpolation = "LINEAR"
        curve.update()
        actions[ref] = action.name
    return actions


def bind(files, root, profile, tolerance):
    import bpy
    from mathutils import Matrix

    scene = bpy.context.scene
    if bpy.data.collections.get("OBJ8 Animation"):
        raise ValueError("Scene already contains an OBJ8 Animation rig; use an unbound input file.")
    collection = bpy.data.collections.new("OBJ8 Animation")
    scene.collection.children.link(collection)
    control = bpy.data.objects.new("OBJ8 | DataRefs", None)
    collection.objects.link(control)
    control.empty_display_size = .12
    controls = property_table(files)
    overrides = profile.get("defaults", {})
    controls.update({ref: tuple(span) for ref, span in profile.get("domains", {}).items() if ref in controls})
    values = {ref: float(overrides.get(ref, min(max(0., lo), hi))) for ref, (lo, hi) in controls.items()}
    for ref, (lo, hi) in controls.items():
        key = property_name(ref)
        control[key] = values[ref]
        description = ref if not ref.startswith("CMND=") else f"Preview value for {ref}; no X-Plane command is sent."
        control.id_properties_ui(key).update(description=description,
                                            soft_min=min(lo, values[ref]), soft_max=max(hi, values[ref]))
    results = []
    non_rendering = []
    assigned = set()
    transform_nodes = {}
    bindings = profile.get("objects", {})
    for file in files:
        if not file.operations:
            continue
        relative = file.path.relative_to(root).as_posix()
        mapping = bindings.get(relative, bindings.get(file.path.stem, {}))
        subset = split_gather(file, mapping, scene, values, tolerance)
        parents = {}
        for chain in file.operation_paths.values():
            node_chain = tuple(line for line in chain if file.operations[line].keys)
            if node_chain and (relative, node_chain) not in transform_nodes:
                line = node_chain[-1]
                parent = transform_nodes.get((relative, node_chain[:-1]))
                transform_nodes[relative, node_chain] = one_operation(
                    file, line, parent, collection, control)
            parents[chain] = transform_nodes.get((relative, node_chain))
        rendered = {line for chain in file.draws for line in chain}
        non_rendering.extend(dict(source=relative, line=line, kind=op.kind)
                             for line, op in file.operations.items() if line not in rendered)
        for chain, draw in file.draws.items():
            if not chain:
                continue
            rules = [file.operations[line] for line in chain if file.operations[line].kind in {"hide", "show"}]
            parent = parents[chain]
            label = f"{file.path.stem} | draw {draw.lines[0]}"
            record = dict(source=relative,line=draw.lines[0],source_faces=draw.face_count, result="unbound")
            choice = mapping.get(str(draw.lines[0]), {})
            if "faces_of" in choice:
                obj, matched, missing = subset[chain]
                record.update(matched_faces=matched, absent_source_faces=missing)
                if obj is None:
                    standby = bpy.data.objects.new(label + " | no corresponding FBX faces",None)
                    collection.objects.link(standby)
                    standby.empty_display_size = .025
                    standby.parent = parent
                    visibility(standby,rules,control)
                    record["detail"] = "draw animation built; no matching FBX faces"
                else:
                    visibility(obj,rules,control)
                    record.update(result="partial" if missing else "bound", target=obj.name)
                results.append(record)
                continue
            if "mesh" in choice:
                names=[choice["mesh"]]
            else:
                candidate_collection=bpy.data.collections.get(file.path.stem)
                names=[o.name for o in candidate_collection.objects if o.type=="MESH" and
                       o.name not in assigned and len(o.data.polygons)==draw.face_count] if candidate_collection else []
                if len(names)!=1:
                    record["detail"]="explicit binding needed for ambiguous or missing mesh"
                    names=[]
            if names:
                name=names[0]
                obj=scene.objects.get(name)
                if obj is None or obj.type!="MESH" or name in assigned:
                    raise ValueError(f"{relative}:{draw.lines[0]}: incorrect or repeated target {name}")
                triangles=[tuple(converted(p) for p in triangle) for triangle in file.triangles(draw)]
                vertices=[p for triangle in triangles for p in triangle]
                tgt=[tuple(v.co) for v in obj.data.vertices]
                preferred=obj.matrix_world.inverted() @ pose(file,chain,values)
                failure = None
                try:
                    fit, coverage, p95 = rigid_fit(vertices,tgt,preferred,tolerance)
                except ValueError:
                    obj.data.calc_loop_triangles()
                    target_triangles=[tuple(tgt[i] for i in t.vertices) for t in obj.data.loop_triangles]
                    try:
                        fit, coverage, p95 = rigid_fit(vertices,tgt,preferred,tolerance,triangles,target_triangles)
                    except ValueError as e:
                        failure = str(e)
                if failure:
                    record.update(detail=failure,target=name)
                else:
                    if obj.children:
                        raise ValueError(f"{name}: cannot reparent a mesh that owns other parts")
                    assigned.add(name)
                    obj.parent=parent
                    obj.matrix_parent_inverse=Matrix.Identity(4)
                    obj.matrix_basis=fit.inverted()
                    visibility(obj,rules,control)
                    record.update(result="bound",target=name,fit_coverage=coverage, fit_p95_mm=p95*1000,
                                  target_faces=len(obj.data.polygons))
            results.append(record)
    actions = preview_actions(controls)
    bpy.context.view_layer.update()
    return {
        "controls": {r: dict(property=property_name(r), default=values[r], domain=span,
                            preview_action=actions[r]) for r, span in controls.items()},
        "transform_nodes": len(transform_nodes),
        "non_rendering_commands": non_rendering,
        "bindings": results,
    }


def write_json(path, data):
    with path.open("x",encoding="utf-8") as output:
        json.dump(data,output,ensure_ascii=False,indent=2)
        output.write("\n")


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("obj_root",type=Path)
    parser.add_argument("--inventory",type=Path,required=True)
    parser.add_argument("--blend",type=Path)
    parser.add_argument("--profile",type=Path)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--tolerance",type=float,default=.00015,help="Geometry fit tolerance in Blender meters")
    args=parser.parse_args(argv)
    if bool(args.blend)!=bool(args.output):
        parser.error("--blend and --output must be supplied together")
    outputs=[args.inventory]+([args.output] if args.output else [])
    for output in outputs:
        if output.exists():
            raise FileExistsError(output)
    if not args.obj_root.is_dir():
        raise NotADirectoryError(args.obj_root)
    files=sorted(args.obj_root.rglob("*.obj"))
    if not files:
        raise ValueError("No OBJ8 files found")
    documents=[read_obj8(path,geometry=bool(args.blend)) for path in files]
    result={"sources":inventory(documents,args.obj_root)}
    if args.blend:
        import bpy
        profile=json.loads(args.profile.read_text(encoding="utf-8")) if args.profile else {}
        bpy.ops.wm.open_mainfile(filepath=str(args.blend.resolve()),load_ui=True,use_scripts=False)
        result.update(bind(documents,args.obj_root,profile,args.tolerance))
        bpy.data.texts.new("OBJ8 Animation | Binding").write(json.dumps(
            {key:val for key,val in result.items() if key!="sources"},ensure_ascii=False,indent=2))
        bpy.ops.wm.save_as_mainfile(filepath=str(args.output.resolve()),compress=True,relative_remap=False)
    write_json(args.inventory,result)
    print(json.dumps(dict(files=len(files),animated_files=sum(bool(d.operations) for d in documents),
                          operations=sum(len(d.operations) for d in documents),
                          bindings=Counter(r["result"] for r in result.get("bindings",[])))))
    return 0


if __name__=="__main__":
    arguments=sys.argv[sys.argv.index("--")+1:] if "--" in sys.argv else sys.argv[1:]
    raise SystemExit(main(arguments))
