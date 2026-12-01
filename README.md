# 小说写作框架

一个本地运行的 AI 小说写作框架：接入任意模型 API，**自动总结上下文、自动整理人物记忆**，
解决长对话中模型遗忘人物设定的问题。纯 Python 标准库实现，无需安装任何依赖。

## 特性

- **多 API 接入**：OpenAI 兼容接口（DeepSeek / Kimi / 智谱 / 通义 / OpenAI / Ollama…）、
  Anthropic Claude、Google Gemini，全部在 `config.json` 中配置，随时切换。
- **三层记忆，不会遗忘**：
  1. **作品设定**（题材/文风/世界观硬规则/大纲）—— 永久写入每次请求的系统提示；
  2. **人物与设定卡** —— 每轮对话自动抽取人物、地点、势力、规则、情节事实，去重合并；
     ★核心实体每轮必定注入，其余按当前语境自动检索；
  3. **记忆摘要** —— 当对话超出上下文窗口，较早的消息自动压缩成摘要，随请求注入，
     实现无限长度的连续创作。
- **正常聊天**：讨论 / 续写两种模式；流式输出、多作品、多对话、Markdown 渲染、导出。

## 快速开始

```powershell
cd "D:\ProgramData\program\github\oc写作"      # 换成你本地的目录
python run.py
```

浏览器打开 **http://127.0.0.1:8765**

> 从 GitHub clone 下来后，先复制一份配置模板：
>
> ```powershell
> copy config.example.json config.json
> ```
>
> `config.json` 用于保存你自己的 API Key，已被 `.gitignore` 排除，不会上传到仓库。

### 配置 API Key（三选一）

1. **界面配置**：顶部下拉选择模型服务，点击后自动测试连接（Key 也可在 `config.json` 中填）。
2. **config.json**：直接把对应服务的 `api_key` 从 `${环境变量}` 改成你的 Key。
3. **环境变量**：如 `$env:DEEPSEEK_API_KEY = "sk-..."` 后重启。

未配置 Key 时可先用「离线测试 (mock)」验证流程。

## 使用流程

1. 左侧新建**作品**，右侧「作品设定」填写题材、文风、世界观硬规则、大纲进度 → 保存。
2. 中间正常聊天讨论剧情，或切到「📖 续写」让它直接写正文。
3. 右侧「人物记忆」查看自动抽取的人物与事实，可手动增删改、标记 ★核心。
4. 「记忆摘要」查看/编辑自动压缩的早期剧情摘要。
5. 聊得越久记忆越丰富，上下文永远不超预算 —— **不会遗忘人物设定**。

## 配置说明（config.json）

| 字段 | 说明 |
|---|---|
| `default_provider` | 默认模型服务名 |
| `providers.*.type` | `openai` / `anthropic` / `google` / `mock` |
| `providers.*.base_url` | 接口地址（OpenAI 兼容服务填到 `/v1`） |
| `context.max_input_tokens` | 上下文预算（含摘要+实体卡+近期消息） |
| `context.auto_summarize` | 超预算时自动压缩历史对话 |
| `context.auto_extract` | 每轮自动抽取人物记忆 |
| `context.retrieve_entities` | 按语境检索注入的实体数量 |
| `context.summary_max_chars` | 摘要长度上限 |

## 数据存储

所有数据在 `D:\ProgramData\program\github\oc写作\data\projects\<作品ID>\`：

- `project.json` — 作品设定
- `sessions\<对话ID>.json` — 消息、记忆摘要、压缩进度
- `entities.json` — 人物/地点/势力/物品/规则/情节记忆

直接备份整个 `data` 目录即可迁移。

## 目录结构

```
D:\ProgramData\program\github\oc写作\
├── run.py              # 启动入口
├── config.json         # 模型服务与参数配置
├── app\
│   ├── config.py       # 配置加载（支持 ${环境变量}）
│   ├── llm.py          # API 适配层（openai/anthropic/google/mock，流式）
│   ├── store.py        # 项目/会话/实体持久化
│   ├── memory.py       # 记忆核心：抽取合并、语境检索、上下文组装
│   ├── agent.py        # 编排：流式回复 → 自动摘要 → 自动抽取
│   ├── server.py       # HTTP + SSE 服务（标准库）
│   └── static\index.html  # 前端界面
└── data\               # 运行数据（自动创建）
```

## 常见问题

- **回复报「未配置 API Key」**：按上面三种方式之一填入 Key。
- **想换模型**：顶部下拉直接切换，或改 `config.json` 的 `model` 字段。
- **记忆抽取没生效**：点右侧「⚡ 立即整理记忆」手动触发；或检查 `auto_extract` 是否为 true。
- **上下文想更长/更短**：调 `max_input_tokens`（需模型窗口支持）。
