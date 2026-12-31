# Third-Party Notices — dsh-knowu v5.0.1 (V1)

This file summarizes third-party components that are redistributed in the
`dsh-knowu` npm package, the portable Python runtime archive, or used as the
DSH host compatibility target. It is generated/maintained from local package
metadata (no external network calls). License texts of the main runtime
libraries are reproduced under `licenses/`; every Python distribution inside the
portable runtime archive keeps its own `*.dist-info/licenses/` files from the
upstream wheel.

## 1. This project

- Package: `dsh-knowu` version `5.0.1` (display name `dsh-KnowU`)
- License: `AGPL-3.0-only` (full text: `LICENSE`)
- npm package: no `dependencies`; DSH host packages are not bundled.

## 2. Portable Python runtime archive (win-x64, offline-built)

Runtime archive: `knowu-runtime-5.0.0-win-x64.zip` (referenced by
`config/runtime_manifest.json`). The archive contains only the third-party
runtime environment (embedded Python 3.11.9 plus third-party Python
distributions); KnowU's own engine sources are NOT part of it. Its exact member
list and SHA-256 values are recorded in `config/runtime_manifest.json` (26,824
files). KnowU engine sources ship inside the `dsh-knowu` plugin package and are
copied into `<runtime>/<version>/engine_src/` by the plugin at first launch.

| Component | Version | License (as declared by the installed distribution metadata) | Evidence / license files |
|---|---|---|---|
| Python embeddable runtime | 3.11.9 | PSF-2.0 | `LICENSE.txt` at the runtime root (inside the archive) |
| torch (CPU wheel) | 2.14.0+cpu (`torch-2.14.0.dist-info` METADATA `License-Expression`) | `Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND MIT` | `torch-2.14.0.dist-info/licenses/` (95 license files incl. `LICENSE` and third-party notices); root copy in `licenses/torch.LICENSE.txt` |
| sentence-transformers | 6.1.0 | `Apache-2.0` (`License-Expression`) | `sentence_transformers-6.1.0.dist-info/licenses/LICENSE` and `NOTICE.txt`; root copies in `licenses/sentence-transformers.*.txt` |
| transformers | 5.19.0 | `Apache 2.0 License` | `transformers-5.19.0.dist-info/licenses/LICENSE`; root copy in `licenses/transformers.LICENSE.txt` |
| tokenizers, safetensors, huggingface-hub, numpy, scipy, scikit-learn, sympy, networkx, jinja2, filelock, fsspec, tqdm, pyyaml, regex, packaging, and other transitive distributions | see generated inventory | see generated inventory | per-distribution `*.dist-info/licenses/` inside the archive |

The complete machine-readable inventory of Python distributions found in the
portable runtime (name, version, declared license expression/field/classifier,
and license-file paths inside the archive) is generated at build time from
the same tree that is packed into the archive and distributed with the release assets.

Known metadata nuance (resolved from the installed wheel metadata): PyTorch's public pyPI wheel metadata may say BSD-3-Clause, but
the locked `torch-2.14.0` wheel inspected here carries the compound
`License-Expression` above. Both the wheel's own `LICENSE` and its bundled
third-party license files are shipped inside the runtime archive; this notice
follows the installed wheel metadata, not an externally assumed single license.

## 3. DSH host compatibility target (not redistributed)

| Component | Version | License | Evidence |
|---|---|---|---|
| `@deepseek-ai/dsh` | 0.4.0-rc.1 | MIT | Installed package `package.json` (`license: MIT`) read through the DSH 0.4.0-rc.1 app.asar; license text in `licenses/dsh.LICENSE.txt` |
| `@deepseek-ai/dsh-mcp-client` | 0.4.0-rc.1 | MIT | Installed package `package.json` (`license: MIT`) read through the DSH 0.4.0-rc.1 app.asar |

`dsh-knowu` declares compatibility (`engines.dsh: ^0.4.0-rc.1`) and uses the
host-provided MCP client at runtime; it does not bundle DSH code. The DSH host
itself is distributed separately by its publisher.

## 4. Embedding model (download at runtime, not bundled)

| Component | Evidence | Boundary |
|---|---|---|
| BAAI/bge-m3 (12 files, 2,295,419,991 bytes, fp32, `model_manifest.json`) | Upstream Hugging Face model card metadata (`cardData.license: mit`) and README (`license: mit`); ModelScope model metadata (`Data.License: mit`); provider/copyright holder: BAAI (Beijing Academy of Artificial Intelligence, 北京智源人工智能研究院). The Hugging Face repository has no standalone LICENSE file. | The 12-file model payload is not shipped in the npm package, Python wheel, portable runtime archive, or datasets. The engine downloads only the files listed in `model_manifest.json` from configured upstream sources (`model.embedding.sources`: hf-mirror / ModelScope / Hugging Face) and verifies each file's size and SHA-256. Upstream metadata and the model card declare the MIT license; upstream links: https://huggingface.co/BAAI/bge-m3 and https://www.modelscope.cn/models/BAAI/bge-m3 . If the model is later redistributed with a package, preserve the MIT license and copyright notice. |

BAAI/bge-m3 is downloaded at runtime from upstream sources (hf-mirror, ModelScope,
Hugging Face) according to `model_manifest.json`. It is not distributed with the
npm package, Python wheel, portable runtime archive, or any dataset. The upstream
model card and metadata declare the MIT license; the provider/copyright holder is
BAAI (Beijing Academy of Artificial Intelligence, 北京智源人工智能研究院). Upstream
links: https://huggingface.co/BAAI/bge-m3 and
https://www.modelscope.cn/models/BAAI/bge-m3 .

## 5. Scope notes

- The portable runtime archive (win-x64) contains only the third-party runtime
  environment: embedded Python 3.11.9 plus third-party Python distributions
  (CPU torch, sentence-transformers, transformers and transitive dependencies).
  It does not contain KnowU source code.
- KnowU's own Python engine sources (`common`, `composition`, `m1_memory_core`,
  `m2_memory_policy`, `m3_data_governance`, `m4_channels_hosts`, `m5_platform`,
  `m6_experience`) ship inside the `dsh-knowu` plugin package and are copied into
  the verified runtime directory's `engine_src/` by the plugin at launch. They are
  part of `dsh-knowu` and are covered by `AGPL-3.0-only`.
- Runtime network access in v5.0.0 is limited to downloading the portable
  runtime (ModelScope public dataset primary, GitHub Releases fallback) and the
  configured bge-m3 model sources at runtime. Version checking and auto-upgrade
  are not implemented or initiated in v5.0.0; they are planned for v5.4.0 under
  the controlled egress allowlist KU-PRD-C-6005.
- This file is a factual inventory, not legal advice.
