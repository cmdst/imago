# AstrBot 插件页浏览器回归

需要 Node.js 22+、Playwright Core 与匹配的 Chromium，以及可导入插件依赖、AstrBot、FastAPI 和 Hypercorn 的开发 Python 环境。请使用**独立的 AstrBot v4.30.3 或 v4.30.4 源码检出和开发虚拟环境**，不需要启动 AstrBot，也不要指向正在运行的宿主环境。

从插件仓库根目录执行：

```bash
ASTRBOT_DEV=/path/to/isolated/astrbot-4.30.3
ASTRBOT_PAGE_SDK="$ASTRBOT_DEV/astrbot/dashboard/plugin_page_bridge.js" \
IMAGO_BROWSER_PYTHON=/path/to/dev-venv/bin/python \
IMAGO_BROWSER_PLAYWRIGHT=/opt/pw-mcp/node_modules/playwright-core \
IMAGO_BROWSER_CHROMIUM="$HOME/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome" \
bash test/browser/run-isolated.sh
```

脚本需要 `git`、`rsync`、`ip`、`unshare` 以及创建网络命名空间的权限。它把当前工作目录中的 Git 已跟踪文件及未忽略的新文件复制到新建的 `mktemp` 物理目录（包括未提交修改）；Chromium 和 ASGI 测试宿主运行在仅有 `lo` 的网络命名空间，使用空白 HOME、TMPDIR 与环境变量白名单。测试结束只保留打印出的物理副本目录，以便核验。也可在已有同等隔离环境的物理副本内直接执行 `node test/browser/run.cjs`；此时仍需传入 SDK 和其他开发资源的位置。两条命令末尾均可追加场景名（如 `providers-probe-touch-360 providers-toggle-rollback`）。

`ASTRBOT_PLUGIN_VIEW_FRAME` 默认由 SDK 路径推导到同一 checkout 下的 `dashboard/src/components/plugins/PluginViewFrame.vue`；测试进程从 SDK 所在的独立宿主源码树导入 Python 模块。宿主源文件必须匹配受支持版本的桥接结构及沙箱属性，否则夹具拒绝启动。

## 测试边界

- Chromium 加载真实插件页面、未修改的 SDK 字节；最小父页面运行从 **外部** AstrBot 4.30.3 / 4.30.4 对应的宿主页面源码在内存提取的 `api:get` / `api:post` 原式代码（来源窗口、消息来源和请求派发、Axios 成功展开 `response.data?.data ?? response.data` 与错误回复）。仅将 Axios 的 HTTP 传输接到 loopback，模板采用真实沙箱 / referrerpolicy；实际断言 `event.origin === 'null'` 和父页不可访问子文档，**无 `allow-modals` 或 `allow-same-origin`**。没有运行 Vue Dashboard、Axios 鉴权链、AstrBot 实例或其他桥接动作，也不包含任何上游源码或摘录。
- 默认请求经临时 `127.0.0.1` 端口进入经 `Context.register_web_api` 注册的唯一 `PageAPI.dispatch`，由 FastAPI 与官方 `astrbot.api.web` 请求上下文分发。Persona、额度、凭据绑定使用实际存储；配置容器写入临时 JSON，可回读磁盘、比较只变更的字段路径及内存一致性。故障注入在首次配置写入磁盘后抛错，回滚由业务代码完成。配置值和凭据不经观测端点返回；不记录请求/响应正文、日志、HAR、trace 或用户数据。`v170`、`v171`、`v180` 场景只把合成夹具的界面截图写到隔离目录下的 `screenshots/`，不入库。`v180` 按 `<宽度>-v180-<步骤>-<light|dark>.png` 命名，例如 `360-v180-prompt-help-dark.png`、`1280-v180-timeline-light.png`。
- `providers/test` 执行真实验证、凭据复用判断、列表解析和状态处理；上游 DNS 和 HTTP 客户端替换为无网络的合成响应。`providers/toggle` 与 `settings/save` 执行真实配置写入。测试台在真实 PageAPI 下使用离线生图替身，不调用计费服务。旧的四个响应格式场景会拦截单个 HTTP 响应；Persona 竞态场景延迟真实的 HTTP 请求或响应。

## 场景

| 场景 | 关键断言 |
| --- | --- |
| `providers-get` | 节点、真实协议目录、AstrBot Provider 选项通过宿主原式解包后显示。 |
| `providers-empty` / `providers-error` | 真实空列表允许新增；真实 HTTP 500 显示错误，不伪装为空列表。 |
| `providers-get-business-rejected` / `providers-get-missing-success` | HTTP 200 不代表业务成功；两种响应均不渲染为空列表。 |
| `providers-save-business-rejected` / `providers-save-missing-success` | HTTP 200 业务拒绝和格式错误均保留本地草稿。 |
| `providers-writes` | 真实保存、改名与拒绝；凭据绑定迁移、删除清理和刷新回读。 |
| `confirmations` | 清空凭据、删除节点和额度记录在文档内确认；取消无写入。 |
| `personas-and-media` | 宿主人设、本地角色新建/删除、摘要保存和重建、参考图上传/删除、任务列表、多张交付图切换与原图解码。 |
| `desktop-controls` / `android-touch-controls` | 桌面和 Android 窄屏触摸模拟下侧栏可用、无横向溢出，协议、Provider、识图下拉和焦点正常。 |
| `providers-probe-desktop` / `providers-probe-touch-360` / `providers-probe-touch-393` | 1280 / 360 / 393 CSS 像素下探测、耗时、模型去重、搜索与点选；点选仅改草稿，底部保存后刷新可读。 |
| `providers-probe-auth-failure` | 上游合成 401：界面显示拒绝并清空候选，不重试、不落盘。 |
| `providers-probe-unsupported-and-cross-origin` | 不支持的协议不会解析/出站；改址无新 Key 时 UI 不发 POST，直接通过同一不透明 iframe 的 SDK 发请求也由真实 API 拒绝，两层均无出站。 |
| `providers-immediate-toggles-and-drafts` | 启用、流式、代理、参考图压缩及 debug 各只落盘一个目标字段，焦点和不相关草稿不动；新节点开关无后端写。 |
| `providers-toggle-rollback` | 配置写入后故意失败，真实 HTTP 500；界面、内存和磁盘恢复，草稿保留，刷新仍为旧值。 |
| `settings-save-and-switch` / `settings-switch-rollback` | 脱敏设置回读；部分保存与独立开关的即时落盘；写入失败后回滚且不丢未提交草稿。 |
| `playground-dry-run-and-history` | 预览返回分层与参考图统计且不写历史、不调用生图；点击真实试跑进入真实 PageAPI，使用合成生图替身并通过任务画廊回读结果。 |
| `studio-v155-desktop` / `studio-v155-touch-375` | 桌面及 375 CSS 像素下校验节点高级字段，验证合照拖拽、分层与统计、预设 CRUD、百度开关和任务详情（复制、缩略图放大、复填不自动生图）。 |
| `persona-race` | 延迟详情和上传响应，切换角色后不允许旧请求改写新角色的草稿或文件选择。 |
| `v160-desktop` / `v160-touch-375` | 1280 / 375 CSS 像素：核心必传开关、主节点超限、标签编辑与单张/批量打标、独立保存与回读、Dry-Run 和任务详情决策透视。实际 `DecisionService` 搭配离线 Provider，非付费模型联调。 |
| `v161-desktop` / `v161-touch-360` / `v161-touch-375` / `v161-touch-393` | 明暗主题、右侧菜单、图文场景保存/打标/载入/仅用图、外部图默认跳过与单项改设、联合决策、预览/试跑/画廊分桶、复填隔离、控件边界与交叠检查。 |
| `v162-desktop` / `v162-touch-360` / `v162-touch-393` | 旧配置默认开启摘要、仅保存该开关、刷新回读。关闭后核对测试台状态、两张外部图的副脑用途与转义、角色图编号，以及预览、试跑和任务详情中的提示词。 |
| `v162-rollback` | 摘要开关首次写盘后模拟失败，验证界面、内存、磁盘及刷新后的状态均恢复。 |
| `v170-desktop` / `v170-touch-360` / `v170-touch-393` | 明暗主题、成图审查默认值、模型与档位、网络重试与重绘的独立保存和时间线、即时开关及草稿分离、越界阻断、刷新回读。通过合成任务响应检查进度轮询、去重与停轮、详情展开、重绘时间线、终局警告及旧记录。 |
| `v170-rollback` | 总开关落盘失败后核对内存、磁盘回滚与未提交的模型、阈值等草稿。 |
| `v171-desktop` / `v171-touch-360` / `v171-touch-393` | 默认 3 名同行、拒绝 6、单字段保存 5 并刷新；六人各一张核心图，仅第二人换装。核对预览不生图、试跑和详情的出站提示词及逐人分配。 |
| `v180-desktop` / `v180-touch-360` / `v180-touch-393` | 明暗主题和控件边界；四处模型测试、提示词帮助和光标插入、恢复与独立保存、压缩三档和 KB/MB 换算；自动与手动参数在预览、试跑和时间线中的一致性；成图收录、编辑、启停、AI 打标、复用设置回读，以及带或不带原图回炉。 |

`v180` 使用真实 `Context.llm_generate` 调用离线 Provider 子类。视觉探测由插件生成随机四色格 PNG，替身用 Pillow 读取四格像素作答，不读取预期答案；成图打标另验 JPEG 缩略图。试跑经过真实调度和绘图适配器，离线 HTTP 替身检查发送的 `size` 和 `complexity`，整个场景只允许一次生图。
