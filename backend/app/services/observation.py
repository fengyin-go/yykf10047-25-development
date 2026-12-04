"""观测记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

来源样本待认领流程：
- 登记时缺少来源样本号的读数进入「待认领」，原采集单（采集凭证）与观测结果保留；
- 「认领来源」把读数归到一份实际样本：样本必须已登记且携带与采集凭证相符的凭证；
- 认领结果回写观测复核清单（来源样本、认领记录、状态），样本侧回写关联观测；
- 同一认领申请重复提交返回原决定，认领冲突不覆盖已签来源；
- 「读数质疑」登记复核员对某次读数的质疑并返回实际受理情况；
- 来源未核定时不允许以正式样本名义办结（记录确认被拦截）。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ObservationService(BaseModuleService):
    MODULE = "observation"
    ENTITY = "观测记录"
    OPERATION_TERM = "记录确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["观测时间", "观测指标", "测量数值", "仪器编号", "来源样本", "采集凭证", "负责人", "附注"]
    REQUIRED_FIELDS = ["观测时间", "观测指标", "测量数值"]
    STATUS_ORDER = ["草稿", "待认领", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"记录确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    CLAIM_ACTION = "认领来源"
    DISPUTE_ACTION = "读数质疑"

    def after_create(self, entry):
        inst_id = entry.get("仪器编号", "")
        for row in store.rows("instrument"):
            if row.get("仪器名称", "") == inst_id:
                if row.get("校准日期", "") < entry.get("观测时间", ""):
                    entry["abnormal"] = True
                    dr = store.rows("deviation")
                    did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
                    dr.append({"id": did, "偏差描述": f"仪器{inst_id}校准过期后仍在使用",
                        "发现时间": entry.get("观测时间"), "影响评估": "数据可信度下降",
                        "纠正措施": "重新校准后复测", "负责人": entry.get("负责人", ""),
                        "附注": "", "status": "草稿", "pending": True, "abnormal": False})
                break
        # 样本号暂没录入的读数先挂待认领，原采集单与观测结果保留，后续补认领。
        if not str(entry.get("来源样本") or "").strip():
            entry["status"] = "待认领"
            entry["pending"] = True

    def describe_create(self, entry) -> str:
        if entry.get("status") == "待认领":
            voucher = str(entry.get("采集凭证") or "").strip() or "未留临时代号"
            return (f"观测记录已登记为待认领：缺少来源样本号，采集凭证「{voucher}」仅为临时代号，"
                    "不能当作已确认来源；样本补报后请执行「认领来源」补认")
        return super().describe_create(entry)

    def action_blocked(self, entry, action) -> str | None:
        if action == "记录确认" and not self._source_verified(entry):
            return ("来源样本未核定，不能以正式样本名义办结；"
                    "请先执行「认领来源」补认来源，或补登来源样本")
        return None

    def run_action(self, entry_id, action, detail=None):
        if action == self.CLAIM_ACTION:
            return self._claim_source(entry_id, detail or {})
        if action == self.DISPUTE_ACTION:
            with store.edit(self.MODULE):
                return self._file_dispute(entry_id, detail or {})
        return super().run_action(entry_id, action, detail)

    # ---- 认领来源 ----

    def _claim_source(self, entry_id, detail):
        with store.edit(self.MODULE):
            entry, message, sample_id = self._decide_claim(entry_id, detail)
        # 认领成功后把关联观测回写到样本记录，打开样本即可追到原读数。
        if entry is not None and sample_id is not None:
            self._backlink_sample(sample_id, entry["id"])
        return entry, message

    def _decide_claim(self, entry_id, detail):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"观测记录 {entry_id} 不存在或已归档", None
        applicant = str(detail.get("申请人") or "").strip()
        code = str(detail.get("样本编号") or "").strip()
        if not applicant or not code:
            return None, "认领来源需要填写申请人和样本编号", None
        if entry.get("status") == "已撤回":
            return None, "观测记录已撤回，不能办理认领", None
        signed = entry.get("认领记录")
        if signed:
            # 同一认领申请重复提交：返回原决定，不重复办理。
            if signed.get("申请人") == applicant and signed.get("样本编号") == code:
                return entry, (f"重复提交，返回原决定：已认领来源样本「{code}」"
                               f"（认领人：{applicant}）"), None
            # 已认领的来源不允许重办，冲突不覆盖已签来源。
            return None, (f"认领冲突：该观测记录已认领来源样本「{signed.get('样本编号')}」"
                          f"（认领人：{signed.get('申请人')}），不能覆盖已签来源"), None
        samples = [row for row in store.rows("sample")
                   if str(row.get("样本编号") or "").strip() == code]
        if not samples:
            return None, (f"认领未受理：样本编号「{code}」尚未登记，没有可认领的来源；"
                          "可凭原采集记录补报样本后重试"), None
        voucher = str(entry.get("采集凭证") or "").strip()
        matched = [row for row in samples
                   if not voucher or str(row.get("采集凭证") or "").strip() == voucher]
        if not matched:
            return None, (f"认领未受理：样本「{code}」未携带与采集凭证「{voucher}」相符的凭证，"
                          "来源不符，不能认领；请补证后重试"), None
        sample = matched[0]
        entry["来源样本"] = code
        entry["认领结果"] = "已认领"
        entry["认领记录"] = {
            "申请人": applicant,
            "样本编号": code,
            "采集凭证": voucher,
            "认定样本id": sample.get("id"),
        }
        entry["status"] = "待确认"
        entry["pending"] = True
        return entry, (f"已认领来源样本「{code}」，原采集凭证及观测结果保留，"
                       "认领结果已回写观测复核清单，记录进入待确认"), sample.get("id")

    @staticmethod
    def _backlink_sample(sample_id, observation_id):
        with store.edit("sample"):
            for row in store.rows("sample"):
                if row.get("id") == sample_id:
                    links = row.setdefault("关联观测", [])
                    if observation_id not in links:
                        links.append(observation_id)
                    break

    # ---- 读数质疑 ----

    def _file_dispute(self, entry_id, detail):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"观测记录 {entry_id} 不存在或已归档"
        reviewer = str(detail.get("复核员") or "").strip()
        reason = str(detail.get("质疑原因") or "").strip() or "读数存疑"
        if not reviewer:
            return None, "读数质疑需要填写复核员"
        if entry.get("status") == "已撤回":
            return None, "质疑未受理：观测记录已撤回，不再受理读数质疑"
        reading = (f"{entry.get('观测时间', '')} {entry.get('观测指标', '')}"
                   f"={entry.get('测量数值', '')}")
        disputes = entry.setdefault("质疑记录", [])
        disputes.append({
            "复核员": reviewer,
            "质疑原因": reason,
            "针对读数": reading,
            "受理状态": "已受理",
        })
        entry["abnormal"] = True
        return entry, (f"读数质疑已受理并登记（针对读数：{reading}）；"
                       "班组需决定是否重新登记本次读数")

    # ---- 来源核定 ----

    @staticmethod
    def _source_verified(entry) -> bool:
        if entry.get("认领结果") == "已认领":
            return True
        code = str(entry.get("来源样本") or "").strip()
        if not code:
            return False
        return any(str(row.get("样本编号") or "").strip() == code
                   for row in store.rows("sample"))
