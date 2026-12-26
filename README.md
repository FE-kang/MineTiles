# MineTiles

MineTiles 是面向露天矿山的**全矿重建、版本化发布与回滚工具链**。它永久保留全矿底图航片和每次局部补飞的原始影像；需要更新时，按局部补飞区域筛选出互不冲突的最新影像，重新构建**整个矿山**的 B3DM 3D Tiles，完成结构与校验和校验后保存为不可变版本，再原子切换 Nginx 对外的稳定入口 `active/tileset.json`。

核心原则：

- **原始数据只增不改**：底图和每次局部补飞的原始影像都归档在 `imagery/flights/`，筛选只影响工作副本。
- **整矿重建，不原地改瓦片**：每次发布都是完整的新版本，已在使用的旧版本文件不被修改。
- **先校验再切换**：B3DM 头、内嵌 GLB、引用完整性、路径越界、校验和、文件集合和重写后的活动入口全部通过后才切换。
- **失败不污染线上**：构建、校验或发布在切换前失败时，`active/` 保持原版本。
- **可回滚、可审计**：每个版本有 `release.json`、SHA-256 文件清单和来源清单；每次构建有 `run.json` 与分阶段日志。

## 处理流程

```text
原始航片（全矿底图 + 局部补飞）
  -> 永久归档 imagery/flights/<flight>/photos/
  -> 根据补飞区域选出当前有效影像（旧的重叠影像仅从本次重建输入中排除）
  -> 复制到一次性工作目录 data/work/<run-id>/datasets/mine/images/
  -> OpenDroneMap（ODM：摄影测量 + --3d-tiles / Obj2Tiles）
  -> 校验 tileset.json、外部 tileset、B3DM、内嵌 GLB
  -> 复制到暂存目录，生成 release.json 与 SHA-256 清单
  -> 原子重命名为 data/published/releases/<release-id>/
  -> 原子切换 data/published/active/tileset.json
  -> Nginx 对外提供稳定入口 /minetiles/active/tileset.json
```

默认 Nginx URL 约定（`root /srv`，发布的 `published` 目录对应 `/srv/minetiles`）：

```text
/minetiles/active/tileset.json                        稳定入口，始终指向最新生效版本
/minetiles/releases/v001-20260101T120000Z/tileset.json  不可变版本自己的入口
/minetiles/releases/v001-20260101T120000Z/model.b3dm     不可变瓦片资源
```

`active/tileset.json` 中的内容 URI 会被重写为 `../releases/<release-id>/...`。因此即使浏览器在加载过程中另一次发布切换了 `active`，它已经取得的根 tileset 仍只会访问原来那个不可变版本。

## 安装

需要 Python 3.11+。默认的 ODM 模式还需要 Docker；或把 `odm.mode` 改为 `local` 使用本机 ODM 启动器。Pillow 用于读取航片 EXIF GPS。仓库自带一个无 Docker 的本地 ODM 兼容启动器 `minetiles-local-odm`（CPU pycolmap SfM + 地理配准 2.5D 照片纹理地表 + B3DM 瓦片导出），需要安装可选依赖 `.[local]`：

```bash
uv pip install --python .venv/bin/python -e '.[dev,local]'
.venv/bin/minetiles-local-odm --help
```

使用 `uv`（推荐）：

```bash
uv venv
uv pip install --python .venv/bin/python -e '.[dev]'
.venv/bin/minetiles --help
```

或使用标准虚拟环境：

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e '.[dev]'
minetiles --help
```

运行测试：

```bash
.venv/bin/python -m pytest -q
```

## 快速开始

### 1. 初始化

```bash
.venv/bin/minetiles init --config minetiles.toml
# 或 scripts/init.sh
```

会生成 TOML 配置并创建 `data/imagery`、`data/work`、`data/runs`、`data/published/{releases,active}`。配置示例见 `minetiles.example.toml`。`--config` 可放在子命令前或后，默认读取当前目录的 `minetiles.toml`。

### 2. 归档全矿底图

```bash
.venv/bin/minetiles archive-add \
  --kind baseline --flight baseline-2026-01 \
  --captured-at 2026-01-15T02:00:00Z \
  --images /srv/raw/base-flight/
```

底图可带 EXIF GPS，也可以在影像根目录放 `positions.csv`：

```csv
filename,latitude,longitude
DJI_0001.JPG,31.1500,121.1500
sub/DJI_0002.JPG,31.1510,121.1510
```

`filename` 可写相对影像根目录的路径，也可只写唯一文件名。

### 3. 归档局部补飞

局部补飞需要提供覆盖本次补飞影像的 GeoJSON 区域（WGS84 经纬度多边形，支持 Polygon、MultiPolygon、Feature、FeatureCollection 及内环），且 `--captured-at` 必须晚于已归档的所有航次：

```bash
.venv/bin/minetiles archive-add \
  --kind update --flight update-2026-02-south \
  --captured-at 2026-02-20T03:00:00Z \
  --region regions/south-pit.geojson \
  --images /srv/raw/south-reflight/
```

区域示例：

```json
{
  "type": "Polygon",
  "coordinates": [[[121.10, 31.10], [121.20, 31.10], [121.20, 31.20], [121.10, 31.20], [121.10, 31.10]]]
}
```

### 4. 检查本次生效影像

```bash
.venv/bin/minetiles flights
.venv/bin/minetiles plan
```

`plan` 输出 `included`、`excluded` 和每个被替代影像的 `superseded_by`，但不改动任何文件。应在运行耗时的 ODM 前先确认。

### 5. 整矿重建并发布

```bash
.venv/bin/minetiles build --config minetiles.toml
# 或 scripts/build.sh --config /opt/minetiles/minetiles.toml
```

默认流程：准备生效影像 -> 调用 ODM -> 校验 -> 发布并切换。只构建校验、不发布：

```bash
.venv/bin/minetiles build --no-publish
```

向 ODM 追加参数（每个 token 一个 `--arg`；含 `-` 的值请用 `--arg=--xxx` 形式）：

```bash
.venv/bin/minetiles build --arg=--fast-orthophoto --arg=--skip-3dmodel
```

### 6. 查看任务状态与日志

```bash
.venv/bin/minetiles status
.venv/bin/minetiles status --run <run-id>
.venv/bin/minetiles logs <run-id> --stage odm
.venv/bin/minetiles logs <run-id> --stage validate
.venv/bin/minetiles logs <run-id> --stage publish
```

`run.json` 记录 `running/succeeded/failed`、当前阶段、各阶段耗时、错误、ODM 命令和结果；ODM 原始 stdout/stderr 在 `logs/odm.log`。

## 影像归档与“最新影像生效”规则

目录结构：

```text
data/imagery/
  catalog.json
  flights/<flight-id>/
    photos/...              原始影像的永久副本（不删除）
    positions.csv           可选：filename,latitude,longitude
    region.geojson          局部补飞才有：该航次声明覆盖的区域
data/work/<run-id>/
  effective-images.json     本次重建包含/排除了哪些影像
  datasets/mine/images/     本次 ODM 输入（复制的临时工作副本，可删除）
data/runs/<run-id>/
  run.json
  logs/odm.log, validate.log, publish.log
data/published/
  releases/<release-id>/
    tileset.json, model.b3dm, ...
    provenance/source-manifest.json
    release.json
  active/tileset.json       原子替换的稳定入口
  active/release.json       当前生效的 release id
  state.json                当前/上一次生效版本与操作历史
  .lock                     进程互斥锁
```

筛选规则（`catalog.py`）：

1. 每个归档航次按拍摄时间（`captured_at`，UTC）从早到晚排列。
2. 没有局部补飞时，底图影像全部进入工作副本，不要求位置。
3. 一旦存在局部补飞，所有影像都必须能取得 GPS：优先 `positions.csv`，否则读取 EXIF GPS；缺失则报错并列出示例文件。
4. 局部补飞航次的每张影像必须位于自身声明的 `region.geojson` 内，否则报错（防止把区域外影像误纳入本次更新）。
5. 某张旧影像的相机位置如果落入后续某个更新区域，则被**时间上最晚的那个**覆盖它的更新替代，从本次重建输入中排除；否则保留。
6. 被排除的只是工作副本中的影像，原始归档文件始终保留。之后新增局部补飞、修改区域或重新运行 `build` 时，都会按完整归档重新计算有效集。

**重要边界**：这里按“相机位置点是否落入补飞区域”判断替代关系。补飞区域应适当外扩，覆盖新旧影像的重叠范围，而不只是变化地物的边界；否则区域外仍可能同时保留旧、新影像。请先用 `plan` 检查，再执行重建。

## 命令参考

| 命令 | 作用 |
| --- | --- |
| `init [--config FILE]` | 生成默认配置和运行目录。 |
| `archive-add --images DIR --flight ID --kind baseline\|update [--captured-at ISO] [--region GEOJSON]` | 把一次航次的全部受支持影像和 `positions.csv` 复制进永久归档并登记。不允许重复 flight id；只允许一个 baseline；update 必须晚于所有已有航次且带 region。 |
| `flights` | 列出已归档航次。 |
| `plan` | 输出本次整矿重建的 `included` / `excluded` 影像集合，不落盘。 |
| `build [--no-publish] [--label ID] [--arg=ARG]...` | 用归档中的有效影像整矿重建；默认校验通过后发布。 |
| `reconstruct --images DIR [--publish] [--label ID] [--arg=ARG]...` | 不经归档目录，直接对单个目录做一次独立 ODM 重建；仅在校验成功后按 `--publish` 发布。 |
| `publish --tileset FILE [--label ID] [--source-manifest JSON]` | 校验、复制、生成清单、封存并原子激活一个已有的 B3DM tileset 目录。 |
| `validate --tileset FILE [--boundary DIR]` | 只校验 tileset 及其引用的 B3DM/GLB 和外部 tileset。 |
| `list` | 列出已发布版本、校验统计、来源类型以及当前 `active` 标记。 |
| `rollback [--to RELEASE]` | 校验目标版本完整性后原子切回；不指定 `--to` 时使用 `state.json` 中记录的 previous release。 |
| `verify [RELEASE]` | 重新校验版本文件集合、SHA-256、大小和 tileset；省略 release 时校验当前活动版本。 |
| `prune --keep N` | 删除最旧的非保护版本；始终保护最新 N 个、当前 active 和 previous release。 |
| `status [--run RUN_ID] [--limit N]` | 查看近期任务/指定任务状态，以及当前 active release。 |
| `logs RUN_ID [--stage NAME]` | 输出指定阶段日志，默认 `odm`。 |

所有写操作（归档、构建、发布、回滚、清理、校验）由 `published/.lock` 串行化。默认 `lock.timeout_seconds = 0`，遇到另一个进程占用会立即报错；可调大等待时间。整矿 ODM 运行期间锁会被持有，以免归档或发布并发改变状态。

## ODM 集成

`build` 会创建一次性项目目录，把有效影像复制到 `<work>/<run-id>/datasets/<project>/images/`，然后调用：

Docker 模式（默认）：

```text
docker run --rm [-v ...] [--user UID:GID] \
  -v <work>/<run-id>/datasets:/datasets \
  <odm.docker_image> \
  --project-path /datasets <project_name> --3d-tiles [odm.extra_args...] [CLI --arg...]
```

本地模式（`odm.mode = "local"`）：

```text
<odm.local_executable> --project-path <work>/<run-id>/datasets <project_name> --3d-tiles [extra_args...]
```

### 本地 ODM 兼容启动器（`minetiles-local-odm`）

当 `odm.mode = "local"` 且 `odm.local_executable = "minetiles-local-odm"` 时，`minetiles build` 会在一次性工作目录中写入 `<datasets>/<project>/minetiles/context.json` 与 `minetiles/regions/<flight>.geojson`，告诉启动器本次生效影像属于哪个底图/局部更新航次、更新区多边形和统一 ENU 锚点（底图相机 EXIF GPS 均值）。启动器也兼容没有 `context.json` 的普通单目录输入，此时把目录内影像当作一个底图航次。

启动器流程：按航次用 pycolmap 做 CPU 稀疏 SfM → 用 EXIF WGS84 相机 GPS 做 Umeyama 相似变换，统一配准到共享 ENU 锚点 → 由稀疏点云构建 2 m 网格 2.5D 高度场 → 反投影航片生成 0.5 m 纹理图集 → 对更新区按距离羽化融合高度（默认 24 m）与颜色（默认 18 m）→ 输出内嵌 GLB 纹理的 B3DM 瓦片与根 `tileset.json`（含 ENU→ECEF 变换）。若更新区或边界带纹理覆盖不足，启动器直接失败，不输出塌陷补丁。

可调参数（写在 `odm.extra_args` 或 `minetiles build --arg ...`）：`--resolution`（SfM 缩放后长边像素，默认 1600）、`--grid-step`（高度网格间距 m，默认 2.0）、`--tex-res`（纹理分辨率 m，默认 0.5）、`--tile-size`（瓦片边长 m，默认 256）、`--blend-height` / `--blend-color`（更新区羽化距离 m）、`--erosion-m`（裁掉噪声边缘宽度 m）、`--max-features`、`--threads`、`--coverage-threshold`、`--sequential-threshold`。每次运行还会输出 `odm_preview/composed_ortho.jpg` 与 `local-build.json`（含配准误差、覆盖率、接缝色差与高差指标）。

**边界**：它是无 GPU 环境下的轻量 ODM 兼容实现，不是官方 ODM 容器或 CUDA PatchMatch 稠密 MVS；输出为 2.5D 照片纹理高度地表，不包含垂直崖壁独立几何面。生产环境需要官方 ODM / Obj2Tiles 的几何成果时，把 `odm.mode` 设为 `docker` 即可，归档/筛选/校验/版本与回滚逻辑不变。

要点：

- 镜像/版本由 `odm.docker_image` 配置。生产环境建议固定 ODM 版本或镜像 digest，而不是长期使用 `latest`。
- `extra_args` 和 CLI `--arg` 会附加在 `--3d-tiles` 之后；`odm.timeout_seconds` 可限制单次 ODM 运行时间（0 为不限时）。
- 容器以 root 运行时生成的输出可能属主为 root；若宿主机后续清理需要非 root 权限，可设置 `docker_user`，但请先确认你的 ODM 镜像支持任意 UID。
- 输出发现依次检查 `odm_3dtiles/`、`odm_3d_tiles/`、`odm_tiles/`、`3d_tiles/`、`3d-tiles/` 下的根或 `model/tileset.json`；都未命中时，如果项目目录下只有一个 `tileset.json` 则采用它，否则报“不明确/未生成”，不会猜测。
- ODM 失败、超时、无输出、输出不合法都会使本次 run 失败并保留日志；不会改动 `active`。
- ODM 及 Obj2Tiles 通常是 AGPL-3.0 许可，使用和对外提供服务前请自行确认许可义务。

## 发布、校验和回滚语义

### 校验内容

`tileset.validate_tileset` 接受根文件名为 `tileset.json` 的 tileset，并检查：

- `asset.version` 为 `1.0` 或 `1.1`，存在 `root`；
- 每层 tile 有合法的 `boundingVolume`（`box` 12 个数、`region` 6 个数或 `sphere` 4 个数）、非负 `geometricError` 和合法 `transform`（如存在）；
- 所有内容 URI 都是本地相对路径，不允许 `..` 越出边界、绝对路径、反斜杠、URL scheme/query/fragment；
- 被引用的文件存在；外部 `.json` tileset 递归校验并拒绝循环引用；
- B3DM 文件：`b3dm` magic、version 1、28 字节头、声明 `byteLength` 等于实际大小、四个表长度不越界、存在 GLB 载荷；内嵌 GLB 校验 `glTF` v2 头、长度、首块为合法 JSON chunk；
- 独立 `.glb` 也做 GLB 2.0 头/JSON chunk 校验；其他允许的内容类型只检查存在与大小；
- **必须至少有一个被引用的 B3DM**（只有 GLB 的 tileset 会被拒绝）；
- **拒绝 `implicitTiling`**：当前活动入口重写只支持显式树和外部 tileset 文档。

### 版本与文件清单

发布时先校验源目录，再复制到 `releases/.staging-<id>-<随机>/`，在副本上重新校验，计算每个文件的 SHA-256 与大小（不包含 `release.json` 自身），写入 `release.json`，最后把整个目录原子重命名为 `releases/<release-id>/`。随后：

1. 读取 `releases/<id>/tileset.json`，把所有根文档内容 URI 重写为 `../releases/<id>/<原 URI>`；
2. 在 `published/.activate-<随机>/tileset.json` 预检重写后的入口（边界为 `published`）；
3. 用同目录临时文件 + `os.replace` 原子替换 `active/tileset.json`；
4. 原子更新 `active/release.json` 和 `state.json`（含 previous 与最近 100 条历史）。

`release.json` 记录：

```json
{
  "schema_version": 1,
  "release_id": "v001-20260101T120000Z",
  "published_at": "...",
  "tileset": "tileset.json",
  "source": {"kind": "catalog-effective-images", "manifest": "provenance/source-manifest.json"},
  "validation": {"valid": true, "b3dm_count": 1234, "...": "..."},
  "files": [{"path": "tileset.json", "size": 1234, "sha256": "..."}]
}
```

`source` 为 `null` 表示通过 `publish --source-manifest` 独立发布且未提供来源；`build` / `reconstruct --publish` 会自动把本次航次、生效/排除影像或直接影像清单写入 `provenance/source-manifest.json`，并将其纳入校验和。

`verify` 会检查：清单路径安全且不重复、实际文件集合与清单完全一致（缺失或多出文件都报错）、文件大小和 SHA-256 一致、tileset 再次通过校验。`rollback` 默认先完整执行这些检查，再切换；因此被篡改的旧版本不会被切回线上。

### 回滚与清理

```bash
.venv/bin/minetiles rollback                 # 切回 state.json 记录的 previous
.venv/bin/minetiles rollback --to v001-...   # 切到指定历史版本
.venv/bin/minetiles verify                   # 校验当前活动版本
.venv/bin/minetiles verify v001-...
.venv/bin/minetiles prune --keep 5           # 保留最新 5 个 + 保护 active/previous
```

- 回滚只替换 `active/` 入口，不修改 `releases/` 中任何版本。
- 第一次发布没有 previous，未指定 `--to` 的回滚会报错且不改动任何状态。
- `prune` 不会删除 active、previous，也不会删除最新 `--keep` 个版本；它只删除确定是 release 的目录。
- 如果进程在复制/校验阶段异常退出，最多留下 `releases/.staging-*` 隐藏暂存目录；不会留下半个正式版本，也不会切换 active。Nginx 配置拒绝访问所有点文件目录。

## Nginx 部署

示例配置见 `deploy/nginx.conf.example`。把 `published` 目录同步/挂载到 Web 服务器的 `/srv/minetiles`（或者修改配置中的 `root`），然后：

```bash
sudo cp deploy/nginx.conf.example /etc/nginx/conf.d/minetiles.conf
# 修改 server_name、root、TLS 等
sudo nginx -t && sudo systemctl reload nginx
```

缓存策略：

- `/minetiles/active/tileset.json` 和 `active/` 其他文件：`Cache-Control: no-store, max-age=0`，确保发布或回滚立即生效；
- `/minetiles/releases/`：`Cache-Control: public, max-age=31536000, immutable`，版本 URL 对应内容永不变化；
- 只允许 `GET`/`HEAD`；拒绝点文件（`.lock`、`.staging-*`、`.activate-*`）以及 `/minetiles/` 下未明确开放的路径（如 `state.json`）；
- `add_header ... always` 保证错误响应也带安全/CORS 头；`json` 为 `application/json`，`b3dm`、`pnts` 等为 `application/octet-stream`。

示例为 HTTP 明文监听，用于放在 TLS 反向代理之后或内网；公网暴露前请自行启用 HTTPS。

## 定时重建（systemd）

`deploy/minetiles-build.service` 和 `deploy/minetiles-build.timer` 给出每天 02:00（带 15 分钟随机延迟）自动运行 `scripts/build.sh` 的示例。部署到 `/opt/minetiles` 并准备好专用用户 `minetiles`、配置 `minetiles.toml` 后：

```bash
sudo cp deploy/minetiles-build.service deploy/minetiles-build.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now minetiles-build.timer
systemctl list-timers minetiles-build.timer
```

服务以 `Type=oneshot` 运行，失败返回非零；不会切换 active。可用 `journalctl -u minetiles-build.service`、`minetiles status` 和 `data/runs/<run-id>/logs/` 排查。`scripts/build.sh`、`scripts/publish.sh`、`scripts/rollback.sh`、`scripts/init.sh` 都是正式入口脚本，也会在 `.venv` 中优先使用本地安装的 `minetiles`。

## 验证范围与已知边界

- 本仓库的自动化测试（`tests/`）覆盖配置/归档、GeoJSON 区域、EXIF/CSV GPS、更新筛选、B3DM/GLB/外部 tileset 校验、不可变发布与篡改检测、原子切换语义、回滚、清理、run 状态与日志、ODM 命令构造与失败处理、CLI 端到端流程。测试中的 ODM 由 **fake runner** 模拟，不调用真实 Docker/ODM。
- 真实数据验证记录见 [`docs/validation/README.md`](docs/validation/README.md) 与 [`docs/validation/quarry-AB-top.jpg`](docs/validation/quarry-AB-top.jpg)：使用 Pix4D Eclepens 采石场 2012 与 2019 两个真实时相航片，在同一地理区域上由本地 ODM 兼容启动器完整重建并发布 **A = 2012 全矿底图（v001，127 张）** 与 **B = 同一 2012 底图在更新区外保持不变 + 更新区内替换为 2019 局部更新航次（v002，107 张底图 + 35 张 2019 更新影像，替代 20 张底图影像）**，在 CesiumJS 1.121 中以完全相同相机位姿加载对比，并完成 `verify`、`rollback` 与恢复切换。2019 更新航次是 2019 全量 347 张航片中的任务区 35 张子集（已在验证文档中明确披露）。本地重建结果为 CPU SfM + 2.5D 照片纹理地表，不是 CUDA PatchMatch 稠密 MVS 三角网。
- 当前交付环境没有 Docker、GPU/CUDA、官方 ODM、Obj2Tiles 和 Nginx，因此**官方 ODM 容器、Obj2Tiles 真实输出兼容性和 `nginx -t` 尚未在本机执行**；本地启动器的 B3DM/GLB 结构已由 MineTiles 校验器与 Cesium 实际加载验证。上述验证中的 Cesium 静态服务由 Python `http.server` 模拟 `/minetiles/` 目录映射，首次上线前请在目标机器执行一个真实构建并运行 `minetiles verify` 与 `nginx -t`。
- 校验是结构与完整性校验，不评估重建几何精度、正射/纹理质量、地理配准误差或视觉空洞；这些仍需人工检查成果。
- 有效影像替代以相机位置点与补飞区域的关系为准，不会计算相机视场 footprint 或影像重叠网格；补飞区域应外扩覆盖重叠区，并先用 `plan` 确认。
- 发布采用单机文件锁和 POSIX 原子 rename；不支持多个主机同时写同一 `published` 目录。Web 服务器与构建机分开时，需要用你选择的同步方式把**完整**的 `releases/` 和更新后的 `active/` 同步过去，并保持相对目录结构。
- 不提供删除归档航次或原始影像的命令，这是为了防止误删原始数据；如确需清理原始数据，请在停机备份后人工处理。
- 项目自有代码的许可证由项目所有者决定；ODM、Obj2Tiles 等第三方软件适用其各自许可证（可能包含 AGPL-3.0 义务）。
