"""Navigate local research records and submit notes from a terminal."""

from pathlib import Path
from pydoc import pager

from handoff import HandoffError, read_json
from history import history_text, run_history, workspace_history
from run_records import record_text, records, register_note


def browse_run(directory):
    page = 1
    while True:
        state = read_json(directory / "state.json")
        view = run_history(directory, state, page, None)
        print(history_text(view))
        if pending := state.get("pending"):
            print(f"当前轮次  {pending['number']}")
        action = input("轮号 [尝试号] 打开记录 · n 写想法 · < > 翻页 · Enter 返回  ").strip()
        if not action:
            return
        if action == ">" and view["has_more"]:
            page += 1
        elif action == "<" and page > 1:
            page -= 1
        else:
            try:
                if action == "n":
                    note = register_note(directory, input("交给下一轮的想法  "))
                    print(f"已保存 {note['id']}")
                    continue
                parts = action.split()
                if len(parts) not in (1, 2) or not all(part.isascii() and part.isdecimal() for part in parts):
                    continue
                number = int(parts[0])
                try:
                    record = records(directory, number, int(parts[1]) if len(parts) == 2 else None,
                                     include_events=True)
                except HandoffError:
                    if len(parts) == 2:
                        raise
                    pager(history_text(run_history(directory, state, 1, number)))
                    continue
                handoff = history_text(run_history(directory, state, 1, number)) if 1 <= number <= state["completed"] else ""
                pager(record_text(record) + "\n\n" + handoff)
            except (HandoffError, OSError) as error:
                print(error)


def browse(workspace):
    if not workspace.is_dir():
        raise HandoffError("workspace must be a directory")
    page = 1
    try:
        while True:
            view = workspace_history(workspace, page)
            for index, run in enumerate(view["runs"], 1):
                print(f"{index}. {run['goal'] or '开放研究接力'}  [{run['status']}，{run['completed_rounds']} 轮]")
            if not view["runs"]:
                print("当前工作区没有研究接力任务。")
                return
            action = input("编号打开任务 · < > 翻页 · Enter 退出  ").strip()
            if not action:
                return
            if action == ">" and view["has_more"]:
                page += 1
            elif action == "<" and page > 1:
                page -= 1
            elif action.isascii() and action.isdecimal() and 1 <= int(action) <= len(view["runs"]):
                try:
                    browse_run(Path(view["runs"][int(action) - 1]["run"]))
                except (HandoffError, OSError) as error:
                    print(error)
    except (EOFError, KeyboardInterrupt):
        print()
