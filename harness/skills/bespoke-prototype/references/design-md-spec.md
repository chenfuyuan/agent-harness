# `design/DESIGN.md` 与跨端设计变量编写规范

参考 Google Stitch / `VoltAgent/awesome-design-md` 与 W3C Design Tokens 范式，用精炼 Markdown + 跨端单一变量真源锁住当前项目的独特视觉灵魂。`DESIGN.md` 控制在 **80–120 行**，写给原型 AI 与后续 Web / 原生 App 开发 AI 共同遵守。

## 1. `design/DESIGN.md` 标准章节

```markdown
# Design System: <项目名称>

## 01. 视觉气质与审美旋钮（Vibe & Dials）
- **核心隐喻**：<例如：温润暗房画册工作台 / 克制温暖的纸感阅读室 / 极速键盘优先效率台>
- **空间结构**：<例如：中央主内容大画幅 + 底部缩略画廊 / 主从双栏画卷，无传统左侧大菜单>
- **三旋钮设定**：`VISUAL_DENSITY: 5/10` · `DESIGN_VARIANCE: 6/10` · `MOTION_INTENSITY: 4/10`
- **默认主题**：<Light-first / Warm-Dark / 双主题切换>

## 02. 色彩角色与表面层级（Color & Surfaces）
- 画布底色 `--bg-canvas` / 一级容器 `--bg-surface-1` / 二级内嵌块 `--bg-surface-2` / 悬浮层 `--bg-elevated`
- 分割线 `--border-subtle`（仅用于区域分界，内部子块靠底色差区分，禁止框套框）
- 主强调色 `--accent`（严格限制仅用于唯一主操作按钮与激活焦点）
- 场景语义色（结合本项目实际定制状态色，避免跨场景照搬高饱和监控告警色）

## 03. 字体与排版节奏（Typography）
- 正文字体栈 `--font-sans`、标题/阅读字体栈 `--font-display`、局部编号或等宽数值栈 `--font-mono`（注：非纯数字终端切勿满屏滥用等宽字体）
- 字阶层级（主标题 / 分区标题 / 正文 / 辅助说明）及数字对齐规则

## 04. 空间网格与圆角性格（Spacing & Geometry）
- 基准网格（`8px` 舒展创作格 / `4px` 紧凑工具格）、面板留白、圆角性格（如画册温润风 `10px–14px` vs 现代效率风 `6px–8px`）

## 05. 核心控件与反模式禁令（Component Rules & Don'ts）
- 主按钮、次按钮、核心对象卡片/画格选中态、异常提示的具体形态
- 本项目严禁出现的 3 条视觉败笔（含防跨领域串味红线）
```

## 2. 跨端单一变量真源 `design/tokens.json` 与端侧产物

为消除 Web 与原生 App（SwiftUI / Flutter 等）之间的“人肉抄色漂移”，跨端或原生 App 项目统一以 **`design/tokens.json`**（精简 W3C Design Tokens 格式）为唯一设计变量真源，再按目标平台生成或同步端侧文件（纯 Web 轻项目也可直接维护同语义的 `design/prototype/tokens.css`）。**注意：以下仅为命名结构示意，色相、明暗与圆角必须按当前项目真实领域重新调制，严禁直接照抄示例色值！**

```json
{
  "color": {
    "bg-canvas": { "$value": "#f6f5f1", "$type": "color" },
    "bg-surface-1": { "$value": "#ffffff", "$type": "color" },
    "bg-surface-2": { "$value": "#efede7", "$type": "color" },
    "bg-elevated": { "$value": "#ffffff", "$type": "color" },
    "border-subtle": { "$value": "rgba(28, 27, 24, 0.08)", "$type": "color" },
    "text-primary": { "$value": "#1c1b18", "$type": "color" },
    "text-secondary": { "$value": "#5f5c54", "$type": "color" },
    "text-muted": { "$value": "#8c887e", "$type": "color" },
    "accent": { "$value": "#d95d39", "$type": "color" },
    "accent-contrast": { "$value": "#ffffff", "$type": "color" },
    "status-ok": { "$value": "#1f8a5b", "$type": "color" },
    "status-warn": { "$value": "#c87d16", "$type": "color" },
    "status-danger": { "$value": "#c93b3b", "$type": "color" }
  },
  "radius": {
    "sm": { "$value": 6, "$type": "dimension" },
    "md": { "$value": 10, "$type": "dimension" }
  },
  "font": {
    "sans": { "$value": "Plus Jakarta Sans, -apple-system, BlinkMacSystemFont, PingFang SC, sans-serif", "$type": "fontFamily" },
    "mono": { "$value": "JetBrains Mono, SF Mono, Menlo, monospace", "$type": "fontFamily" }
  }
}
```

### 2.1 Web 端产物：`design/prototype/tokens.css`

只放 `:root`（及可选 `[data-theme="dark"]`）语义变量与极薄 Reset，确保 `Mode: build` 时直接被 React / Vue / Tailwind `@import` 零翻译复用：

```css
:root {
  --bg-canvas: #f6f5f1;
  --bg-surface-1: #ffffff;
  --bg-surface-2: #efede7;
  --bg-elevated: #ffffff;
  --border-subtle: rgba(28, 27, 24, 0.08);
  --text-primary: #1c1b18;
  --text-secondary: #5f5c54;
  --text-muted: #8c887e;
  --accent: #d95d39;
  --accent-contrast: #ffffff;
  --status-ok: #1f8a5b;
  --status-warn: #c87d16;
  --status-danger: #c93b3b;
  --radius-sm: 6px;
  --radius-md: 10px;
  --font-sans: "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
  --font-mono: "JetBrains Mono", "SF Mono", Menlo, monospace;
}
```

### 2.2 原生 iOS / macOS 端产物：`DesignTokens.swift`

由 `design/tokens.json` 映射生成（或以小脚本同步），视图层禁止散落硬编码 Hex 色值，统一引用语义常量：

```swift
import SwiftUI

enum DesignTokens {
    enum ColorToken {
        static let bgCanvas = Color(hex: 0xF6F5F1)
        static let bgSurface1 = Color(hex: 0xFFFFFF)
        static let accent = Color(hex: 0xD95D39)
        static let statusDanger = Color(hex: 0xC93B3B)
    }
    enum Radius {
        static let sm: CGFloat = 6
        static let md: CGFloat = 10
    }
}
```
