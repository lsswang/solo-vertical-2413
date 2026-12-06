"""机场教学模型：从正式报告到桌面滑轨模拟台的通路。

两个相互独立的门控来源
----------------------
1. 航程依据（来自正式报告版本族）：模拟台只读出证方已发布、且在上课日
   当天最新的报告，取其公开视图的覆盖范围 ``covered_range``。报告更正后
   覆盖范围缩水，模拟台能开的路段立即缩水；没有在效报告就一段也不能开。
2. 轨道状态来源（模拟台独立登记）：每条轨道有自身的活动/停用状态，
   停用（含坏轨）登记只追加不覆盖。坏轨道即使落在报告航程内也不能通行。
   任何一次开线/排路都重新读盘解析，绝不拿内存或缓存里已停用的轨道。

完成判定
--------
线路必须在活动且在航程内的轨道上连续可走，从起点走到 DEPOT 回库，
并经过合同要求的**全部节点**才算完成。节点按站点 ID 判定——同公里数
的两个不同站（如内线 INN 与外线 OBS 同在 78km）不是同一站，
“能走相同公里数”不视为经过该站。

转台与候补
----------
外线观测演习需要占用当天唯一一座转台到本堂结束；占用期间进阶课对同一
转台的申请只能进候补，场地绝不把同一占用同时交给两课。转台随本堂结束
释放后，候补课程才允许并入实际开放计划。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from typing import Optional

from .authority import Certifier

SIM_SUBDIR = "simulator"
TRACK_REGISTRY_FILE = "track_registry.json"
TURNTABLE_FILE = "turntables.json"
DRILL_DIR = "drills"

# 轨道状态
TRACK_OPEN = "open"        # 活动可通行
TRACK_CLOSED = "closed"    # 停用（含坏轨），登记只追加

# 演习状态
DRILL_RUNNING = "running"
DRILL_COMPLETED = "completed"

# 排路/开课失败原因
NO_VOYAGE_BASIS = "no-effective-voyage-basis"
NO_CONTINUOUS_ROUTE = "no-continuous-route"
TURNTABLE_OCCUPIED = "turntable-occupied"
REQUIRED_NODE_MISSING = "required-node-missing"
ROUTE_ENDS_NOT_AT_DEPOT = "route-ends-not-at-depot"
ROUTE_USES_CLOSED_TRACK = "route-uses-closed-track"
ROUTE_OUTSIDE_VOYAGE = "route-outside-voyage-basis"
UNKNOWN_TRACK = "unknown-track"

DEPOT = "DEPOT"


class SimulationError(RuntimeError):
    """模拟台登记/排路的硬性错误（如引用了未登记的轨道）。"""


# ------------------------------------------------------------------ 轨道登记
@dataclass(frozen=True, slots=True)
class Track:
    """一条桌面滑轨：连接两个站点，附里程坐标与独立活动状态。"""

    track_id: str
    endpoint_a: str
    endpoint_b: str
    start_km: int
    end_km: int
    initial_status: str = TRACK_OPEN


@dataclass(frozen=True, slots=True)
class TrackStatusOrder:
    """轨道状态的一次单独变更（只追加，不覆盖旧登记）。"""

    seq: int
    track_id: str
    status: str
    effective_from: str
    reason: str


@dataclass(frozen=True, slots=True)
class OpenSegment:
    """一条当前实际可开的模型路段（航程依据与轨道状态双门控都通过）。"""

    track_id: str
    endpoint_a: str
    endpoint_b: str
    start_km: int
    end_km: int
    status: str
    in_voyage: bool


class TrackRegistry:
    """模拟台独立登记的轨道连接与状态变更；每次查询都从磁盘重新解析。"""

    def __init__(self, path: str):
        self.path = path

    # ------------------------------------------------------------ 建/存/读
    @classmethod
    def create(cls, path: str, tracks: list[Track]) -> "TrackRegistry":
        reg = cls(path)
        payload = {
            "tracks": [asdict(t) for t in tracks],
            "status_orders": [],
        }
        reg._write(payload)
        return reg

    def _load(self) -> dict:
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def _write(self, payload: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    def all_tracks(self) -> tuple[Track, ...]:
        raw = self._load()
        return tuple(Track(**t) for t in raw["tracks"])

    # ------------------------------------------------------------ 状态变更（来源一的独立变更）
    def record_status_order(self, *, track_id: str, status: str,
                            effective_from: str, reason: str) -> TrackStatusOrder:
        """对轨道状态来源做一次单独变更；坏轨/停用均以此追加登记。"""
        if status not in (TRACK_OPEN, TRACK_CLOSED):
            raise ValueError(f"未知轨道状态: {status}")
        payload = self._load()
        if not any(t["track_id"] == track_id for t in payload["tracks"]):
            raise SimulationError(f"轨道 {track_id} 未登记")
        order = TrackStatusOrder(
            seq=len(payload["status_orders"]) + 1, track_id=track_id,
            status=status, effective_from=effective_from, reason=reason)
        payload["status_orders"].append(asdict(order))
        self._write(payload)
        return order

    def status_on(self, track_id: str, on_day: str) -> str:
        """按变更生效日解析当日状态；无变更则回落登记时的初始状态。"""
        payload = self._load()
        initial = next((t["initial_status"] for t in payload["tracks"]
                        if t["track_id"] == track_id), None)
        if initial is None:
            raise SimulationError(f"轨道 {track_id} 未登记")
        status = initial
        for order in sorted(payload["status_orders"], key=lambda o: o["seq"]):
            if order["track_id"] == track_id \
                    and order["effective_from"] <= on_day:
                status = order["status"]
        return status

    def open_segments(self, basis: "VoyageBasis", on_day: str
                      ) -> tuple[OpenSegment, ...]:
        """双门控：活动状态（独立来源）且里程落在当日航程依据内。

        每次调用重新读盘，停用登记即刻生效，不使用任何缓存快照。
        """
        segments: list[OpenSegment] = []
        for track in self.all_tracks():
            status = self.status_on(track.track_id, on_day)
            in_voyage = basis.covers(track.start_km, track.end_km)
            if status == TRACK_OPEN and in_voyage:
                segments.append(OpenSegment(
                    track_id=track.track_id, endpoint_a=track.endpoint_a,
                    endpoint_b=track.endpoint_b, start_km=track.start_km,
                    end_km=track.end_km, status=status, in_voyage=in_voyage))
        return tuple(segments)


# ------------------------------------------------------------------ 航程依据
@dataclass(frozen=True, slots=True)
class VoyageBasis:
    """教学地图的启用依据：飞行归集站正式报告在上课日的合法航程范围。"""

    flight: str
    as_of: str
    report_id: str
    covered_range: tuple[int, int]

    @classmethod
    def from_certifier(cls, certifier: Certifier, flight: str,
                       on_day: str) -> Optional["VoyageBasis"]:
        """取上课日当天可用的最新已发布正式报告；无报告则无依据。

        报告族里旧报告永久可读，但航程依据只认 ``issue_date <= on_day``
        的最新版本——主线中段经更正离开当日凭证后，覆盖范围随之缩水。
        """
        reports_dir = os.path.join(certifier.store_dir, "reports")
        if not os.path.isdir(reports_dir):
            return None
        candidates = []
        for name in os.listdir(reports_dir):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(reports_dir, name), encoding="utf-8") as fh:
                raw = json.load(fh)
            if raw["flight"] == flight and raw["issue_date"] <= on_day:
                candidates.append(raw)
        if not candidates:
            return None
        latest = max(candidates, key=lambda r: (r["issue_date"], r["version"]))
        return cls(
            flight=flight, as_of=on_day, report_id=latest["report_id"],
            covered_range=tuple(latest["public_view"]["covered_range_km"]))

    def covers(self, start_km: int, end_km: int) -> bool:
        lo, hi = self.covered_range
        return lo <= start_km and end_km <= hi


# ------------------------------------------------------------------ 课堂合同
@dataclass(frozen=True, slots=True)
class ClassroomContract:
    """本堂教学合同：要求走完的节点、回库终点与是否观测外线。"""

    contract_id: str
    class_date: str
    required_nodes: tuple[str, ...]
    end_at: str = DEPOT
    observation: bool = False   # True = 外线观测课，必须用转台


# ------------------------------------------------------------------ 转台
@dataclass(frozen=True, slots=True)
class Turntable:
    turntable_id: str
    at_node: str


@dataclass(frozen=True, slots=True)
class TurntableReservation:
    turntable_id: str
    drill_id: str
    course_id: str
    occupies_from: str
    occupies_to: str      # 本堂结束日；占用区间为 [from, to]


@dataclass
class TurntableWaitEntry:
    """进阶课对转台的候补登记：占用冲突时排队，释放后才可并入开放计划。"""

    course_id: str
    turntable_id: str
    requested_from: str
    requested_to: str


class TurntableRegistry:
    """可用转台的独立登记、占用与候补；同一占用绝不交给两课。"""

    def __init__(self, path: str):
        self.path = path

    @classmethod
    def create(cls, path: str, turntables: list[Turntable]) -> "TurntableRegistry":
        reg = cls(path)
        reg._write({"turntables": [asdict(t) for t in turntables],
                    "reservations": [], "waitlist": []})
        return reg

    def _load(self) -> dict:
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def _write(self, payload: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    def turntables(self) -> tuple[Turntable, ...]:
        return tuple(Turntable(**t) for t in self._load()["turntables"])

    @staticmethod
    def _overlaps(a_from: str, a_to: str, b_from: str, b_to: str) -> bool:
        return a_from <= b_to and b_from <= a_to

    def is_free(self, turntable_id: str, on_from: str, on_to: str) -> bool:
        for r in self._load()["reservations"]:
            if r["turntable_id"] == turntable_id and self._overlaps(
                    on_from, on_to, r["occupies_from"], r["occupies_to"]):
                return False
        return True

    def reserve(self, *, turntable_id: str, drill_id: str, course_id: str,
                occupies_from: str, occupies_to: str
                ) -> TurntableReservation | TurntableWaitEntry:
        """占用转台到本堂结束；冲突则把申请课放进候补而不是双重分配。"""
        payload = self._load()
        if not any(t["turntable_id"] == turntable_id
                   for t in payload["turntables"]):
            raise SimulationError(f"转台 {turntable_id} 未登记")
        if not self.is_free(turntable_id, occupies_from, occupies_to):
            # 同一课程重复申请仍冲突时只保留一条候补，不重复排队
            if any(w["course_id"] == course_id
                   and w["turntable_id"] == turntable_id
                   for w in payload["waitlist"]):
                return next(
                    TurntableWaitEntry(**w) for w in payload["waitlist"]
                    if w["course_id"] == course_id
                    and w["turntable_id"] == turntable_id)
            entry = TurntableWaitEntry(
                course_id=course_id, turntable_id=turntable_id,
                requested_from=occupies_from, requested_to=occupies_to)
            payload["waitlist"].append(asdict(entry))
            self._write(payload)
            return entry
        reservation = TurntableReservation(
            turntable_id=turntable_id, drill_id=drill_id,
            course_id=course_id, occupies_from=occupies_from,
            occupies_to=occupies_to)
        payload["reservations"].append(asdict(reservation))
        self._write(payload)
        return reservation

    def release_for_course(self, course_id: str) -> list[TurntableWaitEntry]:
        """本堂结束释放转台，并返回此刻可以并入开放计划的候补条目。"""
        payload = self._load()
        kept = [r for r in payload["reservations"]
                if r["course_id"] != course_id]
        released = [r for r in payload["reservations"]
                    if r["course_id"] == course_id]
        payload["reservations"] = kept
        still_waiting: list[TurntableWaitEntry] = []
        promoted: list[TurntableWaitEntry] = []
        for w in payload["waitlist"]:
            free = all(
                not (r["turntable_id"] == w["turntable_id"]
                     and self._overlaps(w["requested_from"], w["requested_to"],
                                        r["occupies_from"], r["occupies_to"]))
                for r in kept)
            (promoted if free else still_waiting).append(TurntableWaitEntry(**w))
        payload["waitlist"] = [asdict(w) for w in still_waiting]
        self._write(payload)
        return promoted if released else []

    def waitlist(self) -> tuple[TurntableWaitEntry, ...]:
        return tuple(TurntableWaitEntry(**w)
                     for w in self._load()["waitlist"])


# ------------------------------------------------------------------ 演习留痕
@dataclass(frozen=True, slots=True)
class PlannedRoute:
    """一次排路结果：连续轨道序列 + 实际经过的站点序列。"""

    track_ids: tuple[str, ...]
    stations: tuple[str, ...]
    uses_turntable: str | None
    inner_line: bool


@dataclass(frozen=True, slots=True)
class Drill:
    """一次演习编号与其确实走完的站点（完成后永久可回看）。"""

    drill_id: str
    contract_id: str
    flight: str
    class_date: str
    status: str
    basis_report_id: str
    covered_range: tuple[int, int]
    route: PlannedRoute
    required_nodes: tuple[str, ...]
    visited_nodes: tuple[str, ...]
    turntable_reservation: dict | None = None


class TeachingSimulator:
    """教学模拟台：依据正式报告与独立轨道状态开线、排路、登记演习。"""

    def __init__(self, store_dir: str, flight: str):
        self.store_dir = store_dir
        self.flight = flight
        sim_dir = os.path.join(store_dir, SIM_SUBDIR)
        self.tracks = TrackRegistry(os.path.join(sim_dir, TRACK_REGISTRY_FILE))
        self.turntables = TurntableRegistry(
            os.path.join(sim_dir, TURNTABLE_FILE))
        os.makedirs(os.path.join(sim_dir, DRILL_DIR), exist_ok=True)
        self._drill_seq = self._load_drill_seq()

    # ------------------------------------------------------------ 演习编号/落盘
    def _load_drill_seq(self) -> int:
        drill_dir = os.path.join(self.store_dir, SIM_SUBDIR, DRILL_DIR)
        return len([n for n in os.listdir(drill_dir) if n.endswith(".json")])

    def _next_drill_id(self) -> str:
        self._drill_seq += 1
        return f"DR-{self._drill_seq:04d}"

    def _drill_path(self, drill_id: str) -> str:
        return os.path.join(self.store_dir, SIM_SUBDIR, DRILL_DIR,
                            f"{drill_id}.json")

    def _save_drill(self, drill: Drill) -> None:
        payload = asdict(drill)
        with open(self._drill_path(drill.drill_id), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    def review_drill(self, drill_id: str) -> dict:
        """按演习编号回查确实走完的站点；历史演习不受后续停用影响。"""
        path = self._drill_path(drill_id)
        if not os.path.exists(path):
            raise KeyError(f"演习编号 {drill_id} 不存在")
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    # ------------------------------------------------------------ 航程依据（来源二的单独变更由出证侧完成，这里每次重读）
    def voyage_basis(self, on_day: str) -> VoyageBasis | None:
        certifier = Certifier(self.store_dir)
        return VoyageBasis.from_certifier(certifier, self.flight, on_day)

    def open_segments(self, on_day: str) -> tuple[OpenSegment, ...]:
        """返回当日实际可开的模型路段映射（双门控，每次重新读盘）。"""
        basis = self.voyage_basis(on_day)
        if basis is None:
            return ()
        return self.tracks.open_segments(basis, on_day)

    # ------------------------------------------------------------ 排路
    def _graph(self, segments: tuple[OpenSegment, ...]
               ) -> dict[str, list[tuple[str, str]]]:
        graph: dict[str, list[tuple[str, str]]] = {}
        for seg in segments:
            graph.setdefault(seg.endpoint_a, []).append(
                (seg.endpoint_b, seg.track_id))
            graph.setdefault(seg.endpoint_b, []).append(
                (seg.endpoint_a, seg.track_id))
        return graph

    @staticmethod
    def _turntable_node(turntables: tuple[Turntable, ...]) -> str | None:
        return turntables[0].at_node if turntables else None

    def plan_route(self, contract: ClassroomContract
                   ) -> PlannedRoute | tuple[str, str]:
        """按合同排一条连续、走完全部要求节点并回库的线。

        普通课堂合同（短线思路）：BFS 只在合同节点内找最短路，不借道
        外线观测站；observation=True（外线思路）：允许经 OBS，并要求
        路线在转台节点换向。找不到连续线返回 (原因, 说明)，绝不拼接
        停用或航程外轨道。
        """
        basis = self.voyage_basis(contract.class_date)
        if basis is None:
            return (NO_VOYAGE_BASIS,
                    f"{contract.class_date} 没有在效正式报告作为航程依据")
        segments = self.tracks.open_segments(basis, contract.class_date)
        graph = self._graph(segments)
        turntables = self.turntables.turntables()
        tt_node = self._turntable_node(turntables)

        required = set(contract.required_nodes)
        if contract.observation:
            required.add(tt_node)
        missing = [n for n in required if n not in graph]
        if missing:
            return (REQUIRED_NODE_MISSING,
                    f"要求节点在当日可开路段上不可达: {sorted(missing)}")
        if contract.end_at not in graph:
            return (REQUIRED_NODE_MISSING,
                    f"回库终点 {contract.end_at} 在当日可开路段上不可达")

        # 内线思路不得借道外线观测站：非合同要求的节点一律不进入路线。
        # OBS 只出现在外线观测合同里，因此内线段停用后短线真的不可开，
        # 而不是经 OBS 绕行把外线伪装成内线。
        forbidden = set() if contract.observation else (
            set(graph) - required - {contract.end_at, DEPOT})
        route = self._bfs(graph, required, contract.end_at, forbidden)
        if route is None:
            return (NO_CONTINUOUS_ROUTE,
                    "可开轨道上不存在覆盖全部要求节点并回库的连续线路")

        track_ids, stations = route
        # 内线同样经过 JCT 道岔，但不做转向、不占用转台；只有外线观测课
        # 在此换向接 OBS 才需要把唯一转台占到本堂结束
        inner = not contract.observation
        if contract.observation:
            if tt_node is None or tt_node not in stations:
                return (NO_CONTINUOUS_ROUTE,
                        "外线观测课必须在转台换向，当前路线不经过转台")
            uses_turntable = tt_node
        else:
            uses_turntable = None
        return PlannedRoute(
            track_ids=tuple(track_ids), stations=tuple(stations),
            uses_turntable=uses_turntable, inner_line=inner)

    @staticmethod
    def _bfs(graph: dict[str, list[tuple[str, str]]], required: set[str],
             end_at: str, forbidden: set[str]
             ) -> tuple[list[str], list[str]] | None:
        """状态 = (当前站, 已访问要求节点集合)；按站点 ID 覆盖，不看公里。"""
        start = DEPOT
        if start not in graph:
            return None
        init_visited = frozenset({start} & required)
        queue: list[tuple[str, frozenset, list[str], list[str]]] = [
            (start, init_visited, [], [start])]
        seen = {(start, init_visited)}
        full = frozenset(required)
        while queue:
            node, visited, tracks, stations = queue.pop(0)
            if node == end_at and visited == full:
                return tracks, stations
            for nxt, track_id in graph.get(node, ()):
                if nxt in forbidden and nxt != end_at:
                    continue
                new_visited = visited | (frozenset({nxt}) & full)
                state = (nxt, new_visited)
                if state in seen:
                    continue
                seen.add(state)
                queue.append((nxt, new_visited,
                              tracks + [track_id], stations + [nxt]))
        return None

    # ------------------------------------------------------------ 开课/完成
    def open_drill(self, contract: ClassroomContract,
                   course_id: str) -> Drill | tuple[str, str]:
        """把排路落成一次正在开行的演习；外线同时占用唯一转台到本堂结束。"""
        planned = self.plan_route(contract)
        if isinstance(planned, tuple):
            return planned
        basis = self.voyage_basis(contract.class_date)
        assert basis is not None and isinstance(planned, PlannedRoute)

        reservation_payload = None
        if not planned.inner_line:
            assert planned.uses_turntable is not None
            # 先确认外线排路确实需要转台，再申请占用；冲突只进候补不双开
            result = self.turntables.reserve(
                turntable_id=next(
                    t.turntable_id for t in self.turntables.turntables()
                    if t.at_node == planned.uses_turntable),
                drill_id="(pending)", course_id=course_id,
                occupies_from=contract.class_date,
                occupies_to=contract.class_date)
            if isinstance(result, TurntableWaitEntry):
                return (TURNTABLE_OCCUPIED,
                        f"转台 {result.turntable_id} 当日已被占用，"
                        f"课程 {course_id} 已进候补，待释放后并入开放计划")
            reservation_payload = asdict(result)

        drill_id = self._next_drill_id()
        if reservation_payload is not None:
            # 预留时编号未定，落定后回填演习编号
            payload_path = self.turntables.path
            with open(payload_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            for r in raw["reservations"]:
                if r["course_id"] == course_id and r["drill_id"] == "(pending)":
                    r["drill_id"] = drill_id
            with open(payload_path, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, ensure_ascii=False, indent=2)
            reservation_payload["drill_id"] = drill_id

        drill = Drill(
            drill_id=drill_id, contract_id=contract.contract_id,
            flight=self.flight, class_date=contract.class_date,
            status=DRILL_RUNNING, basis_report_id=basis.report_id,
            covered_range=basis.covered_range, route=planned,
            required_nodes=contract.required_nodes,
            visited_nodes=(), turntable_reservation=reservation_payload)
        self._save_drill(drill)
        return drill

    def complete_drill(self, drill_id: str,
                       visited_nodes: tuple[str, ...]) -> Drill | tuple[str, str]:
        """演习走完回库后登记完成；连续、全程在可开轨道、覆盖全部节点才认。

        完成瞬间重新解析航程依据与轨道状态——期间被停用的轨道会让
        完成请求失败，而不是从缓存里偷拿已经停用的轨道。
        """
        record = self.review_drill(drill_id)
        if record["status"] == DRILL_COMPLETED:
            return Drill(**{**record,
                            "route": PlannedRoute(**record["route"])})
        contract = ClassroomContract(
            contract_id=record["contract_id"],
            class_date=record["class_date"],
            required_nodes=tuple(record["required_nodes"]),
            end_at=record["route"]["stations"][-1],
            observation=record["turntable_reservation"] is not None)

        basis = self.voyage_basis(contract.class_date)
        if basis is None:
            return (NO_VOYAGE_BASIS, "完成时航程依据已不存在")
        open_ids = {s.track_id
                    for s in self.tracks.open_segments(basis, contract.class_date)}
        for track_id in record["route"]["track_ids"]:
            if track_id not in open_ids:
                return (ROUTE_USES_CLOSED_TRACK,
                        f"轨道 {track_id} 已停用或离开航程，不能据此完成")
        stations = tuple(record["route"]["stations"])
        if visited_nodes != stations:
            return (REQUIRED_NODE_MISSING,
                    "申报走完的站点与排路站点序列不一致")
        if stations[-1] != contract.end_at:
            return (ROUTE_ENDS_NOT_AT_DEPOT, "线路未在回库终点结束")
        if not set(contract.required_nodes).issubset(set(stations)):
            return (REQUIRED_NODE_MISSING, "未走完全部合同节点")

        completed = Drill(
            drill_id=record["drill_id"], contract_id=record["contract_id"],
            flight=record["flight"], class_date=record["class_date"],
            status=DRILL_COMPLETED, basis_report_id=record["basis_report_id"],
            covered_range=tuple(record["covered_range"]),
            route=PlannedRoute(**record["route"]),
            required_nodes=record["required_nodes"],
            visited_nodes=stations,
            turntable_reservation=record["turntable_reservation"])
        self._save_drill(completed)
        return completed

    # ------------------------------------------------------------ 本堂结束/候补并入
    def close_class(self, course_id: str) -> list[TurntableWaitEntry]:
        """本堂结束：释放转台占用，返回可以并入实际开放计划的候补课。"""
        return self.turntables.release_for_course(course_id)

    def open_waitlisted_course(self, contract: ClassroomContract,
                               course_id: str) -> Drill | tuple[str, str]:
        """候补课在转台释放后并入开放计划；仍冲突则继续候补。"""
        return self.open_drill(contract, course_id)
