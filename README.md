# AIGC Director Review Board · 独立导演审片与真实资产溯源工作台

[English](./README_EN.md) | **简体中文**

一个**零第三方依赖**的独立 AIGC 视频审片与资产溯源工作台。它以**只读方式**扫描本地创作目录，与原始资产目录物理隔离，支持视频流畅拖拽播放（HTTP 206 `Range`），并将每一条候选成片严格绑定到真实生图/生视频回执（`*_receipt.json`）中的参考图与提示词。

> **当前版本**：`v0.1.0`（开箱即用，内置无版权合成 `demo_project` 示例工程，10 秒即可启动体验）。

---

## 系统架构

```mermaid
flowchart LR
    D["创作项目目录（严格只读）<br/>assets/ + outputs/*_receipt.json"] --> S["scanner.py<br/>回执验真与媒体白名单索引"]
    S --> H["server.py (纯标准库 HTTP + 206 Range)<br/>127.0.0.1:8197"]
    H <--> UI["web/index.html<br/>分镜墙 / 资产库 / 全景画布 / A-B 对比"]
    H --> R["data/review_state.json<br/>导演审片意见原子持久化"]
    H --> E["/api/export?fmt=csv|json"]
```

## 核心设计保障

- **100% 真实资产绑定溯源**：每条成片只展示其真实 `*_receipt.json` 或配置的 ComfyUI `.api.json` 里的实际送模参考图与提示词；无本地回执的外部生成片诚实标注，绝不伪造绑定。
- **实时编辑零闪屏**：取消后台自动轮询；切换 `通过 / 返修 / 待定` 与输入批注仅局部更新 DOM 并原子落盘，打字不失焦、视频不断播。
- **三视图联动 + 同镜双片对比**：支持「分镜审片墙」、「资产反向追踪库（点击资产反跳引用镜头）」、「可缩放全景画布」及抽屉内 A/B 双片同屏对比。
- **零外部依赖**：仅依赖 Python 3.11+ 标准库（本机如有 `ffprobe` 会自动探测分辨率与时长，无则优雅跳过）。

## 移动成片与比较版本

把候选片移入同一镜头的通过目录后，点击「刷新扫描」。如果保存的 SHA-256 能唯一匹配该片，原有的选片和批注会跟随文件。扫描也会按回执核对参考文件，提示文件缺失或内容已变更。

同镜 A/B 对比会列出两个版本的工作流配置（profile）、随机种子、帧数、各参考槽位的文件和中文提示词差异。分镜墙显示本次扫描的实际镜头数。

## 快速开始

1. **克隆并运行单元测试**：
   ```bash
   git clone https://github.com/Helilyiaan3126/aigc-review-board.git
   cd aigc-review-board
   python -m unittest discover -s tests -v
   ```
2. **启动内置合成示例工程**：
   ```bash
   python server.py
   ```
   浏览器打开 **`http://127.0.0.1:8197`** 即可交互预览。
3. **接入你自己的 AIGC 项目**：
   将 `config.example.json` 复制为 `config.json`（已列入 `.gitignore`），修改 `project_root`、`comfy_input_root` 与 `shot_catalog`。项目新跑出成片后，点击顶栏 **「刷新扫描」** 即可同步。

## 开源协议

[MIT](./LICENSE) © 2026 HeLilyian3126
