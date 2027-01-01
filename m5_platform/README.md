# M5 平台层：交付与横切（m5_platform）

负责打包、便携运行时首次引导下载、模型清单下载管理、安装/自检基础设施与平台横切工具；
不得承载业务规则或宿主协议转换。模型与运行时下载是运行期唯一允许出网的例外（白名单清单驱动）。
便携运行时归档**仅含第三方运行环境**（Python 解释器与第三方依赖）；KnowU 的 Python 引擎源码随插件包分发，
不进入运行时归档（由插件的 `plugin/lib/engine-sync.mjs` 在启动前同步到 `<runtime>/<version>/engine_src/`）。
不得 import M4/M6 或 `composition`。组件声明见根 [components.json](../components.json)。

## 组件

| 组件 | 公共入口 | 职责 |
|---|---|---|
| `m5_platform.artifacts` | `m5_platform.artifacts` | 清单条目相对路径安全、大小与 SHA-256 校验 |
| `m5_platform.download` | `m5_platform.download` | **全仓唯一网络客户端落点**：下载策略、模型/运行时清单校验、多源回退、断点续传、同目标锁、有界重试退避、磁盘预检、逐文件校验、隔离冗余文件、回环 `/health` 探针、首次联网例外告知状态 |
| `m5_platform.model` | `m5_platform.model` | 嵌入模型生命周期：`absent → warming → ready/failed` 如实状态、进度、自动下载开关、手动重试、语义可用性降级映射、可注入加载/推理探针端口；bge-m3 真实本地推理后端（延迟导入 `sentence_transformers`、CPU、仅本地目录、L2 归一化 1024 维） |
| `m5_platform.runtime` | `m5_platform.runtime` | 便携运行时首次引导（校验归档→校验成员清单→安全解包→逐文件校验→版本隔离目录）与单实例引擎监督（先探测复用、锁内双检、只拉起一个、不抢端口） |

## 运行期落位

- 便携运行时：`{DSH_HOME}/knowu/runtime/<runtime-version>/`（默认 `~/.dsh/knowu/runtime/`），由 `config/runtime_manifest.json` 描述版本、归档哈希与逐文件清单（仅第三方运行环境，26,824 个文件）；`<runtime-version>/engine_src/` 由插件启动前从包内引擎源码同步。
- 嵌入模型：`{DSH_HOME}/knowu/runtime/BAAI__bge-m3/`，可由 `KNOWU_MODEL_INSTALL_ROOT` 覆盖；状态文件在 `runtime/.knowu-state/`。
- 模型来源白名单：`model.embedding.sources`（默认 `https://hf-mirror.com` → `https://modelscope.cn`（魔搭）→ `https://huggingface.co`，按序自动回退）。ModelScope 的直链布局由 `model_manifest.json` 的 `source_url_templates` / `source_revisions` 声明（`/models/{model_id}/resolve/master/{path}`）。模型下载请求统一带 `User-Agent: dsh-knowu/5.1.1`；重定向只允许 https（或本机回环 http 测试源）、最多 5 跳、目标主机限配置源主机或同厂商许可 CDN（`policy.redirect_host_allowed`）。v5.1.0 工作树候选包无缓存公网首启已验证（模型清单未变，属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）：默认 hf-mirror 下载约 21 分钟、12/12 校验并自动 `ready`（下载超过 5 分钟预热阈值仍保持 `warming`）；其它源/CDN 未逐一实测。

`m5_platform/download/**` 是唯一允许引入网络客户端的生产路径；其余生产代码不得 import 网络客户端。
