# AstrBot 插件页浏览器回归

在插件仓库根目录运行。需要 Node.js 22、Playwright Core 与匹配的 Chromium，以及可导入插件依赖、Quart 和 Hypercorn 的开发 Python 环境。SDK 必须显式指向 **开发机上独立的 AstrBot v4.30.3 源码 checkout** 中的 `astrbot/dashboard/plugin_page_bridge.js`；不需要启动 AstrBot，也不要指向运行中的宿主环境。

```bash
ASTRBOT_PAGE_SDK=/path/to/dev-astrbot-4.30.3/astrbot/dashboard/plugin_page_bridge.js \
IMAGO_BROWSER_PYTHON=/path/to/dev-venv/bin/python \
IMAGO_BROWSER_PLAYWRIGHT=/path/to/node_modules/playwright-core \
IMAGO_BROWSER_CHROMIUM=/path/to/chrome \
node test/browser/run.cjs
```

Python 默认 `python3`；Playwright Core 默认从 `/opt/pw-mcp/node_modules/playwright-core`（如存在）或 Node 的模块搜索路径解析；Chromium 默认尝试复用 `~/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome`，缓存不存在时由 Playwright 查找随其安装的浏览器。命令末尾可追加一个或多个场景名（例如 `providers-get personas-and-media`）。

## 测试边界

- Chromium 加载仓库中的实际插件页和未修改的真实 SDK。最小父页面复现 AstrBot v4.30.3 `PluginViewFrame.vue` 的 iframe 沙箱与 `api:get` / `api:post` 消息协议，通过浏览器 `postMessage` 收发；父页面检查消息来源，且成功响应实际执行 `response.data?.data ?? response.data`。断言 iframe 确实为不透明来源。没有运行完整 Vue Dashboard，侧栏验收限于插件页内侧栏；没有使用 v4.29.0 模拟插件页支持。
- 默认请求通过随机的 `127.0.0.1` HTTP 端口进入实际 Quart `PageAPI` 处理函数。Persona、额度和凭据绑定使用实际存储；配置容器、Provider 元信息、宿主人设列表及重建模型结果是确定性的合成 fixture。测试使用并自动释放临时目录，不读取真实凭据或访问宿主服务。`providers/primary` 不是此 WebUI 调用的路径；选主通过 `providers/save` 提交。
- 只有四个响应形状场景会在浏览器传输层替换单一端点的响应：HTTP 200 的 `success: false` 或缺少 `success`，其余仍走真实服务。这与 `providers-error` 从真实 `PageAPI` 产生的 HTTP 500 不同。
- 浏览器上下文拦截非本回归 loopback 源的网络请求。无截图、trace、HAR、请求或响应正文、URL token、密钥、聊天内容和图片日志；仅输出场景名及固定失败标签。

## 场景

| 场景 | 关键断言 |
| --- | --- |
| `providers-get` | 节点、真实协议目录、AstrBot Provider 选项通过宿主解包后显示。 |
| `providers-empty` / `providers-error` | 真实空列表允许新增；真实 HTTP 500 显示读取错误，不伪装成空列表。 |
| `providers-get-business-rejected` / `providers-get-missing-success` | HTTP 200 不代表业务成功；两种响应均不渲染为空列表。 |
| `providers-save-business-rejected` / `providers-save-missing-success` | HTTP 200 业务拒绝和格式错误均保留本地草稿。 |
| `providers-writes` | 真实保存与独立改名成功和服务器拒绝；更新快照、警告、凭据绑定/迁移回执，重新加载仍可读，删除改名后的节点会清除其绑定。 |
| `confirmations` | 清空凭据、删除节点和额度记录在文档内确认；取消无请求，分阶段提交并回读。 |
| `personas-and-media` | 宿主人设、本地角色新建和确认删除、手工摘要与重建、参考图真实上传/删除、任务列表；参考图和任务图均验证缩略/原图解码尺寸。 |
| `desktop-controls` / `android-touch-controls` | 桌面和 Android 窄屏触摸模拟下侧栏可用、页面无横溢出，协议、Provider 和识图下拉变更后同一 DOM 节点保持焦点。 |
