# 系统架构设计 (`turbine_taskcard_nlp`)

## 1. 业务背景与系统目标

重型燃气轮机（如 9FA、M701F 等级）热部件大修现场涉及透平一级动叶、静叶环、燃烧室过渡段与转子拉杆螺栓等关键部件的拆检作业。现场工卡流包含原厂英文工艺原文与现场工程师实时录入的中文双语批注，以及螺栓力矩参数和质检见证点。

由于工业手持终端与串口采集网关在弱网环境下会按任意字节数分片发送工卡流，系统必须满足以下工程约束：

1. **任意字节切分等价性**：同一 UTF-8 工卡字节流无论是逐字节输入、按随机分块（1..17 字节）输入还是整包一次性输入，解析产出的工步事件、字节/字符偏移、早吐说明段、签认结果与隔离记录必须完全一致。
2. **有界内存与线性吞吐**：流式缓冲采用可变字节数组配游标压缩与分段列表拼接，禁止重复全量字符串拷贝，按会话强制执行未读字节配额与单帧上限。
3. **风险分级早吐与缓冲裁决**：普通巡检说明（`KIND=NOTE` 且非 `HOLD` 见证点）在英文或中文段落闭合时即时早吐；涉及关键螺栓力矩（`KIND=TORQUE`）、间隙测量（`KIND=CLEARANCE`）或停工待检（`witness=HOLD`）的步骤必须缓冲至双语批注完整、工步号续接合规、力矩换算落入工艺公差带且手册版本一致后方可原子签认。签认前还须核对：部件在手册中有条目（否则 `UNKNOWN_COMPONENT`）、预紧/终紧阶段可判定（预紧可低于终紧下限但不得超上限，历史工卡歧义按手册策略处理）、同一工步前序读数无过扭或非法单位、间隙工步含 `WITNESS/HOLD` 见证点；上述判定与落库均绑定同一手册版本。
4. **工艺手册版本传播与旧版拦截**：大修工艺手册由 SQLite WAL 持久化底座维护版本号；换版升级或回滚时，已绑定旧版本的活跃会话内尚未完结的残余半步将被即时失效并隔离，阻断旧版参数混入新版执行卡。

## 2. 模块划分与有向无环依赖（DAG）

```
                   ┌──────────────────────┐
                   │ overhaul_stream_mux  │  多机组并发接入、有界缓冲与背压
                   └──────────┬───────────┘
                              │
        ┌─────────────────────┼─────────────────────┐
        ▼                     ▼                     ▼
┌──────────────────┐  ┌──────────────────┐  ┌───────────────────────┐
│ card_emit_policy │  │ taskcard_step_fsm│  │ bilingual_utf8_bridge │
└────────┬─────────┘  └────────┬─────────┘  └───────────┬───────────┘
         │                     ▼                        │
         │            ┌───────────────────────┐         │
         │            │ step_annotation_lexer ├─────────┘
         │            └───────────────────────┘
         ├─────────────────────┐
         ▼                     ▼
┌─────────────────────┐ ┌────────────────────────┐
│ torque_step_guard   │ │ desync_step_quarantine │
└──────────┬──────────┘ └───────────┬────────────┘
           │                        │
           └───────────┬────────────┘
                       ▼
            ┌─────────────────────┐
            │ turbine_card_sqlite │  SQLite WAL 持久化底座
            └─────────────────────┘
```

各子包仅通过各自的 `contracts.py` 与 `service.py` 公开接口衔接，依赖关系严格无环：

- `turbine_card_sqlite`：零内部模块依赖，负责 `manual_revisions`、`overhaul_sessions`、`signed_steps` 与 `quarantine_records` 四张事务表、WAL 并发控制、乐观锁版本号及幂等键去重。
- `bilingual_utf8_bridge`：零内部模块依赖，实现逐字节 UTF-8 状态机、跨块流首 BOM 剥离、多字节中文/Emoji/组合字符偏移映射、非法续字节恢复及可选 GB18030 两字节历史文本回退。
- `step_annotation_lexer`：依赖 `bilingual_utf8_bridge.contracts`，实现字符级增量词法扫描，处理转义字符、带引号属性、嵌套括号深度上限及精确字节/字符跨度标注。
- `taskcard_step_fsm`：依赖 `step_annotation_lexer.contracts`，实现工步头（`STEP_HEADER`）→ 英文原文（`EN_SOURCE`）→ 中文批注（`ZH_ANNOTATION`）→ 校验点（`CHECKPOINT_VERIFY`）四态顺序状态机与非法转移诊断。
- `torque_step_guard`：依赖 `taskcard_step_fsm.contracts` 与 `turbine_card_sqlite.contracts`，执行工步号连续续接判定、迟到窗口标注、力矩单位高精度换算与双语数值一致性核查。
- `desync_step_quarantine`：依赖上述契约及 `turbine_card_sqlite.service`，负责隔离乱码段、未闭合批注、跳步与超差力矩帧，并驱动流重同步至下一合法 `STEP` 锚点。
- `card_emit_policy`：依赖 `taskcard_step_fsm`、`torque_step_guard`、`desync_step_quarantine` 与 `turbine_card_sqlite`，裁决普通说明早吐与关键力矩缓冲释放，完成事务签认。
- `overhaul_stream_mux`：编排上述流水线，维护按 `session_id` 隔离的有界字节缓冲、背压阈值及手册换版广播。

## 3. 跨模块状态与版本传播链路

1. **手册建版与激活**：`turbine_card_sqlite` 在单一事务内写入新版本工艺手册并将其置为 `is_active = 1`，同步将旧版本置为非激活。
2. **会话版本绑定**：`overhaul_stream_mux` 创建机组拆检会话时读取当前激活手册版本号，写入 `overhaul_sessions.bound_manual_version` 并在内存会话槽中缓存版本快照与已签工步水位。
3. **流水线解析与核验**：字节块依次流经 `bilingual_utf8_bridge` → `step_annotation_lexer` → `taskcard_step_fsm`，生成的草案或分段事件携带会话绑定版本号进入 `torque_step_guard` 与 `card_emit_policy`。
4. **换版失效与重绑定**：当工艺手册升级或回滚时，`overhaul_stream_mux` 触发 `propagate_manual_version`，立即冻结旧版会话，将内存中尚未闭合的半工步送入 `desync_step_quarantine`（标记 `STALE_MANUAL_VERSION`），且 `turbine_card_sqlite` 在签认事务内二次核对手册版本与 `revision_seq` 乐观锁，彻底杜绝旧版残步落库。现场人员通过显式重绑定接口切换至新版手册后，保留历史已签工步水位继续续接后续工步。

## 4. 并发、持久化与只读运行安全

- SQLite 启用 `journal_mode=WAL`、`synchronous=NORMAL`、`foreign_keys=ON` 与 `busy_timeout=5000`。
- 所有签认写入均在 `BEGIN IMMEDIATE` 事务内校验 `idempotency_key`（同键同负载幂等复用，同键异负载报冲突）、当前激活手册版本号以及 `overhaul_sessions.revision_seq` 乐观锁。
- 运行数据目录默认通过 `DATA_DIR` 环境变量或系统临时目录配置，源码树可在只读挂载环境下直接运行全部测试与 CLI 命令。
