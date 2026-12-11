# blender-scripts

地形の3Dプリント模型を作るための Blender のアドオンとスクリプトです。
[QGIS-scripts](https://github.com/amatubu/QGIS-scripts) で作った地形の GeoTIFF と川・池・湖・海・道路・鉄道の Shapefile を BlenderGIS で読み込み、厚みをつけてパーツごとの STL に書き出します。

Blender 5.2 と BlenderGIS を使っています。

## terrain_addon.py (地形・地図データ処理統合ツール)

3D ビューのサイドバー(N パネル)の「地形ツール」タブにボタンを追加するアドオンです。
「編集」→「プリファレンス」→「アドオン」→「ディスクからインストール」で `terrain_addon.py` を選んで有効にします。

| ボタン | 内容 |
|---|---|
| 底面をフラット化して面を張る | 地形メッシュの外周を下に押し出し、指定した高さで平らにして底面を張る。3D カーソルの Z が 0 以外のときは、その高さを底面に使う |
| 川・池・湖海の処理 | 輪郭から穴(島・中州)を考慮して三角形の面を張り直し、下に押し出して厚みをつけ、全体を指定した幅だけ下げる |
| 道路の処理 | 面を三角形にし、法線方向(上)に押し出して厚みをつける。鉄道にも使う |

BlenderGIS で穴あきポリゴン(島のある湖、中州のある川など)を読み込むと穴の部分にも面が張られますが、「川・池・湖海の処理」で正しく穴になります。高さは元の頂点の値を使うので、川のように場所によって高さが変わるものにも使えます。QGIS で穴を分割しておく必要はありません。

Z 方向に拡大(高さ強調)したオブジェクトは、厚みづけの前に Cmd-A →「スケール」でスケールを適用してください。
法線方向の押し出しはオブジェクトのスケールの影響を受け、Z を 2 倍にしたままだと厚みも 2 倍になります。
「道路の処理」は、スケールが適用されていないオブジェクトがあると警告を出します。

## terrain_batch.py (一括処理)

QGIS-scripts の一括処理(terrain_batch)の出力フォルダを読み込み、厚みづけから STL の書き出しまでを実行します。`terrain.toml` に `blender_app` と `blender_script` を書くと、QGIS の一括処理から続けて実行されます。

```bash
/Applications/Blender.app/Contents/MacOS/Blender -b --python terrain_batch.py -- /path/to/out/params.json
```

`params.json` と同じフォルダにある `body.tif` と、`params.json` の `parts` にあるパーツの Shapefile を読み込み、次の処理をします。値はすべて `params.json`(Excel のセルから読んだ値)を使います。`params.json` の内容は [QGIS-scripts の README](https://github.com/amatubu/QGIS-scripts#paramsjson) を参照してください。

| パーツ | 読み込む高さ | 処理 |
|---|---|---|
| body(地形) | ラスタの値 | 底面を `base_z` (m)で平らにする |
| river(川) | Z 値 | Z方向に `river_lower` (m)下げて、`river_extrude` (m)下に押し出す。`river.surface` が `dem` のとき(QGIS 側の標準)は、`surface.tif`(削る前の地形)の格子点と、岸のセルの地形の三角形の辺でも分割し、水面を削る前の地表 − `river_lower` にする(岸の際は地形の 0.05 mm 上まで上げる) |
| pond(池) | `alti_min` 属性(池のまわりの最低標高) | Z方向に `pond_lower` (m)下げて、`pond_extrude` (m)下に押し出す |
| lake(湖) | 湖面標高 `lake.surface` | Z方向に `lake_lower` (m)下げて、`lake_extrude` (m)下に押し出す |
| sea(海) | 0 | Z方向に `sea_lower` (m)下げて、`sea_extrude` (m)下に押し出す |
| highway(高速道路)・ic(IC のランプ) | Z 値 | Z方向に `highway_extrude` (m)上に押し出し、底面を地形の高さまで下ろす(高架の下をふさぐ)。IC は重なり合うランプを 1 つの立体にまとめる |
| dam(ダム) | Z 値(下の地面のいちばん高い標高) | Z方向に `dam_extrude` (m)上に押し出し、底面を地形の高さまで下ろす |
| road(道路) | Z 値 | 法線方向に `road_extrude` (m)上に押し出し、地形より上にある底面(橋)は地形まで下ろす |
| railway_black / railway_white(鉄道) | Z 値 | 法線方向に `railway_extrude` (m)上に押し出す |
| trail(散策路) | Z 値 | 法線方向に `trail_extrude` (m)上に押し出す |

- 読み込んだ直後に高さ強調(`height_scale`)をメッシュに焼き込むので、どのパーツも指定した値がそのまま厚みになります。
- 地形以外のパーツは、地形の外形(XY)で切りそろえます。斜面で押し出した道路などが側面から出て、支えのない張り出しになるのを防ぎます。
- `color.classes` があるときは、`color_<番号>.shp`(`color.classes` の順)を地形の格子点を入れて分割し、地表の `color.top` mm 上から `color.depth` mm 下までの皮(名前は「色_」+ name)にします。下はまわり 3×3 のセルのいちばん低い地表から測り、底面から `color.floor` mm より下には下げません。3MF ではフィラメント `filament` のモディファイアにします。`contour`(m)のあるクラスは皮ではなく、`contour` ごとの標高(`skip` の倍数を除く)の `layers` 層の厚みの板を、地表がその高さにかかる三角形の形に切り抜いたものにします。板の上下は、積層ピッチ `color.layer_height` と1層目の厚み `color.first_layer` (mm)から決まる層の境目にそろえます。
- 同じフォルダに、パーツごとの STL(書き出しスケール `export_scale`)と、確認用の `terrain.blend` を書き出します。
- `params.json` に `3mf.file` があるときは、パーツを 1 つのオブジェクトにまとめた Bambu Studio の 3MF も書き出します。
  - パーツごとに `3mf.filament` のフィラメント番号を割り当てます(書かないパーツは 1)。lake・sea はモディファイアにします。
  - `3mf.credit` の出典表記は、底面に下から読める向きで、深さ 0.3 mm の文字のモディファイア(フィラメント `3mf.credit_filament`)として入れます。文字のサイズは `3mf.credit_size`(Bambu Studio の文字のサイズ。標準 9)です。1行は中央、2行は中央の上下、3行は上・中央・下に、サイズ 9 のとき 12 mm 間隔で置きます。
  - フォントは macOS の「Toppan Bunkyu Gothic」の Regular です。ほかのフォントは `3mf.credit_font` にファイルのパスを書きます(`*` が使えます。TTC は最初のフォントを使います)。
  - `3mf.template` の 3MF から、プリンタ・フィラメントの設定をコピーします。
  - `3mf.side_text` の文字は、側面に深さ `3mf.side_depth`(標準 0.2 mm)で彫る負のパーツにします。フォントは Arial Black で、ほかのフォントは `3mf.side_font` に書きます。
- BlenderGIS と terrain_addon を有効にしておく必要があります。BlenderGIS の定義済み座標系に、QGIS で処理した座標系(例: EPSG:6679)を登録しておいてください。
