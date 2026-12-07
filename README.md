# DesignFirst Pro V2.0

**工程空间方案设计与 CAD 自动出图 AI Skill（内置总师策划 SOP ＋ Python/AutoCAD 自动化制图引擎）**

> 专为解决**“客户前期只有一两句模糊需求、普通 AI 只会套万金油水话、前期文字方案与后期 CAD 图纸两张皮”**而打造。  
> 支持 Claude Code / Codex / Cursor / Antigravity / Cline / WorkBuddy 等主流智能体工具。

---

## 一、实测成图与交付效果一览（已脱敏展示）

仅凭**客户原始建筑底图 ＋ 几句口头诉求**，全流程闭环产出老板一页摘要式《前期设计说明书》、带后果测算的《甲方待确认清单》、可编辑 `.dxf` / 原生 `.dwg`、内嵌字库彩色矢量 `.pdf` 与 `.docx` 客户签认包：

### 案例 A：整层 41 房生物医药双实验室平面规划（1:1 叠画原建筑底图）
![生物医药双实验室平面图](docs/images/showcase_lab_5f.png)

### 案例 B：三层标准厂房改造（从 3 句口头想法到三层总图册）
| 首层展厅与双温区冷链仓 | 二层模块化受控工坊与锁鲜链 |
|---|---|
| ![首层平面布置图](docs/images/showcase_3f_1f.png) | ![二层平面布置图](docs/images/showcase_3f_2f.png) |

> 完整脱敏样张（含一页摘要说明书、待确认清单、多页矢量 PDF 图册与 Word 确认包）可直接查看仓库 [`showcase/`](showcase/) 目录。

---

## 二、一键让你的 AI Agent 自动部署（最省事）

拿到本仓库地址后，甚至不需要手动敲命令——直接打开你的 AI 工具（Claude Code / Codex / Cursor / Antigravity 等），复制下面这段话发给它即可全自动装好：

```text
请帮我把 GitHub 仓库 https://github.com/AshuaiStudio/DesignFirst-Pro.git 克隆下来，完成以下安装与自检：
1. 将仓库内的 skills/designfirst-pro 复制安装到我的全局技能目录（~/.agents/skills/designfirst-pro）；
2. 在我的 Python 3.10+ 环境中安装 skills/designfirst-pro/cad/requirements.txt 依赖；
3. 运行 python skills/designfirst-pro/cad/scripts/selftest.py 完成双模式自检并把结果汇报给我。
```

### 手动安装（仅需 2 步）

```bash
# 1. 克隆仓库并将技能放入全局技能目录
git clone https://github.com/AshuaiStudio/DesignFirst-Pro.git
cp -r DesignFirst-Pro/skills/designfirst-pro ~/.agents/skills/designfirst-pro

# 2. 安装 CAD 出图 Python 依赖并运行一键自检（仅做前期文档策划可跳过此步）
pip install -r ~/.agents/skills/designfirst-pro/cad/requirements.txt
python ~/.agents/skills/designfirst-pro/cad/scripts/selftest.py
```
> **AutoCAD 说明**：本机装有 Windows 版 AutoCAD 时自动探测直出原生 `.dwg`；**未安装 AutoCAD 也能 100% 正常运行**，自动平滑降级输出任意 CAD 软件可编辑的 `.dxf` ＋ 彩色矢量 `.pdf` ＋ Word 确认包。

---

## 三、日常怎么用？（一句话触发口令）

新建任意空白项目文件夹（或直接复制本仓库的 [`project-template/`](project-template/)），把客户的底图（`.dwg` / `.dxf`）和零散资料丢进 `输入/` 文件夹，直接对 AI 发送触发口令：

```text
用 DesignFirst Pro 帮我做这个项目：
原始底图和资料放在 ./输入/ 目录下，客户目前想法是【在这里写上客户的一两句原话】。
```

### 全流程自动化工作流

```mermaid
flowchart LR
    A["客户模糊原话 + 原底图"] --> B["P1 需求解码 & 底图速扫"]
    B --> C{"CP-1 战略选择题<br/>(3-5题·带面积/造价后果)"}
    C --> D["P2 联网查现行国标 & 算经济账"]
    D --> E["P3 五口径面积平衡 & 场景推演"]
    E --> F["P4 换名测试 + 20年老厂长独立盲评"]
    F --> G{"CP-2 定稿拍板闸门<br/>(5-7题·选停下或直接出图)"}
    G -->|选择出图| H["C0-C2 底图清洗 + 精简建模 + 一键出图"]
    H --> I["C3-C4 AI看PNG自查修整 + 导出总图册/Word包"]
```

---

## 四、核心设计亮点（为什么不写水话、不乱烧 Token？）

1. **先懂生意再排房间**：强制先拆解商业盈利逻辑、识别同名工艺背后的技术路线分叉、锚定投资档位（支持按楼层差异化定档，严防一刀切过度设计）。
2. **关键节点弹选择题，其余全程静默**：只在 `CP-1`（战略方向）与 `CP-2`（画图前拍板）向甲方弹出带推荐默认项与造价后果的单选题，2 分钟勾选锁定，杜绝中途反复追问。
3. **20 年老厂长独立盲评 ＋ 换名测试**：随机抽查段落替换行业名测试是否写了“万金油废话”；拉起全新独立上下文子代理扮演资深厂长挑刺，关键参数强制双信源交叉核实。
4. **老板一页摘要 ＋ 独立画图交接**：说明书控制在 20KB 内（一页高管摘要 ＋ 7 张硬核表格），通过结构化 `03_画图交接.md` 与决策台账无缝驱动后段 CAD 引擎。
5. **施工员式三类自查，拒绝“为了过审改数字”**：内置 `run_pipeline.py` 一键完成测算、校验、画图、回读、预览图与确认包导出；检查项分为 `① 自修` / `② 退回改设计（严禁改小目标面积凑数）` / `③ 仅记录不挡出图`，每层最多迭代 3 轮，确保每次都有可靠图纸交付。

---

## 五、仓库目录结构

```text
DesignFirst-Pro/
├── README.md                        # 项目说明、一键部署与使用指南
├── LICENSE                          # 版权与非商业使用许可协议
├── skills/
│   └── designfirst-pro/             # 【核心 AI Skill 本体】
│       ├── SKILL.md                 # 技能总入口与唤醒规则
│       ├── references/              # 总师 SOP 细则（P1-P5、交互闸门、行业透镜、C0-C4 出图规范）
│       ├── knowledge_base/          # 通用现行国标行业档案（生物实验室、电子洁净室、冷链仓储）
│       ├── examples/                # 8 组“外行水话 vs 内行写法”对照标尺
│       └── cad/                     # Python + AutoCAD 自动化绘图引擎与双模式自测套件
├── project-template/                # 开箱即用的空白项目启动目录模板
└── showcase/                        # 两套真实复杂底图实测交付样张（已脱敏）
```

---

## 六、版权说明与定制联系

- **作者**：阿帅（Ashuai）
- **使用许可**：本项目遵循 [非商业学习交流许可协议（LICENSE）](LICENSE)。欢迎个人免费下载学习、研究与技术交流；**严禁任何未经作者书面授权的打包倒卖（含闲鱼/淘宝/知识付费平台等二次售卖）、付费代装或商业分发行为**。
- 如需针对企业特定细分行业定制专属规则库、审图标准与制图深化适配，欢迎联系作者交流合作。
