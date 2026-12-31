# 本地 QA 测试工作台

工作台是独立的本机 FastAPI 进程。生产应用没有注册 `/dev/qa`。只使用虚构题目、本人已授权的成人录音或合法合成音频，不导入真实儿童数据。

## 独立启动

1. 在独立工作树中准备 Python 3.12 或 3.13、FFmpeg、FFprobe、本机 PostgreSQL 和专用空库 `test_ui02`。从仓库根目录执行以下命令。

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -e "backend[dev]"
   ```

2. 在当前进程私下设置 `TEST_DATABASE_URL`。驱动须为 `postgresql+psycopg`，使用 `127.0.0.1` 或 `::1`、显式端口及上述库名。不要使用 URL 查询参数或 PG 前缀的连接覆盖变量。确认目标库后设置一个空闲端口，可信来源须匹配它。

   ```powershell
   $env:VNEXT_QA_PORT = "8012"
   $env:VNEXT_AUTH_ALLOWED_ORIGINS = "http://127.0.0.1:8012"
   $env:VNEXT_AUTH_COOKIE_SECURE = "false"
   $env:VNEXT_QA_PAID_TESTS = "disabled"
   .\.venv\Scripts\python.exe backend/tests/manual/workbench.py --migrate
   .\.venv\Scripts\python.exe backend/scripts/create_admin.py --database-env TEST_DATABASE_URL
   .\.venv\Scripts\python.exe backend/tests/manual/workbench.py
   ```

3. 管理员创建只需执行一次，密码通过交互输入。打开 <http://127.0.0.1:8012/dev/qa> 登录。默认端口为 8000。并行运行多个本机环境时，请使用独立浏览器配置文件，避免不同端口共享同一主机的登录 Cookie。仅在本机 HTTP 测试中关闭 Secure Cookie。

新库使用本工作树的 `uploads/local-qa-workbench-ui02/` 保存固定音频、录音和派生音频。独立进程可读取本工作树的私有 `backend/.env`，已有环境变量优先。不要提交这些文件。

## 测试能力与授权

- 创建单题或双题问答、跟读场次。选择题目后核对冻结题干、参考文本及跟读参数。固定音频是测试提示音。播放完整结束后回执成功，必要交付失败可技术重试，主动重播失败后重新点击主动重听。页面刷新后可处理结果未确认的播放。
- 浏览器需授权麦克风。主动结束录音后自动上传，失败时在当前页面复用原录音重试。也可选择本地音频文件上传。正式提交与整题重做分别显式操作，重做后旧提交退出当前候选。
- 离线 Mock 手动执行。真实候选调用默认关闭。仅在已获授权的环境显式设置 `VNEXT_QA_PAID_TESTS=enabled` 后启动。每次执行前须对当前正式提交确认音频授权和可能收费，结果未知时须明确接受不确定性再重试。刷新和提交不会触发评价。页面的原始评价不代表正式分数。
- 问答候选最多调用一次 ASR 和一次文本评价。ASR 单独使用 `DASHSCOPE_API_KEY`、`VNEXT_QA_ASR_REGION`、`VNEXT_QA_ASR_WORKSPACE`。管理员通过正式全局配置选择 Qwen 或 DeepSeek，凭据需要环境提供的 `VNEXT_LLM_PROVIDER_ENCRYPTION_KEY`，切换也会影响使用该配置的其他任务。仅有效转写进入文本评价。
- 跟读候选每次授权最多一次 ISE。私有环境提供 `IFLYTEK_ISE_APP_ID`、`IFLYTEK_ISE_API_KEY`、`IFLYTEK_ISE_API_SECRET`。选择群体及可选学段，参见 [ISE 诊断说明](IFLYTEK_ISE_REPETITION.md)。
- 此版本保留 Speaking 最低时长政策设置和测试用候选评价注册、凭据读取能力。工作台页面尚无 Speaking 作答与引导流程，仅对话题支持下述多轮流程。

## 对话题单题联调

1. 按上文启动并登录管理员。选择对话题与离线 Mock，填写完整首问 F、目标轮数 G、可选引导语 E 和追问范围，点击准备单题场次。Mock 使用提示音、固定转写和追问。
2. 开始本题，按亮起的按钮依次播放 E（如有）及当前问题。结束麦克风录音会自动上传，或选择本地音频后点击使用文件、上传。保存后自动驱动当前 Attempt 的正式 Worker，直至等待下一次交互。重复播放、回答，最后显式结束本题。在状态及管理员诊断 JSON 查看断点、问答、错误和封存输入（省略存储路径）。耗时仅显示最近一次执行。
3. 刷新只查询。如处理请求中断，刷新后按可用动作继续对话处理或重试失败步骤。结果未知须明确接受可能重复收费。保存失败时复用原录音上传，原文件丢失可在允许时取消。整题重做会更换 Attempt。
4. **仅在另行获准真实联调后**，启动前设置上文问答所需的 ASR、全局文本加密及收费开关变量，另设 `DIALOGUE_PROMPT_FILE` 指向有效 UTF-8 系统提示文件，`VNEXT_QA_TTS_CONFIG` 为非敏感 JSON，例如 `{"provider":"dashscope","model":"cosyvoice-v2","voice":"替换为有效音色","version":"cosyvoice-sdk-v2","speed":1,"format":"wav","sample_rate":24000}`。在页面配置 Qwen 或 DeepSeek，再选择对话真实联调。确认仅使用已授权成人录音后才会合成固定音频。授权绑定本次创建的场次，覆盖该场多轮调用及重做，重开该场仍然有效，关闭服务端收费开关可阻止后续真实调用。固定音频创建中断时先核对场次和账单，同一请求不会重新合成；重新建场需另行确认。

## 旧环境迁移

仅在单独授权的维护窗口操作原库。先确认实际 Alembic 版本，备份数据库、工作台私有表、原工作树的 `uploads/local-qa-workbench/` 及配套密钥，并在隔离副本验证还原。旧库名 `vnext_eval02e_test` 仍使用上述旧目录名，切换工作树不会自动迁移文件。

从 `0029_asr_diagnostics` 升级会依次应用 0030、0031、0032。先在隔离副本验证新启动命令、旧场次、音频读取、冻结题目、凭据解密和授权消耗状态，再安排原库停止写入、备份、迁移与启动。私有表 `dev_qa_paid_authorizations_v2` 由工作台按需创建，不属于 Alembic。旧版工作台独立凭据不会自动迁入全局配置。回退应使用配套备份，不强制降级或清空授权记录。
