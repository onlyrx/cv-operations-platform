# CV运营管理平台

面向 CV 视频运营场景的模型与数据管理中台。前端使用 React、TypeScript、Vite 和 React Flow，后端使用 FastAPI 与 SQLite；已接通视频拉流、真实截帧、数据集版本、模型推理、评测门禁、工作流执行、训练编排、Kubernetes 部署、事件闭环、RBAC、MFA、OIDC、审计、搜索和通知。

作者与维护者：故海鱼光（微信公众号：故海鱼光）。平台左侧导航底部提供可交互作者标识，点击可复制公众号名称。完整署名见 `AUTHORS.md`。

本项目采用 Apache-2.0 许可证。源码仓库不包含模型权重、数据集、视频、用户上传内容、运行数据库、密钥或生产验收证据；第三方组件及外部模型仍受各自许可证约束，详见 `THIRD_PARTY_NOTICES.md`。

## 本机一键体验（空数据）

Windows 双击 `start-local.cmd`，macOS/Linux 运行 `./start-local.sh`。脚本使用 `compose.local.yaml` 创建独立的空 Docker 命名卷，不读取源码目录或其他部署中的数据库、模型、录像和日志。

- 地址：`http://127.0.0.1:8088/`
- 默认账号：`admin`
- 临时密码：`123`
- 首次登录：必须修改为至少 10 个字符的新密码，之后才可进入平台

该账号拥有管理员权限，可在“系统管理”中修改平台名称、标识及其他平台配置。`admin/123` 仅在只绑定本机回环地址的体验 Compose 中启用；普通部署不能使用这个短密码。

## 快速启动

环境要求：Node.js 20+、Python 3.10+。首次启动先生成本地安全配置，再安装依赖：

```bash
python -m server.init_env
npm ci
python -m pip install -r requirements.txt
npm run dev:api
```

新开一个终端运行：

```bash
npm run dev
```

打开 `http://127.0.0.1:5173/`。管理员邮箱默认为 `admin@cvops.local`，密码由初始化命令随机生成并只在终端显示一次。平台没有生产通用默认密码；已有 `.env` 时初始化命令会拒绝覆盖。

也可以使用 Docker Compose 启动空库环境：

```bash
python -m server.init_env
docker compose up --build -d
```

默认访问 `http://127.0.0.1:8088/`。平台数据保存在 Docker 命名卷中，不会读取源码目录现有的 `server/data`。

## 一键发布开源仓库

先在 GitHub 或 Gitee 创建一个空仓库，然后 Windows 双击 `publish-open-source.cmd`，macOS/Linux 运行 `./scripts/publish-open-source.sh`。输入仓库 HTTPS 或 SSH 地址后，脚本会自动初始化 Git（ZIP 解压目录也支持）、执行发布边界检查、创建提交并推送 `main` 分支。

发布脚本不会上传被 `.gitignore` 排除的数据库、密钥、模型、视频、数据集、上传文件、运行日志或构建缓存。远程平台的登录或 SSH 凭据仍由本机 Git 凭据管理器负责。

本机长期运行可安装 Windows 登录自启动任务。任务会同时守护 API 与生产预览服务，
进程异常退出后每分钟自动重启：

```powershell
.\deploy\platform\install-autostart.ps1
```

安装后使用 `http://127.0.0.1:4178/`。移除自启动任务运行
`.\deploy\platform\uninstall-autostart.ps1`。

## 生产构建

```bash
npm run build
npm run preview
```

`npm run build` 生成 `dist/`。手工部署时需要分别运行 FastAPI 与静态 Web 服务，并将 `/api` 和 `/captures` 反向代理到 API；`compose.yaml` 已提供完整参考配置。公网部署必须启用 HTTPS、设置 `CVOPS_COOKIE_SECURE=true`，并把主密钥放入 Secret Manager。

## 核心模块

1. 运营总览：视频、事件、模型、工作流、资源与告警摘要。
2. 视频资源：点位管理、真实流启动/停止、快照、重连状态与算法绑定。
3. 视频截帧：定时、事件、运动、场景变化、目标检测等策略；支持 FPS、时间窗、去重、模糊过滤、试运行、视频上传抽帧和发布版本。
4. 数据中心：候选池、数据集版本、样本预览、质量检查、归档及标注任务回流。
5. 模型中心：CV 小模型、传统机器学习、大语言模型、多模态模型和 Embedding；支持模型文件/URI、模型卡、版本、在线推理、生命周期与发布审批。
6. 训练中心：训练任务、资源配置、Argo Workflow 提交、指标同步和产物登记。
7. 工作流：可视化编排、校验、不可变版本、回滚、真实试运行和节点级追踪。
8. 部署中心：外部已有 HTTP、Triton、vLLM 或 OpenAI 兼容服务统一到模型中心登记；本地模型或工作流可先保存不可执行的离线上线计划。只有显式选择已连通 Kubernetes 编排器后才能保存托管部署计划，且保存不会创建集群资源，必须在部署详情再次确认并启动；启动成功后才开放探针、扩缩容、灰度、转正和回滚。
9. 事件中心：证据查看、确认、误报、值班排班、交接报表、受控派单、责任人接单、重新派单和处置闭环。
10. 评测中心：数据集评测、CV/语言/多模态指标、A/B 对比、门禁和报告。
11. 资源中心：GPU、存储、调用量、成本和告警。
12. 系统管理：用户、项目隔离、访问策略、密钥、审计、连接器、OIDC 和系统参数。

## 工作流节点

工作流按输入、视频处理、模型、逻辑、AI 编排和输出分组，主要节点包括：

- 输入：实时视频流、视频文件、图片、数据集、Webhook、定时触发。
- 视频处理：解码、截帧、ROI、缩放、增强、跟踪、质量过滤。
- CV/小模型：检测、分类、分割、OCR、姿态、向量化和传统机器学习。
- 大模型：LLM、视觉语言模型、多模态理解、Embedding、Rerank。
- 逻辑：阈值、条件、聚合、去重、时间窗、规则引擎、人工复核。
- 输出：事件、数据集候选池、消息通知、Webhook、对象存储和检索库。

## 外部接入

在“系统管理 → 密钥管理”创建密钥，再在“接入配置”引用 `secret://命名空间/名称`。平台不会通过 API 回显明文密钥。

GB28181 是例外：在“视频资源 → 国标平台 → 添加国标平台”直接填写 SIP 密码和网关凭据，平台会自动加密保存，不需要业务人员手工创建 `secret://` 引用。国内常见内网 WVP/ZLMediaKit 默认选择“无需鉴权”；只有网关明确开启接口认证时，才选择 Bearer、HTTP Basic 或 URL 参数，并填写网关实际提供的凭据。

外部告警通知同样面向业务人员直接配置：在“系统管理 → 通知渠道”粘贴企业微信、钉钉、飞书群机器人的完整 Webhook 地址，或填写通用 Webhook。平台自动加密托管完整地址，API、列表和审计只显示脱敏端点；可按通知类型和最低严重级别筛选，并查看每次投递、有限重试、HTTP 回执和失败原因。未配置渠道时，事件和审批仍保留站内通知，不会伪装成已外发。

第三方工单系统在“系统管理 → 工单系统”直接配置 REST 建单与状态更新接口，支持无鉴权、Bearer、Basic 和自定义请求头；凭据由平台加密托管。事件派单、重新派单、接单、处置、复核、闭环和 SLA 升级会异步同步，失败不会回滚平台内部状态，并保留外部单号、请求快照、HTTP 回执、有限重试和人工恢复证据。未配置连接器时，事件中心明确显示“仅创建了平台内部工单”。

事件中心的“交接班”按 8、24 或 72 小时汇总相关班次、未结/超时/升级/闭环/未派单事件和平均处置时长。待交接事件按风险顺序展示，点击“查看并处理”会回到同一事件详情继续处置，不会创建新事件或修改状态。

- 模型推理：Triton、OpenAI Compatible、vLLM、HTTP JSON、本地 ONNX 和本地 TorchScript。TensorRT Engine 可登记治理，但必须部署到 Triton 或已安装 TensorRT 的运行适配器后才能在线推理。
- 标注：Label Studio。
- 训练：Argo Workflows API。
- 部署：Kubernetes API；连接器类型选“部署编排”，Provider 使用 `Kubernetes`、`Triton on Kubernetes` 或 `vLLM on Kubernetes`。
- 视频：RTSP/HTTP、本地视频文件及上传视频；GB28181 支持 WVP/ZLMediaKit/自定义网关、SIP 注册密码和可选 API 鉴权。
- 身份：在“系统管理 → 访问策略”配置 OIDC Issuer、Client ID、密钥引用和 Scopes；支持 Authorization Code + PKCE 和发现文档测试。

## 环境变量

| 变量 | 用途 | 默认值 |
| --- | --- | --- |
| `CVOPS_DB_PATH` | SQLite 数据库路径 | `server/data/cvops.db` |
| `CVOPS_MASTER_KEY` | Fernet 主密钥，保护平台密钥 | 本地持久化文件 |
| `CVOPS_MASTER_KEY_FILE` | 主密钥文件路径 | 服务数据目录内文件 |
| `CVOPS_BOOTSTRAP_ADMIN_EMAIL` | 首次初始化管理员邮箱 | `admin@cvops.local` |
| `CVOPS_BOOTSTRAP_ADMIN_PASSWORD` | 首次初始化管理员密码 | 必填，无默认值 |
| `CVOPS_INSECURE_LOCAL_BOOTSTRAP` | 仅允许本机体验环境初始化 `admin/123` 并强制首次改密 | `false` |
| `CVOPS_ACCESS_TOKEN_MINUTES` | Access Token 有效期 | `30` |
| `CVOPS_REFRESH_TOKEN_DAYS` | Refresh Token 有效期 | `14` |
| `CVOPS_COOKIE_SECURE` | 仅通过 HTTPS 发送认证 Cookie | `false` |
| `CVOPS_ALLOW_TEST_IDENTITY` | 仅测试使用的身份旁路 | `false` |

生产环境建议将 SQLite 迁移至托管数据库，把 `CVOPS_MASTER_KEY` 放入 Secret Manager，通过 HTTPS 反向代理暴露服务，并限制 Kubernetes Token 的 RBAC 范围。

## 验证

```powershell
npm run check:release
npm run test:api
npm run build
npm run test:api-client-state
npm run test:api-error-contract
npm run test:module-recovery
npm run test:model-presentation
npm run test:deployment-presentation
npm run test:evaluation-presentation
npm run test:workflow-presentation
```

测试覆盖设备与多通道目录、GB28181 注册/心跳/目录同步/动态点播、真实录像解码与截帧、本地 ONNX/TorchScript 推理、工作流回放、评测、训练、Kubernetes 部署、发布审批、搜索通知、RBAC/MFA/OIDC、项目隔离及密钥轮换。

截至 2026-08-01，正式 API Schema 为 `2026.08.01.14`，API 全回归 `140/140`、生产构建、共享请求状态、错误契约、模块恢复、模型展示、部署展示、评测展示和工作流展示专项均通过。工作流编辑器会在连线前校验输入输出类型，服务端拒绝无端口连线、不可达组件和输出死路；试运行保留节点输入输出、耗时、传输和条件分支证据。事件闭环固定为“待研判 → 待派单 → 待接单 → 处置中 → 待复核 → 已闭环”。这些结果证明当前单机功能契约，不代表任何具体部署已经生产准入。

部署中心默认只保存不可执行的上线计划；`managed` 模式必须绑定已连通的 Kubernetes 编排器，保存计划不会自动创建集群资源。隔离测试只验证控制契约，不替代真实集群验收。

本地端到端验收可另开进程运行 `python -m server.acceptance_gateway`。该适配器仅用于专用验收项目，会在 `server/data/acceptance/` 生成 640×360、12 FPS 的录像，并通过 GB28181 网关适配接口完成注册、心跳、目录、点播和停止点播；生产项目不会自动写入任何演示业务数据。

## 设计资料

- `DESIGN_SPEC.md`：颜色、排版、组件与响应式原则。
- `docs/open-source-release-checklist.md`：开源发布前的法律、安全和工程门禁。

## 已知边界

平台不会随源码提供可直接用于生产的模型、数据或视频。模型准确率需要使用业务黄金集独立验收；真实外部 GB28181、Kubernetes、通知/工单系统、持续任务 24 小时长稳和异机灾备均需要在目标环境保存验收证据。SQLite 适合单机与评估环境，规模化部署应迁移到受管数据库并补充高可用方案。
