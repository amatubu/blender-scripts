# QGIS の一括処理(terrain_batch)の出力を読み込み、厚みをつけてパーツごとの STL を書き出す
#
# 使い方:
#   /Applications/Blender.app/Contents/MacOS/Blender -b --python terrain_batch.py -- /path/to/out/params.json
#
#   params.json と同じフォルダにある body.tif と各 Shapefile を読み込み、
#   同じフォルダに body.stl などの STL と、確認用の terrain.blend を書き出す。
#   BlenderGIS と terrain_addon(地形・地図データ処理統合ツール)を有効にしておくこと。

# 必要なライブラリの読み込み
import json
import os
import sys
import bpy
from mathutils import Matrix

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

# 2. 川・池・湖・海: 水面の高さで読み込み、下げてから下に押し出す
water = {
    'river': import_shp('river', elevSource='GEOM'),
    'pond': import_shp('pond', elevSource='FIELD', fieldElevName='alti_set'),
    'lake': import_shp('lake', elevSource='NONE'),
    'sea': import_shp('sea', elevSource='NONE'),
}
water['lake'].location.z = params['lake.surface']
for name, obj in water.items():
    apply_height_scale(obj)
    select(obj)
    bpy.ops.mesh.process_water_polygon(
        extrude_dist=params[f'blender.{name}_extrude'],
        move_dist=params[f'blender.{name}_lower'],
    )

# 3. 鉄道: 地表の高さで読み込み、法線方向(上)に押し出す
railways = [import_shp('railway_black', elevSource='GEOM'), import_shp('railway_white', elevSource='GEOM')]
for obj in railways:
    apply_height_scale(obj)
    select(obj)
    bpy.ops.mesh.process_road_polygon(extrude_dist=params['blender.railway_extrude'])

# 4. パーツごとに STL を書き出し、確認用に blend ファイルも保存する
for obj in [body, *water.values(), *railways]:
    select(obj)
    bpy.ops.wm.stl_export(
        filepath=os.path.join(out_dir, obj.name + '.stl'),
        export_selected_objects=True,
        global_scale=params['blender.export_scale'],
    )
    print(f'{obj.name}.stl: 頂点 {len(obj.data.vertices)}')
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(out_dir, 'terrain.blend'))
