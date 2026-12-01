# 集群控制面恢复模拟器（cluster_sim）

从零实现的集群控制面**灾难恢复仿真器**：控制面从旧备份（t=100）恢复后，
计算节点上仍运行着备份之后才创建的实例，云盘删除回执也可能晚到。
服务恢复后必须先核对节点与云盘，再对每个对象做出 **领养（ADOPT）/ 隔离（ISOLATE）/
清理（CLEAN_DELETE / CLOSE_RECORD / RETIRE_RECORD）** 决策。

本项目用**同一份确定性事件回放脚本**驱动两种恢复策略，并由**独立审计器**
事后核查硬性不变量：

1. **身份以 UUID 为唯一键**：名称只是可重复标签，`web`/`cache` 同名但 UUID 不同的
   实例绝不合并；同一 UUID 出现在两个节点时判定身份冲突并隔离不可信节点。
2. **全局预留公平**：先收集所有节点真实需求，再做最大最小公平分配；
   先恢复的节点不得锁死全局预留池（基线反模式会被审计器标记）。
3. **绝不误删仍在使用的盘**：策略侧共享 `DiskSafetyGate`（云盘列表 + 节点库存附着
   映射 + 回执证据），存储侧 `World.request_disk_delete` 还有第二层附着强制校验；
   审计器依据**每次删除调用时刻的附着区间台账**独立复核。

纯 Python 标准库实现，无第三方依赖；图表为内联 SVG（明暗双主题）。

---

## 一、快速开始

```bash
# 运行完整实验：三种策略（两个正式策略 + 一个故意错误的负面对照），
# 控制台中文报告 + output/ 下 JSON / Markdown / 自包含 HTML 时间线
python3 run_experiment.py

# 常用参数
python3 run_experiment.py --no-html            # 不生成 HTML
python3 run_experiment.py --skip-negative       # 跳过负面对照
python3 run_experiment.py --seed 20261202 --out output

# 运行 57 个 unittest（身份 / 预留 / 闸门与世界台账 / 回放确定性 / 端到端门禁 / 报告产物）
python3 -m unittest discover -s tests -v
```

生成产物（`output/`）：

| 文件 | 内容 |
|---|---|
| `recovery_timeline.html` | 自包含离线报告：指标卡片、分组柱状对比、双策略 SVG 甘特、审计门禁表、完整回放事件表；支持浅色/深色与主题切换、逐段悬停提示 |
| `recovery_report.md` | Markdown 报告：陷阱表、时间对比、不变量验证、门禁与复现命令 |
| `recovery_report.json` | 全量机器可读数据：每个 run 的 spans/decisions/delete_calls/预留台账/审计 findings |

---

## 二、回放脚本中的四个陷阱（同一份 Trace，所有策略共用）

虚拟时间单位为 tick（可理解为毫秒）。关键时间点：旧备份 `t=100` → CP 崩溃
`t=195` → 恢复开始 `t=200` → 备份恢复耗时 30（CP 就绪 t=230）→ 节点 agent
按 `node-a 238 / node-b 252 / node-c 266 / node-e 276 / node-d 292` 依次就绪；
晚到删除回执分别在 `t=300`（`vol-temp-x`）与 `t=330`（`vol-c1-data`）到达收件箱。

| # | 陷阱 | 回放事实 | 正确处置 |
|---|---|---|---|
| 1 | **备份后新建、与备份实例同名的实例** | `web` = `a1`（node-a，备份内）与 `web` = `b2`（node-b，t≈140 备份后创建）；`cache` = `c1`（node-c，t=170 已删除）与 `cache` = `c2`（node-c，备份后创建） | UUID 为身份，名称只建碰撞索引；`a1/b2/c2` 各自独立领养，`c1` 经核对走 RETIRE_RECORD |
| 2 | **云盘删除回执晚到** | `vol-temp-x` 存储侧 t=240 删除完成、回执 t=300 才到；`vol-c1-data` t=285 完成、回执 t=330 才到 | 回执只用于把 `DELETE_PENDING` 记录关闭（CLOSE_RECORD）；删除决策只依据节点附着 + 云盘列表的当前证据，回执本身从不触发删除 |
| 3 | **影子节点重复 UUID** | `node-e` 的库存夹带一条陈旧报告：UUID=`a1`（真实属于 node-a），磁盘附着证据也指向 node-a | 判定 `DUPLICATE_UUID_REPORT`，**隔离 node-e**（其备份实例 `E1/canary` 随节点挂起待人工），不合并、不重复领养 |
| 4 | **先恢复节点耗尽全局预留** | 预留池 40 vCPU 当量；逐节点基线让 node-a 一到就 `lock_all_remaining` 锁走 100%，node-b/node-d 领养时无额度，2 次阻塞 + 看门狗 2 次被动重平衡（每次检测 25 + 重平衡 35 tick） | 全局方案先等到 t=292 收集全部需求（a=6/b=12/c=2/d=14，合计 34），再 `max_min_fair` 分配：node-a 峰值仅 **15%**，无阻塞、无重平衡 |

另有一个干净清理对象：`vol-orphan-o` 在备份中即为 AVAILABLE、全程零附着，
两个正式策略都只对它发起一次删除调用，审计确认调用时刻附着区间为空。

---

## 三、实测对比结果（seed=20261202，确定性脚本）

| 指标 | 逐节点领养（基线） | 全局核对后领养（推荐） |
|---|---:|---:|
| **完整恢复时长**（自 t=200，含 30 tick 备份恢复） | **391 tick** | **196 tick** |
| 相对速度 | 1.0× | **约 2.0×（为基线的 50%）** |
| 首次领养完成（相对 t=200） | **59 tick（更早）** | 139 tick |
| 领养实例数（UUID 去重） | 8 | 8 |
| 隔离节点 | node-e | node-e |
| 实际调用删除的盘 | `vol-orphan-o`（1 次，存储接受） | `vol-orphan-o`（1 次，存储接受） |
| 凭列表/晚到回执关闭记录的盘 | `vol-temp-x`、`vol-c1-data` | `vol-c1-data`、`vol-temp-x` |
| 危险删盘调用（审计复核） | **0** | **0** |
| 同名身份合并 | 0 | 0 |
| 预留阻塞 / 被动重平衡 | 2 / 2 | 0 / 0 |
| node-a 峰值预留占比 | **100%（违反 50% 上限）** | **15%** |

**叙事结论**：逐节点领养“见效快”（第一个实例 59 tick 就完成领养），但第一个节点
整池锁定预留后，后续节点被饿死，看门狗的饥饿检测与被动重平衡付出约 120 tick 额外
开销，完整恢复反而慢一倍（391 vs 196）。全局核对方案先做一次并行采集 + 交叉核对
（墙钟仅 14 tick）与公平分配，首次领养更晚（139），但之后 8 个实例顺畅领养、
盘清理与回执关闭有序完成，**整体恢复时间最短，且两条硬性不变量全部满足**。

### 盘安全是如何被独立验证的

- 审计器不读取策略自证，而是持有每次运行的独立 `Replay` 世界，对每条
  `DiskDeleteCall` 用 `World.attachments_at(disk_id, call.time)` 重放附着区间；
  只要调用时刻存在附着实例即记 `UNSAFE_DISK_DELETE_ATTEMPT`（critical）。
- 存储侧 `World.request_disk_delete` 自身在删除前再次校验附着，拒绝并记录
  （负面对照的 6 次强删全部被拒，证明防线有效）。
- 负面对照策略 `RecklessNameKeyedPolicy` 故意以 **name 为键合并**（web/cache
  各合并 2 个 UUID，共 2 组）并对备份后新建的 6 块在用盘发起无检查强删；
  审计器如期捕获 6 次 `UNSAFE_DISK_DELETE_ATTEMPT`、2 组 `IDENTITY_MERGE`
  以及 `LIVE_INSTANCE_NOT_RESOLVED` / `COLLISION_NOT_ACCOUNTED`，
  实验门禁把“审计器自检命中”作为必过项——证明验证不是空转。

---

## 四、架构与模块

```
cluster_sim/
├── model.py        # 领域模型与枚举：InstanceView/DiskView/BackupState/
│                   #   Decision/DiskDeleteCall/Span/RunResult/IdentityRecord
├── trace.py        # 唯一事件回放脚本：场景常量、实体规格、build_events()、
│                   #   排序后的 Trace（不可变）、碰撞对与地面真值查询
├── world.py        # 地面真值 World（事件 apply、附着区间台账、存储侧删除强制）
│                   #   与 Replay（事件游标 + 收件箱 + 策略观测接口）
├── identity.py     # IdentityRegistry：UUID 主键、name→{uuid} 碰撞索引、
│                   #   重复 UUID 冲突判定、幂等领养登记
├── reservation.py  # ReservationPool：lock_all_remaining（反模式）/
│                   #   allocate_fair + max_min_fair（整数最大最小 water-filling）
├── guard.py        # DiskSafetyGate：无状态盘安全判定（KEEP/WAIT/CLEAN/CLOSE）
├── engine.py       # SimConfig（全部确定性耗时常量）+ Context（虚拟时钟、
│                   #   span/rpc/parallel_rpc/delete_disk/drain_inbox）+ Simulator
├── policies.py     # PerNodeAdoptionPolicy / GlobalReconcilePolicy /
│                   #   RecklessNameKeyedPolicy（负面对照）+ 盘计划/执行辅助
├── audit.py        # Auditor：盘安全 / 身份覆盖与碰撞对账 / 预留台账重放
├── report.py       # JSON / Markdown / 控制台中文报告（CJK 宽度对齐、ASCII 时间线）
├── html_report.py  # 自包含 HTML + 内联 SVG（分组柱状图、双泳道甘特、
│                   #   明暗主题、tooltip、校验门禁表、事件表）
└── experiment.py   # run_experiment() 编排：同一 Trace 跑三策略 → 审计 →
                    #   五项门禁 → 写三种报告；main()  argparse 入口
run_experiment.py   # 仓库根可执行包装（把 /workspace 加入 sys.path）
tests/              # 57 个 stdlib unittest（无需 pytest / 任何第三方包）
```

### 关键设计约束

- **同一份回放**：`experiment` 只构造一次 `Trace`；每个策略运行调用
  `trace.fresh_replay()` 得到独立 `World` 与 `BackupState.clone()`，运行间零串扰；
  两次正式策略的事件序列、延迟参数（`SimConfig`）完全一致，时间对比公平。
- **观察者隔离**：策略只能通过 `Context` → `Replay` 的观测方法
  （`node_inventory/list_disks/request_disk_delete/drain_inbox`）接触世界，
  不能直接改写台账；审计器则持有 `result._replay` 做独立历史核查。
- **确定性**：无随机数、无真实 sleep，所有耗时为 `SimConfig` 常量；
  `build_trace()` 两次构造逐事件相等，测试锁定该性质。
- **时间语义**：`recovery_time = finish_time - 200`，包含两策略相同的
  30-tick 备份恢复前缀；`time_to_first_adopt = first_adopt_end - 200`。

---

## 五、测试与门禁

```bash
python3 -m unittest discover -s tests -v
```

覆盖：身份同名不合并 / 重复 UUID 冲突 / 跨节点复用 UUID 报错（6 项）；
预留贪婪独占 vs 最大最小公平（含超额订阅 10 单位分 3 节点得 4/3/3）（8 项）；
闸门十种证据组合判定 + 附着区间历史查询 + 存储拒绝/已删盘处理（16 项）；
回放确定性、排序、碰撞对、新鲜回放隔离、回执事件（7 项）；
两正式策略端到端数字与全部不变量（12 项）；负面对照被捕获（4 项）；
报告产物与 HTML/SVG 良构、CJK 宽度工具（4 项）。合计 57 项。

`run_experiment.py` 退出码：`0` = 五项门禁全部通过；`1` = 任一硬性门禁失败。
当前确定性场景下退出码为 0，测试 57/57 通过。

---

## 六、复现与扩展

- 想调整时序：改 `cluster_sim/engine.py` 的 `SimConfig`（RPC/核对/领养/重平衡等
  耗时），两策略与报告自动使用新参数。
- 想加场景事件：在 `cluster_sim/trace.py` 的 `build_events()` 中按 `(t, seq)`
  追加 `instance_created/deleted`、`disk_attached/detached/...`、
  `node_ready/node_agent_fault` 或 `kind="inbox"` 的回执即可；
  审计与报告无需改动。
- 新增策略：实现一个带 `name`/`kind` 属性、`run(ctx)` 方法的类，
  在 `experiment.py` 中加入运行与审计即可参与同场对比。
