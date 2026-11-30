"""Validate a workbench creation request against the current administrator inventory."""

from dataclasses import dataclass
import unicodedata


@dataclass(frozen=True)
class CreationPlan:
    name: str
    kind: str
    isolation: str
    shared_agent_ids: tuple[str, ...]

    def summary(self, inventory):
        by_id = {account["id"]: account for account in inventory["agents"]}
        return {
            "name": self.name,
            "kind": self.kind,
            "isolation": self.isolation,
            "sharedAccounts": [
                {"id": key, "name": by_id[key]["name"], "provider": by_id[key]["provider"]}
                for key in self.shared_agent_ids
            ],
            "initialDeviceIds": [],
            "networkManager": False,
        }


def display_name(value):
    if not isinstance(value, str):
        raise ValueError("请输入实例名称。")
    name = unicodedata.normalize("NFC", value).strip()
    if not name or len(name) > 64 or any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in name):
        raise ValueError("实例名称需要 1 到 64 个可显示的字符。")
    return name


def plan_creation(request, inventory, shareable_ids):
    """shareable_ids is the administrator's server-side share policy, never a client claim."""
    if not isinstance(request, dict) or set(request) != {"name", "kind", "isolation", "sharedAgentIds"}:
        raise ValueError("创建参数不完整或包含未知选项。")
    name = display_name(request["name"])
    if any(display_name(row["name"]).casefold() == name.casefold() for row in inventory["instances"]):
        raise ValueError("已有同名实例，请换一个名称。")
    kind, isolation = request["kind"], request["isolation"]
    if kind not in ("orca", "t3") or isolation not in ("isolated", "shared"):
        raise ValueError("请选择支持的工作台和隔离方式。")
    selected = request["sharedAgentIds"]
    if not isinstance(selected, list) or not all(isinstance(item, str) and item for item in selected):
        raise ValueError("请选择清单中已有的智能体登录资料。")
    if len(selected) != len(set(selected)):
        raise ValueError("同一份登录资料只能选择一次。")
    if isolation == "isolated" and selected:
        raise ValueError("完全隔离的实例需要独立登录。")
    if isolation == "shared" and not selected:
        raise ValueError("请选择要共享的登录资料，或选择完全隔离。")
    available = {row["id"] for row in inventory["agents"]
                 if row["provider"] in ("claude", "codex") and row["id"] in shareable_ids}
    if any(item not in available for item in selected):
        raise ValueError("选中的登录资料无法共享，请刷新清单后重选。")
    return CreationPlan(name, kind, isolation, tuple(selected))
