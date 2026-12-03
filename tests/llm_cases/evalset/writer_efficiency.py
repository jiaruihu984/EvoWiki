"""Page-writer effort from existing native traces, never inferred from billable usage."""


def writer_observations(trail: dict) -> dict:
    runs = trail.get("runs")
    calls = trail.get("llm_calls")
    if not isinstance(runs, list) or not isinstance(calls, list):
        return {"complete": False, "reason": "缺少原生运行或模型调用记录"}
    writers = [run for run in runs if run.get("agent") == "deep.write"]
    if not writers or any(not isinstance(run.get("steps"), list) or not run.get("finished_at")
                          for run in writers):
        return {"complete": False, "reason": "页面写作运行缺失或未结束"}
    run_ids = {run["run_id"] for run in writers}
    model_ids = {step.get("call_id") for run in writers for step in run["steps"]
                 if step.get("kind") == "model" and step.get("purpose") == "deep.write"
                 and step.get("call_id")}
    selected = [call for call in calls if call.get("purpose") == "deep.write"
                and (call.get("run_id") in run_ids or call.get("id") in model_ids)]
    selected_ids = {call["id"] for call in selected}
    by_id = {call["id"]: call for call in calls}
    tools = []
    subcall_errors = []
    subcall_ids = set()
    for run in writers:
        for step in run["steps"]:
            if step.get("kind") == "model":
                purpose, call_id = step.get("purpose"), step.get("call_id")
                if not purpose:
                    return {"complete": False, "reason": "模型步骤缺少调用用途"}
                if purpose == "deep.write":
                    if call_id not in selected_ids:
                        return {"complete": False, "reason": "写作模型步骤缺少对应调用"}
                elif call_id:
                    # The gateway traces drawing subcalls in the writer's current
                    # run. They are evidence, but are not writer-model rounds.
                    if call_id not in by_id or by_id[call_id].get("purpose") != purpose:
                        return {"complete": False, "reason": "写作子模型步骤缺少同用途调用"}
                    subcall_ids.add(call_id)
                elif step.get("error"):
                    subcall_errors.append({"purpose": purpose, "error": step["error"]})
                else:
                    return {"complete": False, "reason": "写作子模型步骤既无调用也无失败证据"}
            if step.get("kind") == "tool":
                if not step.get("name") or "args" not in step or not isinstance(step.get("result"), dict):
                    return {"complete": False, "reason": "写作工具步骤缺少名称、参数或结果"}
                tools.append({"name": step["name"], "args": step["args"],
                              "ok": not bool(step["result"].get("error")),
                              "run_id": run["run_id"], "result": step["result"]})
    if not selected or not tools or any(call["id"] not in model_ids for call in selected):
        return {"complete": False, "reason": "写作轮数或工具轨迹不全"}
    if any(call.get("run_id") in run_ids and call.get("purpose") != "deep.write"
           and call["id"] not in subcall_ids for call in calls):
        return {"complete": False, "reason": "写作子调用缺少原生模型步骤"}
    return {"complete": True, "model_rounds": len(selected),
            "replayed_rounds": sum(bool(call.get("served_from")) for call in selected),
            "tools": tools, "run_ids": sorted(run_ids),
            "subcall_rounds": len(subcall_ids), "subcall_errors": subcall_errors,
            "errors": [run.get("error") for run in writers if run.get("error")]}


# ReadRefTool for write-page uses names, unlike the assistant catalog's path.
WRITER_REFS = frozenset(("assessment", "interaction", "outline", "reading", "sources", "teaching",
    "evoui/app", "evoui/chart", "evoui/core", "evoui/flashcard", "evoui/index", "evoui/player",
    "evoui/practice", "evoui/progress", "evoui/quiz", "evoui/reveal", "evoui/timeline"))

WRITER_TOOLS = frozenset(("plan_page", "read_k", "read_page", "read_spec", "read_ref", "find_image",
    "place_image", "write_section", "place_component", "draw_visual", "write_block", "render_check", "finish"))
