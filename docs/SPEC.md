# 双语工卡流式协议与接口规范 (`docs/SPEC.md`)

## 1. 线缆协议语法规范

工卡流采用 UTF-8 编码文本帧（允许流首携带可被跨块切分的 UTF-8 BOM `\xef\xbb\xbf`），每条工步由工步头、英文原文段、中文批注段、结构化参数/校验块以及结束标记顺序构成：

```text
STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=gt1-0102]
[EN] Tighten stage-1 tie-bolt nut to 1,420.5 N·m in cross pattern.
[ZH] 按交叉顺序将一级拉杆螺母拧紧至 1,420.5 N·m。
<<TORQUE val=1,420.5 unit=N·m tol=3.5% seq=2/12>>
<<CHECKPOINT code=TRQ-02 witness=HOLD>>
ENDSTEP
```

### 1.1 词法元素定义

| 元素 | 语法形式 | 说明 |
|---|---|---|
| 工步头 | `STEP <MM>.<NN>` | `MM` 为大修章节号（1–99），`NN` 为章内工步号（1–999），归一化为两位章节+两位工步（如 `01.02`）。 |
| 属性标签 | `[KEY=VALUE]` 或 `[KEY="quoted \"val\""]` | 支持转义字符 `\"`、`\\`、`\[`、`\]`；方括号嵌套深度不得超过配置上限（默认 4）。 |
| 英文原文段 | `[EN] <正文>` | 原厂拆检步骤说明，可跨多行，支持组合字符与特殊符号（如 `⚠️`、`℃`、`e\u0301`）。 |
| 中文批注段 | `[ZH] <正文>` | 现场双语作业批注，支持多字节 UTF-8 汉字、千分位数值及技术单位。 |
| 力矩参数块 | `<<TORQUE val=<num> unit=<unit> tol=<pct>% [seq=k/n]>>` | `val` 支持千分位逗号（如 `1,420.5`）；`unit` 支持 `N·m`、`Nm`、`ft-lb`、`ft·lb`、`kgf·m`、`kgf-m`、`in-lb`。 |
| 校验点块 | `<<CHECKPOINT code=<id> witness=<level>>>` | `witness` 取值：`INFO`、`QA`、`WITNESS`、`HOLD`。 |
| 工步结束符 | `ENDSTEP` | 独占行终止当前工步并触发状态机封装或提交裁决。 |

### 1.2 力矩单位换算基线（高精度十进制）

所有力矩数值统一使用 `decimal.Decimal` 换算至国际单位 `N·m`（保留 4 位小数）：

- `1 N·m` (`Nm`) = `1.0000 N·m`
- `1 ft-lb` (`ft·lb`) = `1.3558179483 N·m`
- `1 kgf·m` (`kgf-m`) = `9.8066500000 N·m`
- `1 in-lb` (`in·lb`) = `0.1129848290 N·m`

## 2. 状态机转移与异常隔离规则

### 2.1 四态顺序状态机

1. `IDLE` → `STEP_HEADER`：收到合法 `STEP MM.NN`。
2. `STEP_HEADER` → `EN_SOURCE`：收到 `[EN]` 标记。
3. `EN_SOURCE` → `ZH_ANNOTATION`：收到 `[ZH]` 标记（若为 `KIND=NOTE` 且非 `HOLD`，立即发出英文段早吐事件）。
4. `ZH_ANNOTATION` → `CHECKPOINT_VERIFY`：收到 `<<TORQUE ...>>` 或 `<<CHECKPOINT ...>>`（若为 `KIND=NOTE` 且无校验块，允许直接响应 `ENDSTEP` 完结）。
5. `CHECKPOINT_VERIFY` → `IDLE`：收到 `ENDSTEP`，输出完整工步草案。

### 2.2 异常隔离码

| 错误码 | 触发场景 | 处理方式 |
|---|---|---|
| `UTF8_INVALID_SEQUENCE` | 孤立续字节、超长编码、UTF-16 代理区或 EOF 截断多字节序列 | 写入偏移与十六进制片段，注入 `\ufffd` 保持偏移对齐并继续解码 |
| `LEX_NESTING_OVERFLOW` | 属性/标签括号嵌套超过 `max_nesting_depth` | 标记词法故障并进入重同步 |
| `LEX_UNCLOSED_BLOCK` | `<<...>>` 或引号跨行/至 EOF 未闭合 | 隔离当前残帧并重同步至下一 `STEP` |
| `FSM_ILLEGAL_TRANSITION` | 乱序段落（如未收 `[EN]` 直接进入 `<<TORQUE>>`、重复 `[EN]` 等） | 切入 `DESYNC`，跳过残余内容直至下一 `STEP` 锚点 |
| `FSM_TRUNCATED_EOF` | 流结束时存在未闭合工步 | 隔离未完成残步，不推进已签水位 |
| `STEP_SEQUENCE_GAP` | 工步号跳跃（如水位 `01.02` 后收到 `01.04`） | 隔离跳步，保持原水位等待缺省工步 |
| `STEP_TOO_LATE` | 落后水位超过 `late_window_steps` | 隔离过时工步 |
| `TORQUE_OUT_OF_SPEC` | 换算后力矩值或公差百分比超出当前手册部件范围 | 阻断签认并隔离 |
| `BILINGUAL_MISMATCH` | 关键工步缺少 `[EN]`/`[ZH]` 或双语所引力矩值与 `<<TORQUE>>` 冲突 | 阻断签认并隔离 |
| `STALE_MANUAL_VERSION` | 会话绑定手册版本落后于当前激活版本或已回滚版本 | 丢弃未提交残步并拒绝落库 |

## 3. 工步号续接与迟到窗口规则

- 当前会话水位为 `(last_major, last_minor)`（初始为 `(0, 0)`）。
- 正常顺序续接：`(last_major, last_minor + 1)` 或新章节首步 `(last_major + 1, 1)`，标注为 `ON_TIME`。
- 迟到窗口回补：同章节内满足 `0 < last_minor - minor <= late_window_steps` 且该工步尚未签认时，标注为 `LATE_WINDOW` 并允许入账，但不回退当前水位。
- 幂等重放：相同 `idempotency_key` 与相同内容摘要返回既有签认记录（`deduplicated=true`）；相同键但内容摘要不同则拒绝并报 `IdempotencyConflictError`。

## 4. CLI 与 HTTP 接口契约

### 4.1 CLI 子命令

- `python3 -m turbine_taskcard_nlp.cli demo [--data-dir PATH]`
- `python3 -m turbine_taskcard_nlp.cli bench [--items 600] [--data-dir PATH]`
- `python3 -m turbine_taskcard_nlp.cli fuzz [--seed 42] [--iterations 40] [--data-dir PATH]`
- `python3 -m turbine_taskcard_nlp.cli serve [--host 0.0.0.0] [--port 8000] [--data-dir PATH]`

### 4.2 HTTP JSON 端点

- `GET /healthz` → `200 {"ok": true, "service": "turbine_taskcard_nlp", "active_manuals": ..., "sessions": ...}`
- `GET /routes` → `200 {"ok": true, "routes": [...]}`
- `GET /api/v1/manuals?manual_id=...` → 返回手册历史版本与当前激活版本
- `POST /api/v1/manuals` → 注册或切换手册版本并传播至活跃会话
- `POST /api/v1/sessions` → 创建机组工卡流会话
- `POST /api/v1/sessions/ingest` → 向指定会话投喂工卡文本/Base64 字节块并可选 `eof=true`
- `GET /api/v1/sessions/cards?session_id=...` → 返回会话状态、已签执行卡、早吐记录与隔离清单
- `POST /api/v1/sessions/rebind` → 将旧版挂起会话重新绑定至最新激活手册版本
