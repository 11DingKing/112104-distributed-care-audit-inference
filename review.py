"""季度抽查复核：双名单归并、服务层面的概率证据与整改判断。

只读取 ``data/`` 下的交换表，不修改原始台账。轮次、机构和层都从表中读取，
新的一轮按同样字段追加记录即可参与复核。

    python3 review.py --check            # 只做资料一致性检查
    python3 review.py                    # 摘要 + 写入 out/（含 report.md）
    python3 review.py --table units      # 查看某个中间表

复核口径见 README.md。核心约定：

* 抽样单位是凭证行，处置单位是真实服务；两边通过 signed 关联换算。
* 只有 signed 的关联可以归并；candidate 只登记为候选，不进入归并。
* 概率估计只用随机抽签；定向核查、抽签外发现和补录服务不抬高概率结论。
* 冲突更正涉及的凭证一律降为“存疑”，既不算漏做，也不算已完成。
* 未核查按最不利方向进入区间：下界当它没漏做，上界当它漏做。
* 同一行号在不同轮次对应不同上门日期，是不同服务事件，不按行号跨轮归并。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

DATA = Path(__file__).resolve().parent / "data"
OUT = Path(__file__).resolve().parent / "out"
TABLE_NAMES = (
    "frame_lines",
    "match_evidence",
    "sample_register",
    "field_results",
    "office_findings",
    "audit_policy",
    "notices",
)
FRAMES = ("web", "paper")
# 同一服务有多份结论时的判定顺序：已证实的漏做优先；其次是已证实完成；
# 再次是受独立性更正波及的存疑；最后是未能核查。
STATUS_ORDER = ("absent", "valid", "contested", "unverified")
UNRESOLVED = ("contested", "unverified")
VERIFIED = ("absent", "valid")


def read_table(name: str, data_dir: Path = DATA) -> list[dict[str, str]]:
    path = data_dir / (name + ".csv")
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# ------------------------------------------------------------------ 精确区间
def exact_lower(x: int, n: int, alpha: float) -> float:
    """单侧 Clopper-Pearson 下界：P(X >= x | p) = alpha 的解。"""
    if x <= 0:
        return 0.0
    if x >= n:
        return alpha ** (1.0 / n)
    low, high = 0.0, 1.0
    for _ in range(200):
        mid = (low + high) / 2
        tail = 1.0 - sum(
            math.comb(n, k) * mid**k * (1 - mid) ** (n - k) for k in range(x)
        )
        if tail > alpha:
            high = mid
        else:
            low = mid
    return (low + high) / 2


def exact_upper(x: int, n: int, alpha: float) -> float:
    """单侧 Clopper-Pearson 上界：P(X <= x | p) = alpha 的解。"""
    if x >= n:
        return 1.0
    if x <= 0:
        return 1.0 - alpha ** (1.0 / n)
    low, high = 0.0, 1.0
    for _ in range(200):
        mid = (low + high) / 2
        tail = sum(
            math.comb(n, k) * mid**k * (1 - mid) ** (n - k) for k in range(x + 1)
        )
        if tail < alpha:
            high = mid
        else:
            low = mid
    return (low + high) / 2


def recheck_to_exceed(absent: int, sampled: int, threshold: float, alpha: float) -> int:
    """只在已抽未核查里复核：再确认多少件漏做，下界才越过门槛。"""
    for extra in range(0, sampled + 1):
        if exact_lower(absent + extra, sampled, alpha) > threshold:
            return extra
    return -1


def recheck_to_clear(absent: int, sampled: int, threshold: float, alpha: float) -> int:
    """只在已抽未核查里复核：全部判为完成时上界能否低于门槛（与复核件数无关）。"""
    return 0 if exact_upper(absent, sampled, alpha) < threshold else -1


def newdraw_to_exceed(absent: int, sampled: int, threshold: float, alpha: float) -> int:
    """第二阶段新抽：新增件全部漏做时，抽多少件下界才越过门槛。"""
    for extra in range(1, 10_000):
        if exact_lower(absent + extra, sampled + extra, alpha) > threshold:
            return extra
    return -1


def newdraw_to_clear(
    absent: int, unresolved: int, sampled: int, threshold: float, alpha: float
) -> int:
    """第二阶段新抽：新增件全部完成时，抽多少件上界才低于门槛。"""
    for extra in range(1, 10_000):
        if exact_upper(absent + unresolved, sampled + extra, alpha) < threshold:
            return extra
    return -1


# ------------------------------------------------------------------ 数据结构
@dataclass
class Draw:
    round: str
    line: str
    origin: str
    drawn: int | None
    frame_size: int | None
    evidence: str
    frame: str
    org: str
    care: str


@dataclass
class Unit:
    """一轮里的一件真实服务，即 signed 归并后的一束凭证行。"""

    round: str
    service: str
    org: str
    care: str
    lines: tuple[str, ...]
    performed: tuple[str, ...]
    frame_lines: dict[str, tuple[str, ...]]
    draws: list[Draw]
    status: str = "none"
    directed_status: str | None = None
    pi: float = 0.0
    evidence: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str]:
        return (self.round, self.service)

    @property
    def chance_frames(self) -> tuple[str, ...]:
        return tuple(f for f in FRAMES if self.frame_lines.get(f))

    @property
    def random_draws(self) -> list[Draw]:
        return [d for d in self.draws if d.origin == "random"]

    @property
    def directed_draws(self) -> list[Draw]:
        return [d for d in self.draws if d.origin == "directed"]

    @property
    def draw_frames(self) -> tuple[str, ...]:
        return tuple(sorted({d.frame for d in self.random_draws}))

    @property
    def repeated_draw(self) -> bool:
        return len({(d.line, d.evidence) for d in self.random_draws}) > 1

    @property
    def same_frame_duplicate(self) -> tuple[str, ...]:
        return tuple(f for f in FRAMES if len(self.frame_lines.get(f, ())) > 1)

    @property
    def sources(self) -> dict[str, bool]:
        """逐项保留入样来源，不把不同来源混成一个“抽中”。"""
        return {
            "random_web": any(d.frame == "web" for d in self.random_draws),
            "random_paper": any(d.frame == "paper" for d in self.random_draws),
            "both_frames_chance": len(self.chance_frames) == 2,
            "repeated_draw": self.repeated_draw,
            "same_frame_duplicate": bool(self.same_frame_duplicate),
            "drawn_unverified": self.status in UNRESOLVED,
            "directed": bool(self.directed_draws),
        }


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def add(self, item: str) -> None:
        self.parent.setdefault(item, item)

    def find(self, item: str) -> str:
        self.add(item)
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left: str, right: str) -> None:
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[b] = a


# ------------------------------------------------------------------ 复核主体
class Review:
    def __init__(self, data_dir: Path = DATA) -> None:
        self.data_dir = data_dir
        self.tables = {name: read_table(name, data_dir) for name in TABLE_NAMES}
        self.rounds = sorted({row["round"] for row in self.tables["frame_lines"]})
        self.orgs = sorted({row["org"] for row in self.tables["frame_lines"]})
        self.cares = sorted({row["care"] for row in self.tables["frame_lines"]})
        self.frame_index = {
            (row["round"], row["line"]): row for row in self.tables["frame_lines"]
        }
        self.field = {row["evidence"]: row for row in self.tables["field_results"]}
        self.evidence_round = {
            row["evidence"]: row["round"] for row in self.tables["sample_register"]
        }
        self.evidence_lines: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for row in self.tables["sample_register"]:
            self.evidence_lines[row["evidence"]].append((row["round"], row["line"]))
        self.policy = {
            (row["round"], row["care"]): row for row in self.tables["audit_policy"]
        }
        self.checks: list[str] = []
        self.notes: list[str] = []
        self.taint = self._build_taint()
        self.design = self._build_design()
        self.units: dict[tuple[str, str], Unit] = {}
        self.line_service: dict[tuple[str, str], str] = {}
        self._build_units()
        self._check_integrity()

    # -- 证据可信度 --------------------------------------------------------
    def _build_taint(self) -> dict[str, str]:
        """冲突更正：指定凭证，或该查验员当轮全部凭证，降为存疑。"""
        taint: dict[str, str] = {}
        for finding in self.tables["office_findings"]:
            if finding["kind"] != "conflict":
                continue
            if finding["related_evidence"]:
                targets = [finding["related_evidence"]]
            else:
                targets = [
                    evidence
                    for evidence, rnd in self.evidence_round.items()
                    if rnd == finding["round"]
                    and self.field[evidence]["inspector"] == finding["inspector"]
                ]
            for evidence in targets:
                taint[evidence] = finding["finding"]
        return taint

    def evidence_status(self, evidence: str) -> str:
        if evidence in self.taint:
            return "contested"
        return self.field[evidence]["outcome"]

    # -- 抽样设计 ----------------------------------------------------------
    def _build_design(self) -> dict[tuple[str, str, str, str], tuple[int, int]]:
        """(round, org, care, frame) -> (抽取数, 冻结清单行数)。"""
        design: dict[tuple[str, str, str, str], set[tuple[int, int]]] = defaultdict(set)
        for row in self.tables["sample_register"]:
            if row["origin"] != "random":
                continue
            info = self.frame_index[(row["round"], row["line"])]
            key = (row["round"], info["org"], info["care"], info["frame"])
            design[key].add((int(row["drawn"]), int(row["frame_size"])))
        result: dict[tuple[str, str, str, str], tuple[int, int]] = {}
        for key, values in design.items():
            if len(values) != 1:
                raise ValueError(f"同一层登记不一致：{key} {sorted(values)}")
            result[key] = values.pop()
        return result

    def frozen_count(self, round_: str, org: str, care: str, frame: str) -> int:
        return sum(
            1
            for row in self.tables["frame_lines"]
            if (row["round"], row["org"], row["care"], row["frame"])
            == (round_, org, care, frame)
        )

    def _build_units(self) -> None:
        for round_ in self.rounds:
            uf = UnionFind()
            lines = [row for row in self.tables["frame_lines"] if row["round"] == round_]
            for row in lines:
                uf.add(row["line"])
            for link in self.tables["match_evidence"]:
                if link["round"] == round_ and link["status"] == "signed":
                    uf.union(link["left"], link["right"])
            grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
            for row in lines:
                grouped[uf.find(row["line"])].append(row)
            for members in grouped.values():
                members.sort(key=lambda row: row["line"])
                service = members[0]["line"]
                by_frame: dict[str, list[str]] = defaultdict(list)
                for row in members:
                    by_frame[row["frame"]].append(row["line"])
                unit = Unit(
                    round=round_,
                    service=service,
                    org=members[0]["org"],
                    care=members[0]["care"],
                    lines=tuple(row["line"] for row in members),
                    performed=tuple(sorted({row["performed"] for row in members})),
                    frame_lines={f: tuple(sorted(v)) for f, v in sorted(by_frame.items())},
                    draws=[],
                )
                self.units[(round_, service)] = unit
                for line in unit.lines:
                    self.line_service[(round_, line)] = service

        for row in self.tables["sample_register"]:
            info = self.frame_index[(row["round"], row["line"])]
            service = self.line_service[(row["round"], row["line"])]
            unit = self.units[(row["round"], service)]
            unit.draws.append(
                Draw(
                    round=row["round"],
                    line=row["line"],
                    origin=row["origin"],
                    drawn=int(row["drawn"]) if row["drawn"] else None,
                    frame_size=int(row["frame_size"]) if row["frame_size"] else None,
                    evidence=row["evidence"],
                    frame=info["frame"],
                    org=info["org"],
                    care=info["care"],
                )
            )

        for unit in self.units.values():
            unit.evidence = tuple(sorted({d.evidence for d in unit.random_draws}))
            unit.status = self._combine(
                [self.evidence_status(e) for e in unit.evidence]
            )
            directed = tuple(sorted({d.evidence for d in unit.directed_draws}))
            unit.directed_status = (
                self._combine([self.evidence_status(e) for e in directed])
                if directed
                else None
            )
            unit.pi = self._inclusion_probability(unit)

    @staticmethod
    def _combine(statuses: Iterable[str]) -> str:
        present = set(statuses)
        for status in STATUS_ORDER:
            if status in present:
                return status
        return "none"

    def _inclusion_probability(self, unit: Unit) -> float:
        """服务获抽概率：1 - Π_f C(N_f-m_f,k_f)/C(N_f,k_f)。"""
        missed = 1.0
        for frame in FRAMES:
            lines = unit.frame_lines.get(frame, ())
            if not lines:
                continue
            key = (unit.round, unit.org, unit.care, frame)
            if key not in self.design:
                raise KeyError(f"缺少抽样设计：{key}")
            drawn, size = self.design[key]
            missed *= math.comb(size - len(lines), drawn) / math.comb(size, drawn)
        return 1.0 - missed

    # -- 一致性检查 --------------------------------------------------------
    def _check_integrity(self) -> None:
        add = self.checks.append
        note = self.notes.append
        for row in self.tables["sample_register"]:
            key = (row["round"], row["line"])
            if key not in self.frame_index:
                add(f"登记行不在冻结清单：{key}")
                continue
            info = self.frame_index[key]
            if row["origin"] == "random":
                design = self.design[
                    (row["round"], info["org"], info["care"], info["frame"])
                ]
                if (int(row["drawn"]), int(row["frame_size"])) != design:
                    add(f"登记与同层抽签数不符：{key}")
                if int(row["drawn"]) > int(row["frame_size"]):
                    add(f"抽取数大于清单行数：{key}")
                if self.frozen_count(
                    row["round"], info["org"], info["care"], info["frame"]
                ) != int(row["frame_size"]):
                    add(f"登记行数与冻结清单位数不符：{key}")
            elif row["origin"] == "directed":
                if row["drawn"] or row["frame_size"]:
                    add(f"定向登记不应带随机抽签数：{key}")
            else:
                add(f"未知入样来源：{key}")
            if row["evidence"] not in self.field:
                add(f"登记凭证无现场结果：{row['evidence']}")

        for row in self.tables["match_evidence"]:
            for side in ("left", "right"):
                if (row["round"], row[side]) not in self.frame_index:
                    add(f"关联引用不在冻结清单：{row['round']} {row[side]}")
            if row["status"] not in ("signed", "candidate"):
                add(f"未知关联状态：{row['round']} {row['left']} {row['right']}")

        for row in self.tables["office_findings"]:
            if row["kind"] == "conflict":
                if not row["inspector"]:
                    add(f"冲突更正缺查验员：{row['finding']}")
                elif not any(
                    r["inspector"] == row["inspector"]
                    and self.evidence_round.get(r["evidence"]) == row["round"]
                    for r in self.tables["field_results"]
                ):
                    add(f"冲突更正的查验员在该轮无凭证：{row['finding']}")
            if row["related_evidence"] and row["related_evidence"] not in self.field:
                add(f"更正引用凭证不存在：{row['finding']}")

        for row in self.tables["notices"]:
            if (row["round"], row["care"]) not in self.policy:
                add(f"通知引用未知政策层：{row['notice']}")
            if row["scope"] == "individual":
                if row["evidence"] not in self.field:
                    add(f"个案通知引用凭证不存在：{row['notice']}")
                elif row["evidence"] not in self.evidence_round:
                    add(f"个案通知的凭证未登记抽签来源：{row['notice']}")
            elif row["scope"] == "org" and row["evidence"]:
                add(f"机构通知不应绑定单份凭证：{row['notice']}")
            else:
                if row["scope"] not in ("individual", "org"):
                    add(f"未知通知范围：{row['notice']}")

        for round_ in self.rounds:
            for care in self.cares:
                if (round_, care) not in self.policy:
                    add(f"政策缺层：{round_} {care}")

        signed = {
            (r["round"], frozenset((r["left"], r["right"])))
            for r in self.tables["match_evidence"]
            if r["status"] == "signed"
        }
        for row in self.tables["match_evidence"]:
            pair = (row["round"], frozenset((row["left"], row["right"])))
            if row["status"] == "candidate" and pair in signed:
                add(f"同一对行既签认又候选：{row['round']} {row['left']} {row['right']}")

        for care in self.cares:
            values = {
                (
                    self.policy[(round_, care)]["threshold"],
                    self.policy[(round_, care)]["confidence"],
                )
                for round_ in self.rounds
                if (round_, care) in self.policy
            }
            if len(values) > 1:
                add(f"同一服务类型的门槛跨轮不一致，不能合并判定：{care}")

        # 跨轮同名行号是否指向同一次上门
        moved = 0
        strata: set[tuple[str, str]] = set()
        example = ""
        for org in self.orgs:
            for care in self.cares:
                for frame in FRAMES:
                    by_line: dict[str, set[str]] = defaultdict(set)
                    for round_ in self.rounds:
                        for row in self.tables["frame_lines"]:
                            if (
                                row["round"] == round_
                                and row["org"] == org
                                and row["care"] == care
                                and row["frame"] == frame
                            ):
                                by_line[row["line"]].add(row["performed"])
                    shared = sorted(line for line, dates in by_line.items() if len(dates) > 1)
                    if shared:
                        moved += len(shared)
                        strata.add((org, care))
                        example = example or shared[0]
        # 未核查是否集中在个别查验员：若是，就不应把它当作随机缺失
        for round_ in self.rounds:
            totals: dict[str, int] = defaultdict(int)
            unverified: dict[str, int] = defaultdict(int)
            for unit in self.units.values():
                if unit.round != round_:
                    continue
                for evidence in unit.evidence:
                    inspector = self.field[evidence]["inspector"]
                    totals[inspector] += 1
                    if self.field[evidence]["outcome"] == "unverified":
                        unverified[inspector] += 1
            if not totals or not unverified:
                continue
            worst, count = max(unverified.items(), key=lambda kv: kv[1])
            if count != sum(unverified.values()):
                continue
            covering = sorted(
                {
                    self.taint[e]
                    for e in self.taint
                    if self.evidence_round.get(e) == round_
                    and self.field[e]["inspector"] == worst
                }
            )
            if covering:
                tail = f"这些凭证已被 {'、'.join(covering)} 独立性更正覆盖，按存疑处理"
            else:
                tail = "未核查属于该员的查验方式问题，不能当作随机缺失"
            note(
                f"{round_}：全部 {count} 份未核查都来自查验员 {worst}"
                f"（该员当轮被抽中的 {totals[worst]} 份全部记为未核查），"
                f"同轮其余查验员共抽中 {sum(totals.values()) - totals[worst]} 份、"
                f"无一份未核查；{tail}，补查应优先复核这批凭证"
            )

        if moved:
            note(
                f"各轮沿用同样的行号，但 {moved} 个行号在不同轮次对应不同上门日期"
                f"（如 {example}），涉及 {len(strata)} 个机构/类型组合；"
                "按不同服务事件分别计数，不跨轮归并"
            )

    # -- 查询 --------------------------------------------------------------
    def domain(self, rounds: Iterable[str], org: str | None, care: str) -> list[Unit]:
        rounds = set(rounds)
        return [
            unit
            for unit in self.units.values()
            if unit.round in rounds
            and unit.care == care
            and (org is None or unit.org == org)
        ]

    @staticmethod
    def drawn(units: Iterable[Unit]) -> list[Unit]:
        return [unit for unit in units if unit.random_draws]

    # -- 估计 --------------------------------------------------------------
    @staticmethod
    def _estimate_common(
        label: str,
        population: str,
        rounds: tuple[str, ...],
        org: str | None,
        care: str,
        threshold: float | None,
        confidence: float | None,
        cap: int | None,
        observations: list[tuple[str, str, float]],
    ) -> dict:
        """observations: (service, status, inclusion probability)。"""
        total = len(observations)
        drawn = [o for o in observations if o[1] != "none"]
        absent = [o for o in drawn if o[1] == "absent"]
        valid = [o for o in drawn if o[1] == "valid"]
        unresolved = [o for o in drawn if o[1] in UNRESOLVED]
        verified = len(absent) + len(valid)
        sampled = len(drawn)
        alpha = 1 - confidence if confidence is not None else 0.10

        # 保守界：未核查在下界当作“没漏做”，在上界当作“漏做”。
        # 分母用全部已抽服务，而不是只用已核实服务——后者以核实成功为条件，
        # 会把系统性的未核查当成可忽略，得出偏高的比例。
        lower = exact_lower(len(absent), sampled, alpha) if sampled else None
        upper = exact_upper(len(absent) + len(unresolved), sampled, alpha) if sampled else None
        # 敏感性：把未核查视为可忽略时的区间（条件于已核实子集）。
        complete_lower = exact_lower(len(absent), verified, alpha) if verified else None
        complete_upper = exact_upper(len(absent), verified, alpha) if verified else None

        # 设计加权敏感性：两框都有获抽机会的服务权重更小。
        weight_absent = sum(1.0 / o[2] for o in absent)
        weight_unresolved = sum(1.0 / o[2] for o in unresolved)
        ht_lower = weight_absent / total if total else 0.0
        ht_upper = min(1.0, (weight_absent + weight_unresolved) / total) if total else 0.0
        # 设计效应：不等获抽概率会让有效样本小于实际抽中数。
        # 用 Kish 近似折算有效样本，检查判定是否稳健。
        weights = [1.0 / o[2] for o in drawn]
        design_effect = (
            len(weights) * sum(w * w for w in weights) / (sum(weights) ** 2)
            if weights
            else 1.0
        )
        effective_n = max(1, int(len(weights) / design_effect)) if weights else 0
        if sampled:
            deff_lower = exact_lower(len(absent), effective_n, alpha)
            deff_upper = exact_upper(len(absent) + len(unresolved), effective_n, alpha)
        else:
            deff_lower = deff_upper = None

        decision = _decide(lower, upper, threshold) if threshold is not None else "参考"
        # 只作提示：若错误地忽略未核查会得到什么判定。
        naive = None
        if threshold is not None and complete_lower is not None:
            if complete_lower > threshold:
                naive = "超限"
            elif complete_upper is not None and complete_upper < threshold:
                naive = "未超限"
            else:
                naive = "资料不足"

        return {
            "domain": label,
            "population": population,
            "rounds": "+".join(rounds),
            "org": org or "区域",
            "care": care,
            "threshold": threshold,
            "confidence": confidence,
            "followup_cap": cap,
            "services": total,
            "drawn": sampled,
            "absent": len(absent),
            "valid": len(valid),
            "unresolved": len(unresolved),
            "verified": verified,
            "lower": lower,
            "upper": upper,
            "complete_lower": complete_lower,
            "complete_upper": complete_upper,
            "ht_lower": ht_lower,
            "ht_upper": ht_upper,
            "design_effect": design_effect,
            "effective_n": effective_n,
            "deff_lower": deff_lower,
            "deff_upper": deff_upper,
            "decision": decision,
            "decision_design_adjusted": (
                _decide(deff_lower, deff_upper, threshold)
                if threshold is not None
                else "参考"
            ),
            "decision_if_unverified_ignored": naive,
            "absent_units": absent,
            "unresolved_units": unresolved,
        }

    def estimate_round(self, round_: str, org: str | None, care: str) -> dict:
        policy = self.policy[(round_, care)]
        units = self.domain((round_,), org, care)
        return self._estimate_common(
            label=f"{round_} {org or '区域'} {care}",
            population="本轮冻结清单内的服务",
            rounds=(round_,),
            org=org,
            care=care,
            threshold=float(policy["threshold"]),
            confidence=float(policy["confidence"]),
            cap=int(policy["followup_cap"]),
            observations=[(f"{u.round}:{u.service}", u.status, u.pi) for u in units],
        )

    def estimate_cumulative(self, org: str | None, care: str) -> dict:
        """跨轮累计：各轮是独立的服务事件，只把样本相加，不按行号去重。"""
        units = self.domain(self.rounds, org, care)
        return self._estimate_common(
            label=f"累计 {org or '区域'} {care}",
            population="各轮独立服务事件之和（同名行号不视为同一件）",
            rounds=tuple(self.rounds),
            org=org,
            care=care,
            threshold=None,
            confidence=None,
            cap=None,
            observations=[(f"{u.round}:{u.service}", u.status, u.pi) for u in units],
        )

    def formal_estimates(self) -> list[dict]:
        return [
            self.estimate_round(round_, org, care)
            for round_ in self.rounds
            for org in self.orgs + [None]
            for care in self.cares
        ]

    def cumulative_estimates(self) -> list[dict]:
        return [
            self.estimate_cumulative(org, care)
            for org in self.orgs + [None]
            for care in self.cares
        ]

    # -- 覆盖与归并 --------------------------------------------------------
    def coverage_gaps(self) -> list[dict]:
        candidates = [
            row for row in self.tables["match_evidence"] if row["status"] == "candidate"
        ]
        unlisted = [
            row for row in self.tables["office_findings"] if row["kind"] == "unlisted"
        ]
        late = [
            row for row in self.tables["office_findings"] if row["kind"] == "late_union"
        ]
        rows = []
        for round_ in self.rounds:
            for org in self.orgs:
                for care in self.cares:
                    units = self.domain((round_,), org, care)
                    web_only = [u.service for u in units if u.chance_frames == ("web",)]
                    paper_only = [u.service for u in units if u.chance_frames == ("paper",)]
                    both = [u.service for u in units if len(u.chance_frames) == 2]
                    dup = [u.service for u in units if u.same_frame_duplicate]
                    pairs = [
                        c
                        for c in candidates
                        if c["round"] == round_
                        and self.frame_index[(round_, c["left"])]["org"] == org
                        and self.frame_index[(round_, c["left"])]["care"] == care
                    ]
                    rows.append(
                        {
                            "round": round_,
                            "org": org,
                            "care": care,
                            "services": len(units),
                            "both_frames": len(both),
                            "web_only": len(web_only),
                            "paper_only": len(paper_only),
                            "web_only_services": ",".join(sorted(web_only)),
                            "paper_only_services": ",".join(sorted(paper_only)),
                            "same_frame_duplicate": len(dup),
                            "same_frame_duplicate_services": ",".join(sorted(dup)),
                            "candidate_pairs": len(pairs),
                            "candidate_list": ",".join(
                                f"{c['left']}|{c['right']}" for c in pairs
                            ),
                            "services_if_candidates_merge": len(units) - len(pairs),
                            "unlisted_findings": ",".join(
                                f["finding"]
                                for f in unlisted
                                if f["round"] == round_
                                and f["org"] == org
                                and f["care"] == care
                            ),
                            "late_union_findings": ",".join(
                                f["finding"]
                                for f in late
                                if f["round"] == round_
                                and f["org"] == org
                                and f["care"] == care
                            ),
                        }
                    )
        return rows

    def candidate_sensitivity(self) -> list[dict]:
        """若把候选记录当作同一服务，机构层结论会怎样变化（只作敏感性）。"""
        candidates = [
            row for row in self.tables["match_evidence"] if row["status"] == "candidate"
        ]
        rows = []
        for round_ in self.rounds:
            for org in self.orgs:
                for care in self.cares:
                    merged = UnionFind()
                    units = self.domain((round_,), org, care)
                    for unit in units:
                        for line in unit.lines:
                            merged.add(line)
                    pairs = [
                        c
                        for c in candidates
                        if c["round"] == round_
                        and self.frame_index[(round_, c["left"])]["org"] == org
                        and self.frame_index[(round_, c["left"])]["care"] == care
                    ]
                    for pair in pairs:
                        merged.union(pair["left"], pair["right"])
                    groups: dict[str, list[Unit]] = defaultdict(list)
                    for unit in units:
                        groups[merged.find(unit.lines[0])].append(unit)
                    observations = []
                    for members in groups.values():
                        status = self._combine(u.status for u in members)
                        lines_by_frame: dict[str, int] = defaultdict(int)
                        for u in members:
                            for f, ls in u.frame_lines.items():
                                lines_by_frame[f] += len(ls)
                        missed = 1.0
                        for frame, count in lines_by_frame.items():
                            drawn, size = self.design[(round_, org, care, frame)]
                            missed *= math.comb(size - count, drawn) / math.comb(size, drawn)
                        observations.append(
                            (f"{round_}:{members[0].service}", status, 1 - missed)
                        )
                    est = self._estimate_common(
                        label=f"{round_} {org} {care}（候选合并口径）",
                        population="候选记录按同一服务处理的敏感性口径",
                        rounds=(round_,),
                        org=org,
                        care=care,
                        threshold=float(self.policy[(round_, care)]["threshold"]),
                        confidence=float(self.policy[(round_, care)]["confidence"]),
                        cap=int(self.policy[(round_, care)]["followup_cap"]),
                        observations=observations,
                    )
                    rows.append(
                        {
                            "round": round_,
                            "org": org,
                            "care": care,
                            "services_base": len(units),
                            "services_if_merged": est["services"],
                            "candidate_pairs": len(pairs),
                            "absent": est["absent"],
                            "valid": est["valid"],
                            "unresolved": est["unresolved"],
                            "lower": est["lower"],
                            "upper": est["upper"],
                            "decision": est["decision"],
                            "decision_base": self.estimate_round(
                                round_, org, care
                            )["decision"],
                        }
                    )
        return rows

    def shared_evidence(self) -> list[dict]:
        """同一证据包被两框共用时，一次更正会同时影响两侧。"""
        rows = []
        for evidence, refs in sorted(self.evidence_lines.items()):
            lines = [line for _, line in refs]
            if len(lines) < 2:
                continue
            doc = self.field[evidence]
            rows.append(
                {
                    "evidence": evidence,
                    "round": doc["evidence"] and self.evidence_round[evidence],
                    "inspector": doc["inspector"],
                    "outcome": doc["outcome"],
                    "lines": ",".join(sorted(lines)),
                    "frames": ",".join(
                        sorted(
                            {
                                self.frame_index[(rnd, line)]["frame"]
                                for rnd, line in refs
                            }
                        )
                    ),
                    "services": ",".join(
                        sorted({self.line_service[(rnd, line)] for rnd, line in refs})
                    ),
                    "contested_by": self.taint.get(evidence, ""),
                    "effective_outcome": self.evidence_status(evidence),
                }
            )
        return rows

    # -- 台账 --------------------------------------------------------------
    def findings_ledger(self) -> list[dict]:
        rows = []
        for finding in self.tables["office_findings"]:
            kind = finding["kind"]
            affected: list[str] = []
            units: list[Unit] = []
            withdrawn: list[str] = []
            strata: list[str] = []
            extra: list[str] = []
            if kind == "conflict":
                affected = sorted(
                    e for e, marker in self.taint.items() if marker == finding["finding"]
                )
                units = [
                    u
                    for u in self.units.values()
                    if u.round == finding["round"]
                    and {d.evidence for d in u.draws} & set(affected)
                ]
                withdrawn = sorted(
                    {
                        u.service
                        for u in units
                        if any(
                            self.field[e]["outcome"] == "absent"
                            for e in {d.evidence for d in u.draws} & set(affected)
                        )
                    }
                )
                strata = sorted(
                    {
                        f"{u.round} {u.org} {u.care}"
                        for u in self.units.values()
                        if u.round == finding["round"]
                        and {d.evidence for d in u.draws} & set(affected)
                    }
                )
                extra = [
                    row
                    for row in strata
                    if row != f"{finding['round']} {finding['org']} {finding['care']}"
                ]
                cls = "org_conclusion_withdrawn"
                effect = (
                    f"独立性更正：{len(affected)} 份凭证降为存疑，涉及 "
                    f"{len(units)} 件已抽服务；其中 {len(withdrawn)} 件原漏做结论撤回，"
                    f"须重算的层为 {'、'.join(strata)}"
                    + (
                        f"；其中 {len(extra)} 层超出登记时的 {finding['org']} "
                        f"{finding['care']}，因为该查验员的凭证跨机构、跨类型"
                        if extra
                        else ""
                    )
                )
            elif kind == "unlisted":
                cls = "individual_only"
                effect = "抽签外发现：不在任一冻结清单内，不进入概率估计，只能纠正个案"
            elif kind == "late_union":
                cls = "coverage_gap"
                effect = "迟到的归并：无 signed 证据，不并入过去母体；当期覆盖缺口照报"
            else:
                cls = "unclassified"
                effect = "未登记的处理类型"
            rows.append(
                {
                    "finding": finding["finding"],
                    "round": finding["round"],
                    "org": finding["org"],
                    "care": finding["care"],
                    "kind": kind,
                    "inspector": finding["inspector"],
                    "related_evidence": finding["related_evidence"],
                    "recorded": finding["recorded"],
                    "effect_class": cls,
                    "affected_evidence": ",".join(affected),
                    "affected_units": ",".join(sorted(u.service for u in units)),
                    "affected_strata": ";".join(strata),
                    "strata_beyond_record": ";".join(extra),
                    "withdrawn_absent": ",".join(withdrawn),
                    "effect": effect,
                }
            )
        return rows

    def case_corrections(self) -> list[dict]:
        """可独立落到真实服务的个案；定向与外部发现不进入机构概率结论。"""
        rows = []
        for unit in self.units.values():
            statuses = {d.evidence: self.evidence_status(d.evidence) for d in unit.draws}
            absent_evidence = sorted(e for e, s in statuses.items() if s == "absent")
            if not absent_evidence:
                continue
            random_absent = [
                e
                for e in absent_evidence
                if e in {d.evidence for d in unit.random_draws}
            ]
            directed_absent = [
                e
                for e in absent_evidence
                if e in {d.evidence for d in unit.directed_draws}
            ]
            source = "random" if random_absent else ("directed" if directed_absent else "external")
            rows.append(
                {
                    "round": unit.round,
                    "org": unit.org,
                    "care": unit.care,
                    "service": unit.service,
                    "performed": ",".join(unit.performed),
                    "lines": ",".join(unit.lines),
                    "evidence": ",".join(absent_evidence),
                    "inspector": ",".join(
                        sorted({self.field[e]["inspector"] for e in absent_evidence})
                    ),
                    "source": source,
                    "independent": all(e not in self.taint for e in absent_evidence),
                    "individual_correction": True,
                    "org_estimate_contribution": bool(random_absent),
                    "note": (
                        "随机抽签且未被冲突更正波及，可计入机构概率结论"
                        if random_absent
                        else "定向或外部发现，只能纠正个案，不进入机构概率结论"
                    ),
                }
            )
        for finding in self.tables["office_findings"]:
            if finding["kind"] != "unlisted":
                continue
            rows.append(
                {
                    "round": finding["round"],
                    "org": finding["org"],
                    "care": finding["care"],
                    "service": "",
                    "performed": "",
                    "lines": "",
                    "evidence": finding["related_evidence"],
                    "inspector": finding["inspector"],
                    "source": "external",
                    "independent": True,
                    "individual_correction": True,
                    "org_estimate_contribution": False,
                    "note": f"{finding['finding']} 抽签外发现，只能按个案处理",
                }
            )
        return rows

    def notices_ledger(self, decisions: dict[tuple[str, str, str], dict]) -> list[dict]:
        rows = []
        for notice in self.tables["notices"]:
            decision = decisions[(notice["round"], notice["org"], notice["care"])]
            preserved: list[str] = []
            if notice["scope"] == "individual":
                evidence = notice["evidence"]
                status = self.evidence_status(evidence)
                unit = next(
                    u
                    for u in self.units.values()
                    if u.round == notice["round"]
                    and evidence in {d.evidence for d in u.draws}
                )
                basis = (
                    f"{evidence} 结论 {status}（查验员 {self.field[evidence]['inspector']}；"
                    f"{'受 ' + self.taint[evidence] + ' 波及' if evidence in self.taint else '未被冲突更正波及'}）"
                )
                org_allowed = False
                must_keep = status == "absent"
                closure = (
                    "个案纠正成立，须凭回执结案；撤回机构普遍性结论不能关闭本件"
                    if must_keep
                    else "个案证据不足或已降为存疑，须补证后再定"
                )
                service = unit.service
                route = "individual"
                if must_keep:
                    preserved = [f"{notice['round']}:{unit.service}（{evidence}）"]
            else:
                evidence = ""
                service = ""
                org_allowed = decision["decision"] == "超限"
                basis = (
                    f"{notice['round']} {notice['org']} {notice['care']}："
                    f"已核实 {decision['absent']}/{decision['verified']}，"
                    f"保守下界 {fmt(decision['lower'])}，门槛 {decision['threshold']:.2f}，"
                    f"判定 {decision['decision']}"
                )
                must_keep = False
                closure = (
                    "机构整改有概率证据支持，凭回执结案"
                    if org_allowed
                    else "机构层面概率证据不足，整改依据应撤回；通知仍须凭回执结案"
                )
                route = "org" if org_allowed else "withdrawn"
                if route == "withdrawn":
                    preserved = [
                        f"{notice['round']}:{u.service}（{'、'.join(u.evidence)}）"
                        for u in self.domain((notice["round"],), notice["org"], notice["care"])
                        if u.status == "absent"
                        and u.evidence
                        and all(e not in self.taint for e in u.evidence)
                    ]
            rows.append(
                {
                    "notice": notice["notice"],
                    "round": notice["round"],
                    "org": notice["org"],
                    "care": notice["care"],
                    "scope": notice["scope"],
                    "evidence": evidence,
                    "service": service,
                    "delivered": notice["delivered"],
                    "status": notice["status"],
                    "route": route,
                    "org_rectification_allowed": org_allowed,
                    "independent_case": must_keep,
                    "preserved_cases": ";".join(sorted(preserved)),
                    "basis": basis,
                    "closure": closure,
                }
            )
        return rows

    def preserved_cases(self) -> list[dict]:
        """机构层结论被撤回时，仍须独立结案的已证实个案。"""
        decisions = {
            (e["rounds"], e["org"], e["care"]): e for e in self.formal_estimates()
        }
        rows = []
        for notice in self.notices_ledger(decisions):
            if not notice["preserved_cases"]:
                continue
            for item in notice["preserved_cases"].split(";"):
                rows.append(
                    {
                        "notice": notice["notice"],
                        "notice_scope": notice["scope"],
                        "round": notice["round"],
                        "org": notice["org"],
                        "care": notice["care"],
                        "case": item,
                        "reason": (
                            "机构层结论已撤回，但该个案由独立查验证实漏做，不能被撤回关闭"
                            if notice["route"] == "withdrawn"
                            else "个案通知本身即独立证实，凭回执结案"
                        ),
                    }
                )
        return rows

    def supplement_plan(self) -> list[dict]:
        """对“资料不足”的机构层给有明确范围的补查；不占用已发复访任务。"""
        rows = []
        latest = self.rounds[-1]
        for est in self.formal_estimates():
            if est["decision"] != "资料不足" or est["org"] == "区域":
                continue
            round_ = est["rounds"]
            org = est["org"]
            care = est["care"]
            alpha = 1 - est["confidence"]
            units = self.domain((round_,), org, care)
            used = {d.line for u in units for d in u.random_draws}
            busy = {d.line for u in units for d in u.directed_draws}
            eligible = [
                row
                for row in self.tables["frame_lines"]
                if row["round"] == round_
                and row["org"] == org
                and row["care"] == care
                and row["line"] not in used
                and row["line"] not in busy
            ]
            eligible_services = {
                self.line_service[(round_, row["line"])] for row in eligible
            }
            if round_ == latest:
                stage = "second_stage"
                mode = "第二阶段抽取：只在冻结补证框内抽，不补入过去母体"
                pool = len(eligible_services)
                pool_kind = "冻结补证框内尚未抽到的服务"
                scope_high = min(est["followup_cap"], len(eligible_services))
                need_absent = newdraw_to_exceed(
                    est["absent"], est["drawn"], est["threshold"], alpha
                )
                need_valid = newdraw_to_clear(
                    est["absent"],
                    est["unresolved"],
                    est["drawn"],
                    est["threshold"],
                    alpha,
                )
            else:
                stage = "record_recheck"
                mode = "旧轮次只做凭证复核，不新增概率样本"
                pool = est["unresolved"]
                pool_kind = "本轮已抽到但未能核查的服务"
                scope_high = min(est["followup_cap"], est["unresolved"])
                need_absent = recheck_to_exceed(
                    est["absent"], est["drawn"], est["threshold"], alpha
                )
                need_valid = recheck_to_clear(
                    est["absent"], est["drawn"], est["threshold"], alpha
                )
            rows.append(
                {
                    "round": round_,
                    "org": org,
                    "care": care,
                    "stage": stage,
                    "mode": mode,
                    "decision": est["decision"],
                    "point": f"{est['absent']}/{est['drawn']}",
                    "lower": est["lower"],
                    "upper": est["upper"],
                    "threshold": est["threshold"],
                    "cap": est["followup_cap"],
                    "unresolved_drawn": est["unresolved"],
                    "verified_drawn": est["verified"],
                    "eligible_pool": pool,
                    "pool_kind": pool_kind,
                    "eligible_frame_services": len(eligible_services),
                    "excluded_revisit_services": len(
                        {self.line_service[(round_, line)] for line in busy}
                    ),
                    "scope_low": 1 if scope_high else 0,
                    "scope_high": scope_high,
                    "need_all_absent": need_absent,
                    "need_all_valid": need_valid,
                    "can_exceed": need_absent != -1 and need_absent <= scope_high,
                    "can_clear": need_valid != -1 and need_valid <= scope_high,
                    "note": (
                        "先复核已抽到但未能核查的服务；新增抽取单独标记阶段，"
                        "不得占用已发出的复访任务，合并出数时按层重算权重"
                    ),
                }
            )
        return rows

    def reconciliation(self) -> list[dict]:
        rows = []
        for round_ in self.rounds:
            units = [u for u in self.units.values() if u.round == round_]
            register = [r for r in self.tables["sample_register"] if r["round"] == round_]
            random = [r for r in register if r["origin"] == "random"]
            directed = [r for r in register if r["origin"] == "directed"]
            drawn_units = self.drawn(units)
            rows.append(
                {
                    "round": round_,
                    "frame_lines": sum(
                        1 for r in self.tables["frame_lines"] if r["round"] == round_
                    ),
                    "services": len(units),
                    "signed_links": sum(
                        1
                        for r in self.tables["match_evidence"]
                        if r["round"] == round_ and r["status"] == "signed"
                    ),
                    "candidate_pairs": sum(
                        1
                        for r in self.tables["match_evidence"]
                        if r["round"] == round_ and r["status"] == "candidate"
                    ),
                    "both_frame_services": sum(
                        1 for u in units if len(u.chance_frames) == 2
                    ),
                    "single_frame_services": sum(
                        1 for u in units if len(u.chance_frames) == 1
                    ),
                    "same_frame_duplicate_services": sum(
                        1 for u in units if u.same_frame_duplicate
                    ),
                    "random_draws": len(random),
                    "distinct_sampled_services": len(drawn_units),
                    "repeated_draws": sum(1 for u in drawn_units if u.repeated_draw),
                    "draws_but_unverified": sum(
                        1 for u in drawn_units if u.status in UNRESOLVED
                    ),
                    "verified_services": sum(
                        1 for u in drawn_units if u.status in VERIFIED
                    ),
                    "directed_draws": len(directed),
                    "undrawn_services": len(units) - len(drawn_units),
                }
            )
        return rows

    def round_ledger(self) -> list[dict]:
        """按历次抽查可查到：哪项结论允许发整改、哪次只改个案、哪些仍不足。"""
        decisions = {
            (e["rounds"], e["org"], e["care"]): e for e in self.formal_estimates()
        }
        findings = self.findings_ledger()
        notices = self.notices_ledger(decisions)
        rows = []
        for round_ in self.rounds:
            for est in self.formal_estimates():
                if est["rounds"] != round_ or est["org"] == "区域":
                    continue
                rows.append(
                    {
                        "round": round_,
                        "record": f"{est['org']} {est['care']}",
                        "scope": "org_estimate",
                        "conclusion": (
                            f"已核实 {est['absent']}/{est['verified']}，"
                            f"保守区间 [{fmt(est['lower'])}, {fmt(est['upper'])}]，"
                            f"门槛 {est['threshold']:.2f}，{est['decision']}"
                        ),
                        "org_rectification_allowed": est["decision"] == "超限",
                        "individual_only": False,
                        "insufficient": est["decision"] == "资料不足",
                    }
                )
            for notice in notices:
                if notice["round"] != round_:
                    continue
                rows.append(
                    {
                        "round": round_,
                        "record": notice["notice"],
                        "scope": notice["scope"],
                        "conclusion": notice["closure"],
                        "org_rectification_allowed": notice["org_rectification_allowed"],
                        "individual_only": notice["route"] == "individual",
                        "insufficient": notice["route"] == "withdrawn",
                    }
                )
            for finding in findings:
                if finding["round"] != round_:
                    continue
                rows.append(
                    {
                        "round": round_,
                        "record": finding["finding"],
                        "scope": finding["kind"],
                        "conclusion": finding["effect"],
                        "org_rectification_allowed": False,
                        "individual_only": finding["kind"] in ("unlisted", "conflict"),
                        "insufficient": finding["kind"] in ("late_union", "conflict"),
                    }
                )
            for case in self.case_corrections():
                if case["round"] != round_ or case["source"] == "random":
                    continue
                rows.append(
                    {
                        "round": round_,
                        "record": case["service"] or "抽签外",
                        "scope": case["source"],
                        "conclusion": case["note"],
                        "org_rectification_allowed": False,
                        "individual_only": True,
                        "insufficient": False,
                    }
                )
        return rows

    # -- 输出 --------------------------------------------------------------
    def unit_rows(self) -> list[dict]:
        rows = []
        for unit in sorted(
            self.units.values(), key=lambda u: (u.round, u.org, u.care, u.service)
        ):
            sources = unit.sources
            rows.append(
                {
                    "round": unit.round,
                    "service": unit.service,
                    "org": unit.org,
                    "care": unit.care,
                    "lines": ",".join(unit.lines),
                    "performed": ",".join(unit.performed),
                    "chance_frames": ",".join(unit.chance_frames),
                    "web_lines": ",".join(unit.frame_lines.get("web", ())),
                    "paper_lines": ",".join(unit.frame_lines.get("paper", ())),
                    "random_web": sources["random_web"],
                    "random_paper": sources["random_paper"],
                    "both_frames_chance": sources["both_frames_chance"],
                    "repeated_draw": sources["repeated_draw"],
                    "same_frame_duplicate": ",".join(unit.same_frame_duplicate),
                    "drawn_unverified": sources["drawn_unverified"],
                    "directed": sources["directed"],
                    "evidence": ",".join(unit.evidence),
                    "outcome": unit.status,
                    "directed_outcome": unit.directed_status or "",
                    "contested_by": ",".join(
                        sorted({self.taint[e] for e in unit.evidence if e in self.taint})
                    ),
                    "inclusion_probability": round(unit.pi, 6),
                    "inclusion_source": "+".join(
                        name
                        for name, flag in (
                            ("directed", sources["directed"]),
                            ("both_frames", sources["both_frames_chance"]),
                            ("repeated", sources["repeated_draw"]),
                            ("drawn_unverified", sources["drawn_unverified"]),
                        )
                        if flag
                    )
                    or "not_drawn",
                }
            )
        return rows

    def estimate_rows(self, estimates: list[dict]) -> list[dict]:
        return [
            {
                "domain": est["domain"],
                "population": est["population"],
                "rounds": est["rounds"],
                "org": est["org"],
                "care": est["care"],
                "services": est["services"],
                "drawn": est["drawn"],
                "absent": est["absent"],
                "valid": est["valid"],
                "unresolved": est["unresolved"],
                "verified": est["verified"],
                "lower": rounded(est["lower"]),
                "upper": rounded(est["upper"]),
                "complete_lower": rounded(est["complete_lower"]),
                "complete_upper": rounded(est["complete_upper"]),
                "ht_lower": rounded(est["ht_lower"]),
                "ht_upper": rounded(est["ht_upper"]),
                "design_effect": rounded(est["design_effect"]),
                "effective_n": est["effective_n"],
                "deff_lower": rounded(est["deff_lower"]),
                "deff_upper": rounded(est["deff_upper"]),
                "decision_design_adjusted": est["decision_design_adjusted"],
                "threshold": est["threshold"],
                "confidence": est["confidence"],
                "followup_cap": est["followup_cap"],
                "decision": est["decision"],
                "decision_if_unverified_ignored": est["decision_if_unverified_ignored"],
                "absent_services": ",".join(o[0] for o in est["absent_units"]),
                "unresolved_services": ",".join(o[0] for o in est["unresolved_units"]),
            }
            for est in estimates
        ]

    def stratum_rows(self) -> list[dict]:
        rows = []
        for round_ in self.rounds:
            for org in self.orgs:
                for care in self.cares:
                    for frame in FRAMES:
                        key = (round_, org, care, frame)
                        if key not in self.design:
                            continue
                        drawn, size = self.design[key]
                        units = [
                            u
                            for u in self.domain((round_,), org, care)
                            if frame in u.frame_lines
                        ]
                        rows.append(
                            {
                                "round": round_,
                                "org": org,
                                "care": care,
                                "frame": frame,
                                "frame_lines": size,
                                "drawn_lines": drawn,
                                "services_in_frame": len(units),
                                "services_sampled": sum(
                                    1
                                    for u in units
                                    if any(d.frame == frame for d in u.random_draws)
                                ),
                                "drawn_unverified": sum(
                                    1
                                    for u in units
                                    if u.status in UNRESOLVED
                                    and any(d.frame == frame for d in u.random_draws)
                                ),
                            }
                        )
        return rows

    def summary(self) -> dict:
        estimates = self.formal_estimates()
        decisions = {(e["rounds"], e["org"], e["care"]): e for e in estimates}
        return {
            "integrity": self.checks,
            "notes": self.notes,
            "rounds": self.rounds,
            "organisations": self.orgs,
            "care_types": self.cares,
            "services_by_round": {
                r: sum(1 for u in self.units.values() if u.round == r)
                for r in self.rounds
            },
            "estimates": estimates,
            "cumulative_estimates": self.cumulative_estimates(),
            "findings": self.findings_ledger(),
            "case_corrections": self.case_corrections(),
            "notices": self.notices_ledger(decisions),
            "preserved_cases": self.preserved_cases(),
            "supplement": self.supplement_plan(),
            "coverage_gaps": self.coverage_gaps(),
            "candidate_sensitivity": self.candidate_sensitivity(),
            "shared_evidence": self.shared_evidence(),
            "strata": self.stratum_rows(),
            "reconciliation": self.reconciliation(),
            "round_ledger": self.round_ledger(),
        }


def _decide(lower: float | None, upper: float | None, threshold: float) -> str:
    if lower is not None and lower > threshold:
        return "超限"
    if upper is not None and upper < threshold:
        return "未超限"
    return "资料不足"


def fmt(value: float | None, digits: int = 3) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def rounded(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def build_report(summary: dict) -> str:
    lines = ["# 季度抽查复核报告", ""]
    lines.append(
        "本报告由 `review.py` 生成。所有数字都可以从 `out/` 的中间表追溯到原始"
        "交换表，未改写任何台账。"
    )
    lines.append("")
    lines.append("## 结论")
    lines.append("")
    exceeded = [
        est
        for est in summary["estimates"]
        if est["org"] != "区域" and est["decision"] == "超限"
    ]
    region_exceeded = [
        est
        for est in summary["estimates"]
        if est["org"] == "区域" and est["decision"] == "超限"
    ]
    if exceeded:
        names = "、".join(f"{e['rounds']} {e['org']} {e['care']}" for e in exceeded)
        lines.append(f"- 按保守界，{names} 的概率证据支持机构层面失实比例超限。")
    else:
        lines.append(
            "- 按保守界，没有任何单个机构层结论达到“超限”。现有数据不足以支持"
            "“该机构普遍漏做”的判断，只能支撑已独立核实的个案。"
        )
    if region_exceeded:
        names = "、".join(f"{e['rounds']} {e['care']}" for e in region_exceeded)
        lines.append(
            f"- 区域合计中 {names} 越过门槛，但这来自两个机构合并后的分母，"
            "不能反推成某一家机构普遍漏做；要落到机构仍需按机构层各自判断。"
        )
    near = [
        est
        for est in summary["estimates"]
        if est["org"] != "区域"
        and est["decision"] == "资料不足"
        and est["complete_lower"] is not None
        and est["threshold"] is not None
        and est["complete_lower"] > est["threshold"]
    ]
    if near:
        lines.append("")
        lines.append(
            "- 以下层最容易做错：只统计已核实对象会把它们误判为超限，"
            "按全部已抽服务的保守界则只能判“资料不足”。"
        )
        for est in sorted(near, key=lambda e: -(e["complete_lower"] or 0)):
            lines.append(
                f"  - {est['rounds']} {est['org']} {est['care']}：已抽 "
                f"{est['drawn']} 件、已核实 {est['verified']} 件（漏做 "
                f"{est['absent']}、未核查 {est['unresolved']}）；只看已核实得到 "
                f"[{fmt(est['complete_lower'])}, {fmt(est['complete_upper'])}]，"
                f"越过了门槛 {est['threshold']:.2f}；按全部已抽服务得到 "
                f"[{fmt(est['lower'])}, {fmt(est['upper'])}]，只能判“资料不足”。"
            )
    lines.append("")
    lines.append("## 一、资料与设计核对")
    lines.append("")
    lines.append(
        f"轮次：{'、'.join(summary['rounds'])}；机构："
        f"{'、'.join(summary['organisations'])}；服务类型："
        f"{'、'.join(summary['care_types'])}。"
    )
    for row in summary["reconciliation"]:
        lines.append(
            f"- {row['round']}：冻结清单 {row['frame_lines']} 行，signed 归并后 "
            f"{row['services']} 件服务；随机抽 {row['random_draws']} 行，落到 "
            f"{row['distinct_sampled_services']} 件不同服务；其中 "
            f"{row['both_frame_services']} 件在两框都有获抽机会，"
            f"{row['repeated_draws']} 件被重复抽中，"
            f"{row['draws_but_unverified']} 件抽到却未能核查，"
            f"{row['verified_services']} 件已核实，"
            f"{row['undrawn_services']} 件未抽到。"
        )
    for note in summary["notes"]:
        lines.append(f"- {note}。")
    lines.append("")
    lines.append("## 二、机构与区域的概率结论")
    lines.append("")
    lines.append(
        "口径：只在同一轮、同一服务类型内估计，按平台/纸册分层、层内不放回"
        "等概率抽取。区间用单侧精确二项界；下界把“未能核查”当作没有漏做，"
        "上界把“未能核查”当作漏做，分母为全部已抽服务。只有保守下界越过门槛"
        "才判超限，只有保守上界低于门槛才判未超限，其余一律“资料不足”。"
        "两框都有获抽机会的服务被抽中概率更高；用设计效应折算有效样本后重算，"
        "判定与保守界一致（见 `estimates.csv` 的 `design_effect` 与 "
        "`decision_design_adjusted`）。"
    )
    lines.append("")
    lines.append("| 轮次 | 机构 | 类型 | 已抽 | 已核实 | 漏做 | 未核查 | 保守区间 | 门槛 | 判定 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for est in summary["estimates"]:
        if est["org"] == "区域":
            continue
        lines.append(
            f"| {est['rounds']} | {est['org']} | {est['care']} | {est['drawn']} |"
            f" {est['verified']} | {est['absent']} | {est['unresolved']} |"
            f" [{fmt(est['lower'])}, {fmt(est['upper'])}] |"
            f" {est['threshold']:.2f} | {est['decision']} |"
        )
    lines.append("")
    lines.append("区域层（两机构合计）：")
    lines.append("")
    for est in summary["estimates"]:
        if est["org"] != "区域":
            continue
        lines.append(
            f"- {est['rounds']} {est['care']}：已抽 {est['drawn']} 件、已核实 "
            f"{est['verified']} 件（漏做 {est['absent']}、未核查 {est['unresolved']}），"
            f"保守区间 [{fmt(est['lower'])}, {fmt(est['upper'])}]，{est['decision']}。"
        )
    lines.append("")
    lines.append("## 三、解释的限制")
    lines.append("")
    for row in summary["coverage_gaps"]:
        lines.append(
            f"- {row['round']} {row['org']} {row['care']}：两框交叠 "
            f"{row['both_frames']} 件；只在一框 {row['web_only']} + {row['paper_only']} 件；"
            f"同框重复 {row['same_frame_duplicate']} 件；候选记录 "
            f"{row['candidate_pairs']} 对（未归并，若合并母体会变为 "
            f"{row['services_if_candidates_merge']} 件）；抽签外发现 "
            f"{row['unlisted_findings'] or '无'}；迟到归并 "
            f"{row['late_union_findings'] or '无'}。"
        )
    lines.append("")
    lines.append(
        "候选记录只在敏感性表里试算，不作正式结论；补录服务没有进入过去的抽签"
        "母体，因此不改变上述概率区间，只另报覆盖缺口。"
    )
    lines.append("")
    lines.append("## 四、独立性更正的影响")
    lines.append("")
    conflicts = [f for f in summary["findings"] if f["kind"] == "conflict"]
    if not conflicts:
        lines.append("- 本轮资料没有冲突更正。")
    for finding in conflicts:
        affected = [e for e in finding["affected_evidence"].split(",") if e]
        lines.append(
            f"- {finding['finding']}（{finding['round']} {finding['org']} "
            f"{finding['care']}，查验员 {finding['inspector']}）："
            f"{finding['effect']}。受影响凭证：{'、'.join(affected)}。"
        )
        if finding["strata_beyond_record"]:
            lines.append(
                f"  - 登记时只记 {finding['org']} {finding['care']}，但受影响凭证横跨 "
                f"{len(finding['affected_strata'].split(';'))} 个层"
                f"（{'、'.join(finding['affected_strata'].split(';'))}）："
                "该查验员当轮凭证跨机构、跨类型，机构层结论要逐层重算，"
                "不能只改登记的那一层。"
            )
        if finding["withdrawn_absent"]:
            lines.append(
                f"  - 被撤回的漏做个案："
                f"{'、'.join(finding['withdrawn_absent'].split(','))}；"
                "这些结论在重算前不能作为机构整改依据，但已送达的个案通知"
                "仍按原回执流程处理，除非另有独立证据。"
            )
    shared = summary["shared_evidence"]
    hit = [row for row in shared if row["contested_by"]]
    if hit:
        lines.append("")
        lines.append("同一证据包被两框共用，一次更正会同时影响两侧：")
        lines.append("")
        for row in hit:
            lines.append(
                f"- {row['evidence']}（{row['round']}，查验员 {row['inspector']}，"
                f"原结论 {row['outcome']}）：用于 {'、'.join(row['frames'].split(','))} "
                f"两框的 {'、'.join(row['lines'].split(','))}；"
                f"因 {row['contested_by']} 更正，两侧一并按 "
                f"{row['effective_outcome']} 计。"
            )
    others = [row for row in shared if not row["contested_by"]]
    if others:
        lines.append("")
        lines.append(
            f"另有 {len(others)} 份证据包也被两框共用但未受更正波及"
            f"（{'、'.join(row['evidence'] for row in others)}），"
            "它们只影响获抽概率的计算，不改变结论。"
        )
    lines.append("")
    lines.append("## 五、通知与个案")
    lines.append("")
    for row in summary["notices"]:
        lines.append(
            f"- {row['notice']}（{row['scope']}，{row['org']} {row['care']}）："
            f"{row['closure']}。依据：{row['basis']}。"
        )
    lines.append("")
    lines.append("## 六、补查建议")
    lines.append("")
    for row in summary["supplement"]:
        if row["need_all_absent"] == -1:
            absent_text = "即使补查全为漏做，也无法越过门槛（需要更大样本）"
        elif row["need_all_absent"] > row["scope_high"]:
            absent_text = (
                f"若补查全为漏做，需再核 {row['need_all_absent']} 件才越过门槛，"
                f"超出当前范围上限 {row['scope_high']} 件"
            )
        else:
            absent_text = (
                f"若补查全为漏做，再核 {row['need_all_absent']} 件可越过门槛"
            )
        if row["need_all_valid"] == -1:
            clear_text = (
                "即使补查全为完成，也无法判未超限——这一步只能单向确认漏做，"
                "不能反过来洗清机构"
            )
        elif row["need_all_valid"] > row["scope_high"]:
            clear_text = (
                f"若全为完成，需再核 {row['need_all_valid']} 件才判未超限，"
                f"远超当前范围，实际等于洗不清"
            )
        else:
            clear_text = (
                f"若全为完成，再核 {row['need_all_valid']} 件可判未超限"
            )
        pool_note = row["pool_kind"]
        if row["excluded_revisit_services"]:
            pool_note += (
                f"（已排除 {row['excluded_revisit_services']} 件已发复访任务）"
            )
        lines.append(
            f"- {row['round']} {row['org']} {row['care']}：{row['mode']}；"
            f"可查对象为{pool_note}，共 {row['eligible_pool']} 件，建议范围 "
            f"{row['scope_low']}–{row['scope_high']} 件（政策上限 {row['cap']}）。"
            f"{absent_text}；{clear_text}。"
            + (
                "按现有上限，两个方向都可得出结论。"
                if row["can_exceed"] and row["can_clear"]
                else "按现有上限，只可能确认超限，或仍判资料不足；要洗清机构需另行报批更大样本。"
                if row["can_exceed"]
                else "按现有上限，补查不足以改变判定，需报请扩大范围。"
            )
        )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="季度抽查复核")
    parser.add_argument("--out", type=Path, default=OUT, help="输出目录")
    parser.add_argument("--check", action="store_true", help="只做资料一致性检查")
    parser.add_argument(
        "--table",
        choices=[
            "units",
            "estimates",
            "cumulative_estimates",
            "findings",
            "case_corrections",
            "notices",
            "preserved_cases",
            "supplement",
            "coverage_gaps",
            "candidate_sensitivity",
            "shared_evidence",
            "strata",
            "reconciliation",
            "round_ledger",
        ],
        help="只打印某个中间表",
    )
    options = parser.parse_args()

    review = Review()
    if options.check:
        if review.checks:
            print("\n".join(review.checks))
            raise SystemExit(1)
        print("资料一致性检查通过")
        return

    summary = review.summary()
    if options.table:
        print(json.dumps(summary[options.table], ensure_ascii=False, indent=2, default=str))
        return

    if review.checks:
        print("资料一致性检查发现问题：")
        print("\n".join(review.checks))
        raise SystemExit(1)

    options.out.mkdir(parents=True, exist_ok=True)
    tables = {
        "units": review.unit_rows(),
        "estimates": review.estimate_rows(summary["estimates"]),
        "cumulative_estimates": review.estimate_rows(summary["cumulative_estimates"]),
        "findings": summary["findings"],
        "case_corrections": summary["case_corrections"],
        "notices": summary["notices"],
        "preserved_cases": summary["preserved_cases"],
        "supplement": summary["supplement"],
        "coverage_gaps": summary["coverage_gaps"],
        "candidate_sensitivity": summary["candidate_sensitivity"],
        "shared_evidence": summary["shared_evidence"],
        "strata": summary["strata"],
        "reconciliation": summary["reconciliation"],
        "round_ledger": summary["round_ledger"],
    }
    for name, rows in tables.items():
        write_csv(options.out / f"{name}.csv", rows)
    (options.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (options.out / "report.md").write_text(build_report(summary), encoding="utf-8")

    print("轮次 机构 类型   已抽 已核实 漏做 未核查  下界   上界   判定")
    for est in summary["estimates"]:
        if est["org"] == "区域":
            continue
        print(
            f"{est['rounds']} {est['org']} {est['care']:<5} "
            f"{est['drawn']:>3}  {est['verified']:>4}  {est['absent']:>3}  "
            f"{est['unresolved']:>4}  "
            f"{fmt(est['lower'])}  {fmt(est['upper'])}  {est['decision']}"
        )
    print()
    print("通知关闭口径：")
    for row in summary["notices"]:
        print(f"  {row['notice']} {row['scope']} {row['org']} {row['care']} -> {row['closure']}")
    print()
    print(f"明细已写入 {options.out}")


if __name__ == "__main__":
    main()
