"""Module 5, Control: one room's controllers and the arbiter (Section 6).

RoomControl sequences the plan, the PID, the learned controller and the
arbiter, and owns the cycle's held state: the plan in force, the start
temperature and the last running kind [D106]. Thermal, comfort, economic
and guard decisions stay in their own modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..models import Controller, ControlResult, Plan, StepKind
from .arbiter import Arbiter
from .pid import Gains, Pid
from .plan import PlanInputs, make_plan, path_now
from .rl import RlController


@dataclass(slots=True)
class RoomControl:
    """One room's control."""

    plan: Plan | None = None
    plan_t0: float | None = None
    pid: Pid = field(default_factory=Pid)
    rl: RlController = field(default_factory=RlController)
    arbiter: Arbiter = field(default_factory=Arbiter)
    gains: Gains | None = None
    last_kind: StepKind | None = None  # the kind the PID last held

    @property
    def in_charge(self) -> Controller:
        """Who is driving the room: the plan and PID, every cycle.

        The learner proposes and is recorded, and nothing executes its choice:
        the handover that would let it drive is not built (4.9, [I7]). So this
        is a fact about the code, not a rule about the learner — it changes
        here on the day a proposal is acted on, and the arbiter's recorded
        answer takes over from `PLAN_PID` at that point."""
        return Controller.PLAN_PID

    def replan(self, inputs: PlanInputs, gains: Gains) -> Plan:
        """Every 5 minutes: the plan, and the PID's gains with it."""
        self.plan = make_plan(inputs)
        self.plan_t0 = inputs.t_now if inputs.t_now is not None else inputs.heat.z[0]
        self.gains = gains
        return self.plan

    def cycle(
        self,
        *,
        now: datetime,
        t_est: float,
        slope_est: float,
        u_min: float,
        top: float,
        delivered: bool,
    ) -> ControlResult | None:
        """Every cycle: the plan's first step, held on its path by the PID.
        None before the first plan."""
        plan = self.plan
        if plan is None or self.gains is None or self.plan_t0 is None:
            return None
        first = plan.first
        in_charge = self.in_charge
        if first.kind not in (StepKind.COOL, StepKind.HEAT):
            self.pid.rest()
            self.last_kind = None
            return ControlResult(first.kind, first.rate, first.blinds_closed, in_charge, plan, None,
                                 f"the plan's first step: {first.kind.value}")
        if self.last_kind is not None and self.last_kind is not first.kind:
            # cooling turned to heating, or back: a stop and a start, so the
            # integral starts again from zero [D016][Prop]
            self.pid.rest()
        self.last_kind = first.kind
        t_path, slope_path = path_now(plan, now, self.plan_t0)
        terms = self.pid.step(
            now=now,
            g=self.gains,
            u_plan=first.rate,
            t_est=t_est,
            t_path=t_path,
            slope_est=slope_est,
            slope_path=slope_path,
            u_min=u_min,
            top=top,
            delivered=delivered,
        )
        return ControlResult(first.kind, terms.u, first.blinds_closed, in_charge, plan, terms,
                             f"the plan's first step: {first.kind.value} at {first.rate:.2f} C/h, held by the PID")
