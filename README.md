# 学前儿童普通话测评系统 VNext（重构版）

独立于旧系统的重新设计项目，已实现题库、试卷发布、固定语音及 Session 作答和封卷的后端基础功能。

旧仓库 `ZhongYun999/preschool-mandarin-assessment` 仅用于只读业务对照；不得把生产旧系统数据、密钥或历史兼容约束未经确认复制到新仓库。

## 从哪里开始

- [项目协作约束](AGENTS.md)：编码、仓库操作与公开仓库安全要求。
- [总体架构初稿](VNEXT_INITIAL_ARCHITECTURE_DESIGN.md)：早期目标及核心概念。
- [现行专项设计索引](docs/DESIGN_INDEX.md)：**实施前必须检查此索引的版本、已更新决策与待解决冲突**。
- [项目目录与模块归属约定](docs/DEVELOPMENT_STRUCTURE.md)：后端领域归属与后续开发参考。

## 当前阶段

- 已讨论题库/试卷、五种题型状态机、原始评价、评分插件与复核、Session 和后台调度的业务合同。
- 现有设计文档包含【确定】、【设计建议】和【待确认】条目，不得把全部文字等同于已获批准的实现约束。
- 后续按已确认合同继续实现题型、评价、评分和正式结果，并逐项测试及审核。

## 本地开发

需要 Python 3.12 或 3.13、PostgreSQL 16，以及可访问的本地开发数据库和独立测试数据库。使用 PostgreSQL 是为了后续事务和并发裁决与实际运行环境一致；当前不维护 SQLite 等第二套数据库实现。数据库和账号需自行创建，测试账号需要在测试数据库内创建和删除临时 schema 的权限。不得将生产数据库作为测试目标。

在仓库根目录（PowerShell）：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e 'backend[dev]'
Copy-Item backend/.env.example backend/.env
```

编辑 `backend/.env`，填写本地 `DATABASE_URL` 和独立的 `TEST_DATABASE_URL`；也可直接通过环境变量配置。环境变量优先，配置文件不提交。然后运行：

```powershell
alembic -c backend/alembic.ini upgrade head
uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

访问 `http://127.0.0.1:8000/health` 应返回 `{"status":"ok"}`。该接口仅确认应用进程可响应，不表示数据库就绪。迁移会创建和更新业务表及其约束。

在另一个已激活虚拟环境的终端，从仓库根目录执行：

```powershell
ruff check backend
python -m pytest backend/tests --durations=25
python scripts/check_docs.py
python -m unittest discover -s scripts -p 'test_*.py'
```

测试要求 `TEST_DATABASE_URL` 使用本机 PostgreSQL，数据库名以 `test_` 开头或以 `_test` 结尾；不接受 URL 查询参数或覆盖连接的 libpq 服务配置。普通测试共用随机 Schema，并在每项测试后清空业务数据；迁移及 Schema 变更测试使用 `@pytest.mark.db_isolated` 的独立 Schema。结束时释放连接并删除随机 Schema，不支持 pytest-xdist。新建迁移可用 `alembic -c backend/alembic.ini revision -m "说明"`，执行迁移使用上面的 `upgrade head`。迁移前应检查目标数据库。

## Excel 模板与预检

`app.taskbank.excel.create_template()` 返回 T1.5 模板的 XLSX 字节；`preflight_xlsx(data)` 读取 XLSX 字节，返回行号、题号、`RevisionContent`、按槽位分组的图片字节及 SHA-256 和带行列位置的问题列表。消费方应先检查 `Preview.valid`；存在错误时不能把部分解析结果当作可提交批次。相同内容与排序的重复题号合并并给出警告，冲突会报错。本阶段不访问数据库、不保存图片，也不判断题目在题库中是新增还是更新。

### 题库导入服务

`preview_import(session, bank_id, xlsx_bytes)` 只读解析并比较题库，返回每题变化及提交基线；预览包含错误时不能提交。`commit_import(engine, ImageStore(root), xlsx_bytes, preview, operation_id)` 先按内容摘要可靠保存图片，再在同一数据库事务中校验基线、写入题目及导入审计。操作 ID 重试返回原结果，输入变更或基线过期会报错。`ImageStore()` 默认使用仓库内被 Git 忽略的 `uploads/taskbank`；可以传入其他本地路径，部署时应确保路径位于仓库外或被 Git 忽略，并保持配置稳定。数据库回滚后可能保留未引用图片，后续可清理。

## 教师题库管理 API

教师和管理员通过正式用户与服务端登录会话访问 `/teacher` 接口；初始管理员创建、可信 Origin、Cookie、CSRF 和旧凭据切换说明见 [AUTH-01](docs/design/AUTH_01_TEACHER_IDENTITY.md)。`/health` 仅返回服务存活状态。

设置 `TASKBANK_ASSET_ROOT` 可以指定 DATA-02B 使用的图片根目录，必须与导入服务保持一致；不配置时使用被 Git 忽略的 `uploads/taskbank`。图片按题库、题目修订和槽位读取并校验内容摘要，接口不返回本地文件路径。题目列表的 `content_summary` 为题干前 120 个字符，查询支持题号子串、学段、题型、`offset` 和 `limit`。

### HTTP 两阶段 Excel 导入

教师或管理员登录后可使用以下题库管理接口。向 `POST /teacher/banks/{bank_id}/import-previews` 以 multipart `file` 上传 XLSX；有效预览返回 `preview_id`、行级变化及问题，错误文件返回 422 和行列信息。可通过 `GET /teacher/banks/{bank_id}/import-previews/{preview_id}` 恢复预览；确认时向对应的 `/confirm` 发送 JSON `{"operation_id":"调用方稳定生成的标识"}`。确认返回既有导入报告；基线过期和操作 ID 冲突分别以 409 及不同错误代码返回。

原始 XLSX 与预览基线暂存在 `TASKBANK_PREVIEW_ROOT` 指定的私有持久目录，默认 `uploads/import-previews`，被 Git 忽略；配置目录应在所有服务实例间保持一致并限制操作系统访问权限。预览不会自动过期或清理，以支持重启与重试；后续需要运维安排清理，但不要删除仍需确认或重试的预览。

## 教师试卷管理 API

教师和管理员使用登录 Cookie，写请求附带 `X-CSRF-Token`。先通过 `GET /teacher/banks` 选题库，再通过 `GET /teacher/banks/{bank_id}/tasks` 选题。以下路径均以 `/teacher` 开头，`{paper_id}` 为试卷 ID。

| 方法及路径 | 用途 |
| --- | --- |
| `GET /papers`、`GET /papers/{paper_id}` | 列表返回试卷状态、版本、评分插件及题量。详情附带正式题序和每题实际引用的修订。用条目的 `revision_url` 读取该修订的完整内容和图片 URL。 |
| `POST /papers` | 使用 `bank_id`、`name` 和可选 `description` 创建草稿。 |
| `PUT /papers/{paper_id}` | 保存草稿名称和说明，同时提交 `name` 和 `description`。清空说明时传 `null`。 |
| `POST /papers/{paper_id}/entries` | 用 `task_id` 和未占用的 `position` 添加所属题库的最新修订。 |
| `PUT /papers/{paper_id}/entries/{entry_id}` | 用 `task_id` 整题替换，位置保持原值。 |
| `DELETE /papers/{paper_id}/entries/{entry_id}` | 移除条目，`expected_version` 放在查询参数中。 |
| `PUT /papers/{paper_id}/entries/order` | 将全部条目 ID 按目标顺序放入 `entry_ids`。 |
| `POST /papers/{paper_id}/copy` | 复制成独立草稿，保留实际修订、题序、评分版本及适用的冻结配置。 |
| `GET /scoring/plugins` | 查看部署中可选的评分插件版本。未部署可选插件时返回空数组。 |
| `PUT /papers/{paper_id}/scoring-plugin` | 选择服务器提供的 `plugin_id` 和 `implementation_version`。 |
| `GET /papers/{paper_id}/publication-preflight` | 查询当前版本是否可发布，返回整卷和逐题阻塞原因、固定音频角色，以及逐题 `requirements` 中的评价来源、版本、上游依赖和适用的 ISE 类别。 |
| `POST /papers/{paper_id}/publish` | 在事务内重新校验并发布，冻结评分与评价合同，登记待准备的固定音频。 |

编辑已有草稿、选评分插件及发布时传入上次读取的 `edit_version` 作为 `expected_version`。写操作成功时返回试卷详情和当前版本。版本过期返回 409，客户端应重新读取后再提交。发布被领域预检阻止时，409 响应的 `detail` 包含同一预检结构。已发布的试卷可以复制后编辑。

发布成功后调用现有固定音频接口。确认 `GET /teacher/papers/{paper_id}/audio` 返回 `ready: true` 后，可通过 `POST /teacher/assessment/sessions` 创建正式场次，提交 `participant_id`、`paper_id`、稳定的 `create_request_id` 和 `review_policy`，例如 `{"version":"v1","default_ratio":0}`。

## PR 检查

PR 工作流始终运行文档检查及稳定的 `PR result` 汇总检查。纯 Markdown 修改不安装后端依赖；其他文件（包括依赖、迁移和 CI 配置）保守触发 Ruff、pytest 与 PostgreSQL 迁移检查。未来增加前端或其他模块时应扩展变更分类和对应任务；当前没有空任务。CI 不调用外部付费服务，也不运行全量端到端回归。

## 固定语音存储

固定语音对象默认保存在 Git 忽略的 `uploads/fixed-audio`，可通过 `FIXED_AUDIO_ROOT` 指定私有目录。教师试卷 API 从服务端环境变量 `FIXED_AUDIO_CONFIG_JSON` 读取配置，模型和音色由部署方填写。需要新建音频记录时，配置缺失或无效会阻止预检通过，发布返回 503。整卷复制继承的音频请求保留原配置。发布仅冻结非空 E 引导语和 F 题干的固定音频请求，由 Worker 异步合成。新场次要求音频已生成且文件校验通过。

配置字段包括 `provider=dashscope`、`model`、`voice`、`version=cosyvoice-sdk-v2`、`speed`、`format=wav` 和 `sample_rate`，以及可选的 `region` 和 `workspace`。DashScope 固定音频 Worker 单独从私有环境变量 `DASHSCOPE_API_KEY` 读取凭据，从 `backend` 目录用 `python -m app.media.tts_worker` 启动。

教师管理接口 `GET /teacher/papers/{paper_id}/audio` 查询任务和诊断，`POST /teacher/papers/{paper_id}/audio/prepare` 返回等待独立 Worker 扫描的提示；202 不表示已扫描、已开始生成或已立即排队。`POST /teacher/papers/{paper_id}/audio/{audio_id}/retry` 授权重试，`GET /teacher/papers/{paper_id}/audio/{audio_id}/content` 校验后试听。这些音频管理接口需要教师或管理员登录。外呼结果不明确时需在重试请求中明确传入 `accept_unknown=true`，因为可能已经产生费用；不存在外部调用恰好一次的保证。已完成音频的文件损坏或丢失会阻止使用，不会自动重合成或覆盖历史资源。

## 提交后评价与结算 Worker

从 `backend` 目录分别启动，可按需要启动多个同模式实例。两个命令独立于 FastAPI 和实时作答 Worker 运行。

```text
python -m app.workers.background evaluation
python -m app.workers.background settlement
```

- **评价**按冻结的 `EvaluationPlan` 接收正式提交产生的 `EvaluationIntent`。支持跟读的词语和句子 ISE、QA 的 Qwen ASR 与正式文本和本地声学、Speaking 的全量分段 Qwen ASR 与 Qwen 或 DeepSeek 正式文本和本地声学 v2，以及 Dialogue 的正式文本和本地声学。Dialogue 文本复用冻结的过程 ASR 证据，Instruction 使用空评价计划。Speaking 分段 ASR 与声学评价各有扫描入口。已被重做取代且尚未外发的作业标为 `SKIPPED`，已外发的旧结果只留在历史提交。过期未外发的执行可恢复，外发结果不明时保留 `UNKNOWN`，由既有显式重试机制处理。
- **结算**扫描已经关闭输入的场次，使用已保存的证据、单题分及复核事实推进评分和固化。等待评价或复核时保持 `INPUT_CLOSED`，已锁定的场次留到后续扫描。教师最后一次有效复核也可在复核事务中触发固化。已固化的结果不会在重启后重算。
- 两种模式均仅自动处理 `teacher-management` 场次。空闲等待 2 秒，遇到暂时的数据库连接故障等待 5 秒。Ctrl+C 或 SIGTERM 结束当前操作后停止领取，重启从数据库事实继续。既有显式和单轮入口仍可用于受控操作。
- 所有实例使用相同的 `DATABASE_URL`。评价实例还需要相同的 `RECORDING_ROOT` 与派生音频目录。设置 `EVALUATION_DERIVED_AUDIO_ROOT` 可指定私有派生目录，默认是录音目录下的 `evaluation-derived`。音频准备使用冻结合同匹配的 FFmpeg 和 FFprobe。
- 按需要设置私有凭据。Qwen ASR 和 Speaking 的 Qwen 文本用 `DASHSCOPE_API_KEY`，Speaking DeepSeek 文本用 `DEEPSEEK_API_KEY`，跟读 ISE 用 `IFLYTEK_ISE_APP_ID`、`IFLYTEK_ISE_API_KEY` 和 `IFLYTEK_ISE_API_SECRET`。QA 和 Dialogue 的正式文本评价读取教师端全局 LLM 配置及其凭据，使用相同的 `VNEXT_LLM_PROVIDER_ENCRYPTION_KEY`。启动评价模式后，冻结计划中的付费来源可发起真实调用。
- 发布服务和评价 Worker 需要可用的 FFmpeg、FFprobe。正式 ASR 按 `DASHSCOPE_REGION`、`DASHSCOPE_WORKSPACE` 冻结。
- `TRIAL_2026_SPEAKING_TEXT_MODEL` 只影响新解析的 Speaking 计划，默认 `qwen-plus`。可选的 Qwen 模型为 `qwen-plus`、`qwen3.5-plus`、`qwen3.6-plus`，使用 DashScope 地域、Workspace 和凭据。可选的 DeepSeek 模型为 `deepseek-flash`、`deepseek-v4-pro`，使用 `DEEPSEEK_API_KEY`。Speaking 的全量分段 ASR 始终使用 DashScope。

生产 Registry 已注册 `trial_2026 / 1.0.0`，教师发布试卷时可选择。插件覆盖五种题型的单题评分、教师覆盖和整卷汇总。ISE 合同仅支持跟读。三个学段从完整施测、正式 Worker、教师复核到成绩固化的集中验证由 SCORING-01E 完成。

### 正式评价诊断与人工重试

教师和管理员使用登录 Cookie，写请求附带 `X-CSRF-Token`。以下路径均以 `/teacher/sessions/{session_id}/evaluation` 为前缀。

- `GET` 读取当前有效提交或封卷清单中的已调度评价任务。返回题目、提交、任务身份、来源版本、状态、安全错误码和 `allowed_actions`。Speaking 分段 ASR 另返回片段身份、题内顺序和操作身份。尚未调度的评价可在既有评分视图查看。
- `POST /jobs/{job_id}/retry` 授权通用评价重试。Speaking 分段 ASR 使用 `POST /jobs/{job_id}/segments/{operation_id}/retry` 授权单个片段。
- 两个 POST 均传入诊断返回的 `attempts` 作为 `expected_attempts`。`UNKNOWN` 还需显式传入 `accept_unknown: true`，表示接受可能重复收费。202 表示已转为等待，由评价 Worker 继续执行。状态变化、重复授权或过期执行返回 409，应重新查询。正式范围以外的场次及归属不匹配的任务或片段返回 404。成功的评价和片段会保留。

## 实时作答 Worker

在 `backend` 目录、与 FastAPI 使用相同的后端环境时，单独启动 `python -m app.workers.interaction`。Worker 自动处理教师正式场次中的 Dialogue 逐轮 ASR、追问及 TTS，以及 Speaking 的过程 ASR、儿童主动求助文本及引导音频。每个进程按类别轮流处理，空闲时等待 1 秒。在不同进程中重复运行同一命令，可以并发推进独立场次。按 Ctrl+C 或发送 SIGTERM 正常停止，已开始的操作完成后退出，再次启动从数据库断点继续。FastAPI 可独立启动、停止及重启。

- 所有实例和 FastAPI 使用相同的 `DATABASE_URL`、`RECORDING_ROOT` 和 `FIXED_AUDIO_ROOT`。派生音频默认保存在录音根目录下的 `interaction-derived`，可通过 `INTERACTION_DERIVED_AUDIO_ROOT` 指向各实例可访问的私有目录。安装 FFmpeg 和 FFprobe。
- Qwen 过程 ASR 和 Speaking 求助使用私有 `DASHSCOPE_API_KEY`、`DASHSCOPE_REGION`、`DASHSCOPE_WORKSPACE`。Speaking 求助还需要 `SPEAKING_GUIDANCE_MODEL`。Dialogue 追问由现有教师端全局 LLM 配置选择 Qwen 或 DeepSeek，Worker 使用相同的 `VNEXT_LLM_PROVIDER_ENCRYPTION_KEY` 读取已配置的凭据。
- `DIALOGUE_PROMPT_FILE` 和 `SPEAKING_GUIDANCE_PROMPT_FILE` 指向私有 UTF-8 文件。每次新生成操作读取当前 Prompt。两类动态 TTS 都使用 `INTERACTION_TTS_CONFIG_JSON`，包含 CosyVoice 的供应商、模型、音色、版本、语速、WAV 格式和采样率，地域及工作空间默认沿用上述 DashScope 设置。配置示例见 `backend/.env.example`。
- 未外发的过期租约可重新领取。外发结果不确定时标记 `UNKNOWN`，通过既有题型重试接口显式确认后才能重试。已保存的引导音频可从保存断点继续。Dialogue 保留其已有自动技术重试预算。作答 API 提供状态和人工恢复入口，刷新页面不会重发供应商请求。音频就绪后，客户端仍须完成公共 Playback 回执。
- 指定 ID 的原命令可用于受控的单操作执行。正式自动扫描限 `teacher-management` 场次。提交后正式评价、评分和结算走各自独立入口。

### Speaking 作答接口

Speaking 过程识别与正式 Submission 评价独立。保存 Segment 后原子创建过程识别操作，Session 状态返回识别身份和状态。失败可通过 `POST /assessment/sessions/{session_id}/tasks/{task_id}/segments/{segment_id}/asr/retry` 恢复。真实 Qwen 空转写目前缺少已确认的无语音语义，不能作为 Checkpoint B。

Speaking 主动求助使用 `POST /assessment/sessions/{session_id}/tasks/{task_id}/help-requests`，传入 `attempt_id` 和稳定的 `request_id`。操作保存当前 Segment/ASR 输入前沿，生成文本后达到 Checkpoint C，随后准备引导音频。文本和音频失败分别通过 `/help-requests/{help_id}/retry` 和 `/help-requests/{help_id}/audio/retry` 恢复。重试传入 `attempt_id`、`request_id`、查询返回的 `expected_attempts`，UNKNOWN 还须传入 `accept_unknown: true`。确认失败后，可按既有条件通过 `/help-requests/{help_id}/void` 作废并解除占用。

引导音频就绪后，客户端使用公共 Playback 的 `GUIDANCE` 及对应 `help_request_id` 创建播放，并以同一 Playback 身份确认完整播放，服务端在同一事务中形成 Checkpoint D。实际播放失败后，可使用原播放身份创建 `TECHNICAL_RETRY` 并复用已生成的音频。

Speaking 主动重播使用公共 Playback 的 `USER_REPLAY` 和稳定 `request_id`，无需客户端指定音频：服务端选择本 Attempt 最近成功交付的引导；没有引导时选择发布的初始题音。失败后可使用 `TECHNICAL_RETRY` 的 `retry_of_id` 指向原始重播并复用其音频。Session 状态提供当前目标、可用性、活动重播及从完整交付事实推导的 `replay_count`；首次交付、失败及技术重试不会单独增加计数。

Speaking 的最低累计录音时长是数据库中的当前运行政策，初始未配置。管理员可通过 `PUT /teacher/assessment/speaking-policy` 设置正数 `minimum_duration_seconds`，通过同一路径的 GET 查询；施测 Session 凭据不能修改该政策。政策变更立即影响未提交 Attempt，不改变已接受的 Submission。Session 状态返回当前门槛、累计时长、资格及原因；符合条件只开放 `FINISH_SPEAKING`，不会自动提交。儿童显式调用 `POST /assessment/sessions/{session_id}/tasks/{task_id}/submissions/speaking`，传入 `attempt_id` 和稳定 `finish_request_id`；成功后重传相同身份可恢复 Submission。`speaking-input-v1` 清单固定有序录音及 ASR 身份、已交付求助、有效重播、实际政策值和版本，供正式评价及评分消费。

Speaking 正式评价 Worker 独立核验 `speaking-input-v1`，将完整有序来源及其 `speaking-source-v1` SHA-256 固定在 Job/RawEvaluation 的 `input_refs.speaking_source`，与适配器消费引用和 payload 一并参与指纹。未来 Speaking `EvaluationContract` 必须提供 `speaking_consumption_validator(source, consumption, requirement, upstream, payload)`，并在 `InputSnapshot.refs.speaking_consumption` 声明实际输入；回调须校验来源归属、消费与上游身份及可用的 payload，审计已保存证据时 `payload` 为 `None`，仍须校验引用。可用 `segment_ids` 声明片段子集，`derived_recordings` 声明包含 `storage_ref`、`sha256`、`media_type` 的派生音频；Worker 在领取及外呼前核验音频字节。不同根目录可通过 `recording_store` 和 `derived_recording_store` 显式注入。各来源按已注册的 Speaking 评价合同确定消费粒度及派生规则。

## 结算扫描入口

`app.scoring.worker.run_settlement_once(engine, registry=registry, batch_size=100)` 推进数据库中有 `SettlementIntent` 和 `CloseManifest` 且状态为 `INPUT_CLOSED` 的 Session。`batch_size` 是单次查询的分页大小：每轮依次遍历符合条件的场次，逐场使用独立的 `READ COMMITTED` 事务；等待中的场次不会永久占住分页，已锁定场次留待下一轮。返回值包含 `completed`、`pending`、`skipped_locked` 和 `failures`；调用方须检查失败项。失败项包括 Session 身份、异常类型和代码位置，不包含可能敏感的异常内容。历史复核策略不能解释时，`pending` 中提供策略诊断，其他场次仍继续处理。

`app.evaluation.worker.run_once()` 保留单轮评价入口，调用方提供数据库 engine、Registry、适配器映射、租约和批次大小。持续运行使用上文的两个独立命令。

### 教师复核凭据

教师和管理员使用各自登录会话执行复核；服务端从已认证用户取得稳定身份，客户端不能指定操作者。历史复核身份保持原样，详见 [AUTH-01](docs/design/AUTH_01_TEACHER_IDENTITY.md)。

复核材料通过 `GET /teacher/sessions/{session_id}/reviews/{task_id}/evidence` 读取，`task_id` 使用教师评分视图中的 `session_task_id`。接口仅提供正式教师场次的封卷清单所选提交，已完成场次仍可查阅。响应包含冻结题干、引导语、材料和受保护的图片 URL，以及分类作答材料、已保存的自动分和白名单评价数值。

- 选择题返回实际选项和正确选项。跟读返回冻结参考文本、录音、有效重听次数和已有 ISE 数值。
- 问答返回正式录音和已有可信转写。对话按轮返回实际问题、录音、转写及重听次数。Speaking 按提交顺序返回片段录音、转写、实际交付的求助文本和相关计分事实。
- 转写标记来源。Speaking 优先展示同片段已有的正式识别，缺少时展示提交绑定的过程识别。没有可信转写时为 `null`，已确认的空转写为 `NO_TEXT`。
- 录音 URL 位于证据路径下的 `/recordings/{recording_id}`。浏览器用教师登录 Cookie 读取，服务端逐次校验录音归属和内容摘要。场次未封卷、录音归属不匹配、文件丢失或损坏均返回 404。

### 正式成绩查询

教师或管理员使用登录 Cookie 读取以下接口，响应禁止缓存。

- `GET /teacher/sessions` 保留 `limit` 和 `offset`，按场次创建时间、Session ID 降序返回。可组合使用 `participant_id`、`participant_code`、`name`、`kindergarten`、`class_name`、`grade_level`、`assessment_grade_level`、`paper_id`、`status`、`created_from` 和 `created_to`。姓名为字面子串匹配，其余档案文本为精确匹配。时间参数使用带时区的 ISO 8601，起点包含、终点不包含。
- `GET /teacher/sessions/{session_id}/result` 保留原有详情字段，并返回列表的场次和成绩信息。已固化的单题结果包含冻结题目编号、修订与内容、选定提交、原自动维度、采用分及 `AUTO`、`CONFIRM` 或 `OVERRIDE`。复核决定以正式结果绑定的引用为准，覆盖后仍展示原自动维度。

`participant` 展示当前档案，历史未知归属为 `null`。`assessment_grade_levels` 来自试卷引用的冻结修订，只有单一学段时才填写 `assessment_grade_level`。实际测评学段筛选匹配试卷中的任一冻结学段。场次的 `created_at` 为创建时间。

`ready` 表示已固化。整卷成绩字段为 `automatic_total_score`、`final_total_score`、`final_total_score_percent`、`final_level` 和 `task_type_scores`。未固化的分数、旧版本未保存的指标及不适用题型均返回 `null`；五类题型逐项读取已保存的 `task_type_summaries`。

#### 测评有效性

`PATCH /teacher/sessions/{session_id}/validity` 使用教师登录 Cookie 和 `X-CSRF-Token`。请求示例为 `{"valid":false,"reason":"现场备注"}`，原因可省略。已交卷或已完成的正式场次可标记无效，发送 `{"valid":true}` 可清除标记。重复标记保留首次操作者、时间和原因。进行中场次不能通过本接口修改有效性，已终止场次永久无效。标记操作与结算共用场次行锁，已交卷场次继续正常执行评价、复核与结算。

教师场次列表、受测者测评历史、成绩及评分详情返回 `valid`、`invalidated_at`、`invalidated_by`、`invalid_reason`。列表、受测者历史和统计支持 `validity=ALL|VALID|INVALID`，默认 `ALL`。无效场次仍可查看其原有已固化成绩。

#### 基础成绩统计

`GET /teacher/sessions/statistics` 使用教师登录 Cookie，复用成绩列表筛选，统计全部匹配场次。响应禁止缓存，列表的分页参数不影响统计。

- `overview` 分别返回档案去重人数、场次数、固化成绩场次数及其去重人数。无档案场次计入场次数和 `unlinked_session_count`。状态和进度分别计数，并另报有效及无效场次数、有效且已固化的场次数和去重人数。`PROCESSING` 沿用成绩列表口径，包含等待评价或结算的场次，`WAITING_REVIEW` 表示等待复核。
- `groups` 仅统计有效且已固化的正式成绩，按实际冻结学段组合、评分插件及版本分组。`assessment_grade_kind` 为 `SINGLE`、`MIXED` 或 `UNKNOWN`。每组返回评级计数，以及最终总分、百分制成绩和五个题型各自的 `mean` 与 `sample_count`。真实零分计入样本，缺失指标及不适用题型排除。没有有效样本时，均值为 `null`，样本数为零。

#### 导出成绩工作簿及播放录音

`POST /teacher/sessions/export.xlsx` 使用教师登录 Cookie 和 `X-CSRF-Token`。JSON 请求二选一：

- `{"session_ids":["<Session UUID>"]}` 导出指定场次，未知 ID 返回 404。
- `{"filters":{"assessment_grade_level":"中班","status":"COMPLETED"}}` 按成绩列表的筛选条件导出全部匹配项；`{"filters":{}}` 表示导出所有有效场次。可显式传入 `validity: "ALL"` 或 `"INVALID"`，按 Session ID 导出则保留选中的无效场次。请求不接受分页字段。

下载包含「成绩总表」和「单题明细」两张表，均标明测评有效性，总表另列无效标记时间和原因。未封卷只列冻结题目，已封卷可列受教师复核证据权限保护的作答、可信转录及评价。分数、评分维度和采用方式在正式结果固化后提供。无法完整写入 Excel 的单元格返回 422 和行号、列名。从 XLSX 打开录音链接时仍须在同一部署站点登录教师账号。

部署配置 `VNEXT_RESULT_EXPORT_BASE_URL` 为教师浏览器可访问的可信 HTTP(S) 基地址，可包含反向代理路径前缀，例如 `https://assessment.example.org`。当文件中需要录音链接而部署地址缺失或无效时返回 503。Excel 生成时只写入链接。教师点击链接后，`GET /teacher/sessions/{session_id}/reviews/{task_id}/evidence/recording` 校验封卷归属、录音身份和文件摘要。跟读及问答返回原录音；对话及口语表达按冻结顺序解码为 48 kHz 双声道 PCM WAV。合并需要由服务进程访问现有 FFmpeg，临时文件在请求结束时清理。

### 受测者档案与施测 Session

教师和管理员使用同一登录 Cookie，写请求须附带 `X-CSRF-Token`。

| 接口 | 合同 |
| --- | --- |
| `GET /teacher/participants` | 分页返回 `items`、`total`、`limit`、`offset`。可组合按 `participant_code`、`grade_level`、`kindergarten`、`class_name` 精确匹配，以及按 `name` 子串查询。 |
| `POST /teacher/participants` | 创建档案并返回 201。必填 `participant_code`、`name`，去除首尾空白后须非空。可选 `grade_level`、`kindergarten`、`class_name`、`age`、`gender`、`notes`。编号按大小写区分且唯一，重复返回 409。同名允许独立建档。 |
| `GET /teacher/participants/{participant_id}` | 返回档案、UUID、创建和更新时间。 |
| `PATCH /teacher/participants/{participant_id}` | 修改请求中提供的字段，可用 `null` 清空可选字段。档案不存在返回 404。 |
| `GET /teacher/participants/{participant_id}/sessions` | 分页返回指定档案的测评记录，档案不存在返回 404。分页与教师场次列表一致。 |

新建正式场次调用 `POST /teacher/assessment/sessions`，提交已存在的 `participant_id`、已发布的 `paper_id`、稳定的 `create_request_id` 和 V1 `review_policy`。缺少新建所需的受测者身份返回 422，档案不存在返回 404。相同请求及参数返回原 Session，复用请求标识而更换档案、试卷或策略返回 409。不同请求可为同一儿童重复使用同一试卷。档案学段不限制选卷，评分继续依据冻结试卷。

`GET /teacher/sessions` 支持按 `participant_id` 筛选。教师场次列表及 `GET /teacher/sessions/{session_id}/scoring` 中的 `participant` 返回 UUID、当前编号和姓名。迁移 `0033_participants` 保留旧场次，未知归属为 `null`，旧请求仍可按原参数重传。迁移不会自动补绑，已有档案时拒绝降级以保留数据。

#### XLSX 批量导入与导出

- `GET /teacher/participants/template.xlsx` 下载空白模板。模板、导入和导出均使用一张工作表，首行按顺序填写「儿童编号、姓名、学段、幼儿园、班级、年龄、性别、备注」。儿童编号和姓名必填，年龄使用整数单元格，可选字段留空即可。
- `POST /teacher/participants/import.xlsx` 使用 multipart 的 `file` 字段并附带 `X-CSRF-Token`。儿童编号须实际保存为文本，例如 `00017`。已保存为数值的编号须在原文件中修正。成功返回 201 和 `{"created_count":2}`，全空数据行忽略。校验失败返回 422，`detail.issues` 包含 Excel 行号 `row`、字段 `field`、错误码 `code` 和原因 `message`，文件级错误的行号为 `null`。文件内重号、已有编号或并发冲突都会使整批回滚。
- `GET /teacher/participants/export.xlsx` 下载全部档案，或按档案列表的五个条件筛选，忽略 `limit` 和 `offset`。文本按字面值写入，空字段留空。无法完整写入 Excel 单元格的档案会返回带位置的 422，避免截断。

#### 主动终止测评

教师或管理员可在正式场次使用 `POST /teacher/sessions/{session_id}/terminate`，携带教师 Cookie 和 `X-CSRF-Token`，可选请求体为 `{"reason":"现场备注"}`。仅 `IN_PROGRESS` 可转为 `TERMINATED`。终止与有效儿童凭据撤销在同一事务内完成，响应包含首次终止的 `invalidated_at`、`invalidated_by` 和 `invalid_reason`。重传返回原记录，`INPUT_CLOSED` 或 `COMPLETED` 返回 409。

终止场次保留作答及已有证据，正式结果保持空值。终止前的创建请求仍返回同一场次。需要重新测评时使用新创建请求。后台跳过终止场次待派发任务，已进入外部派发边界的任务仍按原证据和租约合同处理。

#### 施测访问凭据

管理方调用 `POST /teacher/assessment/sessions/{session_id}/access-token` 明确签发高熵 Session Bearer Token。明文只在这次响应中返回，数据库仅保存摘要，响应禁止缓存；通过受控渠道将 Token 交给施测端，不将其写入 URL、日志或仓库。每次调用都是**追加签发**：之前的 Token 继续有效，不隐式轮换或限制设备数量。若响应丢失或 Token 遗失，管理方再次签发新的 Token；数据库无法恢复旧明文。签发响应包含 `credential_id`，用于管理该凭据。

凭据泄漏时，教师或管理员登录后调用 `GET /teacher/assessment/sessions/{session_id}/access-tokens` 查询凭据身份、签发与撤销时间和有效状态；响应不包含 Token 或摘要。确认单个泄漏凭据时，调用 `POST /teacher/assessment/sessions/{session_id}/access-tokens/{credential_id}/revoke` 撤销；无法识别泄漏凭据时，调用 `POST /teacher/assessment/sessions/{session_id}/access-tokens/revoke-all` 撤销该场所有当前有效凭据。两种撤销均可重复调用。随后可显式追加签发新 Token，并通过安全渠道交付给施测端。

撤销只改变后续访问资格，不重置 Session 或作答进度；新凭据可恢复原有 Attempt 与 Submission。撤销不会取消已经完成认证并开始读取的在途只读请求，也无法删除客户端下载的资源。不要将 Token 或摘要写入 URL、日志或仓库。

施测端使用对应 Token 调用 `GET /assessment/sessions/{session_id}`，返回当前 Attempt、是否有当前 Submission、可用业务动作及关闭／正式成绩状态。Session Token 不能用于其他 Session 或教师管理接口。所有施测请求（包括音频和图片）通过 `Authorization: Bearer <token>` 传递凭据，不使用 URL 查询参数；响应中的资源路径也需要携带同一凭据。

选择题施测接口以 `/assessment/sessions/{session_id}` 为前缀：

- `GET /tasks/{session_task_id}/content` 返回冻结题干、中性 A/B/C 选项、图片与音频资源路径；`GET` 相应路径读取经摘要校验的二进制内容。
- `GET /tasks/{session_task_id}/attempt` 恢复当前 Attempt 和播放事实；`POST` 同一路径开始或返回当前 Attempt，不会隐式重做。
- `POST /tasks/{session_task_id}/playbacks` 接受 `attempt_id`、稳定 `request_id`、`kind`（`GUIDE`、`INITIAL_PROMPT`、`USER_REPLAY` 或 `TECHNICAL_RETRY`）；技术重试携带原播放的 `retry_of_id`。`POST /tasks/{session_task_id}/playbacks/{playback_id}/finish` 接受 `attempt_id` 和布尔值 `completed`，明确报告完成或失败。刷新后应查询既有播放事实，不自动确认成功。
- `POST /tasks/{session_task_id}/submissions/instruction` 接受 `attempt_id`、稳定 `submit_request_id` 和 `selected_choice_id`（A/B/C）；返回 `ACCEPTED` 只表示正式接收，成绩尚未必生成。
- `POST /tasks/{session_task_id}/redo` 接受稳定 `redo_request_id`，显式切换当前 Attempt。旧播放正在进行时也可重做，客户端应停止旧音频；旧回执不能改变新 Attempt。
- `POST /close` 接受稳定 `close_request_id`；未完成时返回 409 和缺失题目，成功返回 `INPUT_CLOSED` 与 Manifest 身份，后续评分异步进行。

结构非法返回 422，凭据无效返回 401，题目或资源不存在返回 404，状态或幂等请求冲突返回 409。写操作的请求标识在网络重试时应保持不变。

### 跟读与问答录音及正式提交

跟读题和问答题通过同一冻结题目和播放接口取得题干与 GUIDE／INITIAL_PROMPT／USER_REPLAY 事实，并共用以下录音接口。`POST /tasks/{task_id}/recordings` 使用 `attempt_id` 与稳定 `request_id` 开始录音；`GET /tasks/{task_id}/recordings` 恢复当前 Attempt 的录音状态，`POST /tasks/{task_id}/recordings/{recording_id}/cancel` 使用 `attempt_id` 取消尚未完成的操作。取消后可用新请求身份重新录制；显式整题重做会放弃旧 Attempt，旧上传不能作用于新 Attempt。

完成录音后，以原始二进制请求体向 `POST /tasks/{task_id}/recordings/{recording_id}/content` 上传，使用 `X-Attempt-Id` 标识 Attempt、`Content-Type: audio/wav` 等 `audio/*` 类型标识客户端实际媒体格式，并携带 Session Bearer Token。当前服务记录声明的媒体类型并校验非空内容与 SHA-256，尚未验证各客户端编码与后续评价供应商的兼容性，不将 WAV 固定为唯一格式。同一录音操作的相同字节与媒体类型可以重传；不同内容或类型会冲突。已保存音频可通过返回的受保护内容路径读取；上传完成不等于正式提交。

跟读题使用 `POST /tasks/{task_id}/submissions/repetition`，问答题使用 `POST /tasks/{task_id}/submissions/qa`；两者均接受 `attempt_id`、`recording_id`、稳定 `submit_request_id`，验证各自题型、当前 Attempt、播放事实和录音文件后正式提交。播放和录音互斥；提交后可继续下一题，无须等待评价或转写。封卷后不接受新的作答或提交；已接受的相同提交请求仍可幂等重传。Session 查询及录音查询可恢复服务端权威状态。

录音默认保存在私有 `uploads/recordings`，可通过 `RECORDING_ROOT` 指向受操作系统权限保护的私有持久目录，所有服务和评价 Worker 必须访问同一目录；不可公开静态托管。文件按内容摘要不可覆盖保存，数据库只记录引用及摘要；保存成功但数据库事务失败时可能留下未引用文件，当前没有自动清理。必要评价适配器根据 Submission 的录音身份核对所属 Attempt、读取并校验私有录音，再使用冻结题目版本和评价合同；未声明的评价来源不会调度。本次持续运行接入使用模拟供应商，生产媒体兼容性仍需实测。

问答题的 ASR、文本评价和声学评价各自遵循试卷冻结的需求，不因题型自动启用 ISE。评价需求可通过 `depends_on: {"requirement_index": 2, "source": "<asr-source>", "version": "<asr-version>"}` 显式引用同一计划中的一项 ASR 需求；索引只是示例，发布预检会校验索引及来源版本，且该上游必须是独立的识别合同。未声明依赖的来源仍可独立运行。

识别合同的 `recognition_result` 必须是确定性的纯解析函数，将实际原始结果解析为 `{"status":"TEXT","text":"..."}` 或 `{"status":"NO_TEXT","text":null}`；下游合同以 `accepts_no_text` 明确声明是否接受后者。未就绪的上游及不接受的无可信文本使下游保持等待，不生成虚构文本或零分。Worker 在领取下游时校验同一 Submission、冻结题目与录音身份，将上游 Job、RawEvaluation、合同版本和输入指纹写入输入引用，并把识别状态和文本纳入输入指纹；适配器分别通过 `InputSnapshot.refs["asr"]` 和 `InputSnapshot.payload["asr"]` 读取上游身份与识别状态。重试不得更换已冻结输入；身份冲突会拒绝领取并在等待作业中记录 `INPUT_IDENTITY_CONFLICT` 诊断。

ASR 适配器可用 `recording_input()` 取得所属录音身份、摘要、存储引用及声明的媒体类型，并在事务外读取、校验实际文件。媒体类型声明不代表编码、采样率或声道已通过验证；真实供应商适配器须按其合同验证。正式评价 Worker 已装配 Qwen3-ASR-Flash 和 QA 文本适配器，受控测试音频不能代表生产兼容性。该依赖能力仅处理显式声明的识别上游，不是通用工作流引擎。

### 录音技术检查与按需转换

原始录音是不可变作答证据，继续按上传时的摘要保存在 `RECORDING_ROOT`；上传和正式提交不依赖音频工具。后台适配器可在 `resolve_inputs()` 事务中仅调用 `recording_input()`，将录音 ID、摘要、声明媒体类型，以及其评价合同要求的 `AudioSpec`（目标 WAV 编码、采样率、声道、处理版本和 FFmpeg/FFprobe 版本）放入冻结输入。领取后，在 `evaluate()` 的事务外调用 `prepare_audio()`；适配器须把返回的 `PreparedAudio` 来源信息保存到自己的 RawEvaluation 合同中，并把 `AudioError.code` 映射为 Worker 的 `KnownFailure`。处理失败只产生技术失败，不代表 ASR 无文本、零分或儿童须重新录音。处理成功本身也不是评价结果。

`AudioTools(ffmpeg=..., ffprobe=..., timeout=..., max_input_bytes=..., max_decoded_bytes=...)` 由服务端可信配置构造；默认从 PATH 查找 `ffmpeg` 和 `ffprobe`，默认超时 60 秒、输入及解码输出技术预算各 1 GiB，部署可调整这些技术预算。工具版本可通过 `tools.version()` 和 `tools.version(probe=True)` 获取；必须与冻结规格一致，升级工具应发布新处理版本并保留旧版本执行环境。调用方自行提供受保护的独立 `RecordingStore` 派生目录，所有相关 Worker 必须能访问相同的原始和派生目录；禁止公开托管。派生副本以内容摘要寻址，另以原始摘要、目标规格和工具版本索引；复用时重新校验摘要及解码结果。原始录音不会被覆盖或删除，也没有自动清理。

检测以私有录音字节而非声明 MIME 或扩展名为准，使用 FFprobe 检查真实容器和音频流，再通过 FFmpeg 完整解码验证；报告已解码采样时长，并单独保留容器报告的时长（若可得）。当前目标转换支持调用方指定采样率及声道的 WAV PCM S16LE／S24LE；匹配且解码有效时直接复用原始文件。FFmpeg 通过仅允许 `pipe` 输入的子进程接收私有副本，不允许音频引用网络资源。需要随机访问的部分容器可能无法经管道处理，会返回技术失败；客户端声明、人工构造的 WAV/MP3 和本地 FFmpeg 测试不能证明真实设备及供应商兼容性。


### Qwen3-ASR-Flash

已注册 `dashscope-qwen3-asr` / `1` 的 QA 识别合同，使用 DashScope SDK 同步多模态接口。正式评价 Worker 仅对冻结计划明确声明的识别来源调用该适配器。

合同 `parameters` 必须完整冻结 `model`（`qwen3-asr-flash`）、`region`（`cn-beijing`、`ap-southeast-1` 或 `us-east-1`）、可信 `workspace`、布尔值 `enable_itn`、可空的 `language` 和 `audio_spec`。`audio_spec` 指定 WAV PCM S16LE、16000 Hz、单声道及处理版本、FFmpeg/FFprobe 版本。区域和工作空间确定对应阿里云专属服务地址；API Key 只从私有环境变量 `DASHSCOPE_API_KEY` 读取，不进入作业输入。录音存储和派生存储需由服务端以私有目录配置。

领取后适配器在事务外验证录音并按合同准备 WAV，以 Base64 Data URI 调用一次同步接口；源音频和生成音频时长超过 5 分钟，或 Data URI 超过 10 MB 时返回 `ASR_AUDIO_INCOMPATIBLE`，不截断或修改已保存录音。这是该供应商模型的请求兼容限制。成功且完整的响应中，非空文本为 `TEXT`，明确返回空字符串为 `NO_TEXT`；缺字段、异常结束和拒绝不作为无语音，也不伪造置信度。保存的模型名是实际请求的模型标识，响应未提供的引擎版本不猜测。来源包括请求 ID、实际返回的有限用量字段和录音派生证据。

认证、权限、配额、请求不合法及音频技术错误记录为 `FAILED`；网络中断、超时和无法确定结果的供应商错误记录为 `UNKNOWN`。SDK 关闭自动重试；UNKNOWN 须通过既有显式确认恢复机制处理。Worker 租约需覆盖音频准备与供应商请求超时，否则可能因租约过期保守记为 UNKNOWN。成功结果和正式成绩不会因后台重启而重算。

本次持续运行接入未执行真实供应商在线测试。仅在明确授权一次可能收费的调用且配置合法密钥后，可运行 `python -m app.evaluation.asr_smoke --region cn-beijing --workspace <WORKSPACE_ID> --confirm-paid-call`；命令只生成一秒人工静音音频，单次请求，不输出识别全文、密钥或音频。默认测试和 CI 不运行该命令。

参考：[Qwen-ASR API](https://help.aliyun.com/zh/model-studio/qwen-asr-api-reference)、[音频规格](https://help.aliyun.com/zh/model-studio/non-realtime-speech-recognition-user-guide)。


### QA 文本评价候选合同

`QwenQAText` 提供 Qwen-Plus 的 DashScope 同步文本接口，使用非思考模式和 JSON Object 输出，并在服务端严格校验结构、数值、重复键及有限数字。`qwen-qa-text-candidate` / `test-v1` 是测试 Registry 使用的历史候选合同，绑定 `qa-text-candidate-v1` 系统 Prompt 及 SHA-256。生产插件 `trial_2026 / 1.0.0` 使用已确认的 `qa-text-evaluation/1` 正式合同。

测试 Registry 可显式声明同一 Submission 的 ASR 上游依赖及 `accepts_no_text=False`。题目版本、学段、题干、文字材料、参考答案、评分说明、图片是否存在、Prompt 版本与摘要、模型和请求参数均进入冻结输入；儿童识别文本和题目材料作为 User 数据，不作为系统指令。纯文本模型不会接收图片，也不应猜测图片内容。ASR 未完成或失败时下游等待；ASR 明确无文本时下游等待并记录 `ASR_NO_TEXT_NOT_ACCEPTED`，不生成零分。冻结合同或 Prompt 不可用时记录 `EVALUATION_CONTRACT_UNAVAILABLE`，不会替换为最新版本。

模型和工作空间、地域、JSON 模式及温度由已发布计划固定，API Key 只从私有环境变量 `DASHSCOPE_API_KEY` 读取。一个领取对应一次外发，SDK 禁用自动重试；明确拒绝为 FAILED，返回内容不符合合同为 INVALID，超时及结果未知为 UNKNOWN。后续复核资格仍由冻结 ReviewPolicy 裁决。Worker 租约需要覆盖供应商请求超时。

历史候选流程使用测试替身验证，模型评分质量仍需实测。只有明确授权一次可能收费的调用并配置合法密钥后，才可执行 `python -m app.evaluation.qa_text_smoke --region cn-beijing --workspace <WORKSPACE_ID> --confirm-paid-call`。该命令只使用人工虚构的题目和回答，不进入普通 pytest 或 CI，不输出 Prompt 或完整回答。

参考：[Qwen Chat API](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions)、[结构化输出](https://help.aliyun.com/zh/model-studio/qwen-structured-output)、[地域](https://help.aliyun.com/zh/model-studio/regions)。

## 本地语音评价测试工作台

问答和跟读的离线测试、候选评价授权、启动命令与旧库迁移说明见[本地 QA 测试工作台](docs/testing/UI_02_WORKBENCH.md)。工作台独立运行，默认关闭收费调用。
