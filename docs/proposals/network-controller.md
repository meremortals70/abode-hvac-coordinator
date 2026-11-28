# Proposed design — the network controller

> Status: **proposal**, written at the user's request on 28 November 2026.
> Nothing here is built except where marked. It records the end state the user
> described, and the changes needed because the earlier work did not follow the
> design. Each change is a decision for the user, not a plan to act on.

## 1. What the component is for

A room is kept comfortable while it is occupied, by a controller that learns
that room's own response rather than being told it by hand. Each room is its
own: its network, its report, its approval.

## 2. The network

- **It is a model, not a policy.** There is no separate decision-maker: the
  network maps the room and everything acting on it to the room's next state.
- **Inputs:** every channel the room and the weather publish — room temperature
  and humidity, outdoor temperature, humidity and wind, solar, the time of day,
  what the unit is doing and how hard, and the mass as the model carries it.
  None is chosen by hand.
- **Output:** the room's next state — temperature and vapour pressure.
- **Feedback:** every real response of the room corrects it. One response moves
  it a bounded step; a reading no room could produce moves it very little.
- **Its memory:** weights, biases, the shape and the normalisation are stored
  with the room and restored on restart, so it resumes as the same model.
- **Its start:** seeded from the room's own recorded behaviour, so it begins
  describing that room rather than at random.

## 3. Learning, standing and control

Three states, per room:

1. **Learning** — it runs every cycle, proposes, is corrected by what the room
   does, and drives nothing. The plan and PID issue every command.
2. **Approved** — the user has approved it. It operates continuously, 24 hours a
   day, choosing what the unit does.
3. **Standby** — unoccupied: it is not operating, but it is still watching and
   still learning, ready when someone returns.

- **Comfort is the target while occupied.** While unoccupied it is on standby.
- **Approval is the user's alone.** There is no threshold and no self-promotion:
  nothing in the component decides it is ready. Approval can be withdrawn.
- **The network's progress is reported** as the share of time in band, over a
  rolling seven days. The first thirty minutes excluded from measurement belong
  to the **plan's** reporting — the time it takes to bring a room from
  uncontrolled to controlled — not to the network, whose measure starts when it
  operates.

## 4. What it must never do

- Choose its inputs by hand, or carry a threshold where a learned figure
  belongs.
- Promote itself, or act before the user approves.
- Share a figure between rooms.

## 5. What has to change, because the work did not follow the design

| # | Change | Why | State |
| --- | --- | --- | --- |
| 1 | **Delete the policy layer**: `LinearPolicy`, `RatePolicy`, `Situation`, `features`, `state_features`, per-room policy files, `other_proposal` | There is no policy; the network is the model | built, must go |
| 2 | **Rebuild the network to all published channels, width by validation** | The first version had ten inputs and a fixed width I chose | partly done |
| 3 | **Delete the offline policy trainers**: `train_policy.py`, `train_cost.py`, `train_search.py`, `policy_rollout.py` | They fit a policy that should not exist | built, must go |
| 4 | **Move the thirty-minute exclusion off the network's measure** and keep it only for the plan | The thirty minutes are the plan's uncontrolled-to-controlled period | wrongly applied |
| 5 | **Run the network in the live cycle: watch, propose nothing, correct from each response** | It has no path into a cycle at all | not built |
| 6 | **Operate after approval, 24/7, with an occupied/unoccupied split** | The end state: comfort when occupied, standby but watching when not | not built |
| 7 | **Surface the report and the approval** — a per-room sensor for the rolling seven-day in-band share, and a way for the user to approve and withdraw | The user decides from the report; nothing else may | not built |
| 8 | **Rewrite 4.9 and retire D121** | 4.9 describes an RL policy with a handover on evidence; D121 records the policy's input set. Neither is the design | docs wrong |
| 9 | **Update the scorecard tests** to the plan's thirty-minute exclusion | They assume the old counting | failing |

## 6. What exists and can be kept

- `model/network.py` — forward pass, bounded feedback, stored weights and
  normalisation, refusal of a shape or figure it cannot read.
- `tests/pure/test_network.py` — learning, feedback, anomaly bound, restart.
- The room's stored `network` and `network_report` — memory and the approval
  flag, default false, tamper-proof against a non-boolean value.
- `tests/sim/train_network.py` — seeding from the room's own history, all
  channels, width by validation; it also measures against "unchanged".

## 7. Open choices for the user

1. Change 1 and 3 (delete the policy layer and its trainers): yes or no.
2. Change 7's surface: a per-room sensor, a service, or both.
3. Change 6's occupied/unoccupied handling: what counts as occupied for the
   network — the room's presence sensor, or the plan's band rule as today.
4. Change 8: whether the network replaces 4.9 entirely, or sits beside it as a
   second kind of learned controller.
