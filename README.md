# IMAGO·FUSION

IMAGO·FUSION 是 **IMAGO·映相** 骨架与 **大香蕉（astrbot_plugin_big_banana）AstrBot 原生 Provider 桥接** 的融合插件：保留映相的提示词优化、Persona 出镜、绘图额度、多节点 fallback 与素材管理，新增「走 AstrBot 已配置 Provider（反代 / 网页端模型）出图」的原生路由。

- 版本：`1.5.4`（`metadata.yaml` / `__init__.py` / `main.py` 的 `@register` / 本行**四处一致**；更新内容见 `CHANGELOG.md` 顶部的 1.5.4 节）
- AstrBot：`>=4.16,<5`
- 依赖：`aiohttp>=3.9,<4`、`pillow>=10`（参考图压缩及 360px 缩略图使用 Pillow；压缩失败会保留原图）

运行数据写入 AstrBot 分配的 `plugin_data/imago_fusion/`，**不读写** `plugin_data/imago/`（如需继承原插件的 Persona 素材，手工复制该目录）。

## 1.5.4：创作测试台与系统设置

- **查看组装提示词**只做 Dry-Run：展示提示词分层及参考图的本地压缩结果估算，不发起生图、不执行百度后处理、不写任务历史。开启副脑时仍可能调用文字模型并产生文本模型用量。
- **真实试跑**走选定绘图节点（或按当前配置自动调度），可能产生生图费用；勾选百度后处理还须全局已启用相应能力。结果与失败任务写入管理台历史，不发送到群聊、不消耗用户的插件绘图额度。
- **系统设置**支持按字段保存、布尔开关即时保存；绘图节点仍在独立的节点页管理。掩码表示保留凭据，节点改址不得沿用绑定至旧主机的 Key。
- 从 1.5.3 升级不需要重新迁移配置。

## 1.5.3：测试模型与调试模式

- 在管理台的节点编辑表单里点「测试连接并获取模型」。OpenAI 图像／对话、Gemini 和 xAI 只请求标准模型列表，不触发生图，也不保证列表里的每个模型都支持生图。更改主机后必须本次明确填入新 Key 才能探测；探测不保存地址、Key 或绑定。已有节点和既有配置的拨动开关即时保存，其他修改（包括新节点）使用顶部或底部保存按钮。
- `task_config.debug_mode` 默认关闭。群聊生图失败时，会话 Chat Provider 只接收抽象失败信号并按会话人设圆场；失败时的这次调用独立于成功配文，可能产生文本模型用量。开启调试后，群聊改发脱敏诊断，日志也会记录脱敏后的完整出站提示词（仅以占位符表示参考图）。调试完建议关闭，避免日志长期保留画面描述。
- 从 1.5.2 升级不需要重跑迁移器；缺少 `debug_mode` 时自动按关闭处理。

## v1.4.2 的三处修复（默认不加配置）

`1.4.2` 不加配置键、不换 schema、不改默认值；三处都只改插件内部的取值与记录方式：

- **群图 `@` 归属冻结**：六个绘图入口（`/f画`、`/f拍照`、两个快捷命令、两个 LLM 工具）在**第一次可能让出控制之前**拍下不可变的发起人/会话/平台/结构化会话类型快照，任务归属、群聊判定、主动发送事件与出站 `@` 全部取自这份快照，不再回读被钩子或后续事件改写过的事件对象；装饰钩子改链、`event.send()` 旁发与主发走同一道提及守门（只允许冻结触发者本人、最多一个），非法/缺失目标的有图成功回包是**静默纯图**，私聊与关闭 `@` 不新增提及。
- **Persona 绑定与图库**：WebUI 上传在**点击瞬间**锁定当时的 Persona，读文件挂起期间切换界面不会把图写进后一个 Persona；`/f拍照`、`ref_upload` 与两个工具按宿主 resolver 的最终有效人格精确绑定一次。图库读取区分**缺目录 / 空库 / 枚举或读取失败**三态（读取失败按安全失败处理、不再静默当空库），显式参考图仍在最前、不被节点限额截断，原图不变。
- **成功 attempt 单一记账**：普通、备用节点、同节点备用模型、文字降级四条真实出图路径统一记录最终成功的节点/模型/模式；任务清单 `attempts.succeeded` 与终态 `INFO` 行来自同一份投影，运行期另记每个实际发往节点的腿的显式/人格图数、有效 `limit` 与未发原因（纯文字腿一律 0/0）。空结果（适配器返回 0 张）现在按 `no_output` 结算并继续 fallback，不再留下伪成功。

## v1.4.3 的收拢（先迁移、再换代码）

`1.4.3` 把散在十处的历史口径收成一套契约。**从 1.4.1 / 1.4.2 升级必须先跑迁移器**（源码路径 `tools/migrate_v143.py`，交付件是与 tar 同目录的 `migrate_v143.py`，默认 dry-run），不能无损时它会在**写入前**阻断并给出稳定原因码：

```bash
# PACKAGE_DIR 是已校验的交件目录，CONFIG 是已核验的旧配置，MIG_ORIGINAL 是未占用的受保护备份路径。
python "$PACKAGE_DIR/migrate_v143.py" --config "$CONFIG" --backup "$MIG_ORIGINAL" --json
# 仅在预检零退出且结果符合预期时执行；否则停在旧版。
python "$PACKAGE_DIR/migrate_v143.py" --config "$CONFIG" --backup "$MIG_ORIGINAL" --json --apply
```

- **百度两个能力合并成 `baidu_config`**：一套凭据 + 两个开关（增强尺寸不变、放大长宽各 2×），共享超时/代理/容量；增强有效上限 `min(共享,10)` MB、放大 `min(共享,4)` MB。
- **节点级参数整体退役**：`custom_params` 从 Schema、插件页、保存接口与适配器里全部移除；`thinking`、`default_size` 仍是独立节点设置，真正的「调用级参数」（`size`/`quality`/`resolution`/`edit_mode`/`image_size` 等）只从请求的 `extra_params` 进来。
- **七协议只翻译显示名**：选项值保持稳定英文 ID；插件页切换接口只回填空地址或未手改的旧默认值。
- **参考图压缩改用 MB 小数**（`target_mb`/`min_mb`，1 MB = 1,048,576 B），像素总数改固定内控 16,777,216（读头即判、不解码）。
- **降级只看实发角色**、共用一套降级时钟；纯文字腿不带图、不带关系声明；每任务最多一次真实识图调用（失败也占名额），换图集不再识图。
- **退役 ChatMemory 配文上下文**：配文预生成与最终发送都不再读写会话记忆。
- **凭据与主机绑定（逐把 Key）**：插件在第一次真正使用前就固定「这把 Key 属于哪个主机」；换域后仍用旧 Key（含换序、部分沿用、填回旧 Key）一律拒绝——插件页 400 `cross_host_requires_keys`，宿主侧由运行时在发送前拦下该节点（`credential_origin_changed`）。填新 Key 或先清空即可恢复。**正常轮换不会解除旧 Key 的限制**：每把 Key 永远只认它第一次出现的主机。详见「凭据与主机绑定」。

## 与 IMAGO·映相 的关系

| 项 | IMAGO·映相 (`imago`) | IMAGO·FUSION (`imago_fusion`) |
| --- | --- | --- |
| 命令组 | `/imago`、`/画`、`/拍照` | `/imago_fusion`、`/f画`、`/f拍照`（兼容 `/imago` 别名） |
| LLM 工具 | `generate_image`、`generate_persona_image`、`list_local_persona` | `generate_fusion_image`、`generate_fusion_persona_image`、`list_local_persona` |
| Web API | `/imago/*` | `/imago_fusion/*` |
| 数据目录 | `plugin_data/imago/` | `plugin_data/imago_fusion/` |
| 节点类型 | HTTP 直连 | 6 种 HTTP 直连 + `astrbot_native`（原生 Provider） |
| 出图路径 | HTTP 直连 | HTTP 直连 + AstrBot provider 路由（`llm_generate` / `text_chat_stream`） |

插件 Web 路由与运行数据相互独立，但从 1.5.0 起兼容 `/imago` 别名，且两者都有 `list_local_persona` 工具。避免同时启用两个插件，以免宿主发生命令或工具名冲突。

## 安装与升级（三种起点分开处理）

发布包**不含** `tools/`、`test/` 与 `DESIGN.md`；迁移器与构建校验脚本属于交付包外的受控工具，必须从**包外**先校验再运行。

### A. 全新安装（没有旧配置、没有 `node_credentials.json`）

1. 把 `imago_fusion` 放入 AstrBot 插件目录并加载，在管理台启用。AstrBot 4.30.3 的外部导航标题为 **IMAGO·FUSION**；页面标识仍是 `webui`，原有入口不变。标题由 `metadata.yaml` 的 `pages` 声明提供，`pages/webui/_page.json` 不用于此版本宿主的导航标题解析。
2. 新装**不会**自动登记任何凭据；在插件管理台确认首个节点的可信地址、实际输入可信 Key 并显式保存，确认该节点在 `bindings.registered` 且无绑定写入失败后再绘图。
3. 打开百度能力前先确认控制台已勾选对应能力；未填整对 Key 时两个开关即使打开也**零请求、零费用**。

### B. 从 1.4.1 / 1.4.2 升级（必须先迁移、再换代码）

1. **整目录备份**旧插件与 `data/config/imago_fusion_config.json`，并单独备份 `plugin_data/imago_fusion/node_credentials.json`（若存在）；记下原文件的权限与属主。
2. 用已校验的**包外侧车**（与 tar 同级的 `migrate_v143.py`）先预检，再 `--apply`；预检未通过时**停在旧版**，不要先覆盖代码。命令见「v1.4.3 的收拢」。
3. 确认备份可用后，按受控替换流程换上新插件目录（不要原地解压覆盖）。
4. 保留原有绑定文件；未改且已有可信原址记录的节点不重新登记。未登记的 HTTP 节点按下文核实原目标、实际重填 Key 并检查登记回执；**不要删状态文件**。
5. 确认两个百度开关的实际状态与计费预期；先跑一次无费用合成检查，再放真实任务。

### C. 从更早的 1.4.3 候选（含 R8/R9）升级

绑定文件按原字节保留；新候选**不会**把旧文件当作「未登记」清空，也不会因为一次重载自动登记。重载后只对本次确实改过地址/Key 的节点显式保存；未改动的节点沿用已校验的既有绑定。若状态文件读取失败，按下面「整个文件读不出来」的恢复路径处理，**不要删除**它。

## 节点配置


### 1. 原生路由节点（反代 / 网页端模型）

先在 AstrBot「服务提供商」里配好一个 Chat Provider（例如 `cpa_Gemini/web-gemini-image`，它自带上游地址与密钥），再在插件里新增节点：

| 字段 | 值 |
| --- | --- |
| 节点 ID | 任意唯一标识，如 `native_web_gemini` |
| 接口类型 | `astrbot_native` |
| 原生 Provider | `cpa_Gemini/web-gemini-image`（下拉选择，`_special: select_provider`） |
| 流式 | 默认关闭；开启后走 `provider.text_chat_stream` |
| Base URL / API Key | **留空**（鉴权与地址都由 AstrBot Provider 决定） |
| 参考图总上限 | 建议显式设置，如 `14`；`0` 表示不限制 |

原生路由的图片提取分两级（与设计契约 §2.4 一致）：

1. `LLMResponse.result_chain` 里的 `Image` 组件（`url` 优先，其次 `file`）；
2. 正文里的 Markdown 图片链接（`![alt](src)`，支持 `<...>` 包裹）。

只接受 `http://`、`https://`、`data:image/`、`base64://` 四类引用；裸本地路径与 `file://` 一律跳过（避免 provider 消息链读宿主文件）。**适配器不解码、不下载、不判断格式**：引用统一交给 `core/network.py` 处理，体积上限、魔数校验与私网守卫都在那里。

**出图张数（`count`）语义**：单次聊天调用通常只出 1 张图，因此适配器会**循环调用直至凑满 `count` 张不同引用，最多 4 次**；若 AstrBot Provider id 不存在，**立即中断本轮并让位给下一个节点 fallback**（错误的 id 重试也不会变对）。单次调用失败只记日志并继续；节点部分成功时返回已拿到的图片，不把整个任务判失败。

### 2. HTTP 直连节点

七种协议用**稳定英文 ID**（存量配置原样可读、原样写回），面板只把显示名翻译成中文：

| 类型（稳定 ID） | 面板显示名 | 默认地址 / 地址口径 | 说明 |
| --- | --- | --- | --- |
| `openai_image` | OpenAI 图像接口 | `https://api.openai.com/v1` | images API / multipart |
| `openai_chat` | OpenAI 对话接口 | `https://api.openai.com/v1` | chat/completions |
| `gemini_official` | Gemini 官方接口 | `https://generativelanguage.googleapis.com/v1beta` | generateContent；**本地反代必须带 `/v1beta`**，否则 404 |
| `dashscope_multimodal` | 百炼多模态接口 | `https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation` | 完整 POST URL |
| `custom_endpoint` | 自定义 JSON 接口 | **无默认**（必须填完整 POST URL，插件不猜） | 插件自定义 JSON |
| `astrbot_native` | AstrBot 原生服务 | **留空**（地址与鉴权都由 AstrBot Provider 决定） | 原生路由 |
| `xai_image` | xAI 图像接口 | `https://api.x.ai/v1` | images API；改图默认 JSON，可切 multipart |

**地址联动只在插件管理台里生效**：切换接口类型时，只有「空地址」或「恰好等于上一个类型默认值」的地址会被回填成新类型的默认值；**手填地址、反代地址、`enable_proxy` 一律原样保留**，原生节点不填地址，`custom_endpoint` 不会被猜成任何默认值。宿主（AstrBot 设置页）的通用编辑器**没有跨字段联动**，改类型不会改地址——请按上表手填；插件在保存时只做一件可证明安全的事：把**空地址**补成该类型的默认值，或让**未手改的旧默认值**跟随新类型的默认值。

### 凭据与主机绑定（1.4.3）

**一句话**：读与写分开。**发送前只做只读复核**（有可信记录就比对、没有就拒绝），**登记只发生在插件管理台里显式保存该节点时**，而且必须写进状态文件才算数。因此「宿主面板只改地址并重载」「只是改了别的设置」「Key 换了个顺序」都不会把旧 Key 授权到新主机。

- **绑定粒度是每一把 Key**：`api_keys` 里每个 Key 单独取 `sha256` 前 16 位，按**集合**比较（与顺序无关；散列的是 Key 的实际字节，因此**区分大小写**）。因此多 Key 换序、删掉一把、再加一把旧 Key 都不会被当成「换了新凭据」，仍然拒绝发往新主机。
- **没登记就发不出去**：插件加载/重载**只读取**状态文件，不会因为「当前配置里有地址和 Key」就自动登记。未登记的节点在发送前被拦下，原因码 `credential_binding_unregistered`，先独立核对可信原目标，再在**插件管理台 → 节点配置实际重填可信 Key** 并显式保存；核对该节点在 `bindings.registered` 且无绑定写入失败，确认可用后才开始任务。空白、`********`、改无关项、宿主普通保存/重载或只恢复可写都不算。已有可信原址记录的不重登记，`astrbot_native` 不参与。
- **哪些保存算「显式登记」**：新建节点、重填/提交 Key、改地址（含从空地址变成有地址）、勾选清空 Key。只是把整表原样保存（节点行没变、也没提交 Key）不算——它不会登记新节点，也不会把之前失败的提案补写进去。`astrbot_native` 节点不登记（鉴权由 AstrBot Provider 托管）。
- **同主机改路径放行**：`https://api.invalid/v1` → `https://api.invalid/v2` 属于同一 origin（同协议、同主机、同端口），照常可用；手动反代（含 `127.0.0.1:8317` 这类本地地址）也是新的 origin，第一次配置即登记。
- **换域时怎么恢复**：在该节点上**填一个新主机真正要用的 Key**（或先勾选「清空 API Key」把旧凭据清掉），保存即可。填回旧主机的 Key 同样会被拒——服务端分不清「这 Key 是不是新主机发的」，按最保守处理。
- **换新 Key 不等于解除旧限制**：把节点迁到新主机并填一把**全新的** Key 是允许的（新 Key 从此归属新主机）；但**之前用过的旧 Key 仍然只属于它原来的主机**——之后把配置指回旧 Key、或把旧 Key 拿到第三个主机，都会被拒。合法轮换只更新「当前主机」，**不会重写历史归属**。
- **两个入口都拦**：插件管理台保存时整单 400（`cross_host_requires_keys`，提示里带恢复路径）；宿主设置页的通用编辑器没有跨字段联动、也不经过插件 Web API，所以宿主侧保存**不会**被插件拦下——但运行时在**真正发送前**还会再判一次，只停受影响节点（`credential_origin_changed`），并把原因写进任务告警，不打印任何 Key。
- **整个文件读不出来**：权限问题、非 JSON、顶层形状不对时，插件不会「当作第一次见」放行，而是按无法判定处理——所有**带 Key 的非原生节点**在这一轮被拦下，原因码 `credential_binding_unreadable`，告警里带恢复路径：**用已核对过字节、权限与属主的原件恢复 `node_credentials.json`**；恢复前不要启动真实任务。**不要用删除文件当解封**——删掉受信状态会让所有节点回到未登记，既不能证明历史归属，也会把「配置被改过」这一事实抹掉。无 Key / `astrbot_native` 节点照常跑；此时**文件本身一个字节都不写**。
- **绑定状态写不进去（`credential_binding_unpersisted`）**：**先落盘、再放行**——显式保存触发的新归属必须在 `node_credentials.json` 里真的写成功，插件才认；写失败时内存回滚到保存前的可信状态，插件页会在 `warnings` 里如实回一条 `credential_binding_unpersisted`（不静默吞掉），该节点在发送前被拦下（恢复路径：检查插件数据目录是否可写——磁盘、权限、只读挂载，处理完再保存一次）。这条没落盘的归属不会被当前进程、下一次检查、重新加载后的新实例、或随后一次无关保存当成已授权；已经落盘的健康节点与 `astrbot_native` 节点照常可用。
- **单条记录不可判定**：`origin` 缺失或不可用、`keys` 类型不对，或者 1.4.3 自己写出的记录里 `seen`（每把 Key 的首次归属）损坏、缺一条、甚至整段缺失——都只算「**这个节点**不可判定」：该节点在发送前被拦下（同样 `credential_binding_unreadable`、适配器 0 次调用），**不会被当成首次使用重新登记，也不会被静默补齐**；历史归属绝不会用「当前配置里的地址」推出来。读取和保存都不会改写这条记录；只有**别的健康节点**发生合法更新、整个文件被重新序列化时，这条坏记录才作为**原对象原样保留**（其余条目可能被重写，因此这时不要指望整个文件字节不变）。修好或还原这条记录后重载即可恢复。手动代理、`astrbot_native`（地址与鉴权由 AstrBot Provider 决定）、没有 Key 或没有地址的节点都不受换域这条约束。

- **删除回执**：只有节点出现在 `bindings.forgotten` 才证明绑定已持久清除（没有 `bindings.deleted`）；`bindings.absent` 表示原无，`bindings.unforgotten` 表示未能清除，若同在 `bindings.unreadable` 则状态不可判定。HTTP 200 仅表示配置/主节点保存成功；遇未清除或不可判定保留现场，不靠重载、强删文件或放宽权限核销。

**绑定状态文件**：`plugin_data/imago_fusion/node_credentials.json`（权限 0600；`version` 字段记录格式版本，`nodes.<节点>` 下只存 `origin`、逐把 Key 的截断哈希 `keys`，以及**每把 Key 的首次归属主机** `seen`；不含 Key 明文，也不含 base_url 之外的任何内容）。它属于插件数据，可随 `plugin_data/imago_fusion/` 一起备份；恢复时**连文件一起还原**即可继续沿用既有绑定。**不要手工编辑这个文件**：给某条记录补 `seen`／改 `origin` 都可能让内容看似合法、实际历史对不上；要修就还原**已核对字节、权限与属主**的备份。**删除它不是恢复路径**：删掉等于把全部节点打回未登记，重载不会自动重建，且无法再证明旧归属；如果怀疑配置被改过，先停任务、核对 `base_url` 与 Key，再从备份恢复，**不要删**。

- `api_keys` 支持逐行多个 Key，节点内**按调用顺序轮换**（不随机打乱），第 N 次尝试用第 N%K 个 Key。
- `fallback_order`：数字小的先试，同值按列表顺序；WebUI 选定的主节点永远第一个尝试。
- `enable_proxy`：仅 HTTP 直连节点生效，走全局「出站代理地址」；原生路由节点该开关无效（代理由 AstrBot provider_source 决定）。本地反代 `127.0.0.1` 不要开。

调用顺序：

```text
主节点默认模型 → 主节点备选模型 → 其他节点默认模型 → 其他节点备选模型
```

### 3. `模板名/模型名` 覆写（默认关闭，**不推荐开启**）

`template_override` 开启后，主节点可以写成 `模板名/模型名` 覆写该模板的模型。判据要求 `/` 前**确实是已配置的模板名**，因此 AstrBot 原生 id（`cpa_Gemini/web-gemini-image`）不会被误当作覆写语法 —— 这是与大香蕉原实现的关键差异：原实现先按模板名查表再 `partition("/")`，只要用户建了一个与原生 id 前缀同名的模板，原生路由就会被静默换成「模板 base_url + 模板 key + 覆写模型名」。

**不推荐开启**：该语法与 AstrBot 原生 provider id 形态相同（都含 `/`），一旦命名碰撞就会改变主节点的实际去向。插件已加碰撞守卫——若 `/` 前的模板名与某个 `astrbot_native` 节点 id **完全相同**，会记一条 WARNING 并**跳过覆写**，把引用留给原生节点解析（例如模板名写成 `cpa_Gemini` 而原生节点 id 就是 `cpa_Gemini`）。守卫只覆盖完全同名的情况，语义上仍建议用节点的 `available_models` 做模型回退，而不是依赖本开关。

## 参考图压缩（默认开启，`reference_compress_config`，6 键）

**为什么**：发往绘图节点的参考图决定了上传耗时与失败率。1.4.1 起，凡是**发往 provider 的参考图副本**都会先压缩一次；本地 `inputs/` 里的原素材、出图结果、增强/放大产物**完全不参与**压缩。

**覆盖面（同一个入口，七类来源一视同仁）**：①消息链里的 `Image` 组件；②`data:image/...;base64`；③`base64://`；④`http(s)` 链接（含引用消息与正文 Markdown 链接）；⑤引用消息里的图片（deferred 解析）；⑥后台 deferred 的链接；⑦Persona 参考图（含 `ref-upload` 上传的素材）。压缩发生在「参考图全部就绪之后、第一次请求节点之前」，每任务只算一次，重试与切换节点不会重复有损。

| 键 | 默认 | 限制 | 说明 |
| --- | --- | --- | --- |
| `enable` | **true** | bool | 关闭后**零解码、零新增文件、零新增日志**，发送字节与 1.4.0 逐字节一致（超时修复与回吐守卫**不受影响**） |
| `max_edge` | 1536 | 0–4096 | 最长边上限，**只缩不放**；`0` = 完全不缩放（含未达标后的缩边轮次） |
| `jpeg_quality` | 85 | 40–95 | JPEG 起始质量；未达标按 10 递减，下限 40 |
| `target_mb` | 0.125 | 0.03125–2（小数） | 目标体积，**按 1 MB = 1,048,576 B 精确换算**（`0.125` = 128 KiB，`0.03125` = 32 KiB） |
| `min_mb` | 0.03125 | 0–1（小数） | 小于该体积直接原样发送（零解码）；`0` = 全部参与 |
| `keep_alpha` | false | bool | 关闭时透明区域合成白底再按 JPEG 输出；开启时保留 alpha 并输出 PNG |

> `1.4.3` 起容量单位**只用 MB 小数**（`target_mb` / `min_mb`），旧的 `target_kb` / `min_bytes` 两个键已删除。像素总数不再是配置项：`16,777,216 px`（4096×4096）是插件内部固定守卫，读图片头后超限就**不解码**直接原样发送。

**在面板里怎么配**：管理台 →「节点管理」标签页 →「参考图策略」区，第二张卡片就是**参考图压缩**（第一张是**参考图文字降级**，两者独立、互不隶属）。卡片上的每个控件都来自后端 `GROUP_DEFS` 的字段表，所以**界面上的范围、单位、默认值与上表逐项一致**；改完点右上角「保存配置」（`providers/save`），节点与这两组参考图策略在同一次原子写入里落盘。额度是另一个标签页的「保存额度」按钮（`quotas/save`），两者是**不同请求**——点「保存配置」不会顺带保存额度，「保存额度」也不会保存这两组参考图策略。

- 数值控件带 `min`/`max`，越界保存时后端按上表**钳制**（不是拒绝整单）；类型不对（比如把数字填成对象）只对该字段告警「取值无效，已保留原值」，其它字段照写。
- `enable` 是这个组的唯一总开关：关掉后这张卡片仍然可见（可随时改回去），但**本次保存后立即按原字节发送**，不产生压缩产物、压缩诊断与压缩日志。**这不是关闭全部诊断**：超时、回吐闸那条链路不归压缩组管，开关前后照旧运行。
- `target_mb` 是**软目标**：达不到就发最小的候选并在日志里标 `target_unmet`；**不会**为了凑体积继续降质或缩边到糊。保存后原值回读（例如 `0.0625`）不会被截断成整数或两位小数。
- 这张卡片**不是**「图像清晰度增强」和「图像无损放大」—— 那两个是下面两节的可选外部服务，处理的是**成品图**且按次计费；压缩只处理**发往节点的参考图副本**，纯本地、无网络、无费用。

**算法**：先看体积（低于 `min_mb` 不动）→ 只读图片头取尺寸（超过内部固定上限 16,777,216 px 直接不解码就放弃）→ 解码首帧 + EXIF 方向归一 → 透明处理 → 长边缩放 → 质量阶梯。最多 9 次编码（3 个质量档 × 3 个尺寸档），达标即停；**最终只接受"比原图更小"的候选**，否则原样发送（`no_gain`）；达不到 `target_mb` 时保留最小候选并标 `target_unmet`，不会为了达标把图压花。

**产物与命名**：默认输出 `image/jpeg`，文件名后缀随之改成 `.jpg`；`keep_alpha=true` 且确实带 alpha 时输出 `image/png` + `.png`。压缩只影响发给节点的副本，`task.json` 的 `inputs[]` 仍是**原始字节与原始 sha256**。

**诊断（不含图片内容 / URL / base64）**：

- INFO：`参考图压缩 in=<字节>B out=<字节>B <长边>px q<质量> <耗时>ms`（未达标追加 ` target_unmet`）
- DEBUG：`参考图压缩 skip reason=<under_min_bytes|too_many_pixels|no_gain> bytes=<n>`（`min_bytes` 是内部换算视图，不是配置键）
- WARNING（每任务至多一条）：`参考图压缩失败，回退原图: <异常类型与消息>`；Pillow 不可用时为 `参考图压缩不可用：Pillow 未安装，参考图按原样发送`
- `task.json` 的 `reference_compress` 记 `in_bytes / out_bytes / compressed / target_unmet / skipped / failed` 的有界摘要；每次尝试实际发出的字节数记在运行期的 `task.runtime["attempt_meta"]["references"][]`。

**体积口径**：`storage_config.max_upload_mb` 是**入站**上限，按 1 MB = 1024×1024 字节算，默认 20 MB = **20971520 字节**；压缩发生在该判定**之后**，所以不会把一张超限的入站图片"救回来"。

## 回吐守卫（默认开启，无配置键）

模型偶尔会把参考图**原样**当成"成品"返回（反代 / 网页端模型常见）。1.4.1 在"成品图已落盘、尚未增强/放大"的位置加了一道闸门：拿这张成品与**本次成功尝试实际发出去的那组参考图**（含压缩后的副本与被采样的 Persona 图）比对，命中即丢弃这张"成品"。

**命中判据（精确，不近似）**：

1. 字节完全相同；或
2. EXIF 方向归一后**同尺寸**，且解码出的 RGBA 像素**逐像素完全相等**。

不做感知哈希、灰度缩略图或"相似度"阈值；任一侧解码失败、超出比较上限（4000 万像素 / 64 MiB）、或取不到成功尝试的快照时，**一律放行**并只记 `unknown`。

**结果分类**：全部被拦 → `NO_OUTPUT` + `no_change`，用户收到固定文案「这次没有生成新图，模型把参考图原样送了回来。请重试或换个节点。」；部分被拦 → `PARTIAL_SUCCESS`，只发有效图；未命中 → 照旧。**不自动重试、不额外调用节点**——闸门本身不产生新的绘图请求，被拦的 provider 原件保留在 `outputs/`（但不进 `task.json` 的 `outputs[]`）。

> 费用口径：全部被拦时不生成成功配文。群聊日常模式仍可能调用一次会话 Chat Provider 圆场；调试模式和私聊不为全回吐额外调用。若启用 `task_config.llm_caption_pregen`，此前启动的预生成将被取消，但**取消不等于未产生用量**。

**诊断**：INFO `回吐闸 检查=<n> 拦下=<m> 放行=<k> 未知=<j>`（纯文字降级这种"这一轮没发参考图"的情况另打 `references_sent=0`，与"闸门没跑"区分开）；`task.json` 的 `echo_guard` 记 `checked / blocked / passed / unknown / references_sent / no_change` 与被拦文件的相对名（不含图片内容）。

## 超时归因与排障

| 到期层 | 预算 | 结果 |
| --- | --- | --- |
| 共享 HTTP 会话 | `connect=15s`（连接池等候或建立新连接；不是上传／读取时限） | `session_connect`，该次尝试失败，继续既有回退 |
| 节点单腿 | `providers[].timeout`（默认 180s，最小 10s） | 定时器实际到期才记 `node_budget`；纯文字降级还有独立的共享阶段截止 `text_stage_budget` |
| 任务整体 | `task_config.generation_timeout`（默认 300s，最小 30s，从创建起算） | 只有总预算实际用完才是 `TIMED_OUT`，`errors` 含 `timeout`，不发下一腿、不退款 |

提前抛出的普通 `TimeoutError` 若不能证实来源，记 `timeout_kind=unknown`、`timeout=null`，继续原有回退，不能据此调大节点超时。用户取消保留 `CANCELLED` 和原有退款规则。

`task.json` 的 `attempts.diagnostics` 与日志记录预算、实际耗时、异常类名、可观察的请求阶段、上传字节及可见 HTTP 状态。连接池排队、建立连接、发送请求头/正文及收到响应头按实际回调记录；阶段表示最后可证的进度，不代表上传完成或对端已经处理。无回调证据就写 `unknown`，不按图片大小推算字节。不写超时异常原文、请求 URL、凭据或请求正文。

## 百度图像增强与放大（可选，**默认关闭**，`baidu_config`，7 键）

出图成功后，成品图可以依次走两级百度服务，**先增强、后放大**，每一级各自预检、各自熔断、**任一级失败或跳过都保留上一级产物**（绝不回退原图重试）：

```text
出图结果 → 落盘 → [第 1 级] 图像清晰度增强（尺寸不变） → [第 2 级] 图像无损放大（长宽各 2×） → 发送
```

| 键 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `api_key` / `secret_key` | 空 | 字符串 | 「图像增强与特效」应用的**同一对** key；任一为空视为未配置，**不发任何请求**。两级共用这一对。 |
| `enable_enhance` | `false` | bool | 第 1 级：图像清晰度增强（`image_definition_enhance`，去噪/纹理优化，**输出尺寸不变**） |
| `enable_upscale` | `false` | bool | 第 2 级：图像无损放大（`image_quality_enhance`，**长宽各 2×**、面积 ×4） |
| `timeout_seconds` | `20` | 5–60 | **两级共用**的单张超时；两级的时钟各自独立重置，同时受任务总超时约束 |
| `enable_proxy` | `false` | bool | 两级都走插件顶层「出站代理地址」；百度是境内公网，一般不需要 |
| `max_image_mb` | `10` | 1–10 | **两级共用**的容量上限。增强按 `min(上限, 10)` MB 生效；放大按 `min(上限, 4)` MB 生效（百度放大硬限 4M） |

两级的**硬上限写死在代码里，不占配置键**（面板上没有像素旋钮，也不接受小数 MB）：

| 级 | base64 上限 | 像素/边比预检 | 本地守卫常量 |
| --- | --- | --- | --- |
| 清晰度增强 | ≤ 10M（原图 ≤ 10 MiB × 3/4 = 7,864,320 B） | 最长边 ≤ 5000 px、长宽比 ≤ 4:1、最短边 ≥ 10 px | `core/enhance.MIN_EDGE_PX = 10` |
| 无损放大 | ≤ 4M（原图 ≤ 4 MiB × 3/4 = 3,145,728 B） | 长宽**乘积** ≤ 2000×2000 = 4,000,000 px（`4000×1000` 合法、`2001×2000` 超限） | `core/upscale.UPSCALE_MIN_EDGE_PX = 16`（本地省钱守卫，官方无最短边要求） |

- **端点**：增强 `…/rest/2.0/image-process/v1/image_definition_enhance`；放大 `…/rest/2.0/image-process/v1/image_quality_enhance`。都是 `access_token` 走查询参数、表单体 `image=<base64>`、不带图片头。鉴权 `oauth/2.0/token`，两级**各自**缓存 token（互不共享），失效重取 + 恰好重试一次。
- **两级顺序不可交换**：先增强后放大，放大拿的是**增强产物**（增强没开/没成功时是原图）。每一级各判自己的限值，判据是「该级实际要上传的字节」。
- **失败降级**：任一级失败、超时、超限、额度用尽、应用未勾选该能力（`error_code=6`）等情况**一律保留上一级结果**，任务仍判成功、额度结算不变，日志每类只留一条 WARNING（增强前缀 `增强 失败：`，放大前缀 `放大 失败：`）。
- **熔断互不牵连**：某级连续遇到 token/permission/quota/transient 或单图超时，只熔断**本任务的那一级**，另一级继续。
- **统计只写运行期**：`task.runtime["enhance"]` / `task.runtime["upscale"]`（含 `attempted/succeeded/skipped/failures/circuit_open/log_id`），**不落** `task.json`，也不进 `task.errors`。
- **产物**：每一级各自在 `task_cache/<任务 ID>/outputs/` 下另存新文件（uuid hex + 按魔数定的后缀），原图与上一级产物都保留；`task.json` 的 `outputs` 只登记**最终交付**的那一个。
- **零副作用**：两个开关都 `false` 时，出图链路与 v1.1.0 逐字节等价——零网络、零新文件、零新增日志。
- **日志口径**：每任务各一行 `增强 成功=N 跳过=M 失败=K` 与 `放大 成功=N 跳过=M 失败=K`（后者只在本次任务真的碰过放大时才打）。
- **本地跳过 reason（不是失败、不花钱）**：增强 `empty / format / too_large / edge_too_short / edge_too_long / aspect_too_wide / budget / read_failed / output_oversize`；放大 `format / too_large / pixels_too_large / edge_too_short / budget / read_failed / output_oversize`。

> **上线前必须做**：登录百度智能云控制台 →「图像增强与特效」→ 找到 `baidu_config.api_key` 所属的应用 → **分别**勾选「图像清晰度增强」与「图像无损放大」（两项互不排斥）→ 保存 → 等 `access_token` 缓存过期（最长 30 天）或重载插件一次。**没勾选时每次调用都返回 `error_code=6`**，插件会保留上一级产物——那是控制台没勾，**不是插件缺陷**。从 1.4.2 升级：旧的 `enhance_config` / `upscale_config` 两个组由迁移工具合并成 `baidu_config`，两把 key 只在**同一对**时搬运，否则写前阻断。

## 参考图关系声明注入开关（`task_config.inject_reference_note`，默认开启）

消息附图/引用图等**显式参考图**存在时，插件会在最终 prompt 末尾追加一段低优先级的英文关系声明（要求图片模型把参考图当作**源素材**、保持主体与构图一致），人设固定图并存时还会补一段「前 N 张是用户参考、其余是人设身份」的位置说明。

这个行为现在可以在「后台任务」组里关掉：`task_config.inject_reference_note`（**bool，默认 `true` = 与 v1.1.0 逐字节相同，无需迁移**）。关闭后**两段一起消失**，最终 prompt 与优化后的画面描述**逐字节相等**——不留空行、不删既有文本（若模型自己把类似措辞写进了画面描述，那属于模型产物，本插件不负责删除，见 `core/prompting.py` 的说明）。参考图计数（`task.runtime["current_*_reference_count"]`）开关真假都照记。

配置每次现算，改完不必重启插件。

## 参考图文字降级（`reference_fallback_config`，默认关闭，6 键）

当**某个节点**在带参考图的那次请求上失败，且失败**可以归因到我们发的图片本身**时，插件可以在**该节点内**改发一次纯文字请求（用用户原文重绘）。它**不**放宽、也**不**绕过上游内容策略：原图不会再发，文字里也不重建被拒内容。

| 键 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `enable` | `false` | bool | 总开关。关闭时零额外调用、零新增文件、零新增日志、零费用。 |
| `max_retries_per_node` | `1` | `0..3` | 该节点纯文字生成调用的**总次数**（不是额外次数，`1` = 只重试一次）；`0` = 关闭。次数在发起前占用，失败也计一次。 |
| `caption_max_chars` | `200` | `80..400` | 识图说明的长度上限（与外观摘要的 400 字上限相互独立）。 |
| `caption_prompt` | 留空 = 内置默认 | 文本 | **只**影响「A 识图」这一步的 system prompt。改它不会改变副脑/优化器提示；反过来改副脑提示也不会改变 A。留空或全空白时用插件内置的静态识图提示；内置提示里的安全规约**不可被自定义覆盖**。 |
| `timeout_seconds` | `0` | `0..3600` | 整段降级共享的时长；`0` = 继承该节点的 `providers[].timeout`。始终受任务剩余时钟夹断。 |
| `notify_user` | `true` | bool | 成品**来自纯文字重试**时，在结果消息末尾追加一句说明（只追加一次、只在干净成功时追加）。 |

### 什么时候会降级（1.4.3 口径）

- **可以归因到附件 → 降级**：`image_unsupported`（上游明确说这个模型/接口不收图）、`image_invalid`（上游明确说图片本身无效），**且**判定带证据。
- **明确内容拒绝 → 绝不降级**：`safety`（含 HTTP 200 响应体里的 `block_reason=SAFETY` / `code=content_policy`）。
- **其余一律不降级**：`text_rejected`、`unknown`、超时、429、401/403、5xx、网络错误、参数错误——按普通失败继续 fallback，**不产生任何识图或文字调用**。
- **纯文字腿不带图**：`references` 为空，**不注入参考图关系声明**，也不带上一轮的图片指令；正常成功腿仍按 `task_config.inject_reference_note` 决定是否追加声明。

### 任务级成本边界（写死）

- **每任务最多一次真实识图调用**：名额在**真正发起**时占用，失败/超时**不退还**。
- **同一批图可复用说明**：本任务里已经识过同一组图（字节摘要相同）时，换节点重试**零新增视觉调用**，直接复用那段说明——这是「可复用」与「额度」分开记账的那一半。
- **换了图集也不再识图**：实发图集变了就没有可复用的说明，也不会为它再调一次视觉；这一组既没有 A 也没有 B，**本节点零文字生成**（不套用上一组的说明，也不裸画）。
- **没有可用证据就不发文字腿**：识图失败或返回空 ⇒ 这一组既没有 A 也没有 B，**本节点零文字生成**（不会「反正试过了」就裸画一次无依据的图；下一个节点仍可正常带图重试）。**没有可用输入**（缺显式图 / 缺字节 / 没配视觉 Provider 且无 B）时同样一次都不发，也不占名额。
- **A 腿只描述真正发出去的显式用户图**：只发了 Persona 图时不属于 A；Persona 图**绝不**送进视觉。
- **时钟只有一套**：视觉调用与随后的所有文字尝试共享同一个「节点内降级截止」= min(任务剩余、节点可用时长、非零的 `timeout_seconds`)，**每次尝试不重置**；任务级预算真的走满时，连下一个节点的请求都不会再发。
- **B 腿（纯文字）的唯一来源是身份文本**：本轮**真的发了** Persona 图、且宿主给了已校验的静态身份文本时成立；没有 A、也没有 B ⇒ 不降级（零文字腿），绝不退回「裸画」。
- **Persona 静态身份**：本轮**真的发了** Persona 图、且宿主给了已校验的身份文本时，B 腿可以用这段**静态文字**替代视觉描述；没发 Persona 图就不会拿它当降级来源。

### 从 1.4.2 升级

`reference_fallback_config` 的 6 个键由迁移工具从旧配置搬运：`max_extra_attempts`（`0..1`）→ `max_retries_per_node`（`0..3`，旧 `2/3/-1` 写前阻断），旧的 `vision_timeout_seconds` 只有等于默认值时才退役（改过的值会在预检里阻断，交给人决定），`experimental_reference_config` 整组退役。

**运行时不再做任何旧键迁移**：1.4.3 的 `initialize()` 只保留现行节点模板标识兼容（`__template_key`），不会读旧键、也不会为了让旧键「看起来生效」而写配置。迁移只发生在 `tools/migrate_v143.py`（默认预检、显式 `--apply` 才写，备份 0600、失败保原件）。回滚要**成对**：只回滚代码或只回滚配置都会让两侧口径不一致。

## 命令

| 命令 | 作用 |
| --- | --- |
| `/imago_fusion help` | 查看按用途和当前权限分组的帮助卡片 |
| `/imago_fusion draw <提示词>`、`/f画 <提示词>` | 普通绘图 |
| `/imago_fusion photo [角色名] <画面要求>`、`/f拍照 <画面要求>` | 命令组可指定完整角色名；省略名称或用快捷命令则为当前 Persona 出镜 |
| `/imago_fusion status` | 查看自己的任务 |
| `/imago_fusion quota help/show/sign` | 查看、查询或签到 |
| `/imago_fusion quota add/del/set <用户 ID> <整数>` | 管理员调额 |
| `/imago_fusion ref-upload [角色名]` | 管理员在同一条消息附图，为指定或当前 Persona 上传 |
| `/imago_fusion summary-show/rebuild/set` | 查看、重建或设置外观摘要 |
| `/imago_fusion provider-primary <节点 ID>` | 指定主节点（也可在 WebUI 设置） |

LLM 工具：`generate_fusion_image`（普通绘图）、`generate_fusion_persona_image`（出镜；`companions` 接受以逗号分隔的完整角色名）、`list_local_persona`（查询角色、参考图与摘要状态及客串上限）。指定出镜角色不会切换会话人格或改变配文人格。

管理台可创建本地角色、上传参考图及查看最近 30 条任务。宿主人格仍由 AstrBot 管理；删除本地角色只影响该角色自己的图池和摘要。每人只从自己的图池取图；空池不借图，显式附件优先占用名额。自动与手动外观摘要最多 1200 字，超过请精简；损坏 JSON 会先备份并报错，不会重置为空。

## 安全边界

- **参考图与结果图的下载**统一经 `core/network.py`：手动逐跳重定向（≤5 跳）、逐跳私网校验、体积上限、魔数校验。`storage_config.block_private_networks` 同时约束 WebUI 节点模型列表探测，但不改变已配置生图节点的连接规则。
- 日志与用户可见文案统一经 `core/security.py` 脱敏：`api_key=`、裸 `key=`、`?key=` / `?apiKey=` 查询参数、`data:image/...` 载荷、完整 URL、长数字标识都会被掩码或替换。
- 原生适配器不下载 provider 返回的引用，因此不存在「把宿主任意文件提交给上游」的路径。
- **`baidu_config.api_key` / `secret_key` 是明文存在插件配置里的**（与 `providers[].api_keys` 同等待遇，AstrBot 的 schema 没有 password 类型）：禁止贴群、贴日志或截图；插件侧日志与任务记录永不打印这两个值、`access_token`、base64 载荷与代理地址，`access_token` 的缓存键是 `sha256(api_key + NUL + secret_key)` 的前 16 位（不拿密钥当字典键）。
- Agent 结果图的 `fileUri` 只在**与节点 `base_url` 同域**时才补 `key` 查询参数（上游 v1.3.0 的安全修复）：中转把结果图放到第三方对象存储时，补 key 等于把密钥交给对方日志。

## 已知边界（非目标）

- 不移植大香蕉的直连 HTTP 栈、`@provider_type` 注册表、smart_retry、随机 key 打乱、图床/视频/白名单/冷却等绘图管线。
- 不引入 Gemini 原生协议的 `system_prompt` / `responseModalities` 之外的参数面：原生路由走 OpenAI 兼容协议，这些字段不会被 AstrBot Provider 带出；需要时用提示词表达。**例外**：`gemini_official` HTTP 节点会把节点 `default_size`（或请求 `size`）约分成 `generationConfig.imageConfig.aspectRatio`，让尺寸配置真正生效（识别不出比例时不写该键，请求体与旧版一致）；`imageSize` 走**调用级参数**（`extra_params`），不再是节点级字段。**节点级 `custom_params` 已在 1.4.3 整体退役**：Schema 删除该键，插件页没有原始文本/结构化控件，后端保存与适配器合并通路都已移除；旧页面若仍提交非空值，保存会明确返回 400 `node_params_retired`，旧数据里的残留不会被读入运行期。
- `enable_proxy` 只覆盖 HTTP 直连节点；为原生路由加代理需要在 AstrBot Provider 侧配置。

## 测试

纯逻辑测试不需要 AstrBot 运行环境（原生适配器用假 `LLMResponse`/`MessageChain` 打桩）：

```bash
cd data/plugins/imago_fusion/test
PYTHONPATH=/root/AstrBot/data/plugins /root/AstrBot/.venv/bin/python test_native_adapter.py
PYTHONPATH=/root/AstrBot/data/plugins /root/AstrBot/.venv/bin/python test_scheduler.py
```
