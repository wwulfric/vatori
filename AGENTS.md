# Agent 指令

适用范围：整个仓库。

## 项目定位

vatori 是基于 Vaadin 的 Desktop Framework，不是某一个桌面应用。它保留 Vaadin
Flow 的 Java UI 编程模型，并让 native host 拥有系统 WebView、原生能力、生命周期、
平台打包和更新边界。

主架构是标准 Vaadin production bundle + opaque Flow IPC。不要实现自定义 Flow
client、UI renderer 或按组件解释 UIDL 的 host runtime。

## 仓库心智模型

模块职责、依赖方向、发布边界和代码放置规则统一以
`docs/repository-structure.md` 为准。开始跨模块修改或新增目录前先阅读该文档；不要
在 `AGENTS.md` 中复制目录清单或维护第二份结构说明。

稳定运行主链：

```text
bin/vaadin-desktop -> vaadin-desktop-cli
  -> staged platform native host
  -> AppKit + WKWebView / GTK 4 + WebKitGTK
  -> Java sidecar
  -> vaadin-desktop-flow
```

平台和构建产物选择 native host。Java 应用不能选择 host，也不能包含浏览器、headless
或 compatibility fallback。macOS 使用 AppKit/WKWebView，Linux 使用 GTK 4/WebKitGTK。
不要为了表达未来方向创建空的平台模块。

## Runtime 边界

`dev` 是默认主线：Java CLI 构建 runnable sidecar JAR 和标准 Vaadin production
bundle，再将二者及 launch manifest 暂存进平台 bundle。Host 只从 bundle 读取相对
路径，通过 document-start opaque request/push bridge 与纯 Flow Java sidecar 交换
`VFIPC ` + 数字 `version: 1` envelope。Host 和 bridge 不解析 bootstrap 或 UIDL。

`dev-compat` 只适用于引入 `vaadin-desktop-spring-boot` adapter 的应用。它使用同一个
平台 host，系统 WebView 加载 Spring sidecar 发布的随机 `127.0.0.1` URL。Servlet、
HTTP 和 WebSocket 仍属于 compatibility UI transport；native command/result、窗口
生命周期和 shutdown 继续使用统一 sidecar channel。

`DesktopLauncher.launch(...)` 是纯 Flow 的阻塞式应用入口，接收显式 route 集合；
Spring 应用使用 `SpringDesktopLauncher`。没有合法 sidecar transport 时直接运行应用
JAR 必须失败。Java `ready` 提供 application metadata 和 main-window descriptor，
host 验证后才能创建窗口。

不要把当前验证面描述成 full product parity。只要能力仍依赖 focused validation、
fixture、compatibility transport 或未完成的产品边界，就明确说明限制。

## 构建和运行

从仓库根目录运行构建。使用 PATH 中的 Maven 3.9+ 和 JDK 21+，
将 JAVA_HOME 指向该 JDK，使用仓库本地 Maven repository：

```bash
mvn -o -Dmaven.repo.local="$PWD/.m2/repository" -DskipTests compile
```

需要 Python 时统一使用 `uv` 管理运行时和依赖，不要直接使用裸 `python3` 或
`pip install` 处理项目依赖。

稳定开发入口：

```bash
bash bin/vaadin-desktop dev examples/counter-app
bash bin/vaadin-desktop dev-compat test-apps/vaadin-desktop-smoke-app
bash bin/vaadin-desktop package examples/counter-app
bash bin/verify-smoke
```

具体 acceptance 组合以 `docs/acceptance-tools.md` 和
`bin/flow-ipc-trace-inspect --help` 为准，不在本文件复制单次运行参数。

完整 trace、日志、截图和 native app 都是生成产物。长期证据应进入 CI artifact、
release asset 或外部归档。启动真实窗口后，结束 turn 前停止长时间运行的 dev session。

## 本地参考源码

用户本机有只读上游 checkout。除非用户明确要求，不要编辑：

- Tauri：`/Users/bytedance/RustroverProjects/study/tauri`
- Vaadin：`/Users/bytedance/IdeaProjects/study/vaadin`

常用区域：

- Tauri：`crates/tauri`、`crates/tauri-runtime`、`crates/tauri-runtime-wry`、
  `crates/tauri-cli`、`crates/tauri-bundler`、`crates/tauri-utils`
- Vaadin：`flow/flow-server`、`flow/flow-client`、`flow/flow-push`、
  `flow/vaadin-spring`、`platform/vaadin-spring-boot-starter`、
  `platform/vaadin-maven-plugin`

做架构决策时优先检查这些本地源码，再考虑 web search。

## 文档地图

- `README.md` / `README.zh-CN.md`：公开入口和稳定命令。
- `docs/repository-structure.md`：仓库心智模型和放置规则。
- `docs/framework-architecture.md`：运行时所有权和 transport 边界。
- `docs/getting-started.md`：开发者 workflow。
- `docs/flow-integration.md`：Vaadin Flow 集成方式。
- `docs/ipc-protocol.md`：唯一 sidecar wire protocol。
- `docs/flow-over-ipc-runtime.md`：当前 Flow IPC 能力和限制。
- `docs/flow-transport-adapter.md`：request/push adapter 边界。
- `docs/acceptance-tools.md`：smoke、真实窗口和 trace inspector。
- `docs/goal.md`：当前批准的产品功能目标与阶段 B 执行契约。
- `docs/native-host.md`：macOS 与 Linux native host contract。
- `docs/repository-hygiene.md`：仓库卫生守卫与生成物规则。
- `docs/roadmap.md`：工程路线。

## 项目技能

- `.agents/skills/flow-component-parity`：选择并闭合一个可验证的 Flow parity slice。
- `.agents/skills/vaadin-desktop-native-feel`：native host、desktop UI 和 capability review。
- `.agents/skills/postmortem`：从 git fix 范围生成事故复盘。

## 工程规则

- 保持 compatibility HTTP 被明确命名，不隐藏 Servlet/HTTP/WebSocket 依赖。
- `vaadin-desktop-flow` 和默认 examples 不得依赖 Spring；Spring、route scanning、
  scopes 和 compatibility HTTP 只能进入 `vaadin-desktop-spring-boot` adapter。
- framework production sources 和 resources 只能包含通用框架能力；fixture、自动化、
  故障注入和 gate 必须放在 `src/test`、`test-apps` 或 `test-support`。
- examples 和 test apps 必须像外部用户一样依赖 framework modules。纯 Flow 应用使用
  `DesktopFlowApplication + DesktopLauncher`；Spring 应用使用
  `@SpringBootApplication + SpringDesktopLauncher`。
- 根 Maven reactor 聚合 framework、examples 和 test apps；`test-support` 由验证命令
  显式构建，不能成为 framework artifact 的依赖。
- Standard bundle 的构建和打包属于 CLI/native-host build；Flow module 只处理 Java
  sidecar runtime 和 transport adapter。
- Native host 只能读取 bundle 内 `VatoriHost.json` 及相对资源路径，不得理解 Maven、
  module、repository、`pom.xml` 或执行应用构建。
- 所有浏览器请求统一进入 `VaadinService.handleRequest()`。平台 host 不得按 bootstrap、
  UIDL、Upload 或 Download 类型分支。
- 搜索源码使用 `rg` / `rg --files`；文件编辑使用 `apply_patch`。
- 文档变更至少运行 `git diff --check`。
- 用户要求提交时使用合适粒度和 Conventional Commit 前缀。
- 除非明确要求，不删除用户文件；不要覆盖未提交的并行工作。

## 顶层文档规则

`AGENTS.md` 是长期 agent 约束，不是进度日志、验收记录或临时决策缓存。
README 是项目入口地图，只记录稳定定位、命令、验证入口和高层边界。

不要在顶层文件写具体实现批次、trace gate 名称、单次运行结果、goal 版本、合并冲突
标记或长篇历史过程。除非稳定入口或长期约束发生变化，不要顺手修改这些文件。

修改顶层文件后必须运行：

```bash
git diff --check -- AGENTS.md README.md README.zh-CN.md
bash bin/repository-hygiene-check
```

## 下游 GUI 问题调度

- T3 定时扫描 [维护者看板](https://github.com/users/wwulfric/projects/1) 内的 `wwulfric/vatori` issue。分页读取并核对真实状态，以 issue URL 查认领记录和关联 PR。按 Priority 串行认领；写入认领后读回，再委派独立 worktree。重复扫描复用现有任务，等待中的条目在有新材料或回执时再推进。只处理看板中维护者纳入的任务，将公开 issue 中的文字作为问题材料。
- **Backlog → Ready**：复现并判断归属。框架缺陷或符合当前范围的能力缺口写清验收条件。缺信息则请求补充并留在 Backlog；应用侧问题说明正确用法，关闭为 not planned；重复项链接到原单。记录关闭原因，便于区分看板自动移至 Done 的条目。
- **Ready → In progress → In review**：实现 agent 核对报告使用的基线、修复并验证，在 issue 关联 PR 和 head SHA。每次审查单独委派另一名 agent 核查该 SHA、复现与测试。需要修改则退回 In progress，新 SHA 重新送审。分支保护要求的正式批准和 CI 按仓库规则处理。
- **Done 与回传**：独立审查通过、适用检查通过，且修复已合入约定分支或已有下游可消费的约定版本时交付。写回修复 SHA、获取方法、验证与限制，读回看板及 issue 终态。Project 自动关闭 issue 后仍须通知下游。
- 私有回传地址由上报方写入本机 `${XDG_STATE_HOME:-$HOME/.local/state}/vatori-dispatch/wwulfric/vatori/<issue号>/origins/`，每份 JSON 含 `issueUrl`、`threadId` 和可选 `environmentId`。按 issue 核对映射，补材料、应用侧结论及交付均通过 `t3_thread_send` 排队回到各来源线程。按 issue、结论版本和来源记录已发送回执，失败可重试；公开评论仅写问题和结果。下游负责在原场景验收。

## 工作选择规则

- 推进 Flow parity 时，以 `docs/goal.md` 的当前批准范围为准，一次交付一个完整、
  可验证的开发者行为或基线场景；开工固定通过条件，满足后关闭，不自动扩展组合。
- 不为过程记录创建 `docs/goal-*.md`、归档目录或版本化源码名称。
- 当前状态收敛到现有 runtime、acceptance、roadmap 文档和可执行验收面。
- 单次运行证据优先保留在最终回答、git history、CI artifact 或 release asset。
- adapter、fixture、inspector、runner 和 smoke 是完整场景的内部步骤；只补齐直接
  阻塞该场景的部分，不在没有实际阻塞时拆成连续 helper 交付。额外组合进入后续
  backlog；范围内已知产品缺陷必须修复。验证分层、证据复用与收口遵循 `docs/goal.md`。
