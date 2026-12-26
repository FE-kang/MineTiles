# 真实矿区航片 A/B 局部更新验证记录

验证日期：2026-12-26（UTC）。

本次验证用同一处真实露天采石场的两个真实航摄时相的倾斜/垂直航片，完整跑通 MineTiles 的“永久归档 → 局部更新筛选 → 全矿重建 → 校验 → 不可变发布 → 原子切换 → 回滚”流程，并在 CesiumJS 1.121 中从相同相机位姿对比 A、B 两个发布版本。此前用 Cesium 示例模型 dragon / building 做的验证与矿区地表更新无关，已从本文档及 `docs/validation/` 中移除（仅保留在 git 历史中）。

## 1. 数据来源与版本设计

| 数据 | 来源与许可 | 内容 | 拍摄时间（EXIF） | 地面分辨率 |
| --- | --- | --- | --- | --- |
| 2012 全矿底图 | Pix4D 公开示例数据集 `example_quarry.zip`（Pix4D 示例数据） | 127 张 Canon IXUS 220HS 航片，4000×3000，带 EXIF GPS 与 senseFly XMP | 2012-05-30 08:01–08:15 UTC | 全采场约 1 km 范围 |
| 2019 局部更新航次 | Pix4D 公开示例数据集 `example_quarry_2.0.zip`（Pix4D 示例数据） | 全量 347 张 SenseFly S.O.D.A. 航片；本验证取其中覆盖采坑局部变化区的 **35 张**作为一次局部补飞 | 2019-02-21 12:17–12:44 UTC | 与 2012 同一采石场、同一地理坐标系 |

**方法披露**：

- 两个时相是同一采石场的真实航片，不是合成图或无关模型。两时相之间采坑明显加深、台阶重排（2019 采坑更深、更陡，见下文高度差与截图）。
- **局部更新航次是从 2019 全量 347 张航片中按任务区抽出的 35 张子集**（索引 `40–43, 63–69, 83–90, 109–112, 266–271, 276–281`），不是另一次独立组织的补飞。全量 2019 航片保留在工作区 `.validation-data/quarry/extracted/` 中，未提交进 git。
- 因此 **B 版本**的准确含义是：A 版本 2012 全矿底图在更新区外保持不变，更新区内由这 35 张真实 2019 航片重建替换，并剔除落入更新区内的 20 张 2012 底图影像；不代表“2019 年对全矿重新完整测绘”。
- 更新区是 10 边形 GeoJSON 多边形（面积 56,028.9 m²，共享 ENU 范围 x∈[-275.0, 22.7]、y∈[-88.0, 132.5]），由 35 张 2019 航片相机 EXIF GPS 的凸包外扩 6 m 生成（`evidence/region-2019.geojson`）。`plan` 确认 35/35 张更新影像均位于区域内，且有 20 张 2012 底图影像相机中心落入区域内而被 `update-2019` 替代。

```text
A = v001：baseline-2012 全量 127 张 -> 127 张生效影像
B = v002：baseline-2012 保留 107 张 + update-2019 35 张 -> 142 张生效影像；20 张 2012 影像被 update-2019 替代
```

两版本共用同一 WGS84 局部 ENU 锚点（`lat=46.654676862281384, lon=6.5385778407966795`，2012 底图全部相机 EXIF GPS 均值），确保 A/B 瓦片位于同一地理原点与同一坐标系。

## 2. 重建与发布流程

本机无 Docker / CUDA GPU，无法运行官方 ODM 容器或 PatchMatch 稠密立体重建。本次使用仓库新增的本地 ODM 兼容启动器 `minetiles-local-odm`（`odm.mode = "local"`，由 `minetiles build` 自动调用）：

1. `minetiles build` 按 `plan` 结果把本次生效影像复制到一次性工作目录，并写入 `minetiles/context.json`（锚点、航次、更新区、生效影像映射）与 `minetiles/regions/update-2019.geojson`。
2. 本地启动器用 CPU `pycolmap` 分别对 2012 底图与 2019 更新航次做 SfM 稀疏重建，再用各自相机 EXIF WGS84 坐标对稀疏模型做 Umeyama 相似变换，统一配准到共享 ENU 锚点。
3. 由稀疏点云按 2 m 网格构建 2.5D 地形高度场；用各航次相机位姿把原始航片反投影到 0.5 m 纹理图集，生成带覆盖掩膜的纹理地表。
4. B 版本在更新区对 2019 高度/纹理与 2012 底图做距离驱动的平滑羽化融合（高度羽化 24 m、颜色羽化 18 m），并校验区域内及边界带覆盖率，不达标直接拒绝输出。
5. 将融合后的高度场与纹理切分为带内嵌 GLB 纹理的 B3DM 瓦片，输出根 `tileset.json`（含 ENU→ECEF 变换）。
6. `minetiles` 对输出做结构/校验和校验后，写入不可变 `releases/v001`、`releases/v002`，再通过同目录原子替换切换 `active/tileset.json`。

**实现边界（如实说明）**：本地启动器输出为 CPU SfM + 地理配准 2.5D 照片纹理地表（heightfield + 正射纹理），不是 CUDA PatchMatch 稠密 MVS 三角网，不包含垂直崖壁的独立几何面；在地形起伏处由高度场和照片纹理表达。本验证证明 MineTiles 的归档、筛选、整矿重建、融合、校验、不可变发布与回滚链路可在无 Docker 环境端到端运行，但不能替代生产环境官方 ODM/Obj2Tiles 的几何精度评估。

## 3. 构建与校验结果

构建配置（`evidence/validation-project.toml`）：`--resolution 1600 --grid-step 2.0 --tex-res 0.5 --tile-size 256 --blend-height 24 --blend-color 18 --max-features 4096`。

| 项目 | A = `v001` | B = `v002` |
| --- | --- | --- |
| 生效影像 | 127 张 2012 底图 | 142 张 = 107 张 2012 底图 + 35 张 2019 更新 |
| 2012 底图 SfM | 127/127 相机，127 有效影像配准 | 107/107 相机 |
| 更新航次 SfM | — | 35/35 相机 |
| EXIF 对齐 RMS（2012 / 2019） | 2.98 m / — | 3.03 m / 0.32 m |
| 网格 / 纹理图集 | 353×539 @ 2 m / 1402×2151 @ 0.5 m | 353×539 @ 2 m / 1402×2151 @ 0.5 m |
| 输出瓦片 | 15 个 B3DM + 根 `tileset.json` | 15 个 B3DM + 根 `tileset.json` |
| B3DM 总字节 | 5,196,608 | 5,206,576 |
| `validate_tileset` | valid=true, tile_count=16, b3dm_count=15 | valid=true, tile_count=16, b3dm_count=15 |
| 构建耗时（CPU） | 607.3 s | 561.6 s |

B 版本更新区融合与接缝指标（来自 `evidence/local-build-v002.json` 的 `compose.updates[0]`）：

| 指标 | 数值 | 说明 |
| --- | --- | --- |
| 更新区覆盖率 / 洞数 | 1.0000 / 0 | 区域 224,110 个纹理像素全部有数据 |
| 边界内带 / 外带覆盖率 | 1.0 / 1.0 | 接缝两侧无空洞、无塌陷缺口 |
| 高度差（区域内全部节点） | 中位 −8.73 m，p05 −47.26 m，最小 −53.22 m | 2019 采坑在更新区内明显更深 |
| 高度差（距边界 ≥24 m 内部） | 中位 −15.77 m，p05 −47.82 m | 不是只有颜色差异，而是真实地形变化 |
| 边界原始高度错位 p95 | 45.46 m | 直接硬拼时接缝处会出现约 45 m 的断崖 |
| 融合后边界最大相邻高差 | 7.32 m（原底图同处 7.33 m） | 融合后未超过原地形原有台阶步长 |
| 融合影响区最大相邻高差 | 10.30 m（原底图全区 10.46 m） | 未产生新的高度突变 |
| 边界原始颜色差 / 融合后接缝色差 | 62.33 / 7.90 | 融合后接缝色差低于底图相邻像素平均差 17.06 |
| 合并前后覆盖纹理像素 | 2,104,162 → 2,104,162 | 没有新增空洞，也没有裁掉更新区外任何数据 |

上述指标说明：更新区外保持 2012 底图不变；更新区内 2019 数据完整覆盖（无空洞）；高度与颜色在 24 m / 18 m 过渡带内平滑过渡，接缝处相邻高差与颜色差均不超过原地形/影像自身的正常变化水平。

## 4. Cesium 同机位 A/B 对比

使用 `quarry-viewer.html`（CesiumJS 1.121，关闭地球底图与天空，保留真实 3D Tiles 地形渲染），通过 URL 参数固定完全相同的相机位姿与红色更新区轮廓，分别加载：

- A：`/quarry/releases/v001/tileset.json`
- B：`/quarry/releases/v002/tileset.json`，以及稳定入口 `/quarry/active/tileset.json`

### 顶视总览（同机位）

![A/B 顶视对比](quarry-AB-top.jpg)

左 A（v001，2012 全矿底图）：红框内为 2012 年较浅、较宽的采坑台地；右 B（v002）：红框外与 A 完全同一份 2012 底图，红框内替换为 2019 年更深的采坑与重排台阶，边界处高度与颜色平滑衔接。

### 斜视总览（同机位）

![A/B 斜视对比](quarry-AB-oblique.jpg)

### 更新区近景（同机位）

![A/B 局部近景对比](quarry-AB-detail.jpg)

### A/B 像素差热力图（顶视同机位）

![A/B 差异热力图](quarry-AB-diff-top.jpg)

对同机位顶视截图做像素差统计（`evidence/cesium-ab-pixel-diff.json`）：

- 更新区轮廓内：66.5% 像素 RGB 平均绝对差 > 25/255，平均差 47.49；
- 更新区轮廓外：1.1% 像素差 > 25/255，平均差 5.14；残差主要集中在重建范围的多边形轮廓边缘以及 B 中移除 20 张底图影像后 SfM 的微小几何差异，未见块状错位、条带撕裂或地形塌陷。

### 原始单版本截图

- A：`quarry-A-v001-top.jpg`、`quarry-A-v001-oblique.jpg`、`quarry-A-v001-detail.jpg`
- B：`quarry-B-v002-top.jpg`、`quarry-B-v002-oblique.jpg`、`quarry-B-v002-detail.jpg`
- 回滚后用稳定入口加载 A：`quarry-A-active-after-rollback.jpg`

## 5. 校验、原子切换与回滚证据

完整命令输出保存在 `evidence/`：

| 文件 | 内容 |
| --- | --- |
| `evidence/plan-A.json` | A 版本筛选：included 127（baseline-2012），excluded 0 |
| `evidence/plan-B.json` | B 版本筛选：included 142（107 baseline-2012 + 35 update-2019），excluded 20（baseline-2012，`superseded_by=update-2019`） |
| `evidence/local-build-v001.json` / `local-build-v002.json` | 两次本地重建完整摘要：航次配准、覆盖率、接缝与高度指标、瓦片与校验结果 |
| `evidence/release-v001.json` / `release-v002.json` | 两次不可变发布清单与文件 SHA-256 |
| `evidence/verify-v001.json` / `verify-v002.json` / `verify-active-v002.json` | `minetiles verify` 全部 `verified=true`，各 17 个发布文件校验通过 |
| `evidence/rollback-to-v001.json`、`verify-active-after-rollback-v001.json`、`quarry-A-active-after-rollback.jpg` | `rollback --to v001` 后 `active` 指向 v001，校验通过，稳定入口在 Cesium 中显示 A |
| `evidence/rollback-to-v002.json`、`verify-active-after-reactivate-v002.json`、`state-final.json` | 重新切回 v002，最终 active=v002，校验通过 |
| `evidence/verify-v001-after-rollbacks.json` | 多次切换后 v001 仍完整、未被修改 |
| `evidence/status-*.json` / `releases-*.json` | 运行状态与版本列表 |

最终 `state.json` 历史记录：

1. `publish → v001`（2026-12-26T03:29:57Z）
2. `publish → v002`（from v001，2026-12-26T03:41:22Z）
3. `rollback → v001`（from v002，2026-12-26T03:43:05Z）
4. `rollback → v002`（from v001，2026-12-26T03:43:26Z）

`v001` 与 `v002` 为两个独立不可变目录，回滚只原子替换 `active/tileset.json` 及元数据，不修改任何已发布 B3DM 文件。

## 6. 复现步骤

工作数据位于仓库根目录 `.validation-data/`（已加入 `.gitignore`，不提交大体积航片和模型）：

```bash
# 1) 安装本地重建可选依赖（CPU）
uv pip install --python .venv/bin/python -e '.[dev,local]'

# 2) 准备验证项目（示例路径）
cd .validation-data/validation-project

# 3) 归档 2012 全矿底图并构建/发布 A
../../.venv/bin/minetiles archive-add \
  --images ../quarry2013/images --flight baseline-2012 --kind baseline \
  --captured-at 2012-05-30T08:15:00Z
../../.venv/bin/minetiles plan
../../.venv/bin/minetiles build --label v001

# 4) 归档 2019 局部更新航次并构建/发布 B
../../.venv/bin/minetiles archive-add \
  --images ../update-flight-2019/images --flight update-2019 --kind update \
  --captured-at 2019-02-21T12:45:00Z --region ../region-2019.geojson
../../.venv/bin/minetiles plan
../../.venv/bin/minetiles build --label v002

# 5) 校验与回滚
../../.venv/bin/minetiles verify v001
../../.venv/bin/minetiles verify v002
../../.venv/bin/minetiles verify
../../.venv/bin/minetiles rollback --to v001
../../.venv/bin/minetiles verify
../../.venv/bin/minetiles rollback --to v002
```

Cesium 复现：将 `docs/validation/quarry-viewer.html`、`evidence/region-2019.geojson` 与验证项目的 `data/published` 放在同一静态服务器目录下（例如把 `published` 链接为 `quarry/`），打开页面并通过 `url`、`region`、`label`、`note` 及相机参数（`lon/lat/alt/heading/pitch/range`）指定版本与视角；`docs/validation/quarry-AB-*.jpg` 即由该页面在 Chromium + CesiumJS 1.121 中实际加载截图生成。
