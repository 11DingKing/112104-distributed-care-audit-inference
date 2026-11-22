# 上门服务双名单抽查与机构整改证据

服务督查办公室的两个抽样框、抽签登记和线下核查资料。 所有人员、服务机构和业务凭证均为合成资料。

平台和纸册各自冻结抽签日的完整清单，同一轮两框分别独立抽签，各层做不放回等概率抽取。单位是凭证行。服务关联只有 signed 的证据可以确认。同一查验员对同一趟上门获取的证据包可能被两框共用。仅非定向轮次有概率样本。

## 资料查阅

需要 Python 3.11.2，查看资料与运行资料检查只用标准库。CSV 使用 UTF-8，首行为字段名。空字段表示该项未填写或不适用，具体含义按各表约定。

```sh
python3 catalog.py
python3 review.py            # 复核摘要；明细与报告写入 out/
python3 review.py --check    # 只做资料一致性检查
python3 -m unittest discover -s tests -v
```

例如，`python3 catalog.py --table frame_lines` 可读取该表原始记录。资料检查核对结构、唯一键及部分业务引用。

## 交换表

- `frame_lines.csv`。冻结抽签母体，含两框交叠和同框可能重复的行。 主键由 `round`、`line` 确定。
- `match_evidence.csv`。查清身份关联的签认证据。candidate 是疑似对应。 主键由 `round`、`left`、`right` 确定。
- `sample_register.csv`。随机抽签或投诉定向核查的登记。随机登记同时给出抽取数和层内清单行数。 主键由 `round`、`line`、`origin` 确定。
- `field_results.csv`。现场查验凭证。unverified 无法确认有没有真实上门，absent 是现场证据确认漏做。 主键由 `evidence` 确定。
- `office_findings.csv`。抽签外发现与独立性更正。related_evidence 为指定核查凭证，空白的冲突更正适用查验员当轮全部凭证。 主键由 `finding` 确定。
- `audit_policy.csv`。政策要求统计失实比例的上下界口径，超限须按保守界判断；第二阶段只在有效补证框内抽取。 主键由 `round`、`care` 确定。
- `notices.csv`。已经送达、待回执的个案或机构通知。 主键由 `notice` 确定。

## 复核口径

`review.py` 把“抽查登记的凭证行”换算成“真实服务个案”，在此之上做机构与区域的判断。要点：

- **抽样单位与处置单位分开**。行的主键是 `round`+`line`，服务由 signed 关联归并；同一服务在两框、同框重复行或被重复抽中，都只算一件。
- **只认 signed**。candidate 只登记为候选，不并入母体，也不参与正式区间；它只在 `candidate_sensitivity.csv` 里试算合并后会怎样。
- **不跨轮归并**。各轮沿用相同行号但上门日期不同，是不同服务事件；跨轮只把样本相加，不按行号去重。
- **概率估计只用随机抽签**。定向核查、抽签外发现和补录服务只能纠正个案，不进入机构概率结论；补录不进过去的母体，覆盖缺口另报。
- **保守界**。区间用单侧精确二项界，分母是全部已抽服务：下界把“未能核查”当作没有漏做，上界当作漏做。只有下界越过门槛才判“超限”，只有上界低于门槛才判“未超限”，其余一律“资料不足”。`decision_if_unverified_ignored` 只用来说明忽略未核查会错到什么程度。
- **独立性更正**。冲突更正涉及的凭证一律降为存疑，原结论（含漏做）撤回并重算；与它共享证据包的另一框记录同样受影响。
- **补查**。只对“资料不足”的机构层提出，范围受政策 `followup_cap` 限制；旧轮次只复核已抽未核查的凭证，最新轮次才可在冻结补证框内做第二阶段抽取；不占用已发出的复访任务。
- **通知分两条路**。机构层整改要有概率证据；被独立证实的个案仍须凭回执结案，撤回机构普遍性结论不能把它一并关掉。

输出表：`units`（服务层归并与入样来源）、`estimates`/`cumulative_estimates`、`findings`、`case_corrections`、`notices`、`preserved_cases`、`supplement`、`coverage_gaps`、`candidate_sensitivity`、`shared_evidence`、`strata`、`reconciliation`、`round_ledger`，以及汇总的 `report.md`。
