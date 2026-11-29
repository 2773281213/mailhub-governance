"""生成第五轮退订金标共用的 read/write API 种子 JSON（可重复运行，结果幂等）。

每次运行先清掉所有邮件上的退订字段，再按下面的表写入，所以表就是唯一的事实来源。

write 种子的邮件编号是挑过的：api_write.py 里先跑的通用用例会删掉 3/4/5/8 号邮件，
退订用例只能用之后仍然存在的 1/2/6/7/9 号（见 api_write.py 的 UNSUBSCRIBE_REQUESTS）。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
API_DIR = ROOT / "android" / "core" / "src" / "test" / "resources" / "api"
UNSUBSCRIBE_COLUMNS = ["unsubscribe_kind", "unsubscribe_target", "unsubscribed_ts"]


def update_seed(name: str, targets: dict[int, tuple[str, str]], *, indent: int) -> None:
    path = API_DIR / f"{name}_seed.json"
    seed = json.loads(path.read_text(encoding="utf-8"))
    for column in UNSUBSCRIBE_COLUMNS:
        if column not in seed["message_columns"]:
            seed["message_columns"].append(column)
    seed["message_defaults"].update({
        "unsubscribe_kind": "",
        "unsubscribe_target": "",
        "unsubscribed_ts": 0.0,
    })
    for message in seed["messages"]:
        for key in ("unsubscribe", *UNSUBSCRIBE_COLUMNS):
            message.pop(key, None)
    by_id = {int(message["id"]): message for message in seed["messages"]}
    for msg_id, (kind, target) in targets.items():
        message = by_id[msg_id]
        message["unsubscribe"] = 1
        message["unsubscribe_kind"] = kind
        message["unsubscribe_target"] = target
    path.write_text(json.dumps(seed, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")


def main() -> None:
    update_seed("read", {
        2: ("one_click", "https://list.shop.example/unsub?token=read-seed"),
    }, indent=2)
    update_seed("write", {
        1: ("one_click", "https://list.work.example/unsub?token=write-success"),
        2: ("one_click", "https://list.risky.example/unsub?token=write-risk"),
        6: ("one_click", "https://list.private.example/unsub?token=write-ssrf-then-timeout"),
        7: ("https_link", "https://list.link.example/prefs?token=write-link"),
        9: ("one_click", "https://list.upstream.example/unsub?token=write-upstream"),
    }, indent=1)


if __name__ == "__main__":
    main()
