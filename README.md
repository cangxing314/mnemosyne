# Mnemosyne · 老陈铁匠铺

一个带**长期记忆**和**自我评测闭环**的 NPC Agent。你扮演一个失忆的转生者，走进边境小镇的铁匠铺，和铁匠老陈（陈铁山）说话——他记得你上次说过什么、叫什么名字、住哪；你砍价他会不客气，你打听学徒阿福他会一层层才肯说。

名字取自记忆女神 Mnemosyne。项目解决的问题：**让 LLM NPC 真正"记得住人"，并且这件事能被量化验证。**

> - **记忆与来源**：原话、来访和交付有事件记录。事实带来源和版本，玩家改口后旧版本退出检索。
> - **工具行动与回执**：铜牌交付、线索撤回和工单确认会改变存档。查看回执可以核对台词与实际结果。
> - **可复现评测**：现版短评测含 29 个场景。历史消融、跨模型对比和玩法评测分开记录，包含各自的实际样本数。
>
> [启动并试玩](#快速开始) ｜ [两条试玩路线](#两条试玩路线) ｜ [玩法对照评测](#玩法对照评测)

![老陈铁匠铺界面](assets/screenshot.png)

> 截图：左边立绘、右边对话。三轮对话——玩家报上名字，第三轮回头问"我叫什么"，老陈答"林风。你方才自己说的。"

---

## 与常见方案的区别

- **同一个 Agent 处理自由对话与规则行动**。自由对话可以查记忆和世界状态、选择工具并根据回执组织台词。明确的委托和引导有专门的规则分支。
- **跑起来之后是可查的**。每轮一个 `run_id`，节点耗时、失败阶段都能翻；排队有上限，不会把进程堆死。
- **记忆是会变的**。你改名，旧名字自动失效；你三天不来，记忆按时间衰减降权。这是"人的记忆"，不是"文档检索"。
- **只做一件事**——一个有记忆的 NPC，做到能被评测。

---

## 系统架构

```mermaid
flowchart TB
    UI["浏览器前端<br/>立绘 + 对话气泡 + SSE 流式渲染"]

    subgraph API["FastAPI · app/api.py"]
        EP["/chat · /chat/stream · /history<br/>/session/state · /harness/runs"]
    end

    subgraph HARNESS["运行 harness · app/agent/harness.py"]
        H["TurnGate + RunRecorder<br/>run_id / 节点耗时 / 结局"]
        REG[("RunRegistry<br/>最近 200 轮 + runs.jsonl")]
    end

    subgraph LG["LangGraph 状态机 · app/agent/graph.py"]
        P["perceive 装配上下文"] --> D["decide 调工具还是回话"]
        D -->|要调工具| A["act 执行工具"]
        A --> D
        D -->|直接回话| R["respond 按人设生成"]
        R --> F["reflect 抽记忆 + 调信任 + 落日志"]
    end

    subgraph MEM["记忆层"]
        DB[("SQLite 本地 / PostgreSQL Compose<br/>玩家 / 存档 / 会话 / 物品 / 任务 / 记忆")]
        VEC[("玩家记忆向量 SQLite / pgvector<br/>世界观索引 Chroma")]
    end

    subgraph EXT["外部模型"]
        BRAIN["DeepSeek<br/>NPC 大脑"]
        DAS["DashScope 百炼<br/>embedding + LLM Judge"]
    end

    subgraph EVAL["评测跑批 · scripts/"]
        RUN["eval_runner<br/>短场景 / 消融矩阵"]
        JUDGE["judge · 客观锚优先"]
        SWEEP["sweep · 跨模型对比"]
    end

    UI -->|POST| EP
    EP --> H
    H --> P
    H -.写入.-> REG
    P -.检索.-> VEC
    P -.读状态.-> DB
    D -.-> BRAIN
    R -.-> BRAIN
    F --> DB
    F --> VEC
    VEC -.-> DAS
    RUN --> LG
    RUN --> JUDGE
    JUDGE -.-> DAS
    SWEEP --> RUN
```

三条主线：

- **对话**（`UI → API → LangGraph → 记忆层`）：每轮现查记忆和世界状态，不靠缓存。
- **记忆写入**：反思把事实和待索引任务写进同一事务。后台生成向量，索引完成前也可以按文字匹配。
- **评测**（`eval_runner → 状态机 + Judge`）：直接驱动同一套图跑场景，判据能写断言的绝不交模型。

这三条线之外还有一层 **harness**（`app/agent/harness.py`）：它不参与业务判断，只管准入和记录——每轮发一个 `run_id`、记下经过的节点和耗时、区分回复阶段和后处理阶段抛出的异常，并给排队定上限。

---

## 核心机制

### 三层记忆

| 层 | 存什么 | 怎么用 |
|---|---|---|
| **工作记忆** | 最近 8 条对话原文 | 每轮直接拼进 prompt，治"说完就忘" |
| **长期记忆** | 从对话里抽取的事实（名字 / 住处 / 喜好 / 承诺 / 线索） | SQLite 本地计算距离或 PostgreSQL + pgvector 检索玩家记忆。结合文字匹配、时间衰减和重要性 |
| **摘要层** | 有反思的第 5、10、15…轮从旧备忘和新对话挑选可核对的原话片段 | 独立装配并记录覆盖轮次。当前事实版本和调查更正决定哪些摘要片段仍可引用。 |

长期记忆的两个关键设计：

- **同 key 覆盖（supersede）**：玩家改口说"我改叫李四"，新记忆写入、旧记忆 `is_active` 置 False 自动沉底。不用删，但检索不到。
- **反思抽取**：符合条件的对话结束后，模型抽取值得保留的事实，校验原话引用再写库。来访和世界行动由各自的业务逻辑记事件。

### ReAct 回环

```
START → perceive → decide ──要调工具──▶ act ──结果回灌──▶ decide
                     └──直接回复──▶ respond → reflect → END
```

- `perceive` 装配上下文：世界快照 + 玩家记忆 + 本轮相关 lore
- `decide` 按当前配置取得工具定义。默认提供 10 个工具，模型选择调用工具或直接回复。
- `act` 执行并回灌结果，回到 `decide` 再判断一轮（防死循环：单轮最多 3 次、同一工具不重复）
- `respond` 按人设生成台词，**按句校验后流式推给前端**
- `reflect` 抽取新记忆写库 + 规则引擎调整信任值 + 落运行日志

### 自我评测闭环

当前短评测清单为 `short-scenes` v2，共 29 个场景。默认每场景 3 次，完整试跑计划 87 次。

| 桶 | 数量 | 考什么 | 判法 |
|---|---|---|---|
| **A 记忆** | 6 | 跨轮 / 跨会话记忆、改名沉底、负例（不编造、闲聊不记） | Judge + 查库 |
| **B 多轮一致** | 3 | 短对话里的称呼、立场与价格一致性 | Judge |
| **C 工具调用** | 5 | 该调的调、不该调的不调、规则引擎确定性 | **查 turn_logs / DB** |
| **D 目标推进** | 8 | 任务 stage 单向推进、边界不越、NPC 主动给信物 | **查 DB** |
| **E 人设** | 7 | 现代词红线、反出戏、传闻前缀、分层披露、议价拒绝 | 正则 + Judge |

当前清单有 **19 个程序断言场景、10 个 Judge 场景**。库存、任务状态和回执用程序断言。部分台词与人设交给 Judge。历史判官校准的适用范围见下文。

### 运行时 harness

一轮请求真正难查的不是"模型答得好不好"，是"这一轮走到哪、卡在哪"。harness 包在状态图外面，业务节点没有为它改一行：

| 要回答的问题 | 做法 |
|---|---|
| 经过了哪些节点、各花多久 | 每轮生成 `run_id`。回调记录图节点和工具的起止。同一节点实际重入会再记一次，条件路由不计为节点执行。`reflect` 抛出的异常会留在对应阶段 |
| 异常发生在回复前还是后处理阶段 | 运行结局包括 `ok`、`reply_failed`、`save_failed`、`busy`、`queue_timeout`、`cancelled`。反思异常单列在 `memory_status`，例如 `pending_retry`。台词交付和事实提取分别记录。 |
| 会不会被并发挤爆 | 同会话串行、全局并发默认 4；同一会话最多 2 轮在飞，等超过 30 秒直接拒 |
| 失败了要不要重跑 | **不重跑整轮**。模型调用失败由节点内的客户端重试（`MNEMOSYNE_RETRIES`）；整轮重来会让 `act` 给过的物品、`reflect` 调过的信任值再算一次 |

被拒时 `/chat` 回 429（排队满）或 503（等超时）；流式那路在 SSE 里回 `error` 事件，带 `phase` 和 `run_id`，前端据此提示"排队中"或"这一轮没说完"。

记录只存节点名、耗时、状态和 error 类型，**不存对话原文**：

```bash
curl -s "http://127.0.0.1:8000/harness/runs?limit=5"     # 最近几轮
curl -s "http://127.0.0.1:8000/harness/runs/<run_id>"    # 单轮明细
```

> 进程内保留最近 200 轮，同时追加到 `data/runs.jsonl`（`MNEMOSYNE_RUN_LOG` 改路径，置空则只留内存）。

---

## 快速开始

在项目根目录打开 PowerShell。需要 uv、Python 3.12 或更新版本，以及一个对话模型 API Key。

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

打开 `.env`，填写从 DeepSeek 开放平台获取的 `DEEPSEEK_API_KEY`。`DASHSCOPE_API_KEY` 按需填写。留空时使用文字检索，调查、工单和存档仍可试玩。

```powershell
if (-not (Test-Path -LiteralPath .venv)) { uv venv --python 3.12 }
$requirements = Join-Path ([System.IO.Path]::GetTempPath()) "mnemosyne-locked-requirements.txt"
uv export --locked --no-emit-project --format requirements-txt --output-file $requirements | Out-Null
uv pip sync --require-hashes --default-index https://pypi.org/simple $requirements
.\.venv\Scripts\python.exe scripts/bootstrap.py --serve --port 8001
```

打开 [老陈铁匠铺](http://127.0.0.1:8001/)，点聊天区上方的 **试玩指南**。依赖按仓库锁文件中的版本与哈希从 PyPI 安装。启动命令会迁移并初始化本地 SQLite 数据库，默认使用 8000 端口，也可通过 `--port` 指定空闲端口。

macOS 或 Linux 用 `cp -n .env.example .env` 创建配置，安装和启动命令如下。

```bash
test -d .venv || uv venv --python 3.12
requirements="${TMPDIR:-/tmp}/mnemosyne-locked-requirements.txt"
uv export --locked --no-emit-project --format requirements-txt --output-file "$requirements" >/dev/null
uv pip sync --require-hashes --default-index https://pypi.org/simple "$requirements"
.venv/bin/python scripts/bootstrap.py --serve --port 8001
```

### 两条试玩路线

| 路线 | 在哪操作 | 能看到什么 |
|---|---|---|
| **寻找阿福** | 「开始调查试玩」→「问问这副护手」。说「我在渡口装车的时候还和阿福说笑来着。那车跑王都，是孙六过后跟我讲的。」在手记点「另开对话」，再说「渡口那位原来叫阿庆。跟我说笑的是他，先前我把人搞混了。」 | 在手记核对两条线索。渡口目击被撤回，关于货车的转述仍保留。决策记录可以追溯具体撤回动作。 |
| **修改铁匠工单** | 分别选「有余料试玩」和「预留料试玩」，说同一句话「上回的匕首先搁着。我今晚要用镰刀，二十铜以内就给我排上，别动给猎户留的铁。」 | 有余料时，确认十二铜的当日排期，再核对匕首旧单和普通铁料。只剩猎户预留料时，核对拒绝原因和仍在排期的旧单。 |

每次选路线都会打开新的试玩存档。点「试玩指南」里的「返回我的存档」可以回到原来的进度。

#### 全部环境变量

完整变量表：

| 变量 | 必填 | 默认值 | 作用 |
|---|---|---|---|
| `DEEPSEEK_API_KEY` | ✅ | — | NPC 大脑的 key（默认模型 `deepseek-flash`） |
| `DASHSCOPE_API_KEY` | 可选 | — | 启用实时语音流、向量检索、原版评测判官与 sweep 网关 |
| `MNEMOSYNE_TTS_PROFILE` | 可选 | 龙老伯 | 指定 CosyVoice 模型、音色、语速、音调与表演指令 |
| `MNEMOSYNE_MODEL` | 可选 | `deepseek-flash` | 换大脑模型 id（任意 OpenAI 兼容端点） |
| `MNEMOSYNE_BASE_URL` | 可选 | `https://api.deepseek.com` | 大脑接口地址 |
| `MNEMOSYNE_API_KEY` | 可选 | 取 `DEEPSEEK_API_KEY` | 换端点时单独指定 key |
| `MNEMOSYNE_TIMEOUT` | 可选 | `120` | 单次请求读超时（秒） |
| `MNEMOSYNE_RETRIES` | 可选 | `2` | 请求失败自动重试次数（只重试单次调用，不重跑整轮） |
| `MNEMOSYNE_MAX_CONCURRENCY` | 可选 | `4` | 全局同时执行的轮次上限 |
| `MNEMOSYNE_SESSION_QUEUE` | 可选 | `2` | 同一会话最多几轮在飞（含排队） |
| `MNEMOSYNE_QUEUE_TIMEOUT` | 可选 | `30` | 等排队的最长秒数，超时回 503 |
| `MNEMOSYNE_CONTEXT_BUDGET` | 可选 | `3200` | 上下文估算 token 预算；超出时按优先级丢可选段，`0` 关闭 |
| `MNEMOSYNE_RUNS_KEPT` | 可选 | `200` | 进程内保留多少轮运行记录 |
| `MNEMOSYNE_RUN_LOG` | 可选 | `data/runs.jsonl` | 运行记录追加文件；置空则只留内存 |
| `MNEMOSYNE_HARNESS_API` | 可选 | `1` | 设为 `0` 关闭 `/harness/runs` 接口 |
| `MNEMOSYNE_DATABASE_URL` | 可选 | Compose 提供 | PostgreSQL 连接地址 |
| `MNEMOSYNE_DB` | 可选 | `data/world-v2.db` | 本地备用 SQLite 库路径 |
| `MNEMOSYNE_HOST` | 可选 | `127.0.0.1` | 服务监听地址（容器里由 compose 设 `0.0.0.0`） |
| `PORT` | 可选 | `8000` | 服务监听端口 |
| `ZHIPU_API_KEY` | 可选 | — | **仅**连通性探测脚本 `scripts/ping_models.py` / `ping_toolcall.py` 用，跑主流程不需要 |

> 换别家模型当大脑 = 同时设 `MNEMOSYNE_MODEL` + `MNEMOSYNE_BASE_URL` + `MNEMOSYNE_API_KEY`，然后重启。主流程只认这三个变量，不认某家 SDK。

### 其他入口

| 用途 | 命令 |
|---|---|
| 命令行里直接跟老陈聊 | `.venv/Scripts/python.exe main.py` |
| 跑现版全量短评测（29 场景 × 3 次） | `.venv/Scripts/python.exe scripts/eval_runner.py` |
| 真模型 8 轮冒烟（会产生少量调用费） | `.venv/Scripts/python.exe scripts/real_smoke.py` |
| 换别家模型当大脑 | 设 `MNEMOSYNE_MODEL` / `MNEMOSYNE_BASE_URL` / `MNEMOSYNE_API_KEY` 后重启 |
| 容器方式跑 | `docker compose up -d --build` |
| 看最近几轮运行记录 | `curl -s "http://127.0.0.1:8000/harness/runs?limit=5"` |
| 用 make（可选，需自行安装 make） | `make dev` / `make cli` / `make eval` |

> 上表命令统一写 Windows 形式；**macOS / Linux 把 `.venv/Scripts/python.exe` 换成 `.venv/bin/python`** 即可（`make` 命令本身跨平台）。

容器内默认绑 `0.0.0.0`（对外暴露必需），本地默认绑 `127.0.0.1`。

---

## 评测结果

| 数据 | 实际样本或试跑计划 | 证据和适用范围 |
|---|---:|---|
| 现版短评测 `short-scenes` v2 | 29 场景，默认计划 87 次 | [当前场景定义](scripts/eval_runner.py)。现版消融计划 330 次，三模型复跑计划 261 次。下方成绩来自历史报告。 |
| 历史消融 | 20 场景 × 5 配置 × 3 次，共 300 次 | 本地原始报告 `data/reports/ablation/`。 |
| 历史跨模型对比 | 27 场景 × 3 模型 × 3 次，共 243 次 | 本地原始报告 `data/reports/sweep/`。 |
| 玩法对照 | 9 场景 × 3 配置 × 2 次，共 54 次 | [公开玩法样例与汇总](assets/gameplay-evidence.json)。历史样本按评分 v2 重新计分。 |

历史原始报告保存在运行过评测的本机。仓库提供场景、运行命令、评分代码及公开的玩法样例。模型对话有随机性，复跑报告应保留自己的模型、实际分母和执行异常。

### 消融实验：定位长期记忆的关键环节

5 个配置 × 20 场景 × 3 次 = **300 runs**，逐个拨开关（`data/reports/ablation/`）：

| 配置 | A 记忆 | B 多轮一致 | C 工具调用 | D 目标推进 | 总量 |
|---|---|---|---|---|---|
| `full`（全开） | **89%** | 100% | 100% | 100% | 58/60 = 96.7% |
| `no_decay`（关时间衰减） | 83% | 100% | 100% | 100% | 57/60 = 95.0% |
| `no_importance`（关重要性加权） | 83% | 100% | 100% | 100% | 57/60 = 95.0% |
| **`no_reflect`（关反思）** | **50%** | 100% | 100% | 100% | 51/60 = 85.0% |
| **`naive`（关整套记忆）** | **50%** | 100% | 100% | 100% | 51/60 = 85.0% |
| **合计** | — | — | — | — | **274/300 = 91.3%** |

历史 A 桶中，`full` 通过 16/18，`no_reflect` 与 `naive` 各通过 9/18。该版实验关掉反思后，依赖抽取的事实失去了写入来源。`no_decay` 与 `no_importance` 各通过 15/18，这批小样本无法判断两个因子是否带来稳定收益。

历史判官校准使用 54 条样本，最终标签中 50 条通过、4 条失败，部分样本在开发期间调整判据后离线重判。最终一致性仅描述这一批标签。

### 历史跨模型对比

历史 27 场景每个模型重复 3 次，共 243 次有效试跑，Judge 为 `qwen-plus`。GLM 初跑发生接口异常，正式报告由有效初跑和补跑合并，失败批次记录另存。

| 模型 | 厂商 | 总通过 | A 记忆 | B 多轮一致 | C 工具调用 | D 目标推进 | E 人设 |
|---|---|---|---|---|---|---|---|
| `deepseek-flash` | DeepSeek | **93.8%** | 77.8% | 100% | 100% | 100% | 95.2% |
| `glm-5.2` | 智谱 | **96.3%** | 88.9% | 100% | 100% | 100% | 95.2% |
| `kimi-k2.7-code` | 月之暗面 | **93.8%** | 94.4% | 100% | 100% | 77.8% | 100% |

在这批样本里，三家总体通过率为 93.8%–96.3%，B、C 桶逐次结果一致。A、D 桶有差异，现有结果只描述这套场景和这三组模型。

### 检索评估：30 条记忆 / 60 条 query

`scripts/retrieval_eval.py` 用固定标注集算 Recall@1 / Recall@5 / MRR。默认离线用字符 n-gram 验证排序链路；`--provider dashscope` 用生产 embedding，得到可引用的数字：

| 配置 | R@1 | R@5 | MRR |
|---|---:|---:|---:|
| 纯向量 | 66.7% | 100% | 0.818 |
| 三因子（180 天 + ±0.5%/点） | 66.7% | 100% | 0.818 |
| 词法兜底（扫 200 条） | 40.0% | 58.3% | 0.492 |

这 60 条 query 是对 20 个事实的改写，另含 10 个共享词的干扰项。早期 15 条标注上，旧公式（7 天半衰期 + importance/10）只有 26.7% / 53.3% / 0.389；改成 180 天半衰期、重要性只做 ±0.5%/点后追平纯向量。词法兜底原来只扫最近 15 条，老事实回不来，扩到 200 条后 R@5 从 0 到 58.3%。样本仍是单一 embedding 模型，不是 benchmark。

### 上下文预算

`build_context` 拆成带优先级的 `Section`，按估算 token 裁剪；默认预算 3200，设 `MNEMOSYNE_CONTEXT_BUDGET=0` 关闭。`scripts/context_budget_eval.py` 用 40 轮样例测量：

| 预算 | 估算 token | 保留段 | 丢弃 |
|---:|---:|---:|---|
| 0 / 3200 / 6000 | 2575 | 10 | 0 |
| 2000 | 1440 | 6 | lore、记忆编号、任务线索、工单 |
| 1200 | 1159 | 5 | 上述 + 来访记录 |

裁剪顺序固定：先丢 lore、记忆编号、线索、工单，再丢来访，最后才截断必留段。系统 prompt 与玩家本轮输入不计入这个预算。

---

## 局限与后续

### 一个未通过的场景：记忆粒度

历史 A6「记忆粒度」各模型通过次数为 deepseek 0/3、glm 1/3、kimi 2/3。一种失败表现是老陈能叫出玩家名字，同时否认此前在铺子里见过对方。

实测对话原文（`deepseek-flash` 的 run 2，逐字未改）：

```
玩家：我叫张三。今天天气不错啊
老陈：炉边的风箱咕哒响了一声。老陈没抬头，铁钳夹着块烧红的铁，翻了个面。
      "嗯。炉火好，天就好。"
      ……
      "张三。生面孔。"
      "问你一句——来的路上，见没见着什么生面孔？"

（—— 此处模拟重启：对话历史清空，数据库保留 ——）

玩家：我昨天跟你聊过啥
老陈："昨天？昨天你没进过我这铺子。"
      "你记岔了吧。我就记得你叫张三，别的没说过。"
```

这次回答召回了名字，对来访的判断仍有误。现版已记录来访和交付事件。下一步要分别验证事实召回、事件召回和对话判断，特别是跨会话后能否引用正确来源。

### 还有两处待改进

- 台词与工具调用的一致性校验（kimi 出现过"台词写递给你铜牌，但 `transfer_item` 没调"——叙事与状态脱节）
- 成本统计把 token 拆成输入/输出两列（现在一律按输出价估，只能给上限）

---

## 项目结构

```
mnemosyne/
├── app/
│   ├── agent/
│   │   ├── graph.py         # 状态图：五节点 + ReAct 回环（核心）
│   │   ├── harness.py       # 运行 harness：run_id / 节点耗时 / 排队闸门 / 失败分类
│   │   ├── prompts.py       # 人设 prompt 三段式 + 反思/摘要 prompt
│   │   ├── tools.py         # 默认 10 个工具，覆盖检索、调查、交付与工单等
│   │   ├── rules.py         # 规则引擎：玩家行为 → 信任值变化（确定性，可复现）
│   │   └── trace.py         # 运行日志落库（评测的"眼睛"，只记录不改业务）
│   ├── memory/
│   │   ├── models.py        # 记忆表（key / kind / is_active / importance）
│   │   ├── store.py         # supersede：同 key 覆盖，旧版沉底
│   │   └── vectorstore.py   # 玩家记忆检索（SQLite/pgvector）与 Chroma 世界观检索
│   ├── world/               # 世界状态：玩家 / 物品 / 任务 / 关系 / 种子数据
│   ├── persona/lore.py      # 28 条世界观设定
│   └── api.py               # FastAPI：对话、会话状态、运行记录
├── scripts/
│   ├── bootstrap.py         # 初始化 + 起服务（幂等）
│   ├── eval_runner.py       # 短场景与消融评测
│   ├── judge.py             # LLM Judge（客观锚优先，主观才交模型）
│   ├── sweep.py             # 跨模型对比
│   ├── kappa_sample.py      # 抽样生成人工盲标表
│   ├── kappa_calc.py        # 算 Cohen's κ
│   └── test_memory.py       # 记忆层单测：10 个断言场景（不调模型）
├── static/
│   ├── index.html           # 页面结构：立绘、对话区、旅途手记
│   ├── app.js               # SSE 解析、手记同步、排队与失败提示
│   └── style.css            # 样式
├── tests/                   # 离线测试：接口 / 流式 / 反思 / harness / 前端
├── assets/screenshot.png    # README 用的实跑截图
├── main.py                  # CLI 入口
├── Makefile                 # 常用命令（可选）
├── Dockerfile / docker-compose.yml
├── LICENSE                  # MIT
└── README.md
```

---

## 技术栈

| | |
|---|---|
| Agent 编排 | LangGraph（五节点状态机 + 条件边 + ReAct 回环） |
| 存档 | PostgreSQL + SQLAlchemy + Alembic，本地可用 SQLite |
| 记忆检索 | 玩家记忆用 SQLite 本地检索或 PostgreSQL + pgvector。Chroma 用于世界观。 |
| Web | FastAPI + SSE 流式 |
| 大脑模型 | 默认 `deepseek-flash`，可用环境变量换任意 OpenAI 兼容端点 |
| 评测 | 自建跑批器 + LLM Judge + Cohen's κ 校准 |
| 运行控制 | 自建 harness：LangGraph callbacks 记节点耗时 + asyncio 排队闸门 |
| 部署 | Docker + docker compose |

---

## 持久化存档

Compose 启动 PostgreSQL。网页首次发消息时，后端在同一事务里建立浏览器会话、玩家、背包和「寻找阿福」任务。浏览器保留会话标识，刷新或服务重启后可以恢复已收到的对话及存档。使用两个独立浏览器环境可以分别试玩。通过 `/session/state?session_id=…` 可以查看存档的任务阶段和玩家背包。

```powershell
docker compose up -d --build
docker compose restart mnemosyne
```

本地运行可用 `MNEMOSYNE_DATABASE_URL` 连接 PostgreSQL。省略时使用 `data/world-v2.db`，方便在同一个进程中试玩。安装依赖后，通过 `scripts/bootstrap.py --serve` 启动，启动时会执行 Alembic 迁移。

v1 的 `data/world.db` 用于历史回放。v1 的浏览器与玩家映射只存于运行进程，旧网页标识从 v2 首次发消息开始建立独立存档。

```powershell
.\.venv\Scripts\python.exe scripts/replay.py --legacy-db data/world.db --player-id 1
```

## 铜牌交付与请求重试

老陈在已有调查方向时提出委托。玩家明确接受后，后端在同一事务里更新背包、将任务推进到阶段 3，并记录动作回执。交付前撤回时，铜牌留在老陈手里。交付后可以另行确认归还。

`POST /chat` 和 `POST /chat/stream` 接受 `request_id`。重试时沿用原标识及原消息；改成另一条消息时使用新标识。可以通过 `GET /session/actions?session_id=…` 查看该存档最近 20 条动作回执。

铜牌交付、调查工具和工单确认会回读同一存档下本次请求的动作回执，再返回关键结果。`GET /session/decisions?session_id=…&request_id=…` 中的 `receipt_verified` 表示工具结果已和存档回执核对。自由回复按句检查，常见的未确认交付、撤回和排期表述会在流向界面与语音前被替换，原因记在 `blocked_claims`。这层检查覆盖固定的动作表述。

```powershell
.\.venv\Scripts\python.exe scripts/eval_runner.py --only D6v2 --repeat 1 --out data/reports/d6-v2.json
```

D6v2 从阶段 2 开始，查两轮台词、铜牌持有人、任务阶段和回执。旧 D6 的一轮跑批以历史报告为准。

## 长期记忆来源和索引恢复

玩家原话、来访和铜牌交付记录在事件表。反思写事实时附上玩家本轮原话的连续片段。玩家改口时，同一主题的新版本生效，旧版本和来源留在记录里。事实与待索引任务一起提交。

Compose 用 PostgreSQL 的 pgvector 保存玩家记忆向量，由 `memory-index` 服务领取并处理任务。本地 `scripts/bootstrap.py --serve` 会启动后台任务。向量暂不可用时，老陈仍可按原文匹配，查到已保存的生效记忆。任务会退避重试，超出上限后可手动重排。连接自备 PostgreSQL 时，实例需要安装 pgvector 扩展，迁移会在数据库内启用它。

- `POST /session/followup` 接收已有的 `session_id`，返回同一存档的新对话标识。新对话从空白聊天开始，仍可召回同一玩家的长期记忆。
- `GET /session/memory?session_id=…` 查看新旧版本、原话、来访及交付事件、索引状态和反思重试记录。
- 反思请求或 JSON 解析失败时，按原始玩家事件保存重试任务。后台从同一事件恢复抽取，避免重跑整轮或用迟到结果覆盖更新的事实。
- 摘要有独立的来源和覆盖轮次。旧存档里没有可核对来源的备忘仍留在数据库，后续摘要从玩家原话重建。检索同时有向量结果和待索引记录时，会为已匹配的向量结果保留位置。

```powershell
.\.venv\Scripts\python.exe scripts/memory_index_worker.py --once --retry-failed
```

## 寻找阿福的证据与决策

有关阿福的传闻、目击和孙六回信用不同类型保存。传闻按来源和要点去重，可以开启调查。有辨认依据的目击或经过工具核对的回信才支持调查方向。玩家认错后，旧记录保留，并按剩余有效线索重新计算阶段。

召回送信约定后，老陈通过工具查实际游戏进度，决定提醒送信、索要回信或核对信件。委托提议、交付和拒绝都按回执生成关键台词。

- `POST /session/afu-letter` 使用当前 `session_id`，由游戏发出 `deliver` 或 `bring_back` 操作。
- `GET /session/investigation?session_id=…` 查看线索来源、纠正状态和送信进度。
- `GET /session/decisions?session_id=…&request_id=…` 查看本轮召回的候选、工具实际引用的记忆、核对结果及回复类型。

新版 C2、D2 和 D3 按上述证据规则评测。历史跑分对应原版场景和原判据。

自由调查默认把目击、转述和更正分成带原话的条目。一轮可以记下多条，另开对话后仍可针对同一存档的有效条目改口。转述里的去向留作待查线索。回信核对与铜牌交付仍以游戏记录和委托回执为准。

用同一批输入检查自由调查和之前的关键词校验。两组共用对话图和世界状态，区别在于线索工具。D7v2 对比混合线索和跨会话撤回，D8v2 对比一段自然表达的目击。

```powershell
.\.venv\Scripts\python.exe scripts/eval_runner.py --only D7v2,D8v2 --repeat 1 --out data/reports/investigation-semantic.json
.\.venv\Scripts\python.exe scripts/eval_runner.py --only D7v2,D8v2 --repeat 1 --ablation investigation_keywords --out data/reports/investigation-keywords.json
```

### 网页试玩「寻找阿福」

进店后，从「炉边的线索」观察墙上的护手，点「问问这副护手」听老陈说起学徒。答应给孙六送信后，去街口交信、取回信，再回铁匠铺请老陈核对。拿到有效调查方向后，接受老陈的委托，铜牌会出现在随身物品里。

「查看手记」里可看线索来源和决策回执。「另开对话」从空白聊天开始，沿用这份存档的任务、物品和长期记忆。

## 铁匠工单

在交谈里请老陈打匕首或修镰刀，可以给出铜币预算、最晚交货日和想暂停的旧单。报价面板显示排期和耗料。只有点「确认排期」才会扣可用普通铁料、暂停指定旧单并写入新工单。报价过期或库存不足时，旧单保持原状。

在「铁匠工单」里展开「试玩对照存档」，分别选择「有余料」和「只剩预留料」，说同一句话「上回的匕首先搁着。我今晚要用镰刀，二十铜以内就给我排上，别动给猎户留的铁。」有余料时可确认报价，只剩预留料时无法排期。「返回我的存档」会恢复原来的对话。

## 语音交谈

在 Edge 或 Chrome 打开网页，点输入框下方的「实时语音」并允许使用麦克风。声聊直接在主界面进行，输入电平和正在识别的字幕显示在输入框下方。说完停一下，系统会自动发送转写完成的文字。老陈开始播报后，开口或点「打断播报」可以停下当前播报。

旁白和动作保留在对话记录，语音只读老陈说出口的话。打字和实时语音都默认播报台词。对话标题旁的「自动朗读」开关控制打字回复的播报，网页会记住你的设置。每条可播报的老陈回复下都有「重听」。主画面里的老陈根据实际音频切换 v4 嘴型。配置百炼密钥后默认使用龙老伯，也可按 `.env.example` 设置 `MNEMOSYNE_TTS_PROFILE`，将同一账号的自定义音色用于实时对话、自动朗读和重听。实时识别（ASR）用百炼 Paraformer 实时版，语音合成（TTS）用 CosyVoice。第一句台词生成后即可合成播报，播放时预合成下一段。识别和播报各自可以回退到浏览器提供的服务。语音接口不存储音频，交谈以文字写入当前存档。

语音接受铜牌委托时，老陈会先提示准备交付。说「等等，先别给我」若先于交付事务提交，铜牌留在老陈手中。交付完成后，铜牌在背包里，可以明确归还。铁匠工单仍在工单面板确认。可以在主界面暂停麦克风，关闭实时语音或切到后台也会结束收音。

## 玩法对照评测

九个固定场景包括目击改写、亲历与转述混合、跨会话撤回、旧线索指代不清、库存差异和工单预算。每次试跑建独立的 SQLite 沙盒。关键词和模型共用实际的报价、确认和线索写入规则。两个模型组使用同一模型和提示，「当前对话」组只读取本段对话的说法，「跨会话」组还能读取同一存档的旧线索和长期事实。

历史批次使用 `deepseek-flash`，每组九个场景、每场景两次，共 54 次试跑。下表采用对原批次重新计分后的评分 v2。

| 配置 | 场景通过 | 跨会话撤回 | 错写回合 | 误报价回合 | 对话 P95 |
|---|---:|---:|---:|---:|---:|
| 关键词 | 10/18 | 0/2 | 0/22 | 0/22 | 11.9 毫秒 |
| 模型 · 仅当前对话 | 14/18 | 0/2 | 0/22 | 0/22 | 14.00 秒 |
| 模型 · 跨会话记忆 | 17/18 | 2/2 | 0/22 | 0/22 | 11.41 秒 |

换一种日常说法提出改单时，跨会话记忆组成功报价并完成确认，关键词组漏掉了该请求。同组一次把玩家原话提取成了改写后的句子，原文校验拒绝了线索写入，因此该场景计为失败。P95 根据每组 18 个对话样本计算。[查看逐轮样例、前后存档和工具回执](assets/gameplay-evidence.json)。

在项目目录用 PowerShell 运行。全量命令默认每组重复两次，模型组使用当前项目配置的服务。纯关键词跑法可离线检查样本和评分。

~~~powershell
.\.venv\Scripts\python.exe scripts/gameplay_eval.py --out data/reports/gameplay-v1/latest.json
.\.venv\Scripts\python.exe scripts/gameplay_eval.py --profiles keywords --repeat 1 --out data/reports/gameplay-keywords.json
~~~

报告记录逐轮原话、回复、工具回执和动作前后的实际存档，按场景完成、错写回合、误报价、跨会话撤回、台词要点与对话 P95 耗时分别汇总。漏做会影响完成率，误改工单、库存或线索会另外计数。模型请求报错单列。台词要点是预先指定的文本检查，角色风格另见原有 E 桶评测。

## 复现评测

网页、CLI 和默认评测共用一套轮次配置。老陈先按本轮输入检索该玩家最多 5 条生效记忆，综合语义相似度、时间衰减和重要性排序。向量暂不可用时，在最近的生效记忆中按文字匹配。新评测报告记录本次实际使用的配置，每次场景运行从独立的种子世界和空白玩家索引开始。

```bash
# 现版全量计划 87 次（29 场景 × 3 次），输出 data/reports/baseline_*.json
.venv/Scripts/python.exe scripts/eval_runner.py

# 只跑指定场景（抽查用）
.venv/Scripts/python.exe scripts/eval_runner.py --only E3,E4,E7,A1

# 复查历史面查策略，输出到独立报告
.venv/Scripts/python.exe scripts/eval_runner.py --ablation direct --out data/reports/direct.json

# 消融矩阵：现版计划 330 次。输出到 data/reports/short-scenes-v2/ablation，可续跑
.venv/Scripts/python.exe scripts/_grid_run.py

# 跨模型对比（需要 DASHSCOPE_API_KEY 当网关）
#   MODELS 默认就是本文档那三家（deepseek-flash / glm-5.2 / kimi-k2.7-code）
.venv/Scripts/python.exe scripts/sweep.py --ping-only            # 先调用模型检查连通性
.venv/Scripts/python.exe scripts/sweep.py                        # 现版三种模型各计划 87 次
.venv/Scripts/python.exe scripts/sweep.py --only glm-5.2         # 只跑指定的
.venv/Scripts/python.exe scripts/sweep.py --summary-only         # 只重写汇总表，不花钱
```

Sweep 默认跳过当前场景版本目录里已有的模型报告，`--force` 重跑，`--repeat 1` 可降低试跑次数。新报告记录 Git 提交、工作区状态、场景与评分版本、实际完成判定的分母及执行异常。短评测的历史总通过率按全部试跑计算，新报告也单列完成判定的通过率。

生成 Markdown 摘要时可以传入明确的 JSON 路径。省略路径会按报告记录的时间选择最新的 `baseline_*.json`。

```bash
.venv/Scripts/python.exe scripts/make_report.py
```

### 长会话离线基线

这组评测有三条固定剧本，每条 22 轮。它分别核对早期摘要与改口、跨会话线索撤回与索引排序、过时报价与工单重试。第 8 轮模拟仅清空上下文窗口，第 11 轮通过接口另开对话，第 12 轮后结束第一个进程并在第二个进程读取同一 SQLite 存档。

模型回复、工具提案和 embedding 用确定性夹具。存档、状态图、流式接口、工具执行和回执走实际应用代码。报告逐轮保存期望、实测、台词、节点与工具的耗时以及相关回执。通过率描述这些离线断言的结果。

```powershell
.\.venv\Scripts\python.exe -B scripts/long_session_eval.py --out data/reports/long-session-v2/latest.json
```

命令要求所有断言通过。三条剧本合计 57 条断言；当前离线基线 57/57（脚本化 provider，不是模型能力评测）。v2 增加了真实来访记录和反思任务跨进程恢复的检查。以前的 v1 基线在本地单独留存，适合按断言编号对照。

### 真模型冒烟（小样本，不是 benchmark）

`scripts/real_smoke.py` 用 8 轮单会话检查摘要、事实和动作守卫；`scripts/real_long_eval.py` 用 3 会话 × 12 轮检查来访/改名/承诺/事件召回、摘要 active、同句矛盾和 TTFT。最近一次 `deepseek-flash`：来访 3/3、改名 3/3、承诺 3/3、事件 3/3、摘要 3/3、矛盾 0；TTFT P50 2.9s / P95 6.1s，总耗时 P50 4.6s / P95 8.7s。仍是 3 个会话的小样本，只用于发现回归，不是模型能力评测。

C 会话最初把"旧匕首先暂停"误抽成 promise，覆盖了"带铁料"承诺；加入承诺原话校验后复跑 6/6。这个失败案例保留在报告和测试里。

```powershell
.\.venv\Scripts\python.exe -B scripts\real_smoke.py
.\.venv\Scripts\python.exe -B scripts\real_long_eval.py
```

### 检索与上下文预算

```powershell
# 离线排序链路（不调 API）
.\.venv\Scripts\python.exe -B scripts\retrieval_eval.py
# 真实 embedding 的 R@1/R@5/MRR（需要 DASHSCOPE_API_KEY）
.\.venv\Scripts\python.exe -B scripts\retrieval_eval.py --provider dashscope
# 40 轮上下文在不同预算下的裁剪
.\.venv\Scripts\python.exe -B scripts\context_budget_eval.py
```

### 单元测试（不花钱、不调模型）

接口、流式时序、反思解析、动作守卫、运行 harness 和前端脚本都有离线用例，模型和网络全部 mock 掉：

```bash
.venv/Scripts/python.exe -m unittest discover -s tests
node --test tests/test_frontend.cjs                     # Node 20+
```

记忆层另有 10 个断言场景（写入 / 覆盖沉底 / 版本链 / key 隔离 / 玩家隔离 / 检索过滤）：

```bash
.venv/Scripts/python.exe scripts/test_memory.py   # 全部通过打印 10/10 PASS
```

> GitHub Actions 使用锁定的依赖运行 `unittest`、Node 测试、长会话离线基线、检索离线指标、上下文预算报告和关键词玩法复现。这些都不需要模型密钥。`scripts/test_memory.py` 的第 10 项可能调用 embedding，当前短场景和模型组完整评测也会请求云服务。

### 跑一次多少钱

下表是旧批次的估算记录（当时把所有 token 按输出价高档估），用于回顾开销量级。

| 跑什么 | 规模 | 约需 token | 成本上限 |
|---|---|---|---|
| 历史全量评测（单模型） | 81 runs | ≈ 88 万 | **≈ ¥7** |
| 消融矩阵（5 格） | 300 runs | ≈ 340 万 | **≈ ¥27** |
| 跨模型对比（三家） | 243 runs | ≈ 264 万 | **≈ ¥21** |

> 口径说明：`turn_log` 只记了 token 总量、没拆输入/输出，所以一律按最高输出价估算，结果为上限，非实际账单。要精确成本需把 token 拆成输入/输出两列。
>
> 降低成本：`--repeat 1` 试跑，或用 `--only` 指定场景。

完整评测结果落在本地 `data/reports/`。短评测的历史矩阵与 sweep 目录保留，现版矩阵和 sweep 使用 `data/reports/short-scenes-v2/`。

---

## 关于这个项目

个人项目。目标是把一个 AI Agent 做到"可评测"的程度：有客观判据、有消融对照、有跨模型验证，也有明确记录的局限。运行层补了一层轻量 harness：每轮可追、失败可分、排队有上限，整轮不重试。

实现细节的讨论走 Issue。

## License

[MIT](LICENSE)
