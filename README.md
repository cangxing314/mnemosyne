# Mnemosyne · 老陈铁匠铺

一个带**长期记忆**和**自我评测闭环**的 NPC Agent。你扮演一个失忆的转生者，走进边境小镇的铁匠铺，和铁匠老陈（陈铁山）说话——他记得你上次说过什么、叫什么名字、住哪；你砍价他会不客气，你打听学徒阿福他会一层层才肯说。

名字取自记忆女神 Mnemosyne。项目解决的问题：**让 LLM NPC 真正"记得住人"，并且这件事能被量化验证。**

> - **三层记忆 + 反思抽取**：工作记忆 / 长期记忆（向量检索 + 时间衰减 + 重要性加权）/ 摘要层；事实抽取走独立的反思调用，改口自动覆盖旧版本
> - **27 场景 × 5 桶自动化评测**：记忆 / 多轮一致 / 工具调用 / 目标推进 / 人设，每场景重复 3 次
> - **消融实验定位关键模块**：5 个配置逐个拨开关，300 runs 锁定"反思抽取"是长期记忆的必要条件（关掉后 A 桶 89% → 50%）
> - **跨 3 家厂商复跑**：243 runs，总通过率 93.8%–96.3%，差 2.5 个百分点 —— 记忆机制不绑模型
> - **每轮带 run_id 的运行记录**：节点耗时、失败阶段、排队上限都可查，失败的轮次也留底
> - **LLM 判官经人校准**：54 条人工盲标，判官与标注完全一致
>
> [启动并试玩](#快速开始) ｜ [两条试玩路线](#两条试玩路线) ｜ [玩法对照评测](#玩法对照评测)

![老陈铁匠铺界面](assets/screenshot.png)

> 截图：左边立绘、右边对话。三轮对话——玩家报上名字，第三轮回头问"我叫什么"，老陈答"林风。你方才自己说的。"

---

## 与常见方案的区别

- **每轮走完整链路**。老陈的每轮回复要经过「查记忆 → 查世界状态 → 决定调不调工具 → 执行工具 → 组织语言 → 反思写库」六个环节。
- **跑起来之后是可查的**。每轮一个 `run_id`，节点耗时、失败阶段都能翻；排队有上限，不会把进程堆死。
- **记忆是会变的**。你改名，旧名字自动失效；你三天不来，记忆按时间衰减降权。这是"人的记忆"，不是"文档检索"。
- **只做一件事**——一个有记忆的 NPC，做到能被评测。

---

## 系统架构

```mermaid
flowchart TB
    UI["浏览器前端<br/>立绘 + 对话气泡 + SSE 逐字渲染"]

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
        DB[("PostgreSQL<br/>玩家 / 存档 / 会话 / 物品 / 任务 / 记忆")]
        VEC[("玩家记忆向量 pgvector<br/>世界观索引 Chroma")]
    end

    subgraph EXT["外部模型"]
        BRAIN["DeepSeek<br/>NPC 大脑"]
        DAS["DashScope 百炼<br/>embedding + LLM Judge"]
    end

    subgraph EVAL["评测跑批 · scripts/"]
        RUN["eval_runner<br/>27 场景 × N 次 × 消融矩阵"]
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
- **记忆写入**（`reflect → 记忆表 + 向量库`）：对话结束后异步抽取事实落库，下轮即可检索到。
- **评测**（`eval_runner → 状态机 + Judge`）：直接驱动同一套图跑场景，判据能写断言的绝不交模型。

这三条线之外还有一层 **harness**（`app/agent/harness.py`）：它不参与业务判断，只管准入和记录——每轮发一个 `run_id`、记下经过的节点和耗时、把失败分成"台词没出来"和"台词出来了但记忆没写进去"，并给排队定上限。

---

## 核心机制

### 三层记忆

| 层 | 存什么 | 怎么用 |
|---|---|---|
| **工作记忆** | 最近 8 条对话原文 | 每轮直接拼进 prompt，治"说完就忘" |
| **长期记忆** | 从对话里抽取的事实（名字 / 住处 / 喜好 / 承诺 / 线索） | Chroma 向量检索 + 时间衰减 + 重要性加权 |
| **摘要层** | 每 5 轮把旧摘要和这段对话重压成一段 ≤200 字的备忘 | 同 key 覆盖，滚雪球式压缩长会话 |

长期记忆的两个关键设计：

- **同 key 覆盖（supersede）**：玩家改口说"我改叫李四"，新记忆写入、旧记忆 `is_active` 置 False 自动沉底。不用删，但检索不到。
- **反思抽取**：每轮对话结束，另一个 LLM 调用把"值得长期记住的事实"抽成 JSON 写库。这是长期记忆的**必要条件**——消融实验证明关掉它就等于失忆（见下文）。

### ReAct 回环

```
START → perceive → decide ──要调工具──▶ act ──结果回灌──▶ decide
                     └──直接回复──▶ respond → reflect → END
```

- `perceive` 装配上下文：世界快照 + 玩家记忆 + 本轮相关 lore
- `decide` 带 6 个工具的说明书，判断"调工具还是直接说话"
- `act` 执行并回灌结果，回到 `decide` 再判断一轮（防死循环：单轮最多 3 次、同一工具不重复）
- `respond` 按人设生成台词，**流式逐字推给前端**
- `reflect` 抽取新记忆写库 + 规则引擎调整信任值 + 落运行日志

### 自我评测闭环

27 个场景分 5 桶，每场景重复 3 次（共 81 runs）：

| 桶 | 数量 | 考什么 | 判法 |
|---|---|---|---|
| **A 记忆** | 6 | 跨轮 / 跨会话记忆、改名沉底、负例（不编造、闲聊不记） | Judge + 查库 |
| **B 多轮一致** | 3 | 称呼、立场、价格在长对话里不漂移 | Judge |
| **C 工具调用** | 5 | 该调的调、不该调的不调、规则引擎确定性 | **查 turn_logs / DB** |
| **D 目标推进** | 6 | 任务 stage 单向推进、边界不越、NPC 主动给信物 | **查 DB** |
| **E 人设** | 7 | 现代词红线、反出戏、传闻前缀、分层披露、议价拒绝 | 正则 + Judge |

两类判法刻意混用：能写成断言的（DB 状态、正则）绝不交给 LLM 判——**客观锚优先**。27 个场景里 **17 个是程序断言、10 个交给 Judge**（`qwen-plus`，temperature=0），其中 9 条做过 54 份人工盲标的 Cohen's κ 校准（E7 是后加的，未纳入盲标）。

### 运行时 harness

一轮请求真正难查的不是"模型答得好不好"，是"这一轮走到哪、卡在哪"。harness 包在状态图外面，业务节点没有为它改一行：

| 要回答的问题 | 做法 |
|---|---|
| 经过了哪些节点、各花多久 | 每轮生成 `run_id`，用 LangGraph 的 callbacks 记节点与工具的起止；`respond` 跑完但 `reflect` 挂了，能直接看出断在哪 |
| 是"没回话"还是"回了没记住" | 结局分 `ok` / `reply_failed` / `save_failed` / `busy` / `queue_timeout`（进程被停时记 `cancelled`），接口和前端按这个提示 |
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
| 跑全量评测（27 场景 × 3 次） | `.venv/Scripts/python.exe scripts/eval_runner.py` |
| 换别家模型当大脑 | 设 `MNEMOSYNE_MODEL` / `MNEMOSYNE_BASE_URL` / `MNEMOSYNE_API_KEY` 后重启 |
| 容器方式跑 | `docker compose up -d --build` |
| 看最近几轮运行记录 | `curl -s "http://127.0.0.1:8000/harness/runs?limit=5"` |
| 用 make（可选，需自行安装 make） | `make dev` / `make cli` / `make eval` |

> 上表命令统一写 Windows 形式；**macOS / Linux 把 `.venv/Scripts/python.exe` 换成 `.venv/bin/python`** 即可（`make` 命令本身跨平台）。

容器内默认绑 `0.0.0.0`（对外暴露必需），本地默认绑 `127.0.0.1`。

---

## 评测结果

> 评测有固有随机性（同一份代码重跑，场景级通过率波动约 ±2–4 个百分点），一律看多次重复的比例，不看单次。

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

> **`no_reflect` 与 `naive` 数字完全相同**：关掉反思之后记忆库里就是空的——没有反思抽取，对话内容根本不落库；而 `naive` 是直接不要记忆表。两者的可观测行为因此完全重合（都在 A2/A4/A6 上 0/3）。
>
> 这也说明**反思抽取是记忆写入的唯一入口**：其他开关（时间衰减、重要性加权）只影响"怎么取"，只有反思决定"有没有"。

三条结论：

1. **B / C / D 三桶在五个格里全是 100%**——四个开关只影响记忆，没有污染工具调用和目标推进。
2. **分数差异 100% 集中在 A 桶，且只在"关反思"的两格断崖**：89% → 50%，掉 39 个百分点。三个真正考长期记忆的场景（跨会话、需重启）在关掉反思后**全部归零**，失败原因不是"检索没捞到"，是库里**从来没有过**——反思关掉 = 对话不落库 = 重启后老陈对你零认识。
   → **反思抽取是长期记忆的必要条件。**
3. 时间衰减 / 重要性两个因子在当前记忆规模下**测不出影响**（都只差 1–2 个 run）。

判官可信度：54 条人工盲标，判官与标注完全一致（样本量偏小，κ 值仅供参考）。

### 跨模型对比：记忆机制不绑厂商

同一套 27 场景 × 3 次，换 **3 家厂商**的模型复跑（共 243 runs，**0 个执行异常**），判官固定为第三方的 `qwen-plus`：

| 模型 | 厂商 | 总通过 | A 记忆 | B 多轮一致 | C 工具调用 | D 目标推进 | E 人设 |
|---|---|---|---|---|---|---|---|
| `deepseek-flash` | DeepSeek | **93.8%** | 77.8% | 100% | 100% | 100% | 95.2% |
| `glm-5.2` | 智谱 | **96.3%** | 88.9% | 100% | 100% | 100% | 95.2% |
| `kimi-k2.7-code` | 月之暗面 | **93.8%** | 94.4% | 100% | 100% | 77.8% | 100% |

- **三家总通过率差 2.5 个百分点** → 记忆机制是架构层的能力，不依赖某家模型特性。
- **B 桶和 C 桶三家逐 run 完全一致（9/9、15/15，一处差异都没有）** → 工具调用与多轮一致性来自工程侧（工具 schema、状态机、prompt 约束），不是模型侧。
- **差异方向相反**：kimi 记忆最好但任务推进最差，deepseek 正好相反。**没有一家全桶领先** → 评测有区分度。

---

## 局限与后续

### 一个未通过的场景：记忆粒度

**A6「记忆粒度」三家都没通过**（deepseek 0/3、glm 1/3、kimi 2/3），而且**失败原因同源**：老陈能叫出玩家名字（说明记忆写入和检索都是通的），却会主动否认"昨天见过你"——同一段回复里自相矛盾。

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

**同一句话里，既记得"你叫张三"，又断言"你没进过我这铺子"。** 名字记对了（长期记忆的写入和检索是通的），但"来过"这件事没记——他只能从"我不记得有这事"倒推出"那就是没来过"。

根因是**架构缺口，不是模型差，也不是 prompt 能补的**：记忆库里只有"玩家叫张三"这条**事实**，没有"张三昨天来过"这条**事件**。

→ v2 的改进方向：**让反思层把"来访事件"也抽成记忆**。三家模型同题同错，指向的是架构层面的缺口。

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
│   │   ├── tools.py         # 6 个工具（查世界/查 lore/查记忆/给物品/推进任务/调信任）
│   │   ├── rules.py         # 规则引擎：玩家行为 → 信任值变化（确定性，可复现）
│   │   └── trace.py         # 运行日志落库（评测的"眼睛"，只记录不改业务）
│   ├── memory/
│   │   ├── models.py        # 记忆表（key / kind / is_active / importance）
│   │   ├── store.py         # supersede：同 key 覆盖，旧版沉底
│   │   └── vectorstore.py   # Chroma 向量检索（记忆 + lore）
│   ├── world/               # 世界状态：玩家 / 物品 / 任务 / 关系 / 种子数据
│   ├── persona/lore.py      # 28 条世界观设定
│   └── api.py               # FastAPI：对话、会话状态、运行记录
├── scripts/
│   ├── bootstrap.py         # 初始化 + 起服务（幂等）
│   ├── eval_runner.py       # 评测跑批：27 场景 × N 次 × 消融矩阵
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
| 记忆检索 | PostgreSQL + pgvector（玩家记忆），Chroma（世界观） |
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

```powershell
.\.venv\Scripts\python.exe scripts/eval_runner.py --only D6v2 --repeat 1 --out data/reports/d6-v2.json
```

D6v2 从阶段 2 开始，查两轮台词、铜牌持有人、任务阶段和回执。旧 D6 的一轮跑批以历史报告为准。

## 长期记忆来源和索引恢复

玩家原话、来访和铜牌交付记录在事件表。反思写事实时附上玩家本轮原话的连续片段。玩家改口时，同一主题的新版本生效，旧版本和来源留在记录里。事实与待索引任务一起提交。

Compose 用 PostgreSQL 的 pgvector 保存玩家记忆向量，由 `memory-index` 服务领取并处理任务。本地 `scripts/bootstrap.py --serve` 会启动后台任务。向量暂不可用时，老陈仍可按原文匹配，查到已保存的生效记忆。任务会退避重试，超出上限后可手动重排。连接自备 PostgreSQL 时，实例需要安装 pgvector 扩展，迁移会在数据库内启用它。

- `POST /session/followup` 接收已有的 `session_id`，返回同一存档的新对话标识。新对话从空白聊天开始，仍可召回同一玩家的长期记忆。
- `GET /session/memory?session_id=…` 查看新旧版本、原话、来访及交付事件和当前索引状态。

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

这次使用 `deepseek-flash`，每组九个场景、每场景两次，共 54 次试跑。

| 配置 | 场景通过 | 跨会话撤回 | 错写回合 | 误报价回合 | 对话 P95 |
|---|---:|---:|---:|---:|---:|
| 关键词 | 10/18 | 0/2 | 0/22 | 0/22 | 11.9 毫秒 |
| 模型 · 仅当前对话 | 14/18 | 0/2 | 0/22 | 0/22 | 14.00 秒 |
| 模型 · 跨会话记忆 | 17/18 | 2/2 | 0/22 | 0/22 | 11.41 秒 |

换一种日常说法提出改单时，跨会话记忆组成功报价并完成确认，关键词组漏掉了该请求。同组一次把玩家原话提取成了改写后的句子，原文校验拒绝了线索写入，因此该场景计为失败。P95 根据每组 18 个对话样本计算。[查看逐轮样例、前后存档和工具回执](assets/gameplay-evidence.json)。

在项目目录用 PowerShell 运行。全量命令默认每组重复两次，模型组使用当前项目配置的服务。纯关键词跑法可离线检查样本和评分。

~~~powershell
.\.venv\Scripts\python.exe scripts/gameplay_eval.py --out data/reports/gameplay-eval.json
.\.venv\Scripts\python.exe scripts/gameplay_eval.py --profiles keywords --repeat 1 --out data/reports/gameplay-keywords.json
~~~

报告记录逐轮原话、回复、工具回执和动作前后的实际存档，按场景完成、错写回合、误报价、跨会话撤回、台词要点与对话 P95 耗时分别汇总。漏做会影响完成率，误改工单、库存或线索会另外计数。模型请求报错单列。台词要点是预先指定的文本检查，角色风格另见原有 E 桶评测。

## 复现评测

网页、CLI 和默认评测共用一套轮次配置。老陈先按本轮输入检索该玩家最多 5 条生效记忆，综合语义相似度、时间衰减和重要性排序。向量暂不可用时，在最近的生效记忆中按文字匹配。新评测报告记录本次实际使用的配置，每次场景运行从独立的种子世界和空白玩家索引开始。

```bash
# 全量：27 场景 × 3 次（REPEAT=3），结果落 data/reports/baseline_<日期>_<时分>.json
.venv/Scripts/python.exe scripts/eval_runner.py

# 只跑指定场景（抽查用）
.venv/Scripts/python.exe scripts/eval_runner.py --only E3,E4,E7,A1

# 复查历史面查策略，输出到独立报告
.venv/Scripts/python.exe scripts/eval_runner.py --ablation direct --out data/reports/direct.json

# 消融矩阵：5 个配置逐个拨开关，沿用已有结果时支持续跑
.venv/Scripts/python.exe scripts/_grid_run.py

# 跨模型对比（需要 DASHSCOPE_API_KEY 当网关）
#   MODELS 默认就是本文档那三家（deepseek-flash / glm-5.2 / kimi-k2.7-code）
.venv/Scripts/python.exe scripts/sweep.py --ping-only            # 先只验连通，不花钱
.venv/Scripts/python.exe scripts/sweep.py                        # 三家各 81 runs
.venv/Scripts/python.exe scripts/sweep.py --only glm-5.2         # 只跑指定的
.venv/Scripts/python.exe scripts/sweep.py --summary-only         # 只重写汇总表，不花钱
```

> **跑 sweep 前先看 `scripts/sweep.py` 顶部的 `MODELS` 清单**：不传 `--only` 会跑清单里的**全部**模型。清单**已对齐本文档的三家对比**（改清单必须同一轮改报告，否则别人复现不出这些数字）。
>
> sweep 默认**跳过已有报告**，重跑加 `--force`。单模型约 20–40 分钟（视模型速度），三家合计约 1.5 小时。

### 单元测试（不花钱、不调模型）

接口、流式时序、反思解析、运行 harness 和前端脚本都有离线用例，模型和网络全部 mock 掉：

```bash
.venv/Scripts/python.exe -m unittest discover -s tests
node --test tests/test_frontend.cjs                     # Node 20+
```

记忆层另有 10 个断言场景（写入 / 覆盖沉底 / 版本链 / key 隔离 / 玩家隔离 / 检索过滤）：

```bash
.venv/Scripts/python.exe scripts/test_memory.py   # 全部通过打印 10/10 PASS
```

> 以上都不占模型额度（`test_10` 会过一次 embedding，成本可忽略）。27 个评测场景属于集成测试，要走真模型，见上面两条命令。

### 跑一次多少钱

按**成本上限**口径（全部 token 按输出价最高档估）：

| 跑什么 | 规模 | 约需 token | 成本上限 |
|---|---|---|---|
| 全量评测（单模型） | 81 runs | ≈ 88 万 | **≈ ¥7** |
| 消融矩阵（5 格） | 300 runs | ≈ 340 万 | **≈ ¥27** |
| 跨模型对比（三家） | 243 runs | ≈ 264 万 | **≈ ¥21** |

> 口径说明：`turn_log` 只记了 token 总量、没拆输入/输出，所以一律按最高输出价估算，结果为上限，非实际账单。要精确成本需把 token 拆成输入/输出两列。
>
> 降低成本：`--repeat 1` 试跑，或用 `--only` 指定场景。

评测结果落在 `data/reports/`（已被 `.gitignore` 忽略——每次跑都会重新生成，不入库）。

---

## 关于这个项目

个人项目。目标是把一个 AI Agent 做到"可评测"的程度：有客观判据、有消融对照、有跨模型验证，也有明确记录的局限。运行层补了一层轻量 harness：每轮可追、失败可分、排队有上限，整轮不重试。

实现细节的讨论走 Issue。

## License

[MIT](LICENSE)
