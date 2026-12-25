# 真实数据验证记录

验证日期：2026-12-25 至 2026-12-26（UTC）。

本环境没有 Docker、ODM、Obj2Tiles、Nginx 和真实矿区航片，因此本次验证分为两部分，全部使用公开的真实数据：

1. **真实 B3DM / 3D Tiles 数据**：用 Cesium 官方示例的 B3DM 瓦片发布两个不可变版本，并通过稳定入口在 CesiumJS 1.121 中加载、切换和回滚。
2. **真实无人机航测影像**：下载 Brighton Beach 真实无人机航片，验证 MineTiles 的永久归档、EXIF GPS 解析、局部更新筛选与工作副本生成。

---

## 1. Cesium 加载两个 MineTiles 发布版本

### 数据来源

| 发布版本 | 来源 | 许可 | 内容 |
| --- | --- | --- | --- |
| `v001-dragon` | [CesiumGS/3d-tiles-samples · 1.0/TilesetWithDiscreteLOD](https://github.com/CesiumGS/3d-tiles-samples/tree/main/1.0/TilesetWithDiscreteLOD) | CC0 | `dragon_low.b3dm`、`dragon_medium.b3dm`、`dragon_high.b3dm`，3 个 B3DM，共 4,789,400 字节 |
| `v002-building` | [CesiumGS/3d-tiles-samples · 1.0/TilesetWithRequestVolume](https://github.com/CesiumGS/3d-tiles-samples/tree/main/1.0/TilesetWithRequestVolume) | CC BY 3.0；建筑模型作者 Richard Edwards | 根 `tileset.json`、外部 `city/tileset.json`、`building.b3dm` + `city/{ll,lr,ul,ur}.b3dm` 共 5 个 B3DM、`points.pnts`，共 8 个发布文件 |

获取渠道为 `cdn.jsdelivr.net/gh/CesiumGS/3d-tiles-samples@main/...`。这些是真实 B3DM / 3D Tiles 1.0 瓦片文件，但不是矿区航测重建成果；真实矿区 ODM 重建仍需在带 Docker/ODM 的机器上运行。

### 校验与发布结果

```text
v001-dragon:
  validate: valid=true, tileset_count=1, tile_count=3, b3dm_count=3, b3dm_bytes=4,789,400
  publish -> active=v001-dragon
  verify v001-dragon -> verified=true

v002-building:
  validate: valid=true, tileset_count=2, tile_count=9, content_count=6,
            b3dm_count=5, b3dm_bytes=3,704,152, other_content_count=1
  publish -> active=v002-building (previous_active=v001-dragon)
  validate active/tileset.json --boundary <published>:
            valid=true, tileset_count=2, tile_count=9, b3dm_count=5
  verify (active) -> verified=true, active=true

回滚验证:
  rollback --to v001-dragon -> active=v001-dragon, verify -> verified=true
  rollback --to v002-building -> active=v002-building, verify -> verified=true
```

两个版本通过 `minetiles publish` 写入不可变目录：

```text
<project>/data/published/releases/v001-dragon/
<project>/data/published/releases/v002-building/
<project>/data/published/active/tileset.json
```

`active/tileset.json` 的内容 URI 被重写为 `../releases/<release-id>/...`：

```text
root content:  ../releases/v001-dragon/dragon_low.b3dm
child content: ../releases/v001-dragon/dragon_medium.b3dm
```

`v002-building` 的根 tileset 包含外部 tileset `city/tileset.json`，重写后仍能通过活动入口校验并加载子瓦片。

### 真实数据发现并修复的兼容性问题

校验 Cesium 官方 `TilesetWithDiscreteLOD` 时，`dragon_high.b3dm` 最初被误判失败：

```text
GLB byteLength mismatch: header=4474956, region=4474960
```

该 B3DM 在 GLB 载荷后包含 **4 字节零填充** 以满足 8 字节对齐，文件本身是合法的。校验器已修复为：

- B3DM 内嵌 GLB 允许末尾 0–7 字节的零填充；
- 超过 7 字节、非零填充仍然拒绝；
- 独立 `.glb` 文件仍要求 GLB `byteLength` 与文件长度严格相等。

已补充对应单元测试，测试总数从 59 增至 61，全部通过：

```text
61 passed
```

### 截图

截图由实际运行的 CesiumJS 1.121 页面通过 MineTiles 稳定入口 `/minetiles/active/tileset.json` 加载后截取；两个版本分别位于同一项目的两个不可变 release。截图时先用 `minetiles rollback` 将 `active` 切到 `v001-dragon` 并刷新页面截取第一张，再切到 `v002-building` 刷新页面截取第二张（刷新时仍请求同一个稳定入口 URL，不直接请求 releases 目录）：

![Cesium 加载 v001-dragon](cesium-v001-dragon.png)

![Cesium 加载 v002-building](cesium-v002-building.png)

并排对比：

![Cesium 加载两个 MineTiles 版本](cesium-two-releases.png)

截图中的环境说明：

- 静态服务器使用 Python `http.server` 模拟 `root /srv` 目录布局（`minetiles -> data/published`），**不是 Nginx**；本机没有 Nginx 可执行文件。
- CesiumJS 1.121.0 从 jsDelivr CDN 加载；底图为本地生成的经纬网纹理，没有使用 Cesium Ion token 或外部地图服务。
- `docs/validation/cesium-viewer.html` 是复现页面。将本目录作为静态根目录并建立 `minetiles` 链接到 `published` 目录后即可打开：

```bash
cd docs/validation
ln -s /path/to/project/data/published minetiles
python3 -m http.server 8765 --bind 127.0.0.1
# 浏览器打开 http://127.0.0.1:8765/cesium-viewer.html
```

---

## 2. 真实无人机航测影像验证

### 数据来源

- 数据集：[pierotofy/drone_dataset_brighton_beach](https://github.com/pierotofy/drone_dataset_brighton_beach)
- Commit：`9506a9bf09c9678b7d0b80b014af5b606c8a7255`（2022-12-13）
- 许可：BSD 2-Clause，Copyright (c) 2017, Piero Toffanin
- 数据：DJI 无人机航拍 JPEG，4000×2250，含 EXIF GPS；仓库共 18 张、约 62 MB
- 本次实际下载并验证：12 张完整影像（`DJI_0018`–`DJI_0023`、`DJI_0025`–`DJI_0030`），共 42,256,798 字节；由于验证环境外网速度限制，未下载剩余 6 张（`DJI_0024`、`DJI_0031`–`DJI_0035`）。12 张文件大小均与 GitHub 元数据一致，Pillow 校验图像完整，EXIF GPS 全部解析成功。

### 验证步骤与结果

为验证“局部补飞区域覆盖旧影像相机位置时排除旧影像”的逻辑，从已下载的真实影像中取最后 3 张 `DJI_0028`–`DJI_0030` 作为派生局部更新航次（**这是从同一次真实航拍中划分出的验证子集，不是另一次真实补飞**），并生成覆盖它们相机位置及邻近区域的 GeoJSON 多边形：

```text
lon: -91.99445 .. -91.99396
lat:  46.84216 .. 46.84264
```

1. 以 `brighton-baseline` 归档全部 12 张真实影像（baseline，无 `positions.csv`，全部依赖 EXIF GPS）。
2. 以 `brighton-update` 归档 3 张派生更新影像（update，带 GeoJSON 区域），拍摄时间晚于 baseline，以满足 catalog 的顺序规则。
3. 运行 `minetiles flights`、`minetiles plan`：

```text
flights: brighton-baseline (baseline, 12 photos), brighton-update (update, 3 photos)
plan: included=11, excluded=4
excluded (superseded_by=brighton-update):
  brighton-baseline / DJI_0027.JPG
  brighton-baseline / DJI_0028.JPG
  brighton-baseline / DJI_0029.JPG
  brighton-baseline / DJI_0030.JPG
included:
  brighton-baseline / DJI_0018–DJI_0023, DJI_0025, DJI_0026 (8 张区域外影像)
  brighton-update   / DJI_0028–DJI_0030 (3 张更新影像)
```

其中 `DJI_0027.JPG` 并不在派生更新子集中，但它的相机位置落入更新区域，因此也被正确判定为被 `brighton-update` 替代。

4. 调用 `catalog.materialize_effective_images` 生成 ODM 输入工作副本与 `effective-images.json`：

```text
staged_count = 11，manifest included_count = 11，excluded_count = 4
11 个暂存副本的 SHA-256 与对应下载源文件完全一致
```

5. 校验永久归档：

```text
data/imagery/flights/brighton-baseline/photos/  保留 12 张原始影像
data/imagery/flights/brighton-update/photos/    保留 3 张更新影像
15 张归档文件 SHA-256 均与原始下载文件一致（被排除的 4 张也没有被删除）
```

### 真实影像验证的边界

- 12 张真实影像已完整经过归档、EXIF GPS 解析、更新区域筛选、`plan` 和 ODM 输入暂存；但没有运行真实 ODM 摄影测量，因为本机没有 Docker/ODM，也没有生成真实无人机影像对应的 B3DM 成果。
- 若需要更贴近“矿山”场景且完整的真实数据集，可考虑 [Tongjiang Aerial](https://zenodo.org/records/18005521)（CC BY 4.0，四川通江活动石灰岩矿的四次 UAV 航测）。其最大 `detail.zip` 约 7.2 GB，最小 `panorama_1.zip` 约 638 MB，本次未下载。
- 要让 Cesium 展示真实矿区重建成果，仍需在带 Docker/ODM 的机器上执行一次 `minetiles build`，通过后再用同一发布/回滚流程切换。
