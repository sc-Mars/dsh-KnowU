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
