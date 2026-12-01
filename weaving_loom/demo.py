"""端到端演示：计划下达不算已织、累计实况暂停、换梭、恢复规划与迟到回执拒绝。

直接运行：python3 -I demo.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from loom.model import LoomError  # noqa: E402
from loom.session import InfeasibleError, Session  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def acts_to_json(acts):
    return [{"shuttle": sid, "action": k,
             **({"target": t} if k == "move" else {})}
            for k, sid, t in acts]


def main() -> None:
    spec = json.load(open(os.path.join(HERE, "examples", "basic.json"),
                          encoding="utf-8"))
    sess = Session("demo", spec["fixture"], spec["pattern"])
    plan = sess.current_plan()
    print("== 初始计划 v%d（换线 %d 次，拍 %d..%d） =="
          % (plan.version, plan.replace_count, plan.start_beat,
             plan.end_beat))
    for b, acts in plan.schedule:
        print(f"  拍{b}: {[(k, s, t) for k, s, t in acts]}")

    # 1) 计划下达不算已织
    d = sess.dispatch()
    print("\n[下达] 拍", d["beat"], "-> last_executed_beat 仍为",
          sess.progress()["last_executed_beat"])

    # 2) 拍1 实际回执受理，事实只从回执进入
    r = sess.accept_receipt(
        {"plan_version": plan.version, "beat": 1,
         "actions": d["actions"]})
    print("[回执] 受理拍1，last_executed_beat =", r["last_executed_beat"])

    # 3) 机器暂停：带至末拍的完整累计实况（拍1..2），缺拍由记录补齐
    record = []
    for b, acts in plan.schedule:
        if b > 2:
            break
        record.append({"beat": b, "actions": acts_to_json(acts)})
    out = sess.pause({"last_executed_beat": 2, "record": record})
    print("\n[暂停] 末拍", out["last_executed_beat"],
          "| 由累计记录补齐的拍:", out["replayed_from_record"],
          "| rows_done =", out["rows_done"])

    # 4) 暂停态换梭：取走此刻实际位置 3 的 S2（拍2 已从 4 移到 3）
    sw = sess.swap_shuttle(
        {"position": 3,
         "new": {"color": "R", "thread": 5, "capacity": 5}})
    print("[换梭] 位置", sw["position"], "的", sw["shuttle"],
          "余线", sw["old"]["thread"], "->", sw["new"]["thread"],
          "；旧计划状态 =", sess.plans[plan.version].status)

    # 5) 恢复规划：不重发已执行拍号，未发出且相同的动作可重用
    rp = sess.replan()
    new_plan = sess.plans[rp["plan_version"]]
    print("\n[恢复] 新计划 v%d 基于 v%d，起始拍 %d，重用拍 %s"
          % (new_plan.version, rp["based_on"], new_plan.start_beat,
             rp["reused_beats"]))
    for b, acts in new_plan.schedule:
        flag = "（重用）" if b in new_plan.reused_beats else ""
        print(f"  拍{b}{flag}: {[(k, s, t) for k, s, t in acts]}")

    # 6) 迟到回执：针对已取代计划、超出确认前缀 -> 拒绝
    try:
        sess.accept_receipt(
            {"plan_version": plan.version, "beat": 3,
             "actions": [{"shuttle": "S1", "action": "wait"},
                         {"shuttle": "S2", "action": "wait"}]})
    except LoomError as exc:
        print("\n[迟到回执] 被拒绝:", exc)

    # 7) 恢复并跑完剩余回执
    sess.resume()
    while sess.status == "active":
        d = sess.dispatch()
        sess.accept_receipt(
            {"plan_version": d["plan_version"], "beat": d["beat"],
             "actions": d["actions"]})
    prog = sess.progress()
    print("\n[完成] status =", prog["status"],
          "| rows_done =", prog["rows_done"], "/", prog["rows_total"],
          "| 布面 =",
          {c["zone"]: c["color"] for c in prog["woven"]})


if __name__ == "__main__":
    try:
        main()
    except (LoomError, InfeasibleError) as exc:
        print("失败:", exc)
        sys.exit(1)
