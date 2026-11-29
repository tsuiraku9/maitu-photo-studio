# 麦麦写真

麦麦在聊天中根据话题决定要不要分享照片。插件把想拍的画面、当前聊天资料、当天成片和图库候选交给视觉策划，由它决定构图和用图，写成生图提示词。成片生成后发回当前聊天，MaiBot 负责文字交流。

插件 ID 为 `maitu.photo-studio`。照片由你配置的图像服务生成，视觉策划、打标和文本嵌入使用 MaiBot 的模型任务。

## 使用前须知

一次拍摄通常会调用视觉策划和生图模型。启用嵌入检索、参考图提取和自动补库后，相应步骤会调用各自的模型。服务商按模型和请求计费，在写真任务详情中可以查看每一步的调用和用量。

在 `config.toml` 中设置传给视觉策划的资料。聊天图片、工具图片、当天成片和图库参考可以由视觉策划选中，作为附件发给生图服务。按聊天用途选择要传入的资料。

## 高度可定制

在 `config.toml` 的 `[studio]` 设置默认风格和拍摄资料，在 `[prompts]` 编辑各环节的提示词。视觉策划把风格要求和本次聊天里的拍摄意图写进同一段画面描述。

| 想调整的内容 | 配置项 | 作用 |
| --- | --- | --- |
| 构图、光线与画面风格 | `studio.style`、`prompts.planning_system`、`planning_instructions`、`negative_prompt` | 设定默认风格、视觉策划的写作要求和生图负面提示。 |
| 策划资料的写法 | `planning_input`、`planning_candidate`、`planning_source`、`planning_context_heading`、`planning_personality_heading` | 编排拍摄意图、图库候选、当天成片、聊天资料和人格设定。 |
| 每类参考图保留的特征 | `[prompts.reference_usage]` | 说明人物、服装、场景和物品参考图各自控制的可见特征。 |
| 麦麦如何使用工具 | `[prompts.generate_photo_tool]`、`[prompts.task_status_tool]` | 设置 MaiBot 规划器看到的简介、详细说明和参数说明。 |
| 参考图提取与审核 | `extract_person`、`extract_outfit`、`extract_scene`、`extract_other`、`generate_person_from_personality`、各 `tag_*` | 设定参考板的视角、需要保留的细节和标签要求。 |
| 自动补库 | `backfill_inspection`、`backfill_comparison`、`backfill_extraction`、`backfill_verification` | 调整识别素材、比对已有图库、提取和结果核验的要求。 |

`planning_input` 可用 `{description}`、`{style}` 和 `{reference_brief}`，分别表示拍摄意图、默认风格和选图资料。`planning_candidate` 可用 `{category}`、`{id}` 和 `{description}`，填写候选分类、编号和描述。编辑其它模板时，以 [默认配置](config.default.toml) 中的字段和占位符为准。标签模板用 `{{` 和 `}}` 表示 JSON 对象的大括号。

## 核心能力

| 能力 | 说明 |
| --- | --- |
| 聊天中的照片分享 | 自拍、生活照、环境照和物品细节共用一套拍摄流程，视觉策划按画面中可见的特征选图。 |
| 当天成片参考 | 同一聊天当天已发的照片、拍摄摘要、发送时间和用图供后续拍摄参考。 |
| 参考图库 | 分别管理人物、服装、场景和其他素材，可用文本嵌入或标签匹配筛选候选。 |
| 自动补库 | 成片发出后识别可复用的服装和场景，两类可分别开启。 |
| 任务追踪 | 查看选图、实际提示词、模型输出和发送结果，模型用量按模型汇总。 |
| 图片发送 | 照片在后台生成，按配置的大小上限准备发送图片，结果保留生成原图。 |

## 工具与执行方式

| 工具 | 使用方式 |
| --- | --- |
| `generate_photo` | MaiBot 规划器在照片适合当前话题时主动调用，通过 `description` 描述想拍的画面。插件把拍摄任务排入后台队列。 |
| `get_image_task_status` | 排查拍摄或发送异常时调用。同一次异常查询一次。平时从 WebUI 任务列表查看进度。 |

`success=true` 表示拍摄任务已入队。任务随后经过策划、生成和发送，成片发出后状态更新为 `sent`。

## 运行要求

插件在 MaiBot 的第三方插件运行环境中使用 Python 3.12 或更高版本，需要 `Pillow` 和 `httpx`。宿主与 SDK 的版本要求见 [插件清单](_manifest.json)。

### 图片服务和输出参数

`[openai]` 的 `base_url`、`api_key` 和 `generation_model` 指定写真使用的图像服务。需要从原图提取参考板时，配置 `reference_model` 和相应的请求方式。

| 请求方式 | 接口与参考图格式 |
| --- | --- |
| `images_api` | 文生图使用 `/images/generations`，带参考图的请求通过 `/images/edits` 上传 multipart 附件。 |
| `images_json` | 使用 Images API，在 JSON 中传入参考图的 data URL。 |
| `chat_completions` | 使用支持图片输出的 `/chat/completions` 多模态接口。 |

`generation_mode` 控制写真，`reference_mode` 控制参考板。两组用途可分别配置尺寸、质量、输出格式和审核强度。留空的输出参数由服务商决定。需要供应商自定义字段时，分别填入 `[openai.generation_extra_params]` 和 `[openai.reference_extra_params]`。参考板操作指定的分辨率优先于 `reference_size`。

### 辅助模型和图库候选

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `model_tasks.planning_task_name` | `vlm` | 视觉策划和补库判断使用的 MaiBot 模型任务。模型需要能在一次请求中读取多张图片。 |
| `model_tasks.tagging_task_name` | `vlm` | 参考图审核和打标使用的 MaiBot 模型任务。 |
| `studio.reference_search_mode` | `embedding` | `embedding` 使用 MaiBot 的默认文本嵌入任务。`tags` 匹配素材名称、有效标签和场景房间别名。 |
| `studio.candidates_per_category` | `3` | 每类送给视觉策划的图库候选数，范围为 1 到 5。当天成片用过的有效图库图也占用名额。 |

嵌入模式用拍摄意图与素材描述的语义相似度筛选候选。编辑名称或标签后，下次检索使用更新后的描述。视觉策划从候选图中选择能表现本次可见特征的素材。

## 安装

1. 将发布源码解压到 MaiBot 的第三方插件目录。保留下列文件结构。

   ```text
   MaiBot/plugins/maitu-photo-studio/
     _manifest.json
     plugin.py
     config.default.toml
     requirements.txt
     maitu_photo/
     webui.json
     webui/gallery.html
   ```

2. 在插件目录以 `config.default.toml` 为模板创建 `config.toml`，配置图像服务和 MaiBot 模型任务。把配置文件留在部署环境中。
3. 按部署环境的插件依赖管理方式安装 `requirements.txt`，加载插件，在 MaiBot 侧栏打开「麦麦写真」。

## 从 v0.4.1 升级

升级前备份 `config.toml` 和插件持久数据。配置版本从 `1.9.2` 更新为 `2.7.0`。已有图库、生图服务接入、管理员权限及同名的参考板提取和标签提示词可继续沿用。

| 需要核对的配置 | 升级后的设置 |
| --- | --- |
| 视觉策划模型 | `[model_tasks]` 的 `planning_task_name` 默认是 `vlm`。选择能一次读取多张图片的模型任务。 |
| 服装与场景容量 | `max_outfit_references`、`max_scene_references` 从 `[references]` 移至 `[studio]`。新版默认各 50，范围为 1 到 2000。 |
| 候选图数量 | `[model_tasks]` 的 `selection_candidate_limit_per_category` 改为 `[studio]` 的 `candidates_per_category`，范围为 1 到 5，默认 3。 |
| 检索和自动补库 | `[studio]` 默认使用嵌入检索，服装和场景自动补库默认关闭。选择 `tags` 可使用标签匹配。 |
| 自定义拍摄提示词 | 视觉策划、工具说明和补库指令采用新版模板。在 `[prompts]` 按对应环节填入自己的要求。 |
| 供应商额外参数 | `[openai.generation_extra_params]` 和 `[openai.reference_extra_params]` 恢复为空表。曾填写额外参数时，按备份填回对应表。 |

升级后对照备份核对移至 `[studio]` 的值。要调整服装和场景自动补库，分别设置 `auto_backfill_outfit` 和 `auto_backfill_scene`。

## 首次使用

1. 在「参考图库」导入常用素材。需要让麦麦的外观稳定时，先准备一张清楚的人物参考板。
2. 在 `config.toml` 的 `[studio]` 设置画面风格与可用资料。默认读取当前聊天和当天最近一张成片。
3. 在聊天中正常交流。话题适合分享一张照片时，麦麦使用 `generate_photo` 发起拍摄。
4. 在「任务列表」打开「详情与过程」，对照视觉策划选中的附件和发送给生图服务的提示词。

### 当前聊天与当天成片

| 配置项 | 默认值 | 提供给视觉策划的资料 |
| --- | --- | --- |
| `studio.include_planner_context` | `true` | 从 MaiBot 消息接口读取当前聊天最近 100 条消息中的文字和可用图片。 |
| `studio.include_tool_results` | `false` | 已进入 MaiBot 规划器请求、属于当前聊天的工具结果和图片。 |
| `studio.include_personality` | `false` | MaiBot 的 `personality.personality`，供视觉策划理解取景和表达偏好。 |
| `studio.daily_start_time` | `"04:00"` | 按 MaiBot 运行时区划分拍摄日。 |
| `studio.max_daily_photos` | `1` | 当前聊天在拍摄日内最近的已发成片。范围为 0 到 10，填写 `0` 时跳过这组资料。 |

当天成片附有发送时间、拍摄摘要和当时使用的参考图。视觉策划根据本次拍摄决定是否延续人物、穿搭或环境。聊天图、工具图、图库图和当天成片均可作为生图附件。聊天图与工具图合计最多传入 16 MiB。

### 发送图片压缩

`output.image_max_kb` 默认 `1024`，单位为 KB，每 KB 等于 1024 字节。超过上限时压缩发送图片，任务结果保留生成原图。参考图库的图片大小由 `references.max_kb` 单独设置。

### 生图失败重试

`openai.generation_max_retries` 默认 `0`。按服务商的请求与计费规则设置重试次数与 `generation_retry_backoff_seconds`。已有成片但发送失败的任务可在管理员入口重试投递。

### 日志与诊断

任务详情依次展示候选检索、视觉策划、实际用图、发给生图接口的提示词和发送回执。成片任务可以展开关联的补库子任务。聊天原文、人格设定、工具资料和图片在过程记录中用来源标记呈现。

「模型用量」按模型汇总调用次数、嵌入输入条数和接口返回的 Token，展开步骤可看单次调用。接口省略 Token 字段时，页面将该项标为「未提供」。检查插件加载和宿主连接时，可按 `logging.minimum_level` 调整插件日志级别。

## 网页参考图库管理

打开 MaiBot WebUI 侧栏的「麦麦写真」，通过页内导航切换两个页面。

- **参考图库**提供分类、名称和状态筛选。可预览来源与参考图，编辑名称和标签，审核、启停或删除素材。标签表单同时展示 AI 原标签、人工覆盖与生效标签。
- **任务列表**展示保留的照片、图库作业和自动补库任务。可按类型、来源、状态、任务号前缀和时间筛选。网页来源的图库作业可在此取消或重试，聊天任务可由 QQ 管理员处理。

### 上传与模型操作

| 图库分类 | 适合收录的内容 |
| --- | --- |
| 人物 | 一张全局身份参考板，保留人物在取景中可辨认的外观特征。 |
| 服装 | 常用穿搭及其版型、材质、配色和细节。 |
| 场景 | 卧室、客厅等私密室内空间的布局与固定陈设。 |
| 其他 | 饰品、眼镜、道具和常用物品。 |

选择「导入参考板」为已有素材打标，或选择「从照片提取」先制作参考图再打标。每批可提交最多 20 张，人物一次处理一张。上传暂存接收静态 JPEG、PNG 和 WebP，最大 20480 KB、4000 万像素。点击提交后才创建模型作业，结果在工作区查看。

人物参考板由最新导入或生成的条目接替。遇到待审核条目，可查看标签和审核原因，编辑或重标后启用。没有人物条目时，可使用「按人格生成人物」创建身份参考。

### 提交、删除与数据保留

相同分类中，规范化后的 JPEG 相同会使用原图库条目。导入、重标和提取通过任务记录显示结果。提交超时可通过回执和任务列表确认是否已受理。

删除需要确认，生效后从图库移除条目。正在被任务使用的素材受引用保护。插件保留处理后的来源图、参考图和任务所需的临时数据。上传暂存一小时后到期，图片预览使用运行时缓存。

### 前端源码与构建

`webui/src` 为写真工作区源码。运行 `python scripts/build_webui.py` 生成 `webui/gallery.html`，用 `python scripts/build_webui.py --check` 核验产物。页面通过 MaiBot 的 WebUI 桥接调用插件接口，配置在 `config.toml` 中编辑。

## 工具选择

### `generate_photo`

`description` 写想分享的画面，可以交代动作、地点、视角和希望对方看见的细节。熟悉的人、服装、地点和物品沿用聊天中的称呼。外观只写本次特意指定或要改变的特征，已知的可见细节由视觉策划通过选图呈现。

例如聊到在公园看书，拍摄意图可以写成「在长椅上自拍，给对方看看刚买的旧书和下午的树影」。视觉策划根据取景决定哪些参考图能呈现画面，选中的图片按实际附件顺序在提示词中引用为「图 1」「图 2」。同一份图片作为一张附件，可以承担多项用途。

### `get_image_task_status`

用于排查当前聊天的拍摄或投递异常。填写 `task_id` 查看指定任务，留空查看当前聊天最近一次拍摄。需要查看成片时，可在 `output.include_image_in_status` 开启且结果仍在保留期内传入 `include_image=true`。

### 图库管理权限

通过有效的 MaiBot WebUI 登录权限管理网页图库。QQ 管理员填入 `plugin.admin_user_ids`，格式为 `qq:用户ID`，随后使用 `/maitu` 管理命令。

## 工作原理

### 生图任务生命周期

```mermaid
flowchart TD
    A[麦麦在聊天中发起拍摄] --> B[保存拍摄任务]
    B --> C[收集聊天资料与当天成片并检索图库]
    C --> D[视觉策划决定构图与附件并撰写提示词]
    D --> E[按附件顺序编号并请求图像服务]
    E --> F[保存成片并发到当前聊天]
    F --> G[记录投递结果]
```

图库候选取自已启用且标签有效的条目。分类用于检索与管理，视觉策划按本次取景判断图中哪些特征值得参考。任务详情保留各环节的输入、结果与耗时。

### 参考图生成与自动补库

手动补库从导入或提取开始，随后打标、审核并按图库容量规则保存。启用自动补库后，成片成功发出且本次允许使用某类参考图但未选中时，才为该类安排补库。服装和场景在 `[studio]` 分别开启，每张成片每类最多收录一个素材。

```mermaid
flowchart TD
    A[成片已发出且符合该类补库条件] --> B[识别清晰且可独立复用的素材]
    B --> C[比对同类图库判断是否为新素材]
    C -->|新素材| D[从成片提取参考图]
    D --> E[核验参考图与成片中的素材一致]
    E -->|核验通过| F[打标与审核后入库]
```

识别阶段关注服装的版型、颜色和材质，或场景的布局与固定陈设。比对图库时使用所选的检索方式缩小范围，避免重复收录。提取结果与成片核验一致后进入图库审核。「其他」素材可通过手动导入或提取收录。

## 管理员命令

默认前缀为 `/maitu`，可用 `plugin.command_prefix` 设置。导入、提取和替换可在同一条消息中附上单图，也可回复一条单图消息，或使用当前聊天最近的一张单图。

```text
/maitu 帮助
/maitu 诊断

/maitu 人物 查看
/maitu 人物 提取
/maitu 人物 导入
/maitu 人物 生成 补充=短发圆脸
/maitu 人物 重生成
/maitu 人物 清空

/maitu 参考 提取 服装 名称=夏天裙子
/maitu 参考 导入 场景 名称=卧室
/maitu 参考 导入 其他 名称=银色耳环
/maitu 参考 列表 服装
/maitu 参考 查看 <参考图ID>
/maitu 参考 编辑 <参考图ID> 名称=名称 标签='{"styles":["casual"]}'
/maitu 参考 重标 <参考图ID>
/maitu 参考 重生成 <参考图ID>
/maitu 参考 替换 <参考图ID>
/maitu 参考 启用 <参考图ID>
/maitu 参考 审核通过 <参考图ID>
/maitu 参考 停用 <参考图ID>
/maitu 参考 删除 <参考图ID>

/maitu 连续 查看
/maitu 任务 列表
/maitu 任务 查看 <任务ID>
/maitu 任务 重试 <任务ID>
/maitu 任务 取消 <任务ID>
```

`/maitu 连续 查看` 显示当前聊天最近的成片资料。`/maitu 参考 审核通过` 用于启用标签有效的待审核参考图。删除参考图与清空人物参考需要二次确认，在收到令牌后的五分钟内重复执行原命令并带上 `确认令牌=<令牌>`。

## 参考图与数据

图库、队列、成片和 SQLite 位于 MaiBot 为插件分配的 `ctx.paths.data_dir`。缓存位于 `ctx.paths.runtime_dir`。配置文件与持久数据一同备份，回滚时使用对应版本的源码和备份。

- `references.max_kb`、`max_edge` 和 `max_pixels` 控制参考图处理上限。`review_min_confidence` 控制自动审核所需的最低置信度。
- `[studio]` 的三个容量项分别控制服装、场景和其他图库。达到上限时，`references.capacity_policy` 的 `reject` 停止新增，`evict_automatic` 可以淘汰未被引用的旧自动补库素材。
- `tasks.result_retention_hours` 控制成片保留时长，`tasks.metadata_retention_days` 控制任务详情保留时长。

## 常见问题

| 现象 | 排查方式 |
| --- | --- |
| 成片没有使用预期参考图 | 在任务详情比较候选列表和视觉策划的选图用途。检查素材是否启用、标签是否准确、候选名额是否充足。 |
| 视觉策划没有收到聊天图片 | 检查 `studio.include_planner_context`，并在过程记录查看本次可读的聊天素材。工具图片还需要开启 `studio.include_tool_results`，对应结果已进入当前聊天的规划器请求。 |
| 生图任务已入队，尚未收到照片 | 打开「任务列表」，查看视觉策划、图像请求和发送步骤处于哪个状态。 |
| 参考图处于待审核 | 查看标签和审核原因，编辑或重标后重新审核。 |
| 成片发出后没有自动补库 | 检查相应分类的开关以及本次选图记录。允许使用该类参考图且最终未选中时才会触发。 |
