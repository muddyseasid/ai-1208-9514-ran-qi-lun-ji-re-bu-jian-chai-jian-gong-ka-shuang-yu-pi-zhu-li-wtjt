> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 燃气轮机热部件拆检工卡双语批注流式解析与工步号续接 (`turbine_taskcard_nlp`)

面向重型燃气轮机透平叶片、静叶环及拉杆螺栓等热部件大修拆检工卡的增量双语批注流式解析引擎。系统基于 Python 3.11 纯标准库实现，支持任意字节边界切分的增量状态机解析、工步序号连续续接与迟到窗口标注、螺栓力矩单位换算与工艺手册版本核验、一般说明早吐与关键力矩工步缓冲签认裁决、畸形半包隔离重同步以及 SQLite WAL 持久化检查点账本。

## 核心架构

源码位于 `src/turbine_taskcard_nlp/`，由 8 个物理独立的业务子包与顶层编排器组成（严格有向无环依赖，零第三方依赖）：

- `turbine_card_sqlite`：SQLite WAL 工卡会话检查点、工艺手册版本表、已签工步账本与隔离日志持久化底座。
- `bilingual_utf8_bridge`：跨块 UTF-8 多字节流组装、流首 BOM 清除、非法续字节恢复、可选 GB18030 历史工卡回退探测及字节/字符偏移对齐。
- `step_annotation_lexer`：增量字符词法扫描器，识别 `STEP` 工步头、属性键值、`[EN]`/`[ZH]` 双语段、`<<TORQUE ...>>`、`<<CHECKPOINT ...>>` 及 `ENDSTEP`，执行转义与嵌套深度保护。
- `taskcard_step_fsm`：工步头 / 英文原文 / 中文批注 / 校验点四态顺序状态机，处理非法状态转移与截断尾包诊断。
- `torque_step_guard`：工步号连续续接、迟到窗口判定、多单位力矩（`N·m` / `ft-lb` / `kgf·m` / `in-lb`）精确换算、双语数值一致性核查与手册版本校验。
- `desync_step_quarantine`：乱码半包、跳步、未闭合双语批注与超限力矩帧隔离入账，并重同步定位至下一有效 `STEP` 边界。
- `card_emit_policy`：一般说明分段早吐与关键螺栓力矩步骤双语齐全后缓冲释放裁决，协同乐观锁与幂等键原子提交签认工步。
- `overhaul_stream_mux`：多机组并发会话隔离、有界读缓冲与背压节流、工艺手册换版失效传播与端到端流式管线调度。

## 快速运行

### 1. 运行全部单元测试（零第三方依赖）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令

```bash
# 运行典型燃机拆检工卡双语批注流演示
PYTHONPATH=src python3 -m turbine_taskcard_nlp.cli demo

# 运行流式吞吐、P95 时延与峰值内存基准测试
PYTHONPATH=src python3 -m turbine_taskcard_nlp.cli bench --items 600

# 运行逐字节 / 随机分块 / 整包等价性与畸形流隔离对抗测试
PYTHONPATH=src python3 -m turbine_taskcard_nlp.cli fuzz --seed 42 --iterations 40

# 启动标准库多线程 HTTP 服务
PYTHONPATH=src python3 -m turbine_taskcard_nlp.cli serve --host 0.0.0.0 --port 8000
```

### 3. Docker Compose 启动

```bash
docker compose up -d --build
curl http://127.0.0.1:18343/healthz
curl http://127.0.0.1:18343/routes
```

## HTTP API 端点

- `GET /healthz`：健康检查与数据库连通状态。
- `GET /routes`：返回全部已注册接口清单。
- `POST /api/v1/manuals`：注册或激活新版本大修工艺手册并触发旧版会话失效传播。
- `GET /api/v1/manuals`：查询工艺手册各版本与当前激活版本。
- `POST /api/v1/sessions`：为指定燃机机组创建拆检工卡流会话。
- `POST /api/v1/sessions/ingest`：向指定会话增量投喂 UTF-8 工卡字节块（支持分段追加与结束冲刷）。
- `GET /api/v1/sessions/cards`：查询指定会话的已签认执行卡、早吐说明段、隔离记录与当前水位。
- `POST /api/v1/sessions/rebind`：手册换版后将挂起会话重新绑定至最新激活手册版本。

## 设计与规范文档

- 架构与状态传播设计：[docs/DESIGN.md](docs/DESIGN.md)
- 流协议语法与数据契约：[docs/SPEC.md](docs/SPEC.md)
