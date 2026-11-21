# 上门服务双名单抽查与机构整改证据

服务督查办公室的两个抽样框、抽签登记和线下核查资料。 所有人员、服务机构和业务凭证均为合成资料。

平台和纸册各自冻结抽签日的完整清单，同一轮两框分别独立抽签，各层做不放回等概率抽取。单位是凭证行。服务关联只有 signed 的证据可以确认。同一查验员对同一趟上门获取的证据包可能被两框共用。仅非定向轮次有概率样本。

## 资料查阅

需要 Python 3.11.2，查看资料与运行资料检查只用标准库。CSV 使用 UTF-8，首行为字段名。空字段表示该项未填写或不适用，具体含义按各表约定。

```sh
python3 catalog.py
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
