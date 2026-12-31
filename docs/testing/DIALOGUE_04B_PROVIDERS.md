# Dialogue 作答过程供应商联调

从 backend 目录使用与 HTTP 相同的数据库和媒体根目录。正式入口会产生外部请求和费用，只在已授权的联调环境运行。一次调用消费指定 Attempt 的当前待处理操作，直到等待播放、等待提交、故障停止或没有可领取操作。下一次上传或人工恢复后需再次调用。服务内可调用 DialogueWorker.run_once() 领取一项全局操作。

```powershell
python -m app.task_types.dialogue_providers $attemptId --region $region --workspace $workspace --config-json $ttsConfig
```

- `DATABASE_URL`、`RECORDING_ROOT`、`FIXED_AUDIO_ROOT` 指向对应测评环境，确保 ffmpeg 和 ffprobe 可用。
- 环境变量 `DASHSCOPE_API_KEY` 用于 Qwen ASR 和 CosyVoice。地域及工作空间参数用于 ASR，也作为 TTS 的默认值。沿用现有 CosyVoice 非敏感 JSON 配置，含 provider、model、voice、version、speed、format、sample_rate。使用已开通的模型和音色，provider 为 dashscope，version 为 cosyvoice-sdk-v2，format 为 wav。
- 通过已有管理员接口 `/teacher/llm-provider` 选择当前 Qwen 或 DeepSeek 文本服务。Worker 需要与管理端相同的 `VNEXT_LLM_PROVIDER_ENCRYPTION_KEY`。更改全局选择也影响其他使用该配置的任务。不要在命令行传递密钥。
- `DIALOGUE_PROMPT_FILE` 指向 UTF-8 系统提示词。每次追问重新读取。提示词需说明根据 history 和 ai_followup_scope 提出下一问，明确要求只返回 JSON 对象，例如 `{"next_question":"你们接着做了什么？"}`。轮数和结束由领域层判断。
- `DIALOGUE_AUTOMATIC_RETRIES` 未配置时为 0。调用超时、连接中断、无法确认的响应或缺少完成事件的音频流进入 EXTERNAL_OUTCOME_UNKNOWN。先核实供应商记录，接受可能重复收费后才显式传入 accept_unknown=true 重试。
- 当前 Qwen ASR 返回空文本时保留已保存回答，报 ASR_UNCONFIRMED_EMPTY。未获得明确的无人声依据时不能将该轮算作完成。

只做离线验证时使用 `python -m app.task_types.dialogue_worker $attemptId --offline-dir $sampleDir`，需要独立本机测试库 TEST_DATABASE_URL 和 asr.json、prompt.txt、question.json、question.wav 样本。正式入口不会回退到离线模式。
