# ISE 跟读原始评价合同（离线验证）

来源 `iflytek-ise/1` 仅用于正式 Repetition Submission。请求类别 `read_sentence` 或 `read_word` 来自冻结 EvaluationPlan，参考文本取冻结 TaskRevision 的 `reference_answer`。请求保留 `group`、音频处理规格和协议版本。`read_sentence` 沿用可选 `grade`，`read_word` 的 `grade` 冻结为 `null` 且不发送。词语评价专项测试使用依据官方合同构造的 XML、合成音频和模拟 WebSocket。学前儿童的适用性待专项验证。

录音由 RecordingStore 校验身份和摘要，使用 AudioTools 按冻结 AudioSpec 准备 16 kHz、16 位、单声道 PCM。讯飞[流式协议](https://www.xfyun.cn/doc/Ise/IseAPI.html)使用签名 WebSocket，依次发送参数帧、音频帧和结束帧；普通版 HTTP 接口已下线。凭据从 `IFLYTEK_ISE_APP_ID`、`IFLYTEK_ISE_API_KEY`、`IFLYTEK_ISE_API_SECRET` 私有环境读取，签名 URL 不进入持久化结果或日志。

成功的 RawEvaluation 记录供应商原始分、可选维度、逐层字段、XML、请求参数和音频来源；缺失维度保持空值，不换算正式成绩。拒识及非零 `except_info` 为 FAILED，不保存可评分 payload；对应执行的不可变 `EvaluationDiagnosticEvidence` 保存拒识原因、逐层信息、必要 XML 和来源，与 RawEvaluation 和 Job 同事务提交。供应商明确报错记为 FAILED，非法结果为 INVALID，外发结果不明为 UNKNOWN。UNKNOWN 仅允许明确接受不确定性后重试；重试追加执行证据。诊断证据不参与评分资格，不能向儿童公开完整 XML。

迁移 `0028_evaluation_diagnostics` 为诊断证据建立一对一外键和不可变触发器，存在证据时禁止降级丢弃历史。正式 Registry 已注册 ISE 评价合同，通用后台 Worker 已组装 `iflytek-ise/1` 适配器。正式试卷仍需由所选的评分插件声明评价需求。历史真实链路验证使用成人合成录音和句子类别，本轮回归使用离线替身。
