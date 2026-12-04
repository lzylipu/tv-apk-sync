# macOS 27 液态玻璃设计系统

本项目把界面拆成四层，后续项目可按相同语义复用：

1. **Stage（舞台）**：全屏壁纸、极光柔光和主题底色，只负责环境光。
2. **Lens（透镜）**：官方 `@ybouane/liquidglass` WebGL 渲染，只用于侧栏外壳和导航选中指示器。
3. **Surface（内容表面）**：右侧面板、卡片、列表和工具栏；保持内容锐利，不注册为玻璃。
4. **Control（控件）**：按钮、输入框、选择器；不套玻璃，不重复折射。

## 核心约束

- 全站只创建一个 `LiquidGlass.init()` 实例。
- 玻璃元素必须是 root 的直接子元素。
- root 必须有真实捕获背景；背景层尺寸必须与 root 一致，不能扩展成全屏。
- 每次 `data-config` 变化后调用 `markChanged()`。
- 不使用 `backdrop-filter` 或 SVG displacement filter 冒充真实液态玻璃。
- 大型内容面板不注册为玻璃，避免全页 DOM 捕获和 GPU stall。

## 语义 Token

定义位于 `assets/theme-system.css`：

- 材质：`--mac-glass-panel`、`--mac-glass-raised`、`--mac-glass-control`、`--mac-glass-selected`
- 边缘：`--mac-glass-border`、`--mac-glass-edge`
- 阴影：`--mac-glass-shadow`、`--mac-glass-shadow-soft`
- 文本：`--mac-text`、`--mac-text-secondary`、`--mac-text-on-glass`
- 尺寸：`--mac-radius-sm|md|lg|xl`、`--mac-sidebar-width`
- 动效：`--mac-ease`

## 参考项目吸收原则

- `liquid-glass-react`：边缘折射、中心清晰、RGB 色散和双层边缘高光。
- `liquidGL`：tint 先于 specular；折射集中在边缘；透明背景需要 alpha 合成。
- `XinghuisamaBlogs`：背景/蒙层/柔光三层结构，以及 Surface 层级划分。
- `glisse`：材质层、rim 层、内容层、选择代理层、交互层五层模型。
- `@ybouane/liquidglass`：真实 WebGL 折射管线、圆角 SDF、Fresnel、specular 和阴影。

## 性能策略

- 高画质：官方 WebGL，适合桌面和主机 GPU。
- 流畅：销毁 renderer 和 canvas，保留静态材质与完整交互。
- URL `?perf=low|high` 优先，其次 localStorage，最后默认高画质。
- 导航切换只更新选中透镜，不重新捕获内容面板。

## 复用方式

1. 建立 `.stage` 全屏背景层；
2. 创建独立 `.lens-root`，背景尺寸与 root 严格一致；
3. 在 root 下放置少量小型 `data-config` 玻璃元素；
4. 内容区使用语义化 Surface/Control 类，不注册为玻璃；
5. 初始化后对动态透镜调用 `markChanged()`；
6. 提供低功耗降级路径并保留无障碍模式。
