# プラグインのパラメータ定義
bl_info = {
    "name": "地形・地図データ処理統合ツール",
    "author": "User",
    "version": (1, 28),
    "blender": (5, 2, 0),
    "location": "View3D > Sidebar > 地形ツール",
    "description": "底面処理、水系・道路（手動Eキー完全同期版）の加工ツール",
    "category": "Mesh",
}

# 必要なライブラリの読み込み
import bpy
import bmesh
from mathutils.geometry import delaunay_2d_cdt

# 読み込んだポリゴンの輪郭から、制約付きドロネー分割で三角形の面を張り直す(高さは元の頂点の値を使う)
#   穴あきポリゴン(島のある湖、中州のある川など)は BlenderGIS で読み込むと穴まで面が張られる
#   頂点の多い複雑なポリゴン(広い範囲の道路など)は、Blender の三角面化だとポリゴンの外まで面が張られることがある
def refill_faces(mesh):
    # 穴を分割済みのポリゴンもそのまま張り直せる(継ぎ目の頂点はつながる)
    # 元の頂点の座標(x, y, z)を控えておく(このあとメッシュを空にするため)
    co = [v.co.copy() for v in mesh.vertices]
    # 制約付きドロネー分割
    #   「制約」は三角形の辺として必ず残す線のことで、ここでは岸の線と島・中州の輪郭
    #   第1引数: 頂点(高さを外して x, y だけ。分割は平面図の上で行う)
    #   第2引数: 制約にする辺(今回は使わない)
    #   第3引数: 制約にする面 = BlenderGIS が張った面(外周の面と、そこに重なる島の面)の輪郭
    #   第4引数: 出力の種類。3 は入力の面の内側の三角形だけを返し、穴を検出して捨てる
    #            (外周の面と島の面が重なるところが穴になる)
    #   第5引数: この距離より近い頂点は同じ点とみなす(分割済みのポリゴンの継ぎ目の頂点がつながる)
    # 戻り値: verts = 分割後の頂点(x, y)、faces = 三角形の面、
    #         orig = 分割後の頂点ごとに、もとになった元の頂点の番号のリスト
    #               (ふつうは [5] のように1つ。重なっていた頂点がまとまると [2, 3] のように複数、
    #                輪郭どうしの交点のように元の頂点がない点は [])
    #         _ = 使わない値(辺など)
    verts, _, faces, orig, _, _ = delaunay_2d_cdt([c.to_2d() for c in co], [], [list(p.vertices) for p in mesh.polygons], 3, 1e-6)
    # 分割した結果でメッシュを作り直す
    #   x, y は分割後の位置、z は元の頂点の高さ(orig の最初の番号 o[0] の頂点の z)を戻す
    #   まとまった頂点はもともと同じ位置なので、どれの高さを使ってもよい
    #   元の頂点がない点(o が空)は 0.0 にする
    #   2番目の [] は辺のリスト(面から自動で作られるので空)
    mesh.clear_geometry()
    mesh.from_pydata([(v.x, v.y, co[o[0]].z if o else 0.0) for v, o in zip(verts, orig)], [], faces)
    # 分割した三角形には下向きのものが混じることがあり、そのまま法線方向に押し出すと厚みが地形の中へ向くので、上向きにそろえる
    for p in mesh.polygons:
        if p.normal.z < 0:
            p.flip()
    mesh.update()


# --- 1. 底面の押し出し・フラット化 ---
class MESH_OT_bottom_extrude_flatten(bpy.types.Operator):
    # 処理のIDやラベル情報
    bl_idname = "mesh.bottom_extrude_flatten"
    bl_label = "底面をフラット化して面を張る"
    # Undoを可能にする
    bl_options = {'REGISTER', 'UNDO'}
    
    # デフォルト値の定義
    # FloatPropertyは浮動小数点の設定項目
    extrude_distance: bpy.props.FloatProperty(
        name="押し出し距離 (m)", default=200.0, description="下に伸ばす距離 (mm)"
    )
    target_z: bpy.props.FloatProperty(
        name="底面の高さ (m)", default=0.0, description="フラット化する目標のZ座標（高さ）。※3DカーソルがZ=0以外の場合は自動で優先適用されます"
    )

    def execute(self, context):
        # 現在の3Dカーソルの位置を記録する
        original_cursor_loc = context.scene.cursor.location.copy()

        # ★【追加】3DカーソルのZ座標が0以外に設定されている場合、それを今回の目標Z座標として優先採用する
        # （※3Dカーソルが動かされていない＝0のときは、プロパティに保持されている前回の数値やデフォルトを使う）
        if original_cursor_loc[2] != 0.0:
            self.target_z = original_cursor_loc[2]

        # オブジェクトモードへ切り替え
        bpy.ops.object.mode_set(mode='OBJECT')

        # 選択されているオブジェクトを得る
        obj = context.active_object

        # メッシュオブジェクトが選択されているかどうか
        if obj and obj.type == 'MESH':
            # エラーハンドリング
            try:
                # 3DカーソルのZ座標を底面の高さに設定
                context.scene.cursor.location[2] = self.target_z

                # 編集モードへ
                bpy.ops.object.mode_set(mode='EDIT')

                # 3Dカーソルの位置
                cursor_loc = context.scene.cursor.location

                # メッシュデータを取り出し、Bmeshに変換
                mesh = obj.data
                bm = bmesh.from_edit_mesh(mesh)

                # いったん選択を解除
                bpy.ops.mesh.select_all(action='DESELECT')

                # 非多様体の線を得る
                # bm.edges はすべての辺
                # 辺をひとつひとつ取り出して e に入れつつつ、e.is_manifoldでない(=非多様体)の e だけを取り出す
                boundary_edges = [e for e in bm.edges if not e.is_manifold]

                # 非多様体の線だけを選択
                for e in boundary_edges:
                    e.select = True

                # 選択状態をメッシュに反映
                bmesh.update_edit_mesh(mesh)

                # 選択された線を押し出す(周りの面ができる)
                # キーボード操作の E Z (押し出す距離) に相当
                bpy.ops.mesh.extrude_region_move(
                    TRANSFORM_OT_translate={"value": (0, 0, -self.extrude_distance)}
                )

                # リサイズで押し出した線をフラットにする
                # キーボード操作の S Z 0 に相当
                bpy.transform.resize(
                    value=(1, 1, 0),                        # X方向、Y方向はそのまま、Z方向を0倍(=フラット)にする
                    constraint_axis=(False, False, True),   # Z方向に固定
                    orient_type='GLOBAL',                   #グローバル座標基準
                    center_override=cursor_loc,             # 3Dカーソルの位置を基準(Z軸を3DカーソルのZ座標に固定)
                    mirror=False,                           # 反転なし
                    use_proportional_edit=False             # プロポーショナル編集なし(選ばれた辺だけをリサイズ)
                ) if hasattr(bpy, 'transform') else bpy.ops.transform.resize( # 後方互換性を確保
                    value=(1, 1, 0), constraint_axis=(False, False, True), orient_type='GLOBAL', center_override=cursor_loc
                )

                # 底面を貼る
                # キーボード操作の F に相当
                bpy.ops.mesh.edge_face_add()

                # オブジェクトモードに戻す
                bpy.ops.object.mode_set(mode='OBJECT')

                # お知らせメッセージ表示
                self.report({'INFO'}, f"底面処理完了 (高さZ: {self.target_z}mm)")

                # 正常終了
                return {'FINISHED'}

            finally:
                # 3Dカーソルの位置を元に戻す
                context.scene.cursor.location = original_cursor_loc
        else:
            # 3Dカーソルの位置を元に戻す
            context.scene.cursor.location = original_cursor_loc

            # オブジェクトが選択されていない、または選択されているオブジェクトがメッシュではないときは警告を表示してエラー終了
            self.report({'WARNING'}, "メッシュオブジェクトを選択してください。")

            # エラー終了(キャンセル)
            return {'CANCELLED'}


# --- 2. 川・池・湖海ポリゴン処理 ---
class MESH_OT_process_water_polygon(bpy.types.Operator):
    # 処理のIDやラベル情報
    bl_idname = "mesh.process_water_polygon"
    bl_label = "川・池・湖海の処理"
    # Undoを可能にする
    bl_options = {'REGISTER', 'UNDO'}

    # デフォルト値の定義
    extrude_dist: bpy.props.FloatProperty(
        name="押し出し距離 (m)", default=18.0, description="下に押し出す深さ"
    )
    move_dist: bpy.props.FloatProperty(
        name="下げる幅 (m)", default=9.0, description="川・池を下げる幅（湖・海は0.0を指定）"
    )

    def execute(self, context):
        # 選択されているオブジェクトを obj に格納
        obj = context.active_object

        # メッシュオブジェクトが選択されているかどうか
        if obj and obj.type == 'MESH':
            # 穴あきポリゴン(島のある湖、中州のある川など)の穴を空けて、三角形の面を張り直す
            bpy.ops.object.mode_set(mode='OBJECT')
            refill_faces(obj.data)
            mesh = obj.data

            # 編集モードに切り替え、面選択モードですべての面を選択
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_mode(type='FACE')
            bpy.ops.mesh.select_all(action='SELECT')

            # 面はドロネー分割で三角形になっているので、そのまま Z軸方向に押し出す
            # キーボード操作の E Z (押し出す距離) に相当
            bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0, 0, -self.extrude_dist)})

            # すべてを選択
            bpy.ops.mesh.select_all(action='SELECT')

            # 法線を外側に揃える
            # キーボード操作の Shift-N に相当
            bpy.ops.mesh.normals_make_consistent(inside=False)

            # 全体を下げる
            if self.move_dist != 0.0:
                bpy.ops.transform.translate(value=(0, 0, -self.move_dist))

            # 編集内容をメッシュに反映
            bmesh.update_edit_mesh(mesh)

            # オブジェクトモードに切り替え
            bpy.ops.object.mode_set(mode='OBJECT')

            # お知らせメッセージ表示
            self.report({'INFO'}, "水系ポリゴンの処理が完了しました！")

            # 正常終了
            return {'FINISHED'}
        else:
            # オブジェクトが選択されていない、または選択されているオブジェクトがメッシュではないときは警告を表示してエラー終了
            self.report({'WARNING'}, "メッシュオブジェクトを選択してください。")

            # エラー終了(キャンセル)
            return {'CANCELLED'}


# --- 3. 道路ポリゴン処理（手動Eキー完全同期版） ---
class MESH_OT_process_road_polygon(bpy.types.Operator):
    # 処理のIDやラベル情報
    bl_idname = "mesh.process_road_polygon"
    bl_label = "道路の処理"
    # Undoを可能にする
    bl_options = {'REGISTER', 'UNDO'}

    # デフォルト値の定義
    extrude_dist: bpy.props.FloatProperty(
        name="法線方向の押し出し (m)", default=9.0, description="法線方向に押し出す距離"
    )

    def execute(self, context):
        # 選択されているオブジェクトからメッシュオブジェクトだけを抽出する
        selected_objects = [obj for obj in context.selected_objects if obj.type == 'MESH']

        # メッシュオブジェクトが選択されていない
        if not selected_objects:
            # アクティブ(編集中)のオブジェクトがあればそのオブジェクトに対して処理を行う
            if context.active_object and context.active_object.type == 'MESH':
                selected_objects = [context.active_object] # 配列化
            else:
                # メッシュオブジェクトが選択されておらず、アクティブ(編集中)オブジェクトもないときは警告を表示してエラー終了
                self.report({'WARNING'}, "処理するメッシュオブジェクトを選択してください。")
                return {'CANCELLED'}

        # スケールが適用されていないオブジェクト(法線方向の押し出しの距離がスケールの分だけ変わる)
        scaled_objects = [obj.name for obj in selected_objects if tuple(obj.scale) != (1.0, 1.0, 1.0)]

        # 選択されているオブジェクトに対してループ処理
        for obj in selected_objects:
            # オブジェクトをひとつひとつアクティブにする
            context.view_layer.objects.active = obj

            # 1. 三角形の面を張り直す(Cmd-T の三角面化は、複雑なポリゴンだと外まで面が張られることがある)
            bpy.ops.object.mode_set(mode='OBJECT')
            refill_faces(obj.data)

            # 2. 編集モードで、面選択モードにして全選択
            #    キーボード操作の A に相当
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_mode(type='FACE')
            bpy.ops.mesh.select_all(action='SELECT')

            # 3. 法線に沿って面を押し出し
            #    メニューの「法線に沿って面を押し出し」に相当
            bpy.ops.mesh.extrude_region_shrink_fatten(
                TRANSFORM_OT_shrink_fatten={"value": self.extrude_dist}
            )

            # オブジェクトモードに戻す
            bpy.ops.object.mode_set(mode='OBJECT')

        # お知らせメッセージ表示(スケールが適用されていないときは警告)
        if scaled_objects:
            self.report({'WARNING'}, f"スケールが適用されていません（{', '.join(scaled_objects)}）。押し出しの厚みがスケールの分だけ変わっています。元に戻して、Cmd-A でスケールを適用してから実行してください。")
        else:
            self.report({'INFO'}, "道路ポリゴンの処理が完了しました！")

        # 正常終了
        return {'FINISHED'}


# --- サイドバーUIパネル ---
class VIEW3D_PT_terrain_tools_panel(bpy.types.Panel):
    # 処理のIDやラベル情報
    bl_label = "地形データ処理" # パネルに表示されるラベル
    bl_idname = "VIEW3D_PT_terrain_tools_panel"
    bl_space_type = 'VIEW_3D' # 3Dビューポート
    bl_region_type = 'UI'     # Nパネル
    bl_category = "地形ツール"  # タブに表示されるラベル

    # パネルの内容を描画
    def draw(self, context):
        # レイアウトオブジェクトを取得
        layout = self.layout

        # ラベルを追加
        layout.label(text="1. 底面処理", icon='MOD_SOLIDIFY')

        # 「底面をフラット化して面を張る」ボタンを追加
        # 押したときの処理は bl_idname で定義されたもの
        layout.operator("mesh.bottom_extrude_flatten")

        # 区切り
        layout.separator()

        # ラベルを追加
        layout.label(text="2. 地図要素の処理", icon='MESH_GRID')

        # 「川・池・湖海の処理」「道路の処理」ボタンを追加
        layout.operator("mesh.process_water_polygon", icon='MOD_FLUIDSIM')
        layout.operator("mesh.process_road_polygon", icon='TRACKING')


# 登録するクラスのリスト
classes = (
    MESH_OT_bottom_extrude_flatten,
    MESH_OT_process_water_polygon,
    MESH_OT_process_road_polygon,
    VIEW3D_PT_terrain_tools_panel,
)

# クラスの登録(アドオンの有効化時)
def register():
    for cls in classes:
        bpy.utils.register_class(cls)

# クラスの登録解除(アドオンの無効化時)
def unregister():
    for cls in classes:
        bpy.utils.unregister_class(cls)

# アドオンが読み込まれたらクラスを登録する
if __name__ == "__main__":
    register()