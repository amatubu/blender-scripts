# QGIS の一括処理(terrain_batch)の出力を読み込み、厚みをつけてパーツごとの STL を書き出す
#
# 使い方:
#   /Applications/Blender.app/Contents/MacOS/Blender -b --python terrain_batch.py -- /path/to/out/params.json
#
#   params.json と同じフォルダにある body.tif と、parts に書かれたパーツの Shapefile を読み込み、
#   同じフォルダに body.stl などの STL と、確認用の terrain.blend を書き出す。
#   BlenderGIS と terrain_addon(地形・地図データ処理統合ツール)を有効にしておくこと。

# 必要なライブラリの読み込み
import json
import os
import sys
import bmesh
import bpy
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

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
#   高速道路・IC: 高さつきで読み込み、上に押し出して底面を地形まで下ろす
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
    elif name in ('highway', 'ic'):
        # IC のランプも高速道路と同じ厚み
        process_highway(obj, params['blender.highway_extrude'], ground)
        if name == 'ic':
            union_parts(obj)
    else:
        # railway_black と railway_white は railway_extrude を使う
        bpy.ops.mesh.process_road_polygon(extrude_dist=params[f'blender.{name.split("_")[0]}_extrude'])
    objects.append(obj)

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
