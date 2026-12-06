"""教学模拟台验收：正式报告→可开路段映射→排路→演习编号回查。

覆盖题面规则
------------
- 航程依据与轨道状态是两个独立来源，各做一次单独变更并分别验证；
- 坏轨即使在报告航程内也不放行，停用即刻生效，不从缓存偷拿停用轨道；
- 线路连续、走完全部合同节点并回库才算完成；同公里不等于同一站；
- 内线短线回库与外线观测（占当天唯一转台）二选一即可完成本堂；
- 转台占用互斥，进阶课冲突进候补，本堂结束释放后才能并入开放计划；
- 已完成演习按编号永久可回看，后续变更不改写历史站点序列。
"""

from __future__ import annotations

import os
import tempfile
import unittest

from carbonchain import (
    DRILL_COMPLETED,
    DRILL_RUNNING,
    TRACK_CLOSED,
    TRACK_OPEN,
    TeachingSimulator,
)
from carbonchain.bootstrap import (
    SIM_DAY_CORRECTED,
    SIM_DAY_FULL,
    SIM_DEPOT,
    SIM_FLIGHT,
    SIM_INN,
    SIM_JCT,
    SIM_OBS,
    SIM_ST_A,
    SIM_ST_B,
    SIM_TURNTABLE,
    build_simulator_demo,
)
from carbonchain.simulator import (
    NO_CONTINUOUS_ROUTE,
    NO_VOYAGE_BASIS,
    REQUIRED_NODE_MISSING,
    ROUTE_USES_CLOSED_TRACK,
    TURNTABLE_OCCUPIED,
    ClassroomContract,
    PlannedRoute,
    TrackRegistry,
    TurntableWaitEntry,
)

SHORT_NODES = [SIM_DEPOT, SIM_ST_A, SIM_ST_B, SIM_JCT, SIM_INN]
OUTER_NODES = [SIM_DEPOT, SIM_ST_A, SIM_ST_B, SIM_JCT, SIM_OBS, SIM_INN]


class SimulatorScenario(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "sim")
        self.ids = build_simulator_demo(self.dir)
        self.sim = TeachingSimulator(self.dir, SIM_FLIGHT)

    def tearDown(self):
        self.tmp.cleanup()

    def _short_contract(self, day=SIM_DAY_CORRECTED, cid="C-SHORT"):
        return ClassroomContract(cid, day, tuple(SHORT_NODES))

    def _outer_contract(self, day=SIM_DAY_CORRECTED, cid="C-OUTER"):
        return ClassroomContract(cid, day, tuple(OUTER_NODES),
                                 observation=True)

    def _complete(self, drill):
        stations = drill.route.stations
        return self.sim.complete_drill(drill.drill_id, stations)

    # ------------------------------------------------ 航程依据：报告版本族
    def test_voyage_basis_tracks_report_family_correction(self):
        # 来源二（航程依据）的单独变更：报告族从 100 更正到 80
        full = self.sim.voyage_basis(SIM_DAY_FULL)
        corrected = self.sim.voyage_basis(SIM_DAY_CORRECTED)
        self.assertEqual(full.covered_range, (0, 100))
        self.assertEqual(full.report_id, self.ids["report_full"])
        self.assertEqual(corrected.covered_range, (0, 80))
        self.assertEqual(corrected.report_id, self.ids["report_short"])

    def test_no_report_means_no_open_segment(self):
        basis = self.sim.voyage_basis("2026-01-10")  # 首份报告 1/21 才出
        self.assertIsNone(basis)
        self.assertEqual(self.sim.open_segments("2026-01-10"), ())
        outcome = self.sim.open_drill(
            self._short_contract(day="2026-01-10"), "C-EARLY")
        self.assertEqual(outcome[0], NO_VOYAGE_BASIS)

    def test_open_segments_apply_both_gates(self):
        # 更正日：T-05（80-100）离开航程；T-10 是坏轨，两段都不在可开映射
        open_ids = {s.track_id for s in
                    self.sim.open_segments(SIM_DAY_CORRECTED)}
        self.assertNotIn("T-05", open_ids)
        self.assertNotIn("T-10", open_ids)
        # 全程凭证日 T-05 可开，但坏轨 T-10 仍被独立状态来源挡住
        full_ids = {s.track_id for s in
                    self.sim.open_segments(SIM_DAY_FULL)}
        self.assertIn("T-05", full_ids)
        self.assertNotIn("T-10", full_ids)

    # ------------------------------------------------ 轨道状态来源的单独变更
    def test_track_status_order_closes_track_without_caching(self):
        before = {s.track_id for s in
                  self.sim.open_segments(SIM_DAY_CORRECTED)}
        self.assertIn("T-06", before)
        # 来源一（轨道状态）的一次单独变更：T-06 停用
        self.sim.tracks.record_status_order(
            track_id="T-06", status=TRACK_CLOSED,
            effective_from=SIM_DAY_CORRECTED, reason="rail-broken")
        # 同一实例重新查也立即生效：没有缓存快照可偷
        after = {s.track_id for s in
                 self.sim.open_segments(SIM_DAY_CORRECTED)}
        self.assertNotIn("T-06", after)
        # 重新打开一个模拟台进程读盘，停用仍然成立
        reopened = TeachingSimulator(self.dir, SIM_FLIGHT)
        reopened_ids = {s.track_id for s in
                        reopened.open_segments(SIM_DAY_CORRECTED)}
        self.assertNotIn("T-06", reopened_ids)

    def test_status_orders_are_append_only_and_day_scoped(self):
        reg = TrackRegistry(os.path.join(self.dir, "simulator",
                                         "track_registry.json"))
        reg.record_status_order(track_id="T-06", status=TRACK_CLOSED,
                                effective_from="2026-02-10",
                                reason="inspection")
        # 变更生效日之前仍是登记时的活动状态
        self.assertEqual(reg.status_on("T-06", SIM_DAY_CORRECTED),
                         TRACK_OPEN)
        self.assertEqual(reg.status_on("T-06", "2026-02-10"),
                         TRACK_CLOSED)
        # 恢复是再追加一条，不覆盖旧登记
        reg.record_status_order(track_id="T-06", status=TRACK_OPEN,
                                effective_from="2026-02-12",
                                reason="repair-done")
        self.assertEqual(reg.status_on("T-06", "2026-02-12"),
                         TRACK_OPEN)

    # ------------------------------------------------ 排路：连续 + 全部节点
    def test_inner_short_line_completes_return_to_depot(self):
        planned = self.sim.plan_route(self._short_contract())
        self.assertIsInstance(planned, PlannedRoute)
        self.assertTrue(planned.inner_line)
        self.assertIsNone(planned.uses_turntable)
        self.assertEqual(planned.stations[0], SIM_DEPOT)
        self.assertEqual(planned.stations[-1], SIM_DEPOT)
        for node in SHORT_NODES:
            self.assertIn(node, planned.stations)

    def test_same_kilometres_is_not_same_station(self):
        # INN 与 OBS 同在 78km：只走内线不经过 OBS，同公里不抵站
        planned = self.sim.plan_route(self._short_contract())
        self.assertNotIn(SIM_OBS, planned.stations)
        self.assertIn(SIM_INN, planned.stations)
        outer = self.sim.plan_route(self._outer_contract())
        self.assertIn(SIM_OBS, outer.stations)
        self.assertIn(SIM_INN, outer.stations)

    def test_main_line_middle_gone_blocks_full_main_route(self):
        # 更正后 T-05（80-100 的主线中段）离开当日凭证：可开映射里
        # 不再有任何覆盖 80-100 的轨道，主线全程演示在当日无法开
        corrected_ids = {s.track_id for s in
                         self.sim.open_segments(SIM_DAY_CORRECTED)}
        self.assertNotIn("T-05", corrected_ids)
        self.assertTrue(all(s.end_km <= 80 for s in
                            self.sim.open_segments(SIM_DAY_CORRECTED)))
        # 凭证齐全日 T-05 由航程依据放行（轨道状态来源从未动过它）
        full_ids = {s.track_id for s in
                    self.sim.open_segments(SIM_DAY_FULL)}
        self.assertIn("T-05", full_ids)
        # 同一主线合同在全程凭证日可以排出连续回库线
        planned_full = self.sim.plan_route(ClassroomContract(
            "C-MAIN-100", SIM_DAY_FULL,
            (SIM_DEPOT, SIM_ST_A, SIM_ST_B, SIM_JCT, "ST-END")))
        self.assertIsInstance(planned_full, PlannedRoute)
        self.assertEqual(planned_full.stations[-1], SIM_DEPOT)

    def test_broken_track_never_routable_even_under_full_basis(self):
        # 坏轨 T-10 即使在 0-100 航程日也不可用于任何排路
        contract = ClassroomContract(
            "C-BAD", SIM_DAY_FULL,
            (SIM_DEPOT, SIM_ST_A, SIM_ST_B, SIM_JCT, SIM_INN))
        planned = self.sim.plan_route(contract)
        self.assertNotIn("T-10", planned.track_ids)

    # ------------------------------------------------ 演习开行/完成/回查
    def test_running_then_completed_drill_records_actual_stations(self):
        running = self.sim.open_drill(self._short_contract(), "COURSE-S")
        self.assertEqual(running.status, DRILL_RUNNING)
        self.assertEqual(running.visited_nodes, ())
        completed = self._complete(running)
        self.assertEqual(completed.status, DRILL_COMPLETED)
        # 演习编号能查到确实走完的站点，终点是回库 DEPOT
        review = self.sim.review_drill(completed.drill_id)
        self.assertEqual(review["status"], DRILL_COMPLETED)
        self.assertEqual(review["visited_nodes"],
                         list(completed.route.stations))
        self.assertEqual(review["visited_nodes"][-1], SIM_DEPOT)
        for node in SHORT_NODES:
            self.assertIn(node, review["visited_nodes"])

    def test_complete_rechecks_live_track_status_not_cache(self):
        drill = self.sim.open_drill(self._short_contract(), "COURSE-S")
        used = drill.route.track_ids
        # 开行后把其中一段实际走过的轨道停用，完成必须按最新状态拒绝
        self.sim.tracks.record_status_order(
            track_id=used[0], status=TRACK_CLOSED,
            effective_from=SIM_DAY_CORRECTED, reason="fault-found")
        outcome = self.sim.complete_drill(drill.drill_id,
                                          drill.route.stations)
        self.assertEqual(outcome[0], ROUTE_USES_CLOSED_TRACK)

    def test_completion_requires_every_contract_node(self):
        drill = self.sim.open_drill(self._short_contract(), "COURSE-S")
        # 少走一站（跳过 INN）不能算完成，即使总公里数能凑出来
        shortcut = tuple(s for s in drill.route.stations if s != SIM_INN)
        outcome = self.sim.complete_drill(drill.drill_id, shortcut)
        self.assertEqual(outcome[0], REQUIRED_NODE_MISSING)

    # ------------------------------------------------ 外线 + 唯一转台
    def test_outer_line_reserves_unique_turntable_for_class(self):
        drill = self.sim.open_drill(self._outer_contract(), "COURSE-O")
        self.assertEqual(drill.status, DRILL_RUNNING)
        self.assertFalse(drill.route.inner_line)
        self.assertEqual(drill.route.uses_turntable, SIM_JCT)
        self.assertEqual(drill.turntable_reservation["turntable_id"],
                         SIM_TURNTABLE)
        self.assertEqual(drill.turntable_reservation["occupies_to"],
                         SIM_DAY_CORRECTED)
        completed = self._complete(drill)
        self.assertEqual(completed.status, DRILL_COMPLETED)
        self.assertIn(SIM_OBS, completed.visited_nodes)

    def test_advance_course_cannot_double_book_turntable(self):
        first = self.sim.open_drill(self._outer_contract(), "COURSE-O")
        self.assertEqual(first.status, DRILL_RUNNING)
        # 进阶课同日也要这座转台：不能双开，进候补
        advance = self.sim.open_drill(
            self._outer_contract(cid="C-ADVANCE"), "COURSE-ADV")
        self.assertEqual(advance[0], TURNTABLE_OCCUPIED)
        waitlist = self.sim.turntables.waitlist()
        self.assertEqual(len(waitlist), 1)
        self.assertIsInstance(waitlist[0], TurntableWaitEntry)
        self.assertEqual(waitlist[0].course_id, "COURSE-ADV")

    def test_waitlist_merges_only_after_turntable_released(self):
        self.sim.open_drill(self._outer_contract(), "COURSE-O")
        self.sim.open_drill(
            self._outer_contract(cid="C-ADVANCE"), "COURSE-ADV")
        # 本堂结束前候补不能并入
        self.assertEqual(
            self.sim.open_drill(
                self._outer_contract(cid="C-ADVANCE-2"), "COURSE-ADV")[0],
            TURNTABLE_OCCUPIED)
        promoted = self.sim.close_class("COURSE-O")
        self.assertEqual([w.course_id for w in promoted], ["COURSE-ADV"])
        # 释放后候补课程才并入实际开放计划
        merged = self.sim.open_waitlisted_course(
            self._outer_contract(cid="C-ADVANCE"), "COURSE-ADV")
        self.assertEqual(merged.status, DRILL_RUNNING)
        self.assertEqual(merged.turntable_reservation["turntable_id"],
                         SIM_TURNTABLE)

    # ------------------------------------------------ 历史不被改写
    def test_completed_drill_remains_reviewable_after_changes(self):
        # 全程凭证日完成的主线/回库演习
        drill = self.sim.open_drill(
            ClassroomContract("C-HIST", SIM_DAY_FULL, tuple(SHORT_NODES)),
            "COURSE-HIST")
        completed = self._complete(drill)
        original = list(completed.route.stations)
        # 之后报告更正（航程依据变更）+ 轨道停用，历史演习仍按原编号回看
        self.sim.tracks.record_status_order(
            track_id="T-03", status=TRACK_CLOSED,
            effective_from=SIM_DAY_CORRECTED, reason="later-fault")
        review = self.sim.review_drill(completed.drill_id)
        self.assertEqual(review["visited_nodes"], original)
        self.assertEqual(review["basis_report_id"],
                         self.ids["report_full"])

    # ------------------------------------------------ 端到端：两类变更 + 两条下一条请求
    def test_end_to_end_two_changes_and_next_demo_requests(self):
        # 往期已完成的演习（1/21，全程凭证），本堂不重走
        past = self.sim.open_drill(
            ClassroomContract("C-PAST", SIM_DAY_FULL, tuple(SHORT_NODES)),
            "COURSE-PAST")
        past_done = self._complete(past)
        self.assertEqual(past_done.status, DRILL_COMPLETED)

        # 变更一（航程依据）：2/5 报告族更正为 80，主线中段 T-05 出局
        basis = self.sim.voyage_basis(SIM_DAY_CORRECTED)
        self.assertEqual(basis.covered_range, (0, 80))

        # 正在开行的一趟（内线短线思路），随后走完回库
        running = self.sim.open_drill(
            self._short_contract(cid="C-RUN"), "COURSE-RUN")
        self.assertEqual(running.status, DRILL_RUNNING)
        done = self._complete(running)
        self.assertEqual(done.status, DRILL_COMPLETED)

        # 一趟已完成后的下一条演示请求：先停用内线回库轨道（变更二，轨道状态）
        self.sim.tracks.record_status_order(
            track_id="T-06", status=TRACK_CLOSED,
            effective_from=SIM_DAY_CORRECTED, reason="rail-broken")
        self.sim.tracks.record_status_order(
            track_id="T-07", status=TRACK_CLOSED,
            effective_from=SIM_DAY_CORRECTED, reason="rail-broken")
        # 内线不再连续：短线请求被拒
        self.assertEqual(
            self.sim.plan_route(self._short_contract(cid="C-NEXT"))[0],
            NO_CONTINUOUS_ROUTE)
        # 外线仍合规（经 OBS 观测站），下一条演示走外线并占转台
        outer = self.sim.open_drill(
            self._outer_contract(cid="C-NEXT-OUTER"), "COURSE-NEXT")
        self.assertEqual(outer.status, DRILL_RUNNING)
        self.assertIn(SIM_OBS, outer.route.stations)
        self.assertEqual(outer.route.uses_turntable, SIM_JCT)
        outer_done = self._complete(outer)
        self.assertEqual(outer_done.visited_nodes[-1], SIM_DEPOT)

        # 正在开行期间的下一条演示请求：转台未释放，进阶课只能候补
        blocked = self.sim.open_drill(
            self._outer_contract(cid="C-LATER"), "COURSE-LATER")
        self.assertEqual(blocked[0], TURNTABLE_OCCUPIED)
        # 本堂结束释放后，后一课才能开
        promoted = self.sim.close_class("COURSE-NEXT")
        self.assertEqual([w.course_id for w in promoted],
                         ["COURSE-LATER"])
        later = self.sim.open_waitlisted_course(
            self._outer_contract(cid="C-LATER"), "COURSE-LATER")
        self.assertEqual(later.status, DRILL_RUNNING)

        # 复核所选路线：实际经过、终点、后一课可开性、历史可回看
        self.assertEqual(
            self.sim.review_drill(outer.drill_id)["visited_nodes"],
            list(outer.route.stations))
        self.assertEqual(
            self.sim.review_drill(past_done.drill_id)["status"],
            DRILL_COMPLETED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
