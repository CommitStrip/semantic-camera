"""Observation 契约测试：身份稳定性、校验、不可变、导入路径。

全部合成构造，不依赖相机/模型/本机资产；对应收敛设计 §4.3。
"""

import dataclasses

import pytest

from scam.observation import (KINDS, TIME_KINDS, Observation,
                              observation_identity)


def _obs(**kw):
    base = dict(camera_id="cam1", run_id="run1", kind="change",
                observed_at=1000.0, frame_id="f1")
    base.update(kw)
    return Observation.build(**base)


class TestIdentity:
    def test_same_identity_same_id_regardless_of_payload(self):
        a = _obs(payload={"score": 0.5})
        b = _obs(payload={"score": 0.9})          # payload 修正不改身份
        assert a.observation_id == b.observation_id

    def test_kind_frame_sub_change_identity(self):
        assert _obs().observation_id != _obs(kind="motion").observation_id
        assert _obs().observation_id != _obs(frame_id="f2").observation_id
        assert _obs().observation_id != _obs(sub=1).observation_id

    def test_identity_helper_is_pure(self):
        assert observation_identity("c", "r", "f", "change", 0) == \
            observation_identity("c", "r", "f", "change", 0)

    def test_manual_observation_without_frame_allowed(self):
        obs = _obs(kind="manual", frame_id=None)
        assert obs.frame_id is None
        assert obs.sub == 0

    def test_frameless_observations_at_different_times_do_not_collide(self):
        """回归：无 frame_id 的观察必须用时间参与身份。

        旧实现把 None 帧都编码为空串，同一运行内不同时刻的真实变化会拿到
        同一 id，第二条被投影器当作重复投递静默丢弃。
        """
        a = _obs(frame_id=None, observed_at=1000.0)
        b = _obs(frame_id=None, observed_at=1000.1)
        assert a.observation_id != b.observation_id

    def test_frameless_same_time_requires_sub_to_distinguish(self):
        a = _obs(frame_id=None, observed_at=1000.0)
        b = _obs(frame_id=None, observed_at=1000.0, sub=1)
        assert a.observation_id != b.observation_id
        assert _obs(frame_id=None, observed_at=1000.0).observation_id == \
            a.observation_id

    def test_empty_frame_id_rejected(self):
        with pytest.raises(ValueError, match="frame_id"):
            _obs(frame_id="")

    def test_same_frame_distinct_objects_do_not_collide(self):
        a = _obs(kind="object", frame_id="f1", object_ref="person-1")
        b = _obs(kind="object", frame_id="f1", object_ref="person-2")
        assert a.observation_id != b.observation_id
        assert _obs(kind="object", frame_id="f1",
                    object_ref="person-1").observation_id == a.observation_id

    def test_explicit_id_import_path_still_validated(self):
        with pytest.raises(ValueError):
            Observation(observation_id="imported-1", camera_id="cam1",
                        run_id="run1", kind="not-a-kind",
                        observed_at=1000.0)


class TestValidation:
    @pytest.mark.parametrize("kind", KINDS)
    def test_all_whitelisted_kinds_accepted(self, kind):
        assert _obs(kind=kind).kind == kind

    def test_unknown_kind_rejected(self):
        with pytest.raises(ValueError, match="kind"):
            _obs(kind="semantic")   # frame-difference 不得冒充语义判断

    @pytest.mark.parametrize("time_kind", TIME_KINDS)
    def test_time_kinds_accepted(self, time_kind):
        extra = ({"media_offset_s": 1.5}
                 if time_kind.startswith("media_") else {})
        assert _obs(time_kind=time_kind, **extra).time_kind == time_kind

    @pytest.mark.parametrize("time_kind", ["media_attested",
                                           "media_relative"])
    def test_media_clock_requires_offset(self, time_kind):
        """媒体时钟必须始终带文件内偏移：偏移是唯一可核对的时间事实。"""
        with pytest.raises(ValueError, match="media_offset_s"):
            _obs(time_kind=time_kind)

    @pytest.mark.parametrize("bad", [-0.1, float("nan"), True])
    def test_bad_media_offset_rejected(self, bad):
        with pytest.raises(ValueError, match="media_offset_s"):
            _obs(time_kind="media_relative", media_offset_s=bad)

    def test_media_offset_not_part_of_identity(self):
        a = Observation.build(camera_id="c", run_id="r", kind="motion",
                              observed_at=10.0, frame_id="f1",
                              time_kind="media_relative", media_offset_s=1.0)
        b = Observation.build(camera_id="c", run_id="r", kind="motion",
                              observed_at=20.0, frame_id="f1",
                              time_kind="media_relative", media_offset_s=1.0)
        assert a.observation_id == b.observation_id

    def test_unproven_capture_time_rejected_by_whitelist(self):
        with pytest.raises(ValueError, match="time_kind"):
            _obs(time_kind="estimated")

    @pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
    def test_non_positive_or_non_finite_time_rejected(self, bad):
        with pytest.raises(ValueError, match="observed_at"):
            _obs(observed_at=bad)

    def test_empty_camera_or_run_rejected(self):
        with pytest.raises(ValueError):
            _obs(camera_id="")
        with pytest.raises(ValueError):
            _obs(run_id="")

    def test_payload_must_be_dict(self):
        with pytest.raises(ValueError, match="payload"):
            _obs(payload=[1, 2])

    def test_payload_must_be_json_serializable(self):
        with pytest.raises(ValueError):
            _obs(payload={"bad": {1, 2}})   # set 不可序列化

    def test_evidence_refs_must_be_nonempty_strings(self):
        with pytest.raises(ValueError, match="evidence_refs"):
            _obs(evidence_refs=("",))

    def test_object_ref_optional_string(self):
        assert _obs().object_ref is None
        assert _obs(object_ref="obj-7").object_ref == "obj-7"


class TestImmutabilityAndSerialization:
    def test_frozen(self):
        obs = _obs()
        with pytest.raises(dataclasses.FrozenInstanceError):
            obs.kind = "motion"

    def test_payload_json_canonical(self):
        obs = _obs(payload={"b": 1, "a": 2})
        assert obs.payload_json() == '{"a":2,"b":1}'
