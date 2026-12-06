"""两个可实际运行的业务入口。

入口一（批外客户递合并请求，收到新报告或按原编号回查延办）::

    python -m carbonchain.cli request --store <工作区> --flight <航班> \\
        --airport <机场账户> --date <出证日> --mode trustee|witness

入口二（按原编号回查；机场拿站级公开视图，审计/受托持授权看明细）::

    python -m carbonchain.cli query --store <工作区> --ref <RQ-/RPT-编号> \\
        --requester <主体> [--detail] [--on-day <日期>]
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from .authority import DEFERRED, ISSUED, Certifier, Deferral, Issuance
from .bootstrap import (
    build_calculation_demo,
    build_disclosure_demo,
    build_simulator_demo,
)
from .simulator import (
    TRACK_CLOSED,
    TRACK_OPEN,
    ClassroomContract,
    TeachingSimulator,
)
from .station import TRUSTEE_MODE, WITNESS_MODE


def _cmd_init(args: argparse.Namespace) -> int:
    if args.demo == "calc":
        ids = build_calculation_demo(args.store)
    elif args.demo == "disclosure":
        ids = build_disclosure_demo(args.store)
    else:
        ids = build_simulator_demo(args.store)
    print(json.dumps({"store": args.store, "demo": args.demo,
                      "piece_ids": {k: v for k, v in ids.items()
                                    if isinstance(v, str)}},
                     ensure_ascii=False, indent=2))
    return 0


def _cmd_request(args: argparse.Namespace) -> int:
    certifier = Certifier(args.store)
    witnesses = (certifier.registry.witnesses_for(args.flight, args.date)
                 if args.mode == WITNESS_MODE else None)
    outcome = certifier.submit_merge(
        flight=args.flight, airport_id=args.airport,
        request_date=args.date, mode=args.mode, witnesses=witnesses)
    if isinstance(outcome, Deferral):
        payload = {"outcome": DEFERRED, **asdict(outcome)}
    else:
        assert isinstance(outcome, Issuance)
        payload = {"outcome": ISSUED, "report": asdict(outcome)}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["outcome"] == ISSUED else 2


def _cmd_query(args: argparse.Namespace) -> int:
    certifier = Certifier(args.store)
    try:
        result = certifier.query(
            args.ref, requester=args.requester,
            detail=args.detail, on_day=args.on_day)
    except KeyError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 3
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


# ------------------------------------------------------------ 教学模拟台入口
def _sim(args: argparse.Namespace) -> TeachingSimulator:
    return TeachingSimulator(args.store, args.flight)


def _cmd_sim_segments(args: argparse.Namespace) -> int:
    sim = _sim(args)
    basis = sim.voyage_basis(args.date)
    segments = sim.open_segments(args.date)
    print(json.dumps({
        "date": args.date,
        "voyage_basis": None if basis is None else asdict(basis),
        "open_segments": [asdict(s) for s in segments],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_sim_track_order(args: argparse.Namespace) -> int:
    # 轨道状态来源的一次单独变更（停用=坏轨/维修，启用=恢复登记）
    sim = _sim(args)
    order = sim.tracks.record_status_order(
        track_id=args.track,
        status=TRACK_CLOSED if args.close else TRACK_OPEN,
        effective_from=args.date, reason=args.reason)
    print(json.dumps(asdict(order), ensure_ascii=False, indent=2))
    return 0


def _cmd_sim_open(args: argparse.Namespace) -> int:
    sim = _sim(args)
    contract = ClassroomContract(
        contract_id=args.contract, class_date=args.date,
        required_nodes=tuple(args.nodes), observation=args.observation)
    outcome = sim.open_drill(contract, course_id=args.course)
    if isinstance(outcome, tuple):
        print(json.dumps({"outcome": "rejected", "reason": outcome[0],
                          "detail": outcome[1]}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({"outcome": "running", **asdict(outcome)},
                     ensure_ascii=False, indent=2))
    return 0


def _cmd_sim_complete(args: argparse.Namespace) -> int:
    sim = _sim(args)
    outcome = sim.complete_drill(args.drill, tuple(args.nodes))
    if isinstance(outcome, tuple):
        print(json.dumps({"outcome": "rejected", "reason": outcome[0],
                          "detail": outcome[1]}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({"outcome": "completed", **asdict(outcome)},
                     ensure_ascii=False, indent=2))
    return 0


def _cmd_sim_review(args: argparse.Namespace) -> int:
    sim = _sim(args)
    try:
        print(json.dumps(sim.review_drill(args.drill),
                         ensure_ascii=False, indent=2))
    except KeyError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 3
    return 0


def _cmd_sim_close_class(args: argparse.Namespace) -> int:
    sim = _sim(args)
    promoted = sim.close_class(args.course)
    print(json.dumps({
        "course": args.course,
        "promoted_waitlist": [asdict(w) for w in promoted],
        "still_waiting": [asdict(w) for w in sim.turntables.waitlist()],
    }, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="carbonchain",
        description="虚构交通链碳排里程归集与出证（两个业务入口）")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="从零造一个演示工作区（固定小区块源）")
    init.add_argument("--store", required=True, help="工作区目录")
    init.add_argument("--demo", required=True,
                      choices=["calc", "disclosure", "sim"])
    init.set_defaults(func=_cmd_init)

    req = sub.add_parser("request", help="入口一：递交合并请求")
    req.add_argument("--store", required=True, help="工作区目录")
    req.add_argument("--flight", required=True)
    req.add_argument("--airport", required=True)
    req.add_argument("--date", required=True, help="出证日 YYYY-MM-DD")
    req.add_argument("--mode", required=True,
                     choices=[TRUSTEE_MODE, WITNESS_MODE])
    req.set_defaults(func=_cmd_request)

    qry = sub.add_parser("query", help="入口二：按原编号回查")
    qry.add_argument("--store", required=True, help="工作区目录")
    qry.add_argument("--ref", required=True, help="RQ-xxxx 或 RPT-xxxx-xxx")
    qry.add_argument("--requester", required=True,
                     help="查询主体（机场账户/审计人/受托席/承运商）")
    qry.add_argument("--detail", action="store_true",
                     help="请求分段来历（按查询日重新验权）")
    qry.add_argument("--on-day", default=None,
                     help="验权日期 YYYY-MM-DD，默认系统当天")
    qry.set_defaults(func=_cmd_query)

    # ------------------------------------------------------- 教学模拟台子命令
    def add_sim(p: argparse.ArgumentParser) -> None:
        p.add_argument("--store", required=True, help="工作区目录")
        p.add_argument("--flight", default="CAX-7788", help="教学航班")

    seg = sub.add_parser("sim-segments",
                         help="查当日航程依据与实际可开模型路段映射")
    add_sim(seg)
    seg.add_argument("--date", required=True)
    seg.set_defaults(func=_cmd_sim_segments)

    order = sub.add_parser("sim-track-order",
                           help="轨道状态来源的一次单独变更（停用/恢复）")
    add_sim(order)
    order.add_argument("--track", required=True)
    order.add_argument("--date", required=True, help="生效日 YYYY-MM-DD")
    order.add_argument("--close", action="store_true", help="停用（坏轨）")
    order.add_argument("--reason", default="track-status-order")
    order.set_defaults(func=_cmd_sim_track_order)

    openp = sub.add_parser("sim-open", help="按课堂合同开一堂演习")
    add_sim(openp)
    openp.add_argument("--course", required=True, help="课程编号")
    openp.add_argument("--contract", required=True, help="课堂合同编号")
    openp.add_argument("--date", required=True)
    openp.add_argument("--nodes", nargs="+", required=True,
                       help="合同要求走完全部的站点 ID")
    openp.add_argument("--observation", action="store_true",
                       help="外线观测课（必须用转台）")
    openp.set_defaults(func=_cmd_sim_open)

    comp = sub.add_parser("sim-complete", help="登记演习走完回库")
    add_sim(comp)
    comp.add_argument("--drill", required=True)
    comp.add_argument("--nodes", nargs="+", required=True,
                      help="实际走完的站点序列")
    comp.set_defaults(func=_cmd_sim_complete)

    rev = sub.add_parser("sim-review", help="按演习编号回查走完的站点")
    add_sim(rev)
    rev.add_argument("--drill", required=True)
    rev.set_defaults(func=_cmd_sim_review)

    closec = sub.add_parser("sim-close-class",
                            help="本堂结束释放转台，列出可并入的候补课")
    add_sim(closec)
    closec.add_argument("--course", required=True)
    closec.set_defaults(func=_cmd_sim_close_class)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
