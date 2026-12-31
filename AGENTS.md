# AGENTS.md — dsh-KnowU

在本仓库动手的 Agent / 贡献者先读本文件；用户与安装说明见 [README.md](README.md)，开发命令与生成器见
README「本地开发」。改代码前先确认要改的 README / docs 段落是否仍然准确。

## 文档同步门禁（CI 必过）

- **改到用户可见面时，同一个提交/PR 必须同步更新至少一份公开文档**（`README.md`、`CHANGELOG.md`、
  `docs/**/*.md`、`plugin/user-guide.md`、`spec/README.md`、`THIRD_PARTY_NOTICES.md`；`docs/` 下图片等
  非 Markdown 资源不算）。触发范围：`index.mjs`、`plugin/`、`bin/`、`config/`、`cordis.patch.yml`、
  `locale/`、`package.json`、`pyproject.toml`、`model_manifest.json`、`components.json`、`index.json`、
  引擎包（`common/`、`composition/`、`m1_memory_core/`–`m6_experience/`）、
  `m4_channels_hosts/mcp/tool_specs.json`、`m2_memory_policy/parameters/registry.json`、`spec/`。
- **不需要**同步文档的改动：只改 `.github/`、`tests/`、`scripts/`、`fixtures/`、锁文件/许可证，或只改文档
  （含 `AGENTS.md`、各模块 README 这类非公开 Markdown）。
- **确无文档影响**（纯重构、纯格式化、内部实现且外部行为不变）时，在**最终进入 main 的提交信息**里加一行
  `Docs-Impact: none — 具体原因`（整行格式，原因至少 4 个字，不能照抄占位符/模板）显式豁免；
  不要用无关注释刷文档来绕过门禁。
- 豁免只认**最终提交信息**：push 看本次推送的 head 提交（即最终进入 main 的 head / merge / squash
  提交）；PR 看 PR 的 head 提交，**不是 PR 说明**。旧提交里的声明不算。PR 阶段通过后若用 merge / squash
  合并，须把该行保留在最终合并/压缩提交信息里，否则合并后的 push 检查会失败。
- 改名按旧路径与新路径两侧计入（`git diff --no-renames`）：把用户可见文件改名进 `tests/` 等豁免目录
  同样会触发门禁。
- 改到工具 / 参数 / 契约 / 命令 / 版本能力时，先跑 README「本地开发」里的生成器并提交生成物；
  `node scripts/generate_plugin_generated.mjs --check`、`python -m scripts.freeze_runtime_contracts --check`、
  `python -m scripts.generate_parameter_reference --check` 必须通过。
- 公开文档（`README.md`、`docs/`、`plugin/user-guide.md`、`CHANGELOG.md` 等）不要写本机绝对路径、内部任务
  编号或未公开信息；**已发布版本的 CHANGELOG 段落不改写**，新变化写到新的版本段落下。

## 本地自测

```powershell
python scripts/check_readme_sync.py                                # 工作区 vs HEAD（改完先跑这个）
python scripts/check_readme_sync.py --static-only                  # 只查 README 文档索引/链接
python scripts/check_readme_sync.py --base origin/main --head HEAD # 已提交区间（merge-base 起算）
python -m unittest tests.test_readme_sync
```

工作区模式（不带 `--base`）没有最终提交信息，不认豁免；豁免请提交后按区间验证，或先补文档。

CI（`.github/workflows/quality-gates.yml` 的 `readme-sync` job）在 `push`（main）与 `pull_request` 上
运行同一脚本及单测。失败时会列出触发的路径分组、各组需要核对的 README/docs 章节，并提示豁免写法；
先修文档再提交，不要绕过检查。

## 发布到 npm（GitHub Release 触发）

- **触发**：GitHub Release 以 `published` 发布且不是 draft/prerelease 时，`.github/workflows/publish.yml`
  自动运行；也可以从 `main` 手动 `workflow_dispatch` 补发，输入 `release_tag`（如 `v5.0.1`），要求该 tag
  已有一个已发布的正式 GitHub Release。draft / prerelease 不发布到 `latest`。
- workflow 由默认分支 `main` 加载，随后 `actions/checkout` 按 release tag 检出源码。**发布硬门（用户硬清单）：
  tag 树必须包含 `.github/workflows/publish.yml`**；打 tag 前确认待打提交树包含该文件，打 tag 后、推送前以
  `git cat-file -e vX.Y.Z:.github/workflows/publish.yml` 验证存在，并核对 `git rev-parse vX.Y.Z:.github/workflows/publish.yml`
  与 `git rev-parse main:.github/workflows/publish.yml` 相同（同一 blob）；缺失或不一致即停，不得打 tag/推送/发布。
  发布前校验：tag 是附注 tag `vX.Y.Z`、检出提交等于 tag 指向的提交、`package.json` 的 `name` 为 `dsh-knowu`、
  非 `private`、`version` 等于 tag 去掉 `v`、`repository.url` 与 `https://github.com/sc-Mars/dsh-KnowU` 大小写一致。
- 认证走 **npm Trusted Publishing（GitHub OIDC）**：workflow 权限只有 `contents: read` 与
  `id-token: write`，不配置任何长期 npm 凭据；Node 24，安装固定 `npm@11.16.0`（需 ≥ 11.5.1），执行
  `npm publish --provenance --access public --tag latest`。只发布 npm 包，不创建/修改 GitHub Release
  资产，也不发布其它渠道。
- 幂等：发布前查询 npm registry；同版本已存在则**跳过发布并报告**，不覆盖已发布版本；registry 查询网络
  失败会失败，不当作未发布。发布后轮询 registry 核对版本、`dist-tags` 与 provenance（`dist.attestations`）。
- **npmjs.com 一次性配置**（包 `dsh-knowu` → Settings → Trusted Publisher → GitHub Actions）：
  Organization or user=`sc-Mars`；Repository=`dsh-KnowU`（**区分大小写，必须与 GitHub 仓库完全一致**）；
  Workflow filename=`publish.yml`；Environment name 留空（workflow 不设置 `environment`；若以后填写，
  workflow 的 job 需设置同名 `environment`）；Allowed actions 勾选 `Allow npm publish` 即可（只用
  `npm publish --tag latest`，不调用 dist-tag 命令）。保存时 npm 不校验这些字段；新配置须在 2 天内完成
  首次成功发布，否则会过期需重建。
- **发布顺序**：版本号提交与附注 tag 创建 → 验证 tag 树包含 `publish.yml` 且与 `main` 同 blob（缺失/不一致即停，
  不得推送）→ 推送 `main` 与附注 tag → 创建并发布正式 GitHub
  Release → workflow 自动发布 npm → 核对 Actions run 与 npm `latest`/tarball/provenance。失败时看
  Actions 日志（日志中不应出现凭据）；用同一 run 的 “Re-run jobs” 重跑即可，已存在的同版本会幂等跳过。
- 本地测试：`python -m unittest tests.test_publish_workflow -v`（校验 YAML、权限、SHA pin，并用临时
  git 仓库实测 tag 与版本校验逻辑）。
