# 观测记录来源样本待认领流程测试：待认领登记、读数质疑、认领冲突与幂等。
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app.services import SERVICES

OBS = SERVICES["observation"]
SAMPLE = SERVICES["sample"]


def _tag() -> str:
    return uuid4().hex[:8].upper()


def _register_observation(voucher: str, source: str = "") -> dict:
    values = {
        "观测时间": "2026-12-01",
        "观测指标": "浓度",
        "测量数值": "3.14",
        "仪器编号": "",
        "来源样本": source,
        "采集凭证": voucher,
        "负责人": "班组甲",
        "附注": "",
    }
    entry, missing = OBS.create_entry(values)
    assert not missing
    assert entry is not None
    return entry


def _register_sample(code: str, voucher: str) -> dict:
    values = {
        "样本编号": code,
        "样本类型": "血清",
        "采集日期": "2026-12-01",
        "采集凭证": voucher,
        "保存条件": "冷藏",
        "负责人": "样本员",
        "附注": "",
    }
    entry, missing = SAMPLE.create_entry(values)
    assert not missing
    assert entry is not None
    return entry


class TestPendingClaim:
    def test_register_without_sample_is_pending_claim(self):
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        assert entry["status"] == "待认领"
        assert entry["采集凭证"] == voucher
        message = OBS.describe_create(entry)
        assert "待认领" in message
        assert "不能当作已确认来源" in message

    def test_confirm_blocked_until_source_verified(self):
        entry = _register_observation(f"C9-{_tag()}")
        result, message = OBS.run_action(entry["id"], "记录确认")
        assert result is None
        assert "来源样本未核定" in message
        assert OBS.get_entry(entry["id"])["status"] == "待认领"

    def test_dispute_accepted_and_traceable_before_source(self):
        entry = _register_observation(f"C9-{_tag()}")
        result, message = OBS.run_action(
            entry["id"], "读数质疑", {"复核员": "复核员甲", "质疑原因": "读数偏离"})
        assert result is not None
        assert "已受理" in message
        disputes = OBS.get_entry(entry["id"])["质疑记录"]
        assert len(disputes) == 1
        assert disputes[0]["复核员"] == "复核员甲"
        assert "3.14" in disputes[0]["针对读数"]

    def test_dispute_rejected_after_withdraw(self):
        entry = _register_observation(f"C9-{_tag()}")
        result, _ = OBS.run_action(entry["id"], "撤回记录")
        assert result is not None
        result, message = OBS.run_action(entry["id"], "读数质疑", {"复核员": "复核员甲"})
        assert result is None
        assert "未受理" in message

    def test_claim_unknown_sample_explains_retry(self):
        entry = _register_observation(f"C9-{_tag()}")
        result, message = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组甲", "样本编号": f"NONE-{_tag()}"})
        assert result is None
        assert "没有可认领的来源" in message
        assert OBS.get_entry(entry["id"])["status"] == "待认领"


class TestClaimMatching:
    def test_only_voucher_sample_is_claimed(self):
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        # 同简称补报两份样本：一份未带凭证，一份后来带 C9 凭证。
        plain, coded = f"SAMP-{_tag()}", f"SAMP-{_tag()}"
        _register_sample(plain, "")
        with_voucher = _register_sample(coded, voucher)

        # 两人同时认领：无凭证的那份被拒，带 C9 凭证的才被认定。
        result, message = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组甲", "样本编号": plain})
        assert result is None
        assert "凭证" in message
        assert OBS.get_entry(entry["id"])["status"] == "待认领"

        result, message = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组乙", "样本编号": coded})
        assert result is not None
        assert result["来源样本"] == coded
        assert result["status"] == "待确认"
        assert result["采集凭证"] == voucher  # 原采集单保留
        assert result["测量数值"] == "3.14"  # 观测结果保留
        assert result["认领记录"]["认定样本id"] == with_voucher["id"]

        # 认领结果回写样本：打开样本能追到原读数。
        sample = SAMPLE.get_entry(with_voucher["id"])
        assert entry["id"] in sample["关联观测"]

        # 认领后记录确认放行。
        result, _ = OBS.run_action(entry["id"], "记录确认")
        assert result is not None
        assert result["status"] == "已确认"

    def test_same_code_samples_pick_voucher_one(self):
        # 两份样本同编号补报，只有一份带凭证：认领只归到带凭证的实际样本。
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        code = f"SAMP-{_tag()}"
        _register_sample(code, "")
        with_voucher = _register_sample(code, voucher)
        result, _ = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组甲", "样本编号": code})
        assert result is not None
        assert result["认领记录"]["认定样本id"] == with_voucher["id"]

    def test_duplicate_claim_returns_original_decision(self):
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        code = f"SAMP-{_tag()}"
        _register_sample(code, voucher)
        detail = {"申请人": "班组甲", "样本编号": code}
        first, _ = OBS.run_action(entry["id"], "认领来源", detail)
        assert first is not None
        again, message = OBS.run_action(entry["id"], "认领来源", detail)
        assert again is not None
        assert "重复提交" in message
        assert "原决定" in message
        assert again["来源样本"] == code

    def test_conflicting_claim_does_not_overwrite(self):
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        code_a, code_b = f"SAMP-{_tag()}", f"SAMP-{_tag()}"
        _register_sample(code_a, voucher)
        _register_sample(code_b, voucher)
        first, _ = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组甲", "样本编号": code_a})
        assert first is not None
        result, message = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组乙", "样本编号": code_b})
        assert result is None
        assert "认领冲突" in message
        current = OBS.get_entry(entry["id"])
        assert current["来源样本"] == code_a
        assert current["认领记录"]["申请人"] == "班组甲"

    def test_concurrent_claims_single_winner(self):
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        code_a, code_b = f"SAMP-{_tag()}", f"SAMP-{_tag()}"
        _register_sample(code_a, voucher)
        _register_sample(code_b, voucher)

        def claim(applicant: str, code: str):
            return OBS.run_action(
                entry["id"], "认领来源", {"申请人": applicant, "样本编号": code})

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda args: claim(*args),
                                     [("班组甲", code_a), ("班组乙", code_b)]))
        winners = [entry for entry, _ in outcomes if entry is not None]
        assert len(winners) == 1
        final = OBS.get_entry(entry["id"])
        assert final["来源样本"] in (code_a, code_b)
        assert final["认领记录"]["样本编号"] == final["来源样本"]
        loser_messages = [message for entry, message in outcomes if entry is None]
        assert loser_messages and "认领冲突" in loser_messages[0]

    def test_dispute_targets_claimed_reading(self):
        voucher = f"C9-{_tag()}"
        entry = _register_observation(voucher)
        OBS.run_action(entry["id"], "读数质疑", {"复核员": "复核员甲", "质疑原因": "数值异常"})
        code = f"SAMP-{_tag()}"
        sample = _register_sample(code, voucher)
        result, _ = OBS.run_action(
            entry["id"], "认领来源", {"申请人": "班组乙", "样本编号": code})
        assert result is not None
        # 认领后打开实际样本与原读数，能确定质疑针对哪次读数。
        linked = SAMPLE.get_entry(sample["id"])["关联观测"]
        assert linked == [entry["id"]]
        reading = OBS.get_entry(linked[0])
        assert reading["质疑记录"][0]["针对读数"].endswith("=3.14")
