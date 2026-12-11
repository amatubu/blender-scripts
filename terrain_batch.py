# QGIS の一括処理(terrain_batch)の出力を読み込み、厚みをつけてパーツごとの STL を書き出す
#
# 使い方:
#   /Applications/Blender.app/Contents/MacOS/Blender -b --python terrain_batch.py -- /path/to/out/params.json
#
#   params.json と同じフォルダにある body.tif と、parts に書かれたパーツの Shapefile を読み込み、
#   同じフォルダに body.stl などの STL と、確認用の terrain.blend を書き出す。
#   BlenderGIS と terrain_addon(地形・地図データ処理統合ツール)を有効にしておくこと。

# 必要なライブラリの読み込み
import glob
import json
import os
import struct
import sys
import zipfile
from xml.sax.saxutils import quoteattr
import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import delaunay_2d_cdt

# params.json の読み込み
params_path = os.path.abspath(sys.argv[sys.argv.index('--') + 1])
out_dir = os.path.dirname(params_path)
with open(params_path, encoding='utf-8') as f:
    params = json.load(f)

height_scale = params['blender.height_scale']

# 空のシーンから始める(スタートアップファイルに残っているジオリファレンスも消す)
bpy.ops.wm.read_homefile(use_empty=True)
scene = bpy.context.scene
for key in ('SRID', 'crs x', 'crs y'):
    if key in scene:
        del scene[key]

# BlenderGIS の定義済み座標系から、QGIS で処理した座標系を探す("EPSG:6679" と "EPSG6679" は同じとみなす)
predef = json.loads(bpy.context.preferences.addons['BlenderGIS-master'].preferences.predefCrsJson)
crs_name = params['crs'].replace(':', '')
crs = next((key for key, name, _ in predef if crs_name in (key.replace(':', ''), name.replace(':', ''))), None)
if crs is None:
    raise RuntimeError(f'BlenderGIS の定義済み座標系に {params["crs"]} がありません。BlenderGIS の設定で追加してください。')


# オブジェクトを選択してアクティブにする
def select(obj):
    bpy.ops.object.select_all(action='DESELECT')
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj


# 高さ強調をメッシュに焼き込み、オブジェクトの位置・スケールを元に戻す
#   スケールが残ったままだと、法線方向の押し出しなどの距離が高さ強調の分だけずれるため
def apply_height_scale(obj):
    obj.data.transform(Matrix.Diagonal((1, 1, height_scale, 1)) @ obj.matrix_world)
    obj.matrix_world = Matrix.Identity(4)


# Shapefile の読み込み(オブジェクト名はファイル名になる)
def import_shp(name, **elevation):
    bpy.ops.importgis.shapefile(filepath=os.path.join(out_dir, name + '.shp'), shpCRS=crs, **elevation)
    return bpy.data.objects[name]


# 格子状のメッシュ(DEM_RAW で読み込んだ地形)から、格子の x・y と高さの表を作る
def read_grid(obj):
    co = np.array([(obj.matrix_world @ v.co)[:] for v in obj.data.vertices])
    xs, ys = np.unique(co[:, 0].round(3)), np.unique(co[:, 1].round(3))
    grid = np.full((len(ys), len(xs)), -np.inf)
    np.maximum.at(grid, (np.searchsorted(ys, co[:, 1].round(3)), np.searchsorted(xs, co[:, 0].round(3))), co[:, 2])
    return xs, ys, grid


# 格子の高さを点 p(x, y の配列)で双一次補間する
def sample(xs, ys, grid, p):
    step = xs[1] - xs[0]
    fx = np.clip((p[:, 0] - xs[0]) / step, 0, len(xs) - 1.0001)
    fy = np.clip((p[:, 1] - ys[0]) / step, 0, len(ys) - 1.0001)
    i, j = fx.astype(int), fy.astype(int)
    tx, ty = fx - i, fy - j
    return (grid[j, i] * (1 - tx) * (1 - ty) + grid[j, i + 1] * tx * (1 - ty)
            + grid[j + 1, i] * (1 - tx) * ty + grid[j + 1, i + 1] * tx * ty)


# ポリゴンのオブジェクトを、格子点も入れて三角形に分割する(穴は除く)。頂点 p(x, y)と、表向き(反時計回り)の三角形を返す
#   lines((始点, 終点) の組)を渡すと、その線でも分割する
def triangulate_with_grid(obj, grid_points, lines=()):
    outline = [(obj.matrix_world @ v.co).to_2d() for v in obj.data.vertices]
    n = len(outline) + len(grid_points)
    ends = [Vector(q) for line in lines for q in line]
    verts, _, faces, _, _, _ = delaunay_2d_cdt(outline + grid_points + ends, [(n + 2 * k, n + 2 * k + 1) for k in range(len(lines))],
                                               [list(f.vertices) for f in obj.data.polygons], 3, 1e-4)
    used = sorted({i for f in faces for i in f})
    index = {v: k for k, v in enumerate(used)}
    p = np.array([verts[i][:] for i in used])
    tris = []
    for f in faces:
        a, b, c = (index[i] for i in f)
        area = (p[b, 0] - p[a, 0]) * (p[c, 1] - p[a, 1]) - (p[b, 1] - p[a, 1]) * (p[c, 0] - p[a, 0])
        tris.append((a, b, c) if area > 0 else (a, c, b))
    return p, tris


# 上の面の高さ z_top と下の面の高さ z_bottom(頂点ごと)で挟んだ立体のメッシュを作る
def prism(name, p, tris, z_top, z_bottom):
    nv = len(p)
    directed = {(t[k], t[(k + 1) % 3]) for t in tris for k in range(3)}
    walls = [(a, b) for a, b in directed if (b, a) not in directed]
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(np.vstack([np.c_[p, z_top], np.c_[p, z_bottom]]).tolist(), [],
                     tris + [(a + nv, c + nv, b + nv) for a, b, c in tris] + [(a + nv, b + nv, b, a) for a, b in walls])
    return mesh


# 1. 地形: 底面をフラット化して面を張る
bpy.ops.importgis.georaster(filepath=os.path.join(out_dir, 'body.tif'), importMode='DEM_RAW', rastCRS=crs)
body = bpy.data.objects['body']
apply_height_scale(body)
select(body)
bpy.ops.mesh.bottom_extrude_flatten(target_z=params['blender.base_z'])

# 高速道路: Z方向(上)に押し出し、底面を地形の高さまで下ろす(高架の下を地面までふさぐ)
def process_highway(obj, extrude_dist, ground):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bmesh.ops.triangulate(bm, faces=bm.faces[:], quad_method='BEAUTY', ngon_method='BEAUTY')
    bottom = bm.verts[:]
    extruded = bmesh.ops.extrude_face_region(bm, geom=bm.faces[:])['geom']
    bmesh.ops.translate(bm, verts=[g for g in extruded if isinstance(g, bmesh.types.BMVert)], vec=(0, 0, extrude_dist))
    for v in bottom:
        hit = ground.ray_cast(v.co + Vector((0, 0, 10000)), Vector((0, 0, -1)))[0]
        if hit is not None:
            v.co.z = min(v.co.z, hit.z)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    bm.to_mesh(obj.data)
    bm.free()


# ダム: 高速道路と同じように押し出したあと、ダムごとに底面を下の地面のいちばん低いところまで下ろす
#   谷をまたぐダムは頂点が両岸にしかなく、底面が谷の上に浮いてしまうため(1 m 間隔で地面の高さを調べる)
def process_dam(obj, extrude_dist, ground):
    process_highway(obj, extrude_dist, ground)
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    footprint = BVHTree.FromBMesh(bm)
    seen = set()
    for start in bm.verts:
        if start in seen:
            continue
        island, stack = {start}, [start]
        while stack:
            v = stack.pop()
            for e in v.link_edges:
                other = e.other_vert(v)
                if other not in island:
                    island.add(other)
                    stack.append(other)
        seen |= island
        xs, ys = [v.co.x for v in island], [v.co.y for v in island]
        top_z = max(v.co.z for v in island)
        lowest = min(v.co.z for v in island)
        for x in np.arange(min(xs), max(xs) + 1, 1.0):
            for y in np.arange(min(ys), max(ys) + 1, 1.0):
                if footprint.ray_cast(Vector((x, y, top_z + 1)), Vector((0, 0, -1)))[0] is None:
                    continue
                hit = ground.ray_cast(Vector((x, y, 10000)), Vector((0, 0, -1)))[0]
                if hit is not None:
                    lowest = min(lowest, hit.z)
        for v in island:
            if v.co.z < top_z - extrude_dist / 2:
                v.co.z = lowest
    bm.to_mesh(obj.data)
    bm.free()


# 重なり合う立体を 1 つにまとめる(STL を読み込むと重なった頂点がつながり、非多様体になるため)
#   ごく短い辺は先につぶしておく(残ると、まとめたあとも立体どうしが辺で接したままになる)
def union_parts(obj):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bmesh.ops.dissolve_degenerate(bm, dist=0.02, edges=bm.edges[:])
    bm.to_mesh(obj.data)
    bm.free()
    select(obj)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.intersect_boolean(operation='UNION', use_self=True, solver='EXACT')
    bpy.ops.object.mode_set(mode='OBJECT')


# 2. QGIS で作ったパーツ(params.json の parts)
#   川・池・湖・海: 水面の高さ(削る前の地表の高さ)で読み込み、下げてから下に押し出す
#     池は池のまわりの最低標高(alti_min)、湖は湖面標高、海は 0
#   高速道路・IC・ダム: 高さつきで読み込み、上に押し出して底面を地形まで下ろす
#   道路・鉄道・散策路: 地表の高さで読み込み、法線方向(上)に押し出す
water = {
    'river': dict(elevSource='GEOM'),
    'pond': dict(elevSource='FIELD', fieldElevName='alti_min'),
    'lake': dict(elevSource='NONE'),
    'sea': dict(elevSource='NONE'),
}
ground = BVHTree.FromObject(body, bpy.context.evaluated_depsgraph_get())
objects = [body]
for name in params['parts']:
    if name == 'river' and params.get('river.surface') == 'dem':
        # 川の水面を、削る前の地形(surface.tif)に沿わせる: 格子点も入れて分割し、
        #   水面 = 削る前の地表 − river_lower、底 = 水面 − river_extrude(地形の削りと同じ格子なので、どこでも差が一定になる)
        bpy.ops.importgis.georaster(filepath=os.path.join(out_dir, 'surface.tif'), importMode='DEM_RAW', rastCRS=crs)
        surface_obj = bpy.data.objects['surface']
        apply_height_scale(surface_obj)
        xs, ys, uncut = read_grid(surface_obj)
        bpy.data.objects.remove(surface_obj)
        shp = import_shp(name, elevSource='NONE')
        # 岸のセル(削った角と削っていない角がまじるセル)では、地形の三角形の辺(セルの4辺と対角線)でも分割して、水面が地形の折れ目に沿うようにする
        #   (水面の頂点が地形より上なら、地形の三角形の中でも水面が上になる)
        _, _, cut = read_grid(body)
        is_cut = cut < uncut - 0.01
        mixed = ((is_cut[:-1, :-1] | is_cut[1:, :-1] | is_cut[:-1, 1:] | is_cut[1:, 1:])
                 & ~(is_cut[:-1, :-1] & is_cut[1:, :-1] & is_cut[:-1, 1:] & is_cut[1:, 1:]))
        step = xs[1] - xs[0]
        # 細い川はセルの角を1つも削らないことがあるので、川の輪郭の頂点があるセルも入れる
        for v in shp.data.vertices:
            i, j = int((v.co.x - xs[0]) // step), int((v.co.y - ys[0]) // step)
            if 0 <= j < mixed.shape[0] and 0 <= i < mixed.shape[1]:
                mixed[j, i] = mixed[j, i] or not (is_cut[j, i] and is_cut[j + 1, i] and is_cut[j, i + 1] and is_cut[j + 1, i + 1])
        body.data.calc_loop_triangles()
        bv = body.data.vertices
        diagonals = []
        for tri in body.data.loop_triangles:
            for a, b in ((tri.vertices[0], tri.vertices[1]), (tri.vertices[1], tri.vertices[2]), (tri.vertices[2], tri.vertices[0])):
                pa, pb = bv[a].co, bv[b].co
                if abs(pa.x - pb.x) > step / 2 and abs(pa.y - pb.y) > step / 2 and abs(abs(pa.x - pb.x) - step) < 1e-3:
                    i, j = int(round((min(pa.x, pb.x) - xs[0]) / step)), int(round((min(pa.y, pb.y) - ys[0]) / step))
                    if 0 <= j < mixed.shape[0] and 0 <= i < mixed.shape[1] and mixed[j, i]:
                        diagonals.append((pa.to_2d(), pb.to_2d()))
        for j, i in np.argwhere(mixed):
            x0, x1, y0, y1 = xs[i], xs[i + 1], ys[j], ys[j + 1]
            diagonals += [((x0, y0), (x1, y0)), ((x0, y1), (x1, y1)), ((x0, y0), (x0, y1)), ((x1, y0), (x1, y1))]
        p, tris = triangulate_with_grid(shp, [Vector((x, y)) for y in ys for x in xs], list({tuple(tuple(round(float(c), 4) for c in q) for q in d) for d in diagonals}))
        bpy.data.objects.remove(shp)
        z_top = sample(xs, ys, uncut, p) - params['blender.river_lower']
        # 岸の際は、削ったセルと削っていないセルの間で地形が補間されて川の上に出るので、そこは水面を地形の 0.05 mm 上まで上げる
        #   (川が輪郭いっぱいまで見えるように)
        lift = 0.05 / params['blender.export_scale']
        for k, (x, y) in enumerate(p):
            hit = ground.ray_cast(Vector((x, y, 10000)), Vector((0, 0, -1)))[0]
            if hit is not None:
                z_top[k] = max(z_top[k], hit.z + lift)
        obj = bpy.data.objects.new(name, prism(name, p, tris, z_top, z_top - params['blender.river_extrude']))
        scene.collection.objects.link(obj)
        objects.append(obj)
        continue
    obj = import_shp(name, **water.get(name, dict(elevSource='GEOM')))
    if name == 'lake':
        obj.data.transform(Matrix.Translation((0, 0, params['lake.surface'])))
    apply_height_scale(obj)
    select(obj)
    if name in water:
        bpy.ops.mesh.process_water_polygon(
            extrude_dist=params[f'blender.{name}_extrude'],
            move_dist=params[f'blender.{name}_lower'],
        )
    elif name == 'dam':
        # 下の地面のいちばん高いところから dam_extrude 上に出す
        process_dam(obj, params['blender.dam_extrude'], ground)
    elif name in ('highway', 'ic'):
        # IC のランプも高速道路と同じ厚み
        process_highway(obj, params['blender.highway_extrude'], ground)
        if name == 'ic':
            union_parts(obj)
    else:
        # railway_black と railway_white は railway_extrude を使う
        bpy.ops.mesh.process_road_polygon(extrude_dist=params[f'blender.{name.split("_")[0]}_extrude'])
        # 地形より上にある底面(QGIS で上げた橋)は地形まで下ろして、橋の下を埋める
        #   押し出しで頂点は倍になり、前半が元の面(底面)の頂点
        for v in obj.data.vertices[:len(obj.data.vertices) // 2]:
            hit = ground.ray_cast(obj.matrix_world @ v.co + Vector((0, 0, 10000)), Vector((0, 0, -1)))[0]
            if hit is not None:
                v.co.z = min(v.co.z, (obj.matrix_world.inverted() @ hit).z)
    objects.append(obj)

# 3. パーツを地形の外形で切りそろえる
#   斜面で法線方向に押し出した道路や、範囲の端までの川が地形の側面から出ると、下に支えのない張り出しになるため
corners = [body.matrix_world @ Vector(c) for c in body.bound_box]
sides = [((min(c.x for c in corners), 0, 0), (-1, 0, 0)), ((max(c.x for c in corners), 0, 0), (1, 0, 0)),
         ((0, min(c.y for c in corners), 0), (0, -1, 0)), ((0, max(c.y for c in corners), 0), (0, 1, 0))]
for obj in objects[1:]:
    to_local = obj.matrix_world.inverted()
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    for co, no in sides:
        cut = bmesh.ops.bisect_plane(bm, geom=bm.verts[:] + bm.edges[:] + bm.faces[:], dist=1e-4,
                                     plane_co=to_local @ Vector(co), plane_no=to_local.to_3x3() @ Vector(no), clear_outer=True)['geom_cut']
        bmesh.ops.holes_fill(bm, edges=[e for e in cut if isinstance(e, bmesh.types.BMEdge) and e.is_valid and e.is_boundary])
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    bm.to_mesh(obj.data)
    bm.free()

# 色分け: QGIS の color_<番号>.shp(color.classes の順)を、地表に沿った薄い皮(上は地表の color.top mm 上、下は color.depth mm 下)にする
#   3MF ではモディファイアにする。急な斜面でも横に厚みが残るよう、下はまわりのセル(3x3)のいちばん低い地表から測り、
#   底面に色が出ないよう、底面から color.floor mm より下には下げない
#   contour (m)を書いたクラス(等高線)は皮ではなく、contour ごとの標高(skip の倍数を除く)に置いた layers 層の厚みの板を、
#   ポリゴンの形に切り抜いたものにする。板は color.layer_height(積層ピッチ)と color.first_layer(1層目)の層の境目にそろえる
#   (色の切り替えがその層だけになる)
COLOR_PREFIX = '色_'
color_filament = {}
if 'color.classes' in params:
    mm = 1 / params['blender.export_scale']
    xs, ys, top = read_grid(body)
    padded = np.pad(top, 1, mode='edge')
    lowest = np.min([padded[1 + dj:1 + dj + len(ys), 1 + di:1 + di + len(xs)] for dj in (-1, 0, 1) for di in (-1, 0, 1)], 0)
    z_bottom = min((body.matrix_world @ Vector(corner)).z for corner in body.bound_box)
    floor = np.minimum(np.maximum(lowest - params['color.depth'] * mm, z_bottom + params['color.floor'] * mm), top - 0.05 * mm)

    def surface(grid, p):
        return sample(xs, ys, grid, p)

    grid_points = [Vector((x, y)) for y in ys for x in xs]

    # 等高線の板: 地表が板の高さにかかる三角形だけを、板の上下の面で挟んだ柱にする
    # 頂点だけで接する三角形(蝶ネクタイ形)があると、板の側面の辺が 3 枚以上の面で共有されて非多様体になるので、
    #   その頂点を、辺でつながる三角形のまとまりごとに別の頂点にする(新しい頂点の元の番号を extra に足す)
    def split_pinched(sel, n, extra):
        sel = [list(tr) for tr in sel]
        corners = {}
        for i, tr in enumerate(sel):
            for v in tr:
                corners.setdefault(v, []).append(i)
        for v, around in corners.items():
            group = {i: i for i in around}

            def root(i):
                while group[i] != i:
                    i = group[i]
                return i
            by_other = {}
            for i in around:
                for u in sel[i]:
                    if u != v:
                        by_other.setdefault(u, []).append(i)
            for shared in by_other.values():
                for i in shared[1:]:
                    group[root(i)] = root(shared[0])
            fans = {}
            for i in around:
                fans.setdefault(root(i), []).append(i)
            for fan in list(fans.values())[1:]:
                new = n + len(extra)
                extra.append(v)
                for i in fan:
                    sel[i][sel[i].index(v)] = new
        return np.array(sel)

    def contour_slabs(c, p, tris):
        s = surface(top, p)
        t = np.array(tris)
        s_min, s_max = s[t].min(1), s[t].max(1)
        verts, faces = [], []
        for level in np.arange(np.ceil(top.min() / height_scale / c['contour']), top.max() / height_scale / c['contour']) * c['contour']:
            if 'skip' in c and level % c['skip'] == 0:
                continue
            # 標高の高さ(底面から mm)に近い層の境目から layers 層
            layer_height, first_layer = params['color.layer_height'], params['color.first_layer']
            k = round(((level * height_scale - z_bottom) / mm - first_layer) / layer_height - c['layers'] / 2)
            z0 = (first_layer + layer_height * k) * mm + z_bottom
            z1 = z0 + layer_height * c['layers'] * mm
            sel = t[(s_min <= z1) & (s_max >= z0)]
            if not len(sel):
                continue
            extra = []
            sel = split_pinched(sel, len(p), extra)
            points = np.vstack([p, p[extra]]) if extra else p
            used, sel = np.unique(sel, return_inverse=True)
            sel = sel.reshape(-1, 3) + len(verts)
            nv = len(used)
            verts += np.c_[points[used], np.full(nv, z1)].tolist() + np.c_[points[used], np.full(nv, z0)].tolist()
            directed = {(a, b) for tr in sel.tolist() for a, b in zip(tr, tr[1:] + tr[:1])}
            faces += [tuple(tr) for tr in sel.tolist()] + [(a + nv, c3 + nv, b + nv) for a, b, c3 in sel.tolist()]
            faces += [(a + nv, b + nv, b, a) for a, b in directed if (b, a) not in directed]
        mesh = bpy.data.meshes.new(c['name'])
        mesh.from_pydata(verts, [], faces)
        return mesh
    for number, c in enumerate(params['color.classes'], 1):
        shp = import_shp(f'color_{number}', elevSource='NONE')
        # 地形の格子点も入れて分割し、皮が地表に沿うようにする
        p, tris = triangulate_with_grid(shp, grid_points)
        bpy.data.objects.remove(shp)
        if 'contour' in c:
            mesh = contour_slabs(c, p, tris)
        else:
            mesh = prism(c['name'], p, tris, surface(top, p) + params['color.top'] * mm, surface(floor, p))
        obj = bpy.data.objects.new(COLOR_PREFIX + c['name'], mesh)
        scene.collection.objects.link(obj)
        objects.append(obj)
        color_filament[obj.name] = c['filament']

# 4. パーツごとに STL を書き出し、確認用に blend ファイルも保存する
for obj in objects:
    select(obj)
    bpy.ops.wm.stl_export(
        filepath=os.path.join(out_dir, obj.name + '.stl'),
        export_selected_objects=True,
        global_scale=params['blender.export_scale'],
    )
    print(f'{obj.name}.stl: 頂点 {len(obj.data.vertices)}')
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(out_dir, 'terrain.blend'))


# 5. Bambu Studio の 3MF にまとめる(params.json に 3mf.file があるとき)
#   パーツを 1 つのオブジェクトにまとめ、3mf.filament のフィラメント番号を割り当てる。湖・海はモディファイアにする
#   3mf.credit の出典表記は、底面に裏返しの文字のモディファイアとして入れる(1〜3行。1行は中央、2行は上下、3行は上・中央・下)
#   3mf.template の 3MF があれば、プリンタ・フィラメントの設定(project_settings.config)をコピーする
#   3mf.credit_size は Bambu Studio の文字のサイズ(標準 9)。行の間隔も同じ比率で変える
CREDIT_SIZE = 9          # Bambu Studio の文字のサイズ。1.65 倍すると Blender の文字の大きさになる
CREDIT_PITCH = 12        # 文字のサイズが 9 のときの行の間隔(mm)
CREDIT_DEPTH = 0.3       # 底面からの深さ(mm)
#   3mf.side_text の文字は、側面に彫る負のパーツにする([{text, side, size, x, z}]。side は west・east・south・north、
#   size は文字の高さ、x は外から見て側面の中央から右へのずれ、z は底面から文字の中心までの高さ(mm))
SIDE_FONT = '/System/Library/Fonts/Supplemental/Arial Black.ttf'
SIDE_OUT = 0.3           # 側面の外にはみ出させる幅(mm。確実に彫るため)
MODIFIERS = ('lake', 'sea')


# メッシュを 3MF の頂点・三角形の XML にする(matrix で mm の座標にする。裏返しのときは三角形の向きを戻す)
def mesh_xml(mesh, matrix):
    mesh.calc_loop_triangles()
    co = np.empty(len(mesh.vertices) * 3)
    mesh.vertices.foreach_get('co', co)
    co = co.reshape(-1, 3) @ np.array(matrix.to_3x3()).T + np.array(matrix.translation)
    tri = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int64)
    mesh.loop_triangles.foreach_get('vertices', tri)
    tri = tri.reshape(-1, 3)
    if matrix.determinant() < 0:
        tri = tri[:, ::-1]
    return ('<mesh><vertices>\n'
            + '\n'.join(f'<vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in co.tolist())
            + '\n</vertices><triangles>\n'
            + '\n'.join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tri.tolist())
            + '\n</triangles></mesh>')


# TTC(複数のフォントをまとめたファイル)から index 番目のフォントを取り出して out_path に書き出す
#   Blender は TTC の最初のフォントしか読めないため。テーブルはそのまま並べ直し、位置だけ書き換える
def ttc_font(path, index, out_path):
    with open(path, 'rb') as f:
        data = f.read()
    offset = struct.unpack_from('>I', data, 12 + 4 * index)[0]
    count = struct.unpack_from('>H', data, offset + 4)[0]
    tables = [struct.unpack_from('>4sIII', data, offset + 12 + 16 * i) for i in range(count)]
    directory = data[offset:offset + 12]
    body = b''
    for tag, checksum, start, length in tables:
        directory += struct.pack('>4sIII', tag, checksum, 12 + 16 * count + len(body), length)
        body += data[start:start + length] + b'\0' * (-length % 4)
    with open(out_path, 'wb') as f:
        f.write(directory + body)


# 出典表記の1行を、底面の中心から y (mm)ずらした位置に裏返しで置く文字のメッシュにする
def credit_mesh(text, font, y, size):
    curve = bpy.data.curves.new('credit', 'FONT')
    curve.body = text
    curve.font = font
    curve.size = size * 1.65
    curve.align_x = 'CENTER'
    curve.align_y = 'CENTER'
    curve.extrude = CREDIT_DEPTH / 2
    obj = bpy.data.objects.new('credit', curve)
    scene.collection.objects.link(obj)
    bm = bmesh.new()
    bm.from_mesh(obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).to_mesh())
    bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=1e-4)
    # 文字によっては中の穴の側面が裏向きになり、スライサーが穴を埋めてしまうので、面の向きを外向きに揃える
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    mesh = bpy.data.meshes.new('credit')
    bm.to_mesh(mesh)
    bm.free()
    # 下から見て読めるように左右を反転し、底面(z = 0)から CREDIT_DEPTH の深さまでに置く(少しだけ底面の外に出す)
    return mesh, Matrix.Translation((0, y, CREDIT_DEPTH / 2 - 0.01)) @ Matrix.Diagonal((-1, 1, 1, 1))


# 側面に彫る文字のメッシュ(mm)。right は外から見て文字の右向き、wall は側面の中央の点
def side_text_mesh(text, font, size, depth, right, wall):
    curve = bpy.data.curves.new('side', 'FONT')
    curve.body = text
    curve.font = font
    curve.extrude = (depth + SIDE_OUT) / 2
    obj = bpy.data.objects.new('side', curve)
    scene.collection.objects.link(obj)
    bm = bmesh.new()
    bm.from_mesh(obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).to_mesh())
    bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=1e-4)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    lo = Vector([min(v.co[k] for v in bm.verts) for k in range(2)])
    hi = Vector([max(v.co[k] for v in bm.verts) for k in range(2)])
    mesh = bpy.data.meshes.new('side')
    bm.to_mesh(mesh)
    bm.free()
    # 文字全体の高さを size にそろえ、外向き(right × 上)に SIDE_OUT、内向きに depth の厚みで側面に置く
    k = size / (hi.y - lo.y)
    right, up = Vector(right), Vector((0, 0, 1))
    rotation = Matrix((right, up, right.cross(up))).transposed().to_4x4()
    center = Matrix.Translation((-(lo.x + hi.x) / 2, -(lo.y + hi.y) / 2, (SIDE_OUT - depth) / 2))
    return mesh, Matrix.Translation(wall) @ rotation @ Matrix.Diagonal((k, k, 1, 1)) @ center


if '3mf.file' in params:
    path_3mf = os.path.join(out_dir, params['3mf.file'])
    template = params.get('3mf.template')
    if template and os.path.abspath(template) == os.path.abspath(path_3mf):
        raise RuntimeError('3mf.file と 3mf.template に同じファイルは指定できません。')
    settings = None
    bed = (128, 128)
    if template:
        with zipfile.ZipFile(template) as z:
            settings = z.read('Metadata/project_settings.config')
        area = [tuple(map(float, p.split('x'))) for p in json.loads(settings)['printable_area']]
        bed = (sum(p[0] for p in area) / len(area), sum(p[1] for p in area) / len(area))
    filament = {**params.get('3mf.filament', {}), **color_filament}
    scale = params['blender.export_scale']

    # 地形の底面の中心を 3MF のオブジェクトの原点にする
    corners = [body.matrix_world @ Vector(c) for c in body.bound_box]
    origin = Vector(((min(c.x for c in corners) + max(c.x for c in corners)) / 2,
                     (min(c.y for c in corners) + max(c.y for c in corners)) / 2,
                     min(c.z for c in corners))) * scale
    to_mm = Matrix.Translation(-origin) @ Matrix.Scale(scale, 4)
    # プライムタワーと重なるなら、模型をベッドの右端(2 mm 内側)に寄せる(重なるとスライスできないため)
    #   タワーはブリムや拭き取りの分だけ設定の幅より広がるので、右端まで寄せて間をあける
    if settings and json.loads(settings).get('enable_prime_tower') == '1':
        project = json.loads(settings)
        half = (max(c.x for c in corners) - min(c.x for c in corners)) * scale / 2
        tower_right = float(project['wipe_tower_x'][0]) + float(project['prime_tower_width'])
        right = max(p[0] for p in area) - 2
        if bed[0] - half < tower_right < right - 2 * half:
            bed = (right - half, bed[1])
    depsgraph = bpy.context.evaluated_depsgraph_get()
    parts = [(obj.name, obj.evaluated_get(depsgraph).to_mesh(), to_mm @ obj.matrix_world,
              'modifier_part' if obj.name in MODIFIERS or obj.name.startswith(COLOR_PREFIX) else 'normal_part', filament.get(obj.name, 1))
             for obj in objects]
    parts.sort(key=lambda p: p[3] == 'modifier_part')

    lines = [line for line in params.get('3mf.credit', '').splitlines() if line.strip()]
    if lines:
        # 標準は Toppan Bunkyu Gothic の Regular(TTC の 2 番目。最初の Demibold は文字の中が埋まるものがある)
        fonts = glob.glob(params.get('3mf.credit_font', '/System/Library/AssetsV2/*/*/AssetData/ToppanBunkyuGothicPr6N.ttc'))
        if not fonts:
            raise RuntimeError('出典表記のフォントが見つかりません。3mf.credit_font にフォントのファイルを指定してください。')
        font_path = fonts[0]
        if font_path.lower().endswith('.ttc'):
            font_path = os.path.join(out_dir, 'work', 'credit_font.otf')
            ttc_font(fonts[0], 0 if '3mf.credit_font' in params else 1, font_path)
        font = bpy.data.fonts.load(font_path)
        size = params.get('3mf.credit_size', CREDIT_SIZE)
        pitch = CREDIT_PITCH * size / CREDIT_SIZE
        ys = [0] if len(lines) == 1 else [pitch, -pitch] if len(lines) == 2 else [pitch * ((len(lines) - 1) / 2 - i) for i in range(len(lines))]
        for line, y in zip(lines, ys):
            mesh, matrix = credit_mesh(line, font, y, size)
            parts.append((line, mesh, matrix, 'modifier_part', params.get('3mf.credit_filament', 1)))

    if '3mf.side_text' in params:
        font_path = params.get('3mf.side_font', SIDE_FONT)
        if font_path.lower().endswith('.ttc'):
            ttc_font(font_path, 0, os.path.join(out_dir, 'work', 'side_font.otf'))
            font_path = os.path.join(out_dir, 'work', 'side_font.otf')
        font = bpy.data.fonts.load(font_path)
        lo = [min((to_mm @ c)[k] for c in corners) for k in range(2)]
        hi = [max((to_mm @ c)[k] for c in corners) for k in range(2)]
        for t in params['3mf.side_text']:
            right, wall = {
                'west': ((0, -1, 0), (lo[0], -t['x'], t['z'])),
                'east': ((0, 1, 0), (hi[0], t['x'], t['z'])),
                'south': ((1, 0, 0), (t['x'], lo[1], t['z'])),
                'north': ((-1, 0, 0), (-t['x'], hi[1], t['z'])),
            }[t['side']]
            mesh, matrix = side_text_mesh(t['text'], font, t['size'], params.get('3mf.side_depth', 0.2), right, Vector(wall))
            parts.append((t['text'], mesh, matrix, 'negative_part', 1))

    name = os.path.splitext(params['3mf.file'])[0]
    oid = len(parts) + 1
    objects_xml = ''.join(f'<object id="{i}" type="model">{mesh_xml(mesh, matrix)}</object>\n' for i, (_, mesh, matrix, _, _) in enumerate(parts, 1))
    components = ''.join(f'<component p:path="/3D/Objects/object_1.model" objectid="{i}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>' for i in range(1, oid))
    head = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n')
    model = (head + '<metadata name="Application">BambuStudio-02.08.02.61</metadata>\n<metadata name="BambuStudio:3mfVersion">1</metadata>\n'
             f'<resources><object id="{oid}" type="model"><components>{components}</components></object></resources>\n'
             f'<build><item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {bed[0]} {bed[1]} 0" printable="1"/></build>\n</model>\n')
    config = (f'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n<object id="{oid}">\n<metadata key="name" value={quoteattr(name)}/>\n<metadata key="extruder" value="1"/>\n'
              + ''.join(f'<part id="{i}" subtype="{subtype}">\n<metadata key="name" value={quoteattr(part_name)}/>\n'
                        f'<metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n<metadata key="extruder" value="{extruder}"/>\n</part>\n'
                        for i, (part_name, _, _, subtype, extruder) in enumerate(parts, 1))
              + f'</object>\n<plate>\n<metadata key="plater_id" value="1"/>\n<metadata key="plater_name" value=""/>\n<metadata key="locked" value="false"/>\n'
              f'<model_instance>\n<metadata key="object_id" value="{oid}"/>\n<metadata key="instance_id" value="0"/>\n<metadata key="identify_id" value="1"/>\n</model_instance>\n</plate>\n</config>\n')
    with zipfile.ZipFile(path_3mf, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
                   '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n</Types>\n')
        z.writestr('_rels/.rels', '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
                   '<Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>\n')
        z.writestr('3D/_rels/3dmodel.model.rels', '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
                   '<Relationship Target="/3D/Objects/object_1.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>\n')
        z.writestr('3D/3dmodel.model', model)
        z.writestr('3D/Objects/object_1.model', head + '<metadata name="BambuStudio:3mfVersion">1</metadata>\n<resources>\n' + objects_xml + '</resources>\n<build/>\n</model>\n')
        z.writestr('Metadata/model_settings.config', config)
        if settings:
            z.writestr('Metadata/project_settings.config', settings)
    print(f'{params["3mf.file"]}: パーツ {len(parts)}')
